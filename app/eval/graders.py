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
        return 1.0 if _answers_match(final_answer_text(text), spec.expected) else 0.0
    raise ValueError(f"unknown grader kind: {spec.kind}")


# --- final_answer ----------------------------------------------------------

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
# "ANSWER: x", optionally bolded ("**ANSWER:** x", "**Final answer**: x").
_ANSWER_LINE_RE = re.compile(r"^[ \t>*_#-]*(?:final[ \t]+)?answer[ \t*_]*:[ \t*_]*(.*?)[ \t]*$",
                             re.IGNORECASE | re.MULTILINE)
_BOXED_RE = re.compile(r"\\boxed\{(.*)\}")
# A number, optionally with a currency sign, thousands separators and a
# trailing unit word or two ("42 crates", "$1,250").
_NUMBER_ANSWER_RE = re.compile(r"^\$?([-+]?\d[\d,]*(?:\.\d+)?)(?:\s+[a-z][a-z ]*)?$")
_PLAIN_NUMBER_RE = re.compile(r"^[-+]?\d+(?:\.\d+)?$")


def final_answer_text(text: str) -> str:
    """The answer a reply commits to: the content of its last `ANSWER:` line
    (reasoning inside `<think>...</think>` ignored), else its last non-empty
    line, else ''. Deterministic; no model involved."""
    body = _THINK_RE.sub("", text)
    found = _ANSWER_LINE_RE.findall(body)
    if found:
        return found[-1]
    lines = [ln for ln in body.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def normalize_answer(answer: str) -> str:
    """Case, spacing and wrapping are not part of an answer: lower-case,
    unwrap `\\boxed{}`, strip markdown emphasis, code ticks, quotes, angle
    brackets and a
    trailing full stop, collapse whitespace, and drop spaces next to commas
    (so "Alder, Birch" == "alder,birch" and "[3, 8]" == "[3,8]")."""
    s = answer.strip()
    boxed = _BOXED_RE.search(s)
    if boxed:
        s = boxed.group(1)
    s = s.strip().strip("*_`\"'<> ").rstrip(".").strip().strip("*_`\"'<> ")
    s = re.sub(r"\s+", " ", s.lower())
    return re.sub(r"\s*,\s*", ",", s)


def _answers_match(answer: str, expected: str) -> bool:
    got, want = normalize_answer(answer), normalize_answer(expected)
    if _PLAIN_NUMBER_RE.match(want):
        m = _NUMBER_ANSWER_RE.match(got)
        if m is None:
            return False
        try:
            return float(m.group(1).replace(",", "")) == float(want)
        except ValueError:
            return False
    return got == want
