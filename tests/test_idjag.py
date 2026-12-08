"""
Business customers' agents with an ID-JAG from the company's own IdP (Okta Cross App Access and others):
draft-ietf-oauth-identity-assertion-authz-grant. The IdP says who the employee is; the company's standing mandate,
set up once by its authorised signatory, says what the agent may do. See docs/idjag.md.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from valet.agent.sdk import ValetError
from valet.bank.grants import create_grant
from valet.common.crypto import Key
from valet.harness import BANK, Harness
from valet.testing.mock_idp import MockIdP

ACME = "cus_acme"
CLERK, CLERK_EMAIL = "00u-clerk", "clerk@acme.example"
SUPPLIER = ("Bolt Supplies", "71002233")


def run(coro):
    return asyncio.run(coro)


def enterprise(idp: MockIdP, **over) -> dict:
    return {"issuer": idp.issuer, "jwks": idp.jwks, "customer": ACME, "name": "Acme Holdings (Pty) Ltd",
            "subjects": [CLERK_EMAIL], **over}


def company(h: Harness) -> dict:
    """A business customer (the company), its account and one saved supplier."""
    s = h.bank.store
    s.x("INSERT INTO customers VALUES (?,?,?,?,?)", ACME, "acme", "Acme Holdings (Pty) Ltd", "x", "finance@acme.example")
    s.x("INSERT INTO accounts VALUES (?,?,?,?,?)", "acc_acme", ACME, "Business current account", "••7001", 500_000_00)
    s.x("INSERT INTO beneficiaries VALUES (?,?,?,?)", "ben_bolt", ACME, *SUPPLIER)
    return dict(s.one("SELECT * FROM customers WHERE id=?", ACME))


def standing_mandate(h: Harness, level: str = "bill_payer", jkt: str | None = None, **choices) -> dict:
    """What the company's authorised signatory sets up once on the bank's consent screen."""
    return create_grant(h.bank, company(h), h.bank.registry.lookup("kaya"), level, "acc_acme", 50_000_00,
                        via="Valet consent screen", jkt=jkt or h.kaya_key.thumbprint, issuer=BANK, **choices)


def setup(**over) -> tuple[Harness, MockIdP, dict]:
    idp = MockIdP(issuer="https://acme.idp.test", user={"sub": CLERK, "email": CLERK_EMAIL})
    h = Harness(id_jag=[enterprise(idp, **over)])
    return h, idp, standing_mandate(h)


def jag(idp: MockIdP, **kw) -> str:
    kw.setdefault("email", CLERK_EMAIL)
    return idp.id_jag(audience=BANK, client_id="kaya", **kw)


def receipts(h: Harness) -> list[dict]:
    return [json.loads(r["record"]) for r in h.bank.store.q("SELECT record FROM receipts ORDER BY seq")]


async def refused(h: Harness, assertion: str) -> ValetError:
    with pytest.raises(ValetError) as e:
        await h.kaya.connect_as_employee(assertion)
    return e.value


# ------------------------------------------------------------------ the happy path
def test_employee_pays_a_supplier_under_the_companys_mandate():
    async def t():
        h, idp, g = setup()
        meta = (await h.browser.get("/.well-known/oauth-authorization-server")).json()
        assert "urn:ietf:params:oauth:grant-type:jwt-bearer" in meta["grant_types_supported"]
        s = await h.kaya.connect_as_employee(jag(idp))
        assert s.grant_id == g["id"] and s.refresh_token is None            # draft section 4.4.4: no refresh token
        assert {d["type"] for d in s.details} == {"valet_accounts", "valet_payments"}
        r = await h.kaya.pay("acc_acme", *SUPPLIER, "1250.00", reference="INV-881")
        assert r["outcome"] == "paid"
        # Every receipt for the request names the employee: the IdP in the chain, the person outside it (erasable).
        recs = [x for x in receipts(h) if x.get("grant_id") == g["id"] and x["action"] != "connect"]
        assert recs and all(x.get("instructing_user_issuer") == idp.issuer for x in recs)
        assert all("instructing_user" in x["personal"] for x in recs) and all("instructing_user" not in x for x in recs)
        exchange = next(x for x in recs if x["action"] == "enterprise_token")
        assert exchange["basis"] == "id_jag" and exchange["customer"] == ACME
        assert h.bank.receipts.personal(exchange["seq"])["instructing_user"]["value"] == CLERK
    run(t())


def test_access_token_names_the_company_the_agent_and_the_employee():
    async def t():
        h, idp, g = setup()
        s = await h.kaya.connect_as_employee(jag(idp))
        claims = h.bank.verify_access_token(s.access_token)
        assert claims["grant_id"] == g["id"] and claims["act"] == {"sub": "kaya"}
        assert claims["valet_user"] == {"iss": idp.issuer, "sub": CLERK, "company": "Acme Holdings (Pty) Ltd"}
    run(t())


def test_the_mandate_still_decides_limits_and_approvals():
    async def t():
        idp = MockIdP(issuer="https://acme.idp.test", user={"sub": CLERK, "email": CLERK_EMAIL})
        h = Harness(id_jag=[enterprise(idp)])
        standing_mandate(h, per_payment_cents=5_000_00)
        await h.kaya.connect_as_employee(jag(idp))
        r = await h.kaya.pay("acc_acme", *SUPPLIER, "9000.00")
        assert r["outcome"] == "approval_pending" and r["reason_code"] == "over_per_payment"
        r = await h.kaya.pay("acc_acme", "Someone Else", "99887766", "10.00")   # not one of the company's payees
        assert r["outcome"] == "approval_pending" and r["reason_code"] != "over_per_payment"
    run(t())


def test_pausing_the_mandate_stops_live_id_jag_tokens_and_new_ones():
    async def t():
        h, idp, g = setup()
        await h.kaya.connect_as_employee(jag(idp))
        h.bank.stop_grant(g["id"], "paused", "the company's signatory paused the agent")
        with pytest.raises(ValetError) as e:
            await h.kaya.accounts()
        assert e.value.error == "grant_paused"
        e2 = await refused(h, jag(idp))
        assert e2.error == "access_denied" and "no active mandate" in e2.body["error_description"]
    run(t())


def test_the_assertion_can_ask_for_less_never_more():
    async def t():
        h, idp, _ = setup()
        s = await h.kaya.connect_as_employee(jag(idp, authorization_details=[{"type": "valet_accounts"}]))
        assert [d["type"] for d in s.details] == ["valet_accounts"]
        assert await h.kaya.accounts()
        with pytest.raises(ValetError):
            await h.kaya.pay("acc_acme", *SUPPLIER, "10.00")
        # a view-only mandate: an assertion asking only to pay gets nothing
        h2 = Harness(id_jag=[enterprise(idp)])
        standing_mandate(h2, level="view_only")
        e = await refused(h2, jag(idp, authorization_details=[{"type": "valet_payments"}]))
        assert e.error == "access_denied"
    run(t())


# ------------------------------------------------------------------ the draft's checks (section 4.4.1)
@pytest.mark.parametrize("case, make", [
    ("typ", lambda idp: idp.sign({**json.loads('{}'), "iss": idp.issuer, "sub": CLERK, "aud": BANK, "client_id": "kaya",
                                  "jti": "j1", "iat": int(time.time()), "exp": int(time.time()) + 60}, typ="JWT")),
    ("audience", lambda idp: idp.id_jag(audience="https://other-bank.test", client_id="kaya", email=CLERK_EMAIL)),
    ("two audiences", lambda idp: idp.id_jag(audience=[BANK, "https://other-bank.test"], client_id="kaya",
                                             email=CLERK_EMAIL)),
    ("client", lambda idp: idp.id_jag(audience=BANK, client_id="copycat", email=CLERK_EMAIL)),
    ("lifetime", lambda idp: idp.id_jag(audience=BANK, client_id="kaya", ttl=3600, email=CLERK_EMAIL)),
    ("resource", lambda idp: idp.id_jag(audience=BANK, client_id="kaya", email=CLERK_EMAIL,
                                        resource="https://hr.acme.example")),
    ("expired", lambda idp: idp.id_jag(audience=BANK, client_id="kaya", ttl=-120, email=CLERK_EMAIL)),
])
def test_invalid_assertions_are_invalid_grant(case, make):
    async def t():
        h, idp, _ = setup()
        e = await refused(h, make(idp))
        assert (e.status, e.error) == (400, "invalid_grant"), case
    run(t())


def test_an_idp_the_bank_has_not_onboarded_is_refused():
    async def t():
        h, _, _ = setup()
        stranger = MockIdP(issuer="https://evil.idp.test", user={"sub": CLERK})
        e = await refused(h, jag(stranger))
        assert e.error == "invalid_grant" and "not onboarded" in e.body["error_description"]
        # same issuer name, different keys: the signature fails
        forger = MockIdP(issuer="https://acme.idp.test", user={"sub": CLERK}, kid="idp-rsa-1")
        assert (await refused(h, jag(forger))).error == "invalid_grant"
    run(t())


def test_each_assertion_is_accepted_once():
    async def t():
        h, idp, _ = setup()
        a = jag(idp)
        await h.kaya.connect_as_employee(a)
        e = await refused(h, a)
        assert e.error == "invalid_grant" and "already been used" in e.body["error_description"]
    run(t())


def test_multi_tenant_issuer_needs_the_onboarded_tenant():
    async def t():
        h, idp, _ = setup(tenant="acme")
        assert (await refused(h, jag(idp))).error == "invalid_grant"                  # no tenant claim
        assert (await refused(h, jag(idp, tenant="globex"))).error == "invalid_grant"
        await h.kaya.connect_as_employee(jag(idp, tenant="acme"))
    run(t())


def test_assertion_bound_to_another_key_is_refused():
    async def t():
        h, idp, _ = setup()
        other = Key.generate()
        e = await refused(h, jag(idp, cnf={"jkt": other.thumbprint}))
        assert e.error == "invalid_grant" and "different key" in e.body["error_description"]
        await h.kaya.connect_as_employee(jag(idp, cnf={"jkt": h.kaya_key.thumbprint}))
    run(t())


# ------------------------------------------------------------------ Valet's own checks
def test_employee_not_authorised_by_the_company_is_access_denied():
    async def t():
        h, idp, _ = setup()
        e = await refused(h, idp.id_jag(audience=BANK, client_id="kaya", sub="00u-intern", email="intern@acme.example"))
        assert (e.status, e.error) == (400, "access_denied")
        # matched by subject identifier as well as email
        h2, idp2, _ = setup(subjects=[CLERK])
        await h2.kaya.connect_as_employee(idp2.id_jag(audience=BANK, client_id="kaya"))
    run(t())


def test_agent_the_company_has_not_approved_is_access_denied():
    async def t():
        h, idp, _ = setup(agents=["some-other-agent"])
        assert (await refused(h, jag(idp))).error == "access_denied"
    run(t())


def test_mandate_bound_to_another_key_is_refused():
    async def t():
        idp = MockIdP(issuer="https://acme.idp.test", user={"sub": CLERK, "email": CLERK_EMAIL})
        h = Harness(id_jag=[enterprise(idp)])
        standing_mandate(h, jkt=Key.generate().thumbprint)
        e = await refused(h, jag(idp))
        assert e.error == "invalid_grant" and "bound to" in e.body["error_description"]
    run(t())


def test_denylisted_agent_cannot_exchange():
    async def t():
        h, idp, _ = setup()
        h.bank.deny("client_id", "kaya", "compromised")
        assert (await refused(h, jag(idp))).error == "access_denied"
    run(t())


def test_grant_type_is_not_offered_unless_configured():
    async def t():
        h = Harness()
        meta = (await h.browser.get("/.well-known/oauth-authorization-server")).json()
        assert "urn:ietf:params:oauth:grant-type:jwt-bearer" not in meta["grant_types_supported"]
        assert h.bank.readiness()["id_jag"] is None
        e = await refused(h, "x.y.z")
        assert e.error == "unsupported_grant_type"
    run(t())


def test_consumer_tokens_name_no_employee():
    async def t():
        h, idp, _ = setup()
        await h.connect()                           # Thandi connects Kaya herself, as before
        await h.kaya.pay("acc_4821", "Water & Sanitation", "40021187", "100.00")
        assert all("instructing_user_issuer" not in x for x in receipts(h) if x.get("customer") == "cus_thandi")
    run(t())
