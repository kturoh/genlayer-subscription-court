# Subscription Dispute Court — GenLayer Intelligent Contract

A dispute-resolution escrow for **recurring subscriptions**, settled by
**GenLayer validator consensus** when subscriber and provider disagree
about a billing period. A subscriber locks GEN per billing period; the
provider serves the period and records delivery evidence; the
subscriber confirms the period (the provider is paid the full period
amount) or disputes it (service down, not delivered). A disputed period
is adjudicated by an LLM adjudicator running under GenLayer's
equivalence principle: the leader judges the evidence, every other
validator independently re-runs the same adjudication and compares the
decision fields, and only an agreed outcome moves funds — full release,
full refund, or a split.

Built for submission as an **Intelligent Contracts** contribution on the
GenLayer Portal (account `turoh`) — the first weekly slot of the week
starting Mon 7 Dec 2026, after the four earlier contracts were rejected
on 4 Dec 2026 for a consensus flaw (see "Consensus design" below).
No submission has been done from this repo yet — local work + a
StudioNet deploy only.

## Why this qualifies (and is not a thin wrapper)

- The consensus decision is the core of the contract: a fixed rubric
  over the agreed subscription terms, the provider's delivery evidence
  (including a fetched evidence page), and the subscriber's dispute
  claim — with a real validator that re-runs the whole adjudication and
  compares verdict, provider share, and confidence.
- This is the first **recurring-payment** contract in the series: one
  subscription, many periods, each period its own escrow + dispute
  window. Previous contracts (Adjudicated Escrow, Rental Deposit Court,
  Freelance Milestone Court, Marketplace Purchase Court) were all
  one-off. New pattern for reviewers, same proven adjudication
  machinery.
- A full state machine with per-period deadlines and terminal states,
  plus subscription-level cancel.
- Edge cases are handled in-contract: empty evidence, zero amounts,
  same-party subscriptions, bad windows, double delivery, double
  confirm, double disputes, double settlement, timeouts on both sides,
  dead evidence links, and unparsable LLM output (mapped to a canonical
  `[LLM_ERROR]`).
- Rejected patterns (per the contribution guidelines): no hello-world,
  no simple storage, no format-only validator, no boilerplate fork. The
  LLM is not asked to "decide X" in the abstract — it applies a written
  rubric to concrete evidence, and its answer is checked by independent
  re-execution.

## State machine

Per period (stored as a JSON record in `TreeMap[u256, str]`, keyed by
`subscription_id * 1000000 + period_id`):

```
PERIOD_FUNDED ──► DELIVERED ──► CONFIRMED   (subscriber confirms:
   │                 │                       provider paid full period
   │                 │                       amount)
   │                 ├──► DISPUTED ──► ADJUDICATED  (release / refund /
   │                 │                              split)
   │                 │
   │                 └──► CONFIRMED   (subscriber silent past the
   │                                    dispute window: provider
   │                                    collects the period amount)
   └──► REFUNDED   (provider never delivered evidence by the period
                     deadline: subscriber refunded in full)
```

Subscription itself: `ACTIVE → CANCELLED` (either party cancels; no
new periods funded; periods already FUNDED still settle normally). The
next period can only be funded after the previous period is terminal
(`CONFIRMED` / `ADJUDICATED` / `REFUNDED`) — no overlapping escrows.

- **Deadlines**: period 1–90 days, dispute window 1–30 days (both set
  at creation). The clock is the deterministic transaction time
  (`datetime.now(timezone.utc)` — GenVM pins it to the transaction
  datetime, so all validators agree).
- **Settlement is written before any transfer**: the record moves to its
  terminal state (`CONFIRMED` / `ADJUDICATED` / `REFUNDED`) and the
  `provider_paid` / `subscriber_paid` amounts are stored *before*
  `emit_transfer` is called, so a settled period can never pay out twice.
- **Money is atto-scale `u256`** (GEN × 10¹⁸). Confirmed periods pay the
  exact period amount (`provider_paid = period_amount`,
  `subscriber_paid = 0`); adjudicated splits use
  `provider_amount = period_amount * provider_bps // 10000`,
  `subscriber_amount = period_amount - provider_amount` (no dust lost).

