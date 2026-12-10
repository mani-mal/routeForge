import time

import regex

from app.policy.guard.config import GuardRule
from app.policy.guard.deterministic import run_deterministic


def _rule(rid, kind, value, cat):
    pat = regex.compile(regex.escape(value), regex.IGNORECASE) if kind == "keyword" else regex.compile(value)
    return GuardRule(id=rid, kind=kind, value=value, category=cat, pattern=pat)


def test_keyword_and_regex_block_lists_all_matches():
    rules = (
        _rule("k1", "keyword", "Secret", "leak"),
        _rule("r1", "regex", r"\d{3}-\d{2}", "pii"),
        _rule("k2", "keyword", "absent", "other"),
        _rule("r2", "regex", r"sec\w+", "leak"),
    )
    res = run_deterministic(rules, "my SECRET 123-45")
    assert res.layer == "deterministic" and res.model is None
    assert res.outcome == "block"
    assert res.rule_ids == ["k1", "r1"]
    assert res.categories == ["leak", "pii"]
    assert res.score is None and res.cost_usd == 0.0 and res.latency_ms >= 0


def test_categories_deduped_in_order():
    rules = (_rule("a", "keyword", "x", "c"), _rule("b", "keyword", "y", "c"))
    res = run_deterministic(rules, "x y")
    assert res.rule_ids == ["a", "b"] and res.categories == ["c"]


def test_no_match_allows():
    res = run_deterministic((_rule("k", "keyword", "zzz", "c"),), "hello")
    assert res.outcome == "allow" and res.rule_ids == [] and res.categories == []


def test_regex_timeout_without_match_is_error():
    rules = (_rule("miss", "keyword", "zzz", "c"), _rule("bad", "regex", r"(a|aa)+$", "c"))
    t = time.monotonic()
    res = run_deterministic(rules, "a" * 40 + "b")
    assert time.monotonic() - t < 1
    assert res.outcome == "error" and res.error == "regex_timeout"
    assert res.rule_ids == ["bad"] and res.categories == []


def test_regex_timeout_does_not_stop_scan_match_blocks():
    rules = (
        _rule("bad", "regex", r"(a|aa)+$", "c1"),
        _rule("ok", "keyword", "a", "c2"),
    )
    res = run_deterministic(rules, "a" * 40 + "b")
    assert res.outcome == "block" and res.error == "regex_timeout"
    assert res.rule_ids == ["ok"] and res.categories == ["c2"]


def test_result_has_no_text():
    text = "confidential-phrase-xyz"
    res = run_deterministic((_rule("k", "keyword", "phrase-xyz", "c"),), text)
    dumped = res.model_dump_json()
    assert text not in dumped and "phrase-xyz" not in dumped
