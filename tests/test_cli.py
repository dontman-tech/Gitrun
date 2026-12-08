import json
import time
import urllib.request

import pytest

from gitrun import store
from gitrun.cli import main, parse_env_file, parse_kv
from gitrun.runner import JobManager
from gitrun.util import ToolError, pid_alive


def test_inspect_json(tmp_path, capsys):
    source = tmp_path / "demo"
    source.mkdir()
    (source / "app.py").write_text("print('hi')\n")
    (source / "README.md").write_text(
        "Set `OPENAI_API_KEY` from https://platform.openai.com/api-keys\n"
    )
    code = main(["inspect", str(source), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["keys"][0]["name"] == "OPENAI_API_KEY"
    assert payload["ecosystem"] == "python"


def test_inspect_rejects_non_github_url(capsys):
    code = main(["inspect", "https://gitlab.com/owner/repo"])
    assert code == 1
    assert "github.com" in capsys.readouterr().err


def test_list_is_empty(capsys):
    assert main(["list"]) == 0
    assert "No apps yet" in capsys.readouterr().out


def test_run_detach_starts_and_stops(tmp_path, capsys):
    source = tmp_path / "web"
    source.mkdir()
    (source / "app.py").write_text(
        "import http.server, os\n"
        "port = int(os.environ['PORT'])\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
        "    def log_message(self, *args): pass\n"
        "print(f'http://127.0.0.1:{port}', flush=True)\n"
        "http.server.HTTPServer(('127.0.0.1', port), H).serve_forever()\n"
    )
    code = main(["run", str(source), "--yes", "--no-install", "--detach"])
    assert code == 0
    assert "App is running at" in capsys.readouterr().out

    app = store.list_apps()[0]
    job = store.read_job(app.id)
    assert job is not None
    try:
        assert urllib.request.urlopen(job["url"], timeout=5).read() == b"ok"
    finally:
        assert JobManager().stop_app(app.id)
    for _ in range(50):
        if not pid_alive(job["pid"]):
            break
        time.sleep(0.1)


def test_parse_kv_and_env_file(tmp_path):
    assert parse_kv(["A=1", "B=two=three"]) == {"A": "1", "B": "two=three"}
    with pytest.raises(ToolError):
        parse_kv(["NOVALUE"])

    env_file = tmp_path / ".env"
    env_file.write_text('# comment\nexport OPENAI_API_KEY="sk-test"\nPLAIN=value\n')
    assert parse_env_file(env_file) == {"OPENAI_API_KEY": "sk-test", "PLAIN": "value"}
