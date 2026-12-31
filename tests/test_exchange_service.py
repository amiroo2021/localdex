from decimal import Decimal
from types import SimpleNamespace

from plugins.exchange.exchange_aggregates import (
    discover_accounts,
    discover_exchanges,
    collect_balances,
    render_balances,
)


class Desk:
    def __init__(self):
        self.requests = []

    def list_exchanges(self):
        return ["rise", "bulk", "arcus"]

    def list_accounts(self, exchange):
        assert exchange == "bulk"
        return [
            "phantom",
            "amiroo",
            "bullet",
            "amiroo",
            {"account": "fibo", "chain": "test"},
        ]

    def execute(self, request):
        self.requests.append(request)

        account = request["account"]

        if account == "phantom":
            return SimpleNamespace(
                success=False,
                balance=None,
            )

        value, unit = {
            "amiroo": ("100", "USDC"),
            "bullet": ("200", "USDC"),
            "fibo": ("50", "USDT"),
        }[account]

        return SimpleNamespace(
            success=True,
            balance=SimpleNamespace(
                value=value,
                unit=unit,
            ),
        )


def test_discovery():
    desk = Desk()

    assert discover_exchanges(desk) == [
        "arcus", "bulk", "rise"
    ]

    accounts = discover_accounts(desk, "bulk")

    assert [a.alias for a in accounts] == [
        "amiroo", "bullet", "fibo", "phantom"
    ]


def test_balance_aggregation():
    desk = Desk()
    accounts = discover_accounts(desk, "bulk")

    totals, rows, failures = collect_balances(
        desk, "bulk", accounts
    )

    assert totals == {
        "USDC": Decimal("300"),
        "USDT": Decimal("50"),
    }

    assert len(rows) == 3
    assert [a.alias for a in failures] == ["phantom"]

    assert len(desk.requests) == 4

    assert all(
        r["exchange"] == "bulk"
        and r["operation"] == "balance"
        for r in desk.requests
    )

    assert desk.requests[2]["chain"] == "test"

    result = render_balances(
        "bulk", accounts, totals, rows, failures
    )

    assert "3/4" in result
    assert "300.00 USDC" in result
    assert "50.00 USDT" in result
    assert "Partial" in result


from plugins.trade.canonical import (
    CanonicalPosition,
    CanonicalOrderGroup,
    CanonicalResponse,
)

from plugins.exchange.exchange_aggregates import (
    Account,
    collect_positions_orders,
    render_positions_orders,
)


class PositionDesk:
    def execute(self, request):
        alias = request["account"]

        assert request["exchange"] == "bulk"
        assert request["operation"] == "positions_orders"

        if alias == "phantom":
            return CanonicalResponse(
                success=False,
                operation="positions_orders",
                exchange="bulk",
                account=alias,
            )

        first = alias == "amiroo"

        return CanonicalResponse(
            success=True,
            operation="positions_orders",
            exchange="bulk",
            account=alias,
            positions=[
                CanonicalPosition(
                    symbol="BTC",
                    side="long",
                    size="1" if first else "2",
                    entry_price="60000" if first else "63000",
                    pnl="10", pnl_usd="10",
                ),
            ],
            order_groups=[
                CanonicalOrderGroup(
                    symbol="HYPE",
                    side="sell",
                    order_count=112 if first else 75,
                    total_size="1000" if first else "1295.96",
                    vwap="65" if first else "68",
                    min_price="64.5" if first else "67",
                    max_price="66" if first else "68.4",
                ),
                CanonicalOrderGroup(
                    symbol="HYPE",
                    side="buy",
                    order_count=1,
                    total_size="10",
                    vwap="60",
                    min_price="60",
                    max_price="60",
                ),
            ],
        )


def test_positions_orders_aggregation():
    accounts = [
        Account("amiroo", "amiroo"),
        Account("dramiroo", "dramiroo"),
        Account("phantom", "phantom"),
    ]

    snapshot = collect_positions_orders(
        PositionDesk(), "bulk", accounts
    )

    assert len(snapshot.positions) == 1

    assert snapshot.positions[0].statistics == (
        Decimal("3"), Decimal("62000")
    )

    assert len(snapshot.orders) == 2

    sell = next(
        g for g in snapshot.orders if g.side == "sell"
    )

    assert sell.count == 187
    assert len(sell.accounts) == 2
    assert sell.statistics[0] == Decimal("2295.96")
    assert sell.price_range == (
        Decimal("64.5"), Decimal("68.4")
    )

    assert snapshot.position_failures == [accounts[2]]
    assert snapshot.order_failures == [accounts[2]]

    text = render_positions_orders(snapshot)

    assert "187 orders in 2/3 accounts" in text
    assert "Positions incomplete" in text
    assert "Orders incomplete" in text


from plugins.exchange.exchange_aggregates import (
    render_cancel_confirmation,
    cancellation_fingerprint,
)


def test_cancellation_confirmation():
    accounts = [
        Account("amiroo", "amiroo"),
        Account("dramiroo", "dramiroo"),
        Account("phantom", "phantom"),
    ]

    snapshot = collect_positions_orders(
        PositionDesk(), "bulk", accounts
    )

    group = next(
        g for g in snapshot.orders if g.side == "sell"
    )

    text = render_cancel_confirmation(snapshot, group)

    assert "Confirm Cancellation" in text
    assert "Exchange: bulk" in text
    assert "Account: amiroo, dramiroo" in text
    assert "Orders: 187" in text
    assert "Total size: 2,295.96" in text
    assert "Range: 64.5-68.4" in text
    assert "phantom" not in text

    original = cancellation_fingerprint(group)

    from dataclasses import replace

    account, row = group.members[0]

    group.members[0] = (
        account,
        replace(row, order_count=row.order_count + 1),
    )

    assert cancellation_fingerprint(group) != original


from dataclasses import replace
from types import SimpleNamespace

from plugins.exchange.exchange_aggregates import (
    cancellation_scope_safe,
    execute_group_cancellation,
)


