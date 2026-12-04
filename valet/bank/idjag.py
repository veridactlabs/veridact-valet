"""
Enterprise agents: the Identity Assertion JWT Authorization Grant (ID-JAG), draft-ietf-oauth-identity-assertion-authz-grant.

Okta calls this Cross App Access (XAA). A company's agent (its payables assistant, a Glean or Slackbot-style agent)
signs its employee in through the company's own identity provider. That IdP exchanges the employee's ID token for a
short-lived signed assertion (`typ: oauth-id-jag+jwt`) addressed to the bank, and the agent presents it at Valet's
token endpoint with the jwt-bearer grant. No consent screen per employee, no password, no shared API key.

What ID-JAG answers, and what it does not:

    the company's IdP (ID-JAG)        WHO: this employee of this company, using this agent, right now
    Valet (the company's mandate)     WHAT: which accounts, which payees, how much, how often, until when

ID-JAG never creates or widens access to money. The company's authorised signatory sets up a standing mandate for
the agent once, on the bank's consent screen, like any other Valet grant (bound to the agent's DPoP key). The bank
then trusts the company's IdP to say which employees may act under it. Every token Valet issues from an ID-JAG names
the employee, every receipt records them (as personal data, outside the chain), and the mandate's limits, approvals
and stops apply exactly as for any other grant. Per-employee limits are not built yet (docs/idjag.md).

Configured with VALET_ID_JAG (BankConfig.id_jag), a JSON list, one entry per company IdP the bank has onboarded:
  [{"issuer": "https://acme.okta.example",           the company IdP's issuer, exactly
    "jwks_uri": "https://acme.okta.example/oauth2/v1/keys",   or "jwks": {...} inline
    "tenant": "acme",                                 required if the issuer is multi-tenant (the draft's `tenant`)
    "customer": "cus_acme",                           the bank customer (the company) whose mandates it may use
    "name": "Acme Holdings (Pty) Ltd",                shown on receipts and screens
    "subjects": ["ap-clerk@acme.example", "00u1a2"],  employees (sub or email) who may act; ["*"]: any
    "agents": ["kaya"],                               optional: agents this IdP may use; absent: any trusted agent
    "max_lifetime": 300}]                             longest ID-JAG accepted, in seconds (default 300)
Unset or empty: the jwt-bearer grant is not offered.
"""
from __future__ import annotations

import contextvars
import json
import time
from dataclasses import dataclass, field
from typing import Any

import jwt

from .tokens import ExternalIssuer, TokenRejected

JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
ID_JAG_TYP = "oauth-id-jag+jwt"
ID_JAG_ALGS = ["RS256", "PS256", "ES256"]          # RS256 is mandatory to implement (draft section 3.3)
REQUIRED = ["iss", "sub", "aud", "client_id", "jti", "exp", "iat"]

# The employee behind the request being handled, once the API has verified a token that names one. Receipts read it
# (receipts.py), so every receipt written while serving that request records who instructed the agent.
current_user: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("valet_user", default=None)


class IdJagRejected(Exception):
    """The assertion failed validation: `invalid_grant`. A fresh ID-JAG from the IdP may succeed."""


class IdJagDenied(Exception):
    """The assertion is valid but this employee or agent may not act for the company: `access_denied`."""


@dataclass
class Enterprise:
    """A company's identity provider, onboarded by the bank for one business customer."""
    issuer: str
    customer: str
    name: str = ""
    tenant: str | None = None
    subjects: list[str] = field(default_factory=list)
    agents: list[str] | None = None
    max_lifetime: int = 300
    keys: ExternalIssuer | None = None

    def allows_subject(self, sub: str, email: str | None) -> bool:
        allowed = [s.lower() for s in self.subjects]
        return "*" in allowed or sub.lower() in allowed or bool(email and email.lower() in allowed)

    def allows_agent(self, client_id: str) -> bool:
        return self.agents is None or client_id in self.agents


@dataclass
class Assertion:
    """A verified ID-JAG and the company it speaks for."""
    enterprise: Enterprise
    claims: dict[str, Any]

    @property
    def user(self) -> dict[str, Any]:
        """The employee, as Valet's access tokens and receipts name them."""
        u = {"iss": self.claims["iss"], "sub": self.claims["sub"], "company": self.enterprise.name or self.enterprise.customer}
        if self.claims.get("tenant"):
            u["tenant"] = self.claims["tenant"]
        return u

    @property
    def requested_types(self) -> set[str]:
        details = self.claims.get("authorization_details") or []
        return {d.get("type") for d in details if isinstance(d, dict)}


