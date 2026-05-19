"""
VPOS Backend — Configuración Central
=====================================
Usa Pydantic Settings para cargar variables de entorno con validación estricta.
Si falta una variable obligatoria, la app NO arranca (fail-fast).
"""

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import field_validator


class Settings(BaseSettings):
    """
    Todas las variables de entorno del sistema, validadas y tipadas.
    Se instancia UNA sola vez en el lifespan de la app.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # Permite que CORS_ORIGINS se parsee como JSON list desde el .env
        json_parse_fallback=True,
    )

    # --- App ---
    app_env: str = "development"
    app_debug: bool = True
    app_name: str = "VPOS"
    app_version: str = "0.1.0"

    # --- CORS ---
    cors_origins: list[str] = ["http://localhost:5173"]

    # --- Supabase ---
    supabase_url: str
    supabase_service_role_key: str
    supabase_jwt_secret: str
    supabase_webhook_secret: str = "cSNgJWK9gA9Np06F2BGdaXc2PtsNhK9H8kbdLeh9NLgg5jpUno"

    default_store_id: str = ""  # Fase 2: dev fallback; Fase 7: viene del JWT

    # --- Redis ---
    redis_url: str = "redis://localhost:6379/0"

    # --- Meilisearch ---
    meili_url: str = "http://localhost:7700"
    meili_master_key: str = "vpos_meili_dev_key_2024"

    # --- Groq ---
    groq_api_key: str = ""

    # --- Rate Limits Groq ---
    groq_whisper_rpm: int = 20
    groq_whisper_ash: int = 7200  # Audio seconds per hour
    groq_llm_8b_rpm: int = 30
    groq_llm_70b_rpm: int = 30

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: str | list[str]) -> list[str]:
        """Permite parsear CORS_ORIGINS tanto como JSON string o lista Python."""
        if isinstance(v, str):
            import json
            try:
                return json.loads(v)
            except json.JSONDecodeError:
                # Si es un string simple separado por comas
                return [origin.strip() for origin in v.split(",")]
        return v

    @property
    def is_development(self) -> bool:
        return self.app_env == "development"

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"
