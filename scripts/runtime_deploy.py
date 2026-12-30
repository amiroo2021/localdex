#!/usr/bin/env python3
"""Commit-pinned, incremental PortableDex deployment. No source or venv backups."""

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import quote

REPOSITORY = "https://raw.githubusercontent.com/amiroo2021/localdex"
ORIGINS = {
    "https://github.com/amiroo2021/localdex.git",
    "https://github.com/amiroo2021/localdex",
    "git@github.com:amiroo2021/localdex.git",
}
MANIFEST = ".portable-runtime.json"
PENDING = ".portable-runtime-pending.json"
SHA = re.compile(r"[0-9a-f]{40}")
ROOT_FILES = {
    "install.sh", "install_dependencies.sh", "requirements.txt", "paths.py",
    "localdex_adapter.py", "localdex_bot.py", "webtrade.py", "webtrade_tls.py",
}
SCRIPT_FILES = {
    "scripts/install_portable.sh", "scripts/install_runtime.sh",
    "scripts/configure_installation.py", "scripts/generate_service.py",
    "scripts/migrate_journals.py", "scripts/setup_https.sh",
    "scripts/runtime_deploy.py",
}
PLUGIN_ROOTS = {"backtest", "trade", "tradespot", "exchange", "platforms"}
CODE_SUFFIXES = {".py", ".yaml", ".yml", ".js", ".css", ".html", ".mq5"}
EXCLUDED_DIRS = {
    "tests", "test", "fixtures", "testdata", "reference", "docs", "archive",
    "research", "__pycache__", "data", "cache", "journals", "logs", "outputs",
    "jobs", "certs", "certificates", "secrets", "credentials", "backups",
    "rollback", "node_modules", "venv",
}
PERSISTENT_DIRS = EXCLUDED_DIRS - {
    "tests", "test", "fixtures", "testdata", "reference", "docs", "archive",
    "research", "__pycache__",
}
DEPS = {"requirements.txt", "install_dependencies.sh"}
REQUIRED = ROOT_FILES | (SCRIPT_FILES - {"scripts/runtime_deploy.py"}) | {
    "plugins/trade/__init__.py",
    "plugins/tradespot/__init__.py",
    "plugins/backtest/GoldenFib/goldenfibo/__init__.py",
}


def fail(message):
    raise RuntimeError(message)


def parts_of(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.\-/]+", name):
        fail("Invalid repository path")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        fail("Unsafe repository path: " + name)
    return parts


def protected(name):
    parts = parts_of(name)
    return (
        any(p.lower() in PERSISTENT_DIRS for p in parts[:-1])
        or any(p.startswith(".") and p != ".gitignore" for p in parts)
        or parts[-1].lower().endswith((".sqlite", ".sqlite3", ".db", ".pem", ".key", ".jsonl"))
        or parts[-1].lower().startswith((".env", "credentials", "secrets"))
    )


def runtime_path(name):
    parts = parts_of(name)
    if protected(name):
        return False
    if name in ROOT_FILES or name in SCRIPT_FILES:
        return True
    if len(parts) < 3 or parts[0] != "plugins" or parts[1] not in PLUGIN_ROOTS:
        return False
    if any(p.lower() in EXCLUDED_DIRS for p in parts[:-1]):
        return False
    leaf = parts[-1].lower()
    if leaf.startswith("test_") or leaf.endswith("_test.py") or leaf == "conftest.py":
        return False
    return PurePosixPath(name).suffix in CODE_SUFFIXES or (
        len(parts) >= 4 and parts[:3] == ["plugins", "backtest", "GoldenFib"]
        and parts[-1] in {"pyproject.toml", "SOURCE_MANIFEST.json"}
    )