class CancellationDesk(PositionDesk):
    def __init__(self):
        self.writes = []
        self.changed = False
        self.fail_write = False

    def list_accounts(self, exchange):
        return ["amiroo", "dramiroo"]

    def capabilities(self, exchange):
        return ["positions_orders", "cancel_order_group"]

    def execute(self, request):
        if request["operation"] == "cancel_order_group":
            self.writes.append(dict(request))

            count = (
                112 if request["account"] == "amiroo"
                else 75
            )

            return SimpleNamespace(
                success=not self.fail_write,
                cancel_group=SimpleNamespace(
                    requested_cancel_count=count,
                    targeted_order_count=count,
                    cancelled_order_count=(
                        0 if self.fail_write else count
                    ),
                    remaining_target_count=(
                        count if self.fail_write else 0
                    ),
                    verified=not self.fail_write,
                ),
            )

        response = super().execute(request)

        groups = [
            replace(row, display_type="LIMIT")
            for row in response.order_groups
        ]

        if self.changed:
            groups[0] = replace(
                groups[0],
                order_count=groups[0].order_count + 1,
            )

        return replace(response, order_groups=groups)


def cancellation_fixture():
    desk = CancellationDesk()
    accounts = discover_accounts(desk, "bulk")

    snapshot = collect_positions_orders(
        desk, "bulk", accounts
    )

    group = next(
        g for g in snapshot.orders if g.side == "sell"
    )

    return desk, accounts, snapshot, group


def test_multi_account_cancellation():
    desk, accounts, snapshot, group = cancellation_fixture()

    assert cancellation_scope_safe(snapshot, group)

    text = execute_group_cancellation(
        desk, "bulk", accounts, group,
        cancellation_fingerprint(group),
    )

    assert len(desk.writes) == 2

    assert [r["account"] for r in desk.writes] == [
        "amiroo", "dramiroo"
    ]

    assert all(
        r["symbol"] == "HYPE"
        and r["side"] == "sell"
        and r["dry_run"] is False
        for r in desk.writes
    )

    assert "Verified cancelled orders: 187/187" in text


def test_changed_group_blocks_cancellation():
    desk, accounts, snapshot, group = cancellation_fixture()

    fingerprint = cancellation_fingerprint(group)
    desk.changed = True

    text = execute_group_cancellation(
        desk, "bulk", accounts, group, fingerprint
    )

    assert not desk.writes
    assert "Orders changed" in text


def test_ambiguous_group_blocks_cancellation():
    desk, accounts, snapshot, group = cancellation_fixture()

    snapshot.orders.append(
        replace(group, display_type="STOP")
    )

    assert not cancellation_scope_safe(snapshot, group)


def test_failed_account_continues_remaining_execution():
    desk, accounts, snapshot, group = cancellation_fixture()

    desk.fail_write = True

    text = execute_group_cancellation(
        desk, "bulk", accounts, group,
        cancellation_fingerprint(group),
    )

    written = [r["account"] for r in desk.writes]

    assert written == [a.alias for a in group.accounts]
    assert len(written) == len(set(written))
    assert "Accounts attempted: 2" in text
    assert "Execution stopped" not in text
    assert "unverified" in text.lower()


from plugins.exchange.exchange_aggregates import (
    position_group_label,
    position_fingerprint,
    render_position_detail,
)


def test_position_management_detail():
    accounts = [
        Account("amiroo", "amiroo"),
        Account("dramiroo", "dramiroo"),
    ]

    snapshot = collect_positions_orders(
        PositionDesk(), "bulk", accounts
    )

    group = snapshot.positions[0]

    assert position_group_label(group, 2) == (
        "🔵 BTC LONG | +20.00 USD | 2/2 accounts"
    )

    text = render_position_detail(snapshot, group)

    assert "Account: amiroo, dramiroo" in text
    assert "Total size: 3" in text
    assert "Average entry: 62000" in text
    assert "Accounts: 2/2" in text

    original = position_fingerprint(group)

    account, row = group.members[0]

    group.members[0] = (
        account,
        replace(row, size="2"),
    )

    assert position_fingerprint(group) != original


from plugins.exchange.exchange_aggregates import (
    parse_position_price,
    build_protection_targets,
    execute_position_operation,
)


def test_position_price_validation():
    import pytest

    assert parse_position_price("66.73") == Decimal("66.73")
    assert parse_position_price("0") == Decimal("0")
    assert parse_position_price("0.000") == Decimal("0")

    for invalid in (
        "", "-1", "NaN", "Infinity", "abc"
    ):
        with pytest.raises(ValueError):
            parse_position_price(invalid)


def test_protection_target_identity():
    accounts = [
        Account("amiroo", "amiroo"),
        Account("dramiroo", "dramiroo"),
    ]

    snapshot = collect_positions_orders(
        PositionDesk(), "bulk", accounts
    )

    targets = build_protection_targets(
        "bulk", snapshot.positions[0]
    )

    assert len(targets) == 2

    assert {t.account for t in targets} == {
        "amiroo", "dramiroo"
    }

    assert all(t.exchange == "bulk" for t in targets)

    assert sum(t.size for t in targets) == Decimal("3")

    assert targets[0].identity != targets[1].identity


class CloseDesk(CancellationDesk):
    def __init__(self):
        super().__init__()
        self.closed = set()

    def capabilities(self, exchange):
        return [
            "positions_orders",
            "close_position",
            "set_tp",
            "set_sl",
        ]

    def execute(self, request):
        if request["operation"] == "close_position":
            self.writes.append(dict(request))
            self.closed.add(request["account"])

            return SimpleNamespace(success=True)

        response = super().execute(request)

        if request["account"] in self.closed:
            response = replace(response, positions=[])

        return response


def test_multi_account_full_close():
    desk = CloseDesk()

    accounts = discover_accounts(desk, "bulk")

    snapshot = collect_positions_orders(
        desk, "bulk", accounts
    )

    group = snapshot.positions[0]

    text = execute_position_operation(
        desk,
        "bulk",
        accounts,
        group,
        position_fingerprint(group),
        "close_position",
    )

    assert len(desk.writes) == 2

    assert all(
        request["operation"] == "close_position"
        and request["symbol"] == "BTC"
        and request["side"] == "buy"
        and request["dry_run"] is False
        and "size" not in request
        for request in desk.writes
    )

    assert "Verified closed accounts: 2/2" in text


