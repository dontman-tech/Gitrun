"""Small, dependency-free helpers shared by the rest of gitrun."""

from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable, Iterable
from pathlib import Path

IS_WINDOWS = os.name == "nt"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# Credentials gitrun itself uses. They are removed from the environment of any
# downloaded app so a random repository can never read them.
PROTECTED_ENV = {"GITHUB_TOKEN", "GH_TOKEN", "OPENHANDS_API_KEY"}
PROTECTED_ENV_PREFIXES = ("OH_GIT_",)

DEFAULT_USER_AGENT = "gitrun/0.1 (+https://github.com/gitrun)"


class ToolError(Exception):
    """A failure that should be shown to the user without a traceback."""


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def which(name: str) -> str | None:
    return shutil.which(name)


def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-4:]}"


def human_bytes(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(size) < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def slugify(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")
    return slug.lower() or "app"


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def venv_bin_dir(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts" if IS_WINDOWS else "bin")


def venv_python(venv_dir: Path) -> Path:
    return venv_bin_dir(venv_dir) / ("python.exe" if IS_WINDOWS else "python")


def base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Inherit the user environment minus gitrun's own credentials."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in PROTECTED_ENV
        and not key.startswith(PROTECTED_ENV_PREFIXES)
        and key not in {"VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH"}
    }
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def _pump(proc: subprocess.Popen, on_line: Callable[[str], None] | None) -> list[str]:
    lines: list[str] = []
    assert proc.stdout is not None
    for raw in iter(proc.stdout.readline, ""):
        line = strip_ansi(raw.rstrip("\r\n"))
        lines.append(line)
        if on_line is not None:
            try:
                on_line(line)
            except Exception:  # a broken listener must not kill the child
                pass
    proc.stdout.close()
    return lines


def _kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if IS_WINDOWS:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return


def run_streaming(
    argv: list[str],
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    on_line: Callable[[str], None] | None = None,
    timeout: float | None = None,
    on_proc: Callable[[subprocess.Popen | None], None] | None = None,
) -> tuple[int, list[str]]:
    """Run a command to completion, streaming merged stdout/stderr."""
    popen_kwargs: dict = {}
    if IS_WINDOWS:
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(
        [str(part) for part in argv],
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        bufsize=1,
        errors="replace",
        **popen_kwargs,
    )

    if on_proc is not None:
        on_proc(proc)

    fired = threading.Event()
    timer: threading.Timer | None = None
    if timeout:
        def on_timeout() -> None:
            fired.set()
            _kill_tree(proc)

        timer = threading.Timer(timeout, on_timeout)
        timer.daemon = True
        timer.start()
    try:
        lines = _pump(proc, on_line)
        code = proc.wait()
    finally:
        if timer is not None:
            timer.cancel()
        if on_proc is not None:
            on_proc(None)
    if fired.is_set():
        raise ToolError(f"Command timed out after {timeout:.0f}s: {' '.join(map(str, argv))}")
    return code, lines


def spawn(
    argv: list[str],
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    stdout=None,
) -> subprocess.Popen:
    popen_kwargs: dict = {}
    if IS_WINDOWS:
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True
    return subprocess.Popen(
        [str(part) for part in argv],
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=stdout if stdout is not None else subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=stdout is None,
        bufsize=1 if stdout is None else -1,
        errors="replace" if stdout is None else None,
        **popen_kwargs,
    )


def pump_async(proc: subprocess.Popen, on_line: Callable[[str], None]) -> threading.Thread:
    def worker() -> None:
        _pump(proc, on_line)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    return thread


def terminate(proc: subprocess.Popen, timeout: float = 8.0) -> None:
    if proc.poll() is not None:
        return
    _kill_tree(proc)
    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    if not IS_WINDOWS:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass


def terminate_pid(pid: int) -> None:
    if IS_WINDOWS:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return
    for _ in range(20):
        time.sleep(0.1)
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if IS_WINDOWS:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        return str(pid) in result.stdout
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_within(base: Path, target: Path) -> bool:
    try:
        target.relative_to(base)
        return True
    except ValueError:
        return False


def safe_extract_zip(
    archive: Path,
    dest: Path,
    max_total_bytes: int = 2 * 1024 * 1024 * 1024,
) -> None:
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    total = 0
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            target = (dest / info.filename).resolve()
            if not _is_within(dest, target):
                raise ToolError(f"Archive entry escapes destination: {info.filename}")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                continue  # never materialise symlinks from an archive
            total += info.file_size
            if total > max_total_bytes:
                raise ToolError("Archive is too large to extract safely (over 2 GB).")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)


def safe_extract_tar(archive: Path, dest: Path) -> None:
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as tf:
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest, filter="data")
            return
        for member in tf.getmembers():
            target = (dest / member.name).resolve()
            if not _is_within(dest, target) or member.issym() or member.islnk() or member.isdev():
                raise ToolError(f"Unsafe archive entry: {member.name}")
        tf.extractall(dest)


