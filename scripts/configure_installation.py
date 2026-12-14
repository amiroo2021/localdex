#!/usr/bin/env python3
"""Configure an installation without exposing credentials."""

import argparse
import getpass
import re
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import dotenv_values
from paths import env_file, atomic_write_text, read_private_text


def quote(value):
    if any(c in value for c in ("\n", "\r", "\x00")):
        raise ValueError("Invalid configuration value")
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def ask_secret(label):
    while True:
        value = getpass.getpass(label + ": ").strip()
        if value:
            return value


def valid_users(value):
    return bool(re.fullmatch(
        r"[1-9][0-9]*(?:\s*,\s*[1-9][0-9]*)*",
        value.strip()
    ))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()

    target = env_file()

    original = read_private_text(target) if target.exists() else ""
    existing = dotenv_values(target, interpolate=False)

    if args.env_file:
        source = args.env_file.expanduser().resolve()

        if not source.is_file():
            raise SystemExit("Configuration source does not exist.")

        if source != target.resolve():
            if original.strip():
                raise SystemExit(
                    "Existing .env is not empty. "
                    "Refusing to overwrite configuration."
                )

            original = source.read_text(encoding="utf-8")
            existing = dotenv_values(source, interpolate=False)

    values = dict(existing)
    updates = {}

    def set_value(key, value):
        values[key] = value
        updates[key] = value

    if not re.fullmatch(
        r"[0-9]+:[A-Za-z0-9_-]+",
        values.get("TELEGRAM_BOT_TOKEN") or "",
    ):
        set_value(
            "TELEGRAM_BOT_TOKEN",
            ask_secret("Telegram bot token")
        )

    token = values["TELEGRAM_BOT_TOKEN"]

    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Invalid Telegram bot token format.")

    if not valid_users(values.get("TELEGRAM_ALLOWED_USERS") or ""):
        while True:
            users = input(
                "Authorized Telegram user IDs "
                "(comma separated): "
            ).strip()

            if valid_users(users):
                set_value("TELEGRAM_ALLOWED_USERS", users)
                break

            print("Enter valid numeric Telegram user IDs.")

    if not valid_users(values["TELEGRAM_ALLOWED_USERS"]):
        raise SystemExit("Invalid TELEGRAM_ALLOWED_USERS.")

    if len(values.get("WEB_PASSWORD") or "") < 12:
        while True:
            password = ask_secret("WebTrade password")

            if len(password) < 12:
                print("Use at least 12 characters.")
                continue

            confirm = getpass.getpass("Confirm password: ")

            if password != confirm:
                print("Passwords do not match.")
                continue

            set_value("WEB_PASSWORD", password)
            break

    if "WEB_HINT" not in values:
        set_value(
            "WEB_HINT",
            input("Public password hint (optional): ").strip()
        )

    if not values.get("WEB_HOST"):
        set_value("WEB_HOST", "127.0.0.1")

    def valid_port(value):
        try:
            return 1 <= int(value) <= 65535
        except (ValueError, TypeError):
            return False

    if not valid_port(values.get("WEB_PORT")):
        while True:
            port = input("WebTrade port [9001]: ").strip() or "9001"

            if valid_port(port):
                set_value("WEB_PORT", port)
                break

            print("Enter a valid port between 1 and 65535.")

    try:
        port = int(values["WEB_PORT"])
    except (ValueError, TypeError):
        raise SystemExit("Invalid WebTrade port.")

    if not 1 <= port <= 65535:
        raise SystemExit("WebTrade port is out of range.")

    host = values["WEB_HOST"]

    if host not in ("127.0.0.1", "0.0.0.0"):
        raise SystemExit(
            "Automatic installation supports "
            "127.0.0.1 or 0.0.0.0."
        )

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            raise SystemExit(
                f"WebTrade address {host}:{port} is unavailable."
            )

    if host == "0.0.0.0":
        print(
            "WARNING: WebTrade uses HTTP. "
            "Use an encrypted tunnel, VPN or secured proxy."
        )

    # Append only missing or empty configuration values.
    # Preserve all existing exchange credentials and comments.
    content = original.rstrip("\n") + "\n"

    for key, value in updates.items():
        content += f"{key}={quote(value)}\n"

    from io import StringIO

    parsed = dotenv_values(
        stream=StringIO(content),
        interpolate=False
    )

    for key, value in values.items():
        if parsed.get(key) != value:
            raise SystemExit(
                "Configuration round-trip validation failed."
            )

    atomic_write_text(target, content)

    print("Installation-local configuration saved.")
    print("Existing exchange credentials preserved.")
    print(f"WebTrade address: {host}:{port}")
    print("Credential values were not printed.")


if __name__ == "__main__":
    main()
