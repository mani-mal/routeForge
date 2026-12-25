# Reference

Field, endpoint, and metric lookup — not narrative how-to. **Verified against
HEAD 2026-09-11.** This is where the [operator](../guides/README.md) and
[application-developer](../guides/README.md) reading paths in `guides/` send
you second, once you need the exact shape of a field or endpoint rather than
the walkthrough.

| Doc | Contents |
|---|---|
| [`api-reference.md`](api-reference.md) | The OpenAI-compatible `/v1/chat/completions` wire contract — request/response fields, auth, examples. |
| [`per-app-config.md`](per-app-config.md) | Every per-application policy knob (`policy_mode`, `pii_detection`, `pii_entity_denylist`, `pii_score_threshold`, `pii_exempt_patterns`, `stream_mode`) and its effective-value rules. |
| [`content-guard.md`](content-guard.md) | The per-app content guard (step 2): the three layers, `monitor`/`enforce`, placement, fail-closed behaviour, classifier protocols, cost accounting, response shapes, worked configs. |
| [`routing-observability.md`](routing-observability.md) | `/metrics` Prometheus exporter and the `sp.candidates` / `sp.routing_policy_version` trace attributes. |
| [`routing-outcomes.md`](routing-outcomes.md) | The `routing_outcomes` / `outcome_feedback` tables (P2b-2): content-free per-request outcome rows + local feedback scores: statuses, columns, workload tagging, feedback linkage, `GET /admin/outcomes/export`, retention, and the `outcomes:` config switch. |
| [`roster-advisor.md`](roster-advisor.md) | The offline model-roster advisor (B84): dominated endpoints within an eligibility class, price/latency/error drift, shadow-trial candidates. Recommendations only; inputs, rulings, limits. |
| [`switchyard-integration.md`](switchyard-integration.md) | The optional NVIDIA Switchyard dependency contract (B100): ownership boundary, separation rule, install, the `switchyard:` routing config block, `SWITCHYARD_*` lint codes, supported versions, upgrade playbook. |
| [`quality-calibration.md`](quality-calibration.md) | Offline, human-approved quality calibration (P2b-3): the estimator, the replay diff, `scripts/quality_recommend.py`, the `recommendation.json` format, the `/admin/quality/calibrations` API, precedence and refresh, and the served-arm/no-exploration caveats. |

See [`../guides/README.md`](../guides/README.md) for the task-oriented docs
these support.
