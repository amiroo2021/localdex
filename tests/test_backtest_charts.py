"""Portable GoldenFib chart regression contracts."""

import copy
import io
import logging
import subprocess
import sys
import xml.etree.ElementTree as ET

from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from plugins.backtest import charts, chart_layout


def make_result(
    side="BUY",
    n=0,
    count=None,
    provider="binance",
    market="spot",
    missing=False,
):
    if count is None:
        count = n + 3

    sign = -1 if side == "BUY" else 1

    levels = [
        {
            "id": f"P{i}",
            "step": i,
            "price": 1000 + sign * i * 10,
            "kind": (
                "ACTIVE" if i == n else "NEXT"
            ),
            "label": f"P{i}",
        }
        for i in range(count)
    ]

    shared_tp = (
        1100 if side == "BUY" else 900
    ) if n == 0 else levels[n - 1]["price"]

    metric = None if missing else 1000.0

    request = NS(
        provider=provider,
        symbol=(
            "XAUUSD"
            if provider == "dukascopy"
            else "BTCUSDT"
        ),
        market=market,
        price_side="bid",
        percentage="0.1",
        aggressor_source="candle",
    )

    history = {
        str(i): {
            "ladder_buy_vwap": 1001.0,
            "ladder_sell_vwap": 999.0,
            "ladder_delta_ratio": 0.1,
            "buy_vwap": 1001.0,
            "sell_vwap": 999.0,
            "delta_ratio": (
                0.1 if i % 2 == 0 else -0.1
            ),
        }
        for i in range(n + 1)
    }

    flow = {
        "status": "COMPLETE",
        "source": "candle",
        "ladder": {
            "status": "COMPLETE",
            "buy_vwap": 1001.0,
            "sell_vwap": 999.0,
            "delta_ratio": 0.1,
        },
        "step": {
            "status": "COMPLETE",
            "buy_vwap": 1002.0,
            "sell_vwap": 998.0,
            "delta_ratio": -0.1,
        },
        "per_step": history,
    }

    replay = NS(
        engine=NS(
            state=NS(shared_tp=shared_tp)
        ),
        state_payload={
            "n": n,
            "levels": levels,
        },
        metric_display=NS(
            ladder_vwap=metric,
            step_vwap=metric,
            ladder_poc=metric,
            step_poc=metric,
            ladder_val=None if missing else 990,
            ladder_vah=None if missing else 1010,
        ),
        klines=[[0, 0, 0, 0, 1005.0]],
    )

    side_result = NS(
        side=side,
        replay=replay,
        aggressive_flow=flow,
    )

    result = NS(
        request=request,
        sides=(side_result,),
    )

    return result, side_result


def assert_jpeg(data):
    from PIL import Image

    assert isinstance(data, bytes)
    assert data.startswith(b"\xff\xd8")
    assert data.endswith(b"\xff\xd9")

    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "JPEG"
        assert image.width == 2000
        assert 1900 <= image.height <= 5000
        assert len(data) <= 16 * 1024 * 1024
        assert image.mode == "RGB"
        image.load()


def assert_svg(data):
    assert isinstance(data, bytes)

    root = ET.fromstring(data)

    assert root.tag.endswith("svg")


@pytest.fixture(autouse=True)
def reject_internal_render_errors(caplog):
    with caplog.at_level(
        logging.ERROR,
        logger=charts.__name__,
    ):
        yield

    failures = [
        record.getMessage()
        for record in caplog.records
        if record.name == charts.__name__
        and record.levelno >= logging.ERROR
    ]

    assert not failures, failures


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("n", [0, 1, 5, 14, 20, 40])
def test_multistep_jpeg(side, n):
    result, item = make_result(
        side=side,
        n=n,
    )

    before = copy.deepcopy(result)

    data = charts.render_chart(result, item)

    assert_jpeg(data)
    assert result == before


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("n", [0, 1, 5, 20, 40])
def test_multistep_svg(side, n):
    result, item = make_result(
        side=side,
        n=n,
    )

    before = copy.deepcopy(result)

    data = charts.render_chart(
        result,
        item,
        image_format="svg",
    )

    assert_svg(data)
    assert result == before


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("n", [0, 5, 40])
def test_exact_canonical_mapping(side, n):
    result, item = make_result(side=side, n=n)
    before = copy.deepcopy(result)
    sentinel = object()

    with patch.object(
        chart_layout, "build_chart_scene",
        return_value=sentinel,
    ) as builder, patch.object(
        chart_layout, "render_jpeg",
        return_value=b"mapping",
    ) as renderer:
        assert charts.render_chart(result, item) == b"mapping"

    builder.assert_called_once()
    renderer.assert_called_once_with(sentinel)

    kwargs = builder.call_args.kwargs

    assert kwargs["side"] == side
    assert kwargs["n"] == n
    assert kwargs["shared_tp"] == float(
        item.replay.engine.state.shared_tp
    )
    assert kwargs["current"] == 1005.0

    assert kwargs["ladder_flow"]["buy_vwap"] == 1001.0
    assert kwargs["ladder_flow"]["sell_vwap"] == 999.0
    assert kwargs["step_flow"]["buy_vwap"] == 1002.0
    assert kwargs["step_flow"]["sell_vwap"] == 998.0

    assert len(kwargs["history"]) == n + 1
    assert {int(k) for k in kwargs["history"]} == set(range(n + 1))

    for index, level in enumerate(kwargs["levels"]):
        assert level["level"] == f"P{index}"
        assert level["price"] == float(
            item.replay.state_payload["levels"][index]["price"]
        )

    assert kwargs["metrics"] == {
        "ladder_vwap": 1000.0,
        "step_vwap": 1000.0,
        "ladder_poc": 1000.0,
        "step_poc": 1000.0,
    }
    assert kwargs["value_area"] == (990.0, 1010.0)
    assert result == before