def legacy_path(name):
    """Only retire recognised, previously tracked app/development files."""
    parts = parts_of(name)
    if protected(name):
        return False
    return (
        runtime_path(name)
        or parts[0] in {"tests", "docs", "archive"}
        or (parts[0] == "scripts" and PurePosixPath(name).suffix in {".py", ".sh"})
        or (len(parts) == 1 and PurePosixPath(name).suffix in {".py", ".sh", ".md", ".txt", ".sha256"})
        or (parts[0] == "plugins" and len(parts) > 2 and parts[1] in PLUGIN_ROOTS)
        or name in {".gitignore", "INSTALLATION.md", "WEBTRADE.md",
                    "WEBTRADE_HTTPS.md", "classic-trade-123.sha256"}
    )


def entry(sha, mode, size):
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        fail("Invalid blob hash")
    if mode not in ("100644", "100755"):
        fail("Unsupported managed file mode")
    if type(size) is not int or size < 0:
        fail("Invalid blob size")
    return {"sha": sha, "mode": mode, "size": size}


def target_manifest(tree, revision, *, required=REQUIRED):
    if not SHA.fullmatch(revision):
        fail("Invalid deployment revision")
    if tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
        fail("GitHub tree incomplete")
    files = {}
    seen = set()
    for item in tree["tree"]:
        name = item["path"]
        if name == ".env":
            fail("Target unexpectedly tracks .env")
        if not runtime_path(name):
            continue
        if name in seen:
            fail("Duplicate runtime path")
        seen.add(name)
        if item["type"] == "tree":
            continue
        if item["type"] != "blob":
            fail("Unsupported runtime object: " + name)
        files[name] = entry(item["sha"], item["mode"], item["size"])
    missing = required - files.keys()
    if missing:
        fail("Missing required runtime files: " + ", ".join(sorted(missing)))
    return {"schema": 1, "revision": revision, "files": files}


def blob(data):
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def file_matches(path, meta):
    if not path.exists():
        return False
    if path.stat().st_size != meta["size"]:
        return False
    return blob(path.read_bytes()) == meta["sha"]


def check_directory(path, *, ancestor=False):
    st = path.lstat()
    trusted = st.st_uid in ({0, os.geteuid()} if ancestor else {os.geteuid()})
    sticky = ancestor and st.st_uid == 0 and bool(st.st_mode & stat.S_ISVTX)
    if (not stat.S_ISDIR(st.st_mode) or not trusted
            or ((st.st_mode & 0o022) and not sticky)):
        fail("Unsafe directory: " + str(path))


def validate_root(root):
    if not root.is_absolute() or root == root.parent:
        fail("Installation must be a dedicated absolute path")
    for path in reversed((root, *root.parents)):
        if os.path.lexists(path):
            check_directory(path, ancestor=(path != root))


def safe_file(root, name, *, create_parents=False):
    parts = parts_of(name)
    path = root
    for part in parts[:-1]:
        path = path / part
        if os.path.lexists(path):
            check_directory(path)
        elif create_parents:
            path.mkdir(mode=0o755)
            check_directory(path)
    path = path / parts[-1]
    if os.path.lexists(path):
        st = path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                or st.st_uid != os.geteuid() or st.st_mode & 0o022):
            fail("Unsafe managed file: " + str(path))
    return path


