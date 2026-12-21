from decimal import Decimal as D
from unittest.mock import Mock

import pytest
import paths

from plugins.trade.agents import x_azverse_agent as az

CREDS = {"account": "test"}
NATIVE = "hype_usdt"


def profit(
    ident="1",
    tp="54",
    sl=None,
    symbol=NATIVE,
    side="SHORT",
):
    return {
        "profitId": ident,
        "symbol": symbol,
        "positionSide": side,
        "state": "NOT_TRIGGERED",
        "triggerProfitPrice": tp,
        "triggerStopPrice": sl,
    }


def envelope(rows, page=1, total=None):
    return {
        "items": rows,
        "page": page,
        "ps": 100,
        "total": len(rows) if total is None else total,
    }


@pytest.mark.parametrize("count", [0, 1, 100, 101, 200, 250])
def test_complete_pagination(monkeypatch, count):
    rows = [profit(str(i + 1)) for i in range(count)]
    calls = []

    def get(credentials, path, query):
        assert path == az.PROFIT_LIST_PATH
        assert query["symbol"] == NATIVE
        assert query["state"] == "UNFINISHED"

        page = query["page"]
        calls.append(page)

        start = (page - 1) * 100

        return envelope(
            rows[start:start + 100],
            page=page,
            total=count,
        )

    monkeypatch.setattr(az, "_signed_get", get)

    actual = az._fetch_open_profits(CREDS, NATIVE)

    assert actual == rows
    assert len(calls) == max(1, (count + 99) // 100)


@pytest.mark.parametrize(
    "defect",
    [
        "duplicate",
        "missing_id",
        "wrong_symbol",
        "wrong_side",
        "missing_state",
        "wrong_page",
        "wrong_size",
        "missing_total",
        "short_page",
        "changed_total",
    ],
)
def test_invalid_snapshot_rejected(monkeypatch, defect):
    rows = [profit("1")]
    payload = envelope(rows)

    if defect == "duplicate":
        payload = envelope([profit("1"), profit("1")])

    elif defect == "missing_id":
        rows[0].pop("profitId")

    elif defect == "wrong_symbol":
        rows[0]["symbol"] = "btc_usdt"

    elif defect == "wrong_side":
        rows[0]["positionSide"] = "UNKNOWN"

    elif defect == "missing_state":
        rows[0].pop("state")

    elif defect == "wrong_page":
        payload["page"] = 2

    elif defect == "wrong_size":
        payload["ps"] = 10

    elif defect == "missing_total":
        payload.pop("total")

    elif defect == "short_page":
        payload["total"] = 101

    elif defect == "changed_total":
        first = envelope(
            [profit(str(i + 1)) for i in range(100)],
            total=101,
        )
        second = envelope(
            [profit("101")],
            page=2,
            total=102,
        )

        monkeypatch.setattr(
            az,
            "_signed_get",
            Mock(side_effect=[first, second]),
        )

        with pytest.raises(ValueError):
            az._fetch_open_profits(CREDS, NATIVE)

        return

    monkeypatch.setattr(
        az, "_signed_get", Mock(return_value=payload)
    )

    with pytest.raises(ValueError):
        az._fetch_open_profits(CREDS, NATIVE)


def test_duplicate_across_pages(monkeypatch):
    first = envelope(
        [profit(str(i + 1)) for i in range(100)],
        total=101,
    )

    second = envelope(
        [profit("1")],
        page=2,
        total=101,
    )

    monkeypatch.setattr(
        az,
        "_signed_get",
        Mock(side_effect=[first, second]),
    )

    with pytest.raises(ValueError):
        az._fetch_open_profits(CREDS, NATIVE)


def test_exact_native_and_side():
    correct = profit("1")

    rows = [
        correct,
        profit("2", symbol="hype_usdc"),
        profit("3", side="LONG"),
    ]

    assert az._profits_for_position(
        rows, NATIVE, "short"
    ) == [correct]


@pytest.mark.parametrize(
    "rows,expected",
    [
        ([profit("1")], True),
        ([], False),
        ([profit("1", tp="53")], False),
        ([profit("1"), profit("2")], False),
        ([profit("1"), profit("2", tp="53")], False),
    ],
)
def test_strict_tp_verification(rows, expected):
    assert az._protection_verified(
        rows, "tp", D("54"), False
    ) is expected


def test_removal_cannot_ignore_active_record():
    rows = [profit("1")]

    assert not az._protection_verified(
        rows,
        "tp",
        D("0"),
        True,
        ignored_ids={"1"},
        cleared_ids={"1"},
    )


def test_removal_preserves_other_leg():
    rows = [profit("1", tp=None, sl="80")]

    assert az._protection_verified(
        rows, "tp", D("0"), True
    )


@pytest.fixture
def handler(monkeypatch):
    monkeypatch.setattr(
        az, "_lookup_credentials",
        Mock(return_value=CREDS),
    )

    monkeypatch.setattr(
        az, "_find_position_row",
        Mock(return_value={
            "symbol": NATIVE,
            "positionSize": "17.35",
            "positionSide": "SHORT",
        }),
    )

    monkeypatch.setattr(
        az, "_is_dry_run",
        Mock(return_value=False),
    )

    monkeypatch.setattr(
        az.time, "sleep", Mock()
    )

    write = Mock(return_value={})

    monkeypatch.setattr(
        az, "_signed_request", write
    )

    def run(snapshots, price="54", kind="tp"):
        fetch = Mock(side_effect=snapshots)

        monkeypatch.setattr(
            az, "_fetch_open_profits", fetch
        )

        response = az._handle_set_protection(
            "test",
            {
                "symbol": "HYPE",
                "side": "sell",
                "price": price,
            },
            kind,
        )

        return response, write, fetch

    return run


def test_same_price_no_mutation(handler):
    response, write, fetch = handler(
        [[profit("1")]]
    )

    assert response.success
    assert response.position_action.verified
    write.assert_not_called()


def test_ambiguous_records_no_mutation(handler):
    response, write, fetch = handler(
        [[profit("1"), profit("2", tp="53")]]
    )

    assert not response.success
    assert response.error.code == (
        "PROTECTION_RECORDS_AMBIGUOUS"
    )

    write.assert_not_called()


def test_delayed_verification_single_mutation(handler):
    response, write, fetch = handler([
        [profit("1", tp="53")],
        [profit("1", tp="53")],
        [profit("1", tp="54")],
    ])

    assert response.success
    assert response.position_action.verified
    assert write.call_count == 1
    assert fetch.call_count == 3


def test_acknowledged_but_not_visible(handler):
    response, write, fetch = handler(
        [[profit("1", tp="53")]] * 6
    )

    assert not response.success
    assert response.error.code == (
        "PROTECTION_VERIFICATION_PENDING"
    )
    assert response.position_action.status == (
        "accepted_pending"
    )
    assert not response.position_action.verified
    assert write.call_count == 1
    assert fetch.call_count == 6


def test_post_ack_read_errors(handler):
    response, write, fetch = handler(
        [[profit("1", tp="53")]]
        + [RuntimeError("read unavailable")] * 5
    )

    assert not response.success
    assert response.error.code == (
        "PROTECTION_VERIFICATION_PENDING"
    )
    assert write.call_count == 1


def test_initial_read_error_prevents_write(handler):
    response, write, fetch = handler(
        [RuntimeError("read unavailable")]
    )

    assert not response.success
    write.assert_not_called()


def test_opposite_leg_preserved(handler):
    response, write, fetch = handler([
        [profit("1", tp="53", sl="80")],
        [profit("1", tp="54", sl="80")],
    ])

    assert response.success
    assert response.position_action.verified
    assert write.call_count == 1

    body = write.call_args.kwargs["body"]

    assert D(body["triggerProfitPrice"]) == D("54")
    assert D(body["triggerStopPrice"]) == D("80")


def test_opposite_leg_disappearance_not_verified(handler):
    response, write, fetch = handler(
        [[profit("1", tp="53", sl="80")]]
        + [[profit("1", tp="54", sl=None)]] * 5
    )

    assert not response.success
    assert not response.position_action.verified
    assert write.call_count == 1


def test_removal_still_visible(handler):
    response, write, fetch = handler(
        [[profit("1")]] * 6,
        price="0",
    )

    assert not response.success
    assert not response.position_action.verified
    assert not response.position_action.removed
    assert write.call_count == 1


def test_removal_confirmed_absent(handler):
    response, write, fetch = handler(
        [[profit("1")], []],
        price="0",
    )

    assert response.success
    assert response.position_action.verified
    assert response.position_action.removed
    assert write.call_count == 1


# ===== FINAL PROTECTION SAFETY TESTS =====

@pytest.mark.parametrize(
    "value",
    ["-1", "-0.001", "NaN", "Infinity", "invalid"],
)
def test_invalid_native_protection_price(value):
    with pytest.raises(ValueError):
        az._protection_price(
            profit(tp=value), "tp"
        )


@pytest.mark.parametrize("value", [None, "", "0", "0.0"])
def test_absent_native_protection_price(value):
    assert az._protection_price(
        profit(tp=value), "tp"
    ) is None


def test_negative_existing_tp_prevents_mutation(handler):
    response, write, fetch = handler([
        [profit("1", tp="-54")]
    ])

    assert not response.success
    write.assert_not_called()


def test_combined_tp_removal_blocked(handler):
    response, write, fetch = handler(
        [[profit("1", tp="54", sl="80")]],
        price="0",
    )

    assert not response.success
    assert response.error.code == (
        "PROTECTION_REMOVAL_UNQUALIFIED"
    )

    write.assert_not_called()


def test_combined_sl_removal_blocked(handler):
    response, write, fetch = handler(
        [[profit("1", tp="54", sl="80")]],
        price="0",
        kind="sl",
    )

    assert not response.success
    assert response.error.code == (
        "PROTECTION_REMOVAL_UNQUALIFIED"
    )

    write.assert_not_called()


def test_inconsistent_position_snapshot_blocked(
    handler, monkeypatch
):
    monkeypatch.setattr(
        az,
        "_find_position_row",
        Mock(return_value={
            "symbol": NATIVE,
            "positionSize": "17.35",
            "positionSide": "SHORT",
            "profitId": "123",
            "triggerProfitPrice": "53",
        }),
    )

    response, write, fetch = handler([[]])

    assert not response.success
    assert response.error.code == (
        "PROTECTION_SNAPSHOT_INCONSISTENT"
    )

    write.assert_not_called()


def test_unknown_post_submission(handler):
    az._signed_request.side_effect = TimeoutError(
        "Simulated interrupted acknowledgement"
    )

    response, write, fetch = handler([
        [profit("1", tp="53")]
    ])

    assert not response.success

    assert response.error.code == (
        "PROTECTION_SUBMISSION_UNKNOWN"
    )

    assert response.position_action.status == (
        "submission_unknown"
    )

    assert not response.position_action.verified
    assert write.call_count == 1
    assert fetch.call_count == 1


def test_opposite_leg_warning_visible(handler):
    response, write, fetch = handler(
        [[profit("1", tp="53", sl="80")]]
        + [[profit("1", tp="54", sl=None)]] * 5
    )

    assert not response.success
    assert not response.position_action.verified

    assert "WARNING" in response.position_action.message
    assert "Opposite SL" in response.position_action.message

    assert write.call_count == 1


def test_create_new_tp(handler):
    response, write, fetch = handler([
        [],
        [profit("1", tp="54")],
    ])

    assert response.success
    assert response.position_action.verified
    assert write.call_count == 1

    assert write.call_args.args[2] == (
        az.PROFIT_CREATE_PATH
    )

    body = write.call_args.kwargs["body"]

    assert body["symbol"] == NATIVE
    assert body["positionSide"] == "SHORT"
    assert D(body["origQty"]) == D("17.35")
    assert D(body["triggerProfitPrice"]) == D("54")


def test_update_sl_preserves_tp(handler):
    response, write, fetch = handler(
        [
            [profit("1", tp="54", sl="80")],
            [profit("1", tp="54", sl="85")],
        ],
        price="85",
        kind="sl",
    )

    assert response.success
    assert response.position_action.verified
    assert write.call_count == 1

    body = write.call_args.kwargs["body"]

    assert D(body["triggerProfitPrice"]) == D("54")
    assert D(body["triggerStopPrice"]) == D("85")
