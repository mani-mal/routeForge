"""B133 per-category actions in the orchestrator: a flagged layer takes the
strictest action of its categories (unlisted -> mode), errors fail closed when
ANY enforce obligation exists, and the record names the action per category.
Input and output checks both."""
import asyncio

import pytest

from app.errors import ContentBlocked, ContentGuardUnavailable
from app.models import GuardLayerResult, GuardRecord, Message
from app.policy.guard.config import parse_guard_config, raise_guard_to
from app.policy.guard.guard import ContentGuard
from tests.guard.test_orchestrator import REG, FakeBackend, _ctx, _settings

VIOLENT, RUDE = "violent-term-q", "rude-term-q"
RULES = {"rules": [
    {"id": "v", "kind": "keyword", "value": VIOLENT, "category": "violence"},
    {"id": "p", "kind": "keyword", "value": RUDE, "category": "profanity"}]}


def _cfg(mode="monitor", actions=None, classifier=None, **kw):
    raw = {"mode": mode, "deterministic": RULES, **kw}
    if actions is not None:
        raw["category_actions"] = actions
    if classifier:
        raw["classifier"] = classifier
    return parse_guard_config(raw)


def _in(cfg, text, backend=None):
    g = ContentGuard(_settings(), REG, backend or FakeBackend())
    return asyncio.run(g.evaluate(cfg, _ctx(), [Message(role="user", content=text)],
                                  detector=None))


def _out(cfg, text, backend=None):
    g = ContentGuard(_settings(), REG, backend or FakeBackend())
    return asyncio.run(g.evaluate_output(
        cfg, _ctx(), context="q", answer=Message(role="assistant", content=text),
        detector=None))


ACTIONS = {"violence": "enforce", "profanity": "monitor"}


def test_monitor_mode_enforce_category_blocks():
    with pytest.raises(ContentBlocked) as ei:
        _in(_cfg(actions=ACTIONS), f"x {VIOLENT}")
    layer = ei.value.record.layers[0]
    assert layer.action == "enforce"
    assert layer.category_actions == {"violence": "enforce"}
    assert ei.value.record.mode == "monitor"


def test_monitor_category_serves_and_records_would_block():
    rec = _in(_cfg("enforce", actions=ACTIONS), f"x {RUDE}")
    assert rec.verdict == "allow" and rec.would_block
    assert rec.layers[0].action == "monitor"
    assert rec.layers[0].category_actions == {"profanity": "monitor"}


def test_strictest_category_wins_in_one_layer():
    with pytest.raises(ContentBlocked) as ei:
        _in(_cfg(actions=ACTIONS), f"{RUDE} and {VIOLENT}")
    assert ei.value.record.layers[0].category_actions == {
        "profanity": "monitor", "violence": "enforce"}


def test_unlisted_category_uses_mode():
    rec = _in(_cfg("monitor", actions={"violence": "enforce"}), f"x {RUDE}")
    assert rec.verdict == "allow" and rec.would_block
    with pytest.raises(ContentBlocked):
        _in(_cfg("enforce", actions={"violence": "monitor"}), f"x {RUDE}")


def test_monitor_category_lets_later_layers_run():
    b = FakeBackend({"lg": "unsafe\nS1"})
    with pytest.raises(ContentBlocked) as ei:
        _in(_cfg("enforce", actions={"profanity": "monitor"},
                 classifier={"model": "lg"}), f"x {RUDE}", b)
    assert [l.outcome for l in ei.value.record.layers] == ["block", "block"]
    assert [l.action for l in ei.value.record.layers] == ["monitor", "enforce"]


def test_error_fails_closed_with_any_enforce_category():
    b = FakeBackend(exc={"lg": RuntimeError("boom")})
    cfg = _cfg("monitor", actions={"violence": "enforce"}, classifier={"model": "lg"})
    with pytest.raises(ContentGuardUnavailable):
        _in(cfg, "clean text", b)
    # Without an enforce obligation, monitor still records and serves.
    cfg = _cfg("monitor", actions={"violence": "monitor"}, classifier={"model": "lg"})
    assert _in(cfg, "clean text", b).verdict == "error"


def test_classifier_actions_use_block_categories_subset():
    # block_categories decides WHETHER the classifier flags; actions are
    # computed over the flagged categories it names (design D8).
    b = FakeBackend({"lg": "unsafe\nS1,S2"})
    cfg = _cfg("enforce", actions={"S1": "monitor", "S2": "enforce"},
               classifier={"model": "lg", "block_categories": ["S1"]})
    rec = _in(cfg, "clean", b)
    cl = rec.layers[1]
    assert cl.outcome == "block" and cl.categories == ["S1", "S2"]
    assert cl.action == "monitor" and cl.category_actions == {"S1": "monitor"}
    assert rec.verdict == "allow" and rec.would_block


def test_v1_config_records_no_action_fields():
    with pytest.raises(ContentBlocked) as ei:
        _in(_cfg("enforce"), f"x {VIOLENT}")
    layer = ei.value.record.layers[0]
    assert layer.action is None and layer.category_actions == {}
    assert "action" not in layer.model_dump()
    assert "category_actions" not in layer.model_dump()


def test_ceiling_raised_category_blocks():
    cfg = raise_guard_to(_cfg("monitor", actions={"profanity": "monitor"}), "enforce")
    with pytest.raises(ContentBlocked):
        _in(cfg, f"x {RUDE}")


# --- output check ------------------------------------------------------------

def test_output_enforce_category_blocks_answer():
    cfg = _cfg("monitor", actions=ACTIONS, check_output=True)
    rec = _out(cfg, f"answer {VIOLENT}")
    assert rec.verdict == "block"
    assert rec.layers[0].category_actions == {"violence": "enforce"}


def test_output_monitor_category_serves():
    cfg = _cfg("enforce", actions=ACTIONS, check_output=True)
    rec = _out(cfg, f"answer {RUDE}")
    assert rec.verdict == "allow" and rec.would_block


def test_output_error_fails_closed_with_enforce_category():
    b = FakeBackend(exc={"lg": RuntimeError("boom")})
    cfg = _cfg("monitor", actions={"violence": "enforce"}, check_output=True,
               classifier={"model": "lg"})
    with pytest.raises(ContentGuardUnavailable):
        _out(cfg, "clean", b)


def test_record_serializes_actions_only_when_present():
    l = GuardLayerResult(layer="deterministic", outcome="block", action="enforce",
                         category_actions={"v": "enforce"})
    d = GuardRecord(mode="monitor", verdict="block", layers=[l]).model_dump()
    assert d["layers"][0]["action"] == "enforce"
    assert d["layers"][0]["category_actions"] == {"v": "enforce"}
