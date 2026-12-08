"""On-disk layout: one directory per app under ~/.gitrun/apps."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from gitrun.util import ToolError, slugify, write_text_atomic

APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,120}$")


def home() -> Path:
    override = os.environ.get("GITRUN_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".gitrun"


def apps_dir() -> Path:
    path = home() / "apps"
    path.mkdir(parents=True, exist_ok=True)
    return path


def app_dir(app_id: str) -> Path:
    if not APP_ID_RE.match(app_id):
        raise ToolError(f"Invalid app id: {app_id!r}")
    return apps_dir() / app_id


def source_dir(app_id: str) -> Path:
    return app_dir(app_id) / "src"


def _restrict(path: Path) -> None:
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def private_dir(app_id: str) -> Path:
    path = app_dir(app_id) / ".gitrun"
    path.mkdir(parents=True, exist_ok=True)
    _restrict(path)
    return path


def logs_dir(app_id: str) -> Path:
    path = private_dir(app_id) / "logs"
    path.mkdir(parents=True, exist_ok=True)
    _restrict(path)
    return path


def env_path(app_id: str) -> Path:
    return private_dir(app_id) / "env"


def job_path(app_id: str) -> Path:
    return private_dir(app_id) / "job.json"


def docker_env_path(app_id: str) -> Path:
    return private_dir(app_id) / "docker.env"


def meta_path(app_id: str) -> Path:
    return app_dir(app_id) / "meta.json"


def short_hash(text: str, length: int = 8) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:length]


def make_app_id(
    source: str,
    owner: str | None = None,
    repo: str | None = None,
    ref: str | None = None,
    subdir: str | None = None,
) -> str:
    if owner and repo:
        base = slugify(f"{owner}__{repo}")
        if ref:
            base = f"{base}__{slugify(ref)}"
    else:
        stem = Path(source).stem or "app"
        base = f"{slugify(stem)}-{short_hash(str(Path(source).resolve()) if Path(source).exists() else source, 6)}"
    if subdir:
        base = f"{base}-{short_hash(subdir, 6)}"
    return base[:110]


@dataclass
class AppMeta:
    id: str
    source: str
    name: str
    ecosystem: str = ""
    kind: str = "unknown"
    owner: str | None = None
    repo: str | None = None
    ref: str | None = None
    subdir: str | None = None
    head_sha: str | None = None
    root_rel: str = "src"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    plan: dict = field(default_factory=dict)
    keys: list[dict] = field(default_factory=list)

    def save(self) -> None:
        self.updated_at = time.time()
        payload = json.dumps(asdict(self), indent=2, sort_keys=True)
        write_text_atomic(meta_path(self.id), payload)

    @property
    def root(self) -> Path:
        return app_dir(self.id) / self.root_rel

    def to_dict(self) -> dict:
        data = asdict(self)
        data["root"] = str(self.root)
        return data


def load_meta(app_id: str) -> AppMeta | None:
    path = meta_path(app_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    known = {field_name for field_name in AppMeta.__dataclass_fields__}
    return AppMeta(**{k: v for k, v in data.items() if k in known})


def list_apps() -> list[AppMeta]:
    result: list[AppMeta] = []
    for child in apps_dir().iterdir():
        if not child.is_dir():
            continue
        meta = load_meta(child.name)
        if meta is not None:
            result.append(meta)
    result.sort(key=lambda item: item.updated_at, reverse=True)
    return result


def find_app(needle: str) -> AppMeta:
    apps = list_apps()
    exact = [app for app in apps if app.id == needle]
    if exact:
        return exact[0]
    matches = [app for app in apps if app.id.startswith(needle)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ToolError(f"No cached app matches {needle!r}. Run `gitrun list` to see them.")
    names = ", ".join(app.id for app in matches)
    raise ToolError(f"{needle!r} is ambiguous: {names}")


def remove_app(app_id: str) -> None:
    target = app_dir(app_id)
    if target.exists():
        shutil.rmtree(target)


_ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def _quote_env(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_./:@+,=-]*", value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def _unquote_env(value: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == "\\" and index + 1 < len(value):
            nxt = value[index + 1]
            out.append({"n": "\n", "t": "\t", "\\": "\\", '"': '"'}.get(nxt, nxt))
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def write_env(app_id: str, values: dict[str, str]) -> Path:
    path = env_path(app_id)
    lines = ["# Written by gitrun. Contains secrets; do not commit this file.", ""]
    for key in sorted(values):
        value = values[key]
        if value is None:
            continue
        lines.append(f"{key}={_quote_env(str(value))}")
    write_text_atomic(path, "\n".join(lines) + "\n", mode=0o600)
    return path


def write_docker_env(app_id: str, values: dict[str, str]) -> Path:
    path = docker_env_path(app_id)
    lines = [
        f"{key}={str(value).replace(chr(10), ' ')}"
        for key, value in sorted(values.items())
        if value is not None
    ]
    write_text_atomic(path, "\n".join(lines) + "\n", mode=0o600)
    return path


def read_env(app_id: str) -> dict[str, str]:
    path = env_path(app_id)
    if not path.exists():
        return {}
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_LINE_RE.match(stripped)
        if not match:
            continue
        key, raw = match.groups()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = _unquote_env(raw[1:-1])
        result[key] = raw
    return result


def write_job(app_id: str, payload: dict) -> None:
    write_text_atomic(job_path(app_id), json.dumps(payload, indent=2, sort_keys=True))


def read_job(app_id: str) -> dict | None:
    path = job_path(app_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
