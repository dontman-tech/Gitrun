import zipfile

import pytest

from gitrun.github import Source, fetch_source, parse_source
from gitrun.util import ToolError, safe_extract_zip


def test_parse_full_url():
    source = parse_source("https://github.com/pallets/flask")
    assert source.kind == "github"
    assert (source.owner, source.repo, source.ref, source.subdir) == ("pallets", "flask", None, None)


def test_parse_git_suffix_and_shorthand():
    assert parse_source("https://github.com/pallets/flask.git").repo == "flask"
    shorthand = parse_source("pallets/flask")
    assert shorthand.owner == "pallets"
    assert shorthand.repo == "flask"


def test_parse_tree_url():
    source = parse_source("https://github.com/owner/repo/tree/dev/apps/web")
    assert source.ref == "dev"
    assert source.subdir == "apps/web"


def test_parse_blob_url_uses_parent_directory():
    source = parse_source("https://github.com/owner/repo/blob/main/src/main.py")
    assert source.ref == "main"
    assert source.subdir == "src"


def test_parse_ssh():
    source = parse_source("git@github.com:owner/repo.git")
    assert (source.owner, source.repo) == ("owner", "repo")


def test_parse_local_directory(tmp_path):
    folder = tmp_path / "app"
    folder.mkdir()
    assert parse_source(str(folder)).kind == "dir"


def test_parse_local_zip(tmp_path):
    archive = tmp_path / "app.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("app.py", "print('hi')")
    assert parse_source(str(archive)).kind == "archive"


def test_rejects_non_github_url():
    with pytest.raises(ToolError):
        parse_source("https://gitlab.com/owner/repo")


def test_zip_slip_is_rejected(tmp_path):
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../evil.txt", "boom")
    dest = tmp_path / "out"
    with pytest.raises(ToolError):
        safe_extract_zip(archive, dest)
    assert not (tmp_path / "evil.txt").exists()


def test_fetch_archive_strips_single_root(tmp_path):
    archive = tmp_path / "repo.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("repo-main/app.py", "print('hi')")
        zf.writestr("repo-main/README.md", "# demo")
    dest = tmp_path / "store"
    root, ref, sha = fetch_source(Source("archive", str(archive)), dest)
    assert (root / "app.py").is_file()
    assert (root / "README.md").is_file()
    assert ref is None and sha is None


def test_fetch_directory_copies_without_vendor_noise(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("print('hi')")
    (src / "node_modules").mkdir()
    (src / "node_modules" / "junk.js").write_text("junk")
    dest = tmp_path / "store"
    root, _ref, _sha = fetch_source(Source("dir", str(src)), dest)
    assert (root / "app.py").is_file()
    assert not (root / "node_modules").exists()
