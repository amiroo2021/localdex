"""Migrate legacy journals within a standalone installation."""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]

MAPPINGS = (
    (
        "azverse_journal",
        "journals/azverse",
    ),
    (
        "cache/tradespot/hyperliquid-spot",
        "journals/hyperliquid_spot",
    ),
    (
        "cache/tradespot/mexc-spot",
        "journals/mexc_spot",
    ),
    (
        "cache/aftermath/signed-tx",
        "journals/aftermath/signed-tx",
    ),
    (
        "cache/aftermath/aftermath-write-diagnostics.jsonl",
        "journals/aftermath/aftermath-write-diagnostics.jsonl",
    ),
)


def checked_path(relative):
    path = ROOT / relative

    if not path.is_relative_to(ROOT):
        raise RuntimeError("Path escapes installation")

    current = ROOT

    for part in path.relative_to(ROOT).parts:
        if part == "..":
            raise RuntimeError("Parent traversal rejected")

        current = current / part

        if current.is_symlink():
            raise RuntimeError(
                f"Symlink rejected: {current}"
            )

    return path


def checksum(path):
    digest = hashlib.sha256()

    with path.open("rb") as handle:
        for block in iter(
            lambda: handle.read(1024 * 1024), b""
        ):
            digest.update(block)

    return digest.hexdigest()


def collect_plan():
    plan = []

    for old, new in MAPPINGS:
        source = checked_path(old)
        destination = checked_path(new)

        if not source.exists():
            continue

        if source.is_file():
            candidates = [(source, destination)]

        elif source.is_dir():
            candidates = []

            for item in sorted(source.rglob("*")):
                if item.is_symlink():
                    raise RuntimeError(
                        f"Symlink rejected: {item}"
                    )

                if item.is_file():
                    candidates.append((
                        item,
                        destination / item.relative_to(source),
                    ))
                elif not item.is_dir():
                    raise RuntimeError(
                        f"Unsupported source: {item}"
                    )

        else:
            raise RuntimeError(
                f"Unsupported source: {source}"
            )

        for src, dst in candidates:
            src = checked_path(src.relative_to(ROOT))
            dst = checked_path(dst.relative_to(ROOT))

            expected = checksum(src)

            if dst.exists():
                if not dst.is_file():
                    raise RuntimeError(
                        f"Invalid destination: {dst}"
                    )

                if checksum(dst) != expected:
                    raise RuntimeError(
                        f"Destination conflict: {dst}"
                    )

                status = "ALREADY_PRESENT"

            else:
                status = "COPY_REQUIRED"

            plan.append((src, dst, expected, status))

    return plan


def copy_verified(source, destination, expected):
    destination = checked_path(
        destination.relative_to(ROOT)
    )

    destination.parent.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    fd, temporary = tempfile.mkstemp(
        prefix=".journal-migration-",
        dir=destination.parent,
    )

    temporary = Path(temporary)

    try:
        with os.fdopen(fd, "wb") as output:
            with source.open("rb") as input_file:
                shutil.copyfileobj(input_file, output)

            output.flush()
            os.fsync(output.fileno())

        os.chmod(temporary, 0o600)

        if checksum(temporary) != expected:
            raise RuntimeError(
                f"Checksum mismatch: {source}"
            )

        # Atomic publication without overwriting.
        os.link(temporary, destination)

        if checksum(destination) != expected:
            raise RuntimeError(
                f"Destination verification failed: {destination}"
            )

    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__
    )

    parser.add_argument(
        "--apply",
        action="store_true",
        help="Copy verified records; retain originals",
    )

    args = parser.parse_args()

    print(f"Installation: {ROOT}")
    print(
        "Mode: APPLY"
        if args.apply
        else "Mode: READ-ONLY INVENTORY"
    )

    plan = collect_plan()

    for source, destination, expected, status in plan:
        print(
            f"{status}: "
            f"{source.relative_to(ROOT)} -> "
            f"{destination.relative_to(ROOT)}"
        )

    print(f"Records found: {len(plan)}")

    if not args.apply:
        print("No records modified.")
        return

    copied = 0

    for source, destination, expected, status in plan:
        if status == "ALREADY_PRESENT":
            continue

        copy_verified(
            source,
            destination,
            expected,
        )

        copied += 1

    print(f"Records copied: {copied}")
    print("Original records retained.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Migration stopped: {exc}", file=sys.stderr)
        sys.exit(1)
