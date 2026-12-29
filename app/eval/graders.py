"""Graders for FeasibleRouteBench (spec §4.1).

A grader scores a completion's text against an expected answer, in `[0, 1]`.
This slice's five kinds are all 0/1 (no partial credit): `exact` (string
equality after stripping whitespace), `contains` (case-insensitive
substring), `regex` (full-match on stripped text), `json_schema` (the text
parses as JSON and validates against the schema), `numeric` (the first
number found in the text is within `tol` of `expected`), and `final_answer`
(the answer on the reply's last `ANSWER:` line -- else its last non-empty
line -- equals `expected` after normalisation; numerically when `expected`
is a number). `final_answer` lets a reply show its working: `numeric` reads
the *first* number, so a correct reply that shows working scores 0 under it.

Offline harness code only -- never imported by the serving path.
"""
from __future__ import annotations

import json
import re
from typing import Literal

import jsonschema
from pydantic import BaseModel, PrivateAttr

_NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")


class GraderSpec(BaseModel):
    """How one case is graded. `expected`'s shape depends on `kind`: a
    string for exact/contains/regex, a JSON Schema dict for json_schema, a
    number for numeric."""

    kind: Literal["exact", "contains", "regex", "json_schema", "numeric", "final_answer"]
    expected: str | dict | float
    tol: float = 0.0
    # A literal answer known to score 1.0 against this grader. Required for
    # `regex`/`json_schema` (spec §5.1): those graders match a pattern or
    # schema, not a literal value, so the simulated backend (Task 3) has
    # nothing to return for `u < q` without one. `compile_grader` validates
    # it actually passes. Unused (optional) for exact/contains/numeric,
    # where `str(expected)` always passes and doubles as the simulated
    # answer.
    sample: str | None = None

    # Compiled by `compile_grader` at suite-load time so `grade()` never
    # recompiles per case. Never set directly by callers.
    _compiled_regex: re.Pattern[str] | None = PrivateAttr(default=None)


def compile_grader(spec: GraderSpec) -> None:
    """Validate `spec` and prepare its load-time state, in place.

    Raises `ValueError` -- the case loader wraps this into `SuiteError` with
    the offending case's id -- on:
    - `expected` of the wrong shape for `kind`;
    - an unparseable `regex` pattern;
    - an invalid `json_schema` document;
    - a `regex`/`json_schema` grader with no `sample`, or a `sample` that
      does not itself score 1.0 against the grader (spec §5.1: the
      simulated backend needs a literal answer it can hand back).
    """
    if spec.kind in ("exact", "contains", "regex", "final_answer"):
        if not isinstance(spec.expected, str):
            raise ValueError(
                f"grader kind {spec.kind!r} requires a string expected value")
    if spec.kind == "regex":
        try:
            spec._compiled_regex = re.compile(spec.expected)
        except re.error as exc:
            raise ValueError(f"invalid regex: {exc}") from exc
    elif spec.kind == "json_schema":
        if not isinstance(spec.expected, dict):
            raise ValueError(
                "grader kind 'json_schema' requires a dict (JSON Schema) expected value")
        try:
            jsonschema.Draft202012Validator.check_schema(spec.expected)
        except jsonschema.exceptions.SchemaError as exc:
            raise ValueError(f"invalid json schema: {exc}") from exc
    elif spec.kind == "numeric":
        if isinstance(spec.expected, bool) or not isinstance(spec.expected, (int, float)):
            raise ValueError("grader kind 'numeric' requires a numeric expected value")

    if spec.kind in ("regex", "json_schema"):
        if spec.sample is None:
            raise ValueError(
                f"grader kind {spec.kind!r} requires a 'sample' answer that "
                "passes its own grader")
        if grade(spec, spec.sample) < 1.0:
            raise ValueError(
                f"grader kind {spec.kind!r} 'sample' does not pass its own grader")


def grade(spec: GraderSpec, text: str) -> float:
    """Score `text` against `spec`. `spec` must already have gone through
    `compile_grader` (the loader does this for every case)."""
    if spec.kind == "exact":
        return 1.0 if text.strip() == spec.expected.strip() else 0.0
    if spec.kind == "contains":
        return 1.0 if spec.expected.lower() in text.lower() else 0.0
    if spec.kind == "regex":
        pattern = spec._compiled_regex or re.compile(spec.expected)
        return 1.0 if pattern.fullmatch(text.strip()) else 0.0
    if spec.kind == "json_schema":
        try:
            instance = json.loads(text)
        except json.JSONDecodeError:
            return 0.0
        try:
            jsonschema.validate(instance=instance, schema=spec.expected)
        except jsonschema.exceptions.ValidationError:
            return 0.0
        return 1.0
    if spec.kind == "numeric":
        match = _NUMBER_RE.search(text)
        if match is None:
            return 0.0
        value = float(match.group())
        return 1.0 if abs(value - float(spec.expected)) <= spec.tol else 0.0
    if spec.kind == "final_answer":
        return grade_reply(spec, text)[0]
    raise ValueError(f"unknown grader kind: {spec.kind}")


# --- final_answer ----------------------------------------------------------