def atomic_bytes(path, data, mode=0o600):
    fd, tmp = tempfile.mkstemp(prefix=".runtime-write-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(out.fileno(), mode)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def write_json(path, value):
    atomic_bytes(path, (json.dumps(value, sort_keys=True, indent=2) + "\n").encode())


def read_json(path):
    return json.loads(path.read_text())


def validate_manifest(value):
    if value.get("schema") != 1 or not SHA.fullmatch(value.get("revision", "")):
        fail("Invalid runtime manifest")
    if not isinstance(value.get("files"), dict):
        fail("Invalid runtime manifest files")
    for name, meta in value["files"].items():
        if not legacy_path(name):
            fail("Unsafe manifest path: " + name)
        entry(meta["sha"], meta["mode"], meta["size"])
    return value


def git(root, *args):
    return subprocess.check_output(
        ["git", "-C", str(root), *args],
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
    )


def legacy_manifest(root):
    check_directory(root / ".git")
    if git(root, "remote", "get-url", "origin").decode().strip() not in ORIGINS:
        fail("Unrecognized legacy Git origin")
    if git(root, "branch", "--show-current").decode().strip() != "main":
        fail("Legacy checkout is not on main")
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        fail("Legacy checkout contains local modifications")
    if sum(line.startswith(b"worktree ") for line in git(root, "worktree", "list", "--porcelain").splitlines()) != 1:
        fail("Legacy checkout has linked worktrees")
    revision = git(root, "rev-parse", "HEAD").decode().strip()
    if revision != git(root, "rev-parse", "origin/main").decode().strip():
        fail("Legacy checkout is not synchronized with its recorded origin/main")
    if git(root, "rev-list", "--all", "--not", "origin/main").strip() or git(root, "stash", "list").strip():
        fail("Legacy checkout has local-only refs or stashes")
    files = {}
    for record in git(root, "ls-tree", "-r", "-l", "-z", "HEAD").split(b"\0"):
        if not record:
            continue
        info, path = record.split(b"\t", 1)
        mode, kind, sha, size = info.decode().split()
        name = path.decode()
        if name == ".env":
            fail("Legacy repository unexpectedly tracks .env")
        if legacy_path(name):
            if kind != "blob":
                fail("Unsupported legacy managed object: " + name)
            files[name] = entry(sha, mode, int(size))
    return validate_manifest({"schema": 1, "revision": revision, "files": files})


def pending_state(root):
    path = safe_file(root, PENDING)
    if not path.exists():
        return None
    state = read_json(path)
    if state.get("schema") != 1 or not isinstance(state.get("history"), list):
        fail("Invalid pending deployment metadata")
    for manifest in state["history"]:
        validate_manifest(manifest)
    if type(state.get("dependencies_changed")) is not bool or type(state.get("legacy")) is not bool:
        fail("Invalid pending deployment state")
    return state


def fetch_blob(revision, name, path, meta):
    url = f"{REPOSITORY}/{revision}/{quote(name, safe='/')}"
    subprocess.run(
        ["curl", "-fsSL", "--retry", "3", "--connect-timeout", "15",
         "--max-time", "120", "--proto", "=https", url, "-o", str(path)],
        check=True,
    )
    if not file_matches(path, meta):
        fail("Runtime blob integrity check failed: " + name)


def identical(path, meta):
    return file_matches(path, meta) and (
        bool(path.stat().st_mode & 0o111) == (meta["mode"] == "100755")
    )


def prepare(root, target, work, fetch=fetch_blob):
    validate_root(root)
    validate_manifest(target)
    pending = pending_state(root)
    manifest_path = safe_file(root, MANIFEST)
    installed = validate_manifest(read_json(manifest_path)) if manifest_path.exists() else None
    legacy = os.path.lexists(root / ".git")
    if pending:
        history = pending["history"]
        if legacy and not pending["legacy"]:
            fail("Unexpected Git checkout in pending deployment")
    elif installed:
        if legacy:
            fail("Unexpected Git checkout in managed runtime")
        history = [installed]
    elif legacy:
        history = [legacy_manifest(root)]
    else:
        history = []

    # Store only metadata for both sides of a pending update. This lets a
    # failed update be resumed without retaining the old source bytes.
    known = {}
    for manifest in history:
        for name, meta in manifest["files"].items():
            known.setdefault(name, []).append(meta)
    desired = target["files"]
    changed, obsolete = [], []
    for name in sorted(set(known) | set(desired)):
        path = safe_file(root, name)
        meta = desired.get(name)
        if path.exists():
            if not any(file_matches(path, m) for m in known.get(name, []) + ([meta] if meta else [])):
                fail("Local modification or unmanaged collision: " + name)
        if meta is not None:
            if not identical(path, meta):
                changed.append(name)
        elif path.exists():
            obsolete.append(name)

    prior = installed or (history[0] if history else None)
    dependency_change = (
        bool(pending and pending["dependencies_changed"])
        or prior is None
        or any(prior["files"].get(name) != desired.get(name) for name in DEPS)
        or any(name in DEPS for name in changed)
    )
    stage = work / "runtime-downloads"
    stage.mkdir(mode=0o700, exist_ok=True)

    def download(name):
        path = stage / name
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        cached = work / Path(name).name
        if name in {"scripts/install_portable.sh", "scripts/runtime_deploy.py"} and cached.is_file() and file_matches(cached, desired[name]):
            shutil.copyfile(cached, path)
        elif not path.exists() or not file_matches(path, desired[name]):
            fetch(target["revision"], name, path, desired[name])
        if not file_matches(path, desired[name]):
            fail("Invalid staged file: " + name)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(download, changed))
    history = list(history)
    if target not in history:
        history.append(target)
    plan = {
        "schema": 1, "target": target, "history": history,
        "previous": prior["revision"] if prior else "-",
        "changed": changed, "obsolete": obsolete,
        "dependencies_changed": dependency_change, "legacy": legacy or bool(pending and pending["legacy"]),
        "pending": bool(pending),
    }
    write_json(work / "runtime-plan.json", plan)
    return plan