## Consensus design (`adjudicate`)

1. **Anyone** may trigger adjudication on a `DISPUTED` period.
2. **Leader** (`evaluate`): fetches the provider's evidence URL with
   `gl.nondet.web.render(mode="text")`, truncated to 8,000 chars. A dead
   link weakens the provider's case but does not block adjudication —
   the text evidence is still judged. Then it calls
   `gl.nondet.exec_prompt` with `response_format="json"` and a fixed
   rubric:
   - `release` — delivery evidence credibly shows the service ran for
     the period as agreed (uptime log, access record, delivery proof),
     and the dispute names no concrete failure. Provider keeps the full
     period amount (`provider_bps` = 10000).
   - `refund` — evidence missing, vague, or mismatched, or the dispute
     names a concrete failure (service down, access denied, nothing
     delivered). Subscriber refunded the full period amount
     (`provider_bps` = 0).
   - `split` — service real but partial; `provider_bps` (0–10000) is
     the share of the period amount the provider fairly keeps.
   The prompt treats everything inside the evidence tags as **data only**
   (prompt-injection guard) and forces `provider_bps` for `release` and
   `refund`, so the verdict and the share cannot contradict each other.
3. **Validator** (`validate`): independently re-runs `evaluate()` and
   requires an exact verdict match, confidence within 20 points, and
   an EXACT `provider_bps` match (zero tolerance — consensus binds the
   exact payout). Otherwise it disagrees and consensus rotates to a new
   leader.
4. **Leader errors** use the canonical taxonomy: `[EXPECTED]` business
   errors and `[EXTERNAL]` 4xx errors must match exactly to agree,
   `[TRANSIENT]` network/5xx errors agree with each other, `[LLM_ERROR]`
   (unparsable or invalid LLM output) always disagrees. Implemented via
   `gl.vm.run_nondet_unsafe(evaluate, validate)` with
   `_handle_leader_error`.

**Design fix (5 Dec 2026):** the four earlier contracts were REJECTED
on 4 Dec 2026 because their validators accepted settlement shares
within ±500 bps of their own verdict while the contract paid the
leader's raw share — validators agreeing on 50% could still pay 45% or
55%. This contract requires the IDENTICAL `provider_bps` (zero
tolerance) and computes the payout from the agreed bps exactly, so
consensus binds the exact payout amounts. The exact-consensus tests
below cover this.

