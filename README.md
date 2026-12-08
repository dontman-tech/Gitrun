# gitrun

Paste a GitHub repository, a zip file, or a folder. gitrun downloads it, works out how to
build and start it, asks for the API keys the README talks about, and runs it.

No manual unzipping. No remembering whether it was `npm run dev`, `flask run`, or
`cargo run`. No hunting through the README for where to get an API key.

```
$ gitrun run https://github.com/owner/some-app

some-app  (owner/some-app)
  python · web app · 2 key(s) detected
  entry: app.py

  Plan
   1. Create virtual environment
   2. Install requirements.txt
   3. Run Python entry point
      $ python app.py

  Keys the app may ask for
  OPENAI_API_KEY  [required]
    Used for chat completions. Create a secret key in the OpenAI dashboard.
    Get it: https://platform.openai.com/api-keys
  DATABASE_URL  [optional]
    Use the connection string from your database provider.

  Paste value (hidden; Enter to skip): ********

$ python -m venv .gitrun-venv
$ pip install -r requirements.txt
$ python app.py

  App is running at http://127.0.0.1:52341
  Ctrl+C stops it.
```

## Install

gitrun is a normal Python package with no runtime dependencies on Python 3.11+.
On Python 3.10 it installs `tomli` to read `pyproject.toml`.

```bash
git clone https://github.com/dontman-tech/Gitrun gitrun
cd gitrun
pip install .
```

Or run it straight from a checkout:

```bash
python -m gitrun --help
```

If `pip` warns that the `gitrun` script is not on `PATH`, either add the printed
directory (usually `~/.local/bin`) to `PATH`, use `python -m gitrun`, or install with
`pipx install .`.

Check what is available on the machine:

```bash
gitrun doctor
```

## Two ways to use it

### Command line

```bash
gitrun run https://github.com/owner/repo
```

Other inputs work the same way:

```bash
gitrun run owner/repo                      # GitHub shorthand
gitrun run ~/Downloads/project.zip         # a zip (or .tar.gz) you already downloaded
gitrun run ~/code/project                  # a local folder
gitrun run https://github.com/owner/repo/tree/dev/apps/web   # branch + subfolder
```

Useful flags:

| Flag | What it does |
| --- | --- |
| `--ref main` | Use a branch, tag, or commit |
| `--subdir apps/web` | Run a folder inside the repository |
| `--env KEY=VALUE` | Supply a key without being prompted |
| `--env-file .env` | Read keys from a dotenv file |
| `--no-install` | Skip dependency installation |
| `--reinstall` | Recreate the virtualenv / `node_modules` |
| `--refresh` | Re-download the source even if cached |
| `--detach` | Leave the app running in the background |
| `--open` | Open the app URL in a browser |
| `--docker` | Build and run the repository's Dockerfile |
| `-y`, `--yes` | Never prompt |

### Local web interface

```bash
gitrun serve
# gitrun web UI: http://127.0.0.1:8765
```

Paste a URL, see the detected plan, fill in the key fields, and watch the live output.
The interface is served by Python's standard library, so there is nothing else to install.
Apps started from the web UI run inside the UI process, so stopping the UI stops them.
Use `gitrun run --detach` when you want an app to outlive the terminal.

`gitrun serve --host 0.0.0.0` is allowed for containers, but the UI has no login. Keep it
on `127.0.0.1` on a normal machine.

## What it understands

| Stack | What it looks for |
| --- | --- |
| Python | `pyproject.toml`, `requirements.txt`, `setup.py`, `Pipfile`. Runs console scripts, Flask (including apps that only define `app = Flask(...)`), FastAPI/uvicorn, Django, Streamlit, Gradio, plain scripts, packages with `__main__.py`. |
| Node | `package.json` scripts (`dev`, `start`, `serve`, `preview`), npm/pnpm/yarn/bun lockfiles, Next, Vite, Astro, SvelteKit, CRA. |
| Rust | `Cargo.toml` (including simple workspaces) |
| Go | `go.mod`, finds the `main` package |
| Java | Maven and Gradle, including Spring Boot |
| Ruby | `Gemfile`, Rails, plain Ruby entry points |
| PHP | `composer.json`, Laravel, `php -S` |
| .NET | `*.csproj` |
| Static | `index.html` served over a local HTTP server |
| Docker | Optional `--docker` mode for repositories that ship a `Dockerfile` |

