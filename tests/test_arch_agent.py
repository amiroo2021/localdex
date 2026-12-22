import time
import struct

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest.mock import patch

import pytest
import paths

from coincurve import PublicKeyXOnly

from plugins.trade.agents import x_arch_agent as arch
from plugins.trade.tradedesk import uses_agent_ladder_planning


@pytest.fixture
def configured(tmp_path, monkeypatch):

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: tmp_path,
    )

    owner = PublicKeyXOnly.from_secret(
        bytes.fromhex("11" * 32)
    ).format().hex()

    private = "33" * 32

    (tmp_path / ".env").write_text(
        f"ARCH_AMIROO_ACCOUNT={owner}\n"
        f"ARCH_AMIROO_PRIVATEKEY={private}\n"
        f"ARCH_INCOMPLETE_ACCOUNT={owner}\n"
    )

    monkeypatch.setenv(
        "ARCH_EXTERNAL_ACCOUNT", owner
    )

    monkeypatch.setenv(
        "ARCH_EXTERNAL_PRIVATEKEY", private
    )

    return arch._credentials("amiroo")


@pytest.fixture
def market():

    return {
        "market": 3,
        "symbol": "ZEC-PERP",
        "lots_per_unit": 10000,
        "max_order_lots": 550000,
        "max_position_lots": 5500000,
        "marked": True,
        "mark_price": 70000,
        "mark_at_ms": time.time_ns() // 1_000_000,
        "index_price": 70000,
    }


@pytest.fixture
def ctx(market):

    return {
        "exchange": "22" * 32,
        "decimals": 6,
        "scale": Decimal("1000000"),
        "markets": {3: market},
    }


@pytest.fixture
def state(configured):

    return {
        "account": configured["account"],
        "positions": [],
        "orders": [],
    }


def test_account_discovery(configured):

    assert arch.list_accounts() == ["amiroo"]


def test_central_registration():

    assert uses_agent_ladder_planning("arch")


def test_summative_registration():

    from plugins.trade.summative_protection import (
        ELIGIBLE_EXCHANGES,
        NO_PROTECTION_EXCHANGES,
    )

    assert "arch" in ELIGIBLE_EXCHANGES
    assert "arch" not in NO_PROTECTION_EXCHANGES


def test_wire_conversion(ctx, market):

    assert arch._wire_lots(
        market, Decimal("0.024")
    ) == 240

    assert arch._wire_price(
        ctx, market, Decimal("700")
    ) == 70000

    assert arch._price(
        ctx, market, 70000
    ) == 700

    with pytest.raises(ValueError):
        arch._wire_lots(
            market, Decimal("0.00001")
        )

    with pytest.raises(ValueError):
        arch._wire_price(
            ctx, market, Decimal("700.001")
        )


def test_durable_nonce(configured):

    first = arch._reserve_nonces(configured, 50)

    second = arch._reserve_nonces(configured, 10)

    assert len(set(first + second)) == 60

    assert min(second) > max(first)


def test_concurrent_nonce(configured):

    with ThreadPoolExecutor(max_workers=4) as pool:

        values = list(pool.map(
            lambda _: arch._reserve_nonces(
                configured, 1
            )[0],
            range(25),
        ))

    assert len(set(values)) == 25


def test_cancel_signature(configured, ctx):

    body = arch._cancel_body(
        configured,
        ctx["exchange"],
        812,
    )

    digest = arch._digest(
        ctx["exchange"],
        "arch-perps/cancel/v1",
        bytes.fromhex(configured["account"])
        + struct.pack("<Q", 812),
    )

    assert PublicKeyXOnly(
        bytes.fromhex(configured["signer"])
    ).verify(
        bytes.fromhex(body["signature"]),
        digest,
    )

    assert "secret" not in body


def test_bracket_account_capacity(state):

    state["orders"] = [
        {},
        {
            "exits": {
                "take_profit": 80000,
                "stop_loss": 60000,
            }
        },
    ]

    assert arch._remaining_slots(state) == 46


def ladder_request():

    return {
        "operation": "ladder",
        "exchange": "arch",
        "account": "amiroo",
        "symbol": "ZEC",
        "side": "buy",
        "distribution": "uniform",
        "order_count": 2,
        "total_volume": "0.024",
        "start_price": "650",
        "end_price": "640",
    }


def make_resting(child, credentials, order_id):

    return {
        "id": order_id,
        "key": credentials["signer"],
        "order": child,
        "remaining": child["lots"],
    }


