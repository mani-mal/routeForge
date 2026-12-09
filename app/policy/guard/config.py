"""Content guard config model and parser.

Pure validation over the stored per-app ``content_guard`` dict. No registry
lookups here: whether a model slug exists is checked where the registry is
available. Errors carry a reason code only, never the offending value.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal

import regex

from app.policy.recognizers import _REDOS_PROBES

GuardMode = Literal["off", "monitor", "enforce"]

MAX_RULES = 50
MAX_RULE_VALUE = 200
MAX_POLICY = 4000
MAX_JUDGE_CATEGORIES = 32
MAX_BLOCK_CATEGORIES = 64
MAX_CODE_LEN = 64
DEFAULT_MIN_SCORE = 0.5
REGEX_TIMEOUT_S = 0.05

_SLUG = regex.compile(r"^[a-z0-9_-]{1,64}$")
_TOP_KEYS = {"mode", "scan", "on_oversize", "deterministic", "classifier", "judge"}


class GuardConfigError(ValueError):
    """Invalid content guard config. ``reason`` is a stable code; no content."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class GuardRule:
    id: str
    kind: Literal["keyword", "regex"]
    value: str
    category: str
    pattern: regex.Pattern


@dataclass(frozen=True)
class ClassifierCfg:
    model: str
    block_categories: tuple[str, ...]
    min_score: float


@dataclass(frozen=True)
class JudgeCfg:
    model: str
    policy: str
    categories: tuple[str, ...]


@dataclass(frozen=True)
class GuardConfig:
    mode: GuardMode
    scan: Literal["new_turn", "all"]
    on_oversize: Literal["block", "allow"]
    rules: tuple[GuardRule, ...]
    classifier: ClassifierCfg | None
    judge: JudgeCfg | None

    @property
    def has_layers(self) -> bool:
        return bool(self.rules) or self.classifier is not None or self.judge is not None


def canonical_json(raw: dict) -> str:
    """Sorted-key JSON, stable across key order, for hashing."""
    return json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _slug(v: Any) -> str:
    if not isinstance(v, str) or not _SLUG.fullmatch(v):
        raise GuardConfigError("bad_slug")
    return v


def _obj(v: Any, allowed: set[str]) -> dict:
    if not isinstance(v, dict) or not set(v) <= allowed:
        raise GuardConfigError("bad_shape")
    return v


def _str(v: Any) -> str:
    if not isinstance(v, str) or not v.strip():
        raise GuardConfigError("bad_shape")
    return v


def _parse_rules(block: Any) -> tuple[GuardRule, ...]:
    block = _obj(block, {"rules"})
    raw_rules = block.get("rules", [])
    if not isinstance(raw_rules, list):
        raise GuardConfigError("bad_shape")
    if len(raw_rules) > MAX_RULES:
        raise GuardConfigError("too_many_rules")
    rules: list[GuardRule] = []
    seen: set[str] = set()
    for r in raw_rules:
        r = _obj(r, {"id", "kind", "value", "category"})
        if set(r) != {"id", "kind", "value", "category"}:
            raise GuardConfigError("bad_shape")
        kind = r["kind"]
        if kind not in ("keyword", "regex"):
            raise GuardConfigError("bad_shape")
        value = _str(r["value"])
        if len(value) > MAX_RULE_VALUE:
            raise GuardConfigError("rule_value_too_long")
        rid, cat = _slug(r["id"]), _slug(r["category"])
        try:
            if kind == "keyword":
                pat = regex.compile(regex.escape(value), regex.IGNORECASE)
            else:
                pat = regex.compile(value)
        except regex.error:
            raise GuardConfigError("bad_regex") from None
        if rid in seen:
            raise GuardConfigError("duplicate_rule_id")
        seen.add(rid)
        if kind == "regex":
            for probe in _REDOS_PROBES:
                try:
                    pat.search(probe, timeout=REGEX_TIMEOUT_S)
                except TimeoutError:
                    raise GuardConfigError("regex_too_slow") from None
        rules.append(GuardRule(rid, kind, value, cat, pat))
    return tuple(rules)


def _parse_classifier(block: Any) -> ClassifierCfg:
    block = _obj(block, {"model", "block_categories", "min_score"})
    model = _str(block.get("model"))
    cats = block.get("block_categories", [])
    if not isinstance(cats, list):
        raise GuardConfigError("bad_shape")
    if len(cats) > MAX_BLOCK_CATEGORIES:
        raise GuardConfigError("too_many_categories")
    for c in cats:
        if not isinstance(c, str) or not c or len(c) > MAX_CODE_LEN:
            raise GuardConfigError("bad_shape")
    score = block.get("min_score", DEFAULT_MIN_SCORE)
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise GuardConfigError("bad_min_score")
    if not 0.0 <= float(score) <= 1.0:
        raise GuardConfigError("bad_min_score")
    return ClassifierCfg(model, tuple(cats), float(score))


def _parse_judge(block: Any) -> JudgeCfg:
    block = _obj(block, {"model", "policy", "categories"})
    model = _str(block.get("model"))
    policy = _str(block.get("policy"))
    if len(policy) > MAX_POLICY:
        raise GuardConfigError("policy_too_long")
    cats = block.get("categories", [])
    if not isinstance(cats, list):
        raise GuardConfigError("bad_shape")
    if len(cats) > MAX_JUDGE_CATEGORIES:
        raise GuardConfigError("too_many_categories")
    return JudgeCfg(model, policy, tuple(_slug(c) for c in cats))


def parse_guard_config(raw: dict | None) -> GuardConfig | None:
    """Validate and compile a stored ``content_guard`` dict. None in, None out."""
    if raw is None:
        return None
    raw = _obj(raw, _TOP_KEYS)
    mode = raw.get("mode")
    if mode not in ("off", "monitor", "enforce"):
        raise GuardConfigError("bad_mode")
    scan = raw.get("scan", "new_turn")
    on_oversize = raw.get("on_oversize", "block")
    if scan not in ("new_turn", "all") or on_oversize not in ("block", "allow"):
        raise GuardConfigError("bad_shape")
    rules = _parse_rules(raw["deterministic"]) if raw.get("deterministic") is not None else ()
    classifier = _parse_classifier(raw["classifier"]) if raw.get("classifier") is not None else None
    judge = _parse_judge(raw["judge"]) if raw.get("judge") is not None else None
    cfg = GuardConfig(mode, scan, on_oversize, rules, classifier, judge)
    if mode != "off" and not cfg.has_layers:
        raise GuardConfigError("no_layers")
    return cfg
