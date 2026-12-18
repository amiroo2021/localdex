"""Offline security tests for Exchange Aggregates management."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import webtrade
from plugins.exchange import web_routes as routes


@pytest.fixture
def environment(monkeypatch):
    auth = webtrade.AuthStore()
    token, session = auth.create(authenticated=True)

    desk = Mock()

    handler = Mock()
    handler.server = SimpleNamespace(
        auth=auth,
        desk=Mock(return_value=desk),
    )
    handler._token.return_value = token

    stored = {
        "operation": routes.AGGREGATE_CONFIRMATION,
        "exchange": "arcus",
        "accounts": ["account1", "account2"],
        "selected": object(),
        "fingerprint": ("confirmed",),
        "action": "close_position",
        "price": None,
        "review": "Close BTC positions on two accounts.",
    }

    prepare = Mock(return_value=stored)
    execute = Mock(return_value="Verified accounts: 2/2")

    monkeypatch.setattr(
        routes, "prepare_management", prepare
    )
    monkeypatch.setattr(
        routes, "execute_management", execute
    )

    def post(path, form):
        handler.path = path
        handler._form.return_value = form
        handler._respond.reset_mock()

        handled = routes.handle_post(
            handler,
            page=lambda body: body,
            header=lambda session: "",
            consume_order_preview=(
                webtrade.consume_order_preview
            ),
            preview_ttl=webtrade.ORDER_PREVIEW_TTL,
        )

        assert handled is True

        return handler._respond.call_args.args

    def preview():
        status, body = post(
            "/exchange/preview",
            {
                "csrf": session.csrf,
                "exchange": "arcus",
                "identity": '["BTC","BTC","buy"]',
                "action": "close_position",
                "price": "",
            },
        )

        assert status == 200
        assert "Confirm Live Operation" in body

        return auth.order_previews[token][0]

    def confirm(confirmation, csrf=None):
        return post(
            "/exchange/confirm",
            {
                "csrf": (
                    session.csrf if csrf is None else csrf
                ),
                "confirmation": confirmation,
            },
        )

    return SimpleNamespace(
        auth=auth,
        token=token,
        session=session,
        handler=handler,
        desk=desk,
        stored=stored,
        prepare=prepare,
        execute=execute,
        post=post,
        preview=preview,
        confirm=confirm,
    )


def test_preview_never_executes(environment):
    e = environment
    e.preview()
    e.prepare.assert_called_once()
    e.execute.assert_not_called()


def test_confirm_executes_once(environment):
    e = environment
    confirmation = e.preview()

    status, body = e.confirm(confirmation)

    assert status == 200
    assert "Verified accounts: 2/2" in body

    e.execute.assert_called_once_with(
        e.desk, e.stored
    )


def test_confirmation_replay_blocked(environment):
    e = environment
    confirmation = e.preview()

    assert e.confirm(confirmation)[0] == 200
    assert e.confirm(confirmation)[0] != 200

    assert e.execute.call_count == 1


def test_invalid_csrf_blocked(environment):
    e = environment
    confirmation = e.preview()

    assert e.confirm(
        confirmation, csrf="incorrect"
    )[0] == 403

    e.execute.assert_not_called()


def test_invalid_confirmation_blocked(environment):
    e = environment
    e.preview()

    assert e.confirm("invalid-token")[0] != 200
    e.execute.assert_not_called()


def test_expired_confirmation_blocked(environment):
    e = environment
    confirmation = e.preview()

    e.auth.order_previews[e.token] = (
        confirmation,
        e.auth.clock() - 1,
        e.stored,
    )

    assert e.confirm(confirmation)[0] != 200
    e.execute.assert_not_called()


def test_cross_session_confirmation_blocked(environment):
    e = environment
    confirmation = e.preview()

    other_token, other_session = e.auth.create(
        authenticated=True
    )

    e.handler._token.return_value = other_token

    assert e.confirm(
        confirmation, csrf=other_session.csrf
    )[0] != 200

    e.execute.assert_not_called()


def test_revoked_session_blocked(environment):
    e = environment
    confirmation = e.preview()

    e.auth.revoke(e.token)

    assert e.confirm(confirmation)[0] == 403
    e.execute.assert_not_called()


def test_unauthenticated_session_blocked(environment):
    e = environment

    token, session = e.auth.create(
        authenticated=False
    )

    e.handler._token.return_value = token

    assert e.confirm(
        "anything", csrf=session.csrf
    )[0] == 403

    e.execute.assert_not_called()


def test_wrong_confirmation_type_blocked(environment):
    e = environment
    confirmation = e.preview()

    e.auth.order_previews[e.token] = (
        confirmation,
        e.auth.clock() + 60,
        {"operation": "new_order"},
    )

    assert e.confirm(confirmation)[0] == 409
    e.execute.assert_not_called()


def test_confirm_cannot_override_action(environment):
    e = environment
    confirmation = e.preview()

    status, _ = e.post(
        "/exchange/confirm",
        {
            "csrf": e.session.csrf,
            "confirmation": confirmation,
            "action": "cancel_order_group",
        },
    )

    assert status == 400
    e.execute.assert_not_called()


def test_confirm_cannot_override_price(environment):
    e = environment
    confirmation = e.preview()

    status, _ = e.post(
        "/exchange/confirm",
        {
            "csrf": e.session.csrf,
            "confirmation": confirmation,
            "price": "1",
        },
    )

    assert status == 400
    e.execute.assert_not_called()


def test_query_parameters_rejected(environment):
    e = environment
    confirmation = e.preview()

    status, _ = e.post(
        "/exchange/confirm?action=close_position",
        {
            "csrf": e.session.csrf,
            "confirmation": confirmation,
        },
    )

    assert status == 400
    e.execute.assert_not_called()


def test_execution_exception_not_replayed(environment):
    e = environment
    confirmation = e.preview()

    e.execute.side_effect = RuntimeError(
        "Unknown execution outcome"
    )

    status, body = e.confirm(confirmation)

    assert status == 502
    assert "uncertain" in body.lower()

    assert e.confirm(confirmation)[0] != 200
    assert e.execute.call_count == 1


def test_new_preview_replaces_old_confirmation(environment):
    e = environment

    first = e.preview()
    second = e.preview()

    assert first != second
    assert e.confirm(first)[0] != 200
    e.execute.assert_not_called()


@pytest.mark.parametrize(
    "action,price",
    [
        ("close_position", None),
        ("set_tp", "65000"),
        ("set_sl", "35000"),
    ],
)
def test_position_execution_routes_to_engine(
    monkeypatch, action, price
):
    execute = Mock(return_value="engine result")

    monkeypatch.setattr(
        routes.engine,
        "execute_position_operation",
        execute,
    )

    desk = Mock()
    selected = object()
    accounts = ["a", "b"]
    fingerprint = ("confirmed",)

    stored = {
        "operation": routes.AGGREGATE_CONFIRMATION,
        "exchange": "arcus",
        "accounts": accounts,
        "selected": selected,
        "fingerprint": fingerprint,
        "action": action,
        "price": price,
    }

    assert routes.execute_management(
        desk, stored
    ) == "engine result"

    execute.assert_called_once_with(
        desk,
        "arcus",
        accounts,
        selected,
        fingerprint,
        action,
        price,
    )


def test_cancellation_routes_to_engine(monkeypatch):
    execute = Mock(return_value="cancel result")

    monkeypatch.setattr(
        routes.engine,
        "execute_group_cancellation",
        execute,
    )

    desk = Mock()
    selected = object()
    accounts = ["a", "b"]
    fingerprint = ("confirmed orders",)

    stored = {
        "operation": routes.AGGREGATE_CONFIRMATION,
        "exchange": "arcus",
        "accounts": accounts,
        "selected": selected,
        "fingerprint": fingerprint,
        "action": "cancel_order_group",
        "price": None,
    }

    assert routes.execute_management(
        desk, stored
    ) == "cancel result"

    execute.assert_called_once_with(
        desk,
        "arcus",
        accounts,
        selected,
        fingerprint,
    )


def test_wrong_engine_confirmation_rejected():
    with pytest.raises(ValueError):
        routes.execute_management(
            Mock(), {"operation": "new_order"}
        )


def test_result_html_escaped():
    body = routes.report_html(
        '<script>alert("test")</script>'
    )

    assert "<script>" not in body
    assert "&lt;script&gt;" in body