def extract_archive(archive: Path, dest: Path) -> None:
    archive = Path(archive)
    if zipfile.is_zipfile(archive):
        safe_extract_zip(archive, dest)
        return
    try:
        if tarfile.is_tarfile(archive):
            safe_extract_tar(archive, dest)
            return
    except OSError:
        pass
    raise ToolError(f"Unsupported archive format: {archive.name}. Use .zip, .tar.gz, or .tgz.")


def download_file(
    url: str,
    dest: Path,
    token: str | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    timeout: float = 180,
) -> None:
    headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/octet-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            total = int(response.headers.get("Content-Length") or 0)
            seen = 0
            with open(dest, "wb") as out:
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    seen += len(chunk)
                    if on_progress is not None:
                        on_progress(seen, total)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise ToolError(
                "Repository, branch, or path not found (404). Check the URL, or set "
                "GITHUB_TOKEN if the repository is private."
            ) from exc
        if exc.code in (401, 403):
            raise ToolError(
                "GitHub refused the download (401/403). The repository may be private "
                "or the rate limit was hit. Set GITHUB_TOKEN and try again."
            ) from exc
        if exc.code == 429:
            raise ToolError("GitHub rate limit reached (429). Set GITHUB_TOKEN and try again.") from exc
        raise ToolError(f"GitHub download failed with HTTP {exc.code}.") from exc
    except urllib.error.URLError as exc:
        raise ToolError(f"Could not reach GitHub: {exc.reason}") from exc
    except TimeoutError as exc:
        raise ToolError("Timed out while downloading from GitHub.") from exc


def copy_tree_filtered(src: Path, dest: Path, ignore_names: Iterable[str] = ()) -> None:
    ignored = set(ignore_names)
    dest.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name in ignored:
            continue
        target = dest / item.name
        if item.is_symlink():
            continue
        if item.is_dir():
            shutil.copytree(
                item,
                target,
                ignore=shutil.ignore_patterns(*ignored) if ignored else None,
                dirs_exist_ok=True,
            )
        else:
            shutil.copy2(item, target)


def write_text_atomic(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    if mode is None:
        tmp.write_text(text, encoding="utf-8")
    else:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    tmp.replace(path)


def is_executable(path: Path) -> bool:
    return path.exists() and os.access(path, os.X_OK)


def python_has_module(python: Path, module: str) -> bool:
    if not python.exists():
        return False
    code, _ = run_streaming(
        [str(python), "-c", f"import {module}"],
        env=base_env(),
        timeout=30,
    )
    return code == 0


def walk_files(root: Path, skip_dirs: Iterable[str] = (), max_files: int | None = None):
    """Walk a tree without descending into dependency or VCS directories."""
    skip = set(skip_dirs)
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name for name in dirnames if name not in skip and not name.startswith(".")
        )
        for name in sorted(filenames):
            yield Path(dirpath) / name
            seen += 1
            if max_files is not None and seen >= max_files:
                return


def tail_file(path: Path, offset: int = 0, limit: int = 64 * 1024) -> tuple[str, int]:
    if not path.exists():
        return "", offset
    with open(path, "rb") as handle:
        handle.seek(offset)
        data = handle.read(limit)
        return data.decode("utf-8", "replace"), handle.tell()
