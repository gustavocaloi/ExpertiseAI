from __future__ import annotations

import os
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("EXPAI_DATA_DIR", ROOT_DIR / "data"))
BACKUP_MAX_BYTES = max(1, int(os.getenv("EXPAI_BACKUP_MAX_MB", "512"))) * 1024 * 1024
DB_PATH = Path(os.getenv("EXPAI_DB_PATH", DATA_DIR / "system.sqlite3"))
KB_ROOT = Path(os.getenv("EXPAI_KB_ROOT", DATA_DIR / "kb_store"))
LOG_LEVEL = os.getenv("EXPAI_LOG_LEVEL", "INFO").strip().upper()
APP_ENV = os.getenv("EXPAI_APP_ENV", "development").strip().lower()

SECRET_KEY = os.getenv("EXPAI_SECRET_KEY", "change-me")
ALGORITHM = os.getenv("EXPAI_JWT_ALGORITHM", "HS256")
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("EXPAI_ACCESS_TOKEN_EXPIRE_MINUTES", "480"))
REFRESH_TOKEN_EXPIRE_MINUTES = int(os.getenv("EXPAI_REFRESH_TOKEN_EXPIRE_MINUTES", "43200"))
ACCESS_CONTROL_ENABLED = os.getenv("EXPAI_ACCESS_CONTROL_ENABLED", "true").lower() in {"1", "true", "yes"}
ALLOW_PUBLIC_COMPANY_CREATE = os.getenv("EXPAI_ALLOW_PUBLIC_COMPANY_CREATE", "false").lower() in {"1", "true", "yes"}
_api_base_url = os.getenv("EXPAI_API_BASE_URL", "").strip()
API_BASE_URL = _api_base_url or "http://localhost:8000"

MCP_ENABLED = os.getenv("EXPAI_MCP_ENABLED", "true").lower() in {"1", "true", "yes"}
MCP_REQUIRED = os.getenv("EXPAI_MCP_REQUIRED", "false").lower() in {"1", "true", "yes"}
MCP_PATH = os.getenv("EXPAI_MCP_PATH", "/mcp").strip() or "/mcp"
if not MCP_PATH.startswith("/"):
    MCP_PATH = f"/{MCP_PATH}"
MCP_ISSUER_URL = os.getenv("EXPAI_MCP_ISSUER_URL", API_BASE_URL).strip() or API_BASE_URL
MCP_RESOURCE_SERVER_URL = (
    os.getenv("EXPAI_MCP_RESOURCE_SERVER_URL", f"{API_BASE_URL.rstrip('/')}{MCP_PATH}").strip()
    or f"{API_BASE_URL.rstrip('/')}{MCP_PATH}"
)
MCP_REQUIRED_SCOPES = [
    item.strip()
    for item in os.getenv("EXPAI_MCP_REQUIRED_SCOPES", "kb:read").split(",")
    if item.strip()
]
MCP_MAX_PAGE_SIZE = int(os.getenv("EXPAI_MCP_MAX_PAGE_SIZE", "100"))
MCP_MAX_CONTENT_CHARS = int(os.getenv("EXPAI_MCP_MAX_CONTENT_CHARS", "200000"))
MCP_MAX_REQUEST_BODY_SIZE = int(os.getenv("EXPAI_MCP_MAX_REQUEST_BODY_SIZE", str(1024 * 1024)))
MCP_MAX_SESSIONS = int(os.getenv("EXPAI_MCP_MAX_SESSIONS", "100"))
MCP_SESSION_IDLE_TIMEOUT_SECONDS = int(os.getenv("EXPAI_MCP_SESSION_IDLE_TIMEOUT_SECONDS", "1800"))
MCP_ALLOWED_HOSTS = [
    item.strip()
    for item in os.getenv("EXPAI_MCP_ALLOWED_HOSTS", "").split(",")
    if item.strip()
]
MCP_ALLOWED_ORIGINS = [
    item.strip()
    for item in os.getenv("EXPAI_MCP_ALLOWED_ORIGINS", "").split(",")
    if item.strip()
]

