"""Find the keys an app expects, explain them, and point at where to get them."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from gitrun.detect import SKIP_DIRS
from gitrun.util import walk_files

ENV_EXAMPLE_RE = re.compile(
    r"^(?:\.env\.(?:example|sample|template|dist|defaults)|env\.example|example\.env)$",
    re.I,
)
NON_APP_DIRS = {"test", "tests", "testing", "spec", "specs", "docs", "doc", "examples", "example", "benchmarks", "benchmark"}
ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
PLACEHOLDER_RE = re.compile(
    r"^(?:|your[-_ ].*|xxx+|x{3,}|<[^>]*>|\$\{[^}]*\}|changeme|change[-_ ]me|todo|insert.*|"
    r"replace.*|none|null|false|0|sk-xxx.*|\.\.\.)$",
    re.I,
)
SECRET_NAME_RE = re.compile(
    r"(?:API_?KEY|(?:^|_)KEY$|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|ACCESS_KEY|PRIVATE_KEY|"
    r"CLIENT_ID|CLIENT_SECRET|WEBHOOK|CONNECTION_STRING|DATABASE_URL|DB_URL|_URI$|_DSN$)",
    re.I,
)
NON_SECRET_NAMES = {
    "PORT",
    "HOST",
    "HOSTNAME",
    "DEBUG",
    "NODE_ENV",
    "ENVIRONMENT",
    "ENV",
    "LOG_LEVEL",
    "LANG",
    "TZ",
    "CI",
    "VERBOSE",
    "BASE_URL",
    "APP_URL",
    "SITE_URL",
    "PUBLIC_URL",
    "REDIRECT_URI",
    "CALLBACK_URL",
    "ALLOWED_ORIGINS",
    "CORS_ORIGINS",
    "WORKERS",
    "THREADS",
    "TIMEOUT",
    "MAX_TOKENS",
    "TEMPERATURE",
}
CODE_EXTENSIONS = {
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".go",
    ".rs",
    ".rb",
    ".php",
    ".cs",
    ".java",
    ".kt",
    ".swift",
    ".env",
    ".yml",
    ".yaml",
    ".toml",
    ".json",
    ".sh",
}

CODE_PATTERNS = [
    re.compile(r"""os\.getenv\(\s*['"]([A-Z][A-Z0-9_]{1,64})['"]"""),
    re.compile(r"""os\.environ\.get\(\s*['"]([A-Z][A-Z0-9_]{1,64})['"]"""),
    re.compile(r"""os\.environ\[\s*['"]([A-Z][A-Z0-9_]{1,64})['"]"""),
    re.compile(r"""process\.env\.([A-Z][A-Z0-9_]{1,64})\b"""),
    re.compile(r"""process\.env\[\s*['"]([A-Z][A-Z0-9_]{1,64})['"]"""),
    re.compile(r"""env::var\(\s*"([A-Z][A-Z0-9_]{1,64})\""""),
    re.compile(r"""os\.Getenv\(\s*"([A-Z][A-Z0-9_]{1,64})\""""),
    re.compile(r"""System\.getenv\(\s*"([A-Z][A-Z0-9_]{1,64})\""""),
    re.compile(r"""Environment\.GetEnvironmentVariable\(\s*"([A-Z][A-Z0-9_]{1,64})\""""),
    re.compile(r"""ENV\[\s*['"]([A-Z][A-Z0-9_]{1,64})['"]"""),
    re.compile(r"""getenv\(\s*['"]([A-Z][A-Z0-9_]{1,64})['"]"""),
]
README_TOKEN_RE = re.compile(r"`([A-Z][A-Z0-9_]{2,64})`")
README_BARE_RE = re.compile(
    r"\b([A-Z][A-Z0-9_]*(?:API_?KEY|TOKEN|SECRET|PASSWORD|ACCESS_KEY|CLIENT_ID|CLIENT_SECRET|"
    r"DATABASE_URL|CONNECTION_STRING))\b"
)
URL_RE = re.compile(r"https?://[^\s<>)\]}\"'`]+")
BADGE_HOSTS = (
    "img.shields.io",
    "badge.fury.io",
    "codecov.io",
    "travis-ci",
    "github.com/workflows",
    "badgen.net",
    "visitor-badge",
    "opencollective.com",
)
TOKEN_LIKE_RE = re.compile(
    r"\b(?:sk|pk|ghp|gho|xox[baprs])[-_][A-Za-z0-9_-]{16,}\b|\b[0-9a-f]{32,}\b",
    re.I,
)