import pytest

from plugins.exchange.exchange_aggregates import (
    prepare_protection_plan,
)

from plugins.trade.summative_protection_exec import (
    build_request,
)


from plugins.trade.canonical import CanonicalPositionActionResult


class ProtectionDesk(CloseDesk):
    def __init__(self):
        super().__init__()
        self.protection = {}
        self.tick = Decimal("0.1")

    def execute(self, request):
        operation = request["operation"]
        account = request["account"]

        if operation == "resolve_instrument":
            return SimpleNamespace(
                success=True,
                instrument=SimpleNamespace(
                    price_increment=str(self.tick)
                ),
            )

        if operation in {"set_tp", "set_sl"}:
            self.writes.append(dict(request))

            self.protection.setdefault(
                account, {}
            )[operation] = request["price"]

            return SimpleNamespace(
                success=True,
                data={},
                error=None,
                position_action=CanonicalPositionActionResult(
                    operation=operation,
                    symbol=request["symbol"],
                    verified=True,
                    price=str(request["price"]),
                    removed=False,
                    status="success",
                    current_side="long",
                    message="Simulated protection verified",
                ),
            )

        response = super().execute(request)

        if (
            operation == "positions_orders"
            and response.success
        ):
            positions = []

            for row in response.positions:
                changes = self.protection.get(
                    account, {}
                )

                positions.append(
                    replace(
                        row,
                        mark="62000",
                        tp=changes.get(
                            "set_tp", row.tp
                        ),
                        sl=changes.get(
                            "set_sl", row.sl
                        ),
                    )
                )

            return replace(
                response,
                positions=positions,
            )

        return response


@pytest.mark.parametrize(
    "operation,price",
    [
        ("set_tp", "70000"),
        ("set_sl", "50000"),
    ],
)
def test_exchange_protection_request_contract(
    operation, price
):
    desk = ProtectionDesk()
    accounts = discover_accounts(desk, "bulk")

    snapshot = collect_positions_orders(
        desk, "bulk", accounts
    )

    group = snapshot.positions[0]

    plan = prepare_protection_plan(
        desk,
        "bulk",
        group,
        operation,
        price,
    )

    assert len(plan.targets) == 2

    requests = [
        build_request(plan, target)
        for target in plan.targets
    ]

    assert {r["account"] for r in requests} == {
        a.alias for a in group.accounts
    }

    assert all(
        r["operation"] == operation
        and Decimal(r["price"]) == Decimal(price)
        and r["exchange"] == "bulk"
        and r.get("dry_run") is False
        for r in requests
    )

    assert not desk.writes


@pytest.mark.parametrize(
    "operation,price",
    [
        ("set_tp", "70000"),
        ("set_sl", "50000"),
    ],
)
def test_exchange_protection_execution(
    operation, price
):
    desk = ProtectionDesk()
    accounts = discover_accounts(desk, "bulk")

    snapshot = collect_positions_orders(
        desk, "bulk", accounts
    )

    group = snapshot.positions[0]

    result = execute_position_operation(
        desk,
        "bulk",
        accounts,
        group,
        position_fingerprint(group),
        operation,
        Decimal(price),
    )

    assert len(desk.writes) == 2, result

    assert all(
        r["operation"] == operation
        and Decimal(r["price"]) == Decimal(price)
        for r in desk.writes
    )

    assert "Confirmed positions: 2/2" in result, result


def test_exchange_rejects_incompatible_tick():
    desk = ProtectionDesk()
    accounts = discover_accounts(desk, "bulk")

    snapshot = collect_positions_orders(
        desk, "bulk", accounts
    )

    group = snapshot.positions[0]

    result = execute_position_operation(
        desk,
        "bulk",
        accounts,
        group,
        position_fingerprint(group),
        "set_tp",
        Decimal("70000.05"),
    )

    assert not desk.writes
    assert "multiple of" in result


def test_exchange_rejects_wrong_tp_direction():
    desk = ProtectionDesk()
    accounts = discover_accounts(desk, "bulk")

    snapshot = collect_positions_orders(
        desk, "bulk", accounts
    )

    group = snapshot.positions[0]

    result = execute_position_operation(
        desk,
        "bulk",
        accounts,
        group,
        position_fingerprint(group),
        "set_tp",
        Decimal("50000"),
    )

    assert not desk.writes
    assert "rejected" in result


def test_exchange_protection_with_coordinated_desk():
    from plugins.trade.runtime import coordinated

    class CoordinatedProtectionDesk(ProtectionDesk):
        @coordinated
        def execute(self, request):
            return super().execute(request)

    desk = CoordinatedProtectionDesk()
    accounts = discover_accounts(desk, "bulk")
    snapshot = collect_positions_orders(
        desk, "bulk", accounts
    )

    group = next(
        item for item in snapshot.positions
        if item.symbol == "BTC"
    )

    result = execute_position_operation(
        desk,
        "bulk",
        accounts,
        group,
        position_fingerprint(group),
        "set_tp",
        Decimal("70000"),
    )

    assert len(desk.writes) == 2
    assert "Confirmed positions: 2/2" in result


