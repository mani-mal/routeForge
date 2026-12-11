"""`routeforge_content_guard_total{layer,outcome,mode}` (content guard spec
5.10; plan Task 11): bounded labels only, wired as ContentGuard's `observe`."""
from __future__ import annotations

import pytest

pytest.importorskip("prometheus_client")
from prometheus_client import REGISTRY

from app.obs import metrics

_FAMILY = "routeforge_content_guard_total"


def _samples() -> dict[tuple, float]:
    out: dict[tuple, float] = {}
    for fam in REGISTRY.collect():
        for s in fam.samples:
            if s.name == _FAMILY:
                out[tuple(sorted(s.labels.items()))] = s.value
    return out


def test_metrics_family_labels_bounded():
    metrics.observe_content_guard("judge", "block", "enforce")
    samples = _samples()
    assert samples, "family not registered"
    for labels in samples:
        assert {k for k, _ in labels} == {"layer", "outcome", "mode", "stage"}


def test_observe_increments_by_one():
    key = (("layer", "deterministic"), ("mode", "monitor"), ("outcome", "allow"),
           ("stage", "input"))
    before = _samples().get(key, 0.0)
    metrics.observe_content_guard("deterministic", "allow", "monitor")
    assert _samples()[key] == before + 1


def test_observe_is_noop_without_extra(monkeypatch):
    monkeypatch.setattr(metrics, "AVAILABLE", False)
    metrics.observe_content_guard("judge", "error", "enforce")  # must not raise


def test_content_guard_wired_with_metrics_observe():
    from fastapi.testclient import TestClient

    from app.main import create_app
    with TestClient(create_app()) as c:
        assert c.app.state.content_guard._observe is metrics.observe_content_guard


def test_stage_label_output():
    key = (("layer", "classifier"), ("mode", "enforce"), ("outcome", "block"),
           ("stage", "output"))
    before = _samples().get(key, 0.0)
    metrics.observe_content_guard("classifier", "block", "enforce", "output")
    assert _samples()[key] == before + 1
