"""Turn a GitHub URL, zip file, or folder into a local source tree."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from gitrun.util import (
    DEFAULT_USER_AGENT,
    ToolError,
    copy_tree_filtered,
    download_file,
    extract_archive,
    human_bytes,
)

GITHUB_HOSTS = {"github.com", "www.github.com"}
SHORTHAND_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SSH_RE = re.compile(r"^git@github\.com:(?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?$")
COPY_IGNORES = {
    ".git", ".hg", ".svn", ".gitrun", ".gitrun-venv", "node_modules", ".venv", "venv",
    "__pycache__", "target", "dist", "build",
}


@dataclass
class Source:
    kind: str  # "github" | "archive" | "dir"
    location: str
    owner: str | None = None
    repo: str | None = None
    ref: str | None = None
    subdir: str | None = None

    @property
    def label(self) -> str:
        if self.kind == "github":
            return f"{self.owner}/{self.repo}"
        return Path(self.location).name


def github_token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None


def parse_source(value: str) -> Source:
    raw = (value or "").strip()
    if not raw:
        raise ToolError("Give me a GitHub URL, a zip file, or a folder to run.")

    candidate = Path(raw).expanduser()
    try:
        exists = candidate.exists()
    except OSError:
        exists = False
    if exists:
        resolved = candidate.resolve()
        if resolved.is_dir():
            return Source("dir", str(resolved))
        if resolved.is_file():
            if zipfile.is_zipfile(resolved) or resolved.suffix.lower() in {".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz"}:
                return Source("archive", str(resolved))
            raise ToolError(f"{resolved} is not a folder or a supported archive (.zip, .tar.gz).")
        raise ToolError(f"{resolved} is not a file or folder.")

    ssh_match = SSH_RE.match(raw)
    if ssh_match:
        return Source("github", raw, ssh_match.group("owner"), ssh_match.group("repo"))

    if raw.startswith(("http://", "https://")) or SHORTHAND_RE.match(raw) or re.match(r"^[\w.-]+/[\w.-]+/", raw):
        if "://" in raw:
            url = raw
        else:
            url = "https://github.com/" + raw
        parsed = urllib.parse.urlparse(url)
        if parsed.netloc.lower() not in GITHUB_HOSTS:
            raise ToolError("Only github.com links are supported for URLs. Download other code as a zip first.")
        parts = [urllib.parse.unquote(part) for part in parsed.path.split("/") if part]
        if len(parts) < 2:
            raise ToolError("That GitHub URL does not point at a repository.")
        owner = parts[0]
        repo = parts[1]
        if repo.endswith(".git"):
            repo = repo[:-4]
        ref = None
        subdir = None
        if len(parts) >= 4 and parts[2] in {"tree", "blob"}:
            ref = parts[3]
            subdir = "/".join(parts[4:]) or None
            if parts[2] == "blob" and subdir:
                subdir = "/".join(subdir.split("/")[:-1]) or None
        return Source("github", url, owner, repo, ref, subdir)

    raise ToolError(
        "I could not understand that input. Paste a GitHub URL "
        "(https://github.com/owner/repo), a path to a zip, or a folder."
    )


def _api_get(path: str, token: str | None, timeout: float = 20) -> dict:
    request = urllib.request.Request(
        "https://api.github.com" + path,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            **({"Authorization": f"Bearer {token}"} if token else {}),
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def repo_info(owner: str, repo: str, token: str | None) -> dict | None:
    try:
        return _api_get(f"/repos/{owner}/{repo}", token)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise ToolError(
                f"GitHub repository {owner}/{repo} was not found. If it is private, "
                "set GITHUB_TOKEN before running gitrun."
            ) from exc
        if exc.code in (401, 403, 429):
            return None  # rate limited or bad token: fall back to probing codeload
        return None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        return None


def commit_sha(owner: str, repo: str, ref: str, token: str | None) -> str | None:
    try:
        data = _api_get(f"/repos/{owner}/{repo}/commits/{urllib.parse.quote(ref)}", token)
        return data.get("sha")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError):
        return None


def _archive_url(owner: str, repo: str, ref: str, token: str | None) -> str:
    if token:
        return f"https://api.github.com/repos/{owner}/{repo}/zipball/{urllib.parse.quote(ref)}"
    return f"https://codeload.github.com/{owner}/{repo}/zip/{urllib.parse.quote(ref)}"


def _url_exists(url: str, token: str | None) -> bool:
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers, method="HEAD")
    try:
        with urllib.request.urlopen(request, timeout=15):
            return True
    except urllib.error.HTTPError as exc:
        return exc.code == 405  # some mirrors refuse HEAD but can serve GET
    except (urllib.error.URLError, TimeoutError):
        return False


def resolve_ref(source: Source, token: str | None, log=lambda _msg: None) -> tuple[str, str | None]:
    assert source.owner and source.repo
    if source.ref:
        return source.ref, commit_sha(source.owner, source.repo, source.ref, token)

    info = repo_info(source.owner, source.repo, token)
    if info:
        branch = info.get("default_branch") or "main"
        return branch, commit_sha(source.owner, source.repo, branch, token)

    for candidate in ("main", "master"):
        if _url_exists(_archive_url(source.owner, source.repo, candidate, token), token):
            log(f"Could not read repository metadata; using branch '{candidate}'.")
            return candidate, None
    raise ToolError(
        f"Could not determine the default branch of {source.owner}/{source.repo}. "
        "Pass --ref <branch> explicitly, or set GITHUB_TOKEN."
    )


def _strip_single_root(base: Path) -> Path:
    entries = [entry for entry in base.iterdir() if entry.name not in {"__MACOSX"}]
    if len(entries) == 1 and entries[0].is_dir():
        inner = entries[0]
        temporary = base.parent / (base.name + "-unwrapped")
        if temporary.exists():
            shutil.rmtree(temporary)
        inner.rename(temporary)
        base.rmdir()
        temporary.rename(base)
    return base


def fetch_source(
    source: Source,
    dest: Path,
    token: str | None = None,
    log=lambda _msg: None,
    on_progress=None,
) -> tuple[Path, str | None, str | None]:
    """Materialise source under dest/src. Returns (root, ref, head_sha)."""
    dest.mkdir(parents=True, exist_ok=True)
    src = dest / "src"
    if src.exists():
        shutil.rmtree(src)
    src.mkdir(parents=True)

    ref: str | None = None
    head_sha: str | None = None

    if source.kind == "dir":
        log(f"Copying {source.location}…")
        copy_tree_filtered(Path(source.location), src, COPY_IGNORES)
        root = src
    elif source.kind == "archive":
        log(f"Extracting {Path(source.location).name}…")
        extract_archive(Path(source.location), src)
        root = _strip_single_root(src)
    else:
        assert source.owner and source.repo
        ref, head_sha = resolve_ref(source, token, log)
        log(f"Downloading {source.owner}/{source.repo} @ {ref}…")
        with tempfile.TemporaryDirectory(dir=dest) as tmp:
            archive = Path(tmp) / "repo.zip"
            download_file(_archive_url(source.owner, source.repo, ref, token), archive, token, on_progress)
            log(f"Downloaded {human_bytes(archive.stat().st_size)}; extracting…")
            extract_archive(archive, src)
        root = _strip_single_root(src)

    if source.subdir:
        root = root / source.subdir
        if not root.is_dir():
            raise ToolError(f"Path '{source.subdir}' does not exist in the repository.")
    return root, ref, head_sha
