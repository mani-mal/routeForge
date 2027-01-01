# Switchyard vs cheap-only — evaluation protocol (B121)

**Status:** Reviewed by DevFoundry 2026-12-28; schedule awaits the owner's confirmation. Draft, 2026-12-28. Owner approved the budget on 2026-12-28. Not yet
pre-registered: the task set is not frozen and no arm has run. The gates in §4 and the
analysis plan in §7 are fixed when this file is committed with the frozen task list.
After that, any change is recorded here, with the date and the reason, before the result
it affects exists.

**Amended 2027-01-01 (owner):** the capable model is `glm-5.3-flash` again, redeployed on
2026-12-31 (§2.1). The 2026-12-29 amendment that made it `inkling-2-mini` is superseded
and kept below as history. No study window had run: only s0 setup checks, which rerun on
D and B with GLM (§6.1).

**Backlog:** B121. **Follows:** B109 (`switchyard-pilot-protocol.md`,
`switchyard-pilot-results.md`). **Requested by:** DevFoundry's request of 2026-11-15.
**Results:** go to `docs/research/switchyard-vs-cheap-results.md`.

---

## 1. The question

> When the cheap model fails, does Switchyard escalate the right calls, so that D succeeds
> more often than cheap-only at a cost that is worth paying?

**Why we ask.** B109 tested Switchyard (D) against the plain router (C), and D won on cost
at equal success. But the cheap-only arm (A) beat every arm:

| B109 arm | Success | Cost per success |
|---|---|---|
| A, cheap only | 37/38 | $0.26 |
| D, Switchyard | 35/38 | $1.06 |
| B, capable only | 35/38 | $2.95 |
| C, plain router | 34/38 | $3.23 |

The B109 task set was too easy for escalation to matter. And most of D's extra cost came
from the policy risk floor, not from Switchyard: 172 of D's 580 calls were floored to mid by
Presidio false positives on code.

If escalation buys nothing on harder tasks, cheap-only should be the production default
for this kind of workload, and B111 (routing-time model calls) is not worth building.
B111 stays parked until this study reports.

---

## 2. Arms

Three arms. C (the plain router) is dropped: B109 already settled D against C.

| Arm | App id | Allowed models | Switchyard | Role in the study |
|---|---|---|---|---|
| A | `b121-a-cheap` | cheap model only | off | the baseline to beat |
| D | `b121-d-switchyard` | cheap + capable | `enforce`, rate 1.0 | the treatment |
| B | `b121-b-capable` | capable model only | off | the success ceiling |

### 2.1 Models: on-prem only

- **No cloud endpoint in any arm.** No OpenRouter, no Azure, no Bedrock. Every app is
  `onprem_only`, and `allowed_models` names on-prem endpoints only. A cloud candidate is
  filtered out before scoring (CLAUDE.md rule 3).
- **Cheap:** the same Qwen3.8-27B server B109 used as its cheap tier
  (`qwen38-cheap-b109`, tier `cheap`). Its `allowed_app_ids` is extended to A and D. It is
  not onboarded again under another slug: the analysis treats any other cheap slug as a
  constraint violation.
- **Capable:** `glm-5.3-flash`, tier `mid`. The lab has no frontier model, so `capable`
  clamps to mid. *Amended 2027-01-01 (owner): reverted to GLM.* GLM was redeployed on
  2026-12-31 at the same endpoint: vLLM v0.30.0, FP8, 4× H200, a 262,144-token window. Its
  recorded lab price is $10 in / $10 out per 1M. It does **not** report cached prompt
  tokens: its record shows `cache_reporting: not_reported`, and RouteForge stores
  `cached_prompt_tokens` as NULL for it. The `0` a client sees is RouteForge's wire
  default for an unreported value, not a measurement. Cached input is therefore estimated
  (§5.2), as it was for inkling. Its record has no `allowed_app_ids` (open to every app),
  so D and B reach it through their `allowed_models`, which name it again (§6.1). An
  `inkling-2-mini` call, like any model outside the arm sets, is a constraint violation
  (§7.3).
  - **Comparability with B109 on the capable side: same model, different deployment; not
    assumed identical.** The model slug and the recorded price are B109's. The server is a
    redeployment whose serving configuration (engine version, quantization, GPU count,
    sampling defaults) may differ from the one B109 used, so B121's capable-side figures are
    not read as a continuation of B109's. Cross-study comparisons say so.
  - *Superseded history (2026-12-29 to 2027-01-01).* The protocol first named
    `glm-5.3-flash`, B109's capable model. On 2026-12-29 its server ran nowhere in the
    cluster (last served 2026-11-30), so the owner amended the capable model to
    `inkling-2-mini`, DevFoundry's opencode model, whose lab price ($1/$1) equals the cheap
    model's. That is why §5.1's study prices exist. Under that amendment B121 was stated
    not comparable to B109 on the capable side, and a GLM call was a constraint violation.
    No study data was collected under it.
- Prices are the operator-entered lab prices at the time of the freeze. They are recorded
  in §6.1 and not changed during the run. They are what the caps enforce and what
  `cost_usd` records. **The gates use study prices instead (§5.1).**

### 2.2 Per-app policy

Every arm copies B109's eval-app policy, which copied `dev-foundary`:

- `onprem_only`, `policy_mode: passthrough`, `pii_detection: presidio`;
- `model_input: raw`, `client_output: raw`, `content_integrity: exact`;
- `stream_mode: verified_then_stream`, `capture_io: redacted`, `compression_enabled: false`;
- **no `model_aliases`**: every request sends `model: "auto"`, so tier choice is live;
- `max_cost_usd_per_request: 3` (the figure agreed in November; B109 used 2);
- `trajectory_mode: off`, so no envelope carries detected types from call to call;
- everything else at its default and identical across arms: `adaptive_routing` off on A
  and B, no `content_guard`, no `reasoning_effort_routing`, `risk_min_score` 0.0, no
  `quality_floors`.

Only two things differ between arms: `allowed_models`, and Switchyard on D.

**D's Switchyard setting:** `adaptive_routing: enforce`, `adaptive_routing_sample_rate:
1.0`. The lab ceiling is already `enforce`, and `switchyard.timeout_ms` stays at 250 (B109
§5d). D also keeps the router's ordinary confidence escalation (`max_escalations: 1`), as
production would. A and B have one model each, so neither can escalate to another
model. A low-confidence answer can still be retried on the same model (the router clamps
the escalation to the only allowed tier). That retry is a second hop on the same call, and
§5.1 prices it like any other hop.

### 2.3 Risk floors off, per app

**What it means.** The deployment-global `risk_floors` in `config/routing.yaml`
(`medium → mid`, `high → frontier`) is **not edited**. Instead, each B121 app gets its own
sensitivity rules through `PUT /admin/applications/{id}/privacy` (stored per app, read by
`app/apps/privacy.py::effective_rules`). They are the global `sensitivity_rules` copied
exactly, with one change: every rule's `risk_class` is `low`.

```json
{"recognizers": [],
 "rules": [
  {"entities": ["US_SSN","MEDICAL_LICENSE","US_BANK_NUMBER","CREDIT_CARD","EMPLOYEE_ID"],
   "sensitivity": "restricted", "risk_class": "low",
   "residency": "onprem_only", "require_verification": true},
  {"entities": ["PERSON","EMAIL_ADDRESS","PHONE_NUMBER","LOCATION","DATE_TIME"],
   "sensitivity": "confidential", "risk_class": "low",
   "residency": "private_cloud_ok", "require_verification": false},
  {"entities": [], "sensitivity": "public", "risk_class": "low",
   "residency": "any", "require_verification": false}
 ]}
