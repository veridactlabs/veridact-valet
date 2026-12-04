# Enterprise agents: ID-JAG (Okta Cross App Access) with Valet

Draft · 4 December 2026 · Built in the PoC: `valet/bank/idjag.py`, the jwt-bearer grant in `valet/bank/authz.py`, tests in `tests/test_idjag.py`.

## Summary

A company's own agent, such as a payables assistant, can now act at the bank for one of the company's staff. The member of staff signs in to **the company's** identity provider (Okta, Entra ID, Ping), not to the bank. The company's IdP issues a short-lived signed assertion for the bank, and the agent exchanges it at Valet's token endpoint.

This uses the **Identity Assertion JWT Authorization Grant (ID-JAG)**, [`draft-ietf-oauth-identity-assertion-authz-grant`](https://datatracker.ietf.org/doc/draft-ietf-oauth-identity-assertion-authz-grant/), an OAuth working group document by Aaron Parecki (Okta), Karl McGuinness and Brian Campbell (Ping Identity). Okta ships it as **Cross App Access (XAA)** in Agent SSO.

**ID-JAG says who. Valet's mandate says what.**

| | Answered by | Example |
| --- | --- | --- |
| Who is instructing the agent | The company's IdP, in the ID-JAG | `clerk@acme.example`, an Acme employee, using Acme's payables agent, now |
| What the agent may do | The company's standing mandate, held by Valet | Business current account; pay Bolt Supplies and two other saved suppliers; up to R5,000 a payment; R50,000 a month; until 31 March |
| Whether this payment goes ahead | Valet, at the bank, on every call | Within limits: paid. Over the cap: the company's approver approves it in the bank app |
| What happened | Valet's receipts | Signed, chained, naming the employee (as erasable personal data) |

An ID-JAG never creates or widens access to money.

## Why this matters

Okta's XAA is aimed at employees' agents in workplace SaaS: the employer decides, and consent screens are removed as friction. That suits a calendar, but money needs more. A bank still has to know what the company has authorised, enforce it on every action, and keep evidence the company can rely on in a dispute. XAA gets the agent to the door; Valet checks the instruction at the teller.

For a bank this opens **business and SME banking**. A company's agents connect through the identity platform the company already runs, there are no shared API keys or per-employee bank logins, and the bank's controls stay the same.

## Flow

```mermaid
sequenceDiagram
    autonumber
    participant S as Company signatory
    participant A as Company's agent
    participant I as Company IdP (Okta, Entra, Ping)
    participant V as Bank: Valet
    Note over S,V: Once: the standing mandate
    S->>V: Signs in to the bank app, approves the agent on the consent screen (accounts, payees, limits, end date)
    V-->>V: Mandate stored, bound to the agent's DPoP key
    Note over A,V: Each session
    A->>I: Employee signs in (SSO); token exchange for an ID-JAG, audience = the bank
    I-->>A: ID-JAG (typ oauth-id-jag+jwt, sub = employee, client_id = agent)
    A->>V: POST /token, grant_type = jwt-bearer, assertion = ID-JAG, private_key_jwt + DPoP proof
    V-->>V: Draft checks (4.4.1), company onboarded, employee allowed, live mandate bound to this key
    V-->>A: DPoP access token under the mandate, naming the employee; no refresh token
    A->>V: GET /api/accounts, POST /api/payments (DPoP)
    V-->>V: Mandate checks on every call; receipts name the employee
```

## What Valet checks

**The draft's checks (section 4.4.1), in order. Failure: `invalid_grant`.**

| # | Check |
| --- | --- |
| 1 | `typ` is `oauth-id-jag+jwt` |
| 2 | `iss` is a company IdP the bank has onboarded (`VALET_ID_JAG`) |
| 3 | Signature, with the IdP's published keys; RS256, PS256 or ES256 only |
| 4 | For a multi-tenant issuer, `tenant` is the onboarded tenant |
| 5 | `aud` is the bank's issuer, alone |
| 6 | `client_id` is the agent that authenticated (`private_key_jwt`) |
| 7 | If the ID-JAG has `cnf.jkt`, it is the key in the DPoP proof |
| 9 | Every `resource` named is the bank's |
| 11 | Short life: no more than `max_lifetime` (default 300 seconds) |
| 12 | Each ID-JAG once (`jti`) |

**Valet's checks after a valid ID-JAG. Failure: `access_denied`, unless noted.**

- The company has approved this agent (`agents`, if set).
- The employee is on the company's list (`subjects`: subject identifier or email; `*` for anyone the IdP asserts).
- The company has a live mandate for this agent. A paused, revoked or expired mandate means no token.
- The mandate is bound to the DPoP key presenting the ID-JAG (`invalid_grant` if not).
- The bank has not denylisted the agent, its operator or its key.
- If the ID-JAG asks for `authorization_details`, the token is narrowed to the types the mandate covers. Asking for something the mandate does not cover gets nothing.

The access token is Valet's usual DPoP-bound token for the mandate, with one extra claim:

```json
"valet_user": {"iss": "https://acme.okta.example", "sub": "00u1a2", "company": "Acme Holdings (Pty) Ltd"}
```

`sub` is still the company (the customer whose mandate it is) and `act` is still the agent (RFC 8693). Following the draft (section 4.4.4), no refresh token is issued: when the five-minute token expires, the agent gets a fresh ID-JAG from the company's IdP. So the company stops an employee by disabling them in its own IdP, at most one access token's life later. It stops the agent entirely by pausing the mandate in the bank app, which takes effect on the next call.

## Evidence

Every receipt written while serving a request under such a token carries:

- `instructing_user_issuer`: the company IdP that asserted the employee, inside the chain;
- `personal.instructing_user`: a salted hash of the employee's identifier, with the value in the erasable `receipt_personal` table (POPIA), like the agent's instruction.

The token exchange itself writes a receipt (`action: enterprise_token`, `basis: id_jag`) with the ID-JAG's `jti`, so the bank's record can be matched against the company IdP's own log.

## Configuration

`VALET_ID_JAG`, a JSON list, one entry per company IdP the bank has onboarded:

```json
[{"issuer": "https://acme.okta.example",
  "jwks_uri": "https://acme.okta.example/oauth2/v1/keys",
  "customer": "cus_acme",
  "name": "Acme Holdings (Pty) Ltd",
  "subjects": ["ap-clerk@acme.example", "00u1a2"],
  "agents": ["acme-payables"],
  "max_lifetime": 300}]
```

`tenant` is required for a multi-tenant issuer. An IdP onboarded for one business customer is never accepted for another. When the list is set, the bank's metadata adds `urn:ietf:params:oauth:grant-type:jwt-bearer` to `grant_types_supported`, and `/readyz` lists the onboarded IdPs. Agents use `ValetClient.connect_as_employee(id_jag)` in the SDK.

## Threats

| Threat | What limits it |
| --- | --- |
| The company's IdP is compromised, or asserts the wrong person | The agent can act only within the company's mandate: its payees, caps, count and approvals. An assertion never widens it. The company or the bank pauses the mandate independently of the IdP |
| A stolen ID-JAG | Five minutes at most, accepted once, only for the agent it names, which must also authenticate with its own key and prove the mandate's DPoP key |
| One company's IdP used to reach another company's accounts | Each IdP is onboarded for one business customer; a mandate of any other customer is never found |
| An employee who has left | The company disables them in its IdP: no new ID-JAG, and the current access token expires within five minutes. Removing them from `subjects` does the same at the bank |
| An agent replaying the employee's identity in later, unrelated work | Every token lasts five minutes and needs a fresh ID-JAG; receipts tie each action to the ID-JAG's `jti` and the IdP's own log |

## Scope and what is not built

| Item | Status |
| --- | --- |
| jwt-bearer grant at Valet's token endpoint (federated mode), draft checks, company mandate, employee allow-list, narrowing, receipts | **Built**, 22 tests |
| Per-employee limits under a company mandate (for example, a clerk up to R5,000, the financial manager up to R50,000) | **Backlog** |
| The employee on approval requests. Approvals go to the company's approver in the bank app; the payment attempt that triggered one names the employee, the approval request itself does not | **Backlog** |
| Dual control on the mandate itself (a second authorised signatory approves it), as in business banking today | **Designed** ([MCP gateway design](mcp-gateway-design.md), Business banking) |
| Native mode: the bank's own IdP accepts the ID-JAG (PingFederate, whose team co-authors the draft) and carries the mandate id, as for other native tokens | **Design**: same rules; the IdP looks the mandate up with Valet's grant service |
| The MCP gateway accepting ID-JAG-derived tokens, for XAA clients that reach the bank as an MCP server | **Design**: the gateway takes tokens from the bank's IdP, so this follows native mode |
| Onboarding company IdPs through the bank app instead of configuration | **Backlog** |

## Standards

- **ID-JAG**, `draft-ietf-oauth-identity-assertion-authz-grant-06`: Valet implements the resource authorisation server's side.
- **`draft-craig-oauth-rar-payment-mandates-01`**, section "Mandates Used Through an Enterprise Identity Assertion": the rules above in neutral form. The assertion never creates or widens a mandate, and receipts carry `instructing_user` and `instructing_user_issuer`.