# name pattern, human label, where to get it, short hint
KNOWN_KEYS: list[tuple[str, str, str, str]] = [
    (r"^OPENAI_API_KEY$", "OpenAI API key", "https://platform.openai.com/api-keys", "Create a secret key in the OpenAI dashboard."),
    (r"^(ANTHROPIC_API_KEY|CLAUDE_API_KEY)$", "Anthropic (Claude) API key", "https://console.anthropic.com/settings/keys", "Create an API key in the Anthropic console."),
    (r"^(GOOGLE_API_KEY|GEMINI_API_KEY|GOOGLE_GENAI_API_KEY)$", "Google AI (Gemini) API key", "https://aistudio.google.com/app/apikey", "Create an API key in Google AI Studio."),
    (r"^(GITHUB_TOKEN|GH_TOKEN)$", "GitHub token", "https://github.com/settings/tokens", "Create a personal access token with the scopes the README asks for."),
    (r"^(HUGGINGFACE_HUB_TOKEN|HF_TOKEN|HUGGING_FACE_HUB_TOKEN)$", "Hugging Face access token", "https://huggingface.co/settings/tokens", "Create a read token in your Hugging Face settings."),
    (r"^REPLICATE_API_TOKEN$", "Replicate API token", "https://replicate.com/account/api-tokens", "Create an API token on Replicate."),
    (r"^(STRIPE_SECRET_KEY|STRIPE_API_KEY)$", "Stripe secret key", "https://dashboard.stripe.com/apikeys", "Copy the secret key from the Stripe dashboard."),
    (r"^STRIPE_PUBLISHABLE_KEY$", "Stripe publishable key", "https://dashboard.stripe.com/apikeys", "Copy the publishable key from the Stripe dashboard."),
    (r"^SUPABASE_URL$", "Supabase project URL", "https://supabase.com/dashboard/project/_/settings/api", "Find the project URL in Supabase project settings."),
    (r"^SUPABASE_(ANON|SERVICE_ROLE)_KEY$", "Supabase API key", "https://supabase.com/dashboard/project/_/settings/api", "Find the anon/service-role key in Supabase project settings."),
    (r"^(MONGODB_URI|MONGO_URI|MONGODB_URL)$", "MongoDB connection string", "https://www.mongodb.com/cloud/atlas", "Use your MongoDB Atlas or local connection string."),
    (r"^(REDIS_URL|REDIS_URI)$", "Redis connection string", "https://redis.io/docs/latest/operate/oss_and_stack/install/install-redis/", "Point this at a running Redis instance."),
    (r"^(DATABASE_URL|DB_URL)$", "Database connection string", "https://www.postgresql.org/docs/current/libpq-connect.html#LIBPQ-CONNSTRING", "Use the connection string from your database provider."),
    (r"^(MAPBOX_ACCESS_TOKEN|MAPBOX_TOKEN|MAPBOX_API_KEY)$", "Mapbox access token", "https://account.mapbox.com/access-tokens/", "Create a default public token on Mapbox."),
    (r"^(ELEVENLABS_API_KEY)$", "ElevenLabs API key", "https://elevenlabs.io/app/settings/api-keys", "Create an API key in ElevenLabs settings."),
    (r"^GROQ_API_KEY$", "Groq API key", "https://console.groq.com/keys", "Create an API key in the Groq console."),
    (r"^(MISTRAL_API_KEY)$", "Mistral API key", "https://console.mistral.ai/api-keys/", "Create an API key in the Mistral console."),
    (r"^(COHERE_API_KEY)$", "Cohere API key", "https://dashboard.cohere.com/api-keys", "Create an API key in the Cohere dashboard."),
    (r"^(TOGETHER_API_KEY)$", "Together AI API key", "https://api.together.xyz/settings/api-keys", "Create an API key in Together AI settings."),
    (r"^(FIREWORKS_API_KEY)$", "Fireworks AI API key", "https://fireworks.ai/account/api-keys", "Create an API key in Fireworks settings."),
    (r"^(OPENROUTER_API_KEY)$", "OpenRouter API key", "https://openrouter.ai/keys", "Create a key on OpenRouter."),
    (r"^(PERPLEXITY_API_KEY)$", "Perplexity API key", "https://www.perplexity.ai/settings/api", "Create an API key in Perplexity settings."),
    (r"^(DEEPSEEK_API_KEY)$", "DeepSeek API key", "https://platform.deepseek.com/api_keys", "Create an API key on the DeepSeek platform."),
    (r"^(XAI_API_KEY|GROK_API_KEY)$", "xAI (Grok) API key", "https://console.x.ai/", "Create an API key in the xAI console."),
    (r"^(PINECONE_API_KEY)$", "Pinecone API key", "https://app.pinecone.io/organizations/-/keys", "Create an API key in the Pinecone console."),
    (r"^(AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY)$", "AWS credentials", "https://console.aws.amazon.com/iam/home#/security_credentials", "Create an IAM access key with the permissions the README asks for."),
    (r"^(AZURE_OPENAI_API_KEY|AZURE_OPENAI_ENDPOINT)$", "Azure OpenAI credentials", "https://portal.azure.com/", "Copy the key and endpoint from your Azure OpenAI resource."),
    (r"^(DISCORD_(?:BOT_)?TOKEN)$", "Discord bot token", "https://discord.com/developers/applications", "Create a bot in the Discord developer portal and copy its token."),
    (r"^(SLACK_(?:BOT_)?TOKEN|SLACK_APP_TOKEN)$", "Slack token", "https://api.slack.com/apps", "Install the app to your workspace and copy the bot/user token."),
    (r"^TELEGRAM_BOT_TOKEN$", "Telegram bot token", "https://t.me/BotFather", "Talk to BotFather on Telegram to create a bot and get its token."),
    (r"^(TWILIO_ACCOUNT_SID|TWILIO_AUTH_TOKEN)$", "Twilio credentials", "https://console.twilio.com/", "Copy the Account SID and Auth Token from the Twilio console."),
    (r"^(SENDGRID_API_KEY)$", "SendGrid API key", "https://app.sendgrid.com/settings/api_keys", "Create an API key in SendGrid settings."),
    (r"^(TAVILY_API_KEY)$", "Tavily API key", "https://app.tavily.com/home", "Create an API key on Tavily."),
    (r"^(SERPAPI_API_KEY|SERPER_API_KEY|BRAVE_API_KEY)$", "Search API key", "https://serper.dev/api-key", "Create a search API key with the provider named in the README."),
    (r"^(NEWS_API_KEY|NEWSAPI_KEY)$", "News API key", "https://newsapi.org/register", "Register for a free key on NewsAPI."),
    (r"^OPENWEATHER_API_KEY$", "OpenWeather API key", "https://home.openweathermap.org/api_keys", "Create an API key on OpenWeather."),
    (r"^GOOGLE_MAPS_API_KEY$", "Google Maps API key", "https://console.cloud.google.com/google/maps-apis/credentials", "Create an API key in Google Cloud with Maps APIs enabled."),
    (r"^(CLOUDINARY_URL|CLOUDINARY_API_KEY)$", "Cloudinary credentials", "https://console.cloudinary.com/settings/api-keys", "Copy the API environment variable from the Cloudinary console."),
    (r"^(FIREBASE_[A-Z0-9_]+)$", "Firebase configuration", "https://console.firebase.google.com/", "Copy the web app config from Firebase project settings."),
    (r"^(SMTP_[A-Z0-9_]+|EMAIL_[A-Z0-9_]+)$", "Email/SMTP credentials", "https://www.google.com/search?q=app+password", "Use your mail provider's SMTP host, user, and app password."),
    (r"^(SECRET_KEY|FLASK_SECRET_KEY|DJANGO_SECRET_KEY)$", "Application secret key", "https://randomkeygen.com/", "Generate a long random string; it signs sessions and tokens."),
]
_KNOWN_COMPILED = [(re.compile(pattern, re.I), label, url, hint) for pattern, label, url, hint in KNOWN_KEYS]


