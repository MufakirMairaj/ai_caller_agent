"""Application settings loaded from environment variables and `.env`."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Brain
    llm_provider: Literal["openai", "claude", "ollama"] = "openai"
    openai_api_key: str = ""
    openai_model: str = "gpt-4.1-mini"
    openai_reasoning_effort: str = ""  # only for reasoning models (gpt-5 family), e.g. "low"
    anthropic_api_key: str = ""
    claude_model: str = "claude-sonnet-5-5"
    claude_effort: Literal["low", "medium", "high"] = "low"
    claude_fallbacks: bool = True
    claude_max_tokens: int = 1024
    llm_timeout_sec: float = 12.0
    filler_after_sec: float = 2.5  # say "one moment" if the brain is slower than this
    ollama_model: str = "qwen2.5:7b"
    ollama_host: str = "http://localhost:11434"

    # Speech
    whisper_model: str = "small.en"
    whisper_device: Literal["cpu", "cuda"] = "cpu"
    piper_voice: str = "models/en_US-amy-medium.onnx"
    piper_length_scale: float = 1.0

    # Audio / VAD
    input_device: int | None = None
    output_device: int | None = None
    vad_threshold: float = 0.5
    end_silence_ms: int = 2500  # silence that means "the caller has finished"; pauses shorter than this are kept
    max_utterance_sec: float = 30.0
    silence_timeout_sec: float = 8.0
    max_silence_prompts: int = 2
    barge_in: bool = True  # let the caller interrupt; needs echo cancellation or headphones
    echo_cancellation: bool = True
    barge_in_min_speech_ms: int = 190  # caller must talk this long to interrupt (ignores coughs)
    barge_in_min_rms: float = 0.004  # and at least this loud (mic level 0..1)
    log_retention_days: int = 90  # transcripts hold names and phone numbers

    # Store
    store_name: str = "My Store"
    currency: str = "PKR"
    timezone: str = "Asia/Karachi"

    # Orders (amounts in CURRENCY; the delivery charge is added in code, never by the LLM)
    delivery_charge: float = 200.0
    free_delivery_above: float = 3000.0  # 0 = never free
    delivery_cutoff_hour: int = 16  # orders before this hour are delivered the same day
    payment_methods: str = "cash on delivery,bank transfer,JazzCash,Easypaisa"  # never card over the phone
    pickup_address: str = "Shop 12, Main Market, Block 5"
    phone_country_code: str = "92"  # +92 3001234567 is stored as 03001234567; blank = keep international

    # Telephony (Twilio). Leave the credentials blank to run without recording / signature checks.
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    public_base_url: str = ""  # blank = the URL Twilio called (Lambda Function URL); set it behind a proxy
    twilio_voice: str = "Polly.Joanna-Neural"
    twilio_language: str = "en-US"
    twilio_speech_model: str = "phone_call"
    record_calls: bool = True
    max_concurrent_calls: int = 5
    server_port: int = 8000

    # Owner / escalation transfer
    owner_phone: str = ""
    backup_phone: str = ""
    owner_hours: str = "10:00-21:00"  # owner takes transfers between these local times; blank = always
    owner_days: str = "mon,tue,wed,thu,fri,sat"
    owner_email: str = ""
    transfer_timeout_sec: int = 20

    # Escalation triggers (E1-E10). All thresholds are configurable.
    esc_low_confidence: float = 0.60  # E1: STT confidence below this ...
    esc_low_confidence_turns: int = 2  # ... on this many consecutive caller turns
    esc_repeat_asks: int = 3  # E2: same detail re-asked this many times
    esc_kb_misses: int = 2  # E5: knowledge search found nothing this many times
    esc_unknown_items: int = 3  # E6: unknown / unavailable items requested this many times
    esc_negative_turns: int = 2  # E7: angry or abusive caller turns
    esc_max_order_value: float = 1_000_000.0  # E8: order total above this
    esc_max_item_quantity: int = 20  # E8: any single item quantity above this
    esc_silence_sec: float = 10.0  # E9: no intelligible speech for this long ...
    esc_silence_count: int = 2  # ... this many times
    esc_fault_recovery_sec: float = 5.0  # E10: STT/LLM/RAG/data failure not recovered within this

    # Knowledge base (RAG)
    openai_embedding_model: str = "text-embedding-3-small"
    rag_chunk_tokens: int = 400
    rag_chunk_overlap: int = 50  # 12.5% of 400
    rag_top_k: int = 3
    rag_min_score: float = 0.33  # cosine similarity below this counts as "nothing relevant"

    # Email: for now emails are printed to the terminal only. SMTP settings below are for later.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = True
    smtp_ssl: bool = False
    email_from: str = ""
    email_max_attempts: int = 4

    # Cost estimate per call (USD), used by the metrics report
    cost_phone_per_min: float = 0.0085
    cost_stt_per_15s: float = 0.02
    cost_llm_in_per_m: float = 0.40
    cost_llm_out_per_m: float = 1.60

    # AWS (blank = run locally with files on disk and call state in memory)
    s3_bucket: str = ""  # products.xlsx, orders.xlsx, knowledge index and transcripts live here
    s3_prefix: str = ""
    calls_table: str = ""  # DynamoDB table holding each live call's state between webhooks
    admin_token: str = ""  # needed (X-Admin-Token header) for /calls/active on AWS

    # Paths
    data_dir: Path = PROJECT_ROOT / "data"
    logs_dir: Path = PROJECT_ROOT / "logs"
    models_dir: Path = PROJECT_ROOT / "models"

    @field_validator("input_device", "output_device", mode="before")
    @classmethod
    def _blank_is_none(cls, v: object) -> object:
        """Treat an empty INPUT_DEVICE/OUTPUT_DEVICE in .env as 'use the default device'."""
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @property
    def products_path(self) -> Path:
        """Path to data/products.xlsx (the product catalog)."""
        return self.data_dir / "products.xlsx"

    @property
    def orders_path(self) -> Path:
        """Path to data/orders.xlsx (saved orders)."""
        return self.data_dir / "orders.xlsx"

    @property
    def pending_orders_path(self) -> Path:
        """Backup CSV for orders when orders.xlsx is locked."""
        return self.data_dir / "orders_pending.csv"

    @property
    def kb_dir(self) -> Path:
        """Folder with the knowledge-base documents."""
        return self.data_dir / "kb"

    @property
    def kb_index_dir(self) -> Path:
        """Folder where the knowledge-base search index is stored."""
        return self.data_dir / "kb_index"

    @property
    def payment_method_list(self) -> list[str]:
        """PAYMENT_METHODS split into a list."""
        return [m.strip() for m in self.payment_methods.split(",") if m.strip()]

    @property
    def store_info_path(self) -> Path:
        """Path to data/store_info.txt (store facts the agent may tell callers)."""
        return self.data_dir / "store_info.txt"

    @property
    def piper_voice_path(self) -> Path:
        """Full path to the Piper voice file."""
        p = Path(self.piper_voice)
        return p if p.is_absolute() else PROJECT_ROOT / p


@lru_cache
def get_settings() -> Settings:
    """Load settings from .env once and reuse them everywhere."""
    return Settings()
