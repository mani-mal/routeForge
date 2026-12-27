"""`--from-run DIR`: replay a recorded live bench run offline (B67 item 5,
branch 2; design §3.5, §3.6).

A live run's directory already holds everything the scoring needs: the
graded, costed sweep rows (`matrix.jsonl`), each successful answer's recorded
confidence (`confidences.jsonl`), the run stamp (`run.json`: suite and
endpoint-file digests, the case clock, the temperature the confidences were
recorded at) and the per-case summary (`metrics.json`: the eligible set each
case was swept over and the number of model calls that sweep made). This
module loads and cross-checks those four files and refuses a directory that
is missing a file or is inconsistent with itself, with the suite, or with the
endpoint file -- naming what is wrong. Nothing is guessed: a run that cannot
be replayed exactly is not replayed at all.

It also holds the two harness stand-ins the replay runs the real pipeline
with, so that no model can be called:

- `TripwireBackend`: the backend of a replay. `generate` (and
  `generate_stream`) RAISE and count the attempt; the runner turns any count
  into an integrity error (exit 2). A replay that tried to call a model is a
  bug, never a silent extra call.
- `CaptureGateway`: wraps the real gateway. In capture mode it records the
  post-compression token count the pipeline hands the gateway -- the figure a
  live sweep read off its compression trace record -- and stops the request
  there, before any backend is reached. Outside capture mode it delegates to
  the real gateway (whose backend is the tripwire), so an empty case's
  refusal probe runs exactly as it did live.

Content-free throughout: case ids, slugs, numbers and enums. Offline harness
code only -- never imported by the serving path.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path

from app.eval.oracle import MatrixRow

#: The files a replayable run directory must hold.
REQUIRED_FILES = ("run.json", "matrix.jsonl", "confidences.jsonl", "metrics.json")
#: The keys of a `matrix.jsonl` line of the ordinary sweep (`runner._sweep_one`).
MATRIX_KEYS = frozenset({
    "case_id", "endpoint", "served", "quality", "passed", "cost_usd", "latency_ms",
    "prompt_tokens", "cached_prompt_tokens", "error", "error_class",
    "counts_unhealth", "failure_latency_ms"})
#: `--keep-text` adds this one; a replay drops it (its outputs stay content-free).
TEXT_KEY = "text"
CONFIDENCE_KEYS = frozenset({"case_id", "endpoint", "answer_confidence",
                             "answer_confidence_source"})
#: Recorded sources a replay accepts (`escalation.REPLAYABLE_SOURCES`; restated
#: here so this module imports nothing but the oracle's row type).
REPLAYABLE_SOURCES = ("logprob", "default")


class ReplayError(ValueError):
    """The run directory cannot be replayed: a load error (exit 1)."""


def serving_stamp(settings) -> dict:
    """`run.json`'s `serving` block (fix round 1, I1): the effective
    deployment detector (`serving.pii_detection` after any env override) and
    a digest of the serving keys that act before the gateway -- the detector
    and `context_optimization` -- which decide risk, redaction and the token
    count the router scores."""
    detector = settings.serving.pii_detection
    co = settings.serving.context_optimization.model_dump(mode="json")
    digest = hashlib.sha256(json.dumps({"pii_detection": detector,
                                        "context_optimization": co},
                                       sort_keys=True).encode()).hexdigest()
    return {"pii_detection": detector, "pre_gateway_digest": digest[:16]}


def check_serving_stamp(run: "RecordedRun", now: dict) -> bool:
    """Refuse a replay whose detector or pre-gateway serving keys differ
    from the recorded run's (`ReplayError`, naming the values). Returns
    whether the recorded run carries the stamp at all: a run that predates
    it cannot be checked here (the runner's `choices.jsonl` guard covers it)."""
    recorded = run.run.get("serving")
    if recorded is None:
        return False
    for key in ("pii_detection", "pre_gateway_digest"):
        if recorded.get(key) != now[key]:
            raise ReplayError(
                f"--from-run {run.path}: serving.{key} is {now[key]!r} now but the "
                f"recorded run's is {recorded.get(key)!r} (recorded "
                f"{recorded}, now {now}); a different detector or context-optimization "
                "config is not a replay of what the live run scored (set "
                "SP_PII_DETECTION / serving.yaml to the recorded values)")
    return True


class ReplayCallError(RuntimeError):
    """A replay tried to call a model: an integrity error (exit 2)."""


class CaptureStop(Exception):
    """Raised by `CaptureGateway` in capture mode, after recording the token
    count, so the request never reaches a backend."""


class TripwireBackend:
    """A replay's backend: every model call raises and is counted."""

    def __init__(self) -> None:
        self.calls = 0

    def set_case(self, case, index: int) -> None:   # noqa: ARG002 -- the runner's seam
        return None

    async def generate(self, model, *args, **kwargs):
        self.calls += 1
        raise ReplayCallError(f"--from-run makes no model call, but generate was called "
                              f"for {model!r}")

    def generate_stream(self, model, *args, **kwargs):
        self.calls += 1
        raise ReplayCallError(f"--from-run makes no model call, but generate_stream was "
                              f"called for {model!r}")


class CaptureGateway:
    """The real gateway behind a capture switch (see the module doc)."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.capture = False
        self.tokens_after: int | None = None

    async def run(self, ctx, messages, tokens_after, *args, **kwargs):
        if self.capture:
            self.tokens_after = tokens_after
            raise CaptureStop()
        return await self._inner.run(ctx, messages, tokens_after, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


@dataclass(frozen=True)
class RecordedRun:
    """A recorded live run, loaded and cross-checked (`load_recorded_run`)."""

    path: str
    run: dict
    #: case id -> its `matrix.jsonl` lines, in recorded (sweep) order.
    lines: dict[str, tuple[dict, ...]]
    #: (case id, endpoint) -> `(answer_confidence, answer_confidence_source)`.
    confidences: dict[tuple[str, str], tuple[float, str]]
    #: case id -> the number of model calls the recorded sweep made for it.
    calls: dict[str, int]
    temperature: float

    def eligible(self, case_id: str) -> list[str]:
        """The endpoints the recorded sweep called for `case_id`, sorted."""
        return sorted(line["endpoint"] for line in self.lines.get(case_id, ()))


def matrix_row(line: dict) -> MatrixRow:
    """The `MatrixRow` a recorded `matrix.jsonl` line stands for -- the same
    fields `runner._sweep_one` built it from."""
    return MatrixRow(case_id=line["case_id"], endpoint=line["endpoint"],
                     quality=line["quality"], passed=line["passed"],
                     cost_usd=line["cost_usd"], latency_ms=line["latency_ms"],
                     error=line["error"], counts_unhealth=line["counts_unhealth"],
                     failure_latency_ms=line["failure_latency_ms"],
                     error_class=line["error_class"])


def _read_json(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReplayError(f"{path}: cannot be read as JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise ReplayError(f"{path}: expected a JSON object")
    return doc


def _read_jsonl(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReplayError(f"{path}: {exc}") from exc
    for n, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            line = json.loads(raw)
        except ValueError as exc:
            raise ReplayError(f"{path} line {n}: not JSON: {exc}") from exc
        if not isinstance(line, dict):
            raise ReplayError(f"{path} line {n}: expected a JSON object")
        out.append(line)
    return out


def _is_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def load_recorded_run(path: str, *, suite_hash: str, endpoints_hash: str,
                      seconds_per_case: float, suite_ids: list[str],
                      case_ids: list[str]) -> RecordedRun:
    """Load the run directory `path` and check it against itself and against
    this replay's inputs. `suite_ids` are the suite's case ids; `case_ids`
    the cases the replay scores (all of them, or a held-out subset). Every refusal is a
    `ReplayError` naming the file and what is wrong:

    - a missing directory or any of `REQUIRED_FILES`;
    - a run that is not live (`run.json` `mode`): a simulated run's answers
      are simulated draws and it records no confidences;
    - no `confidence` block in `run.json` (recorded before B67 item 5);
    - a `suite_hash`, `endpoints_hash` or `seconds_per_case` other than this
      replay's;
    - a `matrix.jsonl` line with unknown or missing keys, an `--efforts` row,
      a repeated `(case, endpoint)` or a case not in the suite;
    - a `confidences.jsonl` line for a row that errored or does not exist, a
      successful row with no confidence line, a source other than `logprob` /
      `default` or a figure outside [0, 1] (the replay never guesses one), or
      counts that disagree with `run.json`'s `confidence` block;
    - a `metrics.json` case whose eligible set is not the set of endpoints it
      has rows for, or a replayed case the recorded run did not sweep."""
    root = Path(path)
    if not root.is_dir():
        raise ReplayError(f"--from-run {path}: not a directory")
    for name in REQUIRED_FILES:
        if not (root / name).is_file():
            hint = (" (recorded before confidences were recorded, or not a --live run)"
                    if name == "confidences.jsonl" else "")
            raise ReplayError(f"--from-run {path}: no {name}{hint}")
    run = _read_json(root / "run.json")
    mode = run.get("mode")
    if mode == "simulated":
        raise ReplayError(f"--from-run {path}: a simulated run; its answers are simulated "
                          "draws and it records no confidences, so only a --live run can "
                          "be replayed")
    if mode != "live":
        raise ReplayError(f"--from-run {path}: run.json mode {mode!r} is not 'live'")
    block = run.get("confidence")
    if (not isinstance(block, dict) or not _is_number(block.get("temperature"))
            or not block["temperature"] > 0 or not isinstance(block.get("rows"), int)
            or not isinstance(block.get("sources"), dict)):
        raise ReplayError(f"--from-run {path}: run.json has no valid `confidence` block "
                          "(temperature, rows, sources)")
    for key, mine, label in (("suite_hash", suite_hash, "--suite"),
                             ("endpoints_hash", endpoints_hash, "--endpoints")):
        if run.get(key) != mine:
            raise ReplayError(f"--from-run {path}: run.json {key} {run.get(key)!r} is not "
                              f"this {label} file's ({mine!r}); replay with the files the "
                              "run was recorded with")
    recorded_spc = run.get("seconds_per_case")
    if not _is_number(recorded_spc) or float(recorded_spc) != float(seconds_per_case):
        raise ReplayError(f"--from-run {path}: --seconds-per-case {seconds_per_case!r} is "
                          f"not the recorded run's {recorded_spc!r}")

    suite = set(suite_ids)
    lines: dict[str, list[dict]] = {}
    seen: set[tuple[str, str]] = set()
    for n, line in enumerate(_read_jsonl(root / "matrix.jsonl"), start=1):
        keys = set(line) - {TEXT_KEY}
        if "effort" in line:
            raise ReplayError(f"{root / 'matrix.jsonl'} line {n}: an --efforts row; the "
                              "ordinary sweep matrix holds none")
        if keys != MATRIX_KEYS:
            raise ReplayError(f"{root / 'matrix.jsonl'} line {n}: keys "
                              f"{sorted(keys ^ MATRIX_KEYS)} unexpected or missing")
        key = (line["case_id"], line["endpoint"])
        if key in seen:
            raise ReplayError(f"{root / 'matrix.jsonl'} line {n}: case {key[0]!r}, endpoint "
                              f"{key[1]!r} appears twice")
        seen.add(key)
        lines.setdefault(line["case_id"], []).append(line)

    metrics = _read_json(root / "metrics.json")
    summaries = metrics.get("cases")
    if not isinstance(summaries, list):
        raise ReplayError(f"{root / 'metrics.json'}: no `cases` list")
    calls: dict[str, int] = {}
    for summary in summaries:
        case_id = summary.get("case_id") if isinstance(summary, dict) else None
        if not isinstance(case_id, str) or not isinstance(summary.get("calls"), int):
            raise ReplayError(f"{root / 'metrics.json'}: a `cases` entry without a case_id "
                              "and an int `calls`")
        recorded = sorted(line["endpoint"] for line in lines.get(case_id, ()))
        if summary.get("eligible_post") != recorded:
            raise ReplayError(f"--from-run {path}: case {case_id!r} was swept over "
                              f"{summary.get('eligible_post')!r} (metrics.json) but "
                              f"matrix.jsonl has rows for {recorded!r}")
        calls[case_id] = summary["calls"]
    for case_id in lines:
        if case_id not in calls:
            raise ReplayError(f"--from-run {path}: matrix.jsonl has rows for case "
                              f"{case_id!r}, which metrics.json does not list")
        if case_id not in suite:
            raise ReplayError(f"--from-run {path}: matrix.jsonl has rows for case "
                              f"{case_id!r}, which is not a case of this replay's suite")
    missing = [c for c in case_ids if c not in calls]
    if missing:
        raise ReplayError(f"--from-run {path}: case {missing[0]!r} was not swept in the "
                          "recorded run")

    ok = {(line["case_id"], line["endpoint"])
          for case_lines in lines.values() for line in case_lines if line["error"] is None}
    confidences: dict[tuple[str, str], tuple[float, str]] = {}
    counts: dict[str, int] = {}
    conf_path = root / "confidences.jsonl"
    for n, line in enumerate(_read_jsonl(conf_path), start=1):
        if set(line) != CONFIDENCE_KEYS:
            raise ReplayError(f"{conf_path} line {n}: keys {sorted(set(line))} are not "
                              f"{sorted(CONFIDENCE_KEYS)}")
        key = (line["case_id"], line["endpoint"])
        if key not in ok:
            raise ReplayError(f"{conf_path} line {n}: case {key[0]!r}, endpoint {key[1]!r} "
                              "has no successful matrix.jsonl row")
        if key in confidences:
            raise ReplayError(f"{conf_path} line {n}: case {key[0]!r}, endpoint {key[1]!r} "
                              "appears twice")
        conf, source = line["answer_confidence"], line["answer_confidence_source"]
        if source not in REPLAYABLE_SOURCES or not _is_number(conf) \
                or not 0.0 <= conf <= 1.0:
            raise ReplayError(f"{conf_path} line {n}: case {key[0]!r}, endpoint {key[1]!r}: "
                              f"confidence {conf!r} with source {source!r}; a replay needs "
                              f"a figure in [0, 1] from {list(REPLAYABLE_SOURCES)} and "
                              "never guesses one")
        confidences[key] = (float(conf), source)
        counts[source] = counts.get(source, 0) + 1
    unrecorded = sorted(ok - set(confidences))
    if unrecorded:
        case_id, endpoint = unrecorded[0]
        raise ReplayError(f"{conf_path}: case {case_id!r}, endpoint {endpoint!r} succeeded "
                          "but has no recorded confidence")
    if len(confidences) != block["rows"] or dict(sorted(counts.items())) != dict(
            sorted(block["sources"].items())):
        raise ReplayError(f"{conf_path}: {len(confidences)} line(s) by source "
                          f"{dict(sorted(counts.items()))} disagree with run.json's "
                          f"confidence block {block}")
    return RecordedRun(path=str(root), run=run,
                       lines={k: tuple(v) for k, v in lines.items()},
                       confidences=confidences, calls=calls,
                       temperature=float(block["temperature"]))
