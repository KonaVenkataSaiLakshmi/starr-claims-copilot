"""Runtime configuration, read from environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Read KEY=VALUE lines from .env into the environment (real environment variables win). No extra dependency."""
    try:
        for ln in path.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            k, v = ln.split("=", 1)
            v = v.split(" #")[0].strip().strip("'\"")
            if k.strip() and k.strip() not in os.environ:
                os.environ[k.strip()] = v
    except OSError:
        pass


ON_VERCEL = bool(os.getenv("VERCEL"))                 # serverless: read-only disk except /tmp, no background threads between requests

if not ON_VERCEL:                                     # on Vercel only its Environment Variables count: a stray .env must not fill gaps
    _load_dotenv(Path(os.getenv("ENV_FILE", ROOT / ".env")))


def _data_dir() -> Path:
    return Path(os.getenv("DATA_DIR") or ("/tmp/starr" if ON_VERCEL else ROOT / "data"))


def _db_url() -> str:
    u = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL") or ""      # POSTGRES_URL is what a Vercel Marketplace database sets
    return "postgresql://" + u[len("postgres://"):] if u.startswith("postgres://") else u


def _public_url() -> str:
    u = os.getenv("PUBLIC_BASE_URL") or os.getenv("VERCEL_PROJECT_PRODUCTION_URL") or ""
    return ("" if not u else u if "://" in u else "https://" + u).rstrip("/")


