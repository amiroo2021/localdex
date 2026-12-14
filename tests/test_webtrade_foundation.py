import inspect

import pytest

import webtrade as W


def test_default_configuration():
    config = W.WebConfig("test-password")
    assert config.host == "0.0.0.0"
    assert config.port == 9001
    assert "test-password" not in repr(config)


def test_config_uses_installation_env(monkeypatch, tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "WEB_PASSWORD=test-password\n"
        "WEB_HINT=test-hint\n"
        "WEB_PORT=9010\n"
        "WEB_HOST=127.0.0.1\n"
    )

    monkeypatch.setattr(W, "env_file", lambda: path)
    monkeypatch.setenv("WEB_PASSWORD", "ignored")

    config = W.WebConfig.load()

    assert config.password == "test-password"
    assert config.hint == "test-hint"
    assert config.port == 9010
    assert config.host == "127.0.0.1"


@pytest.mark.parametrize("password", ["", " ", "   "])
def test_missing_password(monkeypatch, tmp_path, password):
    path = tmp_path / ".env"
    path.write_text(f'WEB_PASSWORD="{password}"\n')
    monkeypatch.setattr(W, "env_file", lambda: path)

    with pytest.raises(ValueError, match="WEB_PASSWORD"):
        W.WebConfig.load()


@pytest.mark.parametrize("port", ["0", "-1", "65536", "bad"])
def test_invalid_port(monkeypatch, tmp_path, port):
    path = tmp_path / ".env"
    path.write_text(
        f"WEB_PASSWORD=test\nWEB_PORT={port}\n"
    )
    monkeypatch.setattr(W, "env_file", lambda: path)

    with pytest.raises(ValueError):
        W.WebConfig.load()


def test_invalid_host(monkeypatch, tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "WEB_PASSWORD=test\nWEB_HOST=invalid\n"
    )
    monkeypatch.setattr(W, "env_file", lambda: path)

    with pytest.raises(ValueError):
        W.WebConfig.load()


def test_password_interpolation_disabled(monkeypatch, tmp_path):
    path = tmp_path / ".env"
    path.write_text("WEB_PASSWORD=${EXAMPLE}\n")
    monkeypatch.setenv("EXAMPLE", "not-the-password")
    monkeypatch.setattr(W, "env_file", lambda: path)

    assert W.WebConfig.load().password == "${EXAMPLE}"


def test_session_rotation():
    auth = W.AuthStore()
    old, session = auth.create()

    status, new = auth.login(
        "127.0.0.1", old, session.csrf, "secret", "secret"
    )

    assert status == "ok"
    assert new != old
    assert auth.get(old) is None
    assert auth.get(new).authenticated
    assert auth.get(new).csrf != session.csrf


def test_wrong_password():
    auth = W.AuthStore()
    token, session = auth.create()

    assert auth.login(
        "ip", token, session.csrf, "wrong", "secret"
    ) == ("invalid", None)

    assert not auth.get(token).authenticated


def test_unicode_password():
    auth = W.AuthStore()
    token, session = auth.create()

    status, new = auth.login(
        "ip", token, session.csrf, "secret🔑", "secret🔑"
    )

    assert status == "ok"
    assert auth.get(new).authenticated


@pytest.mark.parametrize("csrf", ["", "wrong", "🔑"])
def test_invalid_csrf(csrf):
    auth = W.AuthStore()
    token, session = auth.create()

    assert auth.login(
        "ip", token, csrf, "secret", "secret"
    ) == ("csrf", None)


def test_login_rate_limit():
    now = [1000]
    auth = W.AuthStore(clock=lambda: now[0])
    token, session = auth.create()

    for _ in range(W.LOGIN_LIMIT):
        assert auth.login(
            "ip", token, session.csrf, "wrong", "secret"
        )[0] == "invalid"

    assert auth.login(
        "ip", token, session.csrf, "secret", "secret"
    )[0] == "limited"

    now[0] += W.LOGIN_WINDOW + 1
    token, session = auth.create()

    assert auth.login(
        "ip", token, session.csrf, "secret", "secret"
    )[0] == "ok"


def test_global_login_limit():
    auth = W.AuthStore()
    token, session = auth.create()

    for i in range(W.GLOBAL_LOGIN_LIMIT):
        assert auth.login(
            str(i), token, session.csrf, "wrong", "secret"
        )[0] == "invalid"

    assert auth.login(
        "another-ip", token, session.csrf, "secret", "secret"
    )[0] == "limited"


def test_session_expiration():
    now = [1000]
    auth = W.AuthStore(clock=lambda: now[0])
    token, _ = auth.create(authenticated=True)

    now[0] += W.SESSION_TTL + 1

    assert auth.get(token) is None


def test_anonymous_session_expiration():
    now = [1000]
    auth = W.AuthStore(clock=lambda: now[0])
    token, _ = auth.create()

    now[0] += W.LOGIN_WINDOW + 1

    assert auth.get(token) is None


def test_session_capacity(monkeypatch):
    monkeypatch.setattr(W, "MAX_SESSIONS", 2)
    auth = W.AuthStore()

    first, _ = auth.create()
    auth.create()

    assert auth.create() == (None, None)

    auth.revoke(first)
    assert auth.create()[0] is not None


def test_logout_requires_csrf():
    auth = W.AuthStore()
    token, session = auth.create(authenticated=True)

    assert not auth.logout(token, "wrong")
    assert auth.get(token) is not None
    assert auth.logout(token, session.csrf)
    assert auth.get(token) is None


def test_anonymous_logout_rejected():
    auth = W.AuthStore()
    token, session = auth.create()
    assert not auth.logout(token, session.csrf)


def test_login_page_escapes_hint():
    auth = W.AuthStore()
    _, session = auth.create()

    result = W.login_page(session, "<script>alert(1)</script>")

    assert "<script>" not in result
    assert "&lt;script&gt;" in result
    assert 'type="password"' in result
    assert session.csrf in result


def test_home_page_modules():
    auth = W.AuthStore()
    _, session = auth.create(authenticated=True)
    result = W.home_page(session)

    for path, (title, _) in W.MODULES.items():
        assert path in result
        assert title in result

    assert "<title>WebTrade</title>" in result
    assert "LocalDex WebTrade" not in result
    assert 'action="/logout"' in result


@pytest.mark.parametrize("path", list(W.MODULES))
def test_module_placeholder(path):
    auth = W.AuthStore()
    _, session = auth.create(authenticated=True)

    result = W.module_page(session, path)

    assert W.MODULES[path][0] in result
    assert "not yet available" in result
    assert "No trading or backtesting operations" in result


def test_no_hardcoded_installation():
    source = inspect.getsource(W)

    for forbidden in (
        "/root/localdex",
        "/root/portabledex",
        "/root/mydex",
        "localdex.service",
        "HERMES_HOME",
    ):
        assert forbidden not in source


def test_no_trading_dependencies():
    source = inspect.getsource(W)

    for forbidden in (
        "TradeDesk",
        "SpotDesk",
        "x_lighter_agent",
        "dry_run",
        "subprocess",
    ):
        assert forbidden not in source
