from gitrun.detect import analyze
from gitrun.secrets import discover_keys, env_template, is_secret_like


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def keys_for(root):
    project = analyze(root, fallback_name="demo")
    return discover_keys(root, project.readme_paths, project.readme_text)


def test_env_example_comments_and_required(tmp_path):
    write(
        tmp_path,
        ".env.example",
        "# OpenAI key used for chat completions.\n"
        "OPENAI_API_KEY=\n"
        "# Optional database connection.\n"
        "DATABASE_URL=postgres://localhost/demo\n"
        "PORT=8000\n",
    )
    write(tmp_path, "app.py", "import os\nos.getenv('OPENAI_API_KEY')\n")
    keys = keys_for(tmp_path)
    names = [key.name for key in keys]
    assert "PORT" not in names
    assert names[:2] == ["OPENAI_API_KEY", "DATABASE_URL"]

    openai = keys[0]
    assert openai.required is True
    assert openai.source_url == "https://platform.openai.com/api-keys"
    assert "chat" in openai.description

    database = keys[1]
    assert database.required is False
    assert database.kind == "url"


def test_readme_table_description_and_url(tmp_path):
    write(
        tmp_path,
        "README.md",
        "# Demo\n\n"
        "| Variable | Description |\n| --- | --- |\n"
        "| `ANTHROPIC_API_KEY` | Claude key, get one at https://console.anthropic.com/settings/keys |\n",
    )
    write(tmp_path, "main.py", "print('hi')\n")
    keys = keys_for(tmp_path)
    assert [key.name for key in keys] == ["ANTHROPIC_API_KEY"]
    key = keys[0]
    assert "Claude key" in key.description
    assert key.source_url == "https://console.anthropic.com/settings/keys"
    assert key.required is False


def test_plain_env_and_test_files_are_ignored(tmp_path):
    write(tmp_path, ".env", "FOO=bar\n")
    write(tmp_path, "tests/.env", "FOO=bar\n")
    write(tmp_path, "tests/test_app.py", "import os\nos.environ['FOO']\n")
    write(tmp_path, "app.py", "import os\nkey = os.getenv('GROQ_API_KEY')\n")
    keys = keys_for(tmp_path)
    names = [key.name for key in keys]
    assert "FOO" not in names
    assert names == ["GROQ_API_KEY"]
    assert keys[0].source_url == "https://console.groq.com/keys"


def test_docs_only_unknown_key_is_not_suggested(tmp_path):
    write(tmp_path, "README.md", "# App\n\nNothing here.\n")
    write(tmp_path, "docs/config.md", "Example: `MYAPI__CREDENTIALS__USERNAME` is derived.\n")
    write(tmp_path, "main.py", "print('hi')\n")
    assert keys_for(tmp_path) == []


def test_documented_readme_key_is_included(tmp_path):
    write(tmp_path, "README.md", "# Weather\n\nSet `WEATHER_API_KEY` to enable the forecast panel.\n")
    write(tmp_path, "main.py", "print('hi')\n")
    keys = keys_for(tmp_path)
    assert [key.name for key in keys] == ["WEATHER_API_KEY"]
    assert keys[0].required is False


def test_code_only_unknown_key_is_optional(tmp_path):
    write(tmp_path, "app.py", "import os\nos.getenv('ACME_SERVICE_TOKEN')\n")
    keys = keys_for(tmp_path)
    assert [key.name for key in keys] == ["ACME_SERVICE_TOKEN"]
    assert keys[0].required is False
    assert keys[0].origin == "code"


def test_env_template(tmp_path):
    write(tmp_path, "README.md", "Set `OPENAI_API_KEY` from https://platform.openai.com/api-keys\n")
    write(tmp_path, "main.py", "print('hi')\n")
    keys = keys_for(tmp_path)
    template = env_template(keys)
    assert "OPENAI_API_KEY=" in template
    assert "https://platform.openai.com/api-keys" in template


def test_secret_name_classification():
    assert is_secret_like("OPENAI_API_KEY")
    assert is_secret_like("DATABASE_URL")
    assert not is_secret_like("PORT")
    assert not is_secret_like("LOG_LEVEL")
