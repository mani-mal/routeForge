"""B133 fail-closed rule (security review): per-category actions may relax a
decision ONLY when a layer gave a clean verdict for exactly those categories.
They can never relax an error, a partial chunk failure, a deterministic regex
timeout, oversize input, or an unknown category. Input and output checks."""
import asyncio

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.errors import ContentBlocked, ContentGuardUnavailable
from app.models import GuardLayerResult, Message
from app.policy.guard.config import GuardConfigError, parse_guard_config
from app.policy.guard.guard import ContentGuard, layer_action
from tests.guard.test_orchestrator import REG, FakeBackend, _ctx, _settings

RUDE = "rude-term-q"
SLOW = {"id": "slow", "kind": "regex", "value": r"(a+)+$", "category": "violence"}
RUDE_RULE = {"id": "p", "kind": "keyword", "value": RUDE, "category": "profanity"}
# Monitor app with an enforce obligation (violence) -> fails_closed; every
# category that actually appears below is a monitor one.
ACTIONS = {"violence": "enforce", "profanity": "monitor", "S1": "monitor"}


class ChunkBackend(FakeBackend):
    """Classifier answer per CHUNK: a chunk containing ERRME raises, any other
    chunk is unsafe S1 (a monitor category)."""

    async def generate(self, model, messages, price, tier, hint, tools=None,
                       tool_choice=None, params=None):
        text = " ".join((m.content or "") for m in messages)
        if "ERRME" in text:
            self.calls.append(model)
            raise RuntimeError("chunk failed")
        return await super().generate(model, messages, price, tier, hint)


def _cfg(**kw):
    raw = {"mode": "monitor", "category_actions": ACTIONS, **kw}
    return parse_guard_config(raw)


def _guard(backend=None, **settings_kw):
    return ContentGuard(_settings(**settings_kw), REG, backend or FakeBackend())


def _in(g, cfg, text):
    return asyncio.run(g.evaluate(cfg, _ctx(), [Message(role="user", content=text)],
                                  detector=None))


def _out(g, cfg, text):
    return asyncio.run(g.evaluate_output(
        cfg, _ctx(), context="q", answer=Message(role="assistant", content=text),
        detector=None))


def _refused_in(g, cfg, text):
    with pytest.raises((ContentBlocked, ContentGuardUnavailable)) as ei:
        _in(g, cfg, text)
    return ei.value.record


def _refused_out(g, cfg, text):
    try:
        rec = _out(g, cfg, text)
    except ContentGuardUnavailable as e:
        return e.record
    assert rec.verdict == "block", rec
    return rec


# --- 1. partial chunk failure on a block result --------------------------------

LONG = ("x " * 600) + "ERRME" + (" y" * 600)   # > 1000 chars -> several chunks


def _partial_backend():
    return ChunkBackend({"lg": "unsafe\nS1"})


def test_partial_chunk_failure_carries_error_and_fails_closed_input():
    cfg = _cfg(classifier={"model": "lg"})
    rec = _refused_in(_guard(_partial_backend(), max_chars=1000), cfg, LONG)
    cl = rec.layers[-1]
    assert cl.outcome == "block" and cl.error == "RuntimeError"
    assert cl.action == "enforce"


def test_partial_chunk_failure_fails_closed_output():
    cfg = _cfg(classifier={"model": "lg"}, check_output=True)
    rec = _refused_out(_guard(_partial_backend(), max_chars=1000), cfg, LONG)
    assert rec.layers[-1].error == "RuntimeError"
    assert rec.layers[-1].action == "enforce"


# --- 2. deterministic regex timeout (error-carrying block) ----------------------

TIMEOUT_TEXT = "a" * 5000 + "! " + RUDE


def test_regex_timeout_with_monitor_hit_fails_closed_input():
    cfg = _cfg(deterministic={"rules": [SLOW, RUDE_RULE]})
    rec = _refused_in(_guard(), cfg, TIMEOUT_TEXT)
    d = rec.layers[0]
    assert d.outcome == "block" and d.error == "regex_timeout"
    assert d.action == "enforce"


def test_regex_timeout_with_monitor_hit_fails_closed_output():
    cfg = _cfg(deterministic={"rules": [SLOW, RUDE_RULE]}, check_output=True)
    rec = _refused_out(_guard(), cfg, TIMEOUT_TEXT)
    assert rec.layers[0].action == "enforce"


# --- 3. oversize ---------------------------------------------------------------

BIG = "z " * 3000                      # > 1000 x 1 chunk


def test_oversize_fails_closed_input():
    cfg = _cfg(classifier={"model": "lg"})
    rec = _refused_in(_guard(FakeBackend({"lg": "safe"}), max_chars=1000, max_chunks=1),
                      cfg, BIG)
    ov = next(l for l in rec.layers if l.outcome == "oversize")
    assert ov.action == "enforce" and ov.category_actions == {"oversize": "enforce"}


