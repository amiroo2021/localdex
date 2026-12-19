from unittest.mock import Mock, patch

import pytest
import requests

from plugins.trade.agents import x_nado_agent as n


@pytest.fixture
def limiter():
    mock = Mock()
    mock.backoff_seconds.return_value = 0

    with (
        patch.object(n.nado_rate_limit, "LIMITER", mock),
        patch.object(n.time, "sleep"),
        patch.object(n, "_nado_pool_local"),
    ):
        yield mock


def invoke(call, *, kind="query", retry=True):
    return n._with_rate_limit(
        {},
        call,
        kind=kind,
        key="gateway",
        weight=1,
        retry=retry,
    )


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
    ],
)
def test_read_recovers(error, limiter):
    call = Mock(
        side_effect=[
            error("connection lost"),
            {"status": "success"},
        ]
    )

    session = Mock()
    n._nado_pool_local.session = session

    assert invoke(call) == {"status": "success"}
    assert call.call_count == 2
    assert limiter.acquire.call_count == 2

    session.close.assert_called_once()
    assert n._nado_pool_local.session is None


def test_read_retry_exhaustion(limiter):
    call = Mock(
        side_effect=requests.exceptions.ConnectionError(
            "connection lost"
        )
    )

    n._nado_pool_local.session = None

    with pytest.raises(requests.exceptions.ConnectionError):
        invoke(call)

    expected = n.nado_rate_limit.MAX_READ_ATTEMPTS

    assert call.call_count == expected
    assert limiter.acquire.call_count == expected


def test_write_never_retried(limiter):
    call = Mock(
        side_effect=requests.exceptions.ConnectionError(
            "ambiguous write outcome"
        )
    )

    with pytest.raises(requests.exceptions.ConnectionError):
        invoke(call, kind="execute", retry=True)

    assert call.call_count == 1
    assert limiter.acquire.call_count == 1


def test_nonretryable_read(limiter):
    call = Mock(
        side_effect=requests.exceptions.ConnectionError(
            "connection lost"
        )
    )

    with pytest.raises(requests.exceptions.ConnectionError):
        invoke(call, retry=False)

    assert call.call_count == 1


def test_unrelated_error_not_retried(limiter):
    call = Mock(side_effect=ValueError("invalid response"))

    with pytest.raises(ValueError):
        invoke(call)

    assert call.call_count == 1


def test_success_does_not_reset_pool(limiter):
    session = Mock()
    n._nado_pool_local.session = session

    call = Mock(return_value={"status": "success"})

    assert invoke(call) == {"status": "success"}

    assert call.call_count == 1
    session.close.assert_not_called()
    assert n._nado_pool_local.session is session
