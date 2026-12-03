import os
from pathlib import Path

# Load .env file from project root (two levels up from this file: backend/app/core/ -> root)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_ENV_FILE = _PROJECT_ROOT / ".env"

if _ENV_FILE.exists():
    with open(_ENV_FILE) as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _key, _, _val = _line.partition("=")
                _key = _key.strip()
                _val = _val.strip()
                # Don't override existing env vars set externally (e.g., on Render)
                if _key and _key not in os.environ:
                    os.environ[_key] = _val

# Supported file extensions for JavaScript/TypeScript extraction
SUPPORTED_JS_TS_EXTENSIONS = {
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs"
}

# Supported file extensions for Python extraction
SUPPORTED_PYTHON_EXTENSIONS = {".py"}

# Supported file extensions for generic tree-sitter extraction (all other languages)
SUPPORTED_GENERIC_EXTENSIONS = {
    # Java
    ".java",
    # C / C++
    ".c", ".h", ".cpp", ".cxx", ".cc", ".hpp", ".hxx", ".hh",
    # C#
    ".cs",
    # Go
    ".go",
    # Rust
    ".rs",
    # Ruby
    ".rb",
    # PHP
    ".php",
    # Swift
    ".swift",
    # Kotlin
    ".kt", ".kts",
    # Scala
    ".scala",
    # R
    ".r", ".R",
    # Lua
    ".lua",
    # Dart
    ".dart",
    # Shell / Bash
    ".sh", ".bash",
    # Web (HTML, CSS, SCSS)
    ".html", ".htm", ".css", ".scss",
    # Data / Config
    ".sql", ".yml", ".yaml", ".toml",
    # Markdown
    ".md",
    # Haskell
    ".hs",
    # Elixir
    ".ex", ".exs",
    # Perl
    ".pl", ".pm",
    # Objective-C
    ".m", ".mm",
    # Zig
    ".zig",
}

# All supported source file extensions (union of all extractors)
ALL_SUPPORTED_EXTENSIONS = SUPPORTED_JS_TS_EXTENSIONS | SUPPORTED_PYTHON_EXTENSIONS | SUPPORTED_GENERIC_EXTENSIONS

# Directories to ignore during repository scanning
IGNORED_DIRECTORIES = {
    "node_modules",
    ".git",
    "dist",
    "build",
    "coverage",
    ".venv",
    "__pycache__",
    ".idea",
    ".vscode",
    "vendor",
    "target",
    "bin",
    "obj",
    ".gradle",
    ".mvn",
}

# Database Configuration
# Defaults to PostgreSQL, with automatic SQLite fallback for local test environments
DEFAULT_POSTGRES_URL = "postgresql+psycopg2://postgres:postgres@localhost:5432/repo_impact"
DEFAULT_SQLITE_URL = "sqlite:///./repo_impact.db"
DATABASE_URL = os.getenv("DATABASE_URL", DEFAULT_SQLITE_URL)

# GitHub App Configuration
GITHUB_APP_ID = os.getenv("GITHUB_APP_ID", "")
GITHUB_PRIVATE_KEY = os.getenv("GITHUB_PRIVATE_KEY", "")
GITHUB_PRIVATE_KEY_PATH = os.getenv("GITHUB_PRIVATE_KEY_PATH", "")
GITHUB_APP_SLUG = os.getenv("GITHUB_APP_SLUG", "")
GITHUB_WEBHOOK_SECRET = os.getenv("GITHUB_WEBHOOK_SECRET", "dev_webhook_secret")
GITHUB_API_BASE_URL = os.getenv("GITHUB_API_BASE_URL", "https://api.github.com")

# Development Bypass Control
# In production, this MUST remain False so no sample repos or dev auth substitutes are used
ALLOW_DEV_BYPASS = os.getenv("ALLOW_DEV_BYPASS", "false").lower() in ("true", "1", "yes")

# GitHub OAuth App Configuration (Increment 5)
GITHUB_CLIENT_ID = os.getenv("GITHUB_CLIENT_ID", "")
GITHUB_CLIENT_SECRET = os.getenv("GITHUB_CLIENT_SECRET", "")
GITHUB_OAUTH_REDIRECT_URI = os.getenv("GITHUB_OAUTH_REDIRECT_URI", "http://localhost:8000/api/auth/github/callback")
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:5173")
CORS_ORIGINS = os.getenv("CORS_ORIGINS", "")
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "dev_jwt_secret_key_repo_impact_2026")
JWT_ALGORITHM = "HS256"
SESSION_EXPIRE_HOURS = 24

# Groq LLM Configuration for Conversational Repository Intelligence
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b")
GROQ_API_BASE_URL = os.getenv("GROQ_API_BASE_URL", "https://api.groq.com/openai/v1")
