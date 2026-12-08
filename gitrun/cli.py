"""Command line interface for gitrun."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import signal
import sys
import textwrap
import threading
import time
import webbrowser
from pathlib import Path

from gitrun import __version__, store
from gitrun.detect import Project, analyze
from gitrun.github import fetch_source, github_token, parse_source
from gitrun.runner import URL_RE, JobManager, JobOptions
from gitrun.secrets import KeySpec, discover_keys, env_template
from gitrun.util import ToolError, mask_secret, pid_alive, tail_file, which

_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _style(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def bold(text: str) -> str:
    return _style("1", text)


def dim(text: str) -> str:
    return _style("2", text)


def green(text: str) -> str:
    return _style("32", text)


def yellow(text: str) -> str:
    return _style("33", text)


def red(text: str) -> str:
    return _style("31", text)


def cyan(text: str) -> str:
    return _style("36", text)


def say(message: str = "") -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(yellow(f"warning: {message}"), file=sys.stderr, flush=True)


def error(message: str) -> None:
    print(red(f"error: {message}"), file=sys.stderr, flush=True)


def _wrap(text: str, width: int = 88, indent: str = "  ") -> str:
    return textwrap.fill(text, width=width, initial_indent=indent, subsequent_indent=indent)


def parse_kv(items: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise ToolError(f"--env expects KEY=VALUE, got {item!r}")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise ToolError(f"--env expects KEY=VALUE, got {item!r}")
        values[key] = value
    return values


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :]
        if "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


# ------------------------------------------------------------------ preparation


def prepare(
    source_value: str,
    ref: str | None = None,
    subdir: str | None = None,
    refresh: bool = False,
    prefer_docker: bool = False,
    name: str | None = None,
    log=print,
) -> tuple[store.AppMeta, Project, list[KeySpec]]:
    source = parse_source(source_value)
    if ref:
        source.ref = ref
    if subdir:
        source.subdir = subdir

    app_id = store.make_app_id(source.location, source.owner, source.repo, source.ref, source.subdir)
    meta = store.load_meta(app_id)
    token = github_token()

    root: Path | None = None
    resolved_ref = meta.ref if meta else source.ref
    head_sha = meta.head_sha if meta else None
    root_rel = meta.root_rel if meta else "src"

    if meta is not None and not refresh and meta.root.exists():
        root = meta.root
        log(f"Using cached copy at {root}")
    else:
        dest = store.app_dir(app_id)
        root, resolved_ref, head_sha = fetch_source(source, dest, token, log=log)
        root_rel = root.relative_to(dest).as_posix()

    assert root is not None
    fallback_name = source.repo or Path(source.location).stem
    project = analyze(root, app_id=app_id, prefer_docker=prefer_docker, fallback_name=fallback_name)
    keys = discover_keys(root, project.readme_paths, project.readme_text)

    meta = store.AppMeta(
        id=app_id,
        source=source.location,
        name=name or project.name,
        ecosystem=project.plan.ecosystem,
        kind=project.plan.kind,
        owner=source.owner,
        repo=source.repo,
        ref=resolved_ref,
        subdir=source.subdir,
        head_sha=head_sha,
        root_rel=root_rel,
        plan=project.plan.to_dict(),
        keys=[spec.to_dict() for spec in keys],
    )
    meta.save()
    return meta, project, keys


def print_project(meta: store.AppMeta, project: Project, keys: list[KeySpec]) -> None:
    plan = project.plan
    label = f"{meta.owner}/{meta.repo}" if meta.owner and meta.repo else meta.source
    say()
    say(bold(f"{meta.name}") + dim(f"  ({label})"))
    kind = {"web": "web app", "cli": "command line app", "unknown": "app"}.get(plan.kind, plan.kind)
    say(f"  {cyan(plan.ecosystem)} · {kind} · {len(keys)} key(s) detected")
    if plan.workdir and plan.workdir != ".":
        say(dim(f"  workdir: {plan.workdir}"))
    if plan.entry:
        say(dim(f"  entry: {plan.entry}"))
    say()
    say(bold("  Plan"))
    step_number = 1
    for step in plan.install:
        say(f"   {step_number}. {step.label}")
        step_number += 1
    for step in plan.build:
        say(f"   {step_number}. {step.label}")
        step_number += 1
    say(f"   {step_number}. {plan.run.label}")
    say(dim(f"      $ {plan.run.display_command()}"))
    for note in plan.notes:
        say(yellow(f"  note: {note}"))


def _print_key(spec: KeySpec) -> None:
    flag = green("required") if spec.required else dim("optional")
    say(f"  {bold(spec.name)}  [{flag}]")
    if spec.description:
        say(_wrap(spec.description, 86, "    "))
    if spec.source_url:
        say(f"    {cyan('Get it:')} {spec.source_url}")


def print_keys(keys: list[KeySpec]) -> None:
    if not keys:
        say("\n  No API keys were detected in the README or env example.")
        return
    say()
    say(bold("  Keys the app may ask for"))
    for spec in keys:
        _print_key(spec)


def _prompt_key(spec: KeySpec, current: str | None) -> str | None:
    say()
    tag = green(" (required)") if spec.required else dim(" (optional)")
    say(bold(spec.name) + tag)
    if spec.description:
        say(_wrap(spec.description, 86, "  "))
    if spec.source_url:
        say(f"  {cyan('Get it:')} {spec.source_url}")
    if spec.placeholder and not current:
        say(dim(f"  Example value from the repo: {spec.placeholder}"))
    if current:
        prompt = f"  Value [{mask_secret(current)}] (Enter to keep, type to replace): "
    else:
        prompt = "  Paste value (hidden; Enter to skip): "
    try:
        value = getpass.getpass(prompt)
    except EOFError:
        return current
    value = value.strip()
    return value or current


def collect_env(
    meta: store.AppMeta,
    keys: list[KeySpec],
    env_pairs: list[str] | None = None,
    env_file: str | None = None,
    assume_yes: bool = False,
    reconfigure: bool = False,
) -> dict[str, str]:
    values = store.read_env(meta.id)
    if env_file:
        path = Path(env_file).expanduser()
        if not path.exists():
            raise ToolError(f"Env file not found: {path}")
        values.update(parse_env_file(path))
    if env_pairs:
        values.update(parse_kv(env_pairs))

    interactive = not assume_yes and sys.stdin.isatty()
    pending = list(keys) if reconfigure else [spec for spec in keys if spec.name not in values]

    saved = [spec.name for spec in keys if spec.name in values and spec not in pending]
    if saved:
        say()
        for name in saved:
            say(dim(f"  using saved {name} ({mask_secret(values[name])})"))

    if not pending:
        return values

    if not interactive:
        missing = [spec.name for spec in pending if spec.required]
        if missing:
            warn(
                "no interactive terminal, so these keys were not requested: "
                + ", ".join(missing)
                + ". Pass --env KEY=VALUE or --env-file."
            )
        return values

    say()
    say(bold(f"{len(pending)} key(s) to fill in.") + dim("  Blank skips a key."))
    for spec in pending:
        current = values.get(spec.name)
        try:
            new_value = _prompt_key(spec, current)
        except KeyboardInterrupt:
            say("\nStopped entering keys.")
            break
        if new_value:
            values[spec.name] = new_value
        elif spec.required and not current:
            warn(f"{spec.name} is still empty; the app may fail to start.")

    store.write_env(meta.id, values)
    return values


def _open_when_ready(manager: JobManager, job_id: str) -> None:
    def worker() -> None:
        for _ in range(600):
            job = manager.get(job_id)
            if job is None or job.url:
                break
            if job.status in {"failed", "exited", "stopped"}:
                return
            time.sleep(0.25)
        job = manager.get(job_id)
        if job and job.url:
            webbrowser.open(job.url)

    threading.Thread(target=worker, daemon=True).start()


def _raise_interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


def _install_sigterm_handler():
    try:
        return signal.signal(signal.SIGTERM, _raise_interrupt)
    except (AttributeError, OSError, ValueError):
        return None


def _restore_sigterm_handler(old) -> None:
    if old is None:
        return
    try:
        signal.signal(signal.SIGTERM, old)
    except (AttributeError, OSError, ValueError):
        pass


def _tail_for_url(job, timeout: float = 20.0) -> str | None:
    if job.log_path is None:
        return None
    offset = 0
    deadline = time.time() + timeout
    while time.time() < deadline:
        if job.url:
            return job.url
        text, offset = tail_file(job.log_path, offset)
        for line in text.splitlines():
            match = URL_RE.search(line)
            if match:
                return match.group(0).replace("0.0.0.0", "127.0.0.1").replace("[::1]", "127.0.0.1")
        if job.proc is not None and job.proc.poll() is not None:
            return None
        time.sleep(0.3)
    return None


# -------------------------------------------------------------------- commands


def cmd_run(args: argparse.Namespace) -> int:
    try:
        meta, project, keys = prepare(
            args.source,
            ref=args.ref,
            subdir=args.subdir,
            refresh=args.refresh,
            prefer_docker=args.docker,
            name=args.name,
        )
    except ToolError as exc:
        error(str(exc))
        return 1

    print_project(meta, project, keys)
    print_keys(keys)

    values = collect_env(
        meta,
        keys,
        env_pairs=args.env,
        env_file=args.env_file,
        assume_yes=args.yes,
        reconfigure=args.reconfigure,
    )

    manager = JobManager()
    previous = manager.job_for_app(meta.id)
    if previous and previous.status in {"running", "starting", "preparing", "installing", "building"}:
        say(dim(f"\nStopping the previous run of {meta.name}…"))
        manager.stop(previous.id)
        manager.wait(previous, 10)
    elif previous is None:
        persisted = store.read_job(meta.id) or {}
        if persisted.get("status") in {"running", "starting", "preparing", "installing", "building"}:
            say(dim(f"\nStopping the previous run of {meta.name}…"))
            manager.stop_existing(meta.id)

    announced = {"url": False}

    def on_event(job) -> None:
        if args.detach:
            return
        if job.url and not announced["url"]:
            announced["url"] = True
            say()
            say(green(f"  App is running at {job.url}"))
            say(dim("  Ctrl+C stops it."))
        if job.status == "failed" and job.error and not announced["url"]:
            pass

    def on_line(line: str) -> None:
        print(line, flush=True)

    say()
    say(dim("Preparing…"))
    job = manager.start(
        meta,
        project.plan,
        values,
        JobOptions(
            skip_install=args.no_install,
            reinstall=args.reinstall,
            open_browser=args.open_browser,
            detach=args.detach,
        ),
        on_line=on_line,
        on_event=on_event,
    )

    if args.open_browser:
        _open_when_ready(manager, job.id)

    if args.detach:
        if args.no_install or not (project.plan.install or project.plan.build):
            say(dim("Starting in the background…"))
        else:
            say(dim("Installing in the background (this can take a while)…"))
        deadline = time.time() + 900
        while time.time() < deadline:
            if job.status in {"running", "failed", "exited", "stopped"}:
                break
            time.sleep(0.2)
        url = job.url or (_tail_for_url(job, timeout=25) if job.status == "running" else None)
        if url:
            if not job.url:
                manager.set_url(job.id, url)
            say(green(f"\n  App is running at {url}"))
        else:
            job_now = manager.get(job.id)
            if job_now and job_now.error:
                error(job_now.error)
                return 1
            say(dim(f"\n  Started in the background. Logs: {job.log_path}"))
        say(dim(f"  Stop it with: gitrun stop {meta.id}"))
        return 0

    old_handler = _install_sigterm_handler()
    try:
        manager.wait(job)
    except KeyboardInterrupt:
        say("\nStopping…")
        manager.stop(job.id)
        manager.wait(job, timeout=10)
        return 130
    finally:
        _restore_sigterm_handler(old_handler)

    if job.status == "failed":
        error(job.error or "the app failed to start")
        if job.log_path:
            say(dim(f"Full log: {job.log_path}"))
        return 1
    if job.status == "exited":
        say(dim("\nApp exited."))
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    try:
        meta, project, keys = prepare(
            args.source,
            ref=args.ref,
            subdir=args.subdir,
            refresh=args.refresh,
            prefer_docker=args.docker,
            name=args.name,
            log=(lambda _message: None) if args.json else print,
        )
    except ToolError as exc:
        error(str(exc))
        return 1

    if args.output:
        Path(args.output).write_text(env_template(keys), encoding="utf-8")

    if args.json:
        payload = {
            "app_id": meta.id,
            "name": meta.name,
            "source": meta.source,
            "owner": meta.owner,
            "repo": meta.repo,
            "ref": meta.ref,
            "ecosystem": project.plan.ecosystem,
            "kind": project.plan.kind,
            "plan": project.plan.to_dict(),
            "keys": [spec.to_dict() for spec in keys],
        }
        say(json.dumps(payload, indent=2))
        return 0

    print_project(meta, project, keys)
    print_keys(keys)
    if args.output:
        say(dim(f"\nWrote env template to {args.output}"))
    say(dim(f"\nApp id: {meta.id}"))
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    apps = store.list_apps()
    if not apps:
        say("No apps yet. Run: gitrun run https://github.com/owner/repo")
        return 0
    say(f"{'APP ID':40} {'NAME':26} {'STACK':10} {'STATUS':10} LAST USED")
    for meta in apps:
        job = store.read_job(meta.id) or {}
        status = job.get("status") or "never run"
        if status == "running" and isinstance(job.get("pid"), int) and not pid_alive(job["pid"]):
            status = "stopped"
        last = time.strftime("%Y-%m-%d %H:%M", time.localtime(meta.updated_at))
        say(f"{meta.id[:40]:40} {meta.name[:26]:26} {meta.ecosystem[:10]:10} {status[:10]:10} {last}")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    manager = JobManager()
    if args.app == "all":
        stopped = sum(1 for meta in store.list_apps() if manager.stop_app(meta.id))
        say(f"Stopped {stopped} app(s).")
        return 0
    meta = store.find_app(args.app)
    if manager.stop_app(meta.id):
        say(f"Stopped {meta.name}.")
        return 0
    say(f"{meta.name} is not running.")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    meta = store.find_app(args.app)
    logs = sorted(store.logs_dir(meta.id).glob("*.log"), key=lambda path: path.stat().st_mtime)
    if not logs:
        say("No logs yet.")
        return 0
    path = logs[-1]
    if args.follow:
        offset = max(0, path.stat().st_size - 8192)
        say(dim(f"Following {path} (Ctrl+C to stop)"))
        try:
            while True:
                text, offset = tail_file(path, offset)
                if text:
                    sys.stdout.write(text)
                    sys.stdout.flush()
                time.sleep(0.3)
        except KeyboardInterrupt:
            return 0
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in lines[-args.lines :]:
        say(line)
    say(dim(f"\nLog file: {path}"))
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    meta = store.find_app(args.app)
    if not args.yes:
        answer = input(f"Delete {meta.name} and its environment? [y/N] ").strip().lower()
        if answer not in {"y", "yes"}:
            say("Cancelled.")
            return 0
    JobManager().stop_app(meta.id)
    store.remove_app(meta.id)
    say(f"Removed {meta.name}.")
    return 0


def cmd_env(args: argparse.Namespace) -> int:
    meta = store.find_app(args.app)
    specs = [
        KeySpec(**{key: value for key, value in item.items() if key in KeySpec.__dataclass_fields__})
        for item in meta.keys
    ]
    if not specs:
        say("No keys were recorded for this app.")
        return 0
    values = collect_env(
        meta,
        specs,
        env_pairs=args.env,
        env_file=args.env_file,
        assume_yes=args.yes,
        reconfigure=True,
    )
    store.write_env(meta.id, values)
    say(green(f"Saved {len(values)} value(s) to {store.env_path(meta.id)}"))
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    from gitrun.util import base_env, run_streaming

    checks = [
        ("python", [sys.executable, "--version"]),
        ("git", ["git", "--version"]),
        ("node", ["node", "--version"]),
        ("npm", ["npm", "--version"]),
        ("pnpm", ["pnpm", "--version"]),
        ("yarn", ["yarn", "--version"]),
        ("uv", ["uv", "--version"]),
        ("cargo", ["cargo", "--version"]),
        ("go", ["go", "version"]),
        ("java", ["java", "-version"]),
        ("ruby", ["ruby", "--version"]),
        ("php", ["php", "--version"]),
        ("dotnet", ["dotnet", "--version"]),
        ("docker", ["docker", "--version"]),
    ]
    say(f"gitrun {__version__} on {sys.platform}")
    say(dim(f"home: {store.home()}"))
    say()
    for name, argv in checks:
        if which(argv[0]) is None:
            say(f"  {name:8} {dim('not installed')}")
            continue
        try:
            _code, lines = run_streaming(argv, env=base_env(), timeout=20)
            version = next((line for line in lines if line.strip()), "")
        except Exception as exc:  # pragma: no cover - defensive
            version = f"error: {exc}"
        say(f"  {name:8} {version[:90]}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from gitrun.web import serve

    try:
        serve(host=args.host, port=args.port, open_browser=args.open_browser)
    except ToolError as exc:
        error(str(exc))
        return 1
    return 0


# ---------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gitrun",
        description="Paste a GitHub repo (or a zip/folder) and gitrun fetches, prepares, asks for keys, and launches it.",
    )
    parser.add_argument("--version", action="version", version=f"gitrun {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_source_options(target: argparse.ArgumentParser) -> None:
        target.add_argument("source", help="GitHub URL, owner/repo, zip file, or folder")
        target.add_argument("--ref", help="Branch, tag, or commit to use")
        target.add_argument("--subdir", help="Subdirectory inside the repository to run")
        target.add_argument("--name", help="Display name for this app")
        target.add_argument("--refresh", action="store_true", help="Re-download the source even if cached")
        target.add_argument("--docker", action="store_true", help="Build and run the repo's Dockerfile")

    run_parser = sub.add_parser("run", help="Fetch, prepare, and launch an app")
    add_source_options(run_parser)
    run_parser.add_argument("--env", action="append", default=[], metavar="KEY=VALUE", help="Provide a key non-interactively")
    run_parser.add_argument("--env-file", metavar="FILE", help="Read keys from a dotenv file")
    run_parser.add_argument("--yes", "-y", action="store_true", help="Do not prompt for keys")
    run_parser.add_argument("--no-install", action="store_true", help="Skip dependency installation")
    run_parser.add_argument("--reinstall", action="store_true", help="Recreate the virtualenv/node_modules")
    run_parser.add_argument("--reconfigure", action="store_true", help="Ask for saved keys again")
    run_parser.add_argument("--detach", "-d", action="store_true", help="Leave the app running in the background")
    run_parser.add_argument("--open", action="store_true", dest="open_browser", help="Open the app URL in a browser")
    run_parser.set_defaults(func=cmd_run)

    inspect_parser = sub.add_parser("inspect", help="Show the plan and keys without running anything")
    add_source_options(inspect_parser)
    inspect_parser.add_argument("--json", action="store_true", help="Machine-readable output")
    inspect_parser.add_argument("--output", metavar="FILE", help="Write a .env template")
    inspect_parser.set_defaults(func=cmd_inspect)

    list_parser = sub.add_parser("list", help="List cached apps")
    list_parser.set_defaults(func=cmd_list)

    stop_parser = sub.add_parser("stop", help="Stop a running app (or 'all')")
    stop_parser.add_argument("app")
    stop_parser.set_defaults(func=cmd_stop)

    logs_parser = sub.add_parser("logs", help="Show an app's latest log")
    logs_parser.add_argument("app")
    logs_parser.add_argument("-n", "--lines", type=int, default=200)
    logs_parser.add_argument("-f", "--follow", action="store_true")
    logs_parser.set_defaults(func=cmd_logs)

    remove_parser = sub.add_parser("remove", help="Delete a cached app and its environment")
    remove_parser.add_argument("app")
    remove_parser.add_argument("--yes", "-y", action="store_true")
    remove_parser.set_defaults(func=cmd_remove)

    env_parser = sub.add_parser("env", help="Update the saved keys for an app")
    env_parser.add_argument("app")
    env_parser.add_argument("--env", action="append", default=[], metavar="KEY=VALUE")
    env_parser.add_argument("--env-file", metavar="FILE")
    env_parser.add_argument("--yes", "-y", action="store_true")
    env_parser.set_defaults(func=cmd_env)

    doctor_parser = sub.add_parser("doctor", help="Show which language toolchains are available")
    doctor_parser.set_defaults(func=cmd_doctor)

    serve_parser = sub.add_parser("serve", help="Start the local web interface")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8765)
    serve_parser.add_argument("--open", action="store_true", dest="open_browser")
    serve_parser.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ToolError as exc:
        error(str(exc))
        return 1
    except KeyboardInterrupt:
        say("\nInterrupted.")
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