DOCLING_ENABLED = os.getenv("EXPAI_DOCLING_ENABLED", "true").lower() in {"1", "true", "yes"}
DOCLING_CACHE_DIR = Path(os.getenv("DOCLING_CACHE_DIR", DATA_DIR / "docling_cache"))
DOCLING_BUNDLED_CACHE_DIR = Path(os.getenv("EXPAI_DOCLING_BUNDLED_CACHE_DIR", "/opt/docling-models"))
DOCLING_TIMEOUT_SECONDS = int(os.getenv("EXPAI_DOCLING_TIMEOUT_SECONDS", "600"))
DOCLING_MAX_PAGES = int(os.getenv("EXPAI_DOCLING_MAX_PAGES", "250"))
DOCLING_MAX_FILE_SIZE_MB = int(os.getenv("EXPAI_DOCLING_MAX_FILE_SIZE_MB", "50"))
DOCLING_PDF_PAGE_BATCH_SIZE = int(os.getenv("EXPAI_DOCLING_PDF_PAGE_BATCH_SIZE", "25"))
DOCLING_THREADS = int(os.getenv("EXPAI_DOCLING_THREADS", "2"))
DOCLING_MAX_CONCURRENT_JOBS = max(1, int(os.getenv("EXPAI_DOCLING_MAX_CONCURRENT_JOBS", "2")))
DOCLING_OCR_ENABLED = os.getenv("EXPAI_DOCLING_OCR_ENABLED", "true").lower() in {"1", "true", "yes"}
DOCLING_TABLE_STRUCTURE_ENABLED = os.getenv("EXPAI_DOCLING_TABLE_STRUCTURE_ENABLED", "true").lower() in {"1", "true", "yes"}
DOCLING_PREFETCH_MODELS = os.getenv("EXPAI_DOCLING_PREFETCH_MODELS", "true").lower() in {"1", "true", "yes"}
REBUILD_KB_ON_START = os.getenv("EXPAI_REBUILD_KB_ON_START", "false").lower() in {"1", "true", "yes"}
KB_STARTUP_MAINTENANCE_MODE = os.getenv("EXPAI_KB_STARTUP_MAINTENANCE_MODE", "background").strip().lower()

BOOTSTRAP_DEFAULT_ADMIN = os.getenv("EXPAI_BOOTSTRAP_DEFAULT_ADMIN", "true").lower() in {"1", "true", "yes"}
DEFAULT_COMPANY_NAME = os.getenv("EXPAI_DEFAULT_COMPANY_NAME", "Expertise.AI")
DEFAULT_COMPANY_DESCRIPTION = os.getenv("EXPAI_DEFAULT_COMPANY_DESCRIPTION", "Base de Conhecimento por Expertise Operacional")
DEFAULT_COMPANY_SLUG = os.getenv("EXPAI_DEFAULT_COMPANY_SLUG", "expai")
DEFAULT_ADMIN_NAME = os.getenv("EXPAI_DEFAULT_ADMIN_NAME", "Administrador Expertise.AI")
DEFAULT_ADMIN_EMAIL = os.getenv("EXPAI_DEFAULT_ADMIN_EMAIL", "admin@expertise.ai.local")
DEFAULT_ADMIN_PASSWORD = os.getenv("EXPAI_DEFAULT_ADMIN_PASSWORD", "Admin@123")
SUPER_ADMIN_USER = os.getenv("EXPAI_SUPER_ADMIN_USER", "superadmin")
SUPER_ADMIN_PASSWORD = os.getenv("EXPAI_SUPER_ADMIN_PASSWORD", "Admin@123")

MONITORIA_ROOT = Path(os.getenv("EXPAI_MONITORIA_ROOT", DATA_DIR / "monitoria_store"))
MONITORIA_REAL_AI_ENABLED = os.getenv("EXPAI_MONITORIA_REAL_AI_ENABLED", "false").strip().lower() in {"1", "true", "yes"}
AI_PROVIDER = os.getenv("EXPAI_AI_PROVIDER", "mock").strip().lower() or "mock"
AI_DEFAULT_LANGUAGE = os.getenv("EXPAI_AI_DEFAULT_LANGUAGE", "pt").strip() or "pt"
OPENAI_API_KEY = os.getenv("EXPAI_OPENAI_API_KEY", "").strip()
ANTHROPIC_API_KEY = os.getenv("EXPAI_ANTHROPIC_API_KEY", "").strip()
GROQ_API_KEY = os.getenv("EXPAI_GROQ_API_KEY", "").strip()
