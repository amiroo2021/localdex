import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import patch

from plugins.exchange import exchange_aggregates as E
from plugins.exchange import wizard as W


A = E.Account("BASED", "BASED")
B = E.Account("BITGET", "BITGET")

ROW = {
    "symbol": "BTC",
    "side": "long",
    "size": "0.001",
    "entry_price": "45000",
}


def position_group():
    return E.PositionGroup(
        "BTC", "BTC", "buy",
        [(A, dict(ROW))],
    )


def snapshots():
    return (
        E.ExchangeSnapshot(
            "hyperliquid", [A],
            [position_group()], [], [], [],
        ),
        E.ExchangeSnapshot(
            "hyperliquid", [A], [], [], [], [],
        ),
    )


def test_close_progress_stages():
    events = []
    writes = []

    before, after = snapshots()

    def execute(request):
        writes.append(request)
        return SimpleNamespace(success=True)

    with patch.object(
        E, "close_read_retry",
        side_effect=[before, after],
    ):
        result = E.execute_full_close(
            SimpleNamespace(execute=execute),
            "hyperliquid",
            position_group(),
            progress=lambda account, phase:
                events.append((account, phase)),
        )

    assert len(writes) == 1
    assert "position closed and verified" in result

    assert [phase for _, phase in events] == [
        "revalidating",
        "closing",
        "verifying",
        "done",
    ]


def test_progress_failure_cannot_interrupt_close():
    before, after = snapshots()
    writes = []

    def execute(request):
        writes.append(request)
        return SimpleNamespace(success=True)

    def broken_progress(account, phase):
        raise RuntimeError("Simulated Telegram failure")

    with patch.object(
        E, "close_read_retry",
        side_effect=[before, after],
    ):
        result = E.execute_full_close(
            SimpleNamespace(execute=execute),
            "hyperliquid",
            position_group(),
            progress=broken_progress,
        )

    assert len(writes) == 1
    assert "position closed and verified" in result


def test_skipped_account_progress():
    events = []

    with patch.object(
        E, "close_read_retry",
        return_value=None,
    ):
        result = E.execute_full_close(
            SimpleNamespace(),
            "hyperliquid",
            position_group(),
            progress=lambda account, phase:
                events.append((account, phase)),
        )

    assert [phase for _, phase in events] == [
        "revalidating", "skipped"
    ]

    assert "Accounts attempted: 0" in result


def test_unverified_close_progress():
    events = []
    before, _ = snapshots()

    with patch.object(
        E, "close_read_retry",
        side_effect=[before, None],
    ):
        result = E.execute_full_close(
            SimpleNamespace(
                execute=lambda request:
                    SimpleNamespace(success=True)
            ),
            "hyperliquid",
            position_group(),
            progress=lambda account, phase:
                events.append((account, phase)),
        )

    assert [phase for _, phase in events] == [
        "revalidating",
        "closing",
        "verifying",
        "unverified",
    ]

    assert "No automatic close retry" in result


def test_telegram_progress_rendering():
    group = E.PositionGroup(
        "BTC", "BTC", "buy",
        [(A, dict(ROW)), (B, dict(ROW))],
    )

    observer = W._ExchangeManagementProgress(
        "hyperliquid", group, "Closing Positions"
    )

    observer(A, "done")
    observer(B, "closing")

    text = observer.render()

    assert "BASED: ✅ Done" in text
    assert "BITGET: 🔄 Closing..." in text
    assert "Processed: 1/2" in text
    assert "50%" in text
    assert text.count("\n") > 5


def test_telegram_progress_updates_before_completion():
    edited = threading.Event()
    messages = []

    class Query:
        async def edit_message_text(
            self, text, reply_markup=None
        ):
            messages.append(text)
            edited.set()

    def execute(*, progress):
        progress(A, "closing")

        assert edited.wait(timeout=5)

        progress(A, "done")
        return "Final result"

    result = asyncio.run(
        W._run_exchange_management_progress(
            Query(),
            execute,
            (),
            "hyperliquid",
            position_group(),
            "Closing Positions",
        )
    )

    assert messages
    assert result == "Final result"


def test_telegram_edit_failure_does_not_repeat_write():
    calls = []

    class BrokenQuery:
        async def edit_message_text(self, **kwargs):
            raise RuntimeError("Mock Telegram error")

    def execute(*, progress):
        calls.append("one operation")
        progress(A, "closing")
        progress(A, "done")
        return "Final result"

    result = asyncio.run(
        W._run_exchange_management_progress(
            BrokenQuery(),
            execute,
            (),
            "hyperliquid",
            position_group(),
            "Closing Positions",
        )
    )

    assert calls == ["one operation"]
    assert result == "Final result"


