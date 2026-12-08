"""A small local web UI: paste a repo, fill in keys, watch it start."""

from __future__ import annotations

import json
import signal
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from gitrun import __version__, store
from gitrun.cli import prepare
from gitrun.runner import JobManager, JobOptions
from gitrun.util import ToolError, pid_alive, tail_file

MANAGER = JobManager()
PREPARE_LOCK = threading.Lock()


def _json_response(handler: BaseHTTPRequestHandler, payload: dict, status: int = 200) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def _read_json(handler: BaseHTTPRequestHandler) -> dict:
    length = int(handler.headers.get("Content-Length") or 0)
    if length <= 0:
        return {}
    raw = handler.rfile.read(length)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ToolError(f"Invalid JSON body: {exc}") from exc
    if not isinstance(data, dict):
        raise ToolError("Expected a JSON object.")
    return data


class Handler(BaseHTTPRequestHandler):
    server_version = f"gitrun/{__version__}"

    def log_message(self, _format: str, *_args) -> None:  # keep the console clean
        pass

    def _send_html(self, html: str) -> None:
        body = (
            html.replace("__VERSION__", __version__)
            .replace("__HOME__", str(store.home()))
            .encode("utf-8")
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in {"/", "/index.html"}:
            self._send_html(INDEX_HTML)
            return
        if path == "/api/health":
            _json_response(self, {"ok": True, "version": __version__, "home": str(store.home())})
            return
        if path == "/api/apps":
            apps = []
            for meta in store.list_apps():
                job = store.read_job(meta.id) or {}
                status = job.get("status") or "never run"
                if status == "running" and isinstance(job.get("pid"), int) and not pid_alive(job["pid"]):
                    status = "stopped"
                apps.append(
                    {
                        "id": meta.id,
                        "name": meta.name,
                        "source": meta.source,
                        "ecosystem": meta.ecosystem,
                        "kind": meta.kind,
                        "status": status,
                        "url": job.get("url"),
                        "updated_at": meta.updated_at,
                    }
                )
            _json_response(self, {"ok": True, "apps": apps})
            return
        if path.startswith("/api/jobs/"):
            job_id = path.rsplit("/", 1)[-1]
            job = MANAGER.get(job_id)
            if job is None:
                _json_response(self, {"ok": False, "error": "Unknown job."}, 404)
                return
            query = urllib.parse.parse_qs(parsed.query)
            try:
                offset = int((query.get("offset") or ["0"])[0])
            except ValueError:
                offset = 0
            text, new_offset = ("", offset)
            if job.log_path is not None:
                text, new_offset = tail_file(job.log_path, offset)
            payload = {"ok": True, "log": text, "offset": new_offset}
            payload.update(job.to_dict())
            _json_response(self, payload)
            return
        _json_response(self, {"ok": False, "error": "Not found."}, 404)

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        try:
            body = _read_json(self)
        except ToolError as exc:
            _json_response(self, {"ok": False, "error": str(exc)}, 400)
            return

        if path == "/api/inspect":
            self._handle_inspect(body)
            return
        if path == "/api/run":
            self._handle_run(body)
            return
        if path.startswith("/api/jobs/") and path.endswith("/stop"):
            job_id = path.split("/")[3]
            stopped = MANAGER.stop(job_id)
            _json_response(self, {"ok": stopped, "error": None if stopped else "Unknown job."})
            return
        _json_response(self, {"ok": False, "error": "Not found."}, 404)

    # ------------------------------------------------------------------ actions

    def _handle_inspect(self, body: dict) -> None:
        source = str(body.get("source") or "").strip()
        if not source:
            _json_response(self, {"ok": False, "error": "Paste a GitHub URL, zip path, or folder."}, 400)
            return
        try:
            with PREPARE_LOCK:
                meta, project, keys = prepare(
                    source,
                    ref=body.get("ref") or None,
                    subdir=body.get("subdir") or None,
                    refresh=bool(body.get("refresh")),
                    prefer_docker=bool(body.get("docker")),
                    log=lambda _message: None,
                )
        except ToolError as exc:
            _json_response(self, {"ok": False, "error": str(exc)}, 400)
            return
        except Exception as exc:  # pragma: no cover - defensive
            _json_response(self, {"ok": False, "error": f"Unexpected error: {exc}"}, 500)
            return
        _json_response(
            self,
            {
                "ok": True,
                "app": meta.to_dict(),
                "plan": project.plan.to_dict(),
                "keys": [spec.to_dict() for spec in keys],
            },
        )

    def _handle_run(self, body: dict) -> None:
        source = str(body.get("source") or "").strip()
        if not source:
            _json_response(self, {"ok": False, "error": "Paste a GitHub URL, zip path, or folder."}, 400)
            return
        env = body.get("env") or {}
        if not isinstance(env, dict):
            _json_response(self, {"ok": False, "error": "env must be an object of KEY: value pairs."}, 400)
            return
        options = body.get("options") or {}
        try:
            with PREPARE_LOCK:
                meta, project, _keys = prepare(
                    source,
                    ref=body.get("ref") or None,
                    subdir=body.get("subdir") or None,
                    refresh=bool(body.get("refresh")),
                    prefer_docker=bool(options.get("docker")),
                    log=lambda _message: None,
                )
        except ToolError as exc:
            _json_response(self, {"ok": False, "error": str(exc)}, 400)
            return
        except Exception as exc:  # pragma: no cover - defensive
            _json_response(self, {"ok": False, "error": f"Unexpected error: {exc}"}, 500)
            return

        previous = MANAGER.job_for_app(meta.id)
        if previous is not None and previous.status in {"running", "starting", "installing", "building", "preparing"}:
            MANAGER.stop(previous.id)
        elif previous is None:
            persisted = store.read_job(meta.id) or {}
            if persisted.get("status") in {"running", "starting", "preparing", "installing", "building"}:
                MANAGER.stop_existing(meta.id)

        job = MANAGER.start(
            meta,
            project.plan,
            {str(key): str(value) for key, value in env.items() if value not in (None, "")},
            JobOptions(
                skip_install=bool(options.get("skip_install")),
                reinstall=bool(options.get("reinstall")),
                detach=False,
            ),
        )
        _json_response(self, {"ok": True, "job_id": job.id, "app": meta.to_dict(), "url": job.url})


INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>gitrun</title>
<style>
  :root {
    --bg: #0a0c10;
    --panel: #11151c;
    --panel-2: #161b24;
    --border: #232b36;
    --text: #e6edf3;
    --muted: #8b98a9;
    --accent: #6ee7b7;
    --accent-2: #7dd3fc;
    --danger: #f87171;
    --warn: #fbbf24;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: radial-gradient(1200px 600px at 20% -10%, #16212b 0%, var(--bg) 55%);
    color: var(--text); font: 15px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    min-height: 100vh;
  }
  .wrap { max-width: 1040px; margin: 0 auto; padding: 44px 22px 80px; }
  header { display: flex; align-items: baseline; gap: 14px; margin-bottom: 8px; }
  h1 { font-size: 30px; margin: 0; letter-spacing: -0.02em; }
  h1 span { color: var(--accent); }
  .tag { color: var(--muted); font-family: var(--mono); font-size: 12px; }
  .lede { color: var(--muted); margin: 0 0 26px; max-width: 720px; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 18px; }
  .search { display: flex; gap: 10px; flex-wrap: wrap; }
  .search input[type=text] {
    flex: 1 1 420px; min-width: 240px; background: var(--panel-2); border: 1px solid var(--border);
    color: var(--text); border-radius: 10px; padding: 13px 14px; font-family: var(--mono); font-size: 14px;
    outline: none; transition: border-color .15s;
  }
  .search input[type=text]:focus { border-color: var(--accent-2); }
  button {
    background: var(--accent); color: #052e22; border: 0; border-radius: 10px; padding: 12px 18px;
    font-weight: 700; font-size: 14px; cursor: pointer; transition: transform .08s, opacity .15s;
  }
  button:hover { transform: translateY(-1px); }
  button:disabled { opacity: .45; cursor: not-allowed; transform: none; }
  button.ghost { background: transparent; color: var(--text); border: 1px solid var(--border); font-weight: 600; }
  button.danger { background: transparent; color: var(--danger); border: 1px solid #4b2020; }
  .advanced { display: flex; gap: 10px; margin-top: 10px; flex-wrap: wrap; align-items: center; }
  .advanced input { background: var(--panel-2); border: 1px solid var(--border); color: var(--text);
    border-radius: 8px; padding: 8px 10px; font-family: var(--mono); font-size: 12px; }
  label.check { display: inline-flex; gap: 6px; align-items: center; color: var(--muted); font-size: 13px; }
  .hidden { display: none !important; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-top: 18px; }
  @media (max-width: 760px) { .grid { grid-template-columns: 1fr; } }
  .section-title { font-size: 12px; letter-spacing: .12em; text-transform: uppercase; color: var(--muted); margin: 0 0 10px; }
  .project-head { display: flex; justify-content: space-between; gap: 12px; align-items: start; }
  .project-name { font-size: 20px; font-weight: 700; }
  .project-meta { color: var(--muted); font-family: var(--mono); font-size: 12px; margin-top: 2px; }
  .pill { border-radius: 999px; padding: 3px 10px; font-size: 12px; font-family: var(--mono); border: 1px solid var(--border); color: var(--muted); white-space: nowrap; }
  .pill.running { color: var(--accent); border-color: #1f5c47; }
  .pill.failed { color: var(--danger); border-color: #5c1f1f; }
  .pill.starting, .pill.preparing, .pill.installing, .pill.building { color: var(--warn); border-color: #5c4a1f; }
  ol.steps { margin: 0; padding-left: 22px; color: var(--text); }
  ol.steps li { margin: 5px 0; }
  ol.steps code { color: var(--accent-2); font-family: var(--mono); font-size: 12px; }
  .note { color: var(--warn); font-size: 13px; margin-top: 8px; }
  .key { border-top: 1px solid var(--border); padding: 13px 0; }
  .key:first-of-type { border-top: 0; }
  .key-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .key-name { font-family: var(--mono); font-size: 13px; font-weight: 700; }
  .badge { font-size: 11px; border-radius: 999px; padding: 1px 8px; border: 1px solid var(--border); color: var(--muted); }
  .badge.req { color: var(--accent); border-color: #1f5c47; }
  .key-desc { color: var(--muted); font-size: 13px; margin: 5px 0 7px; }
  .key a { color: var(--accent-2); text-decoration: none; font-size: 12px; }
  .key a:hover { text-decoration: underline; }
  .key input { width: 100%; background: var(--panel-2); border: 1px solid var(--border); color: var(--text);
    border-radius: 8px; padding: 9px 11px; font-family: var(--mono); font-size: 12px; }
  .console { margin-top: 18px; background: #07090c; border: 1px solid var(--border); border-radius: 14px; overflow: hidden; }
  .console-head { display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 10px 14px; border-bottom: 1px solid var(--border); background: #0b0e13; }
  .console-title { font-family: var(--mono); font-size: 12px; color: var(--muted); }
  pre.log { margin: 0; padding: 14px; height: 340px; overflow: auto; font-family: var(--mono); font-size: 12px;
    line-height: 1.5; color: #c7d2df; white-space: pre-wrap; word-break: break-word; }
  .url-bar { margin-top: 14px; display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  .url-bar a { color: var(--accent); font-family: var(--mono); font-size: 14px; }
  .error { background: #2a1215; border: 1px solid #5c1f1f; color: #ffb4b4; padding: 12px 14px;
    border-radius: 10px; margin-top: 14px; font-size: 13px; white-space: pre-wrap; }
  .apps { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 10px; }
  .app-chip { border: 1px solid var(--border); background: var(--panel-2); color: var(--text);
    border-radius: 999px; padding: 6px 12px; font-size: 12px; font-family: var(--mono); cursor: pointer; }
  .app-chip:hover { border-color: var(--accent-2); }
  .app-chip .dot { color: var(--muted); }
  .footer { color: var(--muted); font-size: 12px; margin-top: 30px; }
  .footer code { font-family: var(--mono); }
  .spin { display: inline-block; width: 12px; height: 12px; border: 2px solid #0b3b2c;
    border-top-color: var(--accent); border-radius: 50%; animation: spin .8s linear infinite; margin-right: 8px; }
  @keyframes spin { to { transform: rotate(360deg); } }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>git<span>run</span></h1>
    <span class="tag">v__VERSION__ · local</span>
  </header>
  <p class="lede">Paste a GitHub repository, a zip file, or a folder. gitrun downloads it, works out how to
    build and start it, asks for the keys the README talks about, and runs it here.</p>

  <div class="card">
    <div class="search">
      <input id="source" type="text" spellcheck="false" placeholder="https://github.com/owner/repo  ·  or C:\\path\\app.zip" autofocus>
      <button id="go">Inspect</button>
    </div>
    <div class="advanced">
      <input id="ref" type="text" placeholder="branch / tag (optional)" spellcheck="false">
      <input id="subdir" type="text" placeholder="subfolder (optional)" spellcheck="false">
      <label class="check"><input id="docker" type="checkbox"> use Dockerfile</label>
      <label class="check"><input id="refresh" type="checkbox"> re-download</label>
    </div>
    <div id="recent" class="apps"></div>
  </div>

  <div id="error" class="error hidden"></div>

  <div id="result" class="hidden">
    <div class="grid">
      <div class="card">
        <div class="project-head">
          <div>
            <div id="project-name" class="project-name"></div>
            <div id="project-meta" class="project-meta"></div>
          </div>
          <span id="status" class="pill">idle</span>
        </div>
        <div style="margin-top:14px">
          <p class="section-title">Plan</p>
          <ol id="steps" class="steps"></ol>
          <div id="notes"></div>
        </div>
        <div id="url-bar" class="url-bar hidden">
          <a id="app-url" href="#" target="_blank" rel="noopener"></a>
          <button id="stop" class="danger">Stop</button>
        </div>
      </div>

      <div class="card">
        <p class="section-title">Keys <span id="key-count" style="text-transform:none;letter-spacing:0"></span></p>
        <div id="keys"></div>
        <div style="margin-top:16px; display:flex; gap:10px; align-items:center; flex-wrap:wrap">
          <button id="launch">Launch app</button>
          <span id="launch-hint" class="tag">Keys are written to a local, private env file.</span>
        </div>
      </div>
    </div>

    <div id="console" class="console hidden">
      <div class="console-head">
        <span class="console-title" id="console-title">output</span>
        <span class="tag" id="phase"></span>
      </div>
      <pre id="log" class="log"></pre>
    </div>
  </div>

  <p class="footer">Downloaded code runs on this machine with your permissions. Only run repositories you trust.
    Everything is cached under <code>__HOME__</code>.</p>
</div>

<script>
const $ = (id) => document.getElementById(id);
const state = { app: null, keys: [], jobId: null, offset: 0, timer: null, busy: false };

function showError(message) {
  const box = $("error");
  if (!message) { box.classList.add("hidden"); box.textContent = ""; return; }
  box.textContent = message;
  box.classList.remove("hidden");
}

function setBusy(busy) {
  state.busy = busy;
  $("go").disabled = busy;
  $("go").innerHTML = busy ? '<span class="spin"></span>Working' : "Inspect";
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  let data = {};
  try { data = await response.json(); } catch (_) {}
  if (!response.ok || data.ok === false) {
    throw new Error(data.error || `Request failed (${response.status})`);
  }
  return data;
}

function fillForm(app) {
  if (!app) return;
  if (app.source) $("source").value = app.source;
  $("ref").value = app.ref || "";
  $("subdir").value = app.subdir || "";
}

async function inspect() {
  const source = $("source").value.trim();
  if (!source) { $("source").focus(); return; }
  showError("");
  setBusy(true);
  $("result").classList.add("hidden");
  try {
    const data = await api("/api/inspect", {
      source,
      ref: $("ref").value.trim(),
      subdir: $("subdir").value.trim(),
      refresh: $("refresh").checked,
      docker: $("docker").checked,
    });
    state.app = data.app;
    state.keys = data.keys || [];
    renderProject(data);
    renderKeys(data.keys || []);
    $("result").classList.remove("hidden");
    if (state.keys.length === 0) {
      await launch();
    }
  } catch (err) {
    showError(err.message);
  } finally {
    setBusy(false);
  }
}

function renderProject(data) {
  const app = data.app;
  const plan = data.plan;
  $("project-name").textContent = app.name;
  const source = app.owner && app.repo ? `${app.owner}/${app.repo}` : app.source;
  const ref = app.ref ? ` @ ${app.ref}` : "";
  const where = plan.workdir && plan.workdir !== "." ? ` · ${plan.workdir}` : "";
  $("project-meta").textContent = `${source}${ref} · ${plan.ecosystem} · ${plan.kind === "web" ? "web app" : "app"}${where}`;

  const steps = $("steps");
  steps.innerHTML = "";
  const all = [...(plan.install || []), ...(plan.build || [])];
  all.forEach((step) => {
    const li = document.createElement("li");
    li.textContent = step.label;
    steps.appendChild(li);
  });
  const run = document.createElement("li");
  run.innerHTML = `${escapeHtml(plan.run.label)} <code>${escapeHtml(plan.run.command)}</code>`;
  steps.appendChild(run);

  const notes = $("notes");
  notes.innerHTML = "";
  (plan.notes || []).forEach((note) => {
    const div = document.createElement("div");
    div.className = "note";
    div.textContent = note;
    notes.appendChild(div);
  });

  $("status").className = "pill";
  $("status").textContent = "ready";
  $("url-bar").classList.add("hidden");
  $("console").classList.add("hidden");
  $("log").textContent = "";
  $("key-count").textContent = data.keys.length ? `(${data.keys.filter(k => k.required).length} required)` : "";
}

function renderKeys(keys) {
  const box = $("keys");
  box.innerHTML = "";
  if (!keys.length) {
    box.innerHTML = '<p class="key-desc">No keys detected. Launch and watch the output.</p>';
    return;
  }
  keys.forEach((key) => {
    const wrap = document.createElement("div");
    wrap.className = "key";
    const badge = key.required ? '<span class="badge req">required</span>' : '<span class="badge">optional</span>';
    const link = key.source_url
      ? `<a href="${escapeAttr(key.source_url)}" target="_blank" rel="noopener">where to get it</a>`
      : "";
    wrap.innerHTML = `
      <div class="key-head">
        <span class="key-name">${escapeHtml(key.name)}</span>
        ${badge}
        ${link}
      </div>
      <div class="key-desc">${escapeHtml(key.description || "")}</div>
      <input class="key-input" data-name="${escapeAttr(key.name)}" type="password"
             autocomplete="off" spellcheck="false" placeholder="paste ${escapeAttr(key.name)}">
    `;
    box.appendChild(wrap);
  });
}

function collectEnv() {
  const env = {};
  document.querySelectorAll(".key-input").forEach((input) => {
    const value = input.value.trim();
    if (value) env[input.dataset.name] = value;
  });
  return env;
}

async function launch() {
  if (!state.app) { await inspect(); return; }
  showError("");
  $("launch").disabled = true;
  $("launch").innerHTML = '<span class="spin"></span>Starting';
  $("console").classList.remove("hidden");
  $("log").textContent = "";
  state.offset = 0;
  try {
    const data = await api("/api/run", {
      source: $("source").value.trim(),
      ref: $("ref").value.trim(),
      subdir: $("subdir").value.trim(),
      refresh: false,
      env: collectEnv(),
      options: {
        docker: $("docker").checked,
        reinstall: false,
      },
    });
    state.jobId = data.job_id;
    $("console-title").textContent = `output · ${data.job_id}`;
    $("status").className = "pill starting";
    $("status").textContent = "starting";
    startPolling();
  } catch (err) {
    showError(err.message);
  } finally {
    $("launch").disabled = false;
    $("launch").textContent = "Launch app";
  }
}

function startPolling() {
  stopPolling();
  state.timer = setInterval(poll, 800);
  poll();
}

function stopPolling() {
  if (state.timer) clearInterval(state.timer);
  state.timer = null;
}

async function poll() {
  if (!state.jobId) return;
  try {
    const data = await api(`/api/jobs/${state.jobId}?offset=${state.offset}`);
    if (data.log) {
      const log = $("log");
      const pinned = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
      log.textContent += data.log;
      if (pinned) log.scrollTop = log.scrollHeight;
    }
    state.offset = data.offset;
    const status = data.status || "unknown";
    $("status").className = "pill " + status;
    $("status").textContent = status;
    $("phase").textContent = data.phase || "";
    if (data.url) {
      $("url-bar").classList.remove("hidden");
      $("app-url").href = data.url;
      $("app-url").textContent = data.url;
    }
    if (data.error) showError(data.error);
    if (["failed", "exited", "stopped"].includes(status)) {
      stopPolling();
      if (status === "exited") $("status").textContent = "stopped";
    }
  } catch (err) {
    stopPolling();
    showError(err.message);
  }
}

async function stopApp() {
  if (!state.jobId) return;
  try {
    await api(`/api/jobs/${state.jobId}/stop`, {});
  } catch (err) {
    showError(err.message);
  }
}

async function loadApps() {
  try {
    const data = await api("/api/apps");
    const box = $("recent");
    box.innerHTML = "";
    (data.apps || []).slice(0, 8).forEach((app) => {
      const chip = document.createElement("button");
      chip.className = "app-chip";
      chip.type = "button";
      chip.innerHTML = `${escapeHtml(app.name)} <span class="dot">·</span> ${escapeHtml(app.status)}`;
      chip.title = app.source;
      chip.addEventListener("click", async () => {
        $("source").value = app.source;
        await inspect();
      });
      box.appendChild(chip);
    });
  } catch (_) {}
}

function escapeHtml(value) {
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}
function escapeAttr(value) {
  return escapeHtml(value).replace(/"/g, "&quot;");
}

$("go").addEventListener("click", inspect);
$("source").addEventListener("keydown", (event) => { if (event.key === "Enter") inspect(); });
$("launch").addEventListener("click", launch);
$("stop").addEventListener("click", stopApp);
loadApps();
</script>
</body>
</html>
"""


def serve(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = False) -> None:
    if host not in {"127.0.0.1", "localhost", "::1", "0.0.0.0", "::"}:
        raise ToolError("Refusing to bind the web UI to a public interface. Use 127.0.0.1.")
    try:
        httpd = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        raise ToolError(f"Could not listen on {host}:{port}: {exc}") from exc

    display_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    url = f"http://{display_host}:{port}"
    print(f"gitrun web UI: {url}")
    if host in {"0.0.0.0", "::"}:
        print("warning: listening on all interfaces; anyone who can reach this port can run code.")
    print("Ctrl+C to stop the server. Stopping it also stops the apps it launched.")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    def _raise_interrupt(signum, frame) -> None:
        raise KeyboardInterrupt

    old_handler = None
    try:
        old_handler = signal.signal(signal.SIGTERM, _raise_interrupt)
    except (AttributeError, OSError, ValueError):
        pass

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down the web UI and its apps.")
    finally:
        if old_handler is not None:
            try:
                signal.signal(signal.SIGTERM, old_handler)
            except (AttributeError, OSError, ValueError):
                pass
        for job in list(MANAGER.jobs.values()):
            if job.status in {"queued", "preparing", "installing", "building", "starting", "running"}:
                MANAGER.stop(job.id)
        httpd.server_close()
