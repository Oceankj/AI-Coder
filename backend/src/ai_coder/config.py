"""Backend settings for model calls and their records."""

import os
from collections import ChainMap
from dataclasses import dataclass, field
from enum import StrEnum
from math import isfinite
from pathlib import Path

from dotenv import dotenv_values

BACKEND_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CORS_ORIGINS = ("http://127.0.0.1:5173", "http://localhost:5173")


class Provider(StrEnum):
    GROQ = "groq"


@dataclass(frozen=True)
class Settings:
    groq_api_key: str = field(default="", repr=False)
    groq_model: str = "openai/gpt-oss-120b"
    groq_timeout_seconds: float = 60.0
    llm_record_path: Path = BACKEND_ROOT / "records" / "llm.jsonl"
    check_record_path: Path = BACKEND_ROOT / "records" / "checks.jsonl"
    workspaces_root: Path = BACKEND_ROOT.parent / "workspaces"
    cors_origins: tuple[str, ...] = DEFAULT_CORS_ORIGINS


def load_settings() -> Settings:
    defaults = Settings()
    env = ChainMap(
        os.environ, dotenv_values(BACKEND_ROOT / ".env.local"), dotenv_values(BACKEND_ROOT / ".env")
    )
    groq_key = next(
        (layer[name] for layer in env.maps for name in ("AI_CODER_GROQ_API_KEY", "GROQ_API_KEY")
         if layer.get(name) is not None),
        "",
    )
    raw_timeout = env.get("GROQ_TIMEOUT_SECONDS")
    raw_origins = env.get("AI_CODER_CORS_ORIGINS")
    try:
        timeout = float(raw_timeout) if raw_timeout else defaults.groq_timeout_seconds
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError
    except ValueError:
        raise ValueError("GROQ_TIMEOUT_SECONDS must be a positive number.") from None
    return Settings(
        groq_api_key=groq_key.strip(),
        groq_model=(env.get("GROQ_MODEL") or "").strip() or defaults.groq_model,
        groq_timeout_seconds=timeout,
        llm_record_path=Path(env.get("LLM_RECORD_PATH") or defaults.llm_record_path).expanduser(),
        check_record_path=Path(env.get("CHECK_RECORD_PATH") or defaults.check_record_path).expanduser(),
        workspaces_root=Path(env.get("AI_CODER_WORKSPACES_ROOT") or defaults.workspaces_root).expanduser(),
        cors_origins=tuple(origin.strip() for origin in raw_origins.split(",") if origin.strip())
        if raw_origins is not None else defaults.cors_origins,
    )
