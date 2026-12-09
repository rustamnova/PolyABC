import os

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://localhost:5432/polyabc")

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5-chat-latest")
XAI_API_KEY = os.getenv("XAI_API_KEY", "")
XAI_MODEL = os.getenv("XAI_MODEL", "grok-4.20-reasoning")

def _env_int_list(name: str, default: str = "") -> list[int]:
    raw = os.getenv(name)
    source = default if raw is None or not raw.strip() else raw
    return [int(x) for x in source.split(",") if x.strip()]


ALLOWED_USER_IDS = _env_int_list("ALLOWED_USER_IDS")
ADMIN_IDS = [uid for uid in _env_int_list("ADMIN_IDS") if uid in ALLOWED_USER_IDS]


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


DEMO_USER_ID = 0

PAPER_BANKROLL = float(os.getenv("PAPER_BANKROLL", "1000"))
MAX_POSITION_PCT = float(os.getenv("MAX_POSITION_PCT", "0.02"))
DEMO_BUDGET_PCT = float(os.getenv("DEMO_BUDGET_PCT", "1.0"))
DEMO_MAX_TOTAL_INVESTED_PCT = float(os.getenv("DEMO_MAX_TOTAL_INVESTED_PCT", "1.0"))
DEMO_MIN_POSITION_USD = float(os.getenv("DEMO_MIN_POSITION_USD", "1.0"))
DEMO_MAX_POSITION_USD = float(os.getenv("DEMO_MAX_POSITION_USD", "7.0"))
# Edge at which max bet is reached: 30% edge → $7, linear scale below
BET_EDGE_SCALE_MAX = float(os.getenv("BET_EDGE_SCALE_MAX", "0.30"))
DEMO_REQUIRE_FULL_ENSEMBLE = _env_bool("DEMO_REQUIRE_FULL_ENSEMBLE", True)
DEMO_REQUIRE_GOOD_EXECUTION = _env_bool("DEMO_REQUIRE_GOOD_EXECUTION", True)

EDGE_THRESHOLD = float(os.getenv("EDGE_THRESHOLD", "0.12"))
# Cities with bad historical performance — paused from trading
CITY_BLACKLIST: list[str] = [
    c.strip().lower()
    for c in os.getenv("CITY_BLACKLIST", "shanghai,taipei").split(",")
    if c.strip()
]
KELLY_FRACTION = float(os.getenv("KELLY_FRACTION", "0.25"))
CALIBRATION_ENABLED = _env_bool("CALIBRATION_ENABLED", True)
CALIBRATION_MIN_EDGE = float(os.getenv("CALIBRATION_MIN_EDGE", str(EDGE_THRESHOLD)))
CALIBRATION_MIN_STAKE_USD = float(os.getenv("CALIBRATION_MIN_STAKE_USD", "50"))
CALIBRATION_MAX_STAKE_USD = float(os.getenv("CALIBRATION_MAX_STAKE_USD", "500"))

GAMMA_API = os.getenv("GAMMA_API", "https://gamma-api.polymarket.com")
CLOB_API = os.getenv("CLOB_API", "https://clob.polymarket.com")

MAX_DAYS_AHEAD = int(os.getenv("MAX_DAYS_AHEAD", "2"))
SCAN_INTERVAL_MINUTES = int(os.getenv("SCAN_INTERVAL_MINUTES", "30"))
MARKETS_PER_SCAN = int(os.getenv("MARKETS_PER_SCAN", "100"))
WEATHER_MARKETS_SCAN_LIMIT = int(os.getenv("WEATHER_MARKETS_SCAN_LIMIT", "2000"))
MIN_LIQUIDITY = float(os.getenv("MIN_LIQUIDITY", "1000"))
MIN_VOLUME_24H = float(os.getenv("MIN_VOLUME_24H", "100"))
MIN_WEATHER_SOURCES = int(os.getenv("MIN_WEATHER_SOURCES", "3"))
FULL_ENSEMBLE_MIN_MODELS = int(os.getenv("FULL_ENSEMBLE_MIN_MODELS", "5"))
MAX_MODEL_SPREAD_C = float(os.getenv("MAX_MODEL_SPREAD_C", "3.0"))
MAX_SOURCE_SPREAD_C = float(os.getenv("MAX_SOURCE_SPREAD_C", "4.5"))
MAX_MARKET_SPREAD = float(os.getenv("MAX_MARKET_SPREAD", "0.05"))

RELAYER_API_KEY = os.getenv("RELAYER_API_KEY", "")
RELAYER_API_KEY_ADDRESS = os.getenv("RELAYER_API_KEY_ADDRESS", "")
RELAYER_ENABLED = os.getenv("RELAYER_ENABLED", "false").lower() == "true"
AUTO_REDEEM_ENABLED = _env_bool("AUTO_REDEEM_ENABLED", False)
AUTO_REDEEM_INTERVAL_MINUTES = max(
    1, int(os.getenv("AUTO_REDEEM_INTERVAL_MINUTES", "2"))
)

# Real trading via Polymarket CLOB API
POLY_PRIVATE_KEY = os.getenv("POLY_PRIVATE_KEY", "")
POLY_ADDRESS = os.getenv("POLY_ADDRESS", "")
POLY_API_KEY = os.getenv("POLY_API_KEY", "")
POLY_API_SECRET = os.getenv("POLY_API_SECRET", "")
POLY_API_PASSPHRASE = os.getenv("POLY_API_PASSPHRASE", "")
REAL_TRADING_ENABLED = _env_bool("REAL_TRADING_ENABLED", False)
REAL_MAX_BUDGET_USD = float(os.getenv("REAL_MAX_BUDGET_USD", "20.0"))
REAL_MAX_BET_USD = float(os.getenv("REAL_MAX_BET_USD", "7.0"))
REAL_MIN_BET_USD = float(os.getenv("REAL_MIN_BET_USD", "1.0"))

MAX_SIGNALS_NOTIFY = int(os.getenv("MAX_SIGNALS_NOTIFY", "5"))
NOTIFY_MIN_EDGE_MULT = float(os.getenv("NOTIFY_MIN_EDGE_MULT", "1.5"))

TAKER_FEE = float(os.getenv("TAKER_FEE", "0.02"))
MAKER_REBATE = float(os.getenv("MAKER_REBATE", "0.005"))

WEATHERAPI_KEY = os.getenv("WEATHERAPI_KEY", "")
MET_NO_CONTACT = os.getenv("MET_NO_CONTACT", "").strip()
OPENMETEO_API_KEY = os.getenv("OPENMETEO_API_KEY", "")
OPENMETEO_BASE_URL = os.getenv("OPENMETEO_BASE_URL", "https://api.open-meteo.com/v1/forecast")
FORECAST_CACHE_TTL_SEC = int(os.getenv("FORECAST_CACHE_TTL_SEC", "10800"))

POLY_PROXY = os.getenv("POLY_PROXY", "")