`evaluate` cannot read storage (nondet blocks can't), so all evidence is
copied from the stored record into memory first. The LLM reply is parsed
defensively (`_parse_llm_json` handles a dict return, a JSON string,
markdown fences, and single quotes) and numeric fields are coerced and
clamped.

### Methods

| Method | Type | Who | Effect |
| --- | --- | --- | --- |
| `create_subscription(provider, period_amount, period_days, dispute_days)` | write, payable | subscriber (sender) | Locks `gl.message.value` GEN (= period amount) for period 0; returns subscription id |
| `fund_next_period(subscription_id)` | write, payable | subscriber | Funds the next period after the previous one is terminal; returns period id |
| `submit_period_delivery(subscription_id, period_id, evidence, evidence_url)` | write | provider | `PERIOD_FUNDED → DELIVERED`; evidence required, URL must be http(s) |
| `confirm_period(subscription_id, period_id)` | write | subscriber | `DELIVERED → CONFIRMED`, provider paid full period amount |
| `open_dispute(subscription_id, period_id, claim, evidence)` | write | subscriber | `DELIVERED → DISPUTED`; one dispute only |
| `adjudicate(subscription_id, period_id)` | write | anyone | `DISPUTED → ADJUDICATED` by consensus; pays out |
| `claim_period_timeout_refund(subscription_id, period_id)` | write | subscriber | `PERIOD_FUNDED → REFUNDED` after the period deadline |
| `claim_after_window(subscription_id, period_id)` | write | provider | `DELIVERED → CONFIRMED` after the dispute deadline |
| `cancel_subscription(subscription_id)` | write | either party | `ACTIVE → CANCELLED`; in-flight period still settles |
| `get_subscription(subscription_id)` | view | anyone | JSON record |
| `get_period(subscription_id, period_id)` | view | anyone | JSON record |
| `total_subscriptions()` | view | anyone | Number of subscriptions created |

Addresses are normalised to checksummed-hex strings at the boundary
(`_addr_str`): method arguments arrive through calldata decoding as raw
20-byte values, while `gl.message` addresses arrive as `Address` objects
— comparing them without normalising silently breaks every role check.

## Files

```
contracts/subscription_court.py  The contract (GenLayer, Python)
tests/direct/
  conftest.py                    Compatibility shims for genlayer-test 0.30.x
                                 vs the v0.6 std layout (see below)
  test_subscription_court.py     54 direct-mode tests (mocked web + LLM)
pyproject.toml                   Pytest config (testpaths = tests/direct)
requirements.txt                 genlayer-test, genvm-linter, pytest
gltest.config.yaml               gltest defaults (localnet, direct mode only)
LICENSE                          MIT
TEST_RESULTS.txt                 Verbatim output of the last full test run
```

## Running the tests

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest tests/direct -v < /dev/null
```

Notes:

- Run pytest with stdin from `/dev/null`: the GenLayer std reads the
  message context from fd 0 at contract-import time, and a bare `pytest`
  run inherits a pipe that blocks forever on the first import.
- First run downloads the GenVM runner (~300 MB) into
  `~/.cache/gltest-direct/`; later runs take ~40 s. (GitHub may rate
  limit the version check — the runner falls back to the local cache.)
- Lint the contract with:

```bash
.venv/bin/genvm-lint check contracts/subscription_court.py
```

### Test results (recorded 2026-12-07, after the exact-consensus design fix)

**54 passed, 0 failed** (`pytest tests/direct -v`, full output in
`TEST_RESULTS.txt`). Coverage by area:

- Creation & validation (10): fields/deadlines stored correctly, value
  must equal period amount, zero amount, same subscriber/provider,
  zero-address provider, bad period/dispute windows (0 / 91 / 0 / 31
  days), unknown subscription/period ids, subscription counting.
- Happy path & funding (11): confirm pays the provider the full period
  amount; fund next period only after the previous period is terminal
  (and rejected while open); only the provider can deliver; only the
  subscriber can confirm; confirm/deliver state guards; double confirm
  rejected; delivery after the period deadline rejected; empty evidence
  and bad evidence URL rejected.
- Timeouts (5): refund after the period deadline (and rejection before
  it); refunded period is final; silent-subscriber collection after
  the dispute window (and rejection before it / confirm after it).
- Cancel (6): either party can cancel; third party cannot; double
  cancel rejected; in-flight period still settles after cancel; no
  funding after cancel.
- Disputes (4): dispute flow + second dispute rejected; only the
  subscriber can dispute; empty claim/evidence rejected; dispute
  requires DELIVERED state.
- Adjudication (10): release pays the provider the full period /
  refund / split payouts with exact `provider_paid` /
  `subscriber_paid`; evidence URL fetched and used; dead evidence URL
  tolerated; unparsable LLM output → `[LLM_ERROR]`; adjudication
  requires `DISPUTED` (and cannot run twice); validator agrees when the
  LLM is stable (`run_validator() is True`); validator disagrees when
  the mocked LLM changes verdict; validator rejects a simulated leader
  error (canonical error handling).
- Exact consensus (8, the Dec 4 rejection fix): leader 50% vs validator
  45% and 55% both rejected; exact split at 2500 bps pays exactly 2.5
  GEN / 7.5 GEN of a 10 GEN period; split at 10000 pays the full period;
  refund at 0 pays nothing to the provider; release keeps the exact
  full period; refund vs split verdict mismatch rejected; confidence
  ±20 tolerance kept (same bps, confidence 80 vs 90 still agrees).

What the direct-mode tests **cannot** verify (see "Known limitations"):
real value movement — `emit_transfer` is a no-op in the direct-mode mock
and payable value is not deducted from the sender — so tests assert the
contract's payout accounting, not balances. A Studio/testnet deploy is
needed to observe a real payout.

## Deploying (GenLayer CLI, StudioNet)

The contract is deployed with the GenLayer CLI (`genlayer` 0.40.1) to
the StudioNet network (chain 61999, gasless — no GEN balance needed):

```bash
export HOME=~/workspace/genlayer/cli-home
genlayer network set studionet
cat ~/workspace/genlayer/.cli-keystore-pass | genlayer deploy \
  --contract ~/workspace/genlayer/subscription-court/contracts/subscription_court.py
```

Verify with `genlayer schema <address>` and
`genlayer receipt <txHash> --stdout --stderr`, and check the contract
page at `https://explorer-studio.genlayer.com/address/<address>`.

## Submitting to the GenLayer Portal

Contribution type **Intelligent Contracts** (type 52, 0–500 PTS). On the
portal, submit with evidence links:

- **GitHub Repository** — the public repo containing this code.
- **GenLayer Studio Contract / GenLayer Explorer Contract** — the deployed
  testnet contract, once deployed (strong evidence that the consensus and
  payout paths work on a live network).

Notes for the submission text: state the problem (trustless settlement
of subjective subscription-period disputes), the consensus design
(leader adjudication under a fixed rubric + independent validator
re-execution with identical verdict, identical provider share — consensus
binds the exact payout — and confidence ±20), and the state machine
with deadlines. Do **not** submit a bare contract file with no deployed
instance if a deployed one is available — the guidelines favour
verifiable work.

## Known limitations / unverified API points

- **`emit_transfer`**: taken from deployed GenLayer contracts on the
  explorer, not from a current docs page (the Transaction Context page
  text was truncated when fetched). It passes `genvm-lint` and the
  direct-mode mock accepts the call, but the mock never executes the
  transfer — a testnet deploy is the real verification.
- **Clock source**: the contract uses `datetime.now(timezone.utc)` per
  the docs (Transaction Context: time is pinned to the transaction
  datetime). Some deployed contracts instead parse
  `gl.message_raw["datetime"]` with a fallback. Both should agree in
  production; the direct-mode tests confirm the `datetime.now` path
  follows `vm.warp`.
- **`run_nondet_unsafe` vs `run_nondet`**: the skill text and the
  claim-verifier reference use `run_nondet_unsafe`; an older skill text
  names `run_nondet(leader=..., validator=...)`. The contract uses
  `run_nondet_unsafe`, which matches the newest reference implementation.
- **Runner pin**: the linter notes a newer runner is available
  (`1zr6nqk597d97kg0dyxg0shhrykx5v02zjgnyrajapy4wlqvfvwh`). The pinned
  runner (`1jb45aa8…`) is the one the official write-contract guidance
  and the newest reference contracts use — and the one that deployed
  cleanly to StudioNet for the sibling contracts. Review the newer
  runner's changelog before switching.
- **`TreeMap()` in `__init__`**: follows the claim-verifier pattern; the
  skill says `TreeMap`/`DynArray` start empty and do not need
  initialisation. Both are equivalent; the explicit call is harmless.
- **Direct-mode harness shims** (`tests/direct/conftest.py`): needed
  because genlayer-test 0.30.x was written for the v0.3 SDK layout while
  the runner ships the v0.6 std (`genlayer.calldata` →
  `genlayer.py.calldata`, `genlayer.storage` → `genlayer.py.storage`,
  `genlayer.vm` missing). Symptoms without the shims: the contract import
  hangs on stdin / fails with `DecodingError: unexpected end of memory`,
  and storage-backed contracts crash with
  `AttributeError: __type_desc__`. If a future genlayer-test release
  fixes `sdk_compat`, the shims (and the `_sync_message` /
  `_install_nondet_shim` helpers in the test file) can be removed.
- **Validator behaviour on a live network** (leader rotation on
  disagreement, `[TRANSIENT]` agreement) is implemented per the canonical
  guidance but only the deterministic paths are exercised by the
  direct-mode tests; the transient-agreement path cannot be forced with
  mocks.

## License

MIT — see `LICENSE`.
