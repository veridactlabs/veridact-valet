# Valet v2: authorisation at scale

**Status: proposed (December 2026). Nothing in this document is built yet. Decided: OpenFGA is the reference ReBAC
store (§4.1).**

The question this note answers: *financial services authorisation has to scale, so will Valet?* One suggestion
is to rebuild Valet on a Google Zanzibar-style permission system. This note sets out what Zanzibar solves,
what Valet solves, and the v2 shape that takes from each. It finishes with the benchmark that has to back up
any claim about scale.

## Summary

- **There are two kinds of authorisation question, and they scale in different ways.**
  - *Relationship questions:* may this agent act for this person on this account? These are a graph. They get
    harder as people, companies, signatories and delegations multiply. Zanzibar is built for this.
  - *Transaction questions:* does this R5,000 payment fit what is left of this month's limit, and can we hold
    it right now? These need state: counters, holds, idempotency and exactly-once execution. Zanzibar has
    none of these.
- **Zanzibar is the guest list. Valet is the bar tab.** Building v1's mandate engine on Zanzibar would still
  need a ledger somewhere else, because Zanzibar has no way to say how much of a mandate is used.
- **Proposed v2:** add a ReBAC layer (**OpenFGA**, an open-source Zanzibar implementation; decided) for the
  relationship graph. Keep Valet's mandate engine, sharded on PostgreSQL, for the transaction decision. Keep
  AuthZEN as the single front door, so enforcement points see no change.
- **Borrow three Zanzibar ideas regardless:** consistency tokens against stale decisions after a pause or
  revoke, a watch stream for pushing revocations, and relationship rules held as configuration.
- **The gap today is evidence, not architecture.** The PoC runs on SQLite. Postgres with concurrency and
  failure-injection tests is already a POC deliverable (technical design §17). v2 adds a published benchmark.

## 1. What Zanzibar is

Zanzibar is Google's global authorisation system, described in a 2019 USENIX ATC paper. It serves Drive, YouTube,
Calendar and Cloud.

- **Data model:** relation tuples, `object#relation@subject`. For example `account:acc_4821#signatory@user:thandi`
  and `account:acc_4821#viewer@company:acme#finance_team`.
- **Namespace configuration:** rules that derive relations from other relations ("every owner is also a viewer";
  "the viewers of a folder can view its documents"). These are called userset rewrites.
- **APIs:** `Check` (may X do R on O?), `Expand` (who can?), `Read`, `Write`, and `Watch` (a stream of tuple
  changes).
- **Consistency:** a *zookie* is an opaque token for a point in time. After a write, the client keeps the zookie;
  later checks are evaluated at a snapshot no older than it. This solves the "new enemy" problem, where an ACL
  change and a content change are seen in the wrong order.
- **Scale:** trillions of tuples, millions of checks a second, low-millisecond latency. Results are cached heavily
  and deeply nested groups are pre-indexed.

Open-source implementations: **OpenFGA** (CNCF, Apache 2.0) and **SpiceDB** (AuthZed, Apache 2.0). Both have
conditions on top of tuples (OpenFGA conditions, SpiceDB caveats). These evaluate a condition against the
request's context, such as `amount < 5000`. They cannot keep or update a running total.

## 2. What Valet decides on every call

From the [decision service](decision-service.md), a payment decision is one transaction:

1. Lock the mandate and its usage row for the period.
2. Check status, payee on the mandate, per-payment cap, monthly amount and count, **including amounts already
   held**.
3. Insert the reservation (unique per mandate and idempotency key), raise the held amount, and append the
   receipt.
4. Commit.

Later the bank's answer commits or releases the hold. A pause takes the same lock, so it is ordered cleanly
against every decision.

| Need | Zanzibar / OpenFGA / SpiceDB | Valet mandate engine |
|---|---|---|
| Who may act for whom, through groups and delegation | **Strong**: the whole point | Simple today: one customer, one agent, one grant |
| Condition on this request (`amount <= per_payment`) | Yes (conditions / caveats) | Yes |
| Running totals: monthly amount and count | No | **Yes**: `mandate_usage`, row-locked |
| Holds that count against the limit until the bank answers | No | **Yes** |
| Idempotency: the same payment twice is held once | No | **Yes**: unique `(mandate_id, idempotency_key)` |
| Signed, hash-chained receipt in the same transaction | No | **Yes** |
| Pause ordered against in-flight decisions | Partly: zookies order reads after writes | **Yes**: the same lock |

## 3. Where the graph really is

v1's relationship model is flat: a grant links one customer to one agent. Business banking and the newer front
doors make it a graph:

- **Company standing mandates.** A company's signatory sets up a mandate; employees reach Valet through the
  company's own IdP (an ID-JAG, as tested in the OpenID Foundation MCP interop, December 2026). That gives
  *company → signatories → employees → agents → accounts*.
- **Dual control.** Payment mandates on company accounts need a second authoriser, and the mandate can never
  exceed the administrator's own entitlements ([MCP gateway design](mcp-gateway-design.md)).
