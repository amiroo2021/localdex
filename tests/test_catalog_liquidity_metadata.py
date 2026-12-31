from plugins.trade.canonical import market_liquidity_metadata


def test_base_oi_conversion():
    assert market_liquidity_metadata(
        open_interest="2",
        mark_price="100",
        oi_is_base=True,
    )["open_interest_usd"] == "200"


def test_unknown_units_not_converted():
    result = market_liquidity_metadata(
        open_interest="2",
        mark_price="100",
    )

    assert result["open_interest"] == "2"
    assert "open_interest_usd" not in result


def test_explicit_zero_preserved():
    result = market_liquidity_metadata(
        open_interest_usd="0",
        volume_24h_usd="500",
    )

    assert result["open_interest_usd"] == "0"


def test_invalid_metrics_ignored():
    assert market_liquidity_metadata(
        open_interest="NaN",
        open_interest_usd="-3",
        volume_24h_usd="Infinity",
        mark_price="invalid",
    ) == {}


def test_quote_turnover_price_range():
    from plugins.trade.canonical import verified_quote_turnover

    assert verified_quote_turnover(
        "100", "5000", "45", "55"
    ) == "5000"

    assert verified_quote_turnover(
        "100", "100", "45", "55"
    ) is None

    assert verified_quote_turnover(
        "100", None, "45", "55"
    ) is None


def test_qfex_catalog_exact_liquidity_identity(monkeypatch):
    from plugins.trade.agents import x_qfex_agent as Q

    def public(path, *args):
        if path == "/refdata":
            return {"data": [{
                "symbol": "AAPL-USD",
                "tick_size": "0.01",
                "lot_size": "0.01",
                "min_quantity": "0.01",
            }]}

        return {"data": [
            {
                "ticker_id": "AAPL-USD",
                "base_currency": "AAPL",
                "target_currency": "USD",
                "long_open_interest_usd": "5000",
                "target_volume": "12000",
            },
            {
                "ticker_id": "MSFT-USD",
                "long_open_interest_usd": "999999",
            },
        ]}

    monkeypatch.setattr(Q, "_public_request", public)

    result = Q._list_instruments(
        "account", {"include_liquidity": True}
    )

    assert result.success

    rows = result.data["instruments"]

    assert len(rows) == 1
    assert rows[0]["symbol"] == "AAPL-USD"
    assert rows[0]["open_interest_usd"] == "5000"
    assert rows[0]["volume_24h_usd"] == "12000"