def test_oversize_fails_closed_output():
    cfg = _cfg(classifier={"model": "lg"}, check_output=True)
    rec = _refused_out(_guard(FakeBackend({"lg": "safe"}), max_chars=1000, max_chunks=1),
                       cfg, BIG)
    assert any(l.outcome == "oversize" and l.action == "enforce" for l in rec.layers)


def test_oversize_explicit_monitor_entry_is_honoured():
    cfg = _cfg(classifier={"model": "lg"},
               category_actions={**ACTIONS, "oversize": "monitor"})
    rec = _in(_guard(FakeBackend({"lg": "safe"}), max_chars=1000, max_chunks=1), cfg, BIG)
    assert rec.verdict == "allow" and rec.would_block
    ov = next(l for l in rec.layers if l.outcome == "oversize")
    assert ov.category_actions == {"oversize": "monitor"}


def test_oversize_allow_produces_no_oversize_layer():
    cfg = _cfg(classifier={"model": "lg"}, on_oversize="allow")
    rec = _in(_guard(FakeBackend({"lg": "safe"}), max_chars=1000, max_chunks=1), cfg, BIG)
    assert rec.verdict == "allow" and rec.partial
    assert all(l.outcome != "oversize" for l in rec.layers)


# --- 4. unknown category ---------------------------------------------------------

def test_unknown_category_never_relaxed_input():
    # An unsafe verdict with no recognised category: enforce when fails_closed,
    # even if the operator lists "unknown" as monitor.
    cfg = _cfg(classifier={"model": "lg"},
               category_actions={**ACTIONS, "unknown": "monitor"})
    rec = _refused_in(_guard(FakeBackend({"lg": "unsafe"})), cfg, "clean text")
    assert rec.layers[-1].action == "enforce"


def test_unknown_category_never_relaxed_output():
    cfg = _cfg(classifier={"model": "lg"}, check_output=True,
               category_actions={**ACTIONS, "unknown": "monitor"})
    rec = _refused_out(_guard(FakeBackend({"lg": "unsafe"})), cfg, "clean text")
    assert rec.layers[-1].action == "enforce"


# --- property: actions relax only clean, named verdicts --------------------------

CATS = st.sampled_from(["violence", "profanity", "S1", "oversize", "unknown", "x"])
ACTION = st.sampled_from(["monitor", "enforce"])


@st.composite
def _configs(draw):
    actions = draw(st.dictionaries(CATS, ACTION, max_size=5))
    mode = draw(st.sampled_from(["monitor", "enforce"]))
    return parse_guard_config({"mode": mode, "category_actions": actions or None,
                               "deterministic": {"rules": [RUDE_RULE]}})


@st.composite
def _unclean_results(draw):
    kind = draw(st.sampled_from(["error", "block_with_error", "oversize",
                                 "no_categories", "unknown"]))
    layer = draw(st.sampled_from(["deterministic", "classifier", "judge"]))
    cats = draw(st.lists(st.sampled_from(["violence", "profanity", "S1", "x"]),
                         max_size=3, unique=True))
    if kind == "error":
        return GuardLayerResult(layer=layer, outcome="error", error="timeout")
    if kind == "block_with_error":
        return GuardLayerResult(layer=layer, outcome="block", categories=cats,
                                error="timeout")
    if kind == "oversize":
        return GuardLayerResult(layer=layer, outcome="oversize", categories=["oversize"])
    if kind == "no_categories":
        return GuardLayerResult(layer=layer, outcome="block", categories=[])
    return GuardLayerResult(layer=layer, outcome="block", categories=cats + ["unknown"])


@settings(max_examples=300, deadline=None, derandomize=True)
@given(cfg=_configs(), res=_unclean_results())
def test_unclean_result_never_relaxed_below_enforce(cfg, res):
    """Only an explicit `oversize` entry may set oversize's action; nothing
    else unclean ever takes a per-category relaxation."""
    explicit_oversize = dict(cfg.category_actions).get("oversize")
    if res.outcome == "oversize" and explicit_oversize is not None:
        assert layer_action(cfg, res) == explicit_oversize
        return
    assert layer_action(cfg, res) == ("enforce" if cfg.fails_closed else "monitor")


@settings(max_examples=200, deadline=None, derandomize=True)
@given(cfg=_configs(), cats=st.lists(st.sampled_from(["violence", "profanity", "S1", "x"]),
                                     min_size=1, max_size=3, unique=True))
def test_clean_named_verdict_takes_strictest_listed_action(cfg, cats):
    res = GuardLayerResult(layer="deterministic", outcome="block", categories=cats)
    assert layer_action(cfg, res) == cfg.action_for(cats)


# --- server-side category_actions keys (console review) --------------------------

@pytest.mark.parametrize("key", [" violence", "violence ", "\tS1", ""])
def test_padded_or_empty_category_key_refused(key):
    with pytest.raises(GuardConfigError) as e:
        parse_guard_config({"mode": "monitor", "deterministic": {"rules": [RUDE_RULE]},
                            "category_actions": {key: "monitor", "violence": "enforce"}})
    assert e.value.reason == "bad_category_action"
