#!/usr/bin/env python3
"""Generate portable Telegram or WebTrade systemd services."""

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


def service_unit_name(name: str, *, webtrade: bool = False) -> str:
    """Derive a unit filename from the selected base service name."""
    base = validate_service_name(name)
    suffix = "-webtrade" if webtrade else ""
    return f"{base}{suffix}.service"


def render_webtrade_service(root: Path, user: str) -> str:
    """Render an independent installation-local WebTrade service."""
    root = root.resolve()
    user = validate_user(user)

    python = root / ".venv" / "bin" / "python"
    entrypoint = root / "webtrade.py"

    if not entrypoint.is_file():
        raise ValueError("webtrade.py is missing")

    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError(
            "Local virtual environment is missing; "
            "run install_dependencies.sh first"
        )

    executable = quote_systemd(str(python), executable=True)
    script = quote_systemd(str(entrypoint))

    return f"""[Unit]
Description=WebTrade Standalone Trading Frontend
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
Type=simple
User={user}
WorkingDirectory={working_directory_value(str(root))}
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONNOUSERSITE=1
ExecStartPre={executable} -u {script} --check-config
ExecStart={executable} -u {script}
Restart=on-failure
RestartSec=10
TimeoutStopSec=180
UMask=0077
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
"""


def main():
    parser = argparse.ArgumentParser(
        description="Generate a portable trading systemd service"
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

    parser.add_argument(
        "--webtrade",
        action="store_true",
        help="Generate the independent WebTrade service",
    )

    parser.add_argument(
        "--unit-name",
        action="store_true",
        help="Print only the derived systemd unit filename",
    )

    args = parser.parse_args()

    try:
        unit_name = service_unit_name(
            args.name, webtrade=args.webtrade
        )

        if args.unit_name:
            print(unit_name)
            return

        if args.webtrade:
            content = render_webtrade_service(ROOT, args.user)
        else:
            content = render_service(ROOT, args.user)
    except ValueError as exc:
        parser.error(str(exc))

    print(content, end="")


if __name__ == "__main__":
    main()
