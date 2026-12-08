import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from gitrun.web import MANAGER, Handler

APP = '''
import os
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"web ui works"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(os.environ["PORT"])
    print(f"Running on http://127.0.0.1:{port}", flush=True)
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
'''


def get_json(url):
    with urllib.request.urlopen(url, timeout=120) as response:
        return json.loads(response.read().decode("utf-8"))


def post_json(url, payload):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.loads(response.read().decode("utf-8"))


def test_web_inspect_run_and_stop(tmp_path):
    source = tmp_path / "demo"
    source.mkdir()
    (source / "app.py").write_text(APP)
    (source / "README.md").write_text(
        "Set `OPENAI_API_KEY` from https://platform.openai.com/api-keys to enable chat.\n"
    )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    job_id = None
    try:
        with urllib.request.urlopen(base + "/", timeout=10) as response:
            html = response.read().decode("utf-8")
        assert "gitrun" in html

        inspected = post_json(base + "/api/inspect", {"source": str(source)})
        assert inspected["ok"] is True
        assert inspected["keys"][0]["name"] == "OPENAI_API_KEY"

        started = post_json(base + "/api/run", {"source": str(source), "env": {"OPENAI_API_KEY": "x"}})
        assert started["ok"] is True
        job_id = started["job_id"]

        deadline = time.time() + 120
        data = {}
        while time.time() < deadline:
            data = get_json(base + f"/api/jobs/{job_id}?offset=0")
            if data.get("url"):
                break
            if data.get("status") in {"failed", "exited", "stopped"}:
                pytest.fail(f"job ended early: {data.get('status')} {data.get('error')}")
            time.sleep(0.15)
        assert data.get("url"), data
        with urllib.request.urlopen(data["url"], timeout=10) as response:
            assert response.read() == b"web ui works"

        stopped = post_json(base + f"/api/jobs/{job_id}/stop", {})
        assert stopped["ok"] is True
    finally:
        if job_id:
            MANAGER.stop(job_id)
        server.shutdown()
        server.server_close()


def test_web_rejects_unknown_job():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            get_json(base + "/api/jobs/does-not-exist?offset=0")
        assert excinfo.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
