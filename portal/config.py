"""Central configuration for the isolated JobLock package.
All deployment-specific values come from environment variables.
"""
from __future__ import annotations
import os
from pathlib import Path

BASE = Path(os.getenv("JOBLOCK_BASE", "/var/www/joblock-dev")).resolve()
DATA_DIR = Path(os.getenv("JOBLOCK_DATA", str(BASE / "data"))).resolve()
WORKS_DIR = DATA_DIR / "works"
AGENTS_DIR = DATA_DIR / "agents"
PORT = int(os.getenv("JOBLOCK_PORT", "8701"))

DB = {
    "host": os.getenv("JOBLOCK_DB_HOST", "127.0.0.1"),
    "port": int(os.getenv("JOBLOCK_DB_PORT", "3306")),
    "user": os.getenv("JOBLOCK_DB_USER", "joblock_dev"),
    "password": os.getenv("JOBLOCK_DB_PASSWORD", ""),
    "database": os.getenv("JOBLOCK_DB_NAME", "joblock_dev"),
    "charset": "utf8mb4",
}

OPENROUTER_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_SITE_URL = os.getenv("OPENROUTER_SITE_URL", "http://localhost:8088")
OPENROUTER_APP_NAME = os.getenv("OPENROUTER_APP_NAME", "JobLock isolated")
RUB_PER_USD = float(os.getenv("JOBLOCK_RUB_PER_USD", "86"))
IMAGE_PROVIDER_COST_USD = float(os.getenv("JOBLOCK_IMAGE_PROVIDER_COST_USD", "0.02"))
ADMIN_TOKEN = os.getenv("JOBLOCK_ADMIN_TOKEN", "").strip()
ADMIN_USERNAME = os.getenv("JOBLOCK_ADMIN_USERNAME", "admin").strip() or "admin"
ADMIN_PASSWORD = os.getenv("JOBLOCK_ADMIN_PASSWORD", "").strip()
DEFAULT_MODEL = os.getenv("JOBLOCK_DEFAULT_MODEL", "deepseek/deepseek-v4-flash-0731")
FACTORY_MODEL = os.getenv("JOBLOCK_FACTORY_MODEL", DEFAULT_MODEL)
FORCE_DEFAULT_MODEL = os.getenv("JOBLOCK_FORCE_DEFAULT_MODEL", "0").strip().lower() in ("1", "true", "yes")
PROMO_TOKENS = int(os.getenv("JOBLOCK_PROMO_TOKENS", "26000"))
PROMO_SECONDS = int(os.getenv("JOBLOCK_PROMO_SECONDS", "900"))
LIVE_PROMPT_USD_PER_M = float(os.getenv("JOBLOCK_LIVE_PROMPT_USD_PER_M", "1.0"))
LIVE_COMPLETION_USD_PER_M = float(os.getenv("JOBLOCK_LIVE_COMPLETION_USD_PER_M", "2.0"))


def ensure_dirs() -> None:
    for p in (DATA_DIR, WORKS_DIR, AGENTS_DIR):
        p.mkdir(parents=True, exist_ok=True)
XAI_API_KEY = os.getenv("XAI_API_KEY", "").strip()