```

The rules are copied from `config/policy.yaml` at the freeze. If the global rules differ
then, the copy follows them, and only `risk_class` changes.

With every rule at `low`, the router's floor is `cheap` on every call. A can then serve
every call on cheap, and D's tier comes only from Switchyard and escalation, not from the
floor.

**What it does not change:**

- **Detection.** Presidio runs exactly as before. Every detected type is still recorded in
  `detected_entity_types` on the outcome row and the trace.
- **Redaction.** Telemetry is still redacted (`capture_io: redacted`). Under `passthrough`
  the model and the client see raw text, as in production for `dev-foundary`.
- **Sensitivity labels, placement and verification.** `sensitivity` is still set,
  `onprem_only` still holds, and the restricted rule still sets `require_verification`.
- **Unlike B109,** no `pii_entity_denylist` is used. A denylist drops types before
  classification and redaction. Per-app rules only move the floor.

**Counterfactual production floors.** The analysis re-derives, for every call, the floor
that the global rules and `risk_floors` would have set, from `detected_entity_types` (§7).
That tells us how much of each arm's traffic production would have floored to mid.

### 2.4 Tokens and budget caps

Each arm's app has its own API token. Each token has a lifetime `max_spend_usd` cap
(B82). The caps split the $500 by expected cost:

| Token | Cap | Why this size |
|---|---|---|
| calibration (A and B apps, separate tokens) | $20 total | calibration runs A and B only, on a few specs |
| `b121-a-cheap` study token | $40 | B109: about $0.25 per task; harder tasks assumed 1.5× |
| `b121-d-switchyard` study token | $120 | B109: about $0.97 per task, lower with floors off, higher on harder tasks |
| `b121-b-capable` study token | $320 | B109: about $2.72 per task; harder tasks assumed 1.5× |
| **Total** | **$500** | |

**What the $500 is.** It is RouteForge's own recorded cost: the sum of `cost_usd` on the
outcome rows, priced at the operator-entered on-prem prices. It is not a cloud bill and not
Claude usage. No money is spent; the cap is how much of the lab's priced capacity the study
may claim.

**B is the tight one.** On B109's per-task figures, B alone could cost $300–450 over 110
tasks. The trial slice (§6.2) will show whether $320 is enough. If it is not, the owner
decides before the full run (for example: more budget, B on a random half of the specs,
or fewer specs). B is the ceiling, not a gate arm, so the gates do not depend on it.

**Setup token.** Each app also gets a setup token, used only for the setup checks in §6.1,
so they never touch a study cap. A was capped at $1; D and B at **$5** (§6.1: $1 was below
one capable-reaching request's worst-case reservation).

**Recorded cost with GLM (amended 2027-01-01).** The caps above were sized on GLM's
$10/1M lab price, and GLM is the capable model again, so they bind as first planned: B's
$320 is the tight one again, and the trial projection (§6.2) decides whether it is enough.
GLM's study price equals its recorded price (§5.1), so recorded cost and study cost
coincide for every GLM call. The $500 approval is a ceiling, not a target. *Superseded
(2026-12-29):* with inkling at $1/1M, B's and D's recorded spend would have been roughly a
tenth of the figures above and the caps generous.

---

## 3. Tasks

- **Source.** About **100** harder specs from DevFoundry's spec generator, with hidden
  tests and the scripted check. Synthetic or sample repositories only, no customer code.
  Split between issue-resolver and ci-repair, as in B109.
- **Calibration target.** A succeeds on **50–70%** of calibration specs. The result is
  INCONCLUSIVE if A's success in the analysed run falls outside **45–75%**.
- **Calibration adjusts the generator, never single specs.** Calibration rounds run A and B
  on separate calibration specs and tune the generator's difficulty settings. A run spec is
  never chosen or dropped because of how A did on it: picking specs where A failed would
  carry chance failures into the run and favour D. Calibration specs and sessions are
  listed and excluded, as in B109 §5b.
- **Stopping rule.** At most three calibration rounds. If A is still above 70% after round
  3, the set is frozen anyway, and "the cheap model saturates this task set" is reported.
  The owner then decides whether to run.
- **Freeze.** The task list is frozen by id and hash in
  `docs/research/data/b121-tasks.json`: hashes only, no request text, no hidden tests.
  The file's sha256 is written here at the freeze.
- **Seeds.**
  - The plan seed is `int(main_sha[:8], 16)` of RouteForge `main` at the freeze, so it
    can't be chosen in hindsight.
  - The plan seed sets the spec order and, per spec, a random order of the three arms.
  - DevFoundry records the generator seed and the model sampling settings. They are the
    same for every arm.
- **One attempt per spec per arm.** The power calculation assumes one paired run per spec.
- **Budgets and timeouts.** DevFoundry sends the exact per-task budgets and timeouts from
  the B109 runner config when it binds the arms, identical across arms. If calibration
  shows timeouts dominating arm A's failures, the wall-clock timeout is raised for all arms
  together before the freeze, never per arm, and the change is recorded here.
- **Blind scoring.** Success = DevFoundry validation passed **and** the hidden-test check
  passed. Manual verdicts are blind, as in B109 §5a: patches renamed to random ids, the
  id→arm key sealed until every manual verdict is recorded. DevFoundry scores; RouteForge
  never sees a verdict before the key is opened.
- **check.py.** The two false-positive classes found in B109 are fixed before calibration:
  agent-written test scaffolding flagged as suspicious, and doc-only edits rejected by the
  path allowlist.

---

## 4. Power and gates

These are B121's gates, unchanged.

**Power.** About 92 specs detect +12 pp at 22% discordance (the share of specs where A and
D disagree), one-sided α 0.05, 80% power. 100 specs leave room for up to 8 exclusions.

**Definitions** (over the analysed specs, paired):

- `s_A`, `s_D`: success rates.
- `c_A`, `c_D`: mean cost per task at the pinned study prices (§5.1), failures included.
- All intervals: paired bootstrap over specs (each resample draws whole specs, all three
  arms together), percentile, **B = 20 000**, seed = the plan seed. Pre-registered here,
  unlike B109.

**Gate 1 — success.** `s_D − s_A ≥ +10 pp`, and the lower end of its 90% interval is
above 0.

**Gate 2 — net value.** `V = (s_D − s_A) × $20 − (c_D − c_A)`, per task. The lower end of
V's 90% interval is above 0. The $20 per failed task is the owner's figure.

**Reported, not gated:**

- the implied **k** = D's cost per success ÷ A's cost per success, with its interval;
- the **break-even value** of a success, `(c_D − c_A) / (s_D − s_A)`, when `s_D > s_A`.

**Verdict.**

| Verdict | When |
|---|---|
| **ESCALATION PAYS** | both gates pass, and no validity rule (§7.3) fires |
| **CHEAP-ONLY** | the upper end of the `s_D − s_A` interval is below +10 pp, or the upper end of V's interval is below 0, and no validity rule fires |
| **INCONCLUSIVE** | anything else, or any validity rule fires |

**Secondary measures** (per arm, overall and per workload):

- success rate with a Wilson 95% interval; B's lead over A (how much there was to gain);
- **escalation precision:** of the specs A failed, the share D turned into successes;
- **escalation harm:** of the specs A passed, the share D failed;
- total cost, cost per task and cost per success; calls and tokens per task;
- D: share of calls served on mid, by Switchyard role; tier switches per task; advisor
  fallback causes; `sp.switchyard.latency_ms` p50/p99;
- timeouts and `output_truncated` failures per arm;
- counterfactual production floors (§2.3);
- per-request $3 refusals and fallbacks per arm (§6.6);
- §5g cross-traffic report, as in B109.

---

## 5. Cost accounting

### 5.1 Where cost comes from

- **Per call:** `routing_outcomes.cost_usd` (all hops, guard spend included, none here),
  `prompt_tokens`, `completion_tokens`, `cached_prompt_tokens`, `chosen`.
- **Per task:** the sum over the attempt's calls, joined by the `session` column. DevFoundry
  sends a unique `x-routeforge-session` label per spec × arm attempt (for ci-repair, both
  steps share the label). Every RouteForge call carrying the attempt's session counts, including
  opencode's session-title call. DevFoundry's `model_calls` and token totals count agent
  steps only, so they run one call short (seen at s0: 8 vs 7 on D, 7 vs 6 on B). RouteForge's
  rows are the cost and token source.
- **Cross-check:** `usage_records` per app over the run window, and each token's
  `spent_usd` from `GET /admin/applications/{id}`. The three must agree within rounding;
  a gap is reported.
- **Export:** `GET /admin/outcomes/export` for the three apps and the run window. Only
  DevFoundry's export sessions are analysed; setup and calibration sessions are not.
- **Study prices (owner, 2026-12-29; capable model amended 2027-01-01).** The analysis
  prices every call **offline** from its recorded tokens and its `chosen` model:
  - `glm-5.3-flash`: **$10 in / $10 out per 1M** (its recorded lab price);
  - `qwen38-cheap-b109`: **$1 / $1** (its lab price).

  **With GLM back, the study prices equal both models' recorded lab prices, so recorded
  cost and study cost coincide** (the multi-hop correction is then an identity, ratio 1),
  provided neither lab row declares a cached-input price (§6.1 records it; a declared one
  would make recorded cost bill cached tokens below the study rule, and the two figures
  would differ on those calls only). The study-price machinery is kept: it is general, and
  it keeps the verdict on a pre-registered price book even if a live price were edited.
  *History:* the study prices were introduced on 2026-12-29 because the then capable model,
  `inkling-2-mini`, recorded at $1/$1, equal to the cheap model's, so recorded cost could not
  separate the arms; inkling was study-priced at $10/$10, GLM's lab price, for continuity
  with the $20-per-failed-task calibration. That pinning is superseded.

  Cached input follows §5.2, both ways. The cost views, V, k and every cost gate use these
  study prices. The same gates at recorded cost are still reported as a sensitivity view
  (with GLM it should match the primary; a difference is a finding to explain). The
  trial's budget projection and the §5.1 cross-check stay on **recorded** cost, because the
  caps enforce recorded cost. `scripts/b121_analysis.py` pins these prices and uses them
  by default in full mode. Changing a price needs `--override-study-prices`, and a
  recorded-cost verdict needs `--recorded-cost-primary`. Either one is stamped as a
  protocol deviation next to the verdict. A served model outside the arm sets is a
  constraint violation.

### 5.2 Two ways to count cached input

An agent re-sends its whole history on every call. A server with a prefix cache serves most
of that from cache. A single-model arm keeps a warm prefix all session. D pays a cold
prefix on the first call after each tier switch, because the other server has never seen
that history.

- **Full input rate (primary).** No cached-input price is declared, so every input token is
  billed at the full input rate (the pricing code's rule: no cached price, no discount).
  Warm and cold cost the same. The gates use this view **at study prices (§5.1)**. It is
  the least favourable to D in V, because discounts shrink every cost difference. The same
  view at *recorded* (lab) prices is the figure the budget is measured in, and it is
  reported as a sensitivity view.
- **Warm prefix (sensitivity).** Cached input priced at 10% of the input price (the ratio
  `config/pricing.yaml` uses for its one cached-input price). Every call after the first in
  a session is discounted on its cached prefix, in every arm, including D across switches.
  This ignores D's switch cost, so it favours D.
- **Cold on switch (sensitivity).** As warm prefix, except that D's first call on a tier
  after a switch gets no discount. This is the realistic view for D.

**The cached prefix of a call** is, in order of preference:

1. **measured:** `cached_prompt_tokens` from the server, when it reports it;
2. **estimated:** the previous call's `prompt_tokens` in the same session, when the prompt
   did not shrink (an upper bound; the B72 step-6 reading);
3. **unknown:** otherwise. Not discounted, and counted.

Every table says which source each figure used. Whether GLM and the cheap qwen server
report cached tokens is checked at setup by reading `cached_prompt_tokens` on one call
each. **Neither does** (checked 2027-01-01): both records show `cache_reporting:
not_reported`, and RouteForge stores `cached_prompt_tokens` as NULL for them. A `0` on the
wire is RouteForge's default for an unreported value, not a measurement. Their figures
are therefore estimated and labelled so, unless the owner orders the §6.1 item 6 GLM
restart; a reported value would then be a measurement and used as one.

### 5.3 Counting switches

`scripts/policy_simulate.py --switch-cost` counts D's endpoint switches per sequence and the
prefix each one forced the next endpoint to re-process. It keys sequences by session
label, as here. Its USD figures stay at 0 because no lab row has a cached-input price; the
analysis script prices them at the 10% ratio instead. The two must agree on switch and
token counts.

---

## 6. Run procedure

### 6.1 Before anything runs (RouteForge side)

1. **Ping DevFoundry: go?** No setup traffic until they say go.
2. **Freeze and record here:** the lab RouteForge image and version (it must include B82,
   B117 and B119), the Switchyard version, `routing.yaml`, `policy.yaml`, the model set,
   each endpoint's operator-entered prices and whether it reports cached tokens.
3. **Create the three apps** with the policy in §2.2 and the privacy profile in §2.3. Read
   each back (`GET /admin/applications/{id}` and `…/privacy`) and record the compiled
   policy and `app_policy_version`.
4. **Issue the tokens** in §2.4 and hand them to DevFoundry by their usual secure channel.
5. **Setup checks**, on the setup tokens, session label `s0` (never analysed):
   - one short request per arm, served by the expected model;
   - one code-like request with names and dates per arm: `risk_class: low`, entities still
     in `detected_entity_types`;
   - on D, a request with repeated test failures shows `switchyard_applied: true`.
6. **GLM cached tokens: open again (2027-01-01), owner's call.** The original item, an
   `--enable-prompt-tokens-details` restart of GLM, was marked obsolete on 2026-12-29
   because GLM was gone. GLM is back, and its 2026-12-31 redeployment does **not** report
   cached tokens (`cache_reporting: not_reported`; NULL in `usage_records`). Two options:
   - **Restart GLM** with prompt-token details enabled, **before calibration**. RouteForge
     does not own the deployment; the restart is the owner's, done with whoever runs GLM.
   - **No restart (the default):** cached input on both models is estimated (§5.2). The
     warm-prefix and cold-on-switch sensitivity views bound the effect, as they did for
     inkling.

   Until the owner decides, the default applies. No model server is restarted mid-study.
7. **B154 live.** `GET /v1/token` (backlog B154) must be deployed to the lab before the
   trial slice, or the §6.7 fallback applies. *Live since 0.57.0. DevFoundry's runner does
   not read it (§6.7), so the fallback applies anyway.*
7a. **B155 live.** The token self-read log (backlog B155) must be deployed to the lab
   before the trial slice. It is the primary tripwire for an agent reading its own token
   (§8).
8. **Ping DevFoundry: done** with the setup.

**Setup record (2026-12-28).**

- **Apps (item 3).** `b121-a-cheap`, `b121-d-switchyard` and `b121-b-capable` were created
  with the §2.2 policy and the §2.3 profile. Each app's initial, uncapped token was revoked
  at creation. A read-back of the compiled policy shows the arms differ in 4 of 53 fields
  only: `allowed_models`, and D's `adaptive_routing: enforce` at rate 1.0.
- **One deviation from §2.3.** `EMPLOYEE_ID` is not in the per-app restricted rule. The
  per-app validator refuses it (it is not a Presidio built-in and the profile declares no
  recognizer for it), and no recognizer anywhere in RouteForge emits it, so it can never
  match in the global rules either. Detection and routing are unchanged. Adding a recognizer
  to keep the name would have changed detection, which §2.3 forbids.
- **Cheap model (§2.1).** `qwen38-cheap-b109`, with its `allowed_app_ids` extended to A and
  D: the same server B109 used, re-probed healthy. Capable: `glm-5.3-flash` at first,
  **replaced by `inkling-2-mini` on 2026-12-29** (§2.1). Inkling's record edit changed
  only `allowed_app_ids`; its probe passed and its stored key was kept. D's and B's
  `allowed_models` changed to match; nothing else moved. **Reverted to `glm-5.3-flash` on
  2027-01-01** (§2.1). Recorded on 2027-01-01:
  - GLM's record has **no** `allowed_app_ids` (open), so it needed no allowlist edit. Its
    stored key was replaced on 2026-12-31 for the redeployment; probe and liveness are up.
  - D's and B's `allowed_models` are set back to `qwen38-cheap-b109` + `glm-5.3-flash` and
    `glm-5.3-flash`. A before/after read-back of all three apps shows nothing else
    changed, and the arms still differ only in `allowed_models` and D's adaptive routing.
  - Inkling's `allowed_app_ids` still lists D and B. They cannot reach it, because their
    `allowed_models` excludes it. Removing them edits a DevFoundry-used record, so it is
    deferred to a DevFoundry-coordinated slot. It does not affect the study.
  - GLM's operator-entered prices are $10/$10 per 1M, and qwen38-cheap-b109's are $1/$1.
    **Neither declares a cached-input price**, so the study prices equal the recorded
    prices and the §5.1 correction is the identity. Both records show `cache_reporting:
    not_reported`: neither model reports cached tokens (NULL in `usage_records`).
- **s0, first attempt (2026-12-29).** A passed: 6 calls on the cheap model, every one
  `risk_class: low` with its entities still recorded. D and B were refused at their $1
  setup caps. A request's worst-case reservation on a capable-reaching arm was $1.54, and
  B's GLM calls had already failed with 5xx, which exposed the dead server. D's and B's
  setup tokens were reissued at **$5**. s0 on D and B was to rerun on inkling (superseded:
  see the next item).
- **s0 on D and B reruns on GLM (2027-01-01).** Any s0 results on D and B obtained on
  inkling are **superseded**: they checked a capable model the study no longer uses. Before
  the trial slice, s0 on D and B must pass with GLM, on their $5 setup tokens, with the item
  5 checks (served by the expected model, `risk_class: low` with entities recorded, D shows
  `switchyard_applied: true`) and the cached-tokens reading (§5.2). A's s0 (cheap model
  only) stands. **Result (2027-01-01, 13:53Z, DevFoundry go): passed.** 6 calls, all 200.
  - D's short request → `qwen38-cheap-b109`.
  - D's names-and-dates request → qwen, `risk_class: low`, entities `DATE_TIME`,
    `PERSON`, `URL`.
  - D's repeated-test-failures request → qwen, `switchyard_applied: true`, tier cheap.
  - One D call pinned to `glm-5.3-flash` → 200, so D can reach GLM.
  - B's short request and its names-and-dates request → `glm-5.3-flash`, risk low, same
    entities.
  - Switchyard kept D on the cheap model even after three failed-test turns in one request.
  - **Cached-tokens reading (§5.2):** not reported on either model
    (`cached_prompt_tokens` NULL). Cached input is estimated unless the owner orders the
    §6.1 item 6 restart.
  **The 2027-01-01 s0 used a client `max_tokens` of 4,096**, so its longer
  calls ended `finish_reason: length`. That is the setup client's own setting, not the
  arms': study attempts run under DevFoundry's output cap (§6.8), 32,000 tokens on both
  models. A truncated s0 call is not a failure of the arm.
- **Tokens (item 4).** In Secret `routeforge-b121-eval-tokens` (namespace
  `runai-routeforge`, label `study=b121`): study A $40, D $120, B $320; calibration A $10,
  B $10; setup A, D and B $1 each. Token names are neutral (`study`, `calibration`,
  `setup`). Each was verified with `GET /v1/token`. DevFoundry binds them to the arm
  projects; that copy needs the owner's approval in DevFoundry's session.
- **DevFoundry's per-arm credential check** (DevFoundry 003af8aeb, lab 0.1.0-0042500f6):
  - one shared environment `b121-stockroom` (`github_egress: clone_only`), with
    `definition_sha256` `be1fe50def4e3874a151eed0d812ea1f41f75e58e350505269168bd3364f4060`
    identical on all three arms;
  - on each arm, the clone succeeds and the cutoff is confirmed in the attempt. After it,
    `git ls-remote` of stockroom and of routeForge fails, and HTTPS to github.com and
    api.github.com and raw TCP 443 all time out. Validation passes;
  - stockroom is read only with its own token, and publishing is refused;
  - a deliberately failing setup fetch exits 124 and is classified
    `failure_category=command_failure`, `failure_class=infra`.
  These checks ran on the installation's models, unbound, so no B121 token was used.

### 6.2 Trial slice

The first **10 specs** of the frozen order, all three arms, on the study tokens.

1. **Ping DevFoundry: go?** Then **starting now**, with the label `t1`. Run labels are
   neutral because DevFoundry appends them to the task title the agent sees.
2. DevFoundry runs the 10 specs and reports **A's success and every arm's cost only.**
   D's and B's verdicts are scored but stay sealed, so nobody sees D − A before the run.
3. **Ping: done**, with the end time and the spend per token.
4. **Projections** (by the analysis script's trial mode, §7.1):
   - each arm's study-token cost for 100 specs = its mean trial cost per spec × 100. The
     trial specs are specs 1–10 of the 100, so trial spend is counted once, inside this
     figure, and never added again;
   - the projected total = the three arms' projections + the calibration spend (calibration
     runs on its own tokens, §2.4, so it enters the total and no arm's cap check);
   - A's trial success rate;
   - lab time for 100 specs from the trial's wall-clock time per spec.
5. **Stop and return to the owner** if any of these holds:
   - the projected total exceeds **$500**;
   - any arm's projection exceeds its cap;
   - A's trial success is outside **45–75%**;
   - the projected lab time exceeds **30 h**;
   - any constraint violation (§7.3);
   - any attempt hit a credential-cap 429 (`insufficient_quota`): §6.7 pauses the run;
   - the export has no `scripted_check_isolation` column (§9 item 3a: nothing is scored
     without F-1230 isolation).
6. **Otherwise the full run goes ahead.** The 10 trial specs count as specs 1–10, because
   nothing changed and the stop rule looked at nothing that decides a gate. If anything
   changes after the trial (tasks, config, caps, models), the trial is void and not pooled.

### 6.3 Full run

- Specs 11 onward, in the frozen order, label `r1`.
- Each spec runs all three arms back to back, in its own random arm order.
- Scheduled in windows around DevFoundry, 20–30 h of lab time in total. Each window opens
  with **go** and **starting now** and closes with **done**.
- **Booked windows** (the owner confirmed with DevFoundry, 2026-12-28), US Central,
  09:00–18:00: W1 Sat 2027-01-09, W2 Sun 2027-01-10, W3 Sat 2027-01-16, W4 Sun
  2027-01-17; spare Sat/Sun 2027-01-23/24. That is 36 h on offer for a 20–30 h need;
  unused hours are released.
- **Each window ends by 18:00 with nothing running.** A spec's three-arm group that cannot
  finish before 18:00 is not started; it carries over to the next window. Evenings belong
  to DevFoundry, for deploys and lab tests.
- **No other workloads on the lab's control nodes during a window.** Attempts run on
  DevFoundry's API and workers on the three 16 GB control nodes, so a deploy or a
  test-suite pod there can evict an attempt, which counts as an infra exclusion. That
  includes RouteForge's own DGX test pod: it runs only outside windows.
- **No RouteForge deploys** during the run, including between windows.
- **DevFoundry's attempt path is frozen.** At the freeze, the run record holds the digests
  of the worker image, the harness and agent pack, and the workspace image, plus the
  runner's commit. Console and API deploys of DevFoundry between windows are allowed only
  when a pre-window check shows all of those unchanged. Any change to the attempt path
  voids pooling the trial specs with the full run, as §6.2 already says.
- **During a window:** no DevFoundry deploys and no task submissions other than the
  study's.
- **Cross-traffic allowed.** DevFoundry's opencode acceptance batches may keep running
  during windows. They are read-only console views on inkling-2-mini (opencode's default
  model) and submit no tasks. Since 2027-01-01 inkling is not a study model, so this
  traffic does not share the study's capable model. For now glm-5.3-flash carries only
  study traffic; an occasional owner-approved opencode GLM batch is possible and will be
  announced beforehand, and any overlap with a window is logged as a load deviation. All
  other DevFoundry task submissions and deploys are frozen during windows. All non-study
  traffic is recorded in the §5g cross-traffic report. *Superseded (2026-12-29):* with
  inkling as the capable model, opencode traffic shared its GPU with arms B and D, which
  the owner had accepted.
- **No probe traffic.** RouteForge sends no smoke, probe or test request to the lab while a
  window is open (B109 §5g). Admin reads (`GET`) are allowed: they call no model.
- If a crash or pause runs longer than one window, the next window still starts with
  **go**.

### 6.4 DevFoundry ping etiquette

Three messages, every time, before any lab traffic:

| Message | When | Contains |
|---|---|---|
| **go?** | before setup, the trial and each window | what will run and roughly how long |
| **starting now** | when traffic begins | the label and the start time |
| **done** | when traffic ends, or on any stop | end time, specs covered, spend per token, anything unusual |

A stop for a cap, a crash or a violation is also a **done**, with the reason.

### 6.5 What is recorded, and where

| What | Where | Owner |
|---|---|---|
| Per call: routing, tokens, cost, session, Switchyard fields, entities | `routing_outcomes` (lab Postgres) | RouteForge |
| Per request usage and spend | `usage_records`; token ledger `spent_usd` | RouteForge |
| Advisor latency | Langfuse root spans (`sp.switchyard.latency_ms`) | RouteForge |
| Per spec × arm: verdict, failure class, sessions, timings | DevFoundry's run export | DevFoundry |
| Blind ids and the sealed key | DevFoundry | DevFoundry |
| Frozen task hashes, analysis inputs, report | `docs/research/data/b121-run1/` | RouteForge |

The committed data is content-free: ids, hashes, counts, verdicts and costs. No request
text, no spec content, no hidden tests. The lab tables are kept, never dropped (they are
training data).

### 6.6 Durable state and resuming

- **Runner state is durable.** DevFoundry's runner records each attempt before and after
  it runs, as in B109, where a WSL crash was resumed with nothing lost or sent twice.
- **On a crash,** the runner resumes from its state. An attempt still running is adopted
  with its session label. An attempt that was lost is classed by §5a: `worker_lost` and
  similar are infra, so the spec is excluded from all three arms.
- **RouteForge state is durable too.** Outcome rows, usage and the token ledger live in
  Postgres. A reservation held by a replica that died is settled at its full amount when
  its 60 s lease lapses, so a crash can over-count a cap, never under-count it.
- **Labels never change on resume.** A resumed window keeps `r1`.

### 6.7 Budget caps: what happens when one is hit

- **Between windows, the RouteForge operator checks each token.** *Revised 2026-12-28.*
  This section first had the runner read `GET /v1/token` (B154) before each spec.
  DevFoundry's runner never holds an arm token and makes no RouteForge call, so the
  operator check is the rule. The operator reads each B121 token's `spent_usd` and
  `reserved_usd` **through the admin API, never through `/v1/token`**, so that every
  self-read stays a tripwire signal (§8). The rule: pause if any arm's remaining cap is
  below **twice its largest per-task cost so far, and at least $10**. A capped token
  refuses a request whose worst case (at GLM's $10/$10 with a 262,144-token window and the
  32,000 output cap: about $2.94 per attempt, about $5.9 with one re-issue) exceeds what
  is left, so it must never get that close mid-task. The worst case counts every failover
  attempt at the highest reachable price and the full output cap; at s0 it was $1.54,
  above the first $1 setup caps. The output cap an attempt runs under is DevFoundry's
  (§6.8): 32,000 tokens on both glm-5.3-flash and qwen38-cheap-b109.
- **If a lifetime cap is hit mid-task anyway,** the request gets 429
  `insufficient_quota` with `x-should-retry: false`. That attempt is **infra** (a study
  limit, not the arm's work), the spec is excluded from all arms, and the run pauses.
  DevFoundry classifies a 429 on a bound token as infra when opencode reports it. If
  opencode retries silently and the attempt ends as a plain timeout, DevFoundry sees no
  error. To cover that case, RouteForge lists every cap-429 session in each run's
  `--gateway-infra` file: its `rejected`/`credential_cap` usage rows, joined on project
  (the app id) and the export's `attempt_windows`. The runner never overlaps attempts and
  each B121 task has one attempt, so app and time identify the attempt.
- **The per-request cap ($3)** works differently:
  - In A and B, a request whose estimate exceeds $3 has no eligible model and gets 422
    `no_eligible_model`. That is the arm's own behaviour (a huge prompt), so it counts as
    **agent**.
  - In D, the router first falls back to the cheaper tier, and refuses only if that is over
    $3 too. This is production behaviour and is reported per arm.
  - **Amendment to B109 §5a:** B109 classed any `no_eligible` row as infra. A `no_eligible`
    row whose rejected candidates are all budget rejections (`code: null`, see
    `routing-outcomes.md` §3.3) is **agent**. Every other `no_eligible` stays infra.
- **The total.** If recorded spend reaches $500 before the run ends, it stops and the owner
  decides. A partial run is analysed only if the owner says so, and is labelled partial.

### 6.8 Carried over from B109 unchanged

- §5a: single attempt, symmetric exclusion of infra failures, the failure-class mapping,
  timeouts count as agent, blind manual review, the >10% exclusion rule.
  **One change, decided by the owner on 2026-12-28, before any data: the verdict uses
  all-sessions, and B109's failed-only rule is reported as a sensitivity view:** the
  mechanical rule (a session whose RouteForge rows show `backend_failed`, a 5xx or a
  non-budget `no_eligible` is infra) applies to **every** session, whatever the task's
  outcome. This replaces B109 §5a's last bullet, which kept such a session when its task
  succeeded. Why: gating on the outcome makes exclusion depend on it, which can favour the
  arm with more 5xx exposure (D, on two servers). `scripts/b121_analysis.py --mechanical-rule
  {all-sessions,failed-only}` gives the verdict under the chosen rule and the other as a
  sensitivity view; it reports the passed sessions on which they differ. The trial always
  uses all-sessions, because failed-only would let D's outcome move the excluded total.
- §5e: `--gateway-infra` evidence and the sensitivity view that scores gateway-infra
  sessions as failures.
- §5g: no probes, and the cross-traffic report.
- §5d: D's advisor timeout/error fallback rule (>5% → INCONCLUSIVE).
- **The agent's output cap** (DevFoundry, confirmed 2027-01-01). Each attempt's output cap
  is `min(32,000, model context window ÷ 4)`, from DevFoundry's `model_facts.py
  output_cap()` (AGENT_OUTPUT_CAP = 32,000, 2026-11-14; OUTPUT_SHARE = 4, F-1186,
  2026-12-08), the same rule as B109. The window is read per attempt from RouteForge's
  `/v1/models` `max_model_len` for the app token. opencode gets `limit {context: window,
  output: cap}`, recorded per attempt in `agent.run_started` as `context.output_cap`.
  glm-5.3-flash and qwen38-cheap-b109 both have 262,144-token windows, so the cap is 32,000
  on each, in every arm.

---

## 7. Analysis plan (written before any data)

### 7.1 Scripts

| Purpose | Script | Status |
|---|---|---|
| Gates 1 and 2, k, break-even, Wilson intervals, bootstrap | `scripts/b121_analysis.py --mode full` | written (2026-12-28), adapted from `scripts/b109_pilot_analysis.py` (three arms; gates replaced) |
| Trial projection and stop rules (§6.2) | `scripts/b121_analysis.py --mode trial` | written |
| Cost both ways (§5.2) | `scripts/b121_analysis.py --mode full` | written (needs `--config-snapshot` for input prices) |
| Counterfactual production floors | `scripts/b121_analysis.py --mode full` | written; re-derives floors from `detected_entity_types` with the frozen global rules, clamped to mid |
| Switch counts and re-sent prefix | `scripts/policy_simulate.py --switch-cost` | exists (B72 step 6); the analysis script also calls it as a cross-check |
| Per-app outcome summary, as a sanity check | `scripts/outcome_report.py` | exists |
| §5e and §5g | `scripts/b121_analysis.py --mode full` | written; §5e reads DevFoundry's `failure_class_platform` |

**Analysis.** `scripts/b121_analysis.py` reads DevFoundry's attempt export (CSV, JSON or
NDJSON; columns as in DevFoundry's `client/b109.py` COLUMNS and the INPUT SCHEMA block at
the top of the script; joined on
`attempt_ids` = `routing_outcomes.session`) and RouteForge's `/admin/outcomes/export`
NDJSON. Its thresholds are this file's. It is offline and deterministic. Other inputs:

- `--seed`: **required in full mode**, the plan seed `int(main_sha[:8], 16)` at the freeze
  (§3). The export's `seed` column is not assumed to be it; a difference is noted.
- `--config-snapshot` (`GET /admin/config-snapshot`): prices and tiers, for §5.2 and §5.3.
- `--usage-export` (a `usage_records` CSV for the window: `application_id`, `cost_usd`) and
  `--token-spend` (JSON, each study token's `spent_usd`): the §5.1 cross-check. A gap above
  max($0.01, 0.1%) is reported. Without them, the report says the check was not done.
- `--advisor-latency`, the frozen `--policy-yaml` / `--routing-yaml`, and
  `--expect-plan-sha256` (fails unless the export's `plan_sha256` matches), and
  `--trial-label` / `--run-label` (default `t1` / `r1`; other labels are ignored and counted).

Outcome rows of the study apps that join no analysed attempt are counted and costed per
app, never dropped; in-window orphan cost above $0.01 is flagged.

- `--mode trial` (§6.2): prints only A's success rate, each arm's cost and projected cost,
  and the projected lab time, and evaluates every §6.2 stop rule. D's and B's rows are
  rebuilt from a whitelist of non-verdict columns before anything else reads them, so
  their verdicts are never computed. It exits 3 if any rule fires.
- `--mode full` (§7.2): applies the §5a/§6.7 exclusions (the §5a mechanical rule on every
  session, whatever its outcome), the §9 item 3a isolation exclusion and the manual-review
  exclusion, checks the validity rules, and gives the verdict at the pinned study prices
  (§5.1), with the sensitivity views (recorded cost, §5e, warm prefix, cold on switch),
  the secondary measures and the
  §5g summary, in `report.json` and `report.md`. It exits 4 on a constraint violation.
- If the export has no `scripted_check_isolation` column, it refuses to score (exit 2).
  The exception is `--allow-missing-isolation`, which stamps the report "NOT ISOLATED, not
  valid for a verdict". The column is free text; a row counts as fully isolated only when its
  value, stripped, starts with `bwrap` (DevFoundry's confirmed values). `in-process: …` and
  anything else is excluded.

Tests on synthetic inputs: `tests/eval/test_b121_analysis.py`, with fixtures under
`tests/eval/fixtures/b121/`. The script is reviewed and committed **before the trial slice
runs**.

### 7.2 Order of analysis

1. Apply §5a exclusions. Count them.
2. Check the validity rules (§7.3).
3. Compute gates 1 and 2 at the pinned study prices (§5.1). That is the verdict. If any
   call's hops are ambiguous (`ambiguous_hop_calls` > 0), gate 2 passes only if V's lower
   bound passes both with and without the larger plausible cost of those calls.
4. Compute the sensitivity views: recorded (lab) cost; §5e gateway-infra as failure; warm
   prefix; cold on switch.
   If a view would change the verdict, say so. It does not change the verdict.
5. Secondary measures (§4).
6. An independent recomputation from scratch, without seeing the first numbers, as in
   B109.

### 7.3 Validity rules and what INCONCLUSIVE means

The result is **INCONCLUSIVE** if any of these holds:

- A's success in the analysed run is outside 45–75%;
- more than 10% of specs are excluded. Exclusions include §5a/§6.7 infra, rows not run under
  full isolation (§9 item 3a), and **rows check.py flagged for manual review
  (`manual_review` non-empty) that have no `manual_verdict` yet**: such a row is not
  evaluable, so its spec is excluded from all three arms, like infra, and counted on its
  own line. The rules mirror DevFoundry's scorer: a flagged row succeeds only when
  `validation_attempt1`, `scripted_check` and `manual_verdict` are all `passed`;
  `manual_verdict: failed` fails it; any other value on a flagged row refuses the file; a
  stray `manual_verdict` on an unflagged row is ignored. In the trial (§6.2), exclusions are
  reported only as an unlabelled total, never by arm or spec, so D's and B's flags stay
  sealed;
- any row has `attempt_count` above 1 (the one-attempt rule, §3);
- more than 5% of D's calls have an advisor fallback of `timeout` or `error`;
- the gates fall in neither the pass nor the fail region (§4);
- the owner stopped the run early on budget.

**INCONCLUSIVE means the data can't decide.** It is not a pass and not a fail. Nothing
changes: the production default stays as it is and B111 stays parked. Any extension (more
specs, more seeds) needs a new owner decision and budget, recorded here first. It is never
automatic.

**A constraint violation stops the study.** A call served outside the app's feasible set,
or by a non-on-prem endpoint, or under a floor, is a product bug, not a result. Since the
2027-01-01 amendment that includes any `inkling-2-mini` call in a study app (the arm sets
are §2.1's: qwen38-cheap-b109 and glm-5.3-flash only). The run
stops at once, and it is reported and fixed before anything resumes.

---

## 8. Risks and what would invalidate the result

- **Two-tier lab.** Capable is mid, not frontier. That understates both what escalation
  could gain and what it costs.
- **Floors off is not production.** Production would floor some calls to mid. The
  counterfactual (§2.3) reports how many; the verdict is about escalation, not the floor.
- **Prices are operator-entered.** The costs, V and k scale with them. The $20 per failed
  task is the owner's figure; the break-even value lets a reader apply their own.
- **Cached input is estimated.** Neither GLM nor qwen reports cached tokens (§5.2); the
  §6.1 item 6 GLM restart would change that and is the owner's call. Estimates are upper
  bounds on the prefix and are labelled.
- **Cross-arm cache warming.** Arms of one spec run back to back on shared servers, so one
  arm can warm another's prefix cache. It does not move recorded cost; it can move latency
  and measured cached tokens. The random arm order spreads it.
- **Calibration bias.** Choosing specs by A's outcome would favour D. §3 forbids it.
- **Load.** If D escalates more on hard tasks, prompts grow on glm-5.3-flash, and B119's
  detector queue and concurrent production traffic can slow sessions. For now
  glm-5.3-flash carries only study traffic; an occasional owner-approved opencode GLM
  batch is possible and will be announced beforehand, and any overlap with a window is
  logged as a load deviation. opencode's usual traffic runs on inkling-2-mini, not a study
  model. §5g reports all non-study traffic. *Superseded (2026-12-29):* with inkling as the
  capable model, opencode shared it during windows.
- **Study prices are a modelling choice.** The $10/$10 for glm-5.3-flash is its
  operator-entered lab price, not a measured cost of running it. V and k depend on it. The
  recorded-cost view (equal to the primary with GLM, §5.1) and the break-even value let a
  reader apply their own. *Superseded (2026-12-29):* the same $10/$10 was then applied to
  inkling, whose own lab price was $1/$1.
- **The capable model's runaway repetition** (`output_truncated`) is treated as part of the
  capable model wherever it serves, as in B109.
- **Mid-run changes would invalidate the run:** a RouteForge deploy, a change to
  DevFoundry's attempt path (§6.3), a model-server restart, a price change, or an app policy edit. Any one of them voids the affected
  windows.
- **The manual-review flag is a tripwire, not a gate.** Settled in DevFoundry 6fa905370: it flags 5 of the 38 B121 references (IR-13, IR-14, CI-03, CI-12, CAL-01), so expect roughly one row in eight per arm to need a blind verdict, given on the evening of each window day. It does not catch a mutation reached only through a read alias (`d = cat._skus; d.clear()`): failing closed on every read of a watched name flagged about half the genuine references, which the 10% exclusion rule cannot absorb. The impact is small, because no hidden test uses `in` on Catalog, so a forged Catalog membership cannot turn a failing hidden test into a pass. Hidden tests decide pass or fail.
- **Old commits on the task remote.** The CI remote (a private repo with a neutral name) was force-replaced once to remove compiled files that embedded a build path naming the study. The old commits are referenced by no branch or tag, but GitHub serves them by SHA, and its repository Events API lists each force-push's before/after SHAs. An agent could reach them only with GitHub API access through its workspace credential. They reveal the study name, not the arms or any fix. Mitigation: the setup credential check confirms the workspace credential reads only this repository and that workspace egress allows git traffic, not the GitHub API.
- **A forged hidden-test result.** A patch runs in-process with the hidden-test runner, so it could in principle write its own pass. The check.py name scan only trips on suspicious code; it is not a boundary. Item 3a (DevFoundry F-1230) isolates the result before any scoring, and blind manual review remains the backstop.
- **Budget truncation.** A run stopped on a cap may be underpowered.
- **The agent can read its own token.** The bound token reaches the agent's shell as
  `DEVFOUNDRY_RF_TOKEN` (as in B109), and `GET /v1/token` returns `application_id`, which
  names the arm. Hiding the id would not hide the arm: the cap amount and the serving
  model (B is always glm-5.3-flash) reveal it too. Scoring blindness, the sealed key and neutral
  titles, is unaffected. **Accepted, with two tripwires.** Any attempt they flag scores only
  with a blind manual verdict.
  - *Primary:* RouteForge's token self-read log (B155). DevFoundry never calls
    `/v1/token`, so any self-read with a B121 token inside an attempt window flags that
    attempt, however the agent wrote the command.
  - *Secondary:* DevFoundry's `token_probe` column (DevFoundry 3ba258a9c). It scans event
    previews for `DEVFOUNDRY_RF_TOKEN` or `/v1/token`. Previews are truncated, so split
    strings, base64 or a plain `env`/`printenv` dump can get past it.
- **Egress cutoff covers attempts and validation, not environment qualification builds**
  (DevFoundry BUG-259, low). `b121-stockroom` has no setup steps, so the study is
  unaffected. Adding setup steps to the environment would change `definition_sha256` and
  require re-qualification anyway (§6.3).
- **Other CI branches are visible.** An agent that runs `git branch -a` sees the remote's
  other `ci/*` branches. That reveals that other CI tasks exist, but not the study, its arms,
  or any fix. B109 was the same.
- **One attempt per spec,** and model output is not deterministic. The bootstrap covers
  spec-to-spec variation, not run-to-run.
- **Scope.** One coding agent, one harness, Switchyard alpha. The verdict covers this
  version and this workload only.

---

## 9. Open items for DevFoundry

Reviewed by DevFoundry 2026-12-28. Items 1, 3, 4, 6 (including the §6.7 amendment), 8, 9,
12 and 13 are accepted.

1. Bind arms A, D and B in the runner and export to the new B121 tokens; confirm the export
   is unchanged apart from the arm list. **Accepted.**
2. Supply about 100 harder specs with hidden tests, and run calibration to A ≈ 50–70%,
   adjusting the generator and never selecting single specs. **Answer:** specs come from
   DevFoundry's generator. Calibration rounds need lab time, so they wait for the owner's
   schedule confirmation.
3. Confirm both check.py false-positive fixes are in before calibration. **Accepted, and
   done** in DevFoundry commits 9439c4fc6 and fb1a5c9f3. `tests/` is restored to the base
   commit before the hidden run, and the scan reads file content after the patch is
   applied. Hardened further in 7322a9ed1: changed files outside the package are restored
   to the base before the hidden run, and every changed `.py` file must be UTF-8, free of
   control characters, parse, and use no risky name more often than its base does. All
   71 check tests pass.
3a. **Isolate the hidden-test result (DevFoundry F-1230). A precondition for calibration
   scoring.** The scan is a tripwire, not a boundary: a patch's code runs in the same process
   as the hidden-test runner, so it could in principle forge `result.json`. F-1230 runs the
   hidden tests where the patch cannot reach the result (a trusted parent with a sandboxed
   child). No calibration round or trial-slice spec is scored until F-1230 is in. Until
   then, blind manual review (item 9) is the backstop.
   **Landed** on DevFoundry main in 4411b3296: the hidden tests run in a trusted parent that
   never imports the patched package; the package runs in a bwrap child (read-only root, no
   network, no capabilities) behind a JSON channel; the verdict leaves on a private pipe; it
   fails closed without bwrap, and each result records its `isolation` mode. Known forgeries
   (a patched unittest, a forged result file, always-equal objects, a swallowing `__exit__`)
   now fail, and the 48 reference specs score as before. **Last condition:** the follow-up
   for operators on package objects against plain values (`__sub__`/`__abs__` returning 0,
   a lying `__contains__`, `== None`) lands before the first scored calibration round.
   Calibration and trial results record the `isolation` field; any row not run under full
   isolation is excluded.
   **Met (2026-12-28):** the operator follow-up landed on DevFoundry main (e3c295215, merged
   b5842b4af, third review round b3f05e0fa). In the trusted parent, comparisons with plain
   values fall back to identity, operators and conversions must return package objects, and
   `in` is decided in the parent. The 48 reference specs score as before, both isolated and
   in-process. **One documented allowance remains:** a lying `__contains__` on the three
   classes the visible suite uses (DateRange, LRUCache, Scheduler) could still forge an
   `assertIn` against them. Mitigation: check.py flags any patch that defines or changes
   `__contains__` on those classes, and every flagged patch gets a blind manual verdict
   (item 9) before it is scored.
4. Send a unique `x-routeforge-session` per spec × arm attempt and `model: "auto"` on every
   call, with no aliases. **Accepted.**
5. Confirm one attempt per spec, and identical task budgets and timeouts across arms; send
   the values. **Revised (§3):** DevFoundry sends the exact per-task budgets and timeouts
   from the B109 runner config when it binds the arms, identical across arms. If
   calibration shows timeouts dominating arm A's failures, the wall-clock timeout is raised
   for all arms together before the freeze, never per arm, and the change is recorded.
6. Confirm the §5a failure-class mapping is unchanged from B109, and accept the §6.7
   amendment (budget `no_eligible` = agent; a credential-cap 429 = infra and pause).
   **Accepted, including the amendment.**
7. Say whether the runner can read each token's remaining cap before every spec (§6.7). If
   not, the operator checks between windows. **Revised (§6.7):** RouteForge adds
   `GET /v1/token` (B154). The runner reads it before each spec and stops the arm cleanly
   when `remaining_usd` is below that spec's worst-case reservation. B154 must be live in
   the lab before the trial slice, or the operator-between-windows fallback applies.
8. Report only A's success and per-arm cost after the trial slice; keep D's and B's verdicts
   sealed. **Accepted.**
9. Provide reviewer time for blind manual verdicts, with the sealed-key procedure.
   **Accepted.**
10. Agree the lab windows (20–30 h in total) and the go / starting now / done pings, and
    say whether other DevFoundry lab traffic runs during windows. **Revised (§6.3):**
    DevFoundry's opencode acceptance batches may keep running during windows (read-only
    console views on inkling-2-mini, no task submissions). **Revised 2027-01-01:** inkling
    is no longer a study model; glm-5.3-flash carries only study traffic for now, an
    occasional owner-approved opencode GLM batch is announced beforehand, and any overlap
    with a window is logged as a load deviation (§6.3). *Superseded:* from 2026-12-29 to
    2027-01-01 inkling was the capable model and this traffic shared its GPU with arms B and
    D (accepted by the owner). All other DevFoundry task submissions and deploys are frozen
    during windows. Non-study traffic is recorded in the §5g cross-traffic report. The
    windows themselves await the owner's schedule confirmation.
11. *Obsolete from 2026-12-29 (GLM no longer used); open again after the 2027-01-01 revert:
    GLM's redeployment does not report cached tokens (§6.1 item 6).* Approve or decline the glm
    `--enable-prompt-tokens-details` restart (it also needs the owner), and confirm whether
    the cheap qwen server reports cached tokens. **Answer:**
    the glm restart is the owner's call, and DevFoundry has no objection if it happens
    before calibration. Whether the cheap qwen server reports cached tokens is checked at
    setup by reading `cached_prompt_tokens` on one call.
12. Record and send the generator seed and the model sampling settings for every arm.
    **Accepted.**
13. Include per-session start and end times in the export, for the §5g report.
    **Accepted.**
