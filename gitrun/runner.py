"""Install, launch, watch, and stop an app."""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from gitrun import store
from gitrun.detect import RunPlan, Step
from gitrun.store import AppMeta
from gitrun.util import (
    base_env,
    free_port,
    pid_alive,
    pump_async,
    run_streaming,
    spawn,
    terminate,
    terminate_pid,
    venv_bin_dir,
    venv_python,
)

URL_RE = re.compile(
    r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]|[\w.-]+\.local):(\d{2,5})",
    re.I,
)
BARE_PORT_RE = re.compile(r"(?:listening|running|started|server).{0,40}?(?:port|:)\s*(\d{4,5})", re.I)
LOG_LOCK = threading.Lock()


@dataclass
class JobOptions:
    skip_install: bool = False
    reinstall: bool = False
    open_browser: bool = False
    detach: bool = False


@dataclass
class Job:
    id: str
    app_id: str
    app_name: str
    root: Path
    plan: RunPlan
    env: dict[str, str]
    options: JobOptions = field(default_factory=JobOptions)
    status: str = "queued"
    phase: str = "Queued"
    url: str | None = None
    port: int | None = None
    exit_code: int | None = None
    error: str | None = None
    pid: int | None = None
    log_path: Path | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    command: list[str] = field(default_factory=list)
    container_name: str | None = None
    proc: subprocess.Popen | None = field(default=None, repr=False)
    active_proc: subprocess.Popen | None = field(default=None, repr=False)
    on_line: Callable[[str], None] | None = field(default=None, repr=False)
    on_event: Callable[["Job"], None] | None = field(default=None, repr=False)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "app_id": self.app_id,
            "app_name": self.app_name,
            "status": self.status,
            "phase": self.phase,
            "url": self.url,
            "port": self.port,
            "exit_code": self.exit_code,
            "error": self.error,
            "pid": self.pid,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "log_path": str(self.log_path) if self.log_path else None,
            "command": shlex.join(self.command) if self.command else "",
            "kind": self.plan.kind,
            "ecosystem": self.plan.ecosystem,
        }


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.by_app: dict[str, str] = {}
        self.lock = threading.RLock()

    # ------------------------------------------------------------------ public

    def start(
        self,
        meta: AppMeta,
        plan: RunPlan,
        env: dict[str, str],
        options: JobOptions | None = None,
        on_line: Callable[[str], None] | None = None,
        on_event: Callable[[Job], None] | None = None,
    ) -> Job:
        options = options or JobOptions()
        port = free_port()
        job_id = uuid.uuid4().hex[:10]
        root = meta.root
        log_path = store.logs_dir(meta.id) / f"{time.strftime('%Y%m%d-%H%M%S')}-{job_id}.log"
        job = Job(
            id=job_id,
            app_id=meta.id,
            app_name=meta.name,
            root=root,
            plan=plan,
            env=dict(env),
            options=options,
            port=port,
            log_path=log_path,
            container_name=f"gitrun-{meta.id}-{job_id[:6]}",
            on_line=on_line,
            on_event=on_event,
        )
        with self.lock:
            self.jobs[job_id] = job
            self.by_app[meta.id] = job_id
        thread = threading.Thread(target=self._run, args=(job,), daemon=True)
        thread.start()
        return job

    def get(self, job_id: str) -> Job | None:
        with self.lock:
            return self.jobs.get(job_id)

    def job_for_app(self, app_id: str) -> Job | None:
        with self.lock:
            job_id = self.by_app.get(app_id)
            return self.jobs.get(job_id) if job_id else None

    def stop(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None:
            return False
        self._stop(job)
        return True

    def set_url(self, job_id: str, url: str) -> None:
        job = self.get(job_id)
        if job is None:
            return
        job.url = url
        job.phase = "Running"
        match = URL_RE.search(url)
        if match:
            job.port = int(match.group(1))
        self._persist(job)
        self._emit(job)

    def stop_existing(self, app_id: str) -> bool:
        job = self.job_for_app(app_id)
        if job is not None and job.status in {
            "queued", "preparing", "installing", "building", "starting", "running",
        }:
            self._stop(job)
            return True
        return self.stop_app(app_id)

    def stop_app(self, app_id: str) -> bool:
        job = self.job_for_app(app_id)
        if job is not None:
            self._stop(job)
            return True
        persisted = store.read_job(app_id) or {}
        pid = persisted.get("pid")
        stopped = False
        if isinstance(pid, int) and pid_alive(pid):
            terminate_pid(pid)
            stopped = True
        container = persisted.get("container_name")
        if container and persisted.get("command") and "docker" in persisted.get("command", [])[:1]:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True, check=False)
            stopped = True
        if stopped:
            persisted["status"] = "stopped"
            store.write_job(app_id, persisted)
        return stopped

    def wait(self, job: Job, timeout: float | None = None) -> str:
        deadline = time.time() + timeout if timeout else None
        while job.status in {"queued", "preparing", "installing", "building", "starting", "running"}:
            if deadline and time.time() > deadline:
                break
            time.sleep(0.1)
        return job.status

    # ----------------------------------------------------------------- private

    def _stop(self, job: Job) -> None:
        job.status = "stopping"
        job.phase = "Stopping"
        if job.active_proc is not None:
            terminate(job.active_proc)
        if job.proc is not None:
            terminate(job.proc)
        elif job.pid:
            terminate_pid(job.pid)
        if job.plan.ecosystem == "docker" and job.container_name:
            subprocess.run(
                ["docker", "rm", "-f", job.container_name],
                capture_output=True,
                check=False,
            )
        job.status = "stopped"
        job.phase = "Stopped"
        job.finished_at = time.time()
        self._persist(job)
        self._emit(job)

    def _emit(self, job: Job) -> None:
        if job.on_event is not None:
            try:
                job.on_event(job)
            except Exception:
                pass

    def _persist(self, job: Job) -> None:
        try:
            store.write_job(
                job.app_id,
                {
                    "job_id": job.id,
                    "pid": job.pid,
                    "status": job.status,
                    "phase": job.phase,
                    "url": job.url,
                    "port": job.port,
                    "started_at": job.started_at,
                    "finished_at": job.finished_at,
                    "log_path": str(job.log_path) if job.log_path else None,
                    "command": job.command,
                    "error": job.error,
                    "container_name": job.container_name,
                },
            )
        except OSError:
            pass

    def _log(self, job: Job, message: str) -> None:
        if job.log_path is None:
            return
        with LOG_LOCK:
            with open(job.log_path, "a", encoding="utf-8") as handle:
                handle.write(message + "\n")
        if job.on_line is not None:
            try:
                job.on_line(message)
            except Exception:
                pass

    def _context(self, job: Job) -> dict[str, str]:
        workdir = job.root / job.plan.workdir
        venv = workdir / ".gitrun-venv"
        python_path = venv_python(venv)
        if job.options.skip_install and not python_path.exists():
            python_path = Path(sys.executable)
        env_file = store.docker_env_path(job.app_id) if job.plan.ecosystem == "docker" else store.env_path(job.app_id)
        return {
            "port": str(job.port),
            "venv_dir": str(venv),
            "venv_python": str(python_path),
            "venv_bin": str(venv_bin_dir(venv)),
            "env_file": str(env_file),
            "app_id": job.app_id,
            "container_name": job.container_name or f"gitrun-{job.app_id}",
            "workdir": str(workdir),
        }

    def _render(self, value: str, context: dict[str, str]) -> str:
        try:
            return str(value).format(**context)
        except (KeyError, IndexError, ValueError):
            return str(value)

    def _render_argv(self, argv: list[str], context: dict[str, str]) -> list[str]:
        return [self._render(str(part), context) for part in argv]

    def _run_step(self, job: Job, step: Step, context: dict[str, str], env: dict[str, str]) -> None:
        argv = self._render_argv(step.argv, context)
        step_env = {key: self._render(value, context) for key, value in step.env.items()}
        full_env = base_env({**env, **step_env, "PORT": str(job.port)})
        job.phase = step.label
        self._persist(job)
        self._emit(job)
        self._log(job, f"\n$ {shlex.join(argv)}")

        def attempt(command: list[str]) -> int:
            try:
                code, _ = run_streaming(
                    command,
                    cwd=context["workdir"],
                    env=full_env,
                    on_line=lambda line: self._on_line(job, line),
                    timeout=1800,
                    on_proc=lambda proc: setattr(job, "active_proc", proc),
                )
                return code
            except FileNotFoundError:
                self._log(job, f"gitrun: command not found: {command[0]}")
                return 127
            except Exception as exc:  # includes ToolError timeouts
                self._log(job, f"gitrun: {exc}")
                return 1

        code = attempt(argv)
        if code != 0 and step.fallback is not None:
            fallback_argv = self._render_argv(step.fallback.argv, context)
            self._log(job, f"gitrun: retrying with: {shlex.join(fallback_argv)}")
            code = attempt(fallback_argv)
        if code != 0:
            if step.optional:
                self._log(job, f"gitrun: optional step failed ({step.label}); continuing.")
                return
            raise RuntimeError(f"{step.label} failed with exit code {code}.")

    def _on_line(self, job: Job, line: str) -> None:
        self._log(job, line)
        if job.url is not None or job.status not in {"starting", "running"}:
            return
        match = URL_RE.search(line)
        if match:
            url = match.group(0).replace("0.0.0.0", "127.0.0.1").replace("[::1]", "127.0.0.1")
            job.url = url
            job.port = int(match.group(1))
            job.phase = "Running"
            self._persist(job)
            self._emit(job)
            return
        match = BARE_PORT_RE.search(line)
        if match and job.plan.kind == "web":
            job.port = int(match.group(1))
            job.url = f"http://127.0.0.1:{job.port}"
            job.phase = "Running"
            self._persist(job)
            self._emit(job)

    def _run(self, job: Job) -> None:
        context = self._context(job)
        try:
            store.write_env(job.app_id, job.env)
            if job.plan.ecosystem == "docker":
                store.write_docker_env(job.app_id, job.env)
            if job.options.reinstall and not job.options.skip_install:
                shutil.rmtree(Path(context["venv_dir"]), ignore_errors=True)
                shutil.rmtree(job.root / job.plan.workdir / "node_modules", ignore_errors=True)

            if not job.options.skip_install:
                for step in job.plan.install:
                    if job.status == "stopping":
                        return
                    if (
                        step.label.startswith("Install Node dependencies")
                        and (Path(context["workdir"]) / "node_modules").exists()
                        and not job.options.reinstall
                    ):
                        self._log(job, "gitrun: node_modules already present; skipping install (use --reinstall to redo).")
                        continue
                    job.status = "installing"
                    self._run_step(job, step, context, job.env)
                if job.plan.build:
                    for step in job.plan.build:
                        if job.status == "stopping":
                            return
                        job.status = "building"
                        self._run_step(job, step, context, job.env)

            if job.status == "stopping":
                return
            job.status = "starting"
            job.phase = "Starting"
            self._persist(job)
            self._emit(job)

            argv = self._render_argv(job.plan.run.argv, context)
            job.command = argv
            step_env = {key: self._render(value, context) for key, value in job.plan.run.env.items()}
            child_env = base_env({**job.env, **step_env, "PORT": str(job.port)})
            self._log(job, f"\n$ {shlex.join(argv)}")
            detached_handle = None
            try:
                if job.options.detach and job.log_path is not None:
                    detached_handle = open(job.log_path, "a", encoding="utf-8")
                    proc = spawn(argv, cwd=context["workdir"], env=child_env, stdout=detached_handle)
                else:
                    proc = spawn(argv, cwd=context["workdir"], env=child_env)
            except FileNotFoundError as exc:
                raise RuntimeError(f"Command not found: {argv[0]}. Is it installed?") from exc
            job.proc = proc
            job.pid = proc.pid
            job.status = "running"
            job.phase = "Starting"
            self._persist(job)
            self._emit(job)

            if job.plan.kind == "web":
                fallback = threading.Timer(12.0, lambda: self._fallback_url(job))
                fallback.daemon = True
                fallback.start()
            else:
                fallback = None
            if detached_handle is None:
                pump_async(proc, lambda line: self._on_line(job, line))
            code = proc.wait()
            if detached_handle is not None:
                detached_handle.close()
            if fallback is not None:
                fallback.cancel()

            if job.status in {"stopping", "stopped"}:
                job.status = "stopped"
                job.phase = "Stopped"
            elif code == 0:
                job.status = "exited"
                job.phase = "Exited"
            else:
                job.status = "failed"
                job.phase = "Failed"
                job.error = f"App exited with code {code}."
        except Exception as exc:
            if job.status in {"stopping", "stopped"}:
                job.status = "stopped"
                job.phase = "Stopped"
            else:
                job.status = "failed"
                job.phase = "Failed"
                job.error = str(exc) if str(exc) else exc.__class__.__name__
                self._log(job, f"\ngitrun: {job.error}")
                if not isinstance(exc, RuntimeError):
                    self._log(job, traceback.format_exc())
        finally:
            job.finished_at = time.time()
            self._persist(job)
            self._emit(job)

    def _fallback_url(self, job: Job) -> None:
        if job.url is None and job.status == "running":
            job.url = f"http://127.0.0.1:{job.port}"
            job.phase = "Running"
            self._persist(job)
            self._emit(job)
