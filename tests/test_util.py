import os

from gitrun import store
from gitrun.util import (
    base_env,
    free_port,
    mask_secret,
    pid_alive,
    tail_file,
    walk_files,
)


def test_base_env_strips_gitrun_credentials(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    monkeypatch.setenv("OH_GIT_CREDENTIAL_ACCESS_TOKEN_GITHUB", "secret")
    monkeypatch.setenv("OPENHANDS_API_KEY", "secret")
    env = base_env()
    assert "GITHUB_TOKEN" not in env
    assert "OH_GIT_CREDENTIAL_ACCESS_TOKEN_GITHUB" not in env
    assert "OPENHANDS_API_KEY" not in env
    assert env["PYTHONUNBUFFERED"] == "1"


def test_base_env_allows_explicit_user_values(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "system")
    assert base_env({"GITHUB_TOKEN": "user"}).get("GITHUB_TOKEN") == "user"


def test_free_port_is_usable():
    port = free_port()
    assert 1024 < port < 65536


def test_mask_secret():
    assert mask_secret("") == ""
    assert mask_secret("short") == "*****"
    assert mask_secret("sk-1234567890abcdef") == "sk-1...cdef"


def test_pid_alive():
    assert pid_alive(os.getpid())
    assert not pid_alive(99999999)


def test_walk_files_prunes_vendor_dirs(tmp_path):
    (tmp_path / "app.py").write_text("")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "junk.js").write_text("")
    names = [path.name for path in walk_files(tmp_path, {"node_modules"})]
    assert names == ["app.py"]


def test_env_file_round_trips_multiline_values():
    value = 'line1\nline2 "quoted" \\ tail'
    store.write_env("demo-app", {"PRIVATE_KEY": value})
    assert store.read_env("demo-app")["PRIVATE_KEY"] == value


def test_tail_file_reads_from_offset(tmp_path):
    path = tmp_path / "log.txt"
    path.write_text("one\ntwo\n")
    first, offset = tail_file(path, 0)
    assert first == "one\ntwo\n"
    path.write_text("one\ntwo\nthree\n")
    second, _ = tail_file(path, offset)
    assert second == "three\n"
