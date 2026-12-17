"""Runtime configuration, read from the environment (optionally via a .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

# The default embedding model lives next to the code that loads it; a model swap means a
# re-embed, so the two must never drift apart. ``ai`` imports nothing from ``gitbook``.
from ai.embedder import LOCAL_MODEL as LOCAL_EMBEDDING_MODEL

BASE_DIR = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path) -> None:
    """Minimal .env reader — existing environment variables always win."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def canonical_email(email: str | None) -> str | None:
    """Normalise an email so aliases of one mailbox compare equal.

    - lowercased and trimmed;
    - ``+tag`` suffix dropped (alias on virtually every modern provider);
    - for Gmail (``gmail.com``/``googlemail.com``) dots in the local part are removed and
      the domain is unified — Gmail ignores both, so ``e.didar.2001@gmail.com`` and
      ``e.didar2001@gmail.com`` are the same account.
    Used for admin matching, account uniqueness, and link-by-email.
    """
    if not email:
        return None
    email = email.strip().lower()
    if "@" not in email:
        return email
    local, _, domain = email.partition("@")
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local = local.replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_parameters(raw: str) -> tuple[float, ...] | None:
    """Parse an optional comma-separated list of FSRS weights; None keeps defaults."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        return tuple(float(part) for part in raw.split(",") if part.strip())
    except ValueError:
        return None


@dataclass(frozen=True)
class OAuthCreds:
    client_id: str
    client_secret: str

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)


# Providers we know how to talk to; each is enabled only when its env creds are set.
OAUTH_PROVIDERS = ("google", "github", "yandex")


def _load_oauth() -> dict[str, OAuthCreds]:
    out: dict[str, OAuthCreds] = {}
    for name in OAUTH_PROVIDERS:
        creds = OAuthCreds(
            client_id=os.environ.get(f"{name.upper()}_CLIENT_ID", "").strip(),
            client_secret=os.environ.get(f"{name.upper()}_CLIENT_SECRET", "").strip(),
        )
        if creds.configured:
            out[name] = creds
    return out


@dataclass(frozen=True)
class Settings:
    gitlab_url: str
    project: str
    ref: str
    file_path: str
    token: str
    cache_ttl: int
    cache_dir: Path
    request_timeout: float
    database_url: str | None
    fsrs_retention: float
    fsrs_max_interval: int
    fsrs_enable_fuzz: bool
    fsrs_parameters: tuple[float, ...] | None
    cors_origins: list[str]
    # --- auth / multi-user ---
    jwt_secret: str
    jwt_ttl_days: int
    admin_emails: frozenset[str]
    public_backend_url: str        # this API's own public origin (for OAuth redirect_uri)
    frontend_url: str              # where to send the browser back after login
    oauth: dict[str, "OAuthCreds"]
    daily_card_limit: int
    # --- AI pipeline (the rework) ---
    # Which transport answers the pipeline's prompts: 'anthropic' (the Claude API),
    # 'handoff' (written to files, answered by the session driving the run — no key, no
    # quota), or 'openai' (any OpenAI-compatible endpoint: OpenRouter, Groq, a local
    # Ollama). See ai/llm.py and docs/ai.md.
    llm_provider: str
    anthropic_api_key: str
    llm_base_url: str              # 'openai' provider: e.g. https://openrouter.ai/api/v1
    llm_api_key: str               # 'openai' provider; empty for a local server
    llm_models: dict[str, str]     # tier → model name, for the 'openai' provider
    llm_strict_schema: bool        # ask the endpoint to enforce the JSON schema
    llm_handoff_dir: str           # where 'handoff' writes requests and reads answers
    embeddings_provider: str       # 'local' (sentence-transformers on CPU) | 'hash' (tests)
    embeddings_model: str
    # --- the jobs worker (stage 3): runs the pipeline in the background ---
    jobs_worker: bool              # start the worker thread inside the web process
    mobile_dev_redirects: bool     # OAuth may bounce the token to Expo Go's exp:// (dev only)
    job_poll_seconds: float        # idle sleep between looks at the queue
    job_stale_seconds: int         # a 'running' run older than this was orphaned by a crash
    # --- study discipline (docs/REWORK.md § 6.4, docs/spaced-repetition.md) ---
    daily_new_atoms: int           # default daily goal of new atoms (Р48: not a cap)
    learn_ahead_minutes: int       # with nothing due, a card due this soon is shown early
    # --- synthesis cards (docs/REWORK.md § 6.2) ---
    synthesis_unlock_share: float      # share of points whose atoms are learnt to open it
    synthesis_unlock_stability: float  # days of FSRS stability that count as "learnt"
    synthesis_again_share: float       # misses above this share grade the synthesis Again
    toc_miss_streak: int               # "forgot the point exists" this many times → toc card
    # --- topic graph (docs/REWORK.md § 6.3, Р42; docs/pipeline.md step 9) ---
    # weight = shared·jaccard(shared facts) + embedding·cosine + llm·verdict
    link_weight_shared: float = 0.2
    link_weight_embedding: float = 0.4
    link_weight_llm: float = 0.4
    link_candidates: int = 5           # nearest topics by vector the judge is shown, per topic
    link_min_cosine: float = 0.45      # below this a pair is not a candidate (unless facts shared)
    bridge_min_weight: float = 0.6     # a related edge this strong gets bridge cards
    graph_min_weight: float = 0.3      # the map's default cut for related edges
    progress_cache_seconds: int = 60   # topic progress is computed live, cached this long

    @property
    def has_token(self) -> bool:
        return bool(self.token)

    @property
    def ai_configured(self) -> bool:
        """Whether the AI pipeline can run. The app serves cards fine without it.

        Each transport has its own prerequisite: the Claude API needs a key, an
        OpenAI-compatible endpoint needs a URL and at least one model name, and the
        handoff provider needs nothing at all — that is the point of it.
        """
        if self.llm_provider == "handoff":
            return True
        if self.llm_provider == "openai":
            return bool(self.llm_base_url and any(self.llm_models.values()))
        return bool(self.anthropic_api_key)

    @property
    def source_dir(self) -> str:
        """Directory of the markdown file inside the repo — assets resolve against it."""
        return os.path.dirname(self.file_path)

    def is_admin_email(self, email: str | None) -> bool:
        canon = canonical_email(email)
        return bool(canon) and canon in self.admin_emails

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(BASE_DIR / ".env")
        cache_dir = Path(os.environ.get("CACHE_DIR", str(BASE_DIR / ".cache")))
        admin_emails = frozenset(
            c for c in (canonical_email(e) for e in os.environ.get("ADMIN_EMAILS", "").split(","))
            if c
        )
        return cls(
            gitlab_url=os.environ.get("GITLAB_URL", "https://gitlab.com").rstrip("/"),
            project=os.environ.get("GITLAB_PROJECT", "nylinary/gitbook-backup"),
            ref=os.environ.get("GITLAB_REF", "main"),
            file_path=os.environ.get("GITBOOK_FILE", "it-database/questions.md"),
            token=os.environ.get("GITLAB_TOKEN", "").strip(),
            cache_ttl=int(os.environ.get("CACHE_TTL", "300")),
            cache_dir=cache_dir,
            request_timeout=float(os.environ.get("REQUEST_TIMEOUT", "15")),
            database_url=(os.environ.get("DATABASE_URL", "").strip() or None),
            fsrs_retention=float(os.environ.get("FSRS_RETENTION", "0.9")),
            fsrs_max_interval=int(os.environ.get("FSRS_MAX_INTERVAL", "36500")),
            fsrs_enable_fuzz=_env_bool("FSRS_ENABLE_FUZZ", True),
            fsrs_parameters=_parse_parameters(os.environ.get("FSRS_PARAMETERS", "")),
            cors_origins=[o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",") if o.strip()],
            jwt_secret=os.environ.get("JWT_SECRET", "").strip(),
            jwt_ttl_days=int(os.environ.get("JWT_TTL_DAYS", "30")),
            admin_emails=admin_emails,
            public_backend_url=os.environ.get("PUBLIC_BACKEND_URL", "").rstrip("/"),
            frontend_url=os.environ.get("FRONTEND_URL", "").rstrip("/"),
            oauth=_load_oauth(),
            daily_card_limit=int(os.environ.get("DAILY_CARD_LIMIT", "1000")),
            llm_provider=os.environ.get("LLM_PROVIDER", "anthropic").strip().lower(),
            anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", "").strip(),
            llm_base_url=os.environ.get("LLM_BASE_URL", "").strip().rstrip("/"),
            llm_api_key=os.environ.get("LLM_API_KEY", "").strip(),
            llm_models={
                tier: os.environ.get(f"LLM_MODEL_{tier.upper()}", "").strip()
                for tier in ("strong", "medium", "cheap")
            },
            llm_strict_schema=os.environ.get(
                "LLM_STRICT_SCHEMA", "1").strip().lower() not in ("0", "false", "no"),
            llm_handoff_dir=os.environ.get("LLM_HANDOFF_DIR", "var/llm").strip(),
            embeddings_provider=os.environ.get("EMBEDDINGS_PROVIDER", "local").strip(),
            embeddings_model=os.environ.get(
                "EMBEDDINGS_MODEL", LOCAL_EMBEDDING_MODEL).strip(),
            jobs_worker=_env_bool("JOBS_WORKER", True),
            mobile_dev_redirects=_env_bool("MOBILE_DEV_REDIRECTS", False),
            job_poll_seconds=float(os.environ.get("JOB_POLL_SECONDS", "2")),
            job_stale_seconds=int(os.environ.get("JOB_STALE_SECONDS", "900")),
            daily_new_atoms=int(os.environ.get("DAILY_NEW_ATOMS", "10")),
            learn_ahead_minutes=int(os.environ.get("LEARN_AHEAD_MINUTES", "20")),
            synthesis_unlock_share=float(os.environ.get("SYNTHESIS_UNLOCK_SHARE", "0.8")),
            synthesis_unlock_stability=float(
                os.environ.get("SYNTHESIS_UNLOCK_STABILITY", "3")),
            synthesis_again_share=float(os.environ.get("SYNTHESIS_AGAIN_SHARE", "0.3")),
            toc_miss_streak=int(os.environ.get("TOC_MISS_STREAK", "3")),
            link_weight_shared=float(os.environ.get("LINK_WEIGHT_SHARED", "0.2")),
            link_weight_embedding=float(os.environ.get("LINK_WEIGHT_EMBEDDING", "0.4")),
            link_weight_llm=float(os.environ.get("LINK_WEIGHT_LLM", "0.4")),
            link_candidates=int(os.environ.get("LINK_CANDIDATES", "5")),
            link_min_cosine=float(os.environ.get("LINK_MIN_COSINE", "0.45")),
            bridge_min_weight=float(os.environ.get("BRIDGE_MIN_WEIGHT", "0.6")),
            graph_min_weight=float(os.environ.get("GRAPH_MIN_WEIGHT", "0.3")),
            progress_cache_seconds=int(os.environ.get("PROGRESS_CACHE_SECONDS", "60")),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