#: Why `grade_reply` failed a reply without comparing it: the reply stops inside
#: an unclosed `<think>` block, or the backend said it stopped at the token limit.
#: Either way any `ANSWER:` line in it is a draft, never a committed answer --
#: and truncation correlates with high effort, so a draft scored as an answer
#: would bias exactly the arm an effort sweep measures.
TRUNCATED_REASONING = "truncated_reasoning"
TRUNCATED_OUTPUT = "truncated_output"

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_THINK_OPEN_RE = re.compile(r"<think>", re.IGNORECASE)
_THINK_CLOSE_RE = re.compile(r"</think>", re.IGNORECASE)
# "ANSWER: x", optionally bolded ("**ANSWER:** x", "**Final answer**: x").
_ANSWER_LINE_RE = re.compile(r"^[ \t>*_#-]*(?:final[ \t]+)?answer[ \t*_]*:[ \t*_]*(.*?)[ \t]*$",
                             re.IGNORECASE | re.MULTILINE)
_TEXT_WRAP_RE = re.compile(r"\\(?:text|mathrm|textbf)\{([^{}]*)\}")
# A number, optionally with a currency sign, thousands separators in groups of
# three, and at most one trailing unit word ("42 crates", "$1,250").
_NUMBER_ANSWER_RE = re.compile(
    r"^\$?([-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?: [a-z]+)?$")
_PLAIN_NUMBER_RE = re.compile(r"^[-+]?\d+(?:\.\d+)?$")


def _strip_reasoning(text: str) -> str | None:
    """`text` without its reasoning, or None when the reply ends inside an
    unclosed `<think>` block. A reply whose template dropped the opening tag
    (`reasoning...</think>answer`) keeps only what follows the last
    `</think>`."""
    body = _THINK_RE.sub("", text)
    if _THINK_OPEN_RE.search(body):
        return None
    closes = list(_THINK_CLOSE_RE.finditer(body))
    return body[closes[-1].end():] if closes else body


def final_answer_text(text: str) -> str:
    """The answer a reply commits to: the content of its last `ANSWER:` line
    (or, when that line is empty, the next non-empty line), else its last
    non-empty line, else ''. Reasoning in `<think>...</think>` is ignored; a
    reply that ends inside an unclosed `<think>` commits to nothing ('').
    Deterministic; no model involved."""
    body = _strip_reasoning(text)
    if body is None:
        return ""
    found = list(_ANSWER_LINE_RE.finditer(body))
    if found:
        last = found[-1]
        if last.group(1).strip(" \t*_`"):
            return last.group(1)
        after = [ln for ln in body[last.end():].splitlines() if ln.strip()]
        return after[0] if after else ""
    lines = [ln for ln in body.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def grade_reply(spec: GraderSpec, text: str,
                finish_reason: str | None = None) -> tuple[float, str | None]:
    """`(score, reason)` for a `final_answer` grader. `reason` is None when the
    answer was compared, else `truncated_reasoning` (an unclosed `<think>`)
    or `truncated_output` (`finish_reason == "length"`): both score 0.0
    whatever the text holds. Callers that know the backend's
    `finish_reason` should pass it; `grade` cannot."""
    if finish_reason == "length":
        return 0.0, TRUNCATED_OUTPUT
    if _strip_reasoning(text) is None:
        return 0.0, TRUNCATED_REASONING
    return (1.0 if _answers_match(final_answer_text(text), spec.expected) else 0.0), None


def _unbox(s: str) -> str:
    """The content of the last `\\boxed{...}`, braces balanced; `s` if none."""
    start = s.rfind("\\boxed{")
    if start < 0:
        return s
    i, depth = start + len("\\boxed{"), 1
    for j in range(i, len(s)):
        depth += {"{": 1, "}": -1}.get(s[j], 0)
        if depth == 0:
            return s[i:j]
    return s


def _clean(answer: str) -> str:
    s = _TEXT_WRAP_RE.sub(r"\1", _unbox(answer.strip()))
    s = s.replace("\u2212", "-")
    s = s.strip().strip("*_`\"'<> ").rstrip(".").strip().strip("*_`\"'<> ")
    return re.sub(r"\s+", " ", s.lower())


def normalize_answer(answer: str) -> str:
    """Case, spacing and wrapping are not part of an answer: lower-case,
    unwrap `\\boxed{}` and `\\text{}`, strip markdown emphasis, code ticks,
    quotes, angle brackets and a trailing full stop, read a unicode minus as
    `-`, collapse whitespace, and drop spaces next to commas (so
    "Alder, Birch" == "alder,birch" and "[3, 8]" == "[3,8]")."""
    return re.sub(r"\s*,\s*", ",", _clean(answer))


def _answers_match(answer: str, expected: str) -> bool:
    want = normalize_answer(expected)
    if _PLAIN_NUMBER_RE.match(want):
        # Numeric: comma spacing is kept, so "1, 250" is not read as 1250.
        m = _NUMBER_ANSWER_RE.match(_clean(answer))
        if m is None:
            return False
        return float(m.group(1).replace(",", "")) == float(want)
    return normalize_answer(answer) == want
