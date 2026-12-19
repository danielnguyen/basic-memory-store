from __future__ import annotations

from functools import lru_cache
import re
from urllib.parse import urlsplit

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Environment configuration for Basic Memory Store.

    This service is designed to run behind Docker/Portainer, so all configuration
    comes from env vars. No magic config files.
    """

    # --- Auth ---
    memory_api_key: str = Field(..., alias="MEMORY_API_KEY", description="API key required in x-api-key header")

    memory_bridge_key: str = Field(default="", alias="BMS_MEMORY_BRIDGE_KEY", repr=False)
    memory_bridge_owner_id: str = Field(default="", alias="BMS_MEMORY_BRIDGE_OWNER_ID")

    # --- Optional CCP paging transport (receiver owns delivery receipts) ---
    proactive_ntfy_enabled: bool = Field(default=False, alias="PROACTIVE_NTFY_ENABLED")
    proactive_ntfy_base_url: str = Field(default="", alias="PROACTIVE_NTFY_BASE_URL")
    proactive_ntfy_topic: str = Field(default="", alias="PROACTIVE_NTFY_TOPIC")
    proactive_ntfy_owner_id: str = Field(default="", alias="PROACTIVE_NTFY_OWNER_ID")
    proactive_ntfy_timeout_s: float = Field(default=3.0, alias="PROACTIVE_NTFY_TIMEOUT_S", gt=0, le=10)

    @model_validator(mode="after")
    def validate_proactive_ntfy(self):
        if self.proactive_ntfy_enabled:
            url = urlsplit(self.proactive_ntfy_base_url)
            if (
                url.scheme not in {"http", "https"} or not url.hostname
                or url.username or url.password or url.query or url.fragment
                or url.path not in {"", "/"}
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.proactive_ntfy_topic)
                or self.proactive_ntfy_topic in {"alert", "alerts", "truenas-alerts"}
                or not self.proactive_ntfy_owner_id.strip()
            ):
                raise ValueError("Enabled CCP paging requires a server origin, dedicated topic and owner")
        return self

    # --- Postgres ---
    pg_dsn: str = Field(
        ...,
        alias="PG_DSN",
        description="Postgres DSN, e.g. postgresql://user:pass@host:5432/dbname",
    )

    # --- Qdrant ---
    qdrant_url: str = Field(
        ...,
        alias="QDRANT_URL",
        description="Qdrant base URL, e.g. http://memory-db-qdrant:6333",
    )
    qdrant_collection: str = Field(
        default="messages",
        alias="QDRANT_COLLECTION",
        description="Qdrant collection name for message vectors",
    )

    # --- LiteLLM ---
    litellm_base_url: str = Field(
        ...,
        alias="LITELLM_BASE_URL",
        description="LiteLLM base URL, e.g. http://litellm:4000",
    )
    litellm_api_key: str | None = Field(
        default=None,
        alias="LITELLM_API_KEY",
        description="Optional Bearer token for LiteLLM (only if you enabled auth there)",
    )

    # --- Models (LiteLLM model names) ---
    embed_model: str = Field(default="text-embedding-3-small", alias="EMBED_MODEL")


    # --- Indexing policy ---
    index_user_questions: bool = Field(
        default=False,
        alias="INDEX_USER_QUESTIONS",
        description="If false, user messages ending in '?' are not embedded/indexed (reduces query-echo in retrieval).",
    )
    index_assistant_messages: bool = Field(
        default=False,
        alias="INDEX_ASSISTANT_MESSAGES",
        description="If true, assistant messages are embedded/indexed (can improve recall but may add noise).",
    )
    min_index_chars: int = Field(
        default=12,
        alias="MIN_INDEX_CHARS",
        ge=1,
        le=1000,
        description="Minimum character length required to embed/index a message (reduces low-signal noise like 'ok', 'ping').",
    )

    # --- Context / Retrieval tuning ---
    recent_turns: int = Field(default=10, alias="RECENT_TURNS", ge=0, le=100)
    retrieval_k: int = Field(default=8, alias="RETRIEVAL_K", ge=1, le=50)
    retrieval_artifact_k: int = Field(default=3, alias="RETRIEVAL_ARTIFACT_K", ge=0, le=20)
    retrieval_artifact_max_snippet_chars: int = Field(
        default=500,
        alias="RETRIEVAL_ARTIFACT_MAX_SNIPPET_CHARS",
        ge=100,
        le=4000,
    )
    retrieval_recent_half_life_days: int = Field(
        default=14,
        alias="RETRIEVAL_RECENT_HALF_LIFE_DAYS",
        ge=1,
        le=3650,
    )
    retrieval_balanced_half_life_days: int = Field(
        default=45,
        alias="RETRIEVAL_BALANCED_HALF_LIFE_DAYS",
        ge=1,
        le=3650,
    )
    retrieval_historical_half_life_days: int = Field(
        default=365,
        alias="RETRIEVAL_HISTORICAL_HALF_LIFE_DAYS",
        ge=1,
        le=3650,
    )
    retrieval_conversation_boost: float = Field(
        default=0.08,
        alias="RETRIEVAL_CONVERSATION_BOOST",
        ge=0.0,
        le=1.0,
    )
    retrieval_pinned_bias: float = Field(
        default=0.12,
        alias="RETRIEVAL_PINNED_BIAS",
        ge=0.0,
        le=1.0,
    )
    retrieval_missing_penalty_cap: float = Field(
        default=0.15,
        alias="RETRIEVAL_MISSING_PENALTY_CAP",
        ge=0.0,
        le=1.0,
    )
    enable_hygiene_scan_api: bool = Field(default=True, alias="ENABLE_HYGIENE_SCAN_API")
    enable_graph_retrieval_expansion: bool = Field(default=False, alias="ENABLE_GRAPH_RETRIEVAL_EXPANSION")

    # --- Trace and profile settings ---
    require_request_id: bool = Field(default=True, alias="REQUIRE_REQUEST_ID")
    enforce_request_id_header_body_match: bool = Field(default=True, alias="ENFORCE_REQUEST_ID_HEADER_BODY_MATCH")
    enable_trace_storage: bool = Field(default=True, alias="ENABLE_TRACE_STORAGE")
    trace_redact_pii: bool = Field(default=False, alias="TRACE_REDACT_PII")
    trace_max_payload_bytes: int = Field(default=250000, alias="TRACE_MAX_PAYLOAD_BYTES", ge=1000, le=5000000)
    enable_profile_resolve: bool = Field(default=True, alias="ENABLE_PROFILE_RESOLVE")
    default_profile_name: str = Field(default="dev", alias="DEFAULT_PROFILE_NAME")

    # --- Artifact storage hooks (S3/MinIO integration can be added later) ---
    artifacts_object_prefix: str = Field(
        default="artifacts",
        alias="ARTIFACTS_OBJECT_PREFIX",
        description="Object key prefix used when constructing artifact object_uri values.",
    )
    artifacts_upload_base_url: str = Field(
        default="http://localhost:9000",
        alias="ARTIFACTS_UPLOAD_BASE_URL",
        description="Base URL used to construct upload/download URLs for artifact endpoints.",
    )
    artifacts_presign_ttl_s: int = Field(
        default=900,
        alias="ARTIFACTS_PRESIGN_TTL_S",
        ge=60,
        le=86400,
        description="TTL in seconds for artifact upload/download URL responses.",
    )
    object_store_enabled: bool = Field(
        default=False,
        alias="OBJECT_STORE_ENABLED",
        description="Enable real S3/MinIO presigned URLs for artifacts.",
    )
    object_store_endpoint: str = Field(
        default="http://127.0.0.1:16335",
        alias="OBJECT_STORE_ENDPOINT",
        description="S3-compatible endpoint URL, e.g. http://memory-minio:9000",
    )
    object_store_bucket: str = Field(
        default="memory-artifacts",
        alias="OBJECT_STORE_BUCKET",
        description="Object storage bucket name for artifact blobs.",
    )
    object_store_access_key: str = Field(
        default="minioadmin",
        alias="OBJECT_STORE_ACCESS_KEY",
        description="Object storage access key.",
    )
    object_store_secret_key: str = Field(
        default="minioadmin",
        alias="OBJECT_STORE_SECRET_KEY",
        description="Object storage secret key.",
    )
    object_store_region: str = Field(
        default="us-east-1",
        alias="OBJECT_STORE_REGION",
        description="Object storage region used for signing.",
    )
    object_store_presign_base_url: str | None = Field(
        default=None,
        alias="OBJECT_STORE_PRESIGN_BASE_URL",
        description="Optional client-visible S3 endpoint used when calculating presigned URL signatures.",
    )
    object_store_include_content_type_in_put_signature: bool = Field(
        default=True,
        alias="OBJECT_STORE_INCLUDE_CONTENT_TYPE_IN_PUT_SIGNATURE",
        description="If true, Content-Type is included in presigned PUT signature and must match client upload header.",
    )
    artifacts_max_size_bytes: int = Field(
        default=104857600,
        alias="ARTIFACTS_MAX_SIZE_BYTES",
        ge=1,
        description="Maximum allowed artifact size in bytes.",
    )
    artifacts_allowed_mime: str = Field(
        default="image/png,image/jpeg,image/webp,application/pdf,text/plain,text/markdown,application/json,application/zip",
        alias="ARTIFACTS_ALLOWED_MIME",
        description="Comma-separated allowed artifact MIME types.",
    )
    ingest_max_file_bytes: int = Field(default=262144, alias="INGEST_MAX_FILE_BYTES", ge=1)
    artifact_text_derivation_max_bytes: int = Field(
        default=262144,
        alias="ARTIFACT_TEXT_DERIVATION_MAX_BYTES",
        ge=1,
        description="Maximum object bytes read when deriving supported text artifact chunks.",
    )
    ingest_max_files_per_request: int = Field(default=200, alias="INGEST_MAX_FILES_PER_REQUEST", ge=1, le=5000)
    ingest_allowed_extensions: str = Field(
        default=".py,.md,.txt,.json,.yaml,.yml,.toml,.js,.ts,.tsx,.jsx,.sql,.sh,.env,.ini,.cfg,.html,.css",
        alias="INGEST_ALLOWED_EXTENSIONS",
    )
    ingest_exclude_globs_default: str = Field(
        default=".git/*,node_modules/*,.venv/*,venv/*,dist/*,build/*,__pycache__/*,.pytest_cache/*",
        alias="INGEST_EXCLUDE_GLOBS_DEFAULT",
    )
    ingest_chunk_size_chars: int = Field(default=1200, alias="INGEST_CHUNK_SIZE_CHARS", ge=200, le=20000)
    ingest_chunk_overlap_chars: int = Field(default=150, alias="INGEST_CHUNK_OVERLAP_CHARS", ge=0, le=5000)

    # pydantic-settings v2 config
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

@lru_cache
def get_settings() -> Settings:
    return Settings()
