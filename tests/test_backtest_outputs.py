"""Portable backtest output storage security contracts."""

import hashlib
import json
import os
import stat
import subprocess
import sys
import uuid

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

import paths

from plugins.backtest import outputs


REPORT = "GoldenFib report — BUY and SELL\n"

IMAGES = {
    "BUY": b"synthetic-buy-artifact",
    "SELL": b"synthetic-sell-artifact",
}


@pytest.fixture
def installation(tmp_path, monkeypatch):
    root = tmp_path / "arbitrary-installation"

    root.mkdir(mode=0o700)

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: root,
    )

    return root


@pytest.fixture
def result():
    return NS(
        request=NS(
            provider="binance",
            symbol="BTCUSDT",
            side="BOTH",
            percentage="0.1",
            start_ms=1735689600000,
            end_ms=1735776000000,
            market="spot",
            price_side="bid",
            aggressor_source="aggtrade",
        ),
        candle_count=1440,
        sides=(
            NS(side="BUY"),
            NS(side="SELL"),
        ),
    )


@pytest.fixture
def save(installation, result, monkeypatch):
    from plugins.backtest import charts
    from plugins.backtest import presentation

    monkeypatch.setattr(
        presentation,
        "format_backtest",
        lambda result: REPORT,
    )

    monkeypatch.setattr(
        charts,
        "render_chart",
        lambda result, side, **kwargs: IMAGES[side.side],
    )

    def run(**kwargs):
        return outputs.save_backtest_outputs(
            result,
            **kwargs,
        )

    return run


def result_directory(saved):
    return (
        paths.goldenfib_outputs_dir()
        / saved.result_id
    )


def manifest_path(saved):
    return result_directory(saved) / "manifest.json"


def modify_manifest(saved, change):
    target = manifest_path(saved)

    manifest = json.loads(target.read_text())

    change(manifest)

    target.write_text(
        json.dumps(manifest),
        encoding="utf-8",
    )


def test_portable_location(save, installation):
    saved = save()

    directory = result_directory(saved)

    assert directory == (
        installation
        / "plugins"
        / "backtest"
        / "GoldenFib"
        / "outputs"
        / saved.result_id
    )

    assert uuid.UUID(
        hex=saved.result_id
    ).version == 4


def test_private_permissions(save):
    saved = save()

    directory = result_directory(saved)

    assert stat.S_IMODE(
        directory.parent.stat().st_mode
    ) == 0o700

    assert stat.S_IMODE(
        directory.stat().st_mode
    ) == 0o700

    for item in directory.iterdir():
        assert stat.S_IMODE(
            item.stat().st_mode
        ) == 0o600

        assert item.stat().st_nlink == 1

        assert item.stat().st_uid == os.geteuid()


@pytest.mark.parametrize(
    "image_format,suffix",
    [
        ("jpeg", "jpg"),
        ("svg", "svg"),
    ],
)
def test_artifact_round_trip(
    save, image_format, suffix
):
    saved = save(image_format=image_format)

    expected = {
        "report.txt": REPORT.encode("utf-8"),
        f"buy.{suffix}": IMAGES["BUY"],
        f"sell.{suffix}": IMAGES["SELL"],
    }

    assert set(saved.filenames) == set(expected)

    manifest = json.loads(
        manifest_path(saved).read_text()
    )

    assert manifest["version"] == 1
    assert manifest["status"] == "COMPLETE"
    assert manifest["result_id"] == saved.result_id
    assert manifest["candle_count"] == 1440

    assert manifest["request"]["symbol"] == "BTCUSDT"

    for filename, payload in expected.items():
        assert outputs.read_output(
            saved.result_id,
            filename,
        ) == payload

        metadata = manifest["artifacts"][filename]

        assert metadata["bytes"] == len(payload)

        assert metadata["sha256"] == (
            hashlib.sha256(payload).hexdigest()
        )


def test_text_only_does_not_render(save, monkeypatch):
    from plugins.backtest import charts

    def unexpected(*args, **kwargs):
        raise AssertionError("Unexpected chart rendering")

    monkeypatch.setattr(
        charts,
        "render_chart",
        unexpected,
    )

    saved = save(include_charts=False)

    assert saved.filenames == ("report.txt",)

    assert set(
        item.name
        for item in result_directory(saved).iterdir()
    ) == {
        "report.txt",
        "manifest.json",
    }


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_single_side_output(save, result, side):
    result.request.side = side

    result.sides = (NS(side=side),)

    saved = save()

    assert set(saved.filenames) == {
        "report.txt",
        f"{side.lower()}.jpg",
    }