def test_hyperliquid_explicit_id_cancellation():
    from dataclasses import replace
    from types import SimpleNamespace
    from plugins.exchange.exchange_aggregates import (
        Account,
        OrderGroup,
        ExchangeSnapshot,
        hyperliquid_entry_order_ids,
        cancellation_scope_safe,
        cancellation_fingerprint,
        execute_group_cancellation,
    )
    from plugins.trade.canonical import CanonicalOrderGroup

    accounts = [Account("a", "a"), Account("b", "b")]

    class HyperliquidDesk:
        def __init__(self):
            self.writes = []
            self.rows = {}

            for index, account in enumerate(accounts):
                ids = [100 + index * 10, 101 + index * 10]

                entry = CanonicalOrderGroup(
                    symbol="VVV",
                    side="sell",
                    order_count=2,
                    total_size="10",
                    vwap="20",
                    min_price="19",
                    max_price="21",
                    classification="entry_limit",
                    display_type="SELL LIMIT",
                    reduce_only=False,
                    order_ids=ids,
                )

                protection = replace(
                    entry,
                    order_count=1,
                    classification="take_profit",
                    display_type="TAKE PROFIT",
                    reduce_only=True,
                    order_ids=[900 + index],
                )

                self.rows[account.alias] = [
                    entry, protection
                ]

        def list_accounts(self, exchange):
            return [a.alias for a in accounts]

        def capabilities(self, exchange):
            return [
                "positions_orders",
                "cancel_order_group",
            ]

        def execute(self, request):
            alias = request["account"]

            if request["operation"] == "positions_orders":
                return SimpleNamespace(
                    success=True,
                    positions=[],
                    order_groups=list(self.rows[alias]),
                    data={},
                )

            assert request["operation"] == "cancel_order_group"
            assert request["classification"] == "entry_limit"
            assert request["dry_run"] is False

            entry = self.rows[alias][0]

            assert request["order_ids"] == entry.order_ids

            self.writes.append(dict(request))

            # Simulated native cancellation: preserve TP.
            self.rows[alias].pop(0)

            return SimpleNamespace(
                success=True,
                cancel_group=SimpleNamespace(
                    requested_cancel_count=2,
                    targeted_order_count=2,
                    cancelled_order_count=2,
                    remaining_target_count=0,
                    verified=True,
                ),
            )

    desk = HyperliquidDesk()

    discovered = discover_accounts(desk, "hyperliquid")

    snapshot = collect_positions_orders(
        desk, "hyperliquid", discovered
    )

    group = next(
        g for g in snapshot.orders
        if g.classification == "entry_limit"
    )

    protection = next(
        g for g in snapshot.orders
        if g.classification == "take_profit"
    )

    assert cancellation_scope_safe(snapshot, group)
    assert not cancellation_scope_safe(snapshot, protection)

    # Incomplete and duplicate IDs must be rejected.
    owner, row = group.members[0]

    for invalid_ids in (
        None,
        [],
        [100],
        [100, 100],
        [True, 101],
        ["100", "101"],
    ):
        invalid = replace(
            group,
            members=[
                (owner, replace(row, order_ids=invalid_ids))
            ],
        )

        assert hyperliquid_entry_order_ids(
            invalid, owner
        ) is None

    # Incomplete snapshots must remain blocked.
    incomplete = replace(
        snapshot,
        order_failures=[discovered[0]],
    )

    assert not cancellation_scope_safe(incomplete, group)

    result = execute_group_cancellation(
        desk,
        "hyperliquid",
        discovered,
        group,
        cancellation_fingerprint(group),
    )

    assert len(desk.writes) == 2
    assert "Verified accounts: 2/2" in result
    assert "Verified absent orders: 4/4" in result

    # Protective orders must survive.
    assert desk.rows["a"][0].order_ids == [900]
    assert desk.rows["b"][0].order_ids == [901]


@pytest.mark.parametrize(
    "scenario",
    [
        "missing_result",
        "write_exception",
        "delayed_verification",
        "unavailable_verification",
        "changed_orders",
        "remaining_orders",
        "missing_non_target",
    ],
)
def test_hyperliquid_cancellation_reliability(
    monkeypatch, scenario
):
    from dataclasses import replace
    from types import SimpleNamespace
    from plugins.exchange.exchange_aggregates import (
        discover_accounts,
        collect_positions_orders,
        cancellation_fingerprint,
        execute_group_cancellation,
    )
    from plugins.trade.canonical import CanonicalOrderGroup

    monkeypatch.setattr("time.sleep", lambda _: None)

    class ReliabilityDesk:
        def __init__(self):
            self.writes = []
            self.reads = {"a": 0, "b": 0}
            self.post_reads = {"a": 0, "b": 0}
            self.rows = {}

            for index, alias in enumerate(("a", "b")):
                entry = CanonicalOrderGroup(
                    symbol="VVV",
                    side="sell",
                    order_count=2,
                    total_size="10",
                    vwap="20",
                    min_price="19",
                    max_price="21",
                    classification="entry_limit",
                    display_type="SELL LIMIT",
                    reduce_only=False,
                    order_ids=[
                        100 + index * 10,
                        101 + index * 10,
                    ],
                )

                protection = replace(
                    entry,
                    order_count=1,
                    classification="take_profit",
                    display_type="TAKE PROFIT",
                    reduce_only=True,
                    order_ids=[900 + index],
                )

                self.rows[alias] = [entry, protection]

        def list_accounts(self, exchange):
            return ["a", "b"]

        def capabilities(self, exchange):
            return [
                "positions_orders",
                "cancel_order_group",
            ]

        def execute(self, request):
            alias = request["account"]
            operation = request["operation"]

            if operation == "positions_orders":
                self.reads[alias] += 1

                written = any(
                    r["account"] == alias
                    for r in self.writes
                )

                if written:
                    self.post_reads[alias] += 1

                if alias == "a":
                    if (
                        scenario == "changed_orders"
                        and self.reads[alias] >= 2
                        and not written
                    ):
                        self.rows[alias][0] = replace(
                            self.rows[alias][0],
                            order_ids=[100, 999],
                        )

                    if written:
                        if (
                            scenario == "unavailable_verification"
                            and self.post_reads[alias] < 3
                        ):
                            return SimpleNamespace(
                                success=False
                            )

                        if (
                            scenario == "delayed_verification"
                            and self.post_reads[alias] == 3
                        ):
                            self.rows[alias].pop(0)

                return SimpleNamespace(
                    success=True,
                    positions=[],
                    order_groups=list(self.rows[alias]),
                    data={},
                )

            assert operation == "cancel_order_group"
            assert request["dry_run"] is False
            assert request["classification"] == "entry_limit"
            assert request["order_ids"] == (
                self.rows[alias][0].order_ids
            )

            # Never replay a cancellation write.
            assert not any(
                r["account"] == alias
                for r in self.writes
            )

            self.writes.append(dict(request))

            if alias == "a":
                if scenario == "remaining_orders":
                    pass
                elif scenario == "delayed_verification":
                    pass
                elif scenario == "missing_non_target":
                    self.rows[alias] = []
                else:
                    self.rows[alias].pop(0)

                if scenario == "missing_result":
                    return SimpleNamespace(
                        success=False,
                        cancel_group=None,
                    )

                if scenario == "write_exception":
                    raise TimeoutError(
                        "Simulated lost response"
                    )
            else:
                self.rows[alias].pop(0)

            return SimpleNamespace(
                success=True,
                cancel_group=SimpleNamespace(
                    requested_cancel_count=2,
                    targeted_order_count=2,
                    cancelled_order_count=2,
                    remaining_target_count=0,
                    verified=True,
                ),
            )

    desk = ReliabilityDesk()
    accounts = discover_accounts(desk, "hyperliquid")

    snapshot = collect_positions_orders(
        desk, "hyperliquid", accounts
    )

    group = next(
        g for g in snapshot.orders
        if g.classification == "entry_limit"
    )

    result = execute_group_cancellation(
        desk,
        "hyperliquid",
        accounts,
        group,
        cancellation_fingerprint(group),
    )

    written = [
        request["account"]
        for request in desk.writes
    ]

    # The second account must always be processed.
    assert "b" in written
    assert len(written) == len(set(written))
    assert desk.rows["b"][0].order_ids == [901]

    if scenario == "changed_orders":
        assert written == ["b"]
        assert "Verified accounts: 1/2" in result
        assert "Verified absent orders: 2/4" in result

    elif scenario == "remaining_orders":
        assert written == ["a", "b"]
        assert "Verified accounts: 1/2" in result
        assert "Verified absent orders: 2/4" in result

    elif scenario == "missing_non_target":
        assert written == ["a", "b"]
        assert "Verified accounts: 1/2" in result
        assert "Verified absent orders: 4/4" in result
        assert "Non-target order preservation" in result

    else:
        assert written == ["a", "b"]
        assert "Verified accounts: 2/2" in result
        assert "Verified absent orders: 4/4" in result
        assert desk.rows["a"][0].order_ids == [900]

    if scenario in {
        "delayed_verification",
        "unavailable_verification",
    }:
        assert desk.post_reads["a"] == 3

    if scenario in {
        "missing_result",
        "write_exception",
    }:
        assert "Reported cancelled: Unknown" in result
        assert "read-only reconciliation performed" in result


