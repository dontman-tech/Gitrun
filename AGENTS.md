# Repository notes for agents

`gitrun` is a zero-runtime-dependency Python CLI and local web UI that fetches a GitHub
repo (or zip/folder), detects how to install and run it, discovers required API keys
from env examples/README/code, and launches the app.

## Commands

```bash
pip install -e . pytest
python -m pytest                 # full suite, includes real subprocess end-to-end tests
python -m gitrun --help
python -m gitrun inspect <source> --json
python -m gitrun serve --port 8765
```

The `gitrun` console script may land in `~/.local/bin`, which is not always on PATH in
this environment. `python -m gitrun` always works.

## Architecture

- `gitrun/github.py`: URL parsing (`parse_source`), default-branch resolution, codeload/
  API zipball download, safe extraction, local folder copy.
- `gitrun/detect.py`: `analyze(root)` scans up to depth 2 and returns a `Project` with a
  `RunPlan`. `Step.argv` supports `{port}`, `{venv_python}`, `{venv_bin}`, `{env_file}`,
  `{app_id}`, `{container_name}` placeholders rendered by the runner.
- `gitrun/secrets.py`: `discover_keys(root, readme_paths, readme_text)`. Only the root
  README contributes README-only key mentions; docs are used for descriptions. Plain
  `.env` files are never treated as examples. Tests/docs dirs are skipped for code scans.
- `gitrun/runner.py`: `JobManager.start()` spawns a background thread, runs install/build
  steps, then the app. Detects `http://host:port` in output only while the job is
  `starting`/`running`, so install logs cannot fake a URL. Detached jobs write child
  stdout straight to the log file so they survive the CLI exiting. `stop_existing()`
  stops both in-process jobs and jobs persisted by an earlier detached CLI; `set_url()`
  persists a URL found by tailing a detached log. Docker jobs are stopped with
  `docker rm -f` as well as a process signal. Foreground CLI runs and `serve` install a
  SIGTERM handler so a normal kill stops their children too.
- `gitrun/store.py`: `GITRUN_HOME` or `~/.gitrun`; app checkout at `apps/<id>/src`; private
  env file at `apps/<id>/.gitrun/env` (mode 600); `docker.env` is the comment-free copy
  passed to `docker run --env-file`; `job.json` for cross-process stop/list.
- `gitrun/web.py`: stdlib `ThreadingHTTPServer`; `INDEX_HTML` is one embedded page with
  inline CSS/JS. API: `/api/inspect`, `/api/run`, `/api/jobs/<id>?offset=N`,
  `/api/jobs/<id>/stop`, `/api/apps`.

## Conventions and gotchas

- Never pass gitrun's own credentials (`GITHUB_TOKEN`, `GH_TOKEN`, `OPENHANDS_API_KEY`,
  `OH_GIT_*`) into a downloaded app. `util.base_env()` strips them; explicit user values
  passed to `base_env(extra)` win.
- `subprocess` children start in a new session/process group so `terminate()` can kill
  the whole tree. Do not remove `start_new_session` / `CREATE_NEW_PROCESS_GROUP`.
- `Job.on_line` is the CLI printer. `JobManager._log` is the only log writer and calls it;
  avoid double-printing by routing child lines through `_on_line`.
- Placeholder rendering uses `str.format`; commands must not contain stray `{`/`}`.
- Flask detection prefers `python -m flask --app <module> run` when the app has no
  `app.run(...)`; test files (`test_*`, `conftest`, `tests/`) are ignored for module
  discovery so a test fixture cannot become the chosen app.
- `analyze()` combines a detector's internal `workdir` with the candidate's depth, so
  nested Go/.NET/Rust projects keep a correct cwd.
- Tests use `GITRUN_HOME` pointed at a temp dir (autouse fixture in `tests/conftest.py`).
  End-to-end tests really create a venv, start a Python HTTP server, request it, and stop
  it. Keep them hermetic; do not add tests that require GitHub network access.
- Run `python -m pytest` before finishing changes to `detect.py` or `secrets.py`; the
  heuristic tests are the main regression net.