@pytest.mark.parametrize("sides", [
    (),
    ("BUY", "BUY"),
    ("SELL", "SELL"),
    ("UNKNOWN",),
])
def test_invalid_sides(save, result, sides):
    result.sides = tuple(
        NS(side=side)
        for side in sides
    )

    with pytest.raises(
        ValueError,
        match="INVALID_OUTPUT_SIDES",
    ):
        save()

    assert not paths.goldenfib_outputs_dir().exists()


@pytest.mark.parametrize("image_format", [
    "png", "gif", "pdf", "", None,
])
def test_invalid_format(save, image_format):
    with pytest.raises(
        ValueError,
        match="UNSUPPORTED_CHART_FORMAT",
    ):
        save(image_format=image_format)

    assert not paths.goldenfib_outputs_dir().exists()


@pytest.mark.parametrize("result_id", [
    "../outside",
    "/tmp/outside",
    "",
    ".",
    "..",
    "a" * 31,
    "a" * 33,
    "A" * 32,
    "0" * 32,
    None,
    123,
])
def test_invalid_result_id(installation, result_id):
    with pytest.raises(
        ValueError,
        match="INVALID_RESULT_ID",
    ):
        outputs.read_output(
            result_id,
            "report.txt",
        )


@pytest.mark.parametrize("filename", [
    "../report.txt",
    "../../outside",
    "/tmp/report.txt",
    "manifest.json",
    ".manifest.tmp",
    "credentials.txt",
    "BUY.jpg",
    "",
    None,
])
def test_invalid_artifact_name(
    installation, filename
):
    with pytest.raises(
        ValueError,
        match="INVALID_ARTIFACT_NAME",
    ):
        outputs.read_output(
            uuid.uuid4().hex,
            filename,
        )


def test_unknown_result(save):
    save()

    with pytest.raises(FileNotFoundError):
        outputs.read_output(
            uuid.uuid4().hex,
            "report.txt",
        )


def test_unlisted_artifact(save):
    saved = save(include_charts=False)

    target = result_directory(saved) / "buy.jpg"

    target.write_bytes(IMAGES["BUY"])
    target.chmod(0o600)

    with pytest.raises(
        FileNotFoundError,
        match="ARTIFACT_NOT_IN_MANIFEST",
    ):
        outputs.read_output(
            saved.result_id,
            "buy.jpg",
        )


def test_incomplete_result(save):
    saved = save()

    manifest_path(saved).unlink()

    with pytest.raises(FileNotFoundError):
        outputs.read_output(
            saved.result_id,
            "report.txt",
        )


def test_same_size_corruption(save):
    saved = save()

    target = result_directory(saved) / "buy.jpg"

    original = target.read_bytes()

    target.write_bytes(
        b"x" * len(original)
    )

    with pytest.raises(
        ValueError,
        match="ARTIFACT_INTEGRITY_MISMATCH",
    ):
        outputs.read_output(
            saved.result_id,
            "buy.jpg",
        )


def test_truncated_artifact(save):
    saved = save()

    target = result_directory(saved) / "buy.jpg"

    target.write_bytes(b"x")

    with pytest.raises(
        ValueError,
        match="ARTIFACT_INTEGRITY_MISMATCH",
    ):
        outputs.read_output(
            saved.result_id,
            "buy.jpg",
        )


def test_empty_artifact(save):
    saved = save()

    target = result_directory(saved) / "buy.jpg"

    target.write_bytes(b"")

    with pytest.raises(
        ValueError,
        match="INVALID_ARTIFACT_SIZE",
    ):
        outputs.read_output(
            saved.result_id,
            "buy.jpg",
        )


def test_oversized_artifact_read(save, monkeypatch):
    saved = save()

    monkeypatch.setattr(
        outputs,
        "MAX_ARTIFACT_BYTES",
        8,
    )

    with pytest.raises(ValueError):
        outputs.read_output(
            saved.result_id,
            "buy.jpg",
        )


@pytest.mark.parametrize("payload", [
    b"",
    None,
    "not bytes",
])
def test_invalid_rendered_artifact(
    save, monkeypatch, payload
):
    from plugins.backtest import charts

    monkeypatch.setattr(
        charts,
        "render_chart",
        lambda *args, **kwargs: payload,
    )

    with pytest.raises((TypeError, ValueError)):
        save()

    assert not paths.goldenfib_outputs_dir().exists()


def test_oversized_rendered_artifact(
    save, monkeypatch
):
    from plugins.backtest import charts

    monkeypatch.setattr(
        outputs,
        "MAX_ARTIFACT_BYTES",
        128,
    )

    monkeypatch.setattr(
        charts,
        "render_chart",
        lambda *args, **kwargs: b"x" * 129,
    )

    with pytest.raises(
        ValueError,
        match="INVALID_ARTIFACT_SIZE",
    ):
        save()

    assert not paths.goldenfib_outputs_dir().exists()


