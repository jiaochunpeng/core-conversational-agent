# API → MCP Tool → Skill Layering

**Sub-project:** core-conversational-agent (POC)
**Status:** Design draft
**Date:** 2026-05-23
**Owners:** Beem AI / Core team

This document describes how the three layers above Fiserv DNA work together
in this POC, and which DNA APIs each MCP tool wraps.

API definitions live alongside the project (read-only) via a Windows
directory junction:

```
core-conversational-agent/
└── reference/                                                  ← junction
    ├── Banking_Hub_DNA_Trial_Plan_Postman_Collection/          ← trial APIs (working examples)
    │   └── Banking_Hub_DNA_Trial_Plan_Postman_Collection.json
    └── esf-service-swagger-release-11.0.0.2026.2.1/            ← full ESF Swagger (~80 services)
        └── …/src/swagger/Bank_Sol_Org-*Service-11.0.0-resolved.yaml
```

The Postman collection is the **source of truth for the POC** (the set
Fiserv ships pre-wired in the trial plan). The Swagger yamls give the full
contract for each ESF service when we need fields the Postman examples do
not exercise.

---

## Layering

```
┌─────────────────────────────────────────────────────────────────────────┐
│  Skill            High-level procedure / dialogue policy                │
│                   • when to apply, what to confirm, in what order       │
│                   • declares which MCP tools it may call                │
│                   • lives in .claude/skills/ (loaded by the planner)    │
└─────────────────────────────────────────────────────────────────────────┘
                              │  invokes
                              ▼
┌─────────────────────────────────────────────────────────────────────────┐
│  MCP tool         Business-shaped capability the LLM sees               │
│                   • stable names, plain English args                    │
│                   • wraps 1..N DNA APIs into ONE call                   │
│                   • masks PCI, normalises currency to CAD, etc.         │
│                   • write tools route through the Adjudicator           │
└─────────────────────────────────────────────────────────────────────────┘
                              │  calls
                              ▼
┌─────────────────────────────────────────────────────────────────────────┐
│  DNA API          Fiserv ESF endpoint (Postman trial / Swagger 11.0.0)  │
│                   • Banking Hub REST, JSON, bearer auth                 │
│                   • EFXHeader required                                  │
│                   • account types: CDA / DDA / LOAN / SDA               │
└─────────────────────────────────────────────────────────────────────────┘
```

**Rule of thumb.** MCP tools are **not** a 1:1 mirror of DNA APIs. One
member-meaningful action ("show me my accounts") usually requires several
DNA calls (party → relationships → multi-account balances). Composing
them inside an MCP tool keeps the LLM's tool surface small, hides
EFX/Bearer plumbing, and gives one place to enforce masking, currency
normalisation, and audit-row emission.

**Auth (implicit).** Every DNA call below requires a session token from
`AccessTokenReq`. The MCP server obtains one at startup and refreshes on
401 — it does not appear in the per-call list. EFXHeader is set per call
by the gateway layer.

**Currency.** DNA returns USD in the trial; the gateway normalises to CAD
for the POC (the production gateway will respect `CurCode` directly).

---

## MCP tool catalogue

The POC ships four tools. Each tool's response includes an `_api_calls`
field listing the DNA APIs it invoked, so the planner can say *"I called
the `Get Party Account Relationship - ByPerson` and `Get Multiple
Accounts` APIs"* when the developer or end-user asks how an answer was
produced.

### 1. `get_member_profile()`

Returns the signed-in member's identity record.

| Wrapped DNA API | Service | Endpoint | Purpose |
|---|---|---|---|
| `Get Party By Member Num Org` | Party Service | `POST /partyservice/parties/parties/secured` | Name, language, preferred name, member-since, branch. |
| `Get Address` | Party Account Service | `POST /partyacctservice/partyacct/addresses/secured` | Formatted mailing address (primary). |

**Composition.** The tool calls `Get Party By Member Num Org` with the
session's `MemberNum`, then `Get Address` for the same `PartyKeys`. It
collapses the two responses into a flat profile object.

---

### 2. `list_accounts()`

Returns the member's active deposit / loan accounts with balances and
masked numbers.

| Wrapped DNA API | Service | Endpoint | Purpose |
|---|---|---|---|
| `Get Party Account Relationship - ByPerson` | Party Account Relationship Service | `POST /partyacctrelservice/partyacctrel/partyacctrel/secured` | List of `(AcctId, AcctType)` the member is OwnerSigner / Owner on. |
| `Get Multiple Accounts` | Multi Account Service | `POST /multiacctservice/acctmgmt/accounts/list/secured` | Bulk balance + status for the list above in one round-trip. |

**Composition.** First call gives the *which accounts*; the second gives
the *balances*. The tool drops inactive accounts, masks `AcctId` to
`***NNNN`, maps `AcctType` (`DDA`→Chequing, `SDA`→Savings, `CDA`→Term
Deposit, `LOAN`→Loan), and picks the `Avail` and `Current` `AcctBal`
entries.

---

### 3. `get_transactions(account_id, days=30)`

Returns recent transactions for one of the member's accounts.

| Wrapped DNA API | Service | Endpoint | Purpose |
|---|---|---|---|
| `Get Account Transaction History - {DDA\|SDA\|CDA\|LOAN}` | Account Transaction Service | `POST /accttranservice/acctmgmt/acctTrn/secured` | Transaction list, capped by `RecCtrlIn.MaxRecLimit`. |