def begin(root, plan):
    validate_root(root)
    root.mkdir(mode=0o755, parents=True, exist_ok=True)
    validate_root(root)
    path = safe_file(root, PENDING)
    write_json(path, {
        "schema": 1, "history": plan["history"],
        "legacy": plan["legacy"], "dependencies_changed": plan["dependencies_changed"],
    })


def allowed_history(plan, name):
    return [m["files"][name] for m in plan["history"] if name in m["files"]]


def apply(root, work, plan):
    validate_root(root)
    if not pending_state(root):
        fail("Deployment was not begun")
    desired = plan["target"]["files"]
    for name in plan["changed"]:
        path = safe_file(root, name)
        if path.exists() and not any(file_matches(path, m) for m in allowed_history(plan, name)):
            fail("Managed file changed since preparation: " + name)
        source = work / "runtime-downloads" / name
        if not file_matches(source, desired[name]):
            fail("Staged integrity check failed: " + name)
        path = safe_file(root, name, create_parents=True)
        atomic_bytes(path, source.read_bytes(), 0o755 if desired[name]["mode"] == "100755" else 0o644)
    for name in plan["obsolete"]:
        path = safe_file(root, name)
        if not path.exists():
            continue
        if not any(file_matches(path, m) for m in allowed_history(plan, name)):
            fail("Obsolete file changed since preparation: " + name)
        path.unlink()
        parent = path.parent
        while parent != root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    verify(root, plan)


def verify(root, plan):
    for name, meta in plan["target"]["files"].items():
        if not identical(safe_file(root, name), meta):
            fail("Installed runtime integrity check failed: " + name)
    for name in plan["obsolete"]:
        if os.path.lexists(safe_file(root, name)):
            fail("Obsolete managed file still exists: " + name)


def finalize(root, plan):
    validate_root(root)
    verify(root, plan)
    write_json(safe_file(root, MANIFEST), plan["target"])
    if plan["legacy"] and os.path.lexists(root / ".git"):
        check_directory(root / ".git")
        shutil.rmtree(root / ".git")
    safe_file(root, PENDING).unlink()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "summary", "begin", "apply", "finalize"))
    parser.add_argument("root", type=Path)
    parser.add_argument("work", type=Path)
    parser.add_argument("revision")
    args = parser.parse_args()
    if args.command == "prepare":
        target = target_manifest(read_json(args.work / "tree.json"), args.revision)
        plan = prepare(args.root, target, args.work)
        print(f"Runtime files: {len(target['files'])}; download: {len(plan['changed'])}; obsolete: {len(plan['obsolete'])}")
        return
    plan = read_json(args.work / "runtime-plan.json")
    if plan["target"]["revision"] != args.revision:
        fail("Unexpected planned revision")
    if args.command == "summary":
        print(plan["previous"], len(plan["changed"]), len(plan["obsolete"]),
              int(plan["dependencies_changed"]), int(plan["legacy"]), int(plan["pending"]))
    elif args.command == "begin":
        begin(args.root, plan)
    elif args.command == "apply":
        apply(args.root, args.work, plan)
    else:
        finalize(args.root, plan)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"STOP: {exc}")