@pytest.mark.parametrize("filename", [
    "buy.jpg",
    "manifest.json",
])
def test_symlink_file_rejected(
    save, installation, filename
):
    saved = save()

    target = result_directory(saved) / filename

    original = target.read_bytes()

    outside = installation / "outside.txt"

    outside.write_bytes(original)
    outside.chmod(0o600)

    target.unlink()
    target.symlink_to(outside)

    with pytest.raises((OSError, ValueError)):
        outputs.read_output(
            saved.result_id,
            "buy.jpg",
        )

    assert outside.read_bytes() == original


@pytest.mark.parametrize("filename", [
    "buy.jpg",
    "manifest.json",
])
def test_hardlink_file_rejected(
    save, installation, filename
):
    saved = save()

    target = result_directory(saved) / filename

    original = target.read_bytes()

    outside = installation / "outside.txt"

    outside.write_bytes(original)
    outside.chmod(0o600)

    target.unlink()
    os.link(outside, target)

    with pytest.raises(
        ValueError,
        match="HARDLINK_FILE_REJECTED",
    ):
        outputs.read_output(
            saved.result_id,
            "buy.jpg",
        )

    assert outside.read_bytes() == original


def test_fifo_rejected_without_blocking(save):
    saved = save()

    target = result_directory(saved) / "buy.jpg"

    target.unlink()

    os.mkfifo(target, mode=0o600)

    with pytest.raises(
        ValueError,
        match="NOT_A_REGULAR_FILE",
    ):
        outputs.read_output(
            saved.result_id,
            "buy.jpg",
        )


def test_directory_as_artifact_rejected(save):
    saved = save()

    target = result_directory(saved) / "buy.jpg"

    target.unlink()
    target.mkdir(mode=0o700)

    with pytest.raises(
        ValueError,
        match="NOT_A_REGULAR_FILE",
    ):
        outputs.read_output(
            saved.result_id,
            "buy.jpg",
        )


@pytest.mark.parametrize("filename", [
    "buy.jpg",
    "manifest.json",
])
def test_insecure_file_permissions(save, filename):
    saved = save()

    target = result_directory(saved) / filename

    target.chmod(0o644)

    with pytest.raises(
        PermissionError,
        match="OUTPUT_FILE_NOT_PRIVATE",
    ):
        outputs.read_output(
            saved.result_id,
            "buy.jpg",
        )


def test_insecure_result_directory(save):
    saved = save()

    result_directory(saved).chmod(0o755)

    with pytest.raises(
        PermissionError,
        match="OUTPUT_DIRECTORY_NOT_PRIVATE",
    ):
        outputs.read_output(
            saved.result_id,
            "report.txt",
        )


def test_insecure_output_root(save):
    saved = save()

    paths.goldenfib_outputs_dir().chmod(0o755)

    with pytest.raises(PermissionError):
        save()

    with pytest.raises(PermissionError):
        outputs.read_output(
            saved.result_id,
            "report.txt",
        )


def test_output_root_symlink(
    save, installation
):
    base = paths.goldenfib_outputs_dir()

    base.parent.mkdir(parents=True)

    outside = installation / "outside"

    outside.mkdir(mode=0o700)

    base.symlink_to(
        outside,
        target_is_directory=True,
    )

    with pytest.raises((ValueError, OSError)):
        save()

    assert list(outside.iterdir()) == []


def test_result_directory_symlink(
    save, installation
):
    saved = save()

    directory = result_directory(saved)

    outside = installation / "outside"

    directory.rename(outside)

    directory.symlink_to(
        outside,
        target_is_directory=True,
    )

    with pytest.raises((ValueError, OSError)):
        outputs.read_output(
            saved.result_id,
            "report.txt",
        )


@pytest.mark.parametrize("change", [
    lambda m: m.update(version=2),
    lambda m: m.update(version=True),
    lambda m: m.update(status="RUNNING"),
    lambda m: m.update(result_id=uuid.uuid4().hex),
    lambda m: m.update(artifacts=[]),
    lambda m: m.update(artifacts={}),
    lambda m: m["artifacts"].update(
        {"../outside": {}}
    ),
    lambda m: m["artifacts"].update(
        {"buy.jpg": []}
    ),
    lambda m: m["artifacts"]["buy.jpg"].update(
        bytes=True
    ),
    lambda m: m["artifacts"]["buy.jpg"].update(
        bytes=-1
    ),
    lambda m: m["artifacts"]["buy.jpg"].update(
        sha256="invalid"
    ),
])
def test_malformed_manifest(save, change):
    saved = save()

    modify_manifest(saved, change)

    with pytest.raises(ValueError):
        outputs.read_output(
            saved.result_id,
            "buy.jpg",
        )