@pytest.mark.parametrize(
    "scenario",
    [
        "write_exception",
        "failed_response",
        "delayed_verification",
        "unavailable_verification",
        "changed_position",
        "partial_close",
        "reversed_position",
        "unchanged_position",
    ],
)
def test_exchange_close_reliability(
    monkeypatch, scenario
):
    from dataclasses import replace
    from types import SimpleNamespace
    from plugins.exchange.exchange_aggregates import (
        discover_accounts,
        collect_positions_orders,
        position_fingerprint,
    )
    from plugins.exchange.exchange_aggregates import (
        execute_position_operation,
    )
    from plugins.trade.canonical import CanonicalPosition

    monkeypatch.setattr("time.sleep", lambda _: None)

    class ReliabilityCloseDesk:
        def __init__(self):
            self.writes = []
            self.reads = {"a": 0, "b": 0}
            self.post_reads = {"a": 0, "b": 0}
            self.rows = {
                alias: [
                    CanonicalPosition(
                        symbol="VVV",
                        side="short",
                        size="10",
                        entry_price="27",
                        pnl="0",
                    )
                ]
                for alias in ("a", "b")
            }

        def list_accounts(self, exchange):
            return ["a", "b"]

        def capabilities(self, exchange):
            return [
                "positions_orders",
                "close_position",
            ]

        def execute(self, request):
            alias = request["account"]
            operation = request["operation"]

            if operation == "positions_orders":
                self.reads[alias] += 1

                written = any(
                    r["account"] == alias
                    for r in self.writes
                )

                if written:
                    self.post_reads[alias] += 1

                if alias == "a":
                    if (
                        scenario == "changed_position"
                        and self.reads[alias] >= 2
                        and not written
                    ):
                        self.rows[alias][0] = replace(
                            self.rows[alias][0],
                            size="12",
                        )

                    if written:
                        if (
                            scenario == "unavailable_verification"
                            and self.post_reads[alias] < 3
                        ):
                            return SimpleNamespace(
                                success=False
                            )

                        if (
                            scenario == "delayed_verification"
                            and self.post_reads[alias] == 3
                        ):
                            self.rows[alias] = []

                return SimpleNamespace(
                    success=True,
                    positions=list(self.rows[alias]),
                    order_groups=[],
                    data={},
                )

            assert operation == "close_position"
            assert request["dry_run"] is False
            assert request["side"] == "sell"
            assert request["symbol"] == "VVV"
            assert request["expected_close_size"] == "10"
            assert request["expected_close_side"] == "sell"

            # A close submission must never be replayed.
            assert not any(
                r["account"] == alias
                for r in self.writes
            )

            self.writes.append(dict(request))

            if alias == "a":
                if scenario == "partial_close":
                    self.rows[alias][0] = replace(
                        self.rows[alias][0],
                        size="4",
                    )

                elif scenario == "reversed_position":
                    self.rows[alias][0] = replace(
                        self.rows[alias][0],
                        side="long",
                        size="2",
                    )

                elif scenario in {
                    "delayed_verification",
                    "unchanged_position",
                }:
                    pass

                else:
                    self.rows[alias] = []

                if scenario == "write_exception":
                    raise TimeoutError(
                        "Simulated lost close response"
                    )

                if scenario == "failed_response":
                    return SimpleNamespace(
                        success=False,
                        error=None,
                    )

            else:
                self.rows[alias] = []

            return SimpleNamespace(
                success=True,
                error=None,
            )

    desk = ReliabilityCloseDesk()

    accounts = discover_accounts(
        desk, "hyperliquid"
    )

    snapshot = collect_positions_orders(
        desk, "hyperliquid", accounts
    )

    group = snapshot.positions[0]

    result = execute_position_operation(
        desk,
        "hyperliquid",
        accounts,
        group,
        position_fingerprint(group),
        "close_position",
    )

    written = [
        request["account"]
        for request in desk.writes
    ]

    assert "b" in written
    assert len(written) == len(set(written))
    assert desk.rows["b"] == []

    if scenario == "changed_position":
        assert written == ["b"]
        assert "Accounts skipped: 1" in result
        assert "Verified closed accounts: 1/2" in result

    elif scenario in {
        "partial_close",
        "reversed_position",
        "unchanged_position",
    }:
        assert written == ["a", "b"]
        assert "Verified closed accounts: 1/2" in result
        assert "Accounts unverified: 1" in result
        assert "No automatic close retry." in result

        if scenario == "partial_close":
            assert "Remaining: 4 SHORT" in result

        if scenario == "reversed_position":
            assert "Remaining: 2 LONG" in result

    else:
        assert written == ["a", "b"]
        assert "Verified closed accounts: 2/2" in result

    if scenario in {
        "delayed_verification",
        "unavailable_verification",
    }:
        assert desk.post_reads["a"] == 3

    if scenario in {
        "write_exception",
        "failed_response",
    }:
        assert "independently verified" in result