def test_zero_shared_tp_preserved():
    result, item = make_result(side="SELL")
    item.replay.engine.state.shared_tp = 0

    with patch.object(
        chart_layout, "build_chart_scene",
        wraps=chart_layout.build_chart_scene,
    ) as builder:
        data = charts.render_chart(result, item)

    assert builder.call_args.kwargs["shared_tp"] == 0.0
    assert_jpeg(data)


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("image_format", ["jpeg", "svg"])
def test_missing_optional_metrics(side, image_format):
    result, item = make_result(
        side=side,
        missing=True,
    )

    item.aggressive_flow = {
        "status": "EMPTY",
        "ladder": {},
        "step": {},
        "per_step": {},
    }

    data = charts.render_chart(
        result,
        item,
        image_format=image_format,
    )

    if image_format == "jpeg":
        assert_jpeg(data)
    else:
        assert_svg(data)


@pytest.mark.parametrize("value", [
    float("nan"),
    float("inf"),
    float("-inf"),
    None,
    "invalid",
])
def test_nonfinite_optional_metrics(value):
    result, item = make_result()

    metrics = item.replay.metric_display

    for name in (
        "ladder_vwap", "step_vwap",
        "ladder_poc", "step_poc",
        "ladder_val", "ladder_vah",
    ):
        setattr(metrics, name, value)

    with patch.object(
        chart_layout, "build_chart_scene",
        wraps=chart_layout.build_chart_scene,
    ) as builder:
        data = charts.render_chart(result, item)

    kwargs = builder.call_args.kwargs

    assert kwargs["metrics"] == {
        "ladder_vwap": None,
        "step_vwap": None,
        "ladder_poc": None,
        "step_poc": None,
    }
    assert kwargs["value_area"] is None
    assert_jpeg(data)


@pytest.mark.parametrize("price_side", ["bid", "ask"])
def test_dukascopy_aggressor_unavailable(price_side):
    result, item = make_result(provider="dukascopy")
    result.request.price_side = price_side

    with patch.object(
        chart_layout, "build_chart_scene",
        wraps=chart_layout.build_chart_scene,
    ) as builder:
        data = charts.render_chart(result, item)

    kwargs = builder.call_args.kwargs

    assert kwargs["symbol"] == "XAUUSD"
    assert kwargs["market"] == f"DUKASCOPY {price_side.upper()}"
    assert kwargs["ladder_flow"] == {}
    assert kwargs["step_flow"] == {}
    assert kwargs["history"] == {}
    assert kwargs["unavailable_reason"]
    assert_jpeg(data)


def test_level_order_normalization():
    result, item = make_result(n=5)
    item.replay.state_payload["levels"].reverse()
    before = copy.deepcopy(result)

    with patch.object(
        chart_layout, "build_chart_scene",
        wraps=chart_layout.build_chart_scene,
    ) as builder:
        charts.render_chart(result, item, image_format="svg")

    levels = builder.call_args.kwargs["levels"]

    assert [level["level"] for level in levels] == [
        f"P{i}" for i in range(8)
    ]
    assert result == before