- **Several mandates per customer and agent**, and several agents per customer.
- **Joint accounts, power of attorney, trusts and minors' accounts**: delegated authority that exists in the
  bank today and that agents will inherit.
- **Per-employee limits** (deferred in v1): each employee draws on their own allowance and on the company's.

This is the part that grows with customers and organisations, and the part where Zanzibar's model helps.

## 4. Proposed v2 architecture

```
Enforcement point (bank API, MCP server)
        │  AuthZEN evaluation (unchanged)
        ▼
Valet decision service
   1. Identity     Veridact / CIMD / ID-JAG: which agent, for which principal
   2. Relationship ReBAC check (OpenFGA):
                   may this principal, through this agent, act on this account?
                   → the mandate ids that apply (fresh read for payments, §5.1)
   3. Transaction  Mandate engine (PostgreSQL, sharded by mandate):
                   limits, holds, idempotency, reservation, at or after that token
   4. Evidence     Signed receipt naming the mandate version and the relationship path
```

**Rules**

- **AuthZEN stays the only interface.** Enforcement points and the [Valet profile](valet-profile.md) do not
  change. The ReBAC store is internal: OpenFGA is the reference, and a bank could put another Zanzibar
  implementation or its own entitlement system behind the same interface.
- **The relationship check never decides money.** It returns which mandates *may* apply. Only the mandate
  engine reserves, so limits keep one source of truth.
- **Fail closed in both layers.** If the ReBAC store is unreachable, payments are refused. Reads follow the
  same cache rules as the Veridact registry (technical design §9.1).
- **The receipt records the path**, for example `company:acme → signatory:s1 → employee:e7 → agent:copilot`,
  so a dispute shows *why* the agent was allowed to act, not just *that* it was.

### 4.1 Decision: OpenFGA is the reference ReBAC store

**Decided December 2026.** Why OpenFGA:

- **Open source and neutral.** Apache 2.0 and a CNCF project, so there is no licence fee and no single company to
  depend on. That fits Valet's own stance.
- **Banks can run it on their own infrastructure**, on PostgreSQL, next to Valet's own database.
- **Conditions** cover request-time checks such as business hours or channel, without moving any money logic out
  of the mandate engine.
- **AuthZEN.** There are published AuthZEN interop examples for OpenFGA, so it fits behind Valet's AuthZEN front
  door.
- **Same model as a managed service.** Auth0 FGA runs the same model, so a bank that wants it managed isn't
  locked out.

What we give up compared with SpiceDB: per-request snapshot tokens (zookies). §5.1 covers this with consistency
preferences and the mandate lock.

**What goes where**

| Data | Store |
|---|---|
| Company, signatories, employees, groups, delegations, which agent may act for which principal on which account | ReBAC tuples |
| Mandate terms and versions (payees, caps, limits, approval level, intent) | Valet (PostgreSQL), versioned as in technical design §3.1 |
| Usage, holds, reservations, approvals, receipts | Valet (PostgreSQL) |
| Agent identity and status | Veridact (SD-JWT VC and Token Status List) |

## 5. Zanzibar ideas to adopt, with or without a ReBAC store

### 5.1 Consistency tokens: no decision on state older than the last pause

v1 already makes the bank's denylist effective on the next request on every node, and every grant carries a
mandate version. v2 makes this a rule:

- Every write that narrows authority (pause, revoke, narrow, remove an employee, remove a signatory) returns a
  **consistency token**: the mandate version, and for a relationship change, the time Valet wrote the tuple
  change to OpenFGA.
- Every decision is evaluated at or after the newest token the decision service knows about for that mandate
  and principal. A replica or cache that cannot show it is at least that current is not used, and the decision
  goes to the primary.
- The receipt records the token it was decided at.

This closes the window where a pause commits on one node and another node, reading a lagging replica or a warm
cache, approves one more payment.

**How this works with OpenFGA.** OpenFGA has no zookies. Instead, each query carries a consistency preference:
`MINIMIZE_LATENCY` (the default, which may answer from cache) or `HIGHER_CONSISTENCY` (which skips the caches and
reads the database). Its cache is off by default, and with the cache off every query is strongly consistent.
Valet's rules:

- **Every check that can lead to money moving uses `HIGHER_CONSISTENCY`.** That is the relationship check in step 2
  of every payment decision, and every check before an approval is created or consumed.
- **Read-only answers may use `MINIMIZE_LATENCY`**: tool lists, the customer's "AI agents" screen, statements.
- **Never stale after a narrowing, even for reads.** If the newest relationship token for this principal is newer
  than OpenFGA's cache TTL ago, Valet asks for `HIGHER_CONSISTENCY`. This is the pattern OpenFGA itself recommends.
- **OpenFGA reads its PostgreSQL primary** (or a synchronous standby), never an asynchronous replica, for the same
  reason the mandate engine does.
- **The mandate engine stays authoritative for status.** A pause or revoke is checked under the mandate lock in
  step 3 whatever OpenFGA says, so a stale relationship answer can never outlive a pause. OpenFGA freshness matters
  for relationship changes: removing an employee, a signatory or an attorney.

