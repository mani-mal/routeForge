# RouteForge arXiv paper review

**Manuscript** — *RouteForge: Testing and Replaying Policy-Constrained LLM Routing*, 33-page draft  
**Reviewed** — November 28, 2026  
**Verdict** — Revise before submitting. The evidence supports a systems preprint on testing and replaying policy-constrained routing. The current draft needs a corrected artifact reference and tighter claims about what the experiments measured.

The paper has a clear contribution. RouteForge filters endpoints against application policy before routing, tests the policy compiler, and replays routing decisions from released records. The compiler tests found two fail-open defects. The evaluation also reports limitations that matter in practice, including a benchmark that could not distinguish model quality and replay that lost endpoint fidelity during outages. Those findings give the paper substance.

## Changes before submission

### 1. Pin the two-author manuscript and its artifacts

**Section 11 and arXiv metadata.** The cited `arxiv-v4` tag points to an earlier single-author draft. The reviewed PDF matches the two-author revision introduced in commit `1d1a7c5`. After making the paper edits, create a new immutable tag and put that tag in Section 11 and the arXiv metadata. Identify the archived software revisions used for the experiments within the artifact README so the paper revision and experimental builds are easy to identify. [Source at arxiv-v4](https://github.com/mani-mal/routeForge/blob/arxiv-v4/docs/research/paper/main.tex) · [Two-author revision](https://github.com/mani-mal/routeForge/commit/1d1a7c582ea1817008288003c717f85b46eeb415)

### 2. Correct what the replay matched

**Abstract, Section 5, and Table 8.** The **3,611 of 3,611** agreement was for admission decisions replayed under the **original policy**. The abstract attributes that agreement to a proposed policy. Final serving-endpoint agreement fell to **82.1%** in one outage-affected run. The **180 versus 178** comparison is one comparison across runs using the same synthetic workload generator. [Replay script and results](https://github.com/mani-mal/routeForge/tree/arxiv-v4/docs/research/data/paper-revision)

**Suggested abstract wording**

> Replay under the original policy reproduced all 3,611 recorded admission decisions across four runs. Final serving-endpoint agreement fell to 82.1% in one outage-affected run. In a subsequent run using the same synthetic workload generator, 178 requests were routed to cloud endpoints, compared with a replay estimate of 180.

**Traffic description.** Qualify the abstract’s statement that all traffic was synthetic. Section 8.2 includes records from one real coding-agent session.

### 3. Distinguish the residency check from the full dispatch contract

**Sections 2 and 6.2.** The released records support **zero cloud attempts among 945 recorded attempts for 987 requests restricted to on-premises endpoints**. Section 2 says Section 6 checks the full dispatch contract, while the live check reported in the paper covers residency. The exported `eligible` field comes from the first scoring decision and cannot establish the entire policy-eligible set at each attempt.

I also checked all **3,657 recorded attempts** across the four runs against policy-eligible sets rebuilt from the released configuration snapshots. Every attempted endpoint was in the corresponding reconstructed set. If you add this result, describe it as a snapshot-based membership check and include the procedure in the artifact so readers can reproduce it. [Outcome-record implementation](https://github.com/mani-mal/routeForge/blob/arxiv-v4/app/apps/outcomes.py) · [Released replay data and scripts](https://github.com/mani-mal/routeForge/tree/arxiv-v4/docs/research/data/paper-revision)

### 4. Specify the detector denominator and benchmark outcomes

| Location | Revision |
|---|---|
| Section 6.2 and Table 7 | State that the detector check covers **1,756 served requests with matching client logs**. The 43 pre-dispatch rejections are outside that denominator. All **479 matched requests with planted identifiers** triggered at least one entity flag. This is a request-level result on the generated workload. [Detector script](https://github.com/mani-mal/routeForge/blob/arxiv-v4/docs/research/data/paper-revision/replay_and_detector.py) |
| Abstract and Section 6.5 | Replace “when every model answered correctly” with “all **738 completed calls** passed the grader, and **18 calls** failed.” Keep the **6.7–6.8×** result and identify it as a cost ratio on this suite using the stated prices. The completed calls were at the grader’s ceiling, so the experiment provides little evidence about comparative model quality. [Benchmark matrices](https://github.com/mani-mal/routeForge/tree/arxiv-v4/docs/research/data/live-dgx-lab-2026-10-09-extended-suite) |

### 5. Align two implementation claims with the code

- **Section 3, remediation hints.** Limit the claim about preserving security requirements to the structured conflicting-core hints. The separate endpoint-level message can suggest widening the allowed region list or clearing the retention requirement. [Conflicting-core hints](https://github.com/mani-mal/routeForge/blob/arxiv-v4/app/policy/core.py) · [Endpoint-level hints](https://github.com/mani-mal/routeForge/blob/arxiv-v4/app/policy/feasible.py)
- **Section 8.4, trajectory expiry.** A stored observation expires after its configured lifetime. A repeat detection can skip renewal while the existing observation has at least half its lifetime left. Describe expiry in terms of stored observations and this renewal rule. [Trajectory store](https://github.com/mani-mal/routeForge/blob/arxiv-v4/app/policy/trajectory.py)

Use past tense when describing the measured length-based router and healthy-endpoint replay. Current `main` also supports an optional NVIDIA Switchyard tier advisor and can replay recorded breaker states and endpoint failures. The paper can report the historical results using their archived configurations. [Switchyard configuration](https://github.com/mani-mal/routeForge/blob/main/app/config/schema.py) · [Replay update](https://github.com/mani-mal/routeForge/pull/204)

## Writing and submission readiness

The measured sections read like an engineering study. Keep the concrete failures and their measured effects. Section 9 would benefit most from a cut. Keep the procurement example, the proposed permission rule, and a short account of what still needs testing. Move the schema and detailed experiment designs to an appendix. Give the abstract more room for the compiler, benchmark, and replay results. [SMARt paper](https://link.springer.com/article/10.1007/s10846-026-02413-w) · [Bounded autonomy paper](https://link.springer.com/article/10.1007/s10846-026-02467-w)

I found no fabricated references among the entries I checked. If the authors used generative AI significantly in preparing the work, disclose that use accurately under arXiv’s author policy. [arXiv author policy](https://info.arxiv.org/help/moderation/index.html)

The manuscript’s planned primary category, **`cs.SE`**, fits the focus on software design, testing, and evaluation. Submit the corrected LaTeX source bundle and check arXiv’s generated preview. The existing source bundle compiled locally to 33 pages. [arXiv category taxonomy](https://arxiv.org/category_taxonomy) · [arXiv submission instructions](https://info.arxiv.org/help/submit/index.html)

## Verification scope

- Compared the uploaded PDF with the repository’s two-author revision and checked the version cited by the manuscript.
- Rebuilt the LaTeX bundle locally and ran **93 focused tests** against the archived implementation.
- Reproduced Table 8’s replay results and checked the benchmark matrices and recorded attempts.
- Verified the live results from released logs and configuration snapshots. The live experiments were not rerun.

A harder benchmark would support a follow-up on better model selection. The revised paper can stand on its compiler testing, eligibility-aware evaluation, and replay results.
