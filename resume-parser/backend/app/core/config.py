from pathlib import Path
from typing import List, Tuple, Union
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
_WORKSPACE_ROOT = _BACKEND_DIR.parent
_PROJECT_ROOT = _WORKSPACE_ROOT.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=[
            str(_PROJECT_ROOT / ".env"),
            str(_WORKSPACE_ROOT / ".env"),
            str(_BACKEND_DIR / ".env"),
            ".env",
        ],
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    PROJECT_NAME: str = "T&P College Resume Parser API"
    VERSION: str = "1.0.0"
    API_V1_PREFIX: str = "/api"

    # OpenAI configuration
    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = "gpt-4o-mini"

    MONGODB_URI: str = ""
    MONGODB_DATABASE: str = "resume_parser_db"
    MONGODB_COLLECTION: str = "resumes"

    # File Upload limits
    MAX_UPLOAD_SIZE_MB: int = 10

    # Demo mode: allow repeated uploads and re-parsing
    DEMO_MODE: bool = True

    # Niyukti integration (server-to-server callback)
    NIYUKTI_BACKEND_URL: str = ""
    NIYUKTI_INTEGRATION_SECRET: str = ""
    NIYUKTI_CALLBACK_TIMEOUT_SECONDS: float = 15.0

    # CORS
    CORS_ALLOW_CREDENTIALS: bool = True
    CORS_ORIGINS: Union[List[str], str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:8001",
        "http://127.0.0.1:8001",
    ]

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            if v.startswith("[") and v.endswith("]"):
                import json
                try:
                    return [str(i).strip().rstrip("/") for i in json.loads(v) if str(i).strip()]
                except Exception:
                    pass
            return [i.strip().rstrip("/") for i in v.split(",") if i.strip()]
        elif isinstance(v, list):
            return [str(i).strip().rstrip("/") for i in v if str(i).strip()]
        return []

    def get_cors_settings(self) -> Tuple[List[str], bool]:
        """Return (allow_origins, allow_credentials), forbidding wildcard with credentials."""
        origins = [o.strip().rstrip("/") for o in (self.CORS_ORIGINS or []) if o and o.strip()]
        if "*" in origins:
            return ["*"], False
        return origins, bool(self.CORS_ALLOW_CREDENTIALS)


settings = Settings()
