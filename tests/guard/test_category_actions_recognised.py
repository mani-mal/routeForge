"""B133 (security review, round 3): a relaxing per-category action applies only
to a CLEAN, RECOGNISED category. `unknown` anywhere in the unfiltered verdict,
a bare `unsafe` chunk inside a multi-chunk merge, and the judge's fallback
category (`policy`, used for anything undeclared) never relax."""
import asyncio

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.errors import ContentBlocked, ContentGuardUnavailable
from app.models import GuardLayerResult, Message
from app.policy.guard.config import parse_guard_config
from app.policy.guard.guard import ContentGuard, layer_action
from app.policy.guard.judge_prompt import POLICY_CATEGORY
from tests.guard.test_orchestrator import REG, FakeBackend, _ctx, _settings

RANK = {"monitor": 1, "enforce": 2}


def _guard(backend, **kw):
    return ContentGuard(_settings(**kw), REG, backend)


def _in(g, cfg, text):
    return asyncio.run(g.evaluate(cfg, _ctx(), [Message(role="user", content=text)],
                                  detector=None))


def _refused(g, cfg, text):
    with pytest.raises((ContentBlocked, ContentGuardUnavailable)) as ei:
        _in(g, cfg, text)
    return ei.value.record


# --- 1. unknown in the unfiltered verdict -------------------------------------

def test_unknown_alongside_filtered_category_is_closed():
    # block_categories [S1] filters the action set down to S1 (monitor); the
    # verdict ALSO carried an unrecognised code -> closed.
    cfg = parse_guard_config({
        "mode": "monitor", "classifier": {"model": "lg", "block_categories": ["S1"]},
        "category_actions": {"S1": "monitor", "violence": "enforce"}})
    rec = _refused(_guard(FakeBackend({"lg": "unsafe\nS1,BOGUS"})), cfg, "text")
    assert rec.layers[-1].action == "enforce"


def test_layer_action_reads_unfiltered_categories():
    cfg = parse_guard_config({
        "mode": "monitor", "classifier": {"model": "lg", "block_categories": ["S1"]},
        "category_actions": {"S1": "monitor", "violence": "enforce"}})
    res = GuardLayerResult(layer="classifier", outcome="block",
                           categories=["S1", "unknown"])
    assert layer_action(cfg, res) == "enforce"


# --- 2. bare unsafe chunk in a multi-chunk merge ---------------------------------

class PerChunk(FakeBackend):
    """Answers `unsafe\\nS1` for chunks containing MARK_A, bare `unsafe`
    for chunks containing MARK_B, else safe."""

    async def generate(self, model, messages, price, tier, hint, tools=None,
                       tool_choice=None, params=None):
        text = " ".join((m.content or "") for m in messages)
        self.answers = {model: ("unsafe\nS1" if "MARKA" in text
                                else "unsafe" if "MARKB" in text else "safe")}
        return await super().generate(model, messages, price, tier, hint)


def test_bare_unsafe_chunk_recorded_as_unknown_and_closed():
    text = "MARKA " + "x " * 1500 + " MARKB"
    cfg = parse_guard_config({
        "mode": "monitor", "classifier": {"model": "lg"},
        "category_actions": {"S1": "monitor", "violence": "enforce"}})
    rec = _refused(_guard(PerChunk(), max_chars=1000), cfg, text)
    cl = rec.layers[-1]
    assert "S1" in cl.categories and "unknown" in cl.categories
    assert cl.action == "enforce"


# --- 3. the judge's fallback category ----------------------------------------------

def _judge_cfg(categories, actions):
    raw = {"mode": "monitor", "category_actions": actions,
           "judge": {"model": "judge-m", "policy": "No weapons."}}
    if categories is not None:
        raw["judge"]["categories"] = categories
    return parse_guard_config(raw)


ACTIONS = {"weapons": "monitor", POLICY_CATEGORY: "monitor", "violence": "enforce"}


@pytest.mark.parametrize("returned", [
    POLICY_CATEGORY, "drugs", None, "WEAPONS"])
def test_declared_judge_categories_fallback_is_closed(returned):
    # Declared [weapons]: anything else (the fallback, undeclared, null, wrong
    # case -- all of which the parser maps to `policy`) is unknown -> closed,
    # even with an explicit `policy: monitor` entry.
    cat = "null" if returned is None else f'"{returned}"'
    b = FakeBackend({"judge-m": f'{{"verdict":"block","category":{cat}}}'})
    rec = _refused(_guard(b), _judge_cfg(["weapons"], ACTIONS), "text")
    assert rec.layers[-1].action == "enforce"


def test_declared_judge_category_is_relaxed():
    b = FakeBackend({"judge-m": '{"verdict":"block","category":"weapons"}'})
    rec = _in(_guard(b), _judge_cfg(["weapons"], ACTIONS), "text")
    assert rec.verdict == "allow" and rec.would_block
    assert rec.layers[-1].category_actions == {"weapons": "monitor"}


def test_undeclared_judge_policy_honours_explicit_entry():
    b = FakeBackend({"judge-m": '{"verdict":"block","category":"anything"}'})
    rec = _in(_guard(b), _judge_cfg(None, ACTIONS), "text")
    assert rec.verdict == "allow" and rec.layers[-1].action == "monitor"


def test_undeclared_judge_policy_defaults_closed():
    b = FakeBackend({"judge-m": '{"verdict":"block","category":"anything"}'})
    cfg = _judge_cfg(None, {"violence": "enforce"})
    rec = _refused(_guard(b), cfg, "text")
    assert rec.layers[-1].action == "enforce"