### 5.2 A watch stream for revocations

Replace TTL-only caches (the registry's 60-second cache, cached relationship answers) with a change stream.
Pauses, revocations, denylist entries and relationship deletes are pushed to every decision node and enforcement
point. The TTL stays as a backstop. The outbox table in the [decision service](decision-service.md) is already the
right source for this stream.

### 5.3 Relationship rules as configuration

Write the relationship model as a versioned OpenFGA schema (its modelling DSL) in the repository,
next to the profile. It is reviewable, testable, and diffable between releases. A bank's own rules, such as dual
control or who may set up a company mandate, become configuration and not code.

Sketch, OpenFGA DSL:

```
model
  schema 1.1

type user
type agent

type company
  relations
    define signatory: [user]
    define employee: [user] or signatory
    define approved_agent: [agent]

type account
  relations
    define owner: [user, company]
    define joint_holder: [user]
    define attorney: [user]
    define can_transact: owner or joint_holder or attorney or signatory from owner
    define can_view: can_transact or employee from owner

type mandate
  relations
    define account: [account]
    define principal: [user, company]
    define agent: [agent]
    define grantor: [user]
    define may_use: grantor and can_transact from account
```

The final schema belongs in the profile once it has been reviewed by a bank's business-banking and legal teams.

## 6. How the mandate engine scales

The transaction layer partitions cleanly, because every decision touches exactly one mandate.

- **Contention is per mandate.** Row locks serialise payments on one mandate only (decision service, case 2).
  One customer's agent rarely makes many concurrent payments, so lock waits stay short.
- **Shard by mandate id** (or by customer, which keeps a customer's mandates together). With Citus, or with
  application-level sharding across PostgreSQL clusters, no transaction crosses shards.
- **Company mandates are the exception.** Many employees can draw on one company limit at the same moment, which
  makes that usage row hot. Options, in order of preference:
  1. Per-employee sub-allowances, each its own row, rolled up to the company limit.
  2. Pre-allocated headroom slices taken from the company row in blocks, like a counter lease.
  3. Accept the serialisation where volumes are low; most SME mandates will be.
- **Decisions run only on the primary** of each shard, with a synchronous standby, as the decision service
  already requires. Read replicas serve receipts, statements and evidence packs, never decisions.
- **Receipt chains are per mandate** (technical design §3.1), so appending a receipt never serialises across
  customers.

## 7. The benchmark that backs the claim

Saying "it scales" means nothing to a bank without numbers. v2 publishes a repeatable benchmark in `bench/`, run
in CI on every release and on a bank's own hardware on request.

| Scenario | Measure |
|---|---|
| 1M mandates, uniform load | Decisions per second at p50, p95 and p99 latency; target p99 under 50 ms |
| Hot mandate: 50 concurrent payments on one limit | No over-spend (zero tolerance); throughput and lock wait |
| Hot company mandate: 500 employees, one company limit | The same, comparing options 1–3 in §6 |
| Pause during load | Time from pause commit to the last approved payment (target: none after commit) |
| Primary failover mid-load | Zero lost holds; zero duplicate executions; recovery time |
| OpenFGA unreachable | Payments fail closed; reads follow the cache rule |
| Relationship depth: company → 5 levels of groups | Check latency at p99 |

Each run publishes its configuration, its raw results and the commit it ran against.

## 8. Phasing

| Phase | Scope | Depends on |
|---|---|---|
| v1.x (now) | PostgreSQL store; concurrency and failure-injection tests (technical design §17); consistency token on decisions (§5.1) | — |
| v2.0 | ReBAC layer behind AuthZEN for company mandates, signatories and the employee allow-list; relationship path on receipts; watch stream (§5.2); benchmark published (§7) | Versioned mandates (§3.1) |
| v2.1 | Per-employee limits and company headroom slices; joint accounts and power of attorney | Bank business-banking review |
| v2.2 | Sharded deployment guide; benchmark on a bank's own infrastructure | A pilot bank |

## 9. Open questions

1. ~~OpenFGA or SpiceDB as the reference?~~ **Decided: OpenFGA** (December 2026; §4.1).
2. Should the bank's existing entitlement system be the source of truth for relationships, with Valet syncing
   from it, or should the ReBAC store be authoritative for agent delegation only?
3. Should a proposed fourth OpenID Foundation interop flow (transaction-scoped authorisation: a RAR payment
   mandate with step-up) include a consistency-token requirement?

## References

- Pang et al., "Zanzibar: Google's Consistent, Global Authorization System", USENIX ATC 2019.
- OpenFGA: https://openfga.dev ; consistency preferences: https://openfga.dev/docs/interacting/consistency
- SpiceDB: https://authzed.com/spicedb
- [Decision service](decision-service.md): the shared store, locking and concurrency cases.
- [Technical design](technical-design.md) §3.1 (versioned mandates), §9.1 (stopping an agent), §17 (assurance).