**Composition.** Routes to the right variant based on the account type
the tool already learned from `list_accounts`. The LLM never picks the
DNA `AcctType` directly — it passes a stable `account_id` (e.g.
`CHQ001`); the MCP layer resolves it. Ownership is re-checked before the
call.

---

### 4. `submit_intent(intent_type="create_checking_account", …)`

The **only** write tool. The LLM produces a typed Intent; a deterministic
Adjudicator validates it; on approval, the MCP layer orchestrates the
DNA write sequence below.

| Step | Wrapped DNA API | Service | Endpoint | When |
|---|---|---|---|---|
| 1 | `Add Account - DDA` | Account Service | `POST /acctservice/acctmgmt/accounts` | Always — opens the new chequing account; `PartyAcctRelInfo` block in the body links the member as primary owner in one round-trip. |
| 2 | `Add eAgreement` | eAgreement Service | `POST /eagreementservice/eagreement/eAgreement` | Always — records the member's acceptance of the chequing T&C and electronic-statements disclosure. |
| 3 | `Add Transfer - One Time` | Payments Service | `POST /xferservice/payments/transfers` | Only if `initial_deposit_cad > 0` — funds the new account from `source_account_id`. |
| 4 | `Get Account Details - DDA` | Account Service | `POST /acctservice/acctmgmt/accounts/secured` | Always — read-back of the just-opened account for the confirmation payload. |

If the Adjudicator returns a `Rejection`, **no DNA call is made** and the
rejection code + reason is surfaced to the planner unchanged.

**Why this is composed, not split into four MCP tools.** The planner
should not be able to call `Add Transfer` directly — that would let it
move money outside the Adjudicator-gated Intent. Wrapping the whole
"open + fund + agree + confirm" sequence behind one Intent type keeps
the LLM's blast radius at the Intent boundary.

---

## Skills catalogue

Skills are procedure / policy documents the planner loads from
`.claude/skills/`. Each skill declares (a) when to apply, (b) what slots
to fill, (c) what to confirm with the member, and (d) which MCP tools it
may call.

### `check-balance`
**Trigger.** Member asks "what's my balance / how much do I have".

**Steps.**
1. Call `list_accounts` (no args).
2. If the member named a specific account, filter to it; otherwise list all.
3. Read out account type + nickname + available balance in CAD.
4. Do **not** read transactions unless asked.

**MCP tools used.** `list_accounts`.

---

### `review-recent-activity`
**Trigger.** Member asks "what did I spend / show me transactions / did X come through".

**Steps.**
1. If the member did not name an account, call `list_accounts` and ask which one.
2. Clarify the window if ambiguous; default 30 days, max 90.
3. Call `get_transactions(account_id, days)`.
4. Summarise (group by category if helpful) or read individual lines.

**MCP tools used.** `list_accounts`, `get_transactions`.

---

### `verify-member-identity`
**Trigger.** Start of any sensitive flow, or when the member explicitly asks "is my info up to date".

**Steps.**
1. Call `get_member_profile`.
2. Read back name, branch, preferred contact channel; confirm.
3. Flag mismatched / missing fields and route to a CSR.

**MCP tools used.** `get_member_profile`.

---

### `open-new-chequing`
**Trigger.** Member asks to open a new chequing account.

**Steps.**
1. Call `list_accounts` to (a) see existing chequing count, (b) offer a funding source.
2. Collect: nickname (1–40 chars), optional opening deposit, source account if deposit > $0.
3. Read back the proposed Intent verbatim. Wait for explicit *yes / confirm*.
4. Call `submit_intent(intent_type="create_checking_account", …)`.
5. On `outcome=executed`: confirm new masked account number and (if applicable) the new source balance.
6. On `outcome=rejected`: explain the `rejection_code` in plain English and ask what to change (deposit, nickname, source).

**MCP tools used.** `list_accounts`, `submit_intent`.

**Guardrails the skill must respect.**
- Never call `submit_intent` without explicit member confirmation.
- Never invent rates, fees, or eligibility.
- If the member tries to skip confirmation, decline politely.

---

## Naming conventions

- **MCP tool names** — `lowercase_snake_case` (Python identifier convention; FastMCP exposes them as-is).
- **Skill names / files** — `lowercase-kebab-case` per the project naming rule (`open-new-chequing.md`).
- **DNA API names** — preserved exactly as they appear in the Postman collection (e.g., `Get Party Account Relationship - ByPerson`) so anyone can grep them back to the source.

---

## Open items

- **eAgreement is per-party, not per-account.** Step 2 in `submit_intent`
  should be skipped if the member already has an active eAgreement for
  the relevant access type — needs `Get eAgreement` first.
- **Combined statement key.** `AcctStmtData.CombinedStmtIdent` is
  hard-coded in the Postman example; production needs a real value from
  the member's existing relationship.
- **Currency.** The trial returns USD; mapping to CAD lives in the
  gateway and needs the production `CurCode` of `CAD` once Beem is
  loaded into DNA.
- **Adjudicator ↔ DNA pre-check overlap.** Several Adjudicator rules
  (ownership, balance) duplicate what DNA would also enforce. The POC
  keeps both deliberately (defence in depth); production will decide
  which side owns each rule per the authority matrix.
