"""Private, installation-local backtest artifacts.

A manifest published last identifies a completed result.
No historical acquisition, replay or trading is performed.
"""

import hashlib
import json
import os
import re
import stat
import uuid

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

import paths


MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024
MANIFEST_VERSION = 1

_ALLOWED_ARTIFACTS = frozenset({
    "report.txt",
    "buy.jpg",
    "sell.jpg",
    "buy.svg",
    "sell.svg",
})

_DIR_FLAGS = (
    os.O_RDONLY
    | os.O_DIRECTORY
    | os.O_NOFOLLOW
    | os.O_CLOEXEC
)


@dataclass(frozen=True)
class SavedBacktest:
    result_id: str
    filenames: tuple[str, ...]


def _validate_id(result_id):
    if not isinstance(result_id, str):
        raise ValueError("INVALID_RESULT_ID")

    if not re.fullmatch(r"[0-9a-f]{32}", result_id):
        raise ValueError("INVALID_RESULT_ID")

    parsed = uuid.UUID(hex=result_id)

    if parsed.version != 4:
        raise ValueError("INVALID_RESULT_ID")

    return result_id


def _validate_filename(filename):
    if (
        not isinstance(filename, str)
        or filename not in _ALLOWED_ARTIFACTS
    ):
        raise ValueError("INVALID_ARTIFACT_NAME")

    return filename


def _check_private_directory(fd):
    info = os.fstat(fd)

    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("NOT_A_DIRECTORY")

    if info.st_uid != os.geteuid():
        raise PermissionError("OUTPUT_OWNER_MISMATCH")

    if stat.S_IMODE(info.st_mode) != 0o700:
        raise PermissionError("OUTPUT_DIRECTORY_NOT_PRIVATE")


@contextmanager
def _output_directory(*, create=False):
    """Anchor filesystem operations to directory descriptors."""

    root = paths.installation_root()
    target = paths.goldenfib_outputs_dir()

    relative = target.relative_to(root)

    fd = os.open(root, _DIR_FLAGS)

    try:
        for index, component in enumerate(relative.parts):
            paths.safe_component(component)

            last = index == len(relative.parts) - 1

            if create:
                try:
                    os.mkdir(
                        component,
                        mode=0o700,
                        dir_fd=fd,
                    )
                except FileExistsError:
                    pass

            child = os.open(
                component,
                _DIR_FLAGS,
                dir_fd=fd,
            )

            os.close(fd)
            fd = child

            if last:
                _check_private_directory(fd)

        yield fd

    finally:
        os.close(fd)


def _write_new_file(directory_fd, filename, data):
    if not isinstance(data, bytes):
        raise TypeError("ARTIFACT_MUST_BE_BYTES")

    if not data:
        raise ValueError("EMPTY_ARTIFACT")

    limit = (
        MAX_MANIFEST_BYTES
        if filename == ".manifest.tmp"
        else MAX_ARTIFACT_BYTES
    )

    if len(data) > limit:
        raise ValueError("ARTIFACT_TOO_LARGE")

    fd = os.open(
        filename,
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | os.O_NOFOLLOW
        | os.O_CLOEXEC,
        0o600,
        dir_fd=directory_fd,
    )

    try:
        os.fchmod(fd, 0o600)

        info = os.fstat(fd)

        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
        ):
            raise ValueError("UNSAFE_OUTPUT_FILE")

        remaining = memoryview(data)

        while remaining:
            written = os.write(fd, remaining)

            if written <= 0:
                raise OSError("OUTPUT_WRITE_FAILED")

            remaining = remaining[written:]

        os.fsync(fd)

    finally:
        os.close(fd)


def _read_private_file(directory_fd, filename, limit):
    fd = os.open(
        filename,
        os.O_RDONLY
        | os.O_NOFOLLOW
        | os.O_NONBLOCK
        | os.O_CLOEXEC,
        dir_fd=directory_fd,
    )

    try:
        info = os.fstat(fd)

        if not stat.S_ISREG(info.st_mode):
            raise ValueError("NOT_A_REGULAR_FILE")

        if info.st_nlink != 1:
            raise ValueError("HARDLINK_FILE_REJECTED")

        if info.st_uid != os.geteuid():
            raise PermissionError("OUTPUT_OWNER_MISMATCH")

        if stat.S_IMODE(info.st_mode) != 0o600:
            raise PermissionError("OUTPUT_FILE_NOT_PRIVATE")

        if not 0 < info.st_size <= limit:
            raise ValueError("INVALID_ARTIFACT_SIZE")

        with os.fdopen(
            fd,
            "rb",
            closefd=False,
        ) as handle:
            data = handle.read(limit + 1)

        if len(data) != info.st_size:
            raise ValueError("ARTIFACT_SIZE_CHANGED")

        if len(data) > limit:
            raise ValueError("ARTIFACT_TOO_LARGE")

        return data

    finally:
        os.close(fd)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _artifact_metadata(data):
    return {
        "bytes": len(data),
        "sha256": _digest(data),
    }


def _collect_artifacts(
    result,
    *,
    include_charts,
    image_format,
):
    from .presentation import format_backtest

    if image_format not in {"jpeg", "svg"}:
        raise ValueError("UNSUPPORTED_CHART_FORMAT")

    sides = tuple(result.sides)

    names = tuple(
        str(item.side).upper()
        for item in sides
    )

    if (
        not names
        or len(names) != len(set(names))
        or any(name not in {"BUY", "SELL"} for name in names)
    ):
        raise ValueError("INVALID_OUTPUT_SIDES")

    artifacts = {
        "report.txt": format_backtest(result).encode("utf-8")
    }

    if include_charts:
        from .charts import render_chart

        suffix = "jpg" if image_format == "jpeg" else "svg"

        for item, name in zip(sides, names, strict=True):
            filename = f"{name.lower()}.{suffix}"

            artifacts[filename] = render_chart(
                result,
                item,
                image_format=image_format,
            )

    for filename, data in artifacts.items():
        _validate_filename(filename)

        if not isinstance(data, bytes):
            raise TypeError("ARTIFACT_MUST_BE_BYTES")

        if not 0 < len(data) <= MAX_ARTIFACT_BYTES:
            raise ValueError("INVALID_ARTIFACT_SIZE")

    return artifacts