def test_batch_acknowledgement(
    configured, ctx, market, state
):

    children = [
        arch._order_body(
            configured, market,
            "buy", 120, 65000 - index * 1000,
            nonce,
        )

        for index, nonce in enumerate(
            arch._reserve_nonces(configured, 2)
        )
    ]

    def post(path, payload):

        assert path == "/v2/batch"

        actions = payload["actions"]

        assert len(actions) == 3
        assert "market" in actions[0]["action"]

        for action, child in zip(actions[1:], children):

            signed = action["action"]["order"]

            assert signed["nonce"] == child["nonce"]
            assert signed["lots"] == child["lots"]
            assert signed["limit_price"] == child["limit_price"]

        return {
            "outcomes": [
                {},
                {"status": "resting", "order_id": 1},
                {"status": "resting", "order_id": 2},
            ],

            "account": {
                **state,
                "orders": [
                    make_resting(
                        child, configured, index + 1
                    )
                    for index, child in enumerate(children)
                ],
            },
        }

    with patch.object(
        arch, "_post", side_effect=post
    ) as transport:

        reports = arch._submit_batch(
            configured, ctx, market, children
        )

    assert transport.call_count == 1

    assert [
        row["status"] for row in reports
    ] == ["accepted", "accepted"]


def test_uncertain_submission_never_replays(
    configured, ctx, market
):

    child = arch._order_body(
        configured, market, "buy", 120,
        65000, arch._reserve_nonces(configured, 1)[0],
    )

    with (
        patch.object(
            arch,
            "_post",
            side_effect=arch.ArchAPIError(
                code="transport_uncertain"
            ),
        ) as transport,

        patch.object(
            arch,
            "_get",
            return_value={
                **child,
                "id": 42,
                "state": "open",
                "key": configured["signer"],
            },
        ) as reconcile,
    ):

        reports = arch._submit_batch(
            configured, ctx, market, [child]
        )

    assert transport.call_count == 1
    assert reconcile.call_count == 1

    assert reports[0]["status"] == "accepted"
    assert reports[0]["order_id"] == "42"


def test_confirmed_ladder_no_replay(
    configured, ctx, market, state
):

    request = ladder_request()

    with (
        patch.object(arch, "_context", return_value=ctx),
        patch.object(arch, "_account", return_value=state),
        patch.object(arch, "_check_key"),
    ):

        plan = arch._plan_ladder(request)

        request["confirmed_plan"] = plan

        assert plan["allocated_volume"] == "0.0240"

        def submit(credentials, context, instrument, children, callback):

            assert len(children) == 2

            return [
                arch._accepted(child, "accepted", index + 100)
                for index, child in enumerate(children)
            ]

        with patch.object(
            arch,
            "_submit_batch",
            side_effect=submit,
        ) as transport:

            first = arch.execute(request)
            again = arch.execute(request)

        assert first.success
        assert not again.success
        assert transport.call_count == 1


def test_cancel_exact_scope(
    configured, ctx, market, state
):

    child = arch._order_body(
        configured, market, "buy", 120,
        65000, 123,
    )

    state["orders"] = [
        make_resting(child, configured, 1),
        make_resting(child, configured, 2),
    ]

    remaining = {
        **state,
        "orders": [state["orders"][1]],
    }

    def post(path, payload):

        actions = payload["actions"]

        assert len(actions) == 1

        assert (
            actions[0]["action"]["cancel"]["order_id"]
            == 1
        )

        return {
            "outcomes": [{}],
            "account": remaining,
        }

    with (
        patch.object(arch, "_post", side_effect=post) as send,
        patch.object(arch, "_account", return_value=remaining),
    ):

        result = arch._cancel_exact(
            configured, ctx, ["1"], state
        )

    assert send.call_count == 1
    assert result["verified"]
    assert result["cancelled"] == 1


def test_position_split(market):

    assert arch._split_position_lots(
        market, 1200000
    ) == [550000, 550000, 100000]


def test_protection_classification(configured, market):

    child = arch._order_body(
        configured, market,
        "sell", 10000, 0, 123,
        reducing=True,
        kind={
            "type": "trigger",
            "trigger_price": 80000,
            "above": True,
        },
    )

    row = make_resting(
        child, configured, 44
    )

    assert arch._classification(row) == "take_profit"

    child["kind"]["above"] = False

    assert arch._classification(row) == "stop_loss"


def test_rejected_replacement_preserves_old(
    configured, ctx, market, state
):

    state["positions"] = [
        {"market": 3, "size": 10000}
    ]

    old = arch._order_body(
        configured, market,
        "sell", 10000, 0, 123,
        reducing=True,
        kind={
            "type": "trigger",
            "trigger_price": 85000,
            "above": True,
        },
    )

    state["orders"] = [
        make_resting(old, configured, 99)
    ]

    with (
        patch.object(arch, "_context", return_value=ctx),
        patch.object(arch, "_account", return_value=state),
        patch.object(arch, "_check_key"),

        patch.object(
            arch,
            "_submit_batch",
            return_value=[{"status": "rejected"}],
        ),

        patch.object(arch, "_cancel_exact") as cancel,
    ):

        result = arch.execute({
            "operation": "set_tp",
            "exchange": "arch",
            "account": "amiroo",
            "symbol": "ZEC",
            "side": "long",
            "price": "800",
        })

    assert not result.success
    cancel.assert_not_called()


