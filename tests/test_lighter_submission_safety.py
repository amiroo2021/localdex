import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import paths

from plugins.trade.agents import x_lighter_agent as L


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(
        paths, "installation_root", lambda: tmp_path
    )

    policy = SimpleNamespace(
        quota_bearing=True,
        l1_address="0x305d",
        quota_remaining=100000,
        window_seconds=60,
        describe=lambda: {"tier": "premium"},
    )

    budget = L._LighterTierBudget(
        safe_limit=100,
        window_seconds=60,
        kind="create",
    )

    ledger = L._LighterQuotaLedger(
        policy.l1_address,
        window_seconds=60,
    )

    monkeypatch.setattr(
        L, "_get_lighter_tier_policy",
        lambda *a, **kw: policy
    )

    monkeypatch.setattr(
        L, "_get_lighter_tier_budget",
        lambda *a, **kw: budget
    )

    signer = Mock()
    signer.ORDER_TYPE_LIMIT = 0
    signer.ORDER_TIME_IN_FORCE_GOOD_TILL_TIME = 1
    signer.NIL_TRIGGER_PRICE = 0
    signer.DEFAULT_28_DAY_ORDER_EXPIRY = 1000

    signer.sign_create_order.return_value = (
        14, "{}", "signed-hash", None
    )

    signer.send_tx_batch = AsyncMock(
        return_value=SimpleNamespace(
            code=23000,
            message="Too Many Requests",
            tx_hash=[],
        )
    )

    nonce_reserver = AsyncMock(
        return_value=[10, 11]
    )

    monkeypatch.setattr(
        L, "_reserve_ladder_nonces", nonce_reserver
    )

    def submit(ws=None):
        return asyncio.run(
            L._submit_send_tx_batch_async(
                credentials={"api_key_index": 1},
                market={"market_id": 1},
                side="buy",
                children=[
                    {
                        "size": Decimal("1"),
                        "price": Decimal("100"),
                    },
                    {
                        "size": Decimal("1"),
                        "price": Decimal("99"),
                    },
                ],
                client_order_indices=[101, 102],
                signer=signer,
                size_decimals=2,
                price_decimals=2,
                ws_session=ws,
            )
        )

    return SimpleNamespace(
        policy=policy,
        budget=budget,
        ledger=ledger,
        signer=signer,
        nonce_reserver=nonce_reserver,
        submit=submit,
    )


def test_missing_l1_blocks_submission(setup):
    setup.policy.l1_address = ""

    result = setup.submit()

    assert result["submitted_count"] == 0
    setup.nonce_reserver.assert_not_called()
    setup.signer.send_tx_batch.assert_not_called()


def test_exhausted_quota_blocks_submission(setup):
    setup.policy.quota_remaining = 0

    result = setup.submit()

    assert result["submitted_count"] == 0
    assert setup.budget.current_usage() == 0
    setup.nonce_reserver.assert_not_called()
    setup.signer.send_tx_batch.assert_not_called()


def test_corrupt_ledger_blocks_submission(setup):
    setup.ledger.reserve(1)
    setup.ledger.path.write_text("corrupt")

    result = setup.submit()

    assert result["submitted_count"] == 0
    assert setup.budget.current_usage() == 0
    setup.nonce_reserver.assert_not_called()
    setup.signer.send_tx_batch.assert_not_called()


def test_nonce_failure_releases_own_quota(setup):
    setup.ledger.reserve(
        5, reservation_id="other"
    )
    setup.budget.wait_for_capacity(
        5, reservation_id="other"
    )

    setup.nonce_reserver.side_effect = RuntimeError(
        "nonce reservation failed"
    )

    result = setup.submit()

    assert result["submitted_count"] == 0
    assert setup.ledger.used_in_window() == 5
    assert setup.budget.current_usage() == 5
    setup.signer.send_tx_batch.assert_not_called()


def test_sign_failure_releases_own_quota(setup):
    setup.signer.sign_create_order.return_value = (
        None, None, None, "sign failure"
    )

    result = setup.submit()

    assert result["submitted_count"] == 0
    assert setup.ledger.used_in_window() == 0
    assert setup.budget.current_usage() == 0
    setup.signer.send_tx_batch.assert_not_called()


def test_explicit_23000_releases_only_own_quota(setup):
    setup.ledger.reserve(
        5, reservation_id="other"
    )
    setup.budget.wait_for_capacity(
        5, reservation_id="other"
    )

    result = setup.submit()

    assert result["api_code"] == 23000
    assert setup.ledger.used_in_window() == 5
    assert setup.budget.current_usage() == 5
    assert setup.signer.send_tx_batch.await_count == 1


def test_rest_timeout_retains_reservation(setup):
    setup.signer.send_tx_batch.side_effect = TimeoutError(
        "response timeout"
    )

    result = setup.submit()

    assert result["outcome"] == (
        L._LADDER_BATCH_OUTCOME_AMBIGUOUS
    )

    assert setup.ledger.used_in_window() == 2
    assert setup.budget.current_usage() == 2
    assert setup.signer.send_tx_batch.await_count == 1

    setup.signer.nonce_manager.acknowledge_failure.assert_not_called()


def test_ws_send_failure_retains_reservation(setup):
    ws = SimpleNamespace(
        send=AsyncMock(
            side_effect=TimeoutError("send timeout")
        ),
        recv=AsyncMock(),
    )

    result = setup.submit(ws)

    assert result["outcome"] == (
        L._LADDER_BATCH_OUTCOME_AMBIGUOUS
    )

    assert setup.ledger.used_in_window() == 2
    assert setup.budget.current_usage() == 2
    assert ws.send.await_count == 1

    setup.signer.send_tx_batch.assert_not_called()
    setup.signer.nonce_manager.acknowledge_failure.assert_not_called()