def _b(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    data_dir: Path = field(default_factory=_data_dir)
    policies_dir: Path = field(default_factory=lambda: Path(os.getenv("POLICIES_DIR", ROOT / "policies")))
    rules_dir: Path = field(default_factory=lambda: Path(os.getenv("RULES_DIR", ROOT / "rules")))
    rules_selection: str = field(default_factory=lambda: os.getenv("RULES_SELECTION", "admission_date"))   # admission_date | latest
    rules_version: str = field(default_factory=lambda: os.getenv("RULES_VERSION", "latest"))
    officer_token: str = field(default_factory=lambda: os.getenv("OFFICER_TOKEN", ""))
    enable_eval_api: bool = field(default_factory=lambda: _b("ENABLE_EVAL_API"))
    # Where files for /api/eval/claims may be downloaded from (empty = any https host).
    download_allow_hosts: str = field(default_factory=lambda: os.getenv("DOWNLOAD_ALLOW_HOSTS", ""))
    worker_threads: int = field(default_factory=lambda: int(os.getenv("WORKER_THREADS", "2")))
    max_attempts: int = field(default_factory=lambda: int(os.getenv("MAX_ATTEMPTS", "3")))
    event_sink: str = field(default_factory=lambda: os.getenv("EVENT_SINK", "none"))       # none | log | kafka
    kafka_bootstrap: str = field(default_factory=lambda: os.getenv("KAFKA_BOOTSTRAP", ""))
    kafka_topic: str = field(default_factory=lambda: os.getenv("KAFKA_TOPIC", "starr.claims.events"))
    kafka_security: str = field(default_factory=lambda: os.getenv("KAFKA_SECURITY", ""))   # e.g. SASL_SSL for Confluent Cloud
    kafka_key: str = field(default_factory=lambda: os.getenv("KAFKA_API_KEY", ""))
    kafka_secret: str = field(default_factory=lambda: os.getenv("KAFKA_API_SECRET", ""))
    skills_dir: Path = field(default_factory=lambda: Path(os.getenv("SKILLS_DIR", ROOT / "skills")))
    ocr_langs: str = field(default_factory=lambda: os.getenv("OCR_LANGS", "eng"))
    ocr_dpi: int = field(default_factory=lambda: int(os.getenv("OCR_DPI", "200")))
    # OCR engine: tesseract (local binary) | azure (Azure AI Document Intelligence "prebuilt-read"; the only choice on Vercel)
    azure_di_endpoint: str = field(default_factory=lambda: os.getenv("AZURE_DI_ENDPOINT", "").rstrip("/"))
    azure_di_key: str = field(default_factory=lambda: os.getenv("AZURE_DI_KEY", ""))
    azure_di_api_version: str = field(default_factory=lambda: os.getenv("AZURE_DI_API_VERSION", "2024-11-30"))
    azure_di_tps: float = field(default_factory=lambda: float(os.getenv("AZURE_DI_TPS", "1")))              # calls a second the Azure tier allows: free 1, paid 15
    ocr_engine: str = field(default_factory=lambda: os.getenv("OCR_ENGINE", "") or ("azure" if os.getenv("AZURE_DI_ENDPOINT") and os.getenv("AZURE_DI_KEY") else "tesseract"))
    # Serverless: how long one request may spend working on queued claims before answering (a claim already started always finishes; the function limit is 300 s)
    drive_budget_s: float = field(default_factory=lambda: float(os.getenv("DRIVE_BUDGET_S", "20")))     # start no new claim after this many seconds
    data_notice: str = field(default_factory=lambda: os.getenv("DATA_NOTICE") or (                 # what the claimant chat says about data
        "This is a demonstration site running outside India. Use sample documents only, not real ones." if ON_VERCEL else
        "Your documents are kept on Starr's own servers and are seen only by Starr claims staff."))
    drive_on_poll: bool = field(default_factory=lambda: _b("DRIVE_ON_POLL", ON_VERCEL))
    # Core (SOAP) system
    soap_url: str = field(default_factory=lambda: os.getenv("SOAP_URL", ""))
    soap_user: str = field(default_factory=lambda: os.getenv("SOAP_USER", ""))
    soap_password: str = field(default_factory=lambda: os.getenv("SOAP_PASSWORD", ""))
    soap_timeout: float = field(default_factory=lambda: float(os.getenv("SOAP_TIMEOUT", "20")))
    # The address people and other systems use, e.g. https://claims.example.in. On Vercel it defaults to the project's production domain.
    public_base_url: str = field(default_factory=_public_url)
    # Vercel: a new claim calls this address so that work starts even if nobody is watching (only the production site calls itself).
    kick_url: str = field(default_factory=lambda: _public_url() if os.getenv("VERCEL_ENV") == "production" else "")
    soap_push_decisions: bool = field(default_factory=lambda: _b("SOAP_PUSH_DECISIONS"))
    app_version: str = field(default_factory=lambda: os.getenv("APP_VERSION", "dev"))          # set by the pipeline, e.g. v1.0.1
    # LLM (provider-agnostic; must be an India-region endpoint in production)
    llm_provider: str = field(default_factory=lambda: os.getenv("LLM_PROVIDER", "none"))
    llm_model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", ""))
    llm_base_url: str = field(default_factory=lambda: os.getenv("LLM_BASE_URL", ""))
    llm_api_key: str = field(default_factory=lambda: os.getenv("LLM_API_KEY", ""))
    # Decision policy knobs (documented in ARCHITECTURE.md)
    core_fallback: str = field(default_factory=lambda: os.getenv("CORE_FALLBACK", "query"))   # query | assume_eligible (eval/demo only)
    cost_inr_per_sec: float = field(default_factory=lambda: float(os.getenv("COST_INR_PER_CPU_SEC", "0.003")))

    # --- storage (see ARCHITECTURE.md "Storage and scale")
    database_url: str = field(default_factory=_db_url)      # postgresql://... ; empty = SQLite in DATA_DIR
    db_pool_size: int = field(default_factory=lambda: int(os.getenv("DB_POOL_SIZE", "3" if ON_VERCEL else "10")))
    blob_backend: str = field(default_factory=lambda: os.getenv("BLOB_BACKEND", "db" if ON_VERCEL else "local"))   # local | s3 | db
    blob_dir: Path = field(default_factory=lambda: Path(os.getenv("BLOB_DIR", "")) if os.getenv("BLOB_DIR") else _data_dir() / "blobs")
    s3_bucket: str = field(default_factory=lambda: os.getenv("S3_BUCKET", ""))
    s3_endpoint: str = field(default_factory=lambda: os.getenv("S3_ENDPOINT", ""))          # e.g. http://minio:9000
    s3_region: str = field(default_factory=lambda: os.getenv("S3_REGION", ""))
    s3_access_key: str = field(default_factory=lambda: os.getenv("S3_ACCESS_KEY", ""))
    s3_secret_key: str = field(default_factory=lambda: os.getenv("S3_SECRET_KEY", ""))
    s3_sse: str = field(default_factory=lambda: os.getenv("S3_SSE", ""))                    # "AES256" or "aws:kms"
    ocr_cache_backend: str = field(default_factory=lambda: os.getenv("OCR_CACHE_BACKEND", ""))   # dir | blob ; default dir for local, blob for s3
    page_jpeg_quality: int = field(default_factory=lambda: int(os.getenv("PAGE_JPEG_QUALITY", "80")))
    scratch_dir: Path = field(default_factory=lambda: Path(os.getenv("SCRATCH_DIR", "")) if os.getenv("SCRATCH_DIR") else _data_dir() / "scratch")
    run_worker: bool = field(default_factory=lambda: _b("RUN_WORKER", not ON_VERCEL))               # false: API only; run `python -m app.worker` separately
    # --- retention (days). Originals are the legal record; derived artefacts are regenerable caches.
    retain_originals_days: int = field(default_factory=lambda: int(os.getenv("RETAIN_ORIGINALS_DAYS", "2555")))    # about 7 years
    retain_pages_days: int = field(default_factory=lambda: int(os.getenv("RETAIN_PAGES_DAYS", "90")))
    retain_ocr_days: int = field(default_factory=lambda: int(os.getenv("RETAIN_OCR_DAYS", "14")))
    chat_history_days: int = field(default_factory=lambda: int(os.getenv("CHAT_HISTORY_DAYS", "30")))             # old chats can be reopened this long after the last message; 0 = no limit
    retention_interval_h: float = field(default_factory=lambda: float(os.getenv("RETENTION_INTERVAL_H", "0")))     # 0 = run `python -m app.retention` yourself

    @property
    def effective_database(self) -> str:
        return self.database_url or str(self.data_dir / "claims.db")

    @property
    def rule_mode(self) -> str:
        """A pinned RULES_VERSION (for example v2026.1, to switch the 2027 rules off) judges every claim, whatever its date."""
        return self.rules_selection if self.rules_version == "latest" else "latest"

    @property
    def azure_configured(self) -> bool:
        return bool(self.azure_di_endpoint and self.azure_di_key)

    @property
    def use_blob_ocr_cache(self) -> bool:
        return (self.ocr_cache_backend or ("blob" if self.blob_backend in ("s3", "db") else "dir")) == "blob"

    def ensure_dirs(self) -> None:
        for sub in ("uploads", "ocr_cache", "scratch"):
            (self.data_dir / sub).mkdir(parents=True, exist_ok=True)
        self.scratch_dir.mkdir(parents=True, exist_ok=True)


def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s