@pytest.mark.parametrize("image_format", [
    "png", "gif", "pdf", "", None,
])
def test_unsupported_format(image_format):
    result, item = make_result()

    with pytest.raises(
        ValueError,
        match="UNSUPPORTED_CHART_FORMAT",
    ):
        charts.render_chart(
            result,
            item,
            image_format=image_format,
        )


def test_unrelated_side_rejected():
    result, item = make_result()

    unrelated = copy.deepcopy(item)

    with pytest.raises(
        ValueError,
        match="CHART_SIDE_NOT_IN_RESULT",
    ):
        charts.render_chart(result, unrelated)


def test_empty_candles_rejected():
    result, item = make_result()

    item.replay.klines = []

    with pytest.raises(
        ValueError,
        match="CHART_RESULT_HAS_NO_CANDLES",
    ):
        charts.render_chart(result, item)


def test_empty_levels_rejected():
    result, item = make_result()

    item.replay.state_payload["levels"] = []

    with pytest.raises(
        ValueError,
        match="CHART_RESULT_HAS_NO_LEVELS",
    ):
        charts.render_chart(result, item)


@pytest.mark.parametrize("n", [
    -1, True, 1.5, "1",
])
def test_invalid_active_step(n):
    result, item = make_result()

    item.replay.state_payload["n"] = n

    with pytest.raises(
        ValueError,
        match="INVALID_CHART_STEP",
    ):
        charts.render_chart(result, item)


def test_missing_active_step():
    result, item = make_result()

    item.replay.state_payload["n"] = 100

    with pytest.raises(
        ValueError,
        match="CHART_ACTIVE_STEP_NOT_FOUND",
    ):
        charts.render_chart(result, item)


@pytest.mark.parametrize("value", [
    None,
    float("nan"),
    float("inf"),
    float("-inf"),
    "invalid",
])
def test_invalid_required_price(value):
    result, item = make_result()

    item.replay.state_payload[
        "levels"
    ][0]["price"] = value

    with pytest.raises(
        ValueError,
        match="INVALID_CHART_NUMBER",
    ):
        charts.render_chart(result, item)


def test_duplicate_level_rejected():
    result, item = make_result()

    levels = item.replay.state_payload["levels"]

    levels[1]["step"] = 0
    levels[1]["id"] = "P0"

    with pytest.raises(
        ValueError,
        match="NONCONTIGUOUS_CHART_LEVELS",
    ):
        charts.render_chart(result, item)


def test_invalid_level_id():
    result, item = make_result()

    item.replay.state_payload[
        "levels"
    ][0]["id"] = "INVALID"

    with pytest.raises(
        ValueError,
        match="INVALID_CHART_LEVEL_ID",
    ):
        charts.render_chart(result, item)


@pytest.mark.parametrize("image_format,renderer", [
    ("jpeg", "render_jpeg"),
    ("svg", "render_svg"),
])
def test_renderer_exception_propagates(
    image_format, renderer
):
    result, item = make_result()

    with patch.object(
        chart_layout, renderer,
        side_effect=RuntimeError("synthetic renderer failure"),
    ) as mocked:
        with pytest.raises(
            RuntimeError,
            match="synthetic renderer failure",
        ):
            charts.render_chart(
                result, item, image_format=image_format,
            )

    mocked.assert_called_once()


@pytest.mark.parametrize("image_format,renderer", [
    ("jpeg", "render_jpeg"),
    ("svg", "render_svg"),
])
def test_invalid_renderer_output(
    image_format, renderer
):
    result, item = make_result()

    with patch.object(
        chart_layout, renderer, return_value=None,
    ) as mocked:
        with pytest.raises(
            RuntimeError,
            match="CHART_RENDER_FAILED",
        ):
            charts.render_chart(
                result, item, image_format=image_format,
            )

    mocked.assert_called_once()


def test_lazy_import_isolation():
    root = Path(__file__).resolve().parents[1]

    script = """
import sys
from plugins.backtest import charts

assert "PIL" not in sys.modules
assert "sqlite3" not in sys.modules
assert "plugins.backtest.execution" not in sys.modules
assert "plugins.backtest.historical" not in sys.modules
assert "plugins.backtest.service" not in sys.modules

assert not any(
    name == "plugins.trade"
    or name.startswith("plugins.trade.")
    for name in sys.modules
)
"""

    subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        check=True,
        timeout=15,
    )


def svg_text(data):
    root = ET.fromstring(data)
    return " ".join(
        text.strip()
        for text in root.itertext()
        if text.strip()
    )


