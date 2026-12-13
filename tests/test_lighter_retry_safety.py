from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_lighter_agent as L


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("submission timeout"),
        RuntimeError("429 Too Many Requests"),
        ConnectionError("connection interrupted"),
    ],
)
def test_zero_retry_write_attempt(failure, monkeypatch):
    monkeypatch.setattr(
        L.time, "sleep", lambda *a, **kw: None
    )

    operation = Mock(side_effect=failure)

    with pytest.raises(Exception):
        L._run_with_lighter_ratelimit(
            {"api_key_index": 1},
            operation,
            max_retries=0,
        )

    assert operation.call_count == 1, (
        "A write must be attempted exactly once"
    )