# =====================================================
# Single-order submission safety
# =====================================================

@pytest.fixture
def single(setup, monkeypatch):
    from contextlib import nullcontext

    signer = setup.signer

    signer.api_client = SimpleNamespace(
        close=AsyncMock()
    )

    signer.create_order = AsyncMock(
        return_value=(
            SimpleNamespace(nonce=10),
            SimpleNamespace(
                code=200,
                message="success",
                tx_hash="test-hash",
            ),
            None,
        )
    )

    signer.create_market_order_limited_slippage = AsyncMock(
        return_value=(
            SimpleNamespace(nonce=10),
            SimpleNamespace(
                code=200,
                message="success",
                tx_hash="test-market-hash",
            ),
            None,
        )
    )

    monkeypatch.setattr(
        L, "_build_signer_client",
        lambda *a, **kw: signer
    )

    monkeypatch.setattr(
        L, "_lighter_account_lease",
        lambda *a, **kw: nullcontext()
    )

    wrapper_calls = []

    def run_wrapper(credentials, operation, **kwargs):
        wrapper_calls.append(kwargs)
        assert kwargs.get("max_retries") == 0
        return operation()

    monkeypatch.setattr(
        L, "_run_with_lighter_ratelimit",
        run_wrapper
    )

    def submit(order_type="limit", volume="1"):
        return L._submit_new_order(
            {"api_key_index": 1},
            {
                "market_id": 1,
                "size_decimals": 2,
                "price_decimals": 2,
            },
            side="buy",
            order_type=order_type,
            requested_volume=Decimal(volume),
            requested_price=Decimal("100"),
            reduce_only=False,
            client_order_index=101,
        )

    return SimpleNamespace(
        setup=setup,
        signer=signer,
        submit=submit,
        wrapper_calls=wrapper_calls,
    )


def test_single_success(single):
    result = single.submit()

    assert result["tx_hash"] == "test-hash"
    assert single.setup.ledger.used_in_window() == 1
    assert single.setup.budget.current_usage() == 1
    assert single.signer.create_order.await_count == 1
    assert len(single.wrapper_calls) == 1


def test_single_market_success(single):
    result = single.submit(order_type="market")

    assert result["tx_hash"] == "test-market-hash"
    assert single.setup.ledger.used_in_window() == 1
    assert single.setup.budget.current_usage() == 1

    assert (
        single.signer
        .create_market_order_limited_slippage
        .await_count == 1
    )

    single.signer.create_order.assert_not_called()


def test_single_missing_identity(single):
    single.setup.policy.l1_address = ""

    with pytest.raises(L._LighterQuotaLedgerUnavailable):
        single.submit()

    assert single.setup.budget.current_usage() == 0
    single.signer.create_order.assert_not_called()


def test_single_missing_quota_hint(single):
    single.setup.policy.quota_remaining = None

    with pytest.raises(L._LighterQuotaLedgerUnavailable):
        single.submit()

    assert single.setup.budget.current_usage() == 0
    single.signer.create_order.assert_not_called()


def test_ladder_missing_quota_hint(setup):
    setup.policy.quota_remaining = None

    result = setup.submit()

    assert result["submitted_count"] == 0
    assert setup.budget.current_usage() == 0
    setup.nonce_reserver.assert_not_called()
    setup.signer.send_tx_batch.assert_not_called()


def test_single_exhausted_quota(single):
    single.setup.policy.quota_remaining = 0

    with pytest.raises(L._LighterQuotaLedgerUnavailable):
        single.submit()

    assert single.setup.budget.current_usage() == 0
    single.signer.create_order.assert_not_called()


def test_single_corrupt_ledger(single):
    single.setup.ledger.reserve(1)
    single.setup.ledger.path.write_text("corrupt")

    with pytest.raises(L._LighterQuotaLedgerUnavailable):
        single.submit()

    assert single.setup.budget.current_usage() == 0
    single.signer.create_order.assert_not_called()


def test_single_invalid_volume(single):
    with pytest.raises(RuntimeError):
        single.submit(volume="0")

    assert single.setup.budget.current_usage() == 0
    assert single.setup.ledger.used_in_window() == 0
    single.signer.create_order.assert_not_called()


def test_single_timeout_retains_reservation(single):
    single.signer.create_order.side_effect = TimeoutError(
        "submission timeout"
    )

    with pytest.raises(TimeoutError):
        single.submit()

    assert single.setup.ledger.used_in_window() == 1
    assert single.setup.budget.current_usage() == 1
    assert single.signer.create_order.await_count == 1
    assert len(single.wrapper_calls) == 1


def test_single_explicit_23000(single):
    single.setup.ledger.reserve(
        5, reservation_id="other"
    )
    single.setup.budget.wait_for_capacity(
        5, reservation_id="other"
    )

    single.signer.create_order.return_value = (
        None,
        SimpleNamespace(
            code=23000,
            message="Too Many Requests",
            tx_hash=None,
        ),
        None,
    )

    with pytest.raises(L._LighterRateLimitError):
        single.submit()

    assert single.setup.ledger.used_in_window() == 5
    assert single.setup.budget.current_usage() == 5
    assert single.signer.create_order.await_count == 1