@pytest.mark.parametrize(
    "expected_size,expected_side",
    [
        ("9", "sell"),
        ("10", "buy"),
        ("0", "sell"),
        ("NaN", "sell"),
        ("10", None),
        (None, "sell"),
    ],
)
def test_hyperliquid_confirmed_close_guard(
    monkeypatch, expected_size, expected_side
):
    from decimal import Decimal
    from types import SimpleNamespace
    from plugins.trade.agents import (
        x_hyperliquid_agent as agent,
    )

    context = {
        "current_position": SimpleNamespace(
            symbol="VVV",
            size="10",
            side="short",
        ),
        "current_size": Decimal("10"),
        "current_side": "short",
        "candidate": {
            "route_symbol": "VVV",
            "public_symbol": "VVV",
        },
    }

    monkeypatch.setattr(
        agent,
        "_current_position_management_context",
        lambda *args: (context, None),
    )

    writes = []

    def forbidden_write(*args, **kwargs):
        writes.append((args, kwargs))
        raise AssertionError(
            "Changed position must not be closed"
        )

    client = SimpleNamespace(
        market_close=forbidden_write
    )

    monkeypatch.setattr(
        agent,
        "_build_exchange_client",
        lambda *args: (
            client,
            "test-wallet",
            "test-secret",
        ),
    )

    result = agent._execute_close_position(
        "test",
        {
            "symbol": "VVV",
            "side": "sell",
            "expected_close_size": expected_size,
            "expected_close_side": expected_side,
        },
    )

    assert result.success is False
    assert result.error.code == (
        "CONFIRMED_POSITION_CHANGED"
    )
    assert writes == []


@pytest.mark.parametrize(
    "chain,display,classification,reduce_only,ids,allowed",
    [
        ("ARBITRUM", "SELL LIMIT", "entry_limit",
         False, [101, 102], True),
        ("ROBINHOOD", "SELL LIMIT", "entry_limit",
         False, [101, 102], True),
        ("ROBINHOOD", "LIMIT", "entry_limit",
         False, [101, 102], True),
        ("ARBITRUM", "SELL LIMIT", "entry_limit",
         False, [101], False),
        ("ROBINHOOD", "SELL LIMIT", "entry_limit",
         False, [101, 101], False),
        ("ARBITRUM", "TAKE PROFIT", "take_profit",
         True, [101, 102], False),
        ("ROBINHOOD", "SELL LIMIT", "entry_limit",
         True, [101, 102], False),
        ("ARBITRUM", "BUY LIMIT", "entry_limit",
         False, [101, 102], False),
    ],
)
def test_lighter_explicit_cancel_scope(
    chain, display, classification,
    reduce_only, ids, allowed,
):
    from plugins.exchange.exchange_aggregates import (
        Account,
        OrderGroup,
        ExchangeSnapshot,
        cancellation_scope_safe,
    )

    account = Account("test", "test", chain)

    row = {
        "order_count": 2,
        "order_ids": ids,
        "total_size": "10",
        "vwap": "30",
        "min_price": "29",
        "max_price": "31",
    }

    group = OrderGroup(
        "VVV", "VVV", "sell",
        classification, display, reduce_only,
        [(account, row)],
    )

    snapshot = ExchangeSnapshot(
        "lighter", [account], [],
        [group], [], [],
    )

    assert cancellation_scope_safe(
        snapshot, group
    ) is allowed

    request = account.request(
        "lighter", "cancel_order_group"
    )

    assert request["account"] == "test"
    assert request["chain"] == chain


