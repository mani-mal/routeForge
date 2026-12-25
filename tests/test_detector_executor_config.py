"""B119: serving.yaml `detector_executor` -- the detector executor's
admission bound and stream lane. Infra, so serving.yaml owns it; the config
lint names an out-of-range value and a copy in another file."""
from __future__ import annotations

import pytest

from app.config.lint import lint_settings
from app.config.loader import load_settings
from app.policy import detector_pool
from tests.test_config_lint import _config_copy


def test_shipped_default_is_bounded_with_the_stream_lane_off():
    s = load_settings()
    assert s.serving.detector_executor.max_queued == 64
    assert s.serving.detector_executor.stream_lane is False
    assert detector_pool.DEFAULT_MAX_QUEUED == 64


def test_absent_block_boots_with_the_defaults(tmp_path):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r.pop("detector_executor", None)})
    s = load_settings(d)
    assert s.serving.detector_executor.max_queued == 64
    assert s.serving.detector_executor.stream_lane is False
    assert lint_settings(s) == []


@pytest.mark.parametrize("bad", [0, -1, 4097, True, 2.5, "lots", None])
def test_max_queued_out_of_range_is_a_named_boot_failure(tmp_path, bad):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r.setdefault(
        "detector_executor", {}).update(max_queued=bad)})
    errs = lint_settings(load_settings(d))
    hit = [e for e in errs if e.startswith("DETECTOR_EXECUTOR_INVALID")]
    assert hit and "max_queued" in hit[0], errs


@pytest.mark.parametrize("ok", [1, 4096])
def test_max_queued_range_ends_are_accepted(tmp_path, ok):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r.setdefault(
        "detector_executor", {}).update(max_queued=ok)})
    assert lint_settings(load_settings(d)) == []


@pytest.mark.parametrize("bad", ["yes", 1, None])
def test_stream_lane_must_be_a_boolean(tmp_path, bad):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r.setdefault(
        "detector_executor", {}).update(stream_lane=bad)})
    errs = lint_settings(load_settings(d))
    assert any(e.startswith("DETECTOR_EXECUTOR_INVALID") and "stream_lane" in e
               for e in errs), errs


def test_block_in_another_file_is_concern_in_wrong_file(tmp_path):
    d = _config_copy(tmp_path, {"policy.yaml": lambda r: r.update(
        detector_executor={"max_queued": 8})})
    errs = lint_settings(load_settings(d))
    hit = [e for e in errs if "CONCERN_IN_WRONG_FILE" in e]
    assert hit and "detector_executor" in hit[0] and "serving.yaml" in hit[0]


def test_env_override(monkeypatch):
    monkeypatch.setenv("SP_DETECTOR_MAX_QUEUED", "8")
    s = load_settings()
    assert s.serving.detector_executor.max_queued == 8
    assert lint_settings(s) == []


def test_bad_env_override_is_a_named_violation(monkeypatch):
    monkeypatch.setenv("SP_DETECTOR_MAX_QUEUED", "many")
    errs = lint_settings(load_settings())
    assert any(e.startswith("DETECTOR_EXECUTOR_INVALID") for e in errs)


def test_app_startup_applies_the_block(monkeypatch):
    from app.main import create_app
    seen = {}
    monkeypatch.setenv("SP_DETECTOR_MAX_QUEUED", "12")
    monkeypatch.setattr(detector_pool, "configure",
                        lambda **kw: seen.update(kw))
    create_app()
    assert seen == {"max_queued": 12, "stream_lane": False}


@pytest.mark.parametrize("typo", ["max_queue", "streamlane"])
def test_unknown_key_under_the_block_is_a_named_boot_failure(tmp_path, typo):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r.setdefault(
        "detector_executor", {}).update({typo: 8})})
    errs = lint_settings(load_settings(d))
    hit = [e for e in errs if e.startswith("DETECTOR_EXECUTOR_INVALID")]
    assert hit and typo in hit[0], errs