@pytest.mark.parametrize(
    "source,status,covered,verified",
    [
        ("candle", "COMPLETE", False, False),
        ("aggtrade", "COMPLETE", True, True),
        ("aggtrade", "COMPLETE", False, False),
        ("aggtrade", "INCOMPLETE_AGGTRADE_COVERAGE", False, False),
    ],
)
def test_chart_source_coverage_contract(
    source, status, covered, verified
):
    result, item = make_result()

    item.aggressive_flow.update({
        "source": source,
        "status": status,
        "coverage": {"covered": covered},
    })

    with patch.object(
        chart_layout, "build_chart_scene",
        wraps=chart_layout.build_chart_scene,
    ) as builder:
        data = charts.render_chart(
            result, item, image_format="svg",
        )

    label = builder.call_args.kwargs["source_label"]

    assert label in svg_text(data)

    assert (
        label == "Verified trade-level AggTrade data"
    ) is verified

    if source == "candle":
        assert "candle" in label.lower()


@pytest.mark.parametrize("image_format", ["jpeg", "svg"])
def test_source_provenance_changes_artifact(image_format):
    result, item = make_result()

    candle = charts.render_chart(
        result, item, image_format=image_format,
    )

    item.aggressive_flow.update({
        "source": "aggtrade",
        "status": "COMPLETE",
        "coverage": {"covered": True},
    })

    aggtrade = charts.render_chart(
        result, item, image_format=image_format,
    )

    assert candle != aggtrade

    if image_format == "jpeg":
        from PIL import Image, ImageChops

        with Image.open(io.BytesIO(candle)) as a:
            with Image.open(io.BytesIO(aggtrade)) as b:
                assert a.size == b.size
                assert ImageChops.difference(
                    a.convert("RGB"), b.convert("RGB")
                ).getbbox() is not None


@pytest.mark.parametrize(
    "val,vah",
    [
        (1010, 990),
        (None, 1010),
        (990, None),
        (float("nan"), 1010),
    ],
)
def test_invalid_value_area_omitted(val, vah):
    result, item = make_result()

    item.replay.metric_display.ladder_val = val
    item.replay.metric_display.ladder_vah = vah

    with patch.object(
        chart_layout, "build_chart_scene",
        wraps=chart_layout.build_chart_scene,
    ) as builder:
        charts.render_chart(
            result, item, image_format="svg",
        )

    assert builder.call_args.kwargs["value_area"] is None


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_complete_deep_ladder_svg(side):
    result, item = make_result(side=side, n=40)

    data = charts.render_chart(
        result, item, image_format="svg",
    )

    text = svg_text(data)

    assert "Full ladder" in text
    assert "Active zone" in text

    import re

    for step in range(41):
        assert re.search(
            rf"(?<![A-Za-z0-9])P{step}(?![0-9])",
            text,
        ), f"Missing ladder level P{step}"

    assert len(item.aggressive_flow["per_step"]) == 41


@pytest.mark.parametrize("image_format,renderer", [
    ("jpeg", "render_jpeg"),
    ("svg", "render_svg"),
])
@pytest.mark.parametrize("bad_output", [b"", "not bytes"])
def test_empty_or_nonbyte_renderer_output(
    image_format, renderer, bad_output
):
    result, item = make_result()

    with patch.object(
        chart_layout, renderer,
        return_value=bad_output,
    ):
        with pytest.raises(
            RuntimeError, match="CHART_RENDER_FAILED"
        ):
            charts.render_chart(
                result, item, image_format=image_format,
            )


@pytest.mark.parametrize("image_format,renderer", [
    ("jpeg", "render_jpeg"),
    ("svg", "render_svg"),
])
def test_oversized_renderer_output(image_format, renderer):
    result, item = make_result()

    with patch.object(
        chart_layout, renderer,
        return_value=b"x" * (16 * 1024 * 1024 + 1),
    ):
        with pytest.raises(
            RuntimeError, match="CHART_ARTIFACT_TOO_LARGE"
        ):
            charts.render_chart(
                result, item, image_format=image_format,
            )


def test_svg_render_does_not_import_pillow():
    root = Path(__file__).resolve().parents[1]

    script = """
import sys
import runpy

namespace = runpy.run_path(
    "tests/test_backtest_charts.py"
)

result, item = namespace["make_result"]()

namespace["charts"].render_chart(
    result, item, image_format="svg"
)

assert "PIL" not in sys.modules
assert "sqlite3" not in sys.modules
assert "plugins.backtest.execution" not in sys.modules

assert not any(
    name == "plugins.trade"
    or name.startswith("plugins.trade.")
    for name in sys.modules
)
"""

    subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        check=True,
        timeout=15,
    )