def test_lighter_multi_chain_cancellation(monkeypatch):
    from types import SimpleNamespace
    from plugins.exchange.exchange_aggregates import (
        discover_accounts,
        collect_positions_orders,
        cancellation_fingerprint,
        execute_group_cancellation,
    )

    monkeypatch.setattr("time.sleep", lambda _: None)

    class Desk:
        def __init__(self):
            self.writes = []
            self.entries = [
                {
                    "account": "amiroo",
                    "label": "amiroo",
                    "chain": "ARBITRUM",
                },
                {
                    "account": "bitget",
                    "label": "bitget",
                    "chain": "ROBINHOOD",
                },
                {
                    "account": "robin",
                    "label": "robin",
                    "chain": "ROBINHOOD",
                },
            ]

            # IDs deliberately repeat across accounts.
            # Account identities must remain independent.
            self.orders = {
                entry["account"]: [
                    {
                        "symbol": "VVV",
                        "side": "sell",
                        "classification": "entry_limit",
                        "display_type": "SELL LIMIT",
                        "reduce_only": False,
                        "order_count": 200,
                        "order_ids": list(range(1, 201)),
                        "total_size": "1000",
                        "vwap": "30",
                        "min_price": "29",
                        "max_price": "31",
                    },
                    {
                        "symbol": "VVV",
                        "side": "sell",
                        "classification": "take_profit",
                        "display_type": "TAKE PROFIT",
                        "reduce_only": True,
                        "order_count": 1,
                        "order_ids": [901],
                        "total_size": "1",
                        "vwap": "40",
                        "min_price": "40",
                        "max_price": "40",
                    },
                    {
                        "symbol": "BTC",
                        "side": "buy",
                        "classification": "entry_limit",
                        "display_type": "BUY LIMIT",
                        "reduce_only": False,
                        "order_count": 1,
                        "order_ids": [902],
                        "total_size": "0.1",
                        "vwap": "50000",
                        "min_price": "50000",
                        "max_price": "50000",
                    },
                ]
                for entry in self.entries
            }

        def list_accounts(self, exchange):
            return self.entries

        def capabilities(self, exchange):
            return [
                "positions_orders",
                "cancel_order_group",
            ]

        def execute(self, request):
            alias = request["account"]

            expected_chain = next(
                e["chain"] for e in self.entries
                if e["account"] == alias
            )

            assert request["chain"] == expected_chain

            if request["operation"] == "positions_orders":
                return SimpleNamespace(
                    success=True,
                    data={},
                    positions=[],
                    order_groups=list(self.orders[alias]),
                )

            assert request["operation"] == "cancel_order_group"
            assert request["symbol"] == "VVV"
            assert request["side"] == "sell"
            assert request["classification"] == "entry_limit"
            assert request["dry_run"] is False
            assert set(request["order_ids"]) == set(
                range(1, 201)
            )
            assert alias not in self.writes

            self.writes.append(alias)

            if alias == "bitget":
                # Simulate an uncertain response with
                # orders still present. No replay.
                raise RuntimeError("Simulated response loss")

            self.orders[alias] = [
                row for row in self.orders[alias]
                if row["classification"] != "entry_limit"
                or row["symbol"] != "VVV"
            ]

            return SimpleNamespace(
                success=True,
                cancel_group=SimpleNamespace(
                    cancelled_order_count=200,
                ),
            )

    desk = Desk()
    accounts = discover_accounts(desk, "lighter")

    snapshot = collect_positions_orders(
        desk, "lighter", accounts
    )

    group = next(
        g for g in snapshot.orders
        if g.symbol == "VVV"
        and g.classification == "entry_limit"
    )

    assert group.count == 600

    result = execute_group_cancellation(
        desk,
        "lighter",
        accounts,
        group,
        cancellation_fingerprint(group),
    )

    assert desk.writes == [
        "amiroo", "bitget", "robin"
    ]

    assert "Verified accounts: 2/3" in result
    assert "Verified absent orders: 400/600" in result
    assert "Accounts attempted: 3" in result

    # Every account retains its protective and BTC orders.
    for alias in desk.orders:
        ids = {
            oid
            for row in desk.orders[alias]
            for oid in row["order_ids"]
        }
        assert {901, 902}.issubset(ids)

    assert len(desk.orders["bitget"]) == 3
    assert len(desk.orders["amiroo"]) == 2
    assert len(desk.orders["robin"]) == 2


def test_lighter_actual_cancellation_registration(monkeypatch):
    from plugins.trade.agents import x_lighter_agent as agent
    monkeypatch.setattr(
        agent,
        "_lookup_credentials",
        lambda account: {"chain": "ROBINHOOD"},
    )
    from plugins.trade.agents import x_lighter_agent as agent

    capabilities = agent.capabilities()

    assert "cancel_orders" in capabilities
    assert "cancel_order_group" in capabilities

    calls = []
    sentinel = object()

    def fake_cancel(request):
        calls.append(request)
        return sentinel

    monkeypatch.setattr(
        agent,
        "_execute_cancel_order_group",
        fake_cancel,
    )

    request = {
        "operation": "cancel_order_group",
        "exchange": "lighter",
        "account": "test",
        "chain": "ROBINHOOD",
        "symbol": "VVV",
        "side": "sell",
        "classification": "entry_limit",
        "order_ids": [101, 102],
        "dry_run": False,
    }

    assert agent.execute(request) is sentinel
    assert calls == [request]



class OndoCancellationDesk(CancellationDesk):

    def execute(self, request):
        if request["operation"] == "cancel_order_group":
            assert request["exchange"] == "ondoperps"
            return super().execute(request)

        original = dict(request)
        original["exchange"] = "bulk"

        response = super().execute(original)

        groups = []

        for row in response.order_groups:
            ids = [
                f"{request['account']}-{row.side}-{i}"
                for i in range(row.order_count)
            ]

            if getattr(self, "replace_identity", False):
                if ids:
                    ids[0] += "-replacement"

            groups.append(replace(
                row,
                exchange_instrument="HYPE-USD.P",
                order_ids=ids,
            ))

        return replace(
            response,
            exchange="ondoperps",
            order_groups=groups,
            open_order_count=sum(
                row.order_count for row in groups
            ),
        )


def ondo_cancellation_fixture():
    desk = OndoCancellationDesk()

    accounts = discover_accounts(
        desk, "ondoperps"
    )

    snapshot = collect_positions_orders(
        desk, "ondoperps", accounts
    )

    group = next(
        g for g in snapshot.orders
        if g.side == "sell"
    )

    return desk, accounts, snapshot, group


def test_ondo_aggregate_exact_id_forwarding():
    desk, accounts, snapshot, group = (
        ondo_cancellation_fixture()
    )

    assert cancellation_scope_safe(snapshot, group)

    text = execute_group_cancellation(
        desk,
        "ondoperps",
        accounts,
        group,
        cancellation_fingerprint(group),
    )

    assert len(desk.writes) == 2

    expected = {
        "amiroo": 112,
        "dramiroo": 75,
    }

    for request in desk.writes:
        alias = request["account"]

        assert request["symbol"] == "HYPE-USD.P"
        assert request["side"] == "sell"

        assert request["order_ids"] == [
            f"{alias}-sell-{i}"
            for i in range(expected[alias])
        ]

    assert "Verified cancelled orders: 187/187" in text


