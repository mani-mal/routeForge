"""B134: a refusal/failure outcome row records the guard share of `cost_usd`
(HTTP boundary), so `cost_usd - guard_cost_usd` is the model share."""
from __future__ import annotations

import pytest

from app.errors import ContentBlocked, ContentGuardUnavailable
from tests.guard.test_guard_http_errors import (
    _block_record, _client, _output_check_failed, _outcomes, _post, _raising_pipeline,
    _unavailable_record, _usage)


def test_blocked_request_outcome_carries_its_guard_cost():
    with _client() as c:
        _raising_pipeline(c, ContentBlocked(_block_record(0.25)))
        assert _post(c).status_code == 400
        (o,) = _outcomes(c)
    assert o.status == "content_blocked"
    assert o.guard_cost_usd == pytest.approx(0.25)
    assert o.cost_usd - o.guard_cost_usd == pytest.approx(0.0)    # no model share


def test_guard_unavailable_outcome_carries_its_guard_cost():
    with _client() as c:
        _raising_pipeline(c, ContentGuardUnavailable(_unavailable_record(0.1)))
        assert _post(c).status_code == 503
        (o,) = _outcomes(c)
    assert o.guard_cost_usd == pytest.approx(0.1)


def test_output_check_503_outcome_splits_model_and_guard_share():
    with _client() as c:
        c.app.state.pipeline.run = _output_check_failed()
        assert _post(c).status_code == 503
        usage, (o,) = _usage(c), _outcomes(c)
    assert o.cost_usd == pytest.approx(1.45)
    assert o.guard_cost_usd == pytest.approx(0.45) == pytest.approx(usage[0].guard_cost_usd)
    assert o.cost_usd - o.guard_cost_usd == pytest.approx(1.0)    # the model share