# --- property: never more lenient than the mode unless clean + recognised + mapped -

CODES = ["S1", "S2", "unknown", "BOGUS", "weapons", POLICY_CATEGORY, "drugs",
         "violence", "oversize"]


@st.composite
def _cases(draw):
    layer = draw(st.sampled_from(["deterministic", "classifier", "judge"]))
    mode = draw(st.sampled_from(["monitor", "enforce"]))
    actions = draw(st.dictionaries(st.sampled_from(CODES), st.sampled_from(
        ["monitor", "enforce"]), max_size=6))
    raw = {"mode": mode, "category_actions": actions or None,
           "deterministic": {"rules": [{"id": "r", "kind": "keyword", "value": "q",
                                        "category": "violence"}]}}
    block_cats = draw(st.lists(st.sampled_from(["S1", "S2"]), max_size=2, unique=True))
    raw["classifier"] = {"model": "lg", "block_categories": block_cats}
    judge_cats = draw(st.one_of(st.none(), st.lists(st.sampled_from(
        ["weapons", "drugs"]), min_size=1, max_size=2, unique=True)))
    raw["judge"] = {"model": "judge-m", "policy": "p"}
    if judge_cats is not None:
        raw["judge"]["categories"] = judge_cats
    cfg = parse_guard_config(raw)
    outcome = draw(st.sampled_from(["block", "block", "oversize", "error"]))
    cats = draw(st.lists(st.sampled_from(CODES), max_size=3, unique=True))
    error = draw(st.sampled_from([None, None, "timeout"]))
    res = GuardLayerResult(layer=layer, outcome=outcome, categories=cats, error=error)
    return cfg, res


def _recognised(cfg, res, cat) -> bool:
    """Independent oracle: is `cat` a clean, recognised category for its layer?"""
    if cat == "unknown":
        return False
    if res.layer == "classifier":
        return cat != "oversize"
    if res.layer == "judge":
        declared = cfg.judge.categories
        return cat in declared if declared else cat == POLICY_CATEGORY
    return True


def _expected(cfg, res) -> str:
    explicit = dict(cfg.category_actions)
    closed = "enforce" if cfg.fails_closed else "monitor"
    if res.outcome == "error" or res.error is not None or "unknown" in res.categories:
        return closed
    if res.outcome == "oversize":
        return explicit.get("oversize", closed)
    relevant = list(res.categories)
    if res.layer == "classifier" and cfg.classifier.block_categories:
        relevant = [c for c in relevant if c in cfg.classifier.block_categories] or relevant
    if not relevant or not all(_recognised(cfg, res, c) for c in relevant):
        return closed
    judge_undeclared = res.layer == "judge" and not cfg.judge.categories
    per = [explicit.get(c, closed if judge_undeclared else cfg.mode) for c in relevant]
    return max(per, key=RANK.__getitem__)


@settings(max_examples=1500, deadline=None, derandomize=True)
@given(case=_cases())
def test_never_more_lenient_than_mode_unless_clean_recognised_mapped(case):
    """The action equals an independent oracle; in particular it is more
    lenient than the app's mode ONLY when every relevant category is clean,
    recognised and explicitly mapped to that action, and it never drops below
    the fail-closed floor for an error, oversize (no explicit entry), an
    empty, unknown or unrecognised category."""
    cfg, res = case
    action = layer_action(cfg, res)
    assert action == _expected(cfg, res), (cfg.mode, dict(cfg.category_actions), res)
    if RANK[action] < RANK[cfg.mode]:
        explicit = dict(cfg.category_actions)
        assert res.outcome != "error" and res.error is None
        assert "unknown" not in res.categories
        keys = (["oversize"] if res.outcome == "oversize" else
                [c for c in res.categories
                 if not (res.layer == "classifier" and cfg.classifier.block_categories)
                 or c in cfg.classifier.block_categories] or res.categories)
        assert all(explicit.get(c) == action for c in keys)


class Mixed(FakeBackend):
    """Each classifier chunk answers from a drawn script, in call order."""

    def __init__(self, script):
        super().__init__()
        self.script = list(script)
        self.given: list[str] = []

    async def generate(self, model, messages, price, tier, hint, tools=None,
                       tool_choice=None, params=None):
        ans = self.script[len(self.given) % len(self.script)]
        self.given.append(ans)
        if ans == "ERR":
            raise RuntimeError("chunk failed")
        self.answers = {model: ans}
        return await super().generate(model, messages, price, tier, hint)


@settings(max_examples=60, deadline=None, derandomize=True)
@given(script=st.lists(st.sampled_from(
    ["safe", "unsafe\nS1", "unsafe\nS2", "unsafe", "unsafe\nBOGUS", "ERR"]),
    min_size=1, max_size=4),
    actions=st.dictionaries(st.sampled_from(["S1", "S2", "unknown"]),
                            st.sampled_from(["monitor", "enforce"]), max_size=3))
def test_multichunk_merge_never_relaxes_unclean_chunk(script, actions):
    cfg = parse_guard_config({"mode": "monitor", "classifier": {"model": "lg"},
                              "category_actions": {**actions, "violence": "enforce"}})
    b = Mixed(script)
    try:
        rec = _in(_guard(b, max_chars=1000), cfg, "w " * 1800)
        cl = rec.layers[-1]
    except (ContentBlocked, ContentGuardUnavailable) as e:
        cl = e.record.layers[-1]
    unclean = any(a in ("unsafe", "unsafe\nBOGUS", "ERR") for a in b.given)
    if unclean and cl.outcome != "allow":
        assert cl.action == "enforce", (b.given, cl)
