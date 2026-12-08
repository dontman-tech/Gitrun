import os
import time
import urllib.request
import zipfile

import pytest

from gitrun import store
from gitrun.cli import prepare
from gitrun.runner import Job, JobManager, JobOptions

APP = '''
import os
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"hello from gitrun"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(os.environ["PORT"])
    print(f"Listening on http://127.0.0.1:{port}", flush=True)
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
'''

README = """
# Demo server

Set `OPENAI_API_KEY` to enable chat. Get one at https://platform.openai.com/api-keys
"""


def make_app(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / "app.py").write_text(APP)
    (root / "README.md").write_text(README)
    return root


def wait_for_url(job, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if job.url:
            return job.url
        if job.status in {"failed", "exited", "stopped"}:
            pytest.fail(f"job ended before listening: {job.status} {job.error}")
        time.sleep(0.1)
    pytest.fail(f"app did not report a URL in {timeout}s; last phase: {job.phase}")


def test_local_app_runs_and_serves(tmp_path):
    source = make_app(tmp_path / "demo")
    meta, project, keys = prepare(str(source))
    assert [key.name for key in keys] == ["OPENAI_API_KEY"]

    manager = JobManager()
    job = manager.start(meta, project.plan, {"OPENAI_API_KEY": "test-value"})
    try:
        url = wait_for_url(job)
        with urllib.request.urlopen(url, timeout=10) as response:
            assert response.read() == b"hello from gitrun"
    finally:
        manager.stop(job.id)
        manager.wait(job, timeout=15)

    assert job.status in {"stopped", "exited"}
    assert store.read_env(meta.id)["OPENAI_API_KEY"] == "test-value"
    if os.name != "nt":
        assert store.env_path(meta.id).stat().st_mode & 0o777 == 0o600


def test_zip_source_runs(tmp_path):
    source = make_app(tmp_path / "src")
    archive = tmp_path / "demo.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for name in ("app.py", "README.md"):
            zf.write(source / name, f"demo-main/{name}")

    meta, project, keys = prepare(str(archive))
    assert (meta.root / "app.py").is_file()
    assert [key.name for key in keys] == ["OPENAI_API_KEY"]

    manager = JobManager()
    job = manager.start(meta, project.plan, {"OPENAI_API_KEY": "x"})
    try:
        url = wait_for_url(job)
        with urllib.request.urlopen(url, timeout=10) as response:
            assert response.read() == b"hello from gitrun"
    finally:
        manager.stop(job.id)
        manager.wait(job, timeout=15)


def test_url_is_only_taken_from_app_output(tmp_path):
    source = make_app(tmp_path / "demo3")
    meta, project, _keys = prepare(str(source))
    job = Job(
        id="testjob",
        app_id=meta.id,
        app_name=meta.name,
        root=meta.root,
        plan=project.plan,
        env={},
        options=JobOptions(),
        status="installing",
        log_path=tmp_path / "job.log",
    )
    manager = JobManager()
    manager._on_line(job, "Server listening on http://127.0.0.1:9999")
    assert job.url is None

    job.status = "running"
    manager._on_line(job, "Server listening on http://127.0.0.1:9999")
    assert job.url == "http://127.0.0.1:9999"


def test_stop_releases_the_port(tmp_path):
    source = make_app(tmp_path / "demo2")
    meta, project, _keys = prepare(str(source))
    manager = JobManager()
    job = manager.start(meta, project.plan, {"OPENAI_API_KEY": "x"})
    url = wait_for_url(job)
    port = int(url.rsplit(":", 1)[1])
    manager.stop(job.id)
    manager.wait(job, timeout=15)
    time.sleep(0.5)
    with pytest.raises(OSError):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2):
            pass
