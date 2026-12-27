"""Content guard config model and parser.

Pure validation over the stored per-app ``content_guard`` dict. No registry
lookups here: whether a model slug exists is checked where the registry is
available. Errors carry a reason code only, never the offending value.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Any, Literal

import regex

from app.policy.recognizers import _REDOS_PROBES

GuardMode = Literal["off", "monitor", "enforce"]
#: B133: what a flagged category does. No per-category `off` (design D7).
CategoryAction = Literal["monitor", "enforce"]
CATEGORY_ACTIONS = ("monitor", "enforce")
CONTENT_GUARD_MODES_ALL = ("off", "monitor", "enforce")
#: Strictness order of guard modes and actions; the ceiling raises along it.
MODE_RANK = {"off": 0, "monitor": 1, "enforce": 2}

MAX_RULES = 50
MAX_RULE_VALUE = 200
MAX_POLICY = 4000
MAX_JUDGE_CATEGORIES = 32
MAX_BLOCK_CATEGORIES = 64
MAX_CODE_LEN = 64
MAX_CATEGORY_ACTIONS = 64
#: Judge fallback sentinels; never a declarable judge category.
RESERVED_JUDGE_CATEGORIES = frozenset({"policy", "unknown"})
DEFAULT_MIN_SCORE = 0.5
REGEX_TIMEOUT_S = 0.05

_SLUG = regex.compile(r"^[a-z0-9_-]{1,64}$")
_TOP_KEYS = {"mode", "scan", "on_oversize", "deterministic", "classifier", "judge",
             "check_output", "category_actions"}
#: B131: the key an app's guard uses to reference a deployment preset. Never a
#: parser key, so a preset body cannot itself name a preset (no nesting).
PRESET_KEY = "preset"
#: A category name an earlier release reported for a `sequence_classifier`'s
#: generic top label. Stored configs may still name it; it is read as its
#: readable replacement so such a config keeps matching (never a silent unblock).
LEGACY_CATEGORIES = {"label_1": "malicious"}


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
    #: The RECOGNISED declared categories: never a reserved sentinel.
    categories: tuple[str, ...]
    #: What the prompt lists: the stored declaration as written (a stored v1
    #: row may still name a reserved sentinel; the prompt stays as v1 sent it).
    #: Empty = same as `categories`.
    prompt_categories: tuple[str, ...] = ()

    @property
    def declared(self) -> bool:
        """Did the operator declare categories at all (reserved ones count)?"""
        return bool(self.categories or self.prompt_categories)


@dataclass(frozen=True)
class GuardConfig:
    mode: GuardMode
    scan: Literal["new_turn", "all"]
    on_oversize: Literal["block", "allow"]
    rules: tuple[GuardRule, ...]
    classifier: ClassifierCfg | None
    judge: JudgeCfg | None
    check_output: bool = False
    #: B133: sorted `(category, action)` pairs. Empty = v1 (every category
    #: uses `mode`).
    category_actions: tuple[tuple[str, CategoryAction], ...] = ()
    #: Upgrade safety: a STORED judge declared a reserved sentinel (`policy`,
    #: `unknown`; legal at v1). It was dropped from the recognised set, so the
    #: config still runs; `compile_policy` records `reserved_category` so a
    #: new WRITE of it is refused.
    reserved_dropped: bool = False

    @property
    def has_layers(self) -> bool:
        return bool(self.rules) or self.classifier is not None or self.judge is not None

    def action_for(self, categories) -> str:
        """The action for a layer that flagged `categories` (design D9): the
        strictest of their per-category actions, a category the map does not
        name taking `mode`. No categories at all takes `mode`."""
        actions = dict(self.category_actions)
        picked = [actions.get(c, self.mode) for c in categories] or [self.mode]
        return max(picked, key=MODE_RANK.__getitem__)

    @property
    def fails_closed(self) -> bool:
        """Does a guard error refuse the request (design D10)? Yes when the
        guard has ANY enforce obligation -- `mode` enforce or one enforce
        category -- since an error cannot tell whether that category is
        present. `off` never runs, so never fails closed."""
        if self.mode == "off":
            return False
        return self.mode == "enforce" or any(
            a == "enforce" for _, a in self.category_actions)


def canonical_json(raw: dict, *, total: bool = False) -> str:
    """Sorted-key JSON, stable across key order, for hashing.

    Strict by default (raises on a non-JSON value). ``total=True`` never
    raises: non-JSON values are stringified, and a dict whose keys cannot be
    sorted falls back to ``repr`` -- for callers that must not fail, such as
    ``AppPolicyView.version()`` under ``compile_policy``."""
    if not total:
        return json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    try:
        return json.dumps(raw, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return repr(raw)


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
    cats = list(dict.fromkeys(LEGACY_CATEGORIES.get(c, c) for c in cats))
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
    cats = tuple(_slug(c) for c in cats)
    # The judge's fallback sentinels: `policy` (anything, when none declared)
    # and `unknown` (an undeclared answer). A declared one would make the
    # fallback indistinguishable from a real category (B133 review). On READ
    # they are dropped from the recognised set -- an answer naming one then
    # reads as `unknown` (closed: stricter, never laxer) -- so a stored v1 row
    # keeps serving; the WRITE is refused via `reserved_dropped`.
    if set(cats) & RESERVED_JUDGE_CATEGORIES:
        kept = tuple(c for c in cats if c not in RESERVED_JUDGE_CATEGORIES)
        return JudgeCfg(model, policy, kept, prompt_categories=cats)
    return JudgeCfg(model, policy, cats)


def _parse_category_actions(v: Any) -> tuple[tuple[str, CategoryAction], ...]:
    if not isinstance(v, dict):
        raise GuardConfigError("bad_shape")
    if len(v) > MAX_CATEGORY_ACTIONS:
        raise GuardConfigError("too_many_categories")
    out: list[tuple[str, CategoryAction]] = []
    for cat, action in v.items():
        # Keys are exact, case-sensitive category codes (classifier codes such
        # as `S1` are case-significant). Padding is refused, so two keys can
        # never name the same category after trimming.
        if (not isinstance(cat, str) or not cat or len(cat) > MAX_CODE_LEN
                or cat != cat.strip()):
            raise GuardConfigError("bad_category_action")
        if action not in CATEGORY_ACTIONS:
            raise GuardConfigError("bad_category_action")
        out.append((LEGACY_CATEGORIES.get(cat, cat), action))
    # A legacy key and its replacement may both be present: keep the stricter action.
    merged: dict[str, CategoryAction] = {}
    for cat, action in out:
        if cat not in merged or MODE_RANK[action] > MODE_RANK[merged[cat]]:
            merged[cat] = action
    return tuple(sorted(merged.items()))


def resolve_guard_preset(raw: Any, presets: Any) -> tuple[Any, str | None]:
    """B131: expand an app guard's `preset` reference. Returns the merged
    config dict and the preset name (None when there is no reference; the
    value is then returned unchanged, so v1 configs never reach a merge).

    Merge is top-level and shallow (design, precedence rung 2): an app key
    replaces the preset's key whole. Raises ``GuardConfigError`` with
    ``bad_preset`` (the name is not a slug) or ``unknown_preset`` (no such
    preset on this deployment)."""
    if not isinstance(raw, dict) or PRESET_KEY not in raw:
        return raw, None
    name = raw[PRESET_KEY]
    if not isinstance(name, str) or not _SLUG.fullmatch(name):
        raise GuardConfigError("bad_preset")
    if not isinstance(presets, dict) or not isinstance(presets.get(name), dict):
        raise GuardConfigError("unknown_preset")
    merged = dict(presets[name])
    merged.update({k: v for k, v in raw.items() if k != PRESET_KEY})
    return merged, name


def missing_preset_refs(rows, presets: Any) -> dict[str, list[str]]:
    """B131 startup check (design D5): `{preset_name: [app_id, ...]}` for every
    stored app guard that references a preset this deployment no longer
    defines. `rows` is `(app_id, stored content_guard)` pairs. Those apps fail
    closed per request; this only makes the cause visible."""
    known = set(presets) if isinstance(presets, dict) else set()
    out: dict[str, list[str]] = {}
    for app_id, raw in rows:
        if not isinstance(raw, dict) or PRESET_KEY not in raw:
            continue
        name = raw[PRESET_KEY]
        if isinstance(name, str) and name in known:
            continue
        out.setdefault(str(name), []).append(str(app_id))
    return {k: sorted(v) for k, v in sorted(out.items())}


def reserved_category_refs(rows) -> list[str]:
    """Upgrade check: app ids whose stored guard's judge declares a reserved
    sentinel (`policy` / `unknown`, legal at v1). They still serve -- the
    sentinel is dropped from the recognised set -- but the next write of the
    guard is refused, so the operator should fix them."""
    out = []
    for app_id, raw in rows:
        judge = raw.get("judge") if isinstance(raw, dict) else None
        cats = judge.get("categories") if isinstance(judge, dict) else None
        if isinstance(cats, list) and any(c in RESERVED_JUDGE_CATEGORIES for c in cats
                                          if isinstance(c, str)):
            out.append(str(app_id))
    return sorted(out)


def raise_guard_to(cfg: GuardConfig, floor: str) -> GuardConfig:
    """B131: raise `cfg`'s mode and every per-category action to at least
    `floor` (raise-only, design D11). `off` returns `cfg` itself."""
    rank = MODE_RANK.get(floor, MODE_RANK["enforce"])
    if rank == 0:
        return cfg
    up = lambda m: m if MODE_RANK[m] >= rank else floor  # noqa: E731
    return replace(cfg, mode=up(cfg.mode),
                   category_actions=tuple((c, up(a)) for c, a in cfg.category_actions))


def screen_guard_regexes(cfg: GuardConfig) -> None:
    """Timed ReDoS screen of every ``regex`` rule; raises
    ``GuardConfigError("regex_too_slow")``. WRITE PATH ONLY (called from
    ``validate_effective``): it reads the clock, so its answer can vary with
    load, and the compiler must stay static. Stored patterns are bounded at
    request time by the per-match timeout instead."""
    for rule in cfg.rules:
        if rule.kind != "regex":
            continue
        for probe in _REDOS_PROBES:
            try:
                rule.pattern.search(probe, timeout=REGEX_TIMEOUT_S)
            except TimeoutError:
                raise GuardConfigError("regex_too_slow") from None


#: Parse memo, keyed by canonical JSON: ``compile_policy`` runs several times
#: per request, and recompiling up to 50 regexes each time is wasted work.
#: Values are the (frozen, shareable) ``GuardConfig`` or the error reason.
_PARSE_CACHE_MAX = 256
_PARSE_CACHE: OrderedDict[str, GuardConfig | str] = OrderedDict()
_PARSE_LOCK = threading.Lock()


def parse_guard_config(raw: dict | None) -> GuardConfig | None:
    """Validate and compile a stored ``content_guard`` dict. None in, None out.

    Static: shape and regex compilation only, no clock (the ReDoS screen is
    ``screen_guard_regexes``). Memoised by canonical JSON in a bounded LRU; a
    value that is not JSON-serialisable is parsed uncached."""
    if raw is None:
        return None
    try:
        key = canonical_json(raw)
    except (TypeError, ValueError):
        return _parse_uncached(raw)
    with _PARSE_LOCK:
        hit = _PARSE_CACHE.get(key)
        if hit is not None:
            _PARSE_CACHE.move_to_end(key)
    if hit is None:
        try:
            hit = _parse_uncached(raw)
        except GuardConfigError as exc:
            hit = exc.reason
        with _PARSE_LOCK:
            _PARSE_CACHE[key] = hit
            _PARSE_CACHE.move_to_end(key)
            while len(_PARSE_CACHE) > _PARSE_CACHE_MAX:
                _PARSE_CACHE.popitem(last=False)
    if isinstance(hit, str):
        raise GuardConfigError(hit)
    return hit


def _parse_uncached(raw: Any) -> GuardConfig:
    raw = _obj(raw, _TOP_KEYS)
    mode = raw.get("mode")
    if mode not in ("off", "monitor", "enforce"):
        raise GuardConfigError("bad_mode")
    scan = raw.get("scan", "all")
    on_oversize = raw.get("on_oversize", "block")
    if scan not in ("new_turn", "all") or on_oversize not in ("block", "allow"):
        raise GuardConfigError("bad_shape")
    rules = _parse_rules(raw["deterministic"]) if raw.get("deterministic") is not None else ()
    classifier = _parse_classifier(raw["classifier"]) if raw.get("classifier") is not None else None
    judge = _parse_judge(raw["judge"]) if raw.get("judge") is not None else None
    check_output = raw.get("check_output", False)
    if not isinstance(check_output, bool):
        raise GuardConfigError("bad_shape")
    category_actions = (_parse_category_actions(raw["category_actions"])
                        if raw.get("category_actions") is not None else ())
    cfg = GuardConfig(mode, scan, on_oversize, rules, classifier, judge, check_output,
                      category_actions,
                      reserved_dropped=bool(judge is not None and judge.prompt_categories))
    if mode != "off" and not cfg.has_layers:
        raise GuardConfigError("no_layers")
    return cfg