def test_ondo_aggregate_replacement_blocks_write():
    desk, accounts, snapshot, group = (
        ondo_cancellation_fixture()
    )

    fingerprint = cancellation_fingerprint(group)

    desk.replace_identity = True

    text = execute_group_cancellation(
        desk,
        "ondoperps",
        accounts,
        group,
        fingerprint,
    )

    assert desk.writes == []
    assert "Orders changed" in text


@pytest.mark.parametrize(
    "operation,removal_operation",
    [
        ("set_tp", "remove_tp"),
        ("set_sl", "remove_sl"),
    ],
)
def test_exchange_zero_protection_request(
    operation, removal_operation
):
    class NoTickDesk(ProtectionDesk):
        def execute(self, request):
            assert request.get("operation") != "resolve_instrument"
            return super().execute(request)

    desk = NoTickDesk()
    accounts = discover_accounts(desk, "bulk")

    snapshot = collect_positions_orders(
        desk, "bulk", accounts
    )

    group = snapshot.positions[0]

    plan = prepare_protection_plan(
        desk,
        "bulk",
        group,
        operation,
        Decimal("0"),
    )

    assert plan.operation == removal_operation
    assert len(plan.targets) == 2

    requests = [
        build_request(plan, target)
        for target in plan.targets
    ]

    assert {r["account"] for r in requests} == {
        a.alias for a in group.accounts
    }

    assert all(
        r["operation"] == operation
        and r["price"] == "0"
        and r["dry_run"] is False
        for r in requests
    )

    assert not desk.writes


@pytest.mark.parametrize(
    "operation,opposite",
    [
        ("set_tp", "set_sl"),
        ("set_sl", "set_tp"),
    ],
)
def test_exchange_zero_protection_execution(
    operation, opposite
):
    from dataclasses import replace
    from types import SimpleNamespace
    from plugins.trade.canonical import CanonicalPositionActionResult

    class RemovalDesk(ProtectionDesk):
        def execute(self, request):
            op = request.get("operation")
            account = request.get("account")

            assert op != "resolve_instrument"

            if op in {"set_tp", "set_sl"}:
                assert request["price"] == "0"
                assert request["dry_run"] is False

                self.writes.append(dict(request))

                self.protection[account][op] = None

                return SimpleNamespace(
                    success=True,
                    data={},
                    error=None,
                    position_action=CanonicalPositionActionResult(
                        operation=op,
                        symbol=request["symbol"],
                        verified=True,
                        price=None,
                        removed=True,
                        status="success",
                        current_side="long",
                        message="Protection removed",
                    ),
                )

            return super().execute(request)

    desk = RemovalDesk()
    accounts = discover_accounts(desk, "bulk")

    for account in accounts:
        desk.protection[account.alias] = {
            "set_tp": "70000",
            "set_sl": "50000",
        }

    snapshot = collect_positions_orders(
        desk, "bulk", accounts
    )

    group = snapshot.positions[0]

    expected_opposite = (
        "50000" if opposite == "set_sl"
        else "70000"
    )

    result = execute_position_operation(
        desk,
        "bulk",
        accounts,
        group,
        position_fingerprint(group),
        operation,
        Decimal("0"),
    )

    assert len(desk.writes) == 2, result
    assert "Confirmed positions: 2/2" in result, result

    for account in group.accounts:
        assert desk.protection[account.alias][operation] is None
        assert (
            desk.protection[account.alias][opposite]
            == expected_opposite
        )

    assert (
        "Remove TP Result" if operation == "set_tp"
        else "Remove SL Result"
    ) in result


@pytest.mark.parametrize("exchange", ["azverse", "aster"])
@pytest.mark.parametrize("operation", ["set_tp", "set_sl"])
@pytest.mark.parametrize("price", ["0", "50"])
def test_agent_live_protection_default(
    monkeypatch, exchange, operation, price
):
    import importlib

    agent = importlib.import_module(
        f"plugins.trade.agents.x_{exchange}_agent"
    )

    monkeypatch.delenv(
        f"{exchange.upper()}_WRITE_ENABLED",
        raising=False,
    )
    monkeypatch.delenv(
        f"{exchange.upper()}_DRY_RUN",
        raising=False,
    )

    calls = []
    sentinel = object()

    def live_handler(*args, **kwargs):
        calls.append((args, kwargs))
        return sentinel

    monkeypatch.setattr(
        agent, "_handle_set_protection", live_handler
    )

    request = {
        "operation": operation,
        "account": "test",
        "symbol": "HYPE",
        "side": "sell",
        "price": price,
    }

    assert agent.execute(request) is sentinel
    assert len(calls) == 1

    # Legacy environment settings must not enable simulation.
    monkeypatch.setenv(
        f"{exchange.upper()}_WRITE_ENABLED", "0"
    )
    monkeypatch.setenv(
        f"{exchange.upper()}_DRY_RUN", "1"
    )

    assert agent.execute(request) is sentinel
    assert len(calls) == 2

    # Explicit live requests remain supported.
    assert agent.execute(
        dict(request, dry_run=False)
    ) is sentinel
    assert len(calls) == 3


@pytest.mark.parametrize("exchange", ["azverse", "aster"])
@pytest.mark.parametrize(
    "operation",
    [
        "new_order",
        "ladder",
        "cancel_orders",
        "cancel_order_group",
        "close_position",
        "set_tp",
        "set_sl",
    ],
)
def test_agent_rejects_simulated_mutations(
    monkeypatch, exchange, operation
):
    import importlib

    agent = importlib.import_module(
        f"plugins.trade.agents.x_{exchange}_agent"
    )

    def forbidden(*args, **kwargs):
        pytest.fail(
            "Simulation request reached a mutation handler"
        )

    for name in (
        "_handle_new_order",
        "_handle_ladder",
        "_handle_ladder_live",
        "_handle_cancel_order_group",
        "_handle_close_position",
        "_handle_set_protection",
    ):
        if hasattr(agent, name):
            monkeypatch.setattr(agent, name, forbidden)

    response = agent.execute({
        "operation": operation,
        "account": "test",
        "symbol": "HYPE",
        "side": "sell",
        "price": "50",
        "dry_run": True,
    })

    assert not response.success
    assert response.error.code == "DRY_RUN_UNSUPPORTED"