class IdJagVerifier:
    """The resource authorisation server's checks (draft section 4.4.1), in the draft's order."""

    def __init__(self, enterprises: list[Enterprise], audience: str, seen_jti, http=None):
        self.audience = audience
        self.seen_jti = seen_jti
        self.enterprises: dict[tuple[str, str | None], Enterprise] = {}
        for e in enterprises:
            e.keys = e.keys or ExternalIssuer(issuer=e.issuer, audience=audience, jwks_uri="", http=http)
            self.enterprises[(e.issuer, e.tenant)] = e

    @classmethod
    def from_config(cls, items: list[dict[str, Any]], audience: str, seen_jti, http=None) -> "IdJagVerifier | None":
        if not items:
            return None
        out = []
        for item in items:
            for k in ("issuer", "customer"):
                if not item.get(k):
                    raise ValueError(f"VALET_ID_JAG: each entry needs {k!r}")
            if not item.get("jwks_uri") and not item.get("jwks"):
                raise ValueError("VALET_ID_JAG: each entry needs jwks_uri or jwks")
            keys = ExternalIssuer(issuer=item["issuer"], audience=audience, jwks_uri=item.get("jwks_uri", ""),
                                  jwks=item.get("jwks"), http=http)
            out.append(Enterprise(issuer=item["issuer"], customer=item["customer"], name=item.get("name", ""),
                                  tenant=item.get("tenant"), subjects=list(item.get("subjects") or []),
                                  agents=list(item["agents"]) if item.get("agents") is not None else None,
                                  max_lifetime=int(item.get("max_lifetime", 300)), keys=keys))
        return cls(out, audience, seen_jti, http)

    def readiness(self) -> dict[str, Any]:
        return {"enterprises": [{"issuer": e.issuer, "tenant": e.tenant, "customer": e.customer,
                                 "subjects": "any" if "*" in e.subjects else len(e.subjects)}
                                for e in self.enterprises.values()]}

    def verify(self, assertion: str, client_id: str, resources: list[str]) -> Assertion:
        """`client_id` is the agent that authenticated at the token endpoint; `resources`, what this server governs."""
        if not assertion:
            raise IdJagRejected("assertion (the ID-JAG) is required")
        try:
            header = jwt.get_unverified_header(assertion)
            unverified = jwt.decode(assertion, options={"verify_signature": False})
        except jwt.PyJWTError as e:
            raise IdJagRejected(f"unreadable assertion: {e}") from e
        # 1. typ
        if header.get("typ") != ID_JAG_TYP:
            raise IdJagRejected(f"the assertion's typ must be {ID_JAG_TYP}")
        # 2 and 4. a trusted issuer, and for a multi-tenant issuer, a trusted tenant
        ent = self.enterprises.get((unverified.get("iss"), unverified.get("tenant"))) \
            or self.enterprises.get((unverified.get("iss"), None))
        if not ent:
            raise IdJagRejected("the assertion is from an identity provider this bank has not onboarded")
        if ent.tenant is not None and unverified.get("tenant") != ent.tenant:
            raise IdJagRejected("the assertion's tenant is not the one this bank onboarded")
        # 3. signature, with keys from the issuer's jwks_uri; only allowed algorithms
        alg = header.get("alg")
        if alg not in ID_JAG_ALGS:
            raise IdJagRejected(f"algorithm {alg!r} not accepted")
        try:
            key = ent.keys._key(header.get("kid"), alg)
            # 5. aud is this authorisation server's issuer (PyJWT accepts a string or a one-element list)
            claims = jwt.decode(assertion, key, algorithms=[alg], audience=self.audience, issuer=ent.issuer,
                                leeway=30, options={"require": REQUIRED})
        except TokenRejected as e:
            raise IdJagRejected(str(e)) from e
        except jwt.PyJWTError as e:
            raise IdJagRejected(f"assertion rejected: {e}") from e
        aud = claims["aud"]
        if isinstance(aud, list) and len(aud) != 1:
            raise IdJagRejected("the assertion's aud must name only this authorisation server")
        # 6. client_id is the agent that authenticated
        if claims["client_id"] != client_id:
            raise IdJagRejected("the assertion was issued to a different client")
        # 9. every resource it names is governed here
        res = claims.get("resource")
        named = [res] if isinstance(res, str) else (res or [])
        if any(r not in resources for r in named):
            raise IdJagRejected("the assertion names a resource this bank does not govern")
        # 11. a short life: an ID-JAG stands in for a refresh token, so a long one is a long-lived credential
        if claims["exp"] - claims["iat"] > ent.max_lifetime or claims["exp"] - time.time() > ent.max_lifetime + 30:
            raise IdJagRejected(f"the assertion lives longer than this bank accepts ({ent.max_lifetime} seconds)")
        if claims.get("authorization_details") is not None and not isinstance(claims["authorization_details"], list):
            if isinstance(claims["authorization_details"], str):
                claims["authorization_details"] = json.loads(claims["authorization_details"])
            else:
                raise IdJagRejected("authorization_details must be an array")
        # 12. each ID-JAG once
        if self.seen_jti("idjag:" + ent.issuer + ":" + str(claims["jti"]), ttl=max(60, claims["exp"] - time.time() + 60)):
            raise IdJagRejected("the assertion has already been used")
        # Valid. From here a refusal is about authority, not the assertion (draft section 4.4.3).
        if not ent.allows_agent(client_id):
            raise IdJagDenied(f"{ent.name or ent.customer} has not approved this agent for use at the bank")
        if not ent.allows_subject(claims["sub"], claims.get("email")):
            raise IdJagDenied(f"this person is not authorised to instruct agents for {ent.name or ent.customer}")
        return Assertion(ent, claims)