def test_close_position_reduce_only(
    configured, ctx, market, state
):

    state["positions"] = [
        {"market": 3, "size": -10000}
    ]

    closed = {
        **state,
        "positions": [],
    }

    def submit(
        credentials,
        context,
        instrument,
        children,
        **kwargs,
    ):

        assert kwargs["expected_position"] == -10000

        assert len(children) == 1

        assert children[0]["side"] == "buy"
        assert children[0]["reduce_only"] is True
        assert children[0]["kind"] == {"type": "market"}

        return [
            arch._accepted(children[0], "filled")
        ]

    with (
        patch.object(arch, "_context", return_value=ctx),
        patch.object(arch, "_check_key"),
        patch.object(
            arch,
            "_account",
            side_effect=[state, closed],
        ),
        patch.object(
            arch, "_submit_batch", side_effect=submit
        ),
    ):

        response = arch.execute({
            "operation": "close_position",
            "exchange": "arch",
            "account": "amiroo",
            "symbol": "ZEC",
            "side": "short",
        })

    assert response.success
    assert response.position_action.current_size == "0"


@pytest.mark.parametrize(
    "operation,price,above",
    [
        ("set_tp", "600", False),
        ("set_sl", "800", True),
    ],
)
def test_short_protection_direction(
    configured, ctx, market, state,
    operation, price, above,
):

    state["positions"] = [
        {"market": 3, "size": -10000}
    ]

    with (
        patch.object(
            arch, "_context", return_value=ctx
        ),

        patch.object(
            arch, "_account", return_value=state
        ),

        patch.object(arch, "_check_key"),

        patch.object(
            arch,
            "_submit_batch",
            return_value=[{"status": "rejected"}],
        ) as submit,

        patch.object(arch, "_cancel_exact") as cancel,
    ):

        response = arch.execute({
            "operation": operation,
            "exchange": "arch",
            "account": "amiroo",
            "symbol": "ZEC",
            "side": "short",
            "price": price,
        })

    assert not response.success

    child = submit.call_args.args[3][0]

    assert child["side"] == "buy"
    assert child["reduce_only"] is True
    assert child["kind"]["type"] == "trigger"
    assert child["kind"]["above"] is above

    assert (
        submit.call_args.kwargs["expected_position"]
        == -10000
    )

    cancel.assert_not_called()


def test_trigger_price_metadata(
    configured, ctx, market, state
):

    child = arch._order_body(
        configured,
        market,
        "sell",
        10000,
        0,
        123,
        reducing=True,
        kind={
            "type": "trigger",
            "trigger_price": 80000,
            "above": True,
        },
    )

    state["orders"] = [
        make_resting(child, configured, 88)
    ]

    result = arch._groups(ctx, state)

    assert len(result) == 1
    assert result[0].classification == "take_profit"
    assert result[0].trigger_price == "800"


def test_capacity_change_blocks_submission(
    configured, ctx, market, state
):

    request = ladder_request()

    with (
        patch.object(
            arch, "_context", return_value=ctx
        ),

        patch.object(
            arch, "_account", return_value=state
        ),

        patch.object(arch, "_check_key"),
    ):

        request["confirmed_plan"] = (
            arch._plan_ladder(request)
        )

        crowded = {
            **state,
            "orders": [{} for _ in range(49)],
        }

        with (
            patch.object(
                arch,
                "_account",
                return_value=crowded,
            ),

            patch.object(
                arch, "_submit_batch"
            ) as submit,
        ):

            response = arch.execute(request)

    assert not response.success

    assert (
        "ARCH_MAX_OPEN_ORDERS"
        in response.error.message
    )

    submit.assert_not_called()


def test_rate_limit_never_replays(
    configured, ctx, market
):

    child = arch._order_body(
        configured,
        market,
        "buy",
        120,
        65000,
        arch._reserve_nonces(configured, 1)[0],
    )

    with (
        patch.object(
            arch,
            "_post",
            side_effect=arch.ArchAPIError(
                429, "busy"
            ),
        ) as submit,

        patch.object(
            arch, "_reconcile"
        ) as reconcile,
    ):

        reports = arch._submit_batch(
            configured, ctx, market, [child]
        )

    assert submit.call_count == 1
    reconcile.assert_not_called()

    assert reports[0]["status"] == "unknown"
    assert reports[0]["error"] == "rate_limited"


def test_market_fill_price(
    configured, ctx, market, state
):

    child = arch._order_body(
        configured,
        market,
        "buy",
        100,
        0,
        123,
        kind={"type": "market"},
    )

    outcome = {
        "status": "filled",
        "order_id": None,

        "fills": [
            {
                "account": configured["account"],
                "market": 3,
                "lots": 40,
                "price": 70000,
            },
            {
                "account": configured["account"],
                "market": 3,
                "lots": 60,
                "price": 70010,
            },
        ],
    }

    report = arch._receipt(
        configured,
        child,
        outcome,
        state,
    )

    assert report["status"] == "filled"
    assert report["average_price_atoms"] == "70006"

    assert arch._price(
        ctx,
        market,
        report["average_price_atoms"],
    ) == Decimal("700.06")