def test_protection_final_outcomes():
    from decimal import Decimal

    group = E.PositionGroup(
        "BTC", "BTC", "buy",
        [(A, dict(ROW)), (B, dict(ROW))],
    )

    targets = [
        SimpleNamespace(exchange="hyperliquid", account=A.alias),
        SimpleNamespace(exchange="hyperliquid", account=B.alias),
    ]

    plan = SimpleNamespace(
        operation="set_tp",
        targets=targets,
    )

    verified = SimpleNamespace(
        exchange="hyperliquid",
        account=A.alias,
        outcome="confirmed",
        verified=True,
        message="Verified",
    )

    skipped = SimpleNamespace(
        exchange="hyperliquid",
        account=B.alias,
        outcome="skipped",
        verified=False,
        message="Position changed",
    )

    job_result = SimpleNamespace(
        outcomes=[verified, skipped],
        errors=[],
        confirmed=lambda: [verified],
        failed=lambda: [],
        skipped=lambda: [skipped],
        unsupported=lambda: [],
    )

    events = []

    def run_job(desk, plan, **kwargs):
        observer = kwargs["account_progress"]

        observer("hyperliquid", A.alias, "applying")
        observer("hyperliquid", A.alias, "write_returned")
        observer("hyperliquid", A.alias, "verifying")
        observer(
            "hyperliquid", A.alias,
            "verification_returned",
        )

        return job_result

    with patch.object(
        E, "prepare_protection_plan",
        return_value=plan,
    ), patch.object(
        E, "run_protection_job",
        side_effect=run_job,
    ):
        result = E.execute_protection(
            SimpleNamespace(),
            "hyperliquid",
            group,
            "set_tp",
            Decimal("55000"),
            progress=lambda account, phase:
                events.append((account, phase)),
        )

    assert (A, "applying") in events
    assert (A, "verifying") in events
    assert (A, "done") in events
    assert (B, "skipped") in events
    assert (B, "done") not in events

    assert "Confirmed positions: 1/2" in result


def test_parallel_protection_writer_progress():
    from plugins.trade import summative_protection_exec as S

    accounts = [
        SimpleNamespace(exchange="mock", account="a"),
        SimpleNamespace(exchange="mock", account="b"),
    ]

    events = []
    writes = []

    def writer(desk, plan, target, *, timeout_s):
        writes.append(target.account)
        return SimpleNamespace(outcome="confirmed")

    with patch.object(
        S, "write_target", side_effect=writer
    ), patch.object(
        S, "SERIALIZED_VENUE_OPERATIONS", set()
    ), patch.object(
        S, "DEFAULT_VENUE_CONCURRENCY", {"mock": 2}
    ):
        outcomes = S._execute_targets(
            SimpleNamespace(),
            SimpleNamespace(targets=accounts),
            accounts,
            progress=None,
            max_concurrency=1,
            account_timeout_s=5,
            account_progress=lambda venue, account, phase:
                events.append((account, phase)),
        )

    assert sorted(writes) == ["a", "b"]
    assert len(outcomes) == 2

    for account in ("a", "b"):
        stages = [
            phase for alias, phase in events
            if alias == account
        ]

        assert stages == [
            "applying", "write_returned"
        ]


def test_protection_observer_failure_is_nonfatal():
    from plugins.trade import summative_protection_exec as S

    target = SimpleNamespace(
        exchange="mock",
        account="a",
    )

    def broken(*args):
        raise RuntimeError("Progress unavailable")

    with patch.object(
        S, "write_target",
        return_value="original result",
    ) as original:

        writer = S._protection_progress_writer(broken)

        result = writer(
            SimpleNamespace(),
            SimpleNamespace(),
            target,
            timeout_s=5,
        )

    assert result == "original result"
    assert original.call_count == 1


def test_generic_cancellation_progress():
    from contextlib import nullcontext

    row = {
        "symbol": "HYPE",
        "exchange_instrument": "PERP_HYPE_USDC",
        "side": "sell",
        "classification": "entry_limit",
        "display_type": "SELL LIMIT",
        "reduce_only": False,
        "order_count": 1,
        "total_size": "10",
        "vwap": "75",
        "min_price": "75",
        "max_price": "75",
        "order_ids": [123],
    }

    group = E.OrderGroup(
        "HYPE",
        "PERP_HYPE_USDC",
        "sell",
        "entry_limit",
        "SELL LIMIT",
        False,
        [(A, row)],
    )

    writes = []
    reads = []
    events = []

    def execute(request):
        if request["operation"] == "positions_orders":
            reads.append(request)
            return SimpleNamespace(
                success=True,
                positions=[],
                order_groups=[row],
                data=None,
                open_order_count=1,
                error=None,
            )

        assert request["operation"] == "cancel_order_group"
        writes.append(request)

        return SimpleNamespace(
            success=True,
            cancel_group=SimpleNamespace(
                requested_cancel_count=1,
                targeted_order_count=1,
                cancelled_order_count=1,
                remaining_target_count=0,
                verified=True,
            ),
        )

    desk = SimpleNamespace(
        list_accounts=lambda exchange: [A.alias],
        capabilities=lambda exchange: [
            "positions_orders",
            "cancel_order_group",
        ],
        execute=execute,
    )

    with patch(
        "plugins.trade.runtime.get_runtime",
        return_value=SimpleNamespace(operation=nullcontext),
    ):
        result = E.execute_group_cancellation(
            desk,
            "raydium",
            [A],
            group,
            E.cancellation_fingerprint(group),
            progress=lambda account, phase:
                events.append((account, phase)),
        )

    assert len(writes) == 1
    assert len(reads) == 1

    stages = [
        phase for account, phase in events
        if account == A
    ]

    assert stages == [
        "revalidating",
        "cancelling",
        "verifying",
        "done",
    ]

    assert "Verified accounts: 1/1" in result
