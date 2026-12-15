"""Central installation-relative filesystem paths."""

from pathlib import Path
import re
import os
import tempfile
import fcntl
import stat


def installation_root() -> Path:
    return Path(__file__).resolve().parent



def safe_component(value: str) -> str:
    """Validate a single filesystem component without renaming it."""
    if (
        not isinstance(value, str)
        or value in {"", ".", ".."}
        or not re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", value)
    ):
        raise ValueError("INVALID_PATH_COMPONENT")
    return value


def checked_path(*components: str) -> Path:
    """Resolve an installation-relative path without following symlinks."""
    root = installation_root()
    current = root

    for component in components:
        current = current / safe_component(component)

        if current.is_symlink():
            raise ValueError(
                f"SYMLINK_PATH_REJECTED: {current}"
            )

    if not current.resolve().is_relative_to(root.resolve()):
        raise ValueError("PATH_OUTSIDE_INSTALLATION")

    return current


def journal_path(exchange: str, *components: str) -> Path:
    """Return a validated path inside an exchange journal."""
    journal_dir(exchange)
    return checked_path("journals", exchange, *components)


def env_file() -> Path:
    return checked_path(".env")


def config_dir() -> Path:
    return installation_root()


def journals_dir() -> Path:
    return checked_path("journals")


def journal_dir(exchange: str) -> Path:
    if not isinstance(exchange, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9_-]*", exchange
    ):
        raise ValueError("INVALID_EXCHANGE_DIRECTORY")

    return checked_path("journals", exchange)


def cache_dir() -> Path:
    return checked_path("cache")


def data_dir() -> Path:
    return checked_path("data")


def logs_dir() -> Path:
    return checked_path("logs")


def validate_local_path(path: Path) -> Path:
    """Validate an absolute path belonging to this installation."""
    path = Path(path)
    root = installation_root()

    if not path.is_absolute():
        raise ValueError("ABSOLUTE_PATH_REQUIRED")

    if not path.is_relative_to(root):
        raise ValueError("PATH_OUTSIDE_INSTALLATION")

    return checked_path(*path.relative_to(root).parts)


def private_directory(path: Path) -> Path:
    """Create missing installation directories with private permissions."""
    path = validate_local_path(path)
    root = installation_root()
    current = root

    for component in path.relative_to(root).parts:
        current = current / component
        validate_local_path(current)

        current.mkdir(mode=0o700, exist_ok=True)

        if not current.is_dir():
            raise ValueError("NOT_A_DIRECTORY")

    return path


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically replace a private installation-local text file."""
    path = validate_local_path(path)

    if path == installation_root():
        raise ValueError("INVALID_FILE_PATH")

    private_directory(path.parent)

    fd, temporary = tempfile.mkstemp(
        prefix=".dex-write-",
        suffix=".tmp",
        dir=path.parent,
    )

    temporary = Path(temporary)

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())

        validate_local_path(path)
        os.replace(temporary, path)

    finally:
        temporary.unlink(missing_ok=True)



def secure_append_text(path: Path, content: str) -> None:
    """Append UTF-8 text to a private installation-local file."""
    path = validate_local_path(path)

    if path == installation_root():
        raise ValueError("INVALID_FILE_PATH")

    payload = content.encode("utf-8")

    private_directory(path.parent)
    validate_local_path(path)

    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_APPEND
        | os.O_NOFOLLOW
        | os.O_NONBLOCK
        | os.O_CLOEXEC
    )

    fd = os.open(path, flags, 0o600)

    try:
        info = os.fstat(fd)

        if not stat.S_ISREG(info.st_mode):
            raise ValueError("NOT_A_REGULAR_FILE")

        if info.st_nlink != 1:
            raise ValueError("HARDLINK_FILE_REJECTED")

        fcntl.flock(fd, fcntl.LOCK_EX)

        try:
            os.fchmod(fd, 0o600)

            remaining = memoryview(payload)

            while remaining:
                written = os.write(fd, remaining)

                if written <= 0:
                    raise OSError("APPEND_WRITE_FAILED")

                remaining = remaining[written:]

            os.fsync(fd)

        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)

    finally:
        os.close(fd)


def open_private_lock(path: Path) -> int:
    """Open a private persistent lock file.

    The caller owns the returned descriptor and is responsible
    for acquiring/releasing flock and closing the descriptor.

    Never replace or unlink an active coordination lock file.
    """
    path = validate_local_path(path)

    if path == installation_root():
        raise ValueError("INVALID_FILE_PATH")

    private_directory(path.parent)
    validate_local_path(path)

    flags = (
        os.O_RDWR
        | os.O_CREAT
        | os.O_NOFOLLOW
        | os.O_NONBLOCK
        | os.O_CLOEXEC
    )

    fd = os.open(path, flags, 0o600)

    try:
        info = os.fstat(fd)

        if not stat.S_ISREG(info.st_mode):
            raise ValueError("NOT_A_REGULAR_FILE")

        if info.st_nlink != 1:
            raise ValueError("HARDLINK_FILE_REJECTED")

        os.fchmod(fd, 0o600)
        return fd

    except BaseException:
        os.close(fd)
        raise


def read_private_text(path: Path) -> str:
    """Read an installation-local regular file without following links."""
    path = validate_local_path(path)

    if path == installation_root():
        raise ValueError("INVALID_FILE_PATH")

    flags = (
        os.O_RDONLY
        | os.O_NOFOLLOW
        | os.O_NONBLOCK
        | os.O_CLOEXEC
    )

    fd = os.open(path, flags)

    try:
        info = os.fstat(fd)

        if not stat.S_ISREG(info.st_mode):
            raise ValueError("NOT_A_REGULAR_FILE")

        if info.st_nlink != 1:
            raise ValueError("HARDLINK_FILE_REJECTED")

        with os.fdopen(
            fd,
            "r",
            encoding="utf-8",
            closefd=False,
        ) as handle:
            return handle.read()

    finally:
        os.close(fd)


# Capability plugin paths

def plugins_dir() -> Path:
    return checked_path("plugins")


def plugin_dir(name: str) -> Path:
    return checked_path("plugins", name)


def trade_plugin_dir() -> Path:
    return plugin_dir("trade")


def tradespot_plugin_dir() -> Path:
    return plugin_dir("tradespot")


def backtest_plugin_dir() -> Path:
    return plugin_dir("backtest")


def goldenfib_dir() -> Path:
    return checked_path("plugins", "backtest", "GoldenFib")


def goldenfib_data_dir() -> Path:
    return checked_path("plugins", "backtest", "GoldenFib", "data")


def goldenfib_outputs_dir() -> Path:
    return checked_path("plugins", "backtest", "GoldenFib", "outputs")


def goldenfib_jobs_dir() -> Path:
    return checked_path("plugins", "backtest", "GoldenFib", "jobs")