def test_invalid_manifest_json(save):
    saved = save()

    manifest_path(saved).write_text(
        "{not valid json"
    )

    with pytest.raises(ValueError):
        outputs.read_output(
            saved.result_id,
            "report.txt",
        )


def test_oversized_manifest(save, monkeypatch):
    saved = save()

    monkeypatch.setattr(
        outputs,
        "MAX_MANIFEST_BYTES",
        32,
    )

    with pytest.raises(
        ValueError,
        match="INVALID_ARTIFACT_SIZE",
    ):
        outputs.read_output(
            saved.result_id,
            "report.txt",
        )


def test_render_failure_no_directory(
    save, monkeypatch
):
    from plugins.backtest import charts

    def fail(*args, **kwargs):
        raise RuntimeError("render failure")

    monkeypatch.setattr(
        charts,
        "render_chart",
        fail,
    )

    with pytest.raises(
        RuntimeError,
        match="render failure",
    ):
        save()

    assert not paths.goldenfib_outputs_dir().exists()


@pytest.mark.parametrize("filename", [
    "report.txt",
    "buy.jpg",
    "sell.jpg",
    ".manifest.tmp",
])
def test_write_failure_cleanup(
    save, monkeypatch, filename
):
    original = outputs._write_new_file

    def fail(fd, name, data):
        if name == filename:
            raise OSError("synthetic write failure")

        return original(fd, name, data)

    monkeypatch.setattr(
        outputs,
        "_write_new_file",
        fail,
    )

    with pytest.raises(OSError):
        save()

    assert list(
        paths.goldenfib_outputs_dir().iterdir()
    ) == []


def test_publication_failure_cleanup(
    save, monkeypatch
):
    def fail(*args, **kwargs):
        raise OSError("synthetic rename failure")

    monkeypatch.setattr(
        outputs.os,
        "rename",
        fail,
    )

    with pytest.raises(OSError):
        save()

    assert list(
        paths.goldenfib_outputs_dir().iterdir()
    ) == []


def test_manifest_published_last(
    save, monkeypatch
):
    original = outputs._write_new_file

    observed = []

    def inspect(fd, filename, data):
        names = set(os.listdir(fd))

        assert "manifest.json" not in names

        if filename == ".manifest.tmp":
            assert {
                "report.txt",
                "buy.jpg",
                "sell.jpg",
            }.issubset(names)

        observed.append(filename)

        return original(fd, filename, data)

    monkeypatch.setattr(
        outputs,
        "_write_new_file",
        inspect,
    )

    saved = save()

    assert observed[-1] == ".manifest.tmp"

    assert manifest_path(saved).is_file()

    assert not (
        result_directory(saved) / ".manifest.tmp"
    ).exists()


def test_uuid_collision_no_overwrite(
    save, monkeypatch
):
    first = save()

    directory = result_directory(first)

    before = {
        item.name: item.read_bytes()
        for item in directory.iterdir()
    }

    fixed = uuid.UUID(hex=first.result_id)

    monkeypatch.setattr(
        outputs.uuid,
        "uuid4",
        lambda: fixed,
    )

    with pytest.raises(FileExistsError):
        save()

    after = {
        item.name: item.read_bytes()
        for item in directory.iterdir()
    }

    assert before == after


def test_concurrent_independent_writers(save):
    with ThreadPoolExecutor(
        max_workers=4
    ) as executor:
        results = list(
            executor.map(
                lambda _: save(),
                range(16),
            )
        )

    ids = {
        saved.result_id
        for saved in results
    }

    assert len(ids) == 16

    assert len(list(
        paths.goldenfib_outputs_dir().iterdir()
    )) == 16

    for saved in results:
        assert outputs.read_output(
            saved.result_id,
            "report.txt",
        ) == REPORT.encode("utf-8")

        assert outputs.read_output(
            saved.result_id,
            "buy.jpg",
        ) == IMAGES["BUY"]

        assert outputs.read_output(
            saved.result_id,
            "sell.jpg",
        ) == IMAGES["SELL"]


def test_lazy_import_isolation():
    root = Path(__file__).resolve().parents[1]

    script = """
import sys
from plugins.backtest import outputs

assert "PIL" not in sys.modules
assert "sqlite3" not in sys.modules
assert "plugins.backtest.execution" not in sys.modules
assert "plugins.backtest.historical" not in sys.modules
assert "plugins.backtest.charts" not in sys.modules
assert "plugins.backtest.presentation" not in sys.modules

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