If the root has no manifest, gitrun looks up to two folders deep, which covers most
monorepos such as `apps/web` or `backend/`.

## How keys are found

gitrun reads, in order of confidence:

1. `.env.example`, `.env.sample`, `.env.template`, `.env.dist`
2. Environment-variable reads in the code (`os.getenv`, `process.env`, `env::var`,
   `os.Getenv`, `System.getenv`, …)
3. Variables mentioned in the repository's main README

For each key it builds a description from the comment above the variable, the README
table row or sentence, and a built-in catalogue of common providers (OpenAI, Anthropic,
Google/Gemini, GitHub, Hugging Face, Stripe, Supabase, Mapbox, Discord, Slack, AWS,
Azure, databases, and more). When it recognises a provider it prints the signup page.

Values are saved to a private per-app env file:

```
~/.gitrun/apps/<app-id>/.gitrun/env      (mode 600)
~/.gitrun/apps/<app-id>/.gitrun/docker.env  (plain KEY=VALUE for --docker)
```

The app receives only those values plus a cleaned copy of your environment. gitrun
removes `GITHUB_TOKEN`, `GH_TOKEN`, `OPENHANDS_API_KEY`, and other `OH_GIT_*`
credentials before starting any downloaded code, so a random repository cannot read the
token you use for private clones.

Update keys later with:

```bash
gitrun env <app-id>
```

## Managing apps

```bash
gitrun list                 # cached apps and their status
gitrun logs <app-id> -f     # follow the latest log
gitrun stop <app-id>        # or: gitrun stop all
gitrun remove <app-id>      # delete the checkout and its environment
gitrun inspect <source>     # show the plan and keys without running
gitrun inspect <source> --json --output .env.example
```

Apps are cached under `~/.gitrun/apps`. Set `GITRUN_HOME` to use a different location.
The first run downloads and installs; later runs reuse the checkout and environment.
Use `--refresh` after the repository changes.

For a private repository, export a GitHub token before running:

```bash
export GITHUB_TOKEN=ghp_...
gitrun run https://github.com/your-org/private-app
```

The token is used only for the download and is removed from the environment passed to
the app.

## Security

gitrun executes code downloaded from the internet with your user permissions. There is
no sandbox. Only run repositories you trust, and read the plan it prints before saying
yes. The `--docker` mode gives you a container boundary, but it still builds and runs
whatever the Dockerfile says.

gitrun does not send your keys anywhere. They are written to the local env file and
passed to the child process.

## Development

```bash
pip install -e . pytest
python -m pytest
```

Layout:

```
gitrun/
  github.py    resolve GitHub URLs, download, extract, local zip/folder
  detect.py    ecosystem detection and run plans
  secrets.py   key discovery, descriptions, provider links
  runner.py    install/build/run, log streaming, URL detection, stop
  store.py     ~/.gitrun layout, metadata, private env files
  cli.py       command line interface
  web.py       local web UI and JSON API
  util.py      subprocess, archive, network, and environment helpers
```

## Limitations

- Detection is best-effort. Unusual projects may need `--subdir`, `--ref`, or a manual
  command after `gitrun inspect`.
- System-level dependencies (a database, Redis, a C compiler) are not installed for you.
- Some apps ignore `PORT` and choose their own port. gitrun reads the URL from their
  output; if they print nothing, it falls back to the assigned port after a few seconds.
- Windows is supported, but most testing happens on Linux.