def save_backtest_outputs(
    result,
    *,
    include_charts=True,
    image_format="jpeg",
):
    """Render and persist one completed backtest result."""

    # Finish rendering before creating an output directory.
    artifacts = _collect_artifacts(
        result,
        include_charts=include_charts,
        image_format=image_format,
    )

    result_id = uuid.uuid4().hex

    request = result.request

    manifest = {
        "version": MANIFEST_VERSION,
        "status": "COMPLETE",
        "result_id": result_id,
        "created_utc": datetime.now(
            timezone.utc
        ).isoformat(),
        "request": {
            "provider": request.provider,
            "symbol": request.symbol,
            "side": request.side,
            "percentage": str(request.percentage),
            "start_ms": request.start_ms,
            "end_ms": request.end_ms,
            "market": request.market,
            "price_side": request.price_side,
            "aggressor_source": request.aggressor_source,
        },
        "candle_count": result.candle_count,
        "artifacts": {
            filename: _artifact_metadata(data)
            for filename, data in artifacts.items()
        },
    }

    manifest_bytes = (
        json.dumps(
            manifest,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            indent=2,
        ) + "\n"
    ).encode("utf-8")

    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError("MANIFEST_TOO_LARGE")

    with _output_directory(create=True) as parent_fd:

        # Exclusive directory creation prevents overwriting
        # any existing result, even in a UUID collision.
        os.mkdir(
            result_id,
            mode=0o700,
            dir_fd=parent_fd,
        )

        result_fd = os.open(
            result_id,
            _DIR_FLAGS,
            dir_fd=parent_fd,
        )

        try:
            _check_private_directory(result_fd)

            for filename, data in artifacts.items():
                _write_new_file(
                    result_fd,
                    filename,
                    data,
                )

            _write_new_file(
                result_fd,
                ".manifest.tmp",
                manifest_bytes,
            )

            # Publish completion only after all artifacts
            # and the temporary manifest have been synced.
            os.rename(
                ".manifest.tmp",
                "manifest.json",
                src_dir_fd=result_fd,
                dst_dir_fd=result_fd,
            )

            os.fsync(result_fd)
            os.fsync(parent_fd)

        except BaseException:
            # Remove only known files in our newly created
            # directory. Never recursively follow paths.
            for filename in (
                "manifest.json",
                ".manifest.tmp",
                *artifacts,
            ):
                try:
                    os.unlink(
                        filename,
                        dir_fd=result_fd,
                    )
                except OSError:
                    pass

            try:
                os.rmdir(
                    result_id,
                    dir_fd=parent_fd,
                )
            except OSError:
                pass

            raise

        finally:
            os.close(result_fd)

    return SavedBacktest(
        result_id=result_id,
        filenames=tuple(artifacts),
    )


def _load_manifest(directory_fd, result_id):
    raw = _read_private_file(
        directory_fd,
        "manifest.json",
        MAX_MANIFEST_BYTES,
    )

    manifest = json.loads(raw.decode("utf-8"))

    if not isinstance(manifest, dict):
        raise ValueError("INVALID_OUTPUT_MANIFEST")

    if (
        type(manifest.get("version")) is not int
        or manifest["version"] != MANIFEST_VERSION
        or manifest.get("status") != "COMPLETE"
        or manifest.get("result_id") != result_id
    ):
        raise ValueError("INVALID_OUTPUT_MANIFEST")

    artifacts = manifest.get("artifacts")

    if (
        not isinstance(artifacts, dict)
        or "report.txt" not in artifacts
    ):
        raise ValueError("INVALID_OUTPUT_MANIFEST")

    for filename, metadata in artifacts.items():
        _validate_filename(filename)

        if not isinstance(metadata, dict):
            raise ValueError("INVALID_ARTIFACT_METADATA")

        size = metadata.get("bytes")
        digest = metadata.get("sha256")

        if (
            type(size) is not int
            or not 0 < size <= MAX_ARTIFACT_BYTES
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise ValueError("INVALID_ARTIFACT_METADATA")

    return manifest


def read_output(result_id, filename):
    """Read one completed artifact and verify its integrity.

    Authorization belongs to the calling frontend.
    A result UUID is not an authentication credential.
    """

    result_id = _validate_id(result_id)
    filename = _validate_filename(filename)

    with _output_directory() as parent_fd:

        result_fd = os.open(
            result_id,
            _DIR_FLAGS,
            dir_fd=parent_fd,
        )

        try:
            _check_private_directory(result_fd)

            manifest = _load_manifest(
                result_fd,
                result_id,
            )

            metadata = manifest["artifacts"].get(filename)

            if metadata is None:
                raise FileNotFoundError(
                    "ARTIFACT_NOT_IN_MANIFEST"
                )

            data = _read_private_file(
                result_fd,
                filename,
                MAX_ARTIFACT_BYTES,
            )

            if (
                len(data) != metadata["bytes"]
                or _digest(data) != metadata["sha256"]
            ):
                raise ValueError(
                    "ARTIFACT_INTEGRITY_MISMATCH"
                )

            return data

        finally:
            os.close(result_fd)
