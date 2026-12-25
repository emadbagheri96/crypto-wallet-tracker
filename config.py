import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


# Dedicated private config file (gitignored). Override path via WALLET_TRACKER_ENV_FILE if desired.
ENV_FILE: Path = Path(os.environ.get("WALLET_TRACKER_ENV_FILE", str(BASE_DIR / ".env")))
_load_dotenv(ENV_FILE)

# Telegram credentials & access control (all required via private .env)
TELEGRAM_WALLET_BOT_TOKEN: str = os.environ.get("TELEGRAM_WALLET_BOT_TOKEN", "").strip()
_allowed_raw = os.environ.get("ALLOWED_USER_ID", "0").strip()
ALLOWED_USER_ID: int = int(_allowed_raw) if _allowed_raw.isdigit() else 0

# Personal wallet addresses (configured exclusively in private .env)
SOL_ADDRESS: str = os.environ.get("SOL_ADDRESS", "").strip()
TON_ADDRESS: str = os.environ.get("TON_ADDRESS", "").strip()
TAO_ADDRESS: str = os.environ.get("TAO_ADDRESS", "").strip()

# Web dashboard & TLS settings
APP_PUBLIC_URL: str = os.environ.get("APP_PUBLIC_URL", "http://127.0.0.1:8765").rstrip("/")
WEB_HOST: str = os.environ.get("WEB_HOST", "127.0.0.1")
WEB_PORT: int = int(os.environ.get("WEB_PORT", "8765"))
REQUIRE_TG_WEBAPP_INITDATA: bool = (
    os.environ.get("REQUIRE_TG_WEBAPP_INITDATA", "false").lower() in ("1", "true", "yes")
)

TLS_CERT_PATH: str = os.environ.get("TLS_CERT_PATH", "").strip()
TLS_KEY_PATH: str = os.environ.get("TLS_KEY_PATH", "").strip()

DB_PATH: Path = Path(os.environ.get("DB_PATH", str(BASE_DIR / "wallet_tracker.db")))
STATIC_DIR: Path = BASE_DIR / "static"

AUTH_SECRET: str = os.environ.get("AUTH_SECRET", "").strip()
if not AUTH_SECRET:
    AUTH_SECRET = secrets.token_hex(32)

TIMEZONE_NAME: str = os.environ.get("TIMEZONE_NAME", "Asia/Tehran")
WEEKLY_HOUR: int = int(os.environ.get("WEEKLY_HOUR", "10"))
WEEKLY_MINUTE: int = int(os.environ.get("WEEKLY_MINUTE", "0"))
SNAPSHOT_INTERVAL_SEC: int = int(os.environ.get("SNAPSHOT_INTERVAL_SEC", str(6 * 3600)))

SOL_RPC_URL: str = os.environ.get("SOL_RPC_URL", "https://api.mainnet-beta.solana.com")
TAO_FINNEY_RPC: str = os.environ.get("TAO_FINNEY_RPC", "https://entrypoint-finney.opentensor.ai:443")
TAO_ARCHIVE_RPC: str = os.environ.get("TAO_ARCHIVE_RPC", "https://archive.chain.opentensor.ai:443")
TON_API_BASE: str = os.environ.get("TON_API_BASE", "https://tonapi.io/v2")


def validate_config(require_bot: bool = True) -> None:
    """Validate that required private settings exist in .env / environment."""
    missing: list[str] = []
    if require_bot and not TELEGRAM_WALLET_BOT_TOKEN:
        missing.append("TELEGRAM_WALLET_BOT_TOKEN")
    if require_bot and ALLOWED_USER_ID <= 0:
        missing.append("ALLOWED_USER_ID")
    if not SOL_ADDRESS:
        missing.append("SOL_ADDRESS")
    if not TON_ADDRESS:
        missing.append("TON_ADDRESS")
    if not TAO_ADDRESS:
        missing.append("TAO_ADDRESS")
    if missing:
        raise RuntimeError(
            f"Missing required settings in {ENV_FILE} (copy .env.example -> .env): "
            + ", ".join(missing)
        )
