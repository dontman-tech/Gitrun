import pytest


@pytest.fixture(autouse=True)
def gitrun_home(tmp_path, monkeypatch):
    home = tmp_path / "gitrun-home"
    home.mkdir()
    monkeypatch.setenv("GITRUN_HOME", str(home))
    return home
