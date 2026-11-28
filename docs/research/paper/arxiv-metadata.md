# arXiv metadata — paste these into the submission wizard

All fields are plain text (arXiv does not render LaTeX).

## Title

RouteForge: Testing and Replaying Policy-Constrained LLM Routing

(Earlier draft title: "Eligibility-Constrained LLM Routing: When the Candidate Pool Is a Per-Request Variable". The title above matches `\title` in main.tex.)

## Authors

Mani Malarvannan, Srini Ramaswamy

(The PDF byline reads "Mani Malarvannan", CDW, mani.malarvannan@cdw.com; and "Srini Ramaswamy,
Ph.D.", DNRS.ai, USA, srini@computer.org. arXiv's author field takes names only; enter them in
this order, comma-separated.)

## Abstract

An LLM gateway that serves several applications over on-premises and cloud endpoints must decide which endpoints may receive a request before it chooses among them. We present RouteForge, a self-hosted, OpenAI-compatible gateway that computes this eligible set for every request from operator-declared application policy, endpoint declarations and detected sensitive content, and rejects the request when the set is empty. We study three things around it. First, enforcement: a property-based harness for the policy compiler found two fail-open defects, and in two live runs with cloud endpoints none of the 945 outbound attempts made for the 987 requests confined to on-premises compute went to a cloud endpoint. Second, evaluation: on a benchmark whose oracle credits only eligible endpoints, all 738 completed calls passed the grader and 18 calls failed; at that ceiling the length-based router's cost was 6.7 to 6.8 times that of the cheapest eligible endpoint on this suite, at the stated prices. Third, replay: re-running recorded, content-free routing decisions under the original policy reproduced all 3,611 recorded admission decisions across four live runs, while final serving-endpoint agreement fell to 82.1% in one outage-affected run. In a subsequent run from the same synthetic workload generator, 178 requests were routed to cloud endpoints, compared with a replay estimate of 180. All traffic is synthetic except the records of one real coding-agent session. We also show a restriction lost when an agent compacts its context, and a prototype that carries detector-derived placement restrictions across related calls. Finally, building on the SMARt managed-autonomy framework, we outline a design, not implemented or evaluated, that extends eligibility to a task's governance state, routes by calibrated suitability inside the eligible set, and replays changes to expert-defined invariant anchors.

## Categories

- Primary: cs.SE (Software Engineering) — the contribution is a system plus its compiler
  testing, evaluation harness and replay tooling.
- Cross-lists: cs.DC (Distributed, Parallel, and Cluster Computing), cs.CR (Cryptography and
  Security)

## Comments

33 pages, 1 figure, 18 tables. Code and data: https://github.com/mani-mal/routeForge (tag arxiv-v5)

## Optional fields — leave blank

- Report number: blank
- Journal reference: blank
- DOI: blank
- MSC class: blank
- ACM class (optional): C.2.4; D.2.5; K.6.5

## License

arXiv non-exclusive license (default) unless you want a Creative Commons license. The paper
license is irrevocable for the posted version and is separate from the code license in the
repository.