@dataclass
class KeySpec:
    name: str
    description: str = ""
    source_url: str | None = None
    required: bool = False
    kind: str = "value"
    origin: str = "readme"
    placeholder: str | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "source_url": self.source_url,
            "required": self.required,
            "kind": self.kind,
            "origin": self.origin,
        }


def is_secret_like(name: str) -> bool:
    if _is_noise_config(name):
        return False
    return bool(SECRET_NAME_RE.search(name.upper()))


def _is_noise_config(name: str) -> bool:
    upper = name.upper()
    if upper in NON_SECRET_NAMES:
        return True
    return bool(re.search(r"(?:^|_)(?:PORT|HOST|HOSTNAME|DIR|PATH|FILE|LEVEL|MODE|REGION|BUCKET|WORKERS)$", upper))


def _classify(name: str) -> str:
    upper = name.upper()
    if re.search(r"(URL|URI|DSN|CONNECTION_STRING)$", upper):
        return "url"
    if upper.endswith("_ID"):
        return "id"
    if re.search(r"(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)", upper):
        return "secret"
    return "value"


def _clean_markdown(text: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"(?<!\w)[*_]([^*_]+)[*_](?!\w)", r"\1", text)
    text = text.replace("|", " ")
    text = re.sub(r"^[\s>*#+\-]+", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip(" :;,-")


def _mask_tokens(text: str) -> str:
    return TOKEN_LIKE_RE.sub(lambda match: match.group(0)[:6] + "…", text)


def _urls_in(text: str) -> list[str]:
    urls = []
    for url in URL_RE.findall(text):
        url = url.rstrip(".,;:")
        if any(badge in url for badge in BADGE_HOSTS):
            continue
        if re.search(r"github\.com/[^/]+/[^/]+/(?:blob|tree|issues|pull|actions)", url):
            continue
        urls.append(url)
    return urls


def _known(name: str) -> tuple[str, str, str] | None:
    for pattern, label, url, hint in _KNOWN_COMPILED:
        if pattern.match(name):
            return label, url, hint
    return None


def _read(path: Path, limit: int = 1_500_000) -> str:
    try:
        if path.stat().st_size > limit:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _iter_env_examples(root: Path):
    count = 0
    for path in walk_files(root, SKIP_DIRS, max_files=6000):
        if not ENV_EXAMPLE_RE.match(path.name):
            continue
        parts = path.relative_to(root).parts
        if len(parts) > 3 or any(part in NON_APP_DIRS for part in parts[:-1]):
            continue
        yield path
        count += 1
        if count >= 10:
            return


def _iter_code_files(root: Path):
    count = 0
    for path in walk_files(root, SKIP_DIRS, max_files=5000):
        if path.suffix.lower() not in CODE_EXTENSIONS:
            continue
        parts = path.relative_to(root).parts
        if any(part in NON_APP_DIRS for part in parts[:-1]):
            continue
        try:
            if path.stat().st_size > 600_000:
                continue
        except OSError:
            continue
        yield path
        count += 1
        if count >= 800:
            return


def _parse_env_examples(root: Path) -> dict[str, dict]:
    specs: dict[str, dict] = {}
    for path in _iter_env_examples(root):
        pending: list[str] = []
        for line in _read(path).splitlines():
            stripped = line.strip()
            if not stripped:
                pending = []
                continue
            if stripped.startswith("#"):
                comment = stripped.lstrip("#").strip()
                if comment:
                    pending.append(comment)
                continue
            match = ENV_LINE_RE.match(stripped)
            if not match:
                pending = []
                continue
            name, raw_value = match.groups()
            if name in specs:
                pending = []
                continue
            value = raw_value.strip().strip("'\"")
            comment = " ".join(pending).strip()
            pending = []
            optional_comment = bool(re.search(r"\boptional\b", comment, re.I))
            safe_default = bool(
                re.match(
                    r"^(?:(?:https?|postgres(?:ql)?|redis|mongodb(?:\+srv)?|mysql|amqp)://"
                    r"(?:localhost|127\.0\.0\.1)(?::\d+)?(?:/\S*)?|true|false|"
                    r"development|production|staging|debug|info|warning|error|0|1|\d+)$",
                    value,
                    re.I,
                )
            )
            placeholder = bool(PLACEHOLDER_RE.match(value))
            required = not optional_comment and not safe_default
            specs[name] = {
                "comment": comment,
                "value": value,
                "required": required,
                "optional": optional_comment,
                "placeholder": placeholder,
                "file": path.name,
            }
    return specs


def _scan_code(root: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in _iter_code_files(root):
        if ENV_EXAMPLE_RE.match(path.name):
            continue
        text = _read(path)
        if not text:
            continue
        for pattern in CODE_PATTERNS:
            for name in pattern.findall(text):
                if is_secret_like(name):
                    counts[name] = counts.get(name, 0) + 1
    return counts


def _readme_mentions(readme_text: str) -> set[str]:
    names = set(README_TOKEN_RE.findall(readme_text)) | set(README_BARE_RE.findall(readme_text))
    return {name for name in names if is_secret_like(name)}


def _snippets(name: str, lines: list[str], limit: int = 2) -> list[str]:
    snippets: list[str] = []
    for raw in lines:
        if name not in raw:
            continue
        cleaned = _clean_markdown(raw)
        if not cleaned:
            continue
        cleaned = re.sub(rf"^{re.escape(name)}\s*(?:[:=\-–—]\s*)?", "", cleaned, flags=re.I).strip()
        if not cleaned:
            continue
        if cleaned in snippets:
            continue
        snippets.append(_mask_tokens(cleaned))
        if len(snippets) >= limit:
            break
    return snippets


def discover_keys(root: Path, readme_paths: list[Path], readme_text: str = "") -> list[KeySpec]:
    root = Path(root)
    env_specs = _parse_env_examples(root)
    code_counts = _scan_code(root)

    corpus_lines: list[str] = []
    for path in readme_paths:
        corpus_lines.extend(_read(path).splitlines())
    if readme_text:
        corpus_lines.extend(readme_text.splitlines())

    primary_readmes = [path for path in readme_paths if path.parent == root and path.stem.lower().startswith("readme")]
    if not primary_readmes and readme_paths:
        primary_readmes = [readme_paths[0]]
    primary_text = "\n".join(_read(path) for path in primary_readmes)
    mentions = _readme_mentions(primary_text) if primary_text else set()

    ordered: list[str] = []
    for name in env_specs:
        ordered.append(name)
    for name in sorted(code_counts, key=lambda item: (-code_counts[item], item)):
        if name not in ordered:
            ordered.append(name)
    for name in sorted(mentions):
        if name not in ordered:
            ordered.append(name)

    specs: list[KeySpec] = []
    for name in ordered:
        env = env_specs.get(name)
        from_code = name in code_counts
        from_readme = name in mentions
        if env is not None and _is_noise_config(name):
            continue
        if env is None and not (from_code or from_readme):
            continue

        required = bool(env and env.get("required"))
        if env and env.get("optional"):
            required = False
        if env is None and from_code and from_readme:
            required = True

        parts: list[str] = []
        source_url: str | None = None
        snippets = _snippets(name, corpus_lines)
        has_app_text = bool((env and env.get("comment")) or snippets)
        known = _known(name)
        if known:
            _label, url, hint = known
            source_url = url
            if not has_app_text:
                parts.append(hint)

        if env and env.get("comment"):
            parts.append(_mask_tokens(_clean_markdown(env["comment"])))

        for snippet in snippets:
            if snippet and snippet not in parts:
                parts.append(snippet)
            if source_url is None:
                urls = _urls_in(snippet)
                if urls:
                    source_url = urls[0]

        if source_url is None:
            for snippet in snippets:
                urls = _urls_in(snippet)
                if urls:
                    source_url = urls[0]
                    break

        if not parts:
            parts.append(f"Set {name} before starting the app.")

        sentences: list[str] = []
        seen_text = ""
        for part in parts:
            part = part.strip()
            if not part:
                continue
            if part[-1] not in ".!?":
                part += "."
            normalized = re.sub(r"\W+", " ", part.lower()).strip()
            if normalized and normalized in seen_text:
                continue
            sentences.append(part)
            seen_text = f"{seen_text} {normalized}".strip()
        description = " ".join(sentences)
        if len(description) > 400:
            description = description[:397].rstrip() + "…"

        origin = "env-example" if env else ("code" if from_code else "readme")
        specs.append(
            KeySpec(
                name=name,
                description=description,
                source_url=source_url,
                required=required,
                kind=_classify(name),
                origin=origin,
                placeholder=(env or {}).get("value") if env and env.get("placeholder") else None,
            )
        )

    specs.sort(key=lambda spec: (not spec.required, ordered.index(spec.name)))
    return specs[:25]


def env_template(specs: list[KeySpec]) -> str:
    lines = ["# Copy to .env and fill in the values gitrun asked for.", ""]
    for spec in specs:
        if spec.description:
            lines.append(f"# {spec.description}")
        if spec.source_url and spec.source_url not in spec.description:
            lines.append(f"# Get it at: {spec.source_url}")
        lines.append(f"{spec.name}=")
        lines.append("")
    return "\n".join(lines)
