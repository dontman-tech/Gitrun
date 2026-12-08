"""Work out what a repository is and how to install and launch it."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from gitrun.util import IS_WINDOWS, ToolError, walk_files, which

try:  # Python 3.11+
    import tomllib as _toml
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    import tomli as _toml  # type: ignore[no-redef]

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    "target",
    "dist",
    "build",
    ".next",
    ".nuxt",
    ".svelte-kit",
    "vendor",
    "site-packages",
    ".mypy_cache",
    ".pytest_cache",
    ".tox",
    ".idea",
    ".vscode",
}
README_SKIP = {
    "changelog",
    "changes",
    "license",
    "licence",
    "contributing",
    "code_of_conduct",
    "security",
    "authors",
    "contributors",
}
PY_ENTRY_NAMES = [
    "main.py",
    "app.py",
    "run.py",
    "server.py",
    "bot.py",
    "start.py",
    "cli.py",
    "manage.py",
    "__main__.py",
]
PY_WEB_DEPS = {
    "flask",
    "fastapi",
    "uvicorn",
    "django",
    "streamlit",
    "gradio",
    "aiohttp",
    "tornado",
    "starlette",
    "sanic",
    "pyramid",
    "bottle",
}
NODE_WEB_DEPS = {
    "next",
    "vite",
    "react-scripts",
    "nuxt",
    "svelte",
    "@sveltejs/kit",
    "astro",
    "express",
    "fastify",
    "koa",
    "@remix-run/dev",
    "parcel",
    "webpack-dev-server",
}
WEB_HINTS = re.compile(
    r"(Flask\(|FastAPI\(|django|HTTPServer|StreamingHTTPServer|serve_forever|http\.server|"
    r"aiohttp|uvicorn|streamlit|gradio|socketserver|app\.run\()",
    re.I,
)
DISPLAY_REPLACEMENTS = {
    "{venv_python}": "python",
    "{venv_bin}": "venv/bin",
    "{port}": "<port>",
    "{env_file}": ".env",
    "{app_id}": "<app>",
    "{container_name}": "<container>",
}


@dataclass
class Step:
    label: str
    argv: list[str]
    shell: bool = False
    optional: bool = False
    env: dict[str, str] = field(default_factory=dict)
    fallback: Step | None = None

    def display_command(self) -> str:
        parts = []
        for part in self.argv:
            text = str(part)
            for placeholder, replacement in DISPLAY_REPLACEMENTS.items():
                text = text.replace(placeholder, replacement)
            parts.append(text)
        return " ".join(parts)

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "command": self.display_command(),
            "optional": self.optional,
        }


@dataclass
class RunPlan:
    ecosystem: str
    kind: str
    run: Step
    install: list[Step] = field(default_factory=list)
    build: list[Step] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    score: int = 0
    workdir: str = "."
    entry: str | None = None
    package_manager: str | None = None
    default_port: int = 8000

    def to_dict(self) -> dict:
        return {
            "ecosystem": self.ecosystem,
            "kind": self.kind,
            "workdir": self.workdir,
            "entry": self.entry,
            "package_manager": self.package_manager,
            "install": [step.to_dict() for step in self.install],
            "build": [step.to_dict() for step in self.build],
            "run": self.run.to_dict(),
            "notes": self.notes,
            "default_port": self.default_port,
        }


@dataclass
class Project:
    name: str
    root: Path
    plan: RunPlan
    alternatives: list[RunPlan]
    readme_paths: list[Path]
    readme_text: str


def _read(path: Path, limit: int = 1_500_000) -> str:
    try:
        if path.stat().st_size > limit:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _load_toml(path: Path) -> dict:
    try:
        with open(path, "rb") as handle:
            return _toml.load(handle)
    except (OSError, ValueError):
        return {}


def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _dep_name(spec: str) -> str:
    return re.split(r"[<>=!~;\[\s@]", spec.strip(), maxsplit=1)[0].lower()


def _iter_py_files(root: Path, max_files: int = 400):
    count = 0
    for path in walk_files(root, SKIP_DIRS):
        if path.suffix != ".py":
            continue
        try:
            if path.stat().st_size > 500_000:
                continue
        except OSError:
            continue
        yield path
        count += 1
        if count >= max_files:
            return


def _python_imports(root: Path, module: str) -> bool:
    pattern = re.compile(rf"^\s*(?:import\s+{re.escape(module)}\b|from\s+{re.escape(module)}\b)", re.M)
    for path in _iter_py_files(root):
        if pattern.search(_read(path)):
            return True
    return False


def _python_text(root: Path, max_files: int = 200) -> str:
    chunks = []
    for index, path in enumerate(_iter_py_files(root, max_files)):
        chunks.append(_read(path))
        if index >= max_files - 1:
            break
    return "\n".join(chunks)


def _find_readmes(root: Path) -> list[Path]:
    found: list[Path] = []
    for path in sorted(root.iterdir()):
        if not path.is_file():
            continue
        stem = path.stem.lower()
        if (
            stem.startswith("readme")
            or stem in {"setup", "install", "installation", "getting-started", "configuration"}
        ) and path.suffix.lower() in {".md", ".rst", ".txt", ""} and path.stat().st_size < 2_000_000:
            found.append(path)
    docs = root / "docs"
    if docs.is_dir():
        for path in walk_files(docs, SKIP_DIRS, max_files=200):
            if path.suffix.lower() in {".md", ".mdx", ".rst"} and path.stat().st_size < 1_000_000:
                found.append(path)
            if len(found) > 40:
                break
    return found


def _project_name(
    root: Path, pyproject: dict, package_json: dict, cargo: dict, go_mod: str, fallback: str | None = None
) -> str:
    for candidate in (
        pyproject.get("project", {}).get("name"),
        pyproject.get("tool", {}).get("poetry", {}).get("name"),
        package_json.get("name"),
        cargo.get("package", {}).get("name"),
    ):
        if candidate:
            return str(candidate)
    match = re.search(r"^module\s+(\S+)", go_mod, re.M)
    if match:
        return match.group(1).rstrip("/").split("/")[-1]
    return fallback or root.name


def _candidate_roots(root: Path, max_depth: int = 2) -> list[Path]:
    result = [root]
    frontier = [root]
    for depth in range(1, max_depth + 1):
        next_frontier: list[Path] = []
        for parent in frontier:
            try:
                children = sorted(parent.iterdir())
            except OSError:
                continue
            for child in children:
                if not child.is_dir() or child.name.startswith(".") or child.name in SKIP_DIRS:
                    continue
                result.append(child)
                next_frontier.append(child)
                if len(result) > 120:
                    return result
        frontier = next_frontier
    return result


# --------------------------------------------------------------------------- python


def _python_plan(root: Path) -> RunPlan | None:
    pyproject_path = root / "pyproject.toml"
    requirements = [root / "requirements.txt", *sorted(root.glob("requirements/*.txt"))]
    setup_py = root / "setup.py"
    setup_cfg = root / "setup.cfg"
    pipfile = root / "Pipfile"
    has_pyproject = pyproject_path.exists()
    requirement_files = [path for path in requirements if path.is_file()]
    has_manifest = has_pyproject or bool(requirement_files) or setup_py.exists() or setup_cfg.exists() or pipfile.exists()

    pyproject = _load_toml(pyproject_path) if has_pyproject else {}
    project_table = pyproject.get("project", {}) or {}
    poetry = (pyproject.get("tool", {}) or {}).get("poetry", {}) or {}
    deps = [_dep_name(dep) for dep in (project_table.get("dependencies") or [])]
    deps += [str(name).lower() for name in (poetry.get("dependencies") or {})]
    scripts: dict[str, str] = dict(project_table.get("scripts") or {})
    scripts.update({str(k): str(v) for k, v in (poetry.get("scripts") or {}).items()})

    for path in requirement_files:
        for line in _read(path).splitlines():
            line = line.strip()
            if not line or line.startswith(("#", "-", "git+", "http://", "https://")):
                continue
            name = _dep_name(line)
            if name:
                deps.append(name)

    py_files = [path for path in root.glob("*.py") if path.is_file()]
    if not has_manifest and not py_files:
        return None

    entry = _python_entry(root, deps)
    uses_streamlit = "streamlit" in deps or _python_imports(root, "streamlit")
    uses_gradio = "gradio" in deps or _python_imports(root, "gradio")
    if entry is None and (uses_streamlit or uses_gradio):
        entry = _first_py(root, "streamlit" if uses_streamlit else "gradio") or _first_py(root)
    uses_django = (root / "manage.py").exists() and ("django" in deps or _python_imports(root, "django"))
    uses_fastapi = "fastapi" in deps or _python_imports(root, "fastapi")
    uses_flask = "flask" in deps or _python_imports(root, "flask")
    flask_module = _flask_module(root) if uses_flask else None

    venv = ".gitrun-venv"
    py = "{venv_python}"
    uv = which("uv")
    install: list[Step] = [Step("Create virtual environment", [sys.executable, "-m", "venv", venv])]

    def pip_step(label: str, args: list[str]) -> Step:
        if uv:
            return Step(
                label,
                [uv, "pip", "install", "--python", py, *args],
                fallback=Step(label, [py, "-m", "pip", "install", *args]),
            )
        return Step(label, [py, "-m", "pip", "install", *args])

    for path in requirement_files:
        relative = path.relative_to(root).as_posix()
        install.append(pip_step(f"Install {relative}", ["-r", relative]))
    packaged = bool(project_table) or bool(poetry) or setup_py.exists() or setup_cfg.exists()
    if packaged:
        install.append(pip_step("Install the project and its dependencies", ["-e", "."]))
    if not install[1:] and py_files:
        install.append(Step("Check pip", [py, "-m", "pip", "--version"], optional=True))

    notes: list[str] = []
    build: list[Step] = []
    kind = "unknown"
    port = 8000
    top_entry = entry is not None and entry.parent == root and entry.name in PY_ENTRY_NAMES

    if uses_django:
        kind = "web"
        run = Step("Run Django development server", [py, "manage.py", "runserver", "127.0.0.1:{port}"])
        build.append(Step("Apply database migrations", [py, "manage.py", "migrate", "--noinput"], optional=True))
        entry = "manage.py"
    elif uses_streamlit and entry:
        kind = "web"
        run = Step(
            "Run Streamlit app",
            [
                py,
                "-m",
                "streamlit",
                "run",
                str(entry.relative_to(root)),
                "--server.address",
                "127.0.0.1",
                "--server.port",
                "{port}",
                "--server.headless",
                "true",
            ],
        )
    elif uses_gradio and entry:
        kind = "web"
        run = Step("Run Gradio app", [py, str(entry.relative_to(root))], env={"GRADIO_SERVER_PORT": "{port}", "GRADIO_SERVER_NAME": "127.0.0.1"})
    elif uses_flask and flask_module and (entry is None or not _contains(entry, "app.run(")):
        kind = "web"
        run = Step(
            "Run Flask app",
            [py, "-m", "flask", "--app", flask_module, "run", "--host", "127.0.0.1", "--port", "{port}"],
        )
    elif uses_fastapi and not _contains(entry, "uvicorn.run"):
        module = _fastapi_module(root)
        if module:
            kind = "web"
            run = Step(
                "Run FastAPI with uvicorn",
                [py, "-m", "uvicorn", module, "--host", "127.0.0.1", "--port", "{port}"],
            )
        elif entry is not None:
            kind = "web"
            run = _python_run_step(py, entry, root)
        else:
            return None
    elif scripts and not top_entry:
        script_name = _pick_script(scripts, root.name)
        script_path = Path("{venv_bin}") / (script_name + (".exe" if IS_WINDOWS else ""))
        run = Step(f"Run console script '{script_name}'", [str(script_path)])
        entry = script_name
    elif entry is not None:
        text = _read(entry)
        if uses_flask or WEB_HINTS.search(text):
            kind = "web"
        run = _python_run_step(py, entry, root)
    elif scripts:
        script_name = _pick_script(scripts, root.name)
        script_path = Path("{venv_bin}") / (script_name + (".exe" if IS_WINDOWS else ""))
        run = Step(f"Run console script '{script_name}'", [str(script_path)])
        entry = script_name
    else:
        return None

    if uses_streamlit:
        notes.append("Streamlit app: the browser opens once the server is ready.")
    if pipfile.exists():
        notes.append("Pipfile found. gitrun installs from pyproject/requirements; run `pipenv install` yourself if a dependency is missing.")

    score = 60 if has_manifest else 30
    score += 10 if entry is not None else 0
    score += 6 if scripts else 0
    score += 8 if kind == "web" else 0
    if uses_streamlit or uses_gradio:
        score += 4

    if isinstance(entry, Path):
        entry_label = entry.relative_to(root).as_posix()
    elif entry:
        entry_label = str(entry)
    else:
        entry_label = None

    return RunPlan(
        ecosystem="python",
        kind=kind,
        run=run,
        install=install,
        build=build,
        notes=notes,
        score=score,
        entry=entry_label,
        default_port=port,
    )


def _contains(entry: Path | None, needle: str) -> bool:
    return bool(entry and needle in _read(entry))


def _python_run_step(py: str, entry: Path, root: Path) -> Step:
    relative = entry.relative_to(root)
    if entry.name == "__main__.py" and relative.parent.as_posix() not in {".", ""}:
        module = relative.parent.as_posix().replace("/", ".")
        return Step("Run Python package", [py, "-m", module])
    return Step("Run Python entry point", [py, relative.as_posix()])


def _python_entry(root: Path, deps: list[str]) -> Path | None:
    for name in PY_ENTRY_NAMES:
        candidate = root / name
        if candidate.is_file():
            return candidate
    for child in sorted(root.iterdir()):
        if child.is_dir() and child.name not in SKIP_DIRS and (child / "__main__.py").is_file():
            return child / "__main__.py"
    candidates: list[Path] = []
    for path in _iter_py_files(root):
        if not _is_test_file(root, path) and "__main__" in _read(path):
            candidates.append(path)
    if candidates:
        candidates.sort(key=lambda item: (len(item.relative_to(root).parts), len(item.name)))
        return candidates[0]
    return None


def _first_py(root: Path, module: str | None = None) -> Path | None:
    pattern = (
        re.compile(rf"^\s*(?:import\s+{re.escape(module)}\b|from\s+{re.escape(module)}\b)", re.M)
        if module
        else None
    )
    for path in _iter_py_files(root):
        if pattern is None or pattern.search(_read(path)):
            return path
    return None


def _pick_script(scripts: dict[str, str], repo_name: str) -> str:
    normalized = repo_name.lower().replace("_", "-")
    for name in scripts:
        if name.lower().replace("_", "-") == normalized:
            return name
    return next(iter(scripts))


def _is_test_file(root: Path, path: Path) -> bool:
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = path.parts
    return path.name.startswith(("test_", "conftest")) or "tests" in parts or "test" in parts


def _flask_module(root: Path) -> str | None:
    matches: list[Path] = []
    for path in _iter_py_files(root, max_files=120):
        if _is_test_file(root, path):
            continue
        if re.search(r"^\s*\w+\s*=\s*Flask\(", _read(path), re.M):
            matches.append(path)
    if not matches:
        return None
    matches.sort(key=lambda item: (len(item.relative_to(root).parts), len(item.name)))
    relative = matches[0].relative_to(root).with_suffix("")
    parts = list(relative.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) or None


def _fastapi_module(root: Path) -> str | None:
    for path in _iter_py_files(root, max_files=120):
        if _is_test_file(root, path):
            continue
        text = _read(path)
        if re.search(r"^\s*\w+\s*=\s*FastAPI\(", text, re.M) or re.search(r"^\s*app\s*=\s*FastAPI\(", text, re.M):
            relative = path.relative_to(root).with_suffix("")
            parts = list(relative.parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            module = ".".join(parts)
            if module:
                return f"{module}:app"
    return None


# ----------------------------------------------------------------------------- node


def _node_plan(root: Path) -> RunPlan | None:
    package_path = root / "package.json"
    if not package_path.exists():
        return None
    package = _load_json(package_path)
    scripts: dict[str, str] = package.get("scripts") or {}
    deps = {
        **{str(k).lower(): v for k, v in (package.get("dependencies") or {}).items()},
        **{str(k).lower(): v for k, v in (package.get("devDependencies") or {}).items()},
    }

    pm = "npm"
    if (root / "pnpm-lock.yaml").exists():
        pm = "pnpm"
    elif (root / "yarn.lock").exists():
        pm = "yarn"
    elif (root / "bun.lockb").exists():
        pm = "bun"

    if pm != "npm" and not which(pm):
        pm = "npm"

    if pm == "npm":
        if (root / "package-lock.json").exists() or (root / "npm-shrinkwrap.json").exists():
            install_argv = ["npm", "ci", "--no-audit", "--no-fund"]
        else:
            install_argv = ["npm", "install", "--no-audit", "--no-fund"]
    else:
        install_argv = [pm, "install"]

    install = [Step(f"Install Node dependencies with {pm}", install_argv)]
    notes: list[str] = []
    build: list[Step] = []

    script = None
    for candidate in ("dev", "start", "serve", "preview"):
        if candidate in scripts:
            script = candidate
            break

    if script is None:
        main_file = None
        for name in (package.get("main"), "index.js", "server.js", "app.js"):
            if name and (root / name).is_file():
                main_file = root / name
                break
        if main_file is None:
            return None
        run = Step("Run Node entry point", ["node", str(main_file.relative_to(root))], env={"PORT": "{port}"})
        kind = "unknown"
        entry = str(main_file.relative_to(root))
    else:
        argv = [pm, "run", script]
        if pm in {"npm", "pnpm"}:
            argv.append("--")
        if "next" in deps:
            argv += ["-p", "{port}"]
        elif "vite" in deps or "@sveltejs/kit" in deps or "astro" in deps:
            argv += ["--port", "{port}", "--host", "127.0.0.1"]
        run = Step(f"Run {pm} script '{script}'", argv, env={"PORT": "{port}", "BROWSER": "none"})
        kind = "web" if (deps.keys() & NODE_WEB_DEPS) or script in {"dev", "start", "serve", "preview"} else "unknown"
        entry = f"{pm} run {script}"

    if script in {"start", "serve"} and "build" in scripts and "dev" not in scripts:
        build.append(Step("Build the app", [pm, "run", "build"]))
    if "prisma" in deps:
        build.append(Step("Generate Prisma client", [pm, "exec", "prisma", "generate"], optional=True))
        notes.append("Prisma detected: you may need DATABASE_URL and a migration step.")

    score = 60 + (8 if kind == "web" else 0) + (5 if script else 0)
    return RunPlan(
        ecosystem="node",
        kind=kind,
        run=run,
        install=install,
        build=build,
        notes=notes,
        score=score,
        entry=entry,
        package_manager=pm,
        default_port=3000,
    )


# ------------------------------------------------------------------------ compiled


def _rust_plan(root: Path) -> RunPlan | None:
    cargo_path = root / "Cargo.toml"
    if not cargo_path.exists():
        return None
    cargo = _load_toml(cargo_path)
    run_dir = root
    if "package" not in cargo and "workspace" in cargo:
        for member in cargo.get("workspace", {}).get("members", []) or []:
            candidate = root / member
            if (candidate / "src" / "main.rs").exists():
                run_dir = candidate
                break
    if not (run_dir / "src" / "main.rs").exists() and not (run_dir / "src" / "bin").is_dir():
        return None
    notes = []
    if not which("cargo"):
        notes.append("Rust is not installed. Install it from https://rustup.rs and run again.")
    return RunPlan(
        ecosystem="rust",
        kind="unknown",
        run=Step("Build and run with Cargo", ["cargo", "run", "--release"]),
        install=[Step("Fetch Rust crates", ["cargo", "fetch"], optional=True)],
        notes=notes,
        score=55,
        workdir="." if run_dir == root else run_dir.relative_to(root).as_posix(),
        entry="src/main.rs",
        default_port=8080,
    )


def _go_plan(root: Path) -> RunPlan | None:
    go_mod = root / "go.mod"
    if not go_mod.exists():
        return None
    main_dirs = []
    for path in walk_files(root, SKIP_DIRS):
        if path.suffix != ".go":
            continue
        text = _read(path, 200_000)
        if re.search(r"^package\s+main\b", text, re.M) and re.search(r"^func\s+main\s*\(", text, re.M):
            main_dirs.append(path.parent)
    if not main_dirs:
        return None
    main_dirs.sort(key=lambda item: (len(item.relative_to(root).parts), len(str(item))))
    target = main_dirs[0]
    rel = target.relative_to(root).as_posix()
    argv = ["go", "run", "."] if rel == "." else ["go", "run", f"./{rel}"]
    notes = [] if which("go") else ["Go is not installed. Install it from https://go.dev/dl and run again."]
    return RunPlan(
        ecosystem="go",
        kind="unknown",
        run=Step("Build and run with Go", argv, env={"PORT": "{port}"}),
        install=[Step("Download Go modules", ["go", "mod", "download"], optional=True)],
        notes=notes,
        score=55,
        workdir=".",
        entry=rel,
        default_port=8080,
    )


def _java_plan(root: Path) -> RunPlan | None:
    maven = root / "pom.xml"
    gradle = root / "build.gradle"
    gradle_kts = root / "build.gradle.kts"
    if not (maven.exists() or gradle.exists() or gradle_kts.exists()):
        return None
    maven_text = _read(maven)
    gradle_text = _read(gradle) + _read(gradle_kts)
    spring = "spring-boot" in maven_text or "org.springframework.boot" in gradle_text
    notes = []
    if not which("java"):
        notes.append("Java is not installed. Install a JDK 17+ from https://adoptium.net and run again.")

    if maven.exists():
        wrapper = root / "mvnw"
        mvn = str(wrapper) if wrapper.exists() else "mvn"
        if wrapper.exists():
            try:
                wrapper.chmod(wrapper.stat().st_mode | 0o111)
            except OSError:
                pass
        install = [Step("Resolve Maven dependencies", [mvn, "-q", "-DskipTests", "dependency:resolve"], optional=True)]
        if spring:
            run = Step(
                "Run Spring Boot",
                [mvn, "spring-boot:run", "-Dspring-boot.run.arguments=--server.port={port}"],
                env={"SERVER_PORT": "{port}"},
            )
        else:
            run = Step("Compile and run with Maven", [mvn, "-q", "compile", "exec:java"], env={"PORT": "{port}"})
    else:
        wrapper = root / "gradlew"
        gradle_cmd = str(wrapper) if wrapper.exists() else "gradle"
        if wrapper.exists():
            try:
                wrapper.chmod(wrapper.stat().st_mode | 0o111)
            except OSError:
                pass
        install = []
        if spring:
            run = Step("Run Spring Boot", [gradle_cmd, "bootRun", "--args=--server.port={port}"], env={"SERVER_PORT": "{port}"})
        else:
            run = Step("Run with Gradle", [gradle_cmd, "run"], env={"PORT": "{port}"})

    return RunPlan(
        ecosystem="java",
        kind="web" if spring else "unknown",
        run=run,
        install=install,
        notes=notes,
        score=45,
        default_port=8080,
    )


def _ruby_plan(root: Path) -> RunPlan | None:
    gemfile = root / "Gemfile"
    if not gemfile.exists():
        return None
    rails = (root / "bin" / "rails").exists() or (root / "config" / "application.rb").exists()
    if rails:
        run = Step("Run Rails server", ["bundle", "exec", "rails", "server", "-b", "127.0.0.1", "-p", "{port}"])
        kind = "web"
    else:
        entry = next((root / name for name in ("main.rb", "app.rb", "run.rb") if (root / name).exists()), None)
        if entry is None:
            return None
        run = Step("Run Ruby entry point", ["bundle", "exec", "ruby", entry.name], env={"PORT": "{port}"})
        kind = "unknown"
    notes = [] if which("bundle") else ["Bundler is not installed. Install Ruby from https://www.ruby-lang.org and run again."]
    return RunPlan(
        ecosystem="ruby",
        kind=kind,
        run=run,
        install=[Step("Install gems", ["bundle", "install"])],
        notes=notes,
        score=50,
        default_port=3000,
    )


def _php_plan(root: Path) -> RunPlan | None:
    if not (root / "composer.json").exists() and not (root / "index.php").exists():
        return None
    notes = [] if which("php") else ["PHP is not installed. Install PHP 8+ and run again."]
    if (root / "artisan").exists():
        run = Step("Run Laravel server", ["php", "artisan", "serve", "--host=127.0.0.1", "--port={port}"])
    else:
        run = Step("Serve PHP app", ["php", "-S", "127.0.0.1:{port}", "-t", "."])
    install = []
    if (root / "composer.json").exists():
        composer = which("composer")
        if composer:
            install.append(Step("Install Composer dependencies", [composer, "install", "--no-interaction"]))
        else:
            notes.append("Composer is not installed; PHP dependencies were skipped.")
    return RunPlan(
        ecosystem="php",
        kind="web",
        run=run,
        install=install,
        notes=notes,
        score=45,
        default_port=8000,
    )


def _dotnet_plan(root: Path) -> RunPlan | None:
    projects = list(root.glob("*.csproj")) + list(root.glob("*/*.csproj"))
    if not projects:
        return None
    project = min(projects)
    workdir = project.parent.relative_to(root).as_posix() or "."
    notes = [] if which("dotnet") else [".NET is not installed. Install the .NET SDK from https://dotnet.microsoft.com and run again."]
    return RunPlan(
        ecosystem="dotnet",
        kind="web",
        run=Step("Run .NET project", ["dotnet", "run", "--urls", "http://127.0.0.1:{port}"]),
        notes=notes,
        score=45,
        workdir=workdir,
        entry=project.name,
        default_port=5000,
    )


def _static_plan(root: Path) -> RunPlan | None:
    index = root / "index.html"
    if not index.exists():
        return None
    return RunPlan(
        ecosystem="static",
        kind="web",
        run=Step(
            "Serve static files",
            [sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
        ),
        score=25,
        entry="index.html",
        default_port=8000,
    )


def _docker_plan(root: Path, app_id: str) -> RunPlan | None:
    dockerfile = root / "Dockerfile"
    if not dockerfile.exists() or not which("docker"):
        return None
    text = _read(dockerfile)
    expose = re.findall(r"^\s*EXPOSE\s+(\d+)", text, re.M)
    container_port = int(expose[0]) if expose else 8080
    image = f"gitrun-{app_id.lower()}"
    return RunPlan(
        ecosystem="docker",
        kind="web",
        install=[Step("Build Docker image", ["docker", "build", "-t", image, "."])],
        run=Step(
            "Run Docker container",
            [
                "docker",
                "run",
                "--rm",
                "--name",
                "{container_name}",
                "-p",
                f"127.0.0.1:{{port}}:{container_port}",
                "--env-file",
                "{env_file}",
                image,
            ],
        ),
        notes=[f"Container port {container_port} mapped to the local port."],
        score=100,
        default_port=container_port,
    )


DETECTORS = (_python_plan, _node_plan, _rust_plan, _go_plan, _java_plan, _ruby_plan, _php_plan, _dotnet_plan, _static_plan)


def analyze(
    root: Path,
    app_id: str = "app",
    prefer_docker: bool = False,
    fallback_name: str | None = None,
) -> Project:
    root = Path(root).resolve()
    if not root.is_dir():
        raise ToolError(f"Source directory does not exist: {root}")
    if prefer_docker:
        if not (root / "Dockerfile").exists():
            raise ToolError("--docker was requested, but this repository has no Dockerfile at its root.")
        if not which("docker"):
            raise ToolError(
                "Docker is not installed (or not on PATH). Install Docker Desktop, or run without --docker."
            )

    readme_paths = _find_readmes(root)
    readme_text = "\n\n".join(f"# {path.name}\n{_read(path)}" for path in readme_paths)

    pyproject = _load_toml(root / "pyproject.toml") if (root / "pyproject.toml").exists() else {}
    package_json = _load_json(root / "package.json") if (root / "package.json").exists() else {}
    cargo = _load_toml(root / "Cargo.toml") if (root / "Cargo.toml").exists() else {}
    go_mod = _read(root / "go.mod", 100_000)
    name = _project_name(root, pyproject, package_json, cargo, go_mod, fallback_name)

    plans: list[RunPlan] = []
    seen: set[tuple[str, str]] = set()
    for candidate in _candidate_roots(root):
        depth = len(candidate.relative_to(root).parts)
        for detector in DETECTORS:
            plan = detector(candidate)
            if plan is None:
                continue
            relative = candidate.relative_to(root)
            inner = plan.workdir if plan.workdir not in {"", "."} else ""
            plan.workdir = (relative / inner).as_posix() if inner else (relative.as_posix() or ".")
            plan.score += max(0, 12 - depth * 5)
            key = (plan.workdir, plan.ecosystem)
            if key in seen:
                continue
            seen.add(key)
            plans.append(plan)

    docker_plan = _docker_plan(root, app_id)
    if docker_plan is None and prefer_docker and (root / "Dockerfile").exists() and not which("docker"):
        raise ToolError(
            "This repository has a Dockerfile, but Docker is not installed (or not on PATH). "
            "Install Docker Desktop, or run without --docker."
        )
    if docker_plan is not None:
        if prefer_docker:
            plans.insert(0, docker_plan)
        else:
            for plan in plans:
                plan.notes.append("A Dockerfile is present; rerun with --docker to build and run the container instead.")

    if not plans:
        raise ToolError(
            "I could not find a supported app in this repository. Looked for Python, Node, "
            "Rust, Go, Java, Ruby, PHP, .NET, and static sites. If the project ships a "
            "Dockerfile, try --docker."
        )

    plans.sort(key=lambda plan: plan.score, reverse=True)
    primary = plans[0]
    if prefer_docker and docker_plan is not None:
        primary = docker_plan
    alternatives = [plan for plan in plans if plan is not primary][:4]

    return Project(
        name=name,
        root=root,
        plan=primary,
        alternatives=alternatives,
        readme_paths=readme_paths,
        readme_text=readme_text,
    )

