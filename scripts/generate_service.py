#!/usr/bin/env python3
"""Generate a standalone LocalDex systemd service."""

import argparse
import os
import pwd
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def validate_service_name(name: str) -> str:
    if name.endswith(".service"):
        name = name[:-8]

    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name
    ):
        raise ValueError("Invalid systemd service name")

    return name


def validate_user(user: str) -> str:
    if not re.fullmatch(
        r"[A-Za-z_][A-Za-z0-9_-]*", user
    ):
        raise ValueError("Invalid runtime user")

    try:
        pwd.getpwnam(user)
    except KeyError:
        raise ValueError("Runtime user does not exist")

    return user


def quote_systemd(value: str, *, executable: bool = False) -> str:
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Control characters in systemd value")

    return (
        '"'
        + value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("%", "%%")
        .replace("$", "$" if executable else "$$")
        + '"'
    )


def working_directory_value(value: str) -> str:
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Control characters in systemd value")

    if not Path(value).is_absolute():
        raise ValueError("WorkingDirectory must be absolute")

    if "\\" in value or value != value.rstrip():
        raise ValueError("Unsupported WorkingDirectory path")

    return value.replace("%", "%%")


def render_service(root: Path, user: str) -> str:
    root = root.resolve()
    user = validate_user(user)

    python = root / ".venv" / "bin" / "python"
    bot = root / "localdex_bot.py"

    if not bot.is_file():
        raise ValueError("localdex_bot.py is missing")

    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError(
            "Local virtual environment is missing; "
            "run install_dependencies.sh first"
        )

    return f"""[Unit]
Description=LocalDex Standalone Telegram Trading Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
WorkingDirectory={working_directory_value(str(root))}
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONNOUSERSITE=1
ExecStart={quote_systemd(str(python), executable=True)} -u {quote_systemd(str(bot))}
Restart=on-failure
RestartForceExitStatus=75
RestartSec=10
TimeoutStopSec=180
UMask=0077

[Install]
WantedBy=multi-user.target
"""


def main():
    parser = argparse.ArgumentParser(
        description="Generate a LocalDex systemd service"
    )

    parser.add_argument(
        "--name",
        default=ROOT.name,
        help="Service name; defaults to installation directory name",
    )

    parser.add_argument(
        "--user",
        default=pwd.getpwuid(os.getuid()).pw_name,
        help="Existing Linux runtime user",
    )

    args = parser.parse_args()

    try:
        validate_service_name(args.name)
        content = render_service(ROOT, args.user)
    except ValueError as exc:
        parser.error(str(exc))

    print(content, end="")


if __name__ == "__main__":
    main()
