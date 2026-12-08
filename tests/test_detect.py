import pytest

from gitrun.detect import analyze
from gitrun.util import ToolError


def test_python_console_script(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        """
[project]
name = "coolapp"
version = "0.1.0"
dependencies = ["click"]

[project.scripts]
coolapp = "coolapp.cli:main"
""".strip()
    )
    package = tmp_path / "coolapp"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "cli.py").write_text("def main():\n    pass\n")

    project = analyze(tmp_path)
    assert project.plan.ecosystem == "python"
    assert "console script" in project.plan.run.label
    assert project.plan.entry == "coolapp"


def test_python_flask_app(tmp_path):
    (tmp_path / "requirements.txt").write_text("flask\n")
    (tmp_path / "app.py").write_text(
        "from flask import Flask\napp = Flask(__name__)\n\n"
        "if __name__ == '__main__':\n    app.run()\n"
    )
    project = analyze(tmp_path)
    assert project.plan.kind == "web"
    assert project.plan.entry == "app.py"
    assert project.plan.run.argv[-1] == "app.py"


def test_flask_app_without_main_uses_flask_runner(tmp_path):
    (tmp_path / "requirements.txt").write_text("flask\n")
    (tmp_path / "app.py").write_text("from flask import Flask\napp = Flask(__name__)\n")
    project = analyze(tmp_path)
    assert project.plan.kind == "web"
    assert project.plan.run.argv[:4] == ["{venv_python}", "-m", "flask", "--app"]
    assert "app" in project.plan.run.argv


def test_test_only_flask_code_is_not_an_app(tmp_path):
    (tmp_path / "requirements.txt").write_text("flask\n")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_app.py").write_text("from flask import Flask\napp = Flask(__name__)\n")
    with pytest.raises(ToolError):
        analyze(tmp_path)


def test_python_streamlit_app(tmp_path):
    (tmp_path / "requirements.txt").write_text("streamlit\n")
    (tmp_path / "dashboard.py").write_text("import streamlit as st\nst.write('hi')\n")
    project = analyze(tmp_path)
    assert project.plan.kind == "web"
    assert "streamlit" in project.plan.run.argv


def test_node_vite_app(tmp_path):
    (tmp_path / "package.json").write_text(
        '{"name":"web","scripts":{"dev":"vite"},"devDependencies":{"vite":"^5.0.0"}}'
    )
    project = analyze(tmp_path)
    assert project.plan.ecosystem == "node"
    assert project.plan.kind == "web"
    command = project.plan.run.display_command()
    assert "--port <port>" in command


def test_node_uses_pnpm_when_available(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"name":"web","scripts":{"dev":"vite"}}')
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: 9\n")
    monkeypatch.setattr("gitrun.detect.which", lambda name: f"/usr/bin/{name}" if name == "pnpm" else None)
    project = analyze(tmp_path)
    assert project.plan.package_manager == "pnpm"
    assert project.plan.install[0].argv[0] == "pnpm"


def test_rust_binary(tmp_path):
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "0.1.0"\n')
    src = tmp_path / "src"
    src.mkdir()
    (src / "main.rs").write_text("fn main() { println!(\"hi\"); }\n")
    project = analyze(tmp_path)
    assert project.plan.ecosystem == "rust"
    assert project.plan.run.argv[:2] == ["cargo", "run"]


def test_go_binary(tmp_path):
    (tmp_path / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n")
    (tmp_path / "main.go").write_text("package main\n\nfunc main() {}\n")
    project = analyze(tmp_path)
    assert project.plan.ecosystem == "go"
    assert project.plan.run.argv == ["go", "run", "."]


def test_nested_go_main_keeps_repo_root_as_workdir(tmp_path):
    (tmp_path / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n")
    cmd = tmp_path / "cmd" / "server"
    cmd.mkdir(parents=True)
    (cmd / "main.go").write_text("package main\n\nfunc main() {}\n")
    project = analyze(tmp_path)
    assert project.plan.workdir == "."
    assert project.plan.run.argv == ["go", "run", "./cmd/server"]


def test_docker_request_without_dockerfile_fails(tmp_path):
    (tmp_path / "app.py").write_text("print('hi')\n")
    with pytest.raises(ToolError, match="Dockerfile"):
        analyze(tmp_path, prefer_docker=True)


def test_dockerfile_plan(tmp_path, monkeypatch):
    (tmp_path / "Dockerfile").write_text("FROM scratch\nEXPOSE 8080\n")
    monkeypatch.setattr("gitrun.detect.which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    project = analyze(tmp_path, app_id="demo", prefer_docker=True)
    assert project.plan.ecosystem == "docker"
    assert project.plan.workdir == "."
    assert project.plan.run.argv[:2] == ["docker", "run"]


def test_static_site(tmp_path):
    (tmp_path / "index.html").write_text("<h1>hi</h1>")
    project = analyze(tmp_path)
    assert project.plan.ecosystem == "static"
    assert project.plan.kind == "web"
    assert "http.server" in project.plan.run.argv


def test_finds_nested_project(tmp_path):
    (tmp_path / "README.md").write_text("# monorepo")
    app = tmp_path / "apps" / "web"
    app.mkdir(parents=True)
    (app / "package.json").write_text('{"name":"web","scripts":{"start":"node server.js"}}')
    (app / "server.js").write_text("console.log('hi')\n")
    project = analyze(tmp_path)
    assert project.plan.workdir == "apps/web"
    assert project.plan.ecosystem == "node"


def test_fallback_name(tmp_path):
    (tmp_path / "app.py").write_text("print('hi')\n")
    project = analyze(tmp_path, fallback_name="my-app")
    assert project.name == "my-app"


def test_unsupported_repository(tmp_path):
    (tmp_path / "README").write_text("just docs")
    with pytest.raises(ToolError):
        analyze(tmp_path)
