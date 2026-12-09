"""
Real money trader using Polymarket CLOB API.

Score-based bet sizing for the current two-city recovery mode.
Filters: BUY_NO only, city edge floor, Confidence != low, city not auto-disabled.
Hard budget cap: get_real_budget_usd().
All orders recorded in real_orders table.
"""
from loguru import logger
from data.equity_floor import minimum_live_equity

from config import (
    BET_EDGE_SCALE_MAX,
    POLY_ADDRESS,
    POLY_API_KEY,
    POLY_API_PASSPHRASE,
    POLY_API_SECRET,
    POLY_PRIVATE_KEY,
)
from db.database import get_pool
from data.experiment_policy import get_experiment, experiment_cities, experiment_window_reason
from data.bot_settings import (
    get_real_bet_range,
    get_real_budget_usd,
    get_real_allowed_cities,
    get_real_city_bet_range,
    get_real_city_position_limit,
    get_real_enabled,
    get_real_max_active_risk_pct,
    get_real_max_open_positions,
    get_real_paused_cities,
)

REAL_USER_ID = 1  # separate from DEMO_USER_ID=0

_geoblock_detected = False  # set when 403 geoblock is returned by Polymarket

# Low-capital recovery mode. Concentration remains limited by the live-risk gate,
# so enabling a second city expands opportunity coverage without forcing a second
# simultaneous position.
# These values are fallbacks only; runtime settings come from bot_settings.json.
RECOVERY_MIN_BET = 1.25
RECOVERY_MAX_BET = 2.40
# Absolute hard cap on order size while the real wallet is in recovery mode.
# The effective cap follows the configured max bet via _configured_hard_cap().
RECOVERY_HARD_CAP = 3.30

# Filters
MIN_EDGE_REAL = 0.26       # core-city floor; per-city overrides can be stricter
MIN_EDGE_STANDARD = 0.32
REJECT_LOW_CONFIDENCE = True  # parse_confidence == "low" → skip
MAX_ENTRY_PRICE_REAL = 0.72
PREFERRED_ENTRY_PRICE_REAL = 0.65
STRONG_EDGE_FOR_EXPENSIVE_ENTRY = 0.34
MAX_EQUITY_SNAPSHOT_AGE_MIN = 45
MAX_LIVE_DRAWDOWN_PCT = 0.08
MAX_ACTIVE_RISK_TO_EQUITY = 0.35
MAX_LIVE_EXPOSURE_TO_EQUITY = 0.60
REAL_SETTLEMENT_LAG_HOURS = 36
MIN_LIVE_EQUITY_FOR_NEW_ENTRIES = 20.0
LOW_EQUITY_MODE_THRESHOLD = 55.0
MID_EQUITY_MODE_THRESHOLD = 70.0
MAX_LONG_LIVE_DRAWDOWN_PCT = 0.15
LONG_DRAWDOWN_LOOKBACK_HOURS = 72
MAX_CATASTROPHIC_LIVE_DRAWDOWN_PCT = 0.30
MAX_REAL_ORDERS_PER_SCAN_LOW_EQUITY = 1
MAX_REAL_ORDERS_PER_SCAN_RECOVERY = 2

# London remains the original city. Denver is admitted as the second recovery
# city because its one-city/date calibration stayed positive in both July and
# August and the post-calibration shadow sample is also positive. Other cities
# continue to be scanned but retain the stricter standard-city floor.
_CORE_REAL_CITIES = {"london", "denver"}
_CITY_MIN_EDGE = {
    "london": 0.24,
    "denver": 0.18,
}

# In-memory city stats cache (refreshed each scan cycle)
_city_stats_cache: dict | None = None
_last_real_skip_reason: str | None = None


def set_city_stats_cache(stats: dict) -> None:
    global _city_stats_cache
    _city_stats_cache = stats


def _city_allowed(city: str) -> bool:
    from data.city_performance import get_auto_disabled_cities
    c = city.lower().strip()
    if get_real_city_position_limit(c) <= 0:
        return False
    paused = get_real_paused_cities()
    if any(p in c or c in p for p in paused):
        return False
    auto_disabled = get_auto_disabled_cities()
    if c in auto_disabled and not (get_experiment() and c in experiment_cities()):
        return False
    return True


def _configured_real_bet_range(city: str | None = None) -> tuple[float, float]:
    """Return runtime city bet range with safe fallback to global defaults."""
    try:
        min_bet, max_bet = (
            get_real_city_bet_range(city) if city else get_real_bet_range()
        )
    except Exception as exc:
        logger.warning(f"real_trader: failed to read real bet range, using defaults: {exc}")
        min_bet, max_bet = RECOVERY_MIN_BET, RECOVERY_MAX_BET
    min_bet = max(0.01, float(min_bet))
    max_bet = max(min_bet, float(max_bet))
    return min_bet, max_bet


def _configured_hard_cap(city: str | None = None) -> float:
    """Hard cap follows the configured max bet, never below the default cap."""
    profile = get_experiment()
    if profile:
        from data.experiment_policy import experiment_order_cap
        return min(experiment_order_cap(profile), _configured_real_bet_range(city)[1])
    return max(RECOVERY_HARD_CAP, _configured_real_bet_range(city)[1])


def _compute_bet_size(sig: dict, clob_balance: float | None = None) -> float:
    """Score-based bet sizing. Returns target USD (before 5-token minimum adjustment)."""
    if get_experiment():
        city = str(sig.get('city') or '').lower().strip()
        # Fixed small size; do not weight this new regime by legacy win rates.
        return min(max(1.25, _configured_real_bet_range(city)[0]), _configured_hard_cap(city))
    from data.city_performance import compute_bet_score, score_to_bet_usd
    city = str(sig.get("city") or "").lower().strip()
    edge = float(sig.get("edge") or 0)
    parse_confidence = str(sig.get("parse_confidence") or "")
    source_spread_c = float(sig.get("source_spread_c") or 0)
    n_models = int(sig.get("n_models") or 0)
    score = compute_bet_score(
        city=city,
        edge=edge,
        parse_confidence=parse_confidence,
        source_spread_c=source_spread_c,
        n_models=n_models,
        city_stats=_city_stats_cache,
    )
    min_bet, max_bet = _configured_real_bet_range(city)
    raw = score_to_bet_usd(score, min_bet, max_bet)
    # Only high-edge core signals earn the larger recovery size. This is not
    # martingale; it is quality-weighted sizing inside a narrow city universe.
    if _is_core_real_city(city):
        if edge >= 0.34:
            raw = max(raw, max_bet)
        elif edge >= 0.30:
            raw = max(raw, min_bet + (max_bet - min_bet) * 0.65)
    # Apply CLOB-based cap: reduce bet size proportionally when CLOB is low
    return min(raw, _get_clob_cap(clob_balance, city))


def _get_clob_cap(clob_balance: float | None = None, city: str | None = None) -> float:
    # Scale max bet down when CLOB is low to preserve capital during drawdowns.
    import json
    from pathlib import Path
    if clob_balance is not None and clob_balance >= 0:
        clob = float(clob_balance)
    else:
        try:
            cache_path = Path(__file__).parent.parent / "balance_cache.json"
            cache = json.loads(cache_path.read_text())
            clob = float(cache.get("clob_balance", 50))
        except Exception:
            return _configured_real_bet_range(city)[1]
    min_bet, max_bet = _configured_real_bet_range(city)
    if clob < 12:
        return min_bet
    elif clob < 20:
        return max(min_bet, max_bet * 0.55)
    elif clob < 35:
        return max(min_bet, max_bet * 0.75)
    return max_bet


def _is_core_real_city(city: str) -> bool:
    c = city.lower().strip()
    return any(core in c or c in core for core in _CORE_REAL_CITIES)


def _required_edge_for_city(city: str) -> float:
    if get_experiment():
        return 0.16
    c = city.lower().strip()
    for key, threshold in _CITY_MIN_EDGE.items():
        if key in c or c in key:
            return threshold
    return MIN_EDGE_STANDARD


def _risk_cap_for_equity(equity: float) -> float:
    """Return the global configurable active-risk cap."""
    return get_real_max_active_risk_pct() / 100.0


def _exposure_cap_for_equity(equity: float) -> float:
    if get_experiment():
        return min(0.20, _risk_cap_for_equity(equity))
    if equity < 40.0:
        return 0.15
    if equity < LOW_EQUITY_MODE_THRESHOLD:
        return 0.40
    if equity < MID_EQUITY_MODE_THRESHOLD:
        return 0.50
    return MAX_LIVE_EXPOSURE_TO_EQUITY


def _set_real_skip(signal_id: int, reason: str, *, level: str = "info") -> None:
    """Remember the latest real-trade skip reason for scan reporting."""
    global _last_real_skip_reason
    _last_real_skip_reason = reason
    message = f"real_trader: signal #{signal_id} skipped — {reason}"
    if level == "warning":
        logger.warning(message)
    elif level == "error":
        logger.error(message)
    else:
        logger.info(message)


def _city_tier_size(city: str, days_ahead: int, clob_balance: float, portfolio_value: float = 0.0) -> float:
    return _configured_real_bet_range(city)[1]


def _get_clob_client():
    """Create authenticated ClobClient instance."""
    from py_clob_client_v2.client import ClobClient
    from py_clob_client_v2.clob_types import ApiCreds
    from py_clob_client_v2.constants import POLYGON

    creds = ApiCreds(
        api_key=POLY_API_KEY,
        api_secret=POLY_API_SECRET,
        api_passphrase=POLY_API_PASSPHRASE,
    )
    return ClobClient(
        "https://clob.polymarket.com",
        key=POLY_PRIVATE_KEY,
        chain_id=POLYGON,
        creds=creds,
        funder=POLY_ADDRESS,
        signature_type=1,
    )


async def _get_budget_used() -> float:
    """Return USDC currently at risk: open + filled (active market positions only)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT COALESCE(SUM(ro.size_usd),0) AS total "
            "FROM real_orders ro "
            "LEFT JOIN markets m ON ro.market_id = m.market_id "
            "WHERE ro.user_id=$1 AND ro.status IN ('open','filled') "
            "AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)",
            REAL_USER_ID,
        )
    return float(row["total"])


async def _get_latest_live_equity_value() -> float:
    """Latest live equity snapshot used for projected risk checks."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT equity_usd FROM real_equity_snapshots "
            "WHERE equity_usd > 0 AND cash_usd >= 0 AND positions_value_usd >= 0 "
            "ORDER BY ts DESC LIMIT 1"
        )
    return float(value or 0)


async def _real_equity_guard() -> tuple[bool, str]:
    """Guard new real entries using live capital, not DB PnL.

    This only blocks additional buys. It never closes positions or changes settings.
    """
    profile = get_experiment()
    window_reason = experiment_window_reason(profile)
    if window_reason:
        return False, window_reason
    pool = await get_pool()
    async with pool.acquire() as conn:
        if profile:
            from datetime import datetime
            pending = await conn.fetchval(
                "SELECT COUNT(*) FROM real_orders WHERE user_id=$1 AND status IN ('open','filled')",
                REAL_USER_ID,
            )
            if pending:
                return False, 'experiment: one position at a time (including pending settlement)'
            entries = await conn.fetchval(
                "SELECT COUNT(*) FROM real_orders WHERE user_id=$1 "
                "AND created_at >= $2 AND status NOT IN ('failed','cancelled')",
                REAL_USER_ID, datetime.fromisoformat(profile['started_at']),
            )
            if entries >= 12:
                return False, 'experiment reached 12 entries: review results before continuing'
        row = await conn.fetchrow(
            """
            WITH latest AS (
                SELECT ts, equity_usd, positions_value_usd, positions_pnl_usd,
                       active_db_risk_usd, source
                FROM real_equity_snapshots
                WHERE equity_usd > 0 AND cash_usd >= 0 AND positions_value_usd >= 0
                ORDER BY ts DESC
                LIMIT 1
            ),
            short_windowed AS (
                SELECT MAX(equity_usd) AS peak_equity, COUNT(*) AS sample_count
                FROM real_equity_snapshots
                WHERE ts >= NOW() - INTERVAL '12 hours'
                  AND equity_usd > 0 AND cash_usd >= 0 AND positions_value_usd >= 0
            ),
            long_windowed AS (
                SELECT MAX(equity_usd) AS peak_equity, COUNT(*) AS sample_count
                FROM real_equity_snapshots
                WHERE ts >= NOW() - ($1::int * INTERVAL '1 hour')
                  AND equity_usd > 0 AND cash_usd >= 0 AND positions_value_usd >= 0
            )
            SELECT latest.ts, latest.equity_usd, latest.positions_value_usd,
                   latest.positions_pnl_usd, latest.active_db_risk_usd, latest.source,
                   short_windowed.peak_equity, short_windowed.sample_count,
                   long_windowed.peak_equity AS long_peak_equity,
                   long_windowed.sample_count AS long_sample_count
            FROM latest CROSS JOIN short_windowed CROSS JOIN long_windowed
            """,
            LONG_DRAWDOWN_LOOKBACK_HOURS,
        )
    if not row:
        return False, "no live equity snapshot"

    from datetime import datetime, timezone
    ts = row["ts"]
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    age_min = (datetime.now(timezone.utc) - ts).total_seconds() / 60
    equity = float(row["equity_usd"] or 0)
    peak = float(row["peak_equity"] or 0)
    positions_value = float(row["positions_value_usd"] or 0)
    positions_pnl = float(row["positions_pnl_usd"] or 0)
    active_risk = float(row["active_db_risk_usd"] or 0)
    samples = int(row["sample_count"] or 0)
    long_peak = float(row["long_peak_equity"] or 0)
    long_samples = int(row["long_sample_count"] or 0)

    if age_min > MAX_EQUITY_SNAPSHOT_AGE_MIN:
        return (
            False,
            f"live equity snapshot stale ({age_min:.0f}m > {MAX_EQUITY_SNAPSHOT_AGE_MIN}m)",
        )
    if equity <= 0:
        return False, "live equity is zero/unavailable"
    min_equity = minimum_live_equity(profile)
    if equity < min_equity:
        return (
            False,
            f"capital preservation: live equity ${equity:.2f} < "
            f"${min_equity:.2f}; new real entries blocked",
        )
    hard_drawdown_reason, drawdown_note = _drawdown_policy(
        equity=equity,
        short_peak=peak if samples >= 3 else 0.0,
        long_peak=long_peak if long_samples >= 12 else 0.0,
    )
    if hard_drawdown_reason:
        return False, hard_drawdown_reason
    risk_ratio = active_risk / equity
    risk_cap = _risk_cap_for_equity(equity)
    if risk_ratio > risk_cap:
        allowed_risk = equity * risk_cap
        release_needed = max(0.0, active_risk - allowed_risk)
        equity_needed = active_risk / risk_cap
        return (
            False,
            f"active risk {risk_ratio:.1%} of live equity > {risk_cap:.0%}; "
            f"unlock when risk <= ${allowed_risk:.2f} "
            f"(release ~${release_needed:.2f}) or equity >= ${equity_needed:.2f}",
        )
    original_position_cost = max(0.0, positions_value - positions_pnl)
    live_exposure = max(active_risk, positions_value, original_position_cost)
    exposure_ratio = live_exposure / equity
    exposure_cap = _exposure_cap_for_equity(equity)
    if exposure_ratio > exposure_cap:
        allowed_exposure = equity * exposure_cap
        exposure_release_needed = max(0.0, live_exposure - allowed_exposure)
        exposure_equity_needed = live_exposure / exposure_cap
        return (
            False,
            f"live exposure {exposure_ratio:.1%} of equity > {exposure_cap:.0%}; "
            f"unlock when exposure <= ${allowed_exposure:.2f} "
            f"(release ~${exposure_release_needed:.2f}) or equity >= ${exposure_equity_needed:.2f}",
        )
    guard_message = (
        f"live equity guard ok: equity=${equity:.2f}, peak=${peak:.2f}, "
        f"risk=${active_risk:.2f}, exposure=${live_exposure:.2f}, age={age_min:.0f}m, "
        f"risk_cap={risk_cap:.0%}"
    )
    if drawdown_note:
        guard_message += f"; {drawdown_note}"
    return True, guard_message


def _drawdown_policy(
    *, equity: float, short_peak: float, long_peak: float
) -> tuple[str | None, str | None]:
    """Use ordinary drawdowns as caution, not a full trading shutdown.

    Active-risk and exposure caps remain hard.  Only a catastrophic 30% fall
    from the valid 72-hour peak blocks new entries.  This prevents a short
    mark-to-market spike or two losses from freezing the strategy for days.
    """
    short_drawdown = (
        (short_peak - equity) / short_peak if short_peak > equity > 0 else 0.0
    )
    long_drawdown = (
        (long_peak - equity) / long_peak if long_peak > equity > 0 else 0.0
    )
    if long_drawdown > MAX_CATASTROPHIC_LIVE_DRAWDOWN_PCT:
        return (
            f"catastrophic drawdown {long_drawdown:.1%} from "
            f"{LONG_DRAWDOWN_LOOKBACK_HOURS}h valid peak ${long_peak:.2f} > "
            f"{MAX_CATASTROPHIC_LIVE_DRAWDOWN_PCT:.0%}",
            None,
        )
    notes = []
    if short_drawdown > MAX_LIVE_DRAWDOWN_PCT:
        notes.append(f"12h drawdown caution {short_drawdown:.1%}")
    if long_drawdown > MAX_LONG_LIVE_DRAWDOWN_PCT:
        notes.append(f"72h drawdown caution {long_drawdown:.1%}")
    return None, ", ".join(notes) if notes else None


async def _record_order(
    market_id: str,
    token_id: str,
    side: str,
    size_usd: float,
    price: float,
    signal_id: int,
    order_id: str | None,
    status: str,
) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO real_orders
               (user_id, market_id, token_id, side, size_usd, price,
                order_type, relayer_order_id, status, signal_id)
               VALUES ($1,$2,$3,$4,$5,$6,'FAK',$7,$8,$9)""",
            REAL_USER_ID, market_id, token_id, side,
            size_usd, price, order_id, status, signal_id,
        )


async def place_real_order(signal_id: int, *, preview_only: bool = False) -> str | dict | None:
    """
    Place a real USDC order on Polymarket CLOB for the given signal.
    Returns order_id string or None if skipped/failed. preview_only performs
    all admission checks but returns a proposal before any signing or submission.
    """
    global _last_real_skip_reason
    _last_real_skip_reason = None
    if not get_real_enabled():
        _set_real_skip(signal_id, "real trading disabled")
        return None
    if not POLY_PRIVATE_KEY or not POLY_API_KEY:
        _set_real_skip(signal_id, "credentials not configured", level="error")
        return None

    guard_ok, guard_reason = await _real_equity_guard()
    if not guard_ok:
        _set_real_skip(signal_id, guard_reason, level="warning")
        return None
    logger.debug(f"real_trader: {guard_reason}")

    # Budget = available CLOB cash (capped at budget limit).
    # This way resolved positions free up capital automatically.
    clob_balance = await get_clob_balance()
    if get_experiment() and clob_balance < 0:
        _set_real_skip(signal_id, 'experiment: live CLOB balance unavailable')
        return None
    budget = get_real_budget_usd()
    if clob_balance >= 0:
        remaining = min(clob_balance, budget)
    else:
        # CLOB unavailable — fall back to cost-basis method
        spent = await _get_budget_used()
        remaining = max(0.0, budget - spent)
    pool = await get_pool()
    async with pool.acquire() as conn:
        sig = await conn.fetchrow(
            """SELECT s.market_id, s.advice, s.edge, s.p_market,
                      s.ensemble_mode, s.execution_quality, s.parse_confidence,
                      s.city, s.days_ahead, s.source_spread_c, s.n_models,
                      s.weather_station_verified,s.metar_icao,s.p_final,s.created_at,
                      m.resolution_url,m.clob_token_ids, m.last_price_yes
               FROM signals s
               LEFT JOIN markets m ON s.market_id = m.market_id
               WHERE s.id = $1""",
            signal_id,
        )
    if not sig:
        _set_real_skip(signal_id, "signal not found", level="warning")
        return None

    if get_experiment():
        from datetime import datetime, timezone
        created = sig.get('created_at')
        if not created or created.tzinfo is None or not 0 <= (datetime.now(timezone.utc)-created).total_seconds() <= 1800:
            _set_real_skip(signal_id, 'experiment requires a fresh signal (max 30 minutes)')
            return None

    from services.rules_parser import extract_resolution_station
    official_station = extract_resolution_station(sig.get("resolution_url") or "")
    if (not sig.get("weather_station_verified") or not official_station
            or sig.get("metar_icao") != official_station):
        _set_real_skip(signal_id, "resolution_station_unverified_or_mismatched", level="warning")
        return None

    advice = str(sig["advice"] or "")
    if advice not in ("BUY_YES", "BUY_NO"):
        _set_real_skip(signal_id, f"advice={advice or 'empty'}")
        return None
    if advice == "BUY_YES":
        _set_real_skip(signal_id, "recovery mode trades only BUY_NO")
        return None

    # Deduplication: skip if we already have an active position in this market OR same event (slug)
    market_id_check = str(sig["market_id"] or "")
    if market_id_check:
        pool2 = await get_pool()
        async with pool2.acquire() as conn2:
            existing = await conn2.fetchval(
                "SELECT COUNT(*) FROM real_orders ro "
                "LEFT JOIN markets m ON ro.market_id = m.market_id "
                "WHERE ro.user_id=$1 AND ro.market_id=$2 AND ro.status IN ('open','filled') "
                "AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)",
                REAL_USER_ID, market_id_check,
            )
            if existing:
                _set_real_skip(signal_id, f"already have active position in {market_id_check}")
                return None
            slug_existing = await conn2.fetchval(
                "SELECT COUNT(*) FROM real_orders ro "
                "JOIN markets m ON ro.market_id = m.market_id "
                "WHERE ro.user_id=$1 AND m.slug=(SELECT slug FROM markets WHERE market_id=$2) "
                "AND ro.status IN ('open','filled') "
                "AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)",
                REAL_USER_ID, market_id_check,
            )
        if slug_existing:
            _set_real_skip(signal_id, f"already have position in same event (slug) as {market_id_check}")
            return None

    # Apply the same quality filters as demo trader
    from services.demo_trader import _signal_passes_quality_filter
    ok, reason = _signal_passes_quality_filter(dict(sig))
    if not ok:
        _set_real_skip(signal_id, f"quality filter: {reason}")
        return None

    # Confidence gate: reject low-confidence signals
    parse_conf = str(sig.get("parse_confidence") or "").lower()
    if REJECT_LOW_CONFIDENCE and parse_conf == "low":
        _set_real_skip(signal_id, "parse_confidence=low")
        return None

    # City whitelist + auto-disabled check
    city_str = str(sig.get("city") or "").lower().strip()
    real_min_bet, _ = _configured_real_bet_range(city_str)
    if remaining < real_min_bet:
        _set_real_skip(
            signal_id,
            f"budget exhausted for city={city_str} "
            f"(remaining=${remaining:.2f}, city min=${real_min_bet:.2f})",
        )
        return None
    if not _city_allowed(city_str):
        _set_real_skip(signal_id, f"city '{city_str}' not allowed (whitelist/paused/auto-disabled)")
        return None
    is_core_city = _is_core_real_city(city_str)

    # Hard edge gate: recovery mode trusts only historically strong cities, and
    # requires stronger edge for cities with recent temperature-bias risk.
    edge_val = float(sig.get("edge") or 0)
    min_edge_required = _required_edge_for_city(city_str)
    if edge_val < min_edge_required:
        _set_real_skip(
            signal_id,
            f"edge {edge_val:.1%} < min {min_edge_required:.0%} "
            f"({'core' if is_core_city else 'standard'} city)",
        )
        return None

    # Avoid stacking correlated bets in the same city while the wallet is small.
    pool_city = await get_pool()
    async with pool_city.acquire() as conn_city:
        same_city_count = await conn_city.fetchval(
            "SELECT COUNT(*) FROM real_orders ro"
            " JOIN signals s ON ro.signal_id = s.id"
            " LEFT JOIN markets m ON ro.market_id = m.market_id"
            " WHERE ro.user_id=$1 AND ro.status IN ('open','filled')"
            " AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)"
            " AND lower(trim(s.city)) = lower(trim($2))",
            REAL_USER_ID, city_str,
        )
    city_position_limit = get_real_city_position_limit(city_str)
    if city_position_limit <= 0:
        _set_real_skip(signal_id, f"city={city_str} is not enabled for real trading")
        return None
    if same_city_count and same_city_count >= city_position_limit:
        _set_real_skip(
            signal_id,
            f"{same_city_count} active position(s) already open for city={city_str}; "
            f"limit={city_position_limit}",
        )
        return None

    # Max open positions cap for real portfolio
    pool3 = await get_pool()
    async with pool3.acquire() as conn3:
        open_count = await conn3.fetchval(
            "SELECT COUNT(*) FROM real_orders ro "
            "LEFT JOIN markets m ON ro.market_id = m.market_id "
            "WHERE ro.user_id=$1 AND ro.status IN ('open','filled') "
            "AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)",
            REAL_USER_ID,
        )
    if open_count >= get_real_max_open_positions():
        _set_real_skip(signal_id, f"open_positions={open_count} >= max={get_real_max_open_positions()}")
        return None

    # Same-date exposure cap: limit correlated risk (heat wave/cold snap hits multiple cities).
    MAX_POSITIONS_PER_DATE = 4
    pool_sd = await get_pool()
    async with pool_sd.acquire() as conn_sd:
        sig_target_date = await conn_sd.fetchval(
            "SELECT target_date FROM signals WHERE id=$1", signal_id
        )
        if sig_target_date:
            same_date_count = await conn_sd.fetchval(
                "SELECT COUNT(*) FROM real_orders ro"
                " JOIN signals s ON ro.signal_id = s.id"
                " LEFT JOIN markets m ON ro.market_id = m.market_id"
                " WHERE ro.user_id=$1 AND ro.status IN ('open','filled')"
                " AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)"
                " AND s.target_date = $2",
                REAL_USER_ID, sig_target_date,
            )
            if same_date_count and same_date_count >= MAX_POSITIONS_PER_DATE:
                _set_real_skip(
                    signal_id,
                    f"{same_date_count} positions already open for {sig_target_date}",
                )
                return None

    # Score-based bet sizing using the live Telegram/dashboard range.
    days_ahead = int(sig.get("days_ahead") or 1)
    size_usd = min(_compute_bet_size(dict(sig), clob_balance=clob_balance), remaining)
    size_usd = round(size_usd, 2)
    if size_usd < real_min_bet:
        _set_real_skip(signal_id, f"size ${size_usd:.2f} < real min ${real_min_bet:.2f}")
        return None

    import json as _json
    token_ids = sig["clob_token_ids"]
    if isinstance(token_ids, str):
        try:
            token_ids = _json.loads(token_ids)
        except Exception:
            token_ids = []
    if not token_ids or len(token_ids) < 2:
        _set_real_skip(signal_id, f"no token_ids for market {sig['market_id']}", level="warning")
        return None

    # YES token = index 0, NO token = index 1
    token_id = token_ids[0] if advice == "BUY_YES" else token_ids[1]
    side = "YES" if advice == "BUY_YES" else "NO"
    # Price: for YES use last_price_yes, for NO use 1 - last_price_yes
    p_yes = float(sig["last_price_yes"] or sig["p_market"] or 0.5)
    market_price = p_yes if advice == "BUY_YES" else (1.0 - p_yes)

    # FAK taker: add slippage to cross the spread, fill immediately
    SLIPPAGE = 0.03
    price = max(0.01, min(0.99, round(market_price + SLIPPAGE, 4)))

    if get_experiment():
        from config import TAKER_FEE
        import math
        p_final = float(sig.get('p_final') or 0)
        net_edge = (1.0 - p_final) - price - TAKER_FEE
        if not math.isfinite(p_final) or not 0 < p_final < 1 or net_edge < 0.10:
            _set_real_skip(signal_id, f'experiment net edge at limit {net_edge:.1%} < 10%')
            return None

    # Entry-price guard. The May 21-26 growth came mostly from the 55-65c bucket;
    # expensive entries are allowed only for core cities with very strong edge.
    if price > MAX_ENTRY_PRICE_REAL:
        _set_real_skip(signal_id, f"entry ${price:.3f} > max ${MAX_ENTRY_PRICE_REAL:.2f}")
        return None
    if price > PREFERRED_ENTRY_PRICE_REAL and (not is_core_city or edge_val < STRONG_EDGE_FOR_EXPENSIVE_ENTRY):
        _set_real_skip(
            signal_id,
            f"expensive entry ${price:.3f} "
            f"requires core city and edge >= {STRONG_EDGE_FOR_EXPENSIVE_ENTRY:.0%} "
            f"(city={city_str}, edge={edge_val:.1%})",
        )
        return None

    # Verify minimum token size: Polymarket requires >= 5 tokens per order.
    # Use create_market_order (USDC amount input) instead of create_order (token size).
    # create_order computes maker_amount as taker*price which causes floating-point
    # USDC values with 3+ decimal places → API 400 "invalid amounts".
    # create_market_order does round_down(usdc, 2) first → always clean 2-decimal USDC.
    POLY_MIN_TOKENS = 5.0
    est_tokens = size_usd / price
    if est_tokens < POLY_MIN_TOKENS:
        min_usd = round(POLY_MIN_TOKENS * price, 2)
        hard_cap = _configured_hard_cap(city_str)
        if min_usd > remaining or min_usd > hard_cap:
            _set_real_skip(
                signal_id,
                f"min order ${min_usd:.2f} ({POLY_MIN_TOKENS} tokens) exceeds "
                f"remaining cash or recovery cap ${hard_cap:.2f}",
            )
            return None
        size_usd = min_usd
        est_tokens = POLY_MIN_TOKENS
    # Recovery mode hard cap: never bet more than the configured max cap.
    hard_cap = _configured_hard_cap(city_str)
    if size_usd > hard_cap:
        _set_real_skip(signal_id, f"size ${size_usd:.2f} > recovery hard cap ${hard_cap:.2f}")
        return None

    # Projected live-risk gate. The live snapshot is refreshed every few minutes,
    # but a single scan can place multiple orders in seconds. Re-check DB active
    # risk including orders already inserted during this batch before sending.
    latest_equity = await _get_latest_live_equity_value()
    if latest_equity > 0:
        risk_cap = min(
            _risk_cap_for_equity(latest_equity),
            _exposure_cap_for_equity(latest_equity),
        )
        active_risk_now = await _get_budget_used()
        projected_risk = active_risk_now + size_usd
        allowed_risk = latest_equity * risk_cap
        if projected_risk > allowed_risk:
            _set_real_skip(
                signal_id,
                f"projected active risk ${projected_risk:.2f} > "
                f"${allowed_risk:.2f} cap ({risk_cap:.0%} of live equity ${latest_equity:.2f})",
                level="warning",
            )
            return None

    market_id = str(sig["market_id"])
    if preview_only:
        return {'preview_only': True, 'signal_id': signal_id, 'market_id': market_id,
                'city': city_str, 'side': side, 'size_usd': size_usd, 'limit_price': price}
    logger.info(
        f"real_trader: placing {advice} FAK ${size_usd:.2f} "
        f"(est. {est_tokens:.2f} tokens @ ${price:.3f}) | "
        f"signal #{signal_id} | "
        f"CLOB=${clob_balance:.2f} remaining=${remaining:.2f}/{budget:.2f}"
    )

    try:
        from py_clob_client_v2.clob_types import MarketOrderArgs, OrderType

        client = _get_clob_client()
        order_args = MarketOrderArgs(
            token_id=token_id,
            price=price,
            amount=size_usd,
            side="BUY",
        )
        signed_order = client.create_market_order(order_args)
        resp = client.post_order(signed_order, OrderType.FAK)

        order_id = None
        if isinstance(resp, dict):
            order_id = resp.get("orderID") or resp.get("order_id") or resp.get("id")
            status = "open" if resp.get("success") or order_id else "failed"
        else:
            status = "failed"

        await _record_order(market_id, token_id, side, size_usd, price, signal_id, order_id, status)
        if order_id:
            logger.info(f"real_trader: order placed #{order_id} status={status}")
        else:
            _last_real_skip_reason = f"order failed: {str(resp)[:120]}"
            logger.warning(f"real_trader: order failed, resp={str(resp)[:200]}")
        return order_id

    except Exception as e:
        global _geoblock_detected
        if "geoblock" in str(e).lower() or (hasattr(e, "status_code") and e.status_code == 403):
            _geoblock_detected = True
            _set_real_skip(signal_id, "GEOBLOCK: proxy blocked by Polymarket", level="warning")
        else:
            _set_real_skip(signal_id, f"exception placing order: {e}", level="error")
        await _record_order(market_id, token_id, side, size_usd, price, signal_id, None, "failed")
        return None


async def open_real_trades_batch(signal_ids: list) -> tuple[int, list, bool, list]:
    """
    Place real orders for a batch of signals.
    Stops when budget is exhausted or geoblock detected.
    Returns (filled_count, filled_order_ids, geoblock_detected, skipped_details).
    """
    global _geoblock_detected
    _geoblock_detected = False

    if not get_real_enabled():
        return 0, [], False, [{"signal_id": sid, "reason": "real trading disabled"} for sid in signal_ids]

    latest_equity = await _get_latest_live_equity_value()
    min_equity = minimum_live_equity(get_experiment())
    if 0 < latest_equity < min_equity:
        reason = (
            f"capital preservation: live equity ${latest_equity:.2f} < "
            f"${min_equity:.2f}; batch blocked"
        )
        return 0, [], False, [{"signal_id": sid, "reason": reason} for sid in signal_ids]
    if latest_equity and latest_equity < LOW_EQUITY_MODE_THRESHOLD:
        max_orders_this_scan = MAX_REAL_ORDERS_PER_SCAN_LOW_EQUITY
    elif latest_equity and latest_equity < MID_EQUITY_MODE_THRESHOLD:
        max_orders_this_scan = MAX_REAL_ORDERS_PER_SCAN_RECOVERY
    else:
        max_orders_this_scan = max(1, get_real_max_open_positions())

    placed_order_ids = []
    skipped_details = []
    for idx, sid in enumerate(signal_ids):
        order_id = await place_real_order(sid)
        if _geoblock_detected:
            logger.warning("real_trader: geoblock detected — stopping batch early")
            skipped_details.append({"signal_id": sid, "reason": _last_real_skip_reason or "geoblock"})
            break
        if order_id:
            placed_order_ids.append(order_id)
            if len(placed_order_ids) >= max_orders_this_scan:
                reason = f"max real orders per scan reached ({max_orders_this_scan})"
                logger.info(f"real_trader: {reason}, stopping batch")
                for remaining_sid in signal_ids[idx + 1:]:
                    skipped_details.append({"signal_id": remaining_sid, "reason": reason})
                break
        else:
            skipped_details.append({"signal_id": sid, "reason": _last_real_skip_reason or "not placed"})
        # Check CLOB cash after each order to stop if nothing left
        clob_bal = await get_clob_balance()
        city_minimums = [
            _configured_real_bet_range(city)[0]
            for city in get_real_allowed_cities()
        ]
        real_min_bet = min(city_minimums) if city_minimums else _configured_real_bet_range()[0]
        if clob_bal >= 0 and clob_bal < real_min_bet:
            logger.info(f"real_trader: CLOB balance exhausted (${clob_bal:.2f}), stopping batch")
            for remaining_sid in signal_ids[idx + 1:]:
                skipped_details.append({"signal_id": remaining_sid, "reason": f"CLOB balance exhausted (${clob_bal:.2f})"})
            break
        elif clob_bal < 0:
            # Fallback to cost-basis check
            spent = await _get_budget_used()
            if spent >= get_real_budget_usd():
                logger.info(f"real_trader: budget cap reached ${spent:.2f}, stopping batch")
                for remaining_sid in signal_ids[idx + 1:]:
                    skipped_details.append({"signal_id": remaining_sid, "reason": f"budget cap reached ${spent:.2f}"})
                break

    # Verify fills via trades API — FAK orders fill and disappear from open_orders immediately.
    # Without this, sync_real_orders_from_clob marks them "cancelled" even when they filled.
    confirmed_ids = []
    if placed_order_ids:
        try:
            import asyncio as _aio
            await _aio.sleep(8)  # CLOB/Data API can lag before exposing confirmed FAK fills
            loop = _aio.get_event_loop()
            client = await loop.run_in_executor(None, _get_clob_client)
            all_trades = await loop.run_in_executor(None, client.get_trades)
            # taker_order_id → actual fill size in USD
            taker_fills = {
                t["taker_order_id"]: round(float(t.get("price", 0)) * float(t.get("size", 0)), 2)
                for t in (all_trades or [])
                if t.get("status") == "CONFIRMED"
            }
            pool = await get_pool()
            async with pool.acquire() as conn:
                for oid in placed_order_ids:
                    if oid in taker_fills:
                        actual_size = taker_fills[oid]
                        confirmed_ids.append(oid)
                        await conn.execute(
                            "UPDATE real_orders SET status='filled', size_usd=$1, updated_at=NOW() "
                            "WHERE relayer_order_id=$2 AND user_id=$3 AND status='open'",
                            actual_size, oid, REAL_USER_ID,
                        )
                    else:
                        logger.info(
                            f"real_trader: order {oid} not yet confirmed by trades API; "
                            "leaving open for repair/sync"
                        )
            logger.info(
                f"real_trader: fill verify — {len(confirmed_ids)}/{len(placed_order_ids)} filled"
            )
        except Exception as e:
            logger.warning(f"real_trader: fill verification error: {e}")
            confirmed_ids = placed_order_ids  # assume filled if verification fails

    opened = len(confirmed_ids)
    if opened:
        logger.info(f"real_trader: batch done — {opened}/{len(signal_ids)} orders filled")
    return opened, confirmed_ids, _geoblock_detected, skipped_details



async def get_clob_balance() -> float:
    """Fetch real USDC balance from Polymarket CLOB (on-chain collateral)."""
    try:
        from py_clob_client_v2.clob_types import BalanceAllowanceParams, AssetType
        import asyncio
        loop = asyncio.get_event_loop()
        client = await loop.run_in_executor(None, _get_clob_client)
        params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL, signature_type=1)
        result = await loop.run_in_executor(None, client.get_balance_allowance, params)
        raw = result.get("balance", "0")
        # Polymarket returns balance in USDC * 10^6
        val = int(raw) / 1e6
        return val
    except Exception as e:
        logger.warning(f"get_clob_balance: {e}")
        return -1.0  # -1 means unavailable



async def get_wallet_balance() -> float:
    """Fetch on-chain USDC balance of the funder wallet on Polygon."""
    import aiohttp
    USDCE = '0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174'
    USDC_NATIVE = '0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359'
    PUSD = '0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB'
    RPCS = [
        'https://polygon-bor-rpc.publicnode.com',
        'https://polygon.drpc.org',
        'https://rpc.ankr.com/polygon',
    ]
    addr = POLY_ADDRESS
    if not addr:
        return -1.0

    def _balance_data(contract: str) -> str:
        return '0x70a08231' + '000000000000000000000000' + addr[2:].lower()

    async def _fetch(session, rpc, contract):
        payload = {'jsonrpc': '2.0', 'method': 'eth_call',
                   'params': [{'to': contract, 'data': _balance_data(contract)}, 'latest'], 'id': 1}
        async with session.post(rpc, json=payload, timeout=aiohttp.ClientTimeout(total=5)) as r:
            data = await r.json(content_type=None)
            res = data.get('result', '')
            if not res or res == '0x':
                return 0.0
            return int(res, 16) / 1e6

    try:
        async with aiohttp.ClientSession() as session:
            for rpc in RPCS:
                try:
                    b1 = await _fetch(session, rpc, USDCE)
                    b2 = await _fetch(session, rpc, USDC_NATIVE)
                    b3 = await _fetch(session, rpc, PUSD)
                    return round(b1 + b2 + b3, 4)
                except Exception:
                    continue
    except Exception as e:
        logger.warning(f'get_wallet_balance: {e}')
    return -1.0


async def get_real_budget_status() -> dict:
    """Return budget usage summary."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT
                COUNT(*) AS total_orders,
                COALESCE(SUM(ro.size_usd) FILTER (
                    WHERE ro.status IN ('open','filled')
                      AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)
                ), 0) AS spent,
                COALESCE(SUM(ro.size_usd) FILTER (
                    WHERE ro.status IN ('open','filled')
                      AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)
                ), 0) AS in_open_orders,
                COALESCE(SUM(ro.size_usd) FILTER (WHERE ro.status = 'failed'), 0) AS failed_usd,
                COALESCE(SUM(ro.pnl_usd) FILTER (WHERE ro.status IN ('resolved_win','resolved_loss')), 0) AS realized_pnl,
                COUNT(*) FILTER (WHERE ro.status = 'resolved_win') AS wins,
                COUNT(*) FILTER (WHERE ro.status = 'resolved_loss') AS losses
               FROM real_orders ro
               LEFT JOIN markets m ON ro.market_id = m.market_id
               WHERE ro.user_id=$1""",
            REAL_USER_ID,
        )
    positions_cost = float(row["spent"])  # cost basis of active positions (informational)
    clob_balance = await get_clob_balance()
    wallet_balance = await get_wallet_balance()
    budget = get_real_budget_usd()
    # remaining = how much cash we can actually deploy right now
    if clob_balance >= 0:
        remaining = min(clob_balance, budget)
    else:
        remaining = max(0.0, budget - positions_cost)
    return {
        "total_orders": int(row["total_orders"]),
        "spent_usd": positions_cost,
        "remaining_usd": remaining,
        "budget_usd": budget,
        "in_open_orders": float(row["in_open_orders"]),
        "failed_usd": float(row["failed_usd"]),
        "realized_pnl": float(row["realized_pnl"]),
        "wins": int(row["wins"]),
        "losses": int(row["losses"]),
        "enabled": get_real_enabled(),
        "clob_balance_usd": clob_balance,
        "wallet_balance_usd": wallet_balance,
    }


async def resolve_real_orders() -> int:
    """Settle filled real_orders whose markets have resolved.

    Joins with the resolutions table (populated by run_reconciliation).
    Marks winning orders as 'resolved_win', losing as 'resolved_loss'.
    Daily weather resolutions can appear at UTC midnight before Polymarket has
    settled the market, so real orders wait for a conservative settlement lag.
    Returns number of orders settled.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT ro.id, ro.side, ro.size_usd, ro.price, r.actual_outcome
               FROM real_orders ro
               JOIN markets m ON ro.market_id = m.market_id
               JOIN resolutions r ON ro.market_id = r.market_id
               WHERE ro.user_id = $1 AND ro.status IN ('filled', 'open')
                 AND r.actual_outcome IN ('YES', 'NO')
                 AND r.source IN (
                     'polymarket_closed_position',
                     'polymarket_gamma'
                 )
                 AND m.end_date IS NOT NULL
                 AND NOW() >= m.end_date + ($2 * INTERVAL '1 hour')""",
            REAL_USER_ID, REAL_SETTLEMENT_LAG_HOURS,
        )
        if not rows:
            return 0
        settled = 0
        for row in rows:
            outcome = row["actual_outcome"]
            won = row["side"] == outcome
            size_usd = float(row["size_usd"])
            entry_price = float(row["price"])
            if won:
                pnl = round(size_usd / entry_price * (1.0 - entry_price), 2)
                new_status = "resolved_win"
            else:
                pnl = round(-size_usd, 2)
                new_status = "resolved_loss"
            await conn.execute(
                """UPDATE real_orders
                   SET status=$1, outcome=$2, pnl_usd=$3, resolved_at=NOW(), updated_at=NOW()
                   WHERE id=$4""",
                new_status, outcome, pnl, row["id"],
            )
            settled += 1
        if settled:
            logger.info(f"resolve_real_orders: settled {settled} real orders")
    return settled



async def settle_stale_real_orders_by_price() -> int:
    """Legacy fallback now requires official finality, never a cached quote."""
    from services.official_real_reconciler import reconcile_real_orders_from_polymarket
    result = await reconcile_real_orders_from_polymarket()
    return int(result.get("changed", 0))


async def repair_premature_resolved_live_orders() -> int:
    """Reopen DB-resolved real orders that Polymarket still shows as live.

    This prevents paper PnL from appearing before real settlement. The repair is
    intentionally conservative: it only touches resolved rows whose market title
    is present in live Polymarket positions with currentValue > 0 and
    redeemable=false.
    """
    if not POLY_ADDRESS:
        return 0
    try:
        import aiohttp
        from data.polymarket_data_v2 import fetch_positions
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            positions = await fetch_positions(session, POLY_ADDRESS)
        live_titles = [
            str(p.get("title") or "")
            for p in positions
            if str(p.get("title") or "")
            and float(p.get("currentValue", 0) or 0) > 0
            and not bool(p.get("redeemable"))
        ]
        if not live_titles:
            return 0

        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                UPDATE real_orders ro
                SET status='filled',
                    outcome=NULL,
                    pnl_usd=NULL,
                    resolved_at=NULL,
                    updated_at=NOW()
                FROM markets m
                WHERE m.market_id = ro.market_id
                  AND ro.user_id = $1
                  AND ro.status IN ('resolved_win','resolved_loss')
                  AND m.title = ANY($2::text[])
                RETURNING ro.id, m.title
                """,
                REAL_USER_ID, live_titles,
            )
        if rows:
            logger.warning(
                "repair_premature_resolved_live_orders: reopened "
                f"{len(rows)} still-live orders: "
                + ", ".join(str(r["id"]) for r in rows[:10])
            )
        return len(rows)
    except Exception as exc:
        logger.warning(f"repair_premature_resolved_live_orders failed: {exc}")
        return 0


async def repair_cancelled_real_orders() -> int:
    """
    Retroactive fix: find cancelled orders in DB that actually filled on CLOB.
    FAK orders get sync-marked as 'cancelled' even when they created on-chain positions.
    Uses trades API to find confirmed fills and restores them to 'filled' status.
    Safe to call multiple times — touches 'cancelled' and 'failed' rows.
    """
    if not POLY_PRIVATE_KEY or not POLY_API_KEY:
        return 0
    try:
        import asyncio as _aio
        client = _get_clob_client()
        all_trades = await _aio.get_event_loop().run_in_executor(None, client.get_trades)
        if not all_trades:
            return 0
        confirmed_fills = {
            t["taker_order_id"]: round(float(t.get("price", 0)) * float(t.get("size", 0)), 2)
            for t in all_trades
            if t.get("status") == "CONFIRMED"
        }
        if not confirmed_fills:
            return 0
        pool = await get_pool()
        fixed = 0
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, relayer_order_id, size_usd, status FROM real_orders "
                "WHERE user_id=$1 AND status IN ('cancelled', 'failed') AND relayer_order_id IS NOT NULL "
                "ORDER BY created_at DESC",
                REAL_USER_ID,
            )
            for row in rows:
                oid = row["relayer_order_id"]
                if oid in confirmed_fills:
                    actual_size = confirmed_fills[oid]
                    prev_status = row['status']
                    await conn.execute(
                        "UPDATE real_orders SET status='filled', size_usd=$1, updated_at=NOW() WHERE id=$2",
                        actual_size, row["id"],
                    )
                    logger.info(
                        f"repair: {row['id']} {prev_status}→filled, actual=${actual_size:.2f} (was ${float(row['size_usd']):.2f})"
                    )
                    fixed += 1
        if fixed:
            logger.info(f"repair_cancelled_real_orders: fixed {fixed} orders (cancelled+failed)")
        return fixed
    except Exception as e:
        logger.error(f"repair_cancelled_real_orders: {e}")
        return 0


async def sync_real_orders_from_clob() -> int:
    """Sync CLOB open orders into real_orders table."""
    if not POLY_PRIVATE_KEY or not POLY_API_KEY:
        return 0
    try:
        import asyncio as _aio, json as _json
        client = _get_clob_client()
        orders = client.get_open_orders()
        # Also get all trades to identify filled FAK orders
        # (FAK orders disappear from open_orders immediately after fill)
        all_trades = await _aio.get_event_loop().run_in_executor(None, client.get_trades)
        confirmed_taker_fills = {
            t["taker_order_id"]: round(float(t.get("price", 0)) * float(t.get("size", 0)), 2)
            for t in (all_trades or [])
            if t.get("status") == "CONFIRMED"
        }

        pool = await get_pool()
        inserted = 0
        async with pool.acquire() as conn:
            mrows = await conn.fetch("SELECT market_id, clob_token_ids FROM markets WHERE clob_token_ids IS NOT NULL")
            token_to_market = {}
            for r in mrows:
                try:
                    tids = _json.loads(r["clob_token_ids"]) if isinstance(r["clob_token_ids"], str) else r["clob_token_ids"]
                    for tid in (tids or []):
                        token_to_market[str(tid)] = str(r["market_id"])
                except Exception:
                    pass
            existing = {row[0] for row in await conn.fetch("SELECT relayer_order_id FROM real_orders WHERE relayer_order_id IS NOT NULL")}
            for o in (orders or []):
                order_id = o.get("id", "")
                if not order_id or order_id in existing:
                    continue
                status_raw = o.get("status", "").upper()
                status = "open" if status_raw in ("LIVE", "OPEN") else status_raw.lower()
                token_id = str(o.get("asset_id", ""))
                market_id = token_to_market.get(token_id)
                side = o.get("side", "BUY")
                price = float(o.get("price", 0))
                size_tokens = float(o.get("original_size", 0))
                size_usd = round(price * size_tokens, 2)
                sql = ("INSERT INTO real_orders(user_id, market_id, token_id, side, size_usd, price, relayer_order_id, status) "
                        "VALUES(" + chr(36) + "1," + chr(36) + "2," + chr(36) + "3," + chr(36) + "4," + chr(36) + "5," + chr(36) + "6," + chr(36) + "7," + chr(36) + "8) ON CONFLICT DO NOTHING")
                await conn.execute(sql, REAL_USER_ID, market_id, token_id, side, size_usd, price, order_id, status)
                inserted += 1
            clob_ids = {o.get("id") for o in (orders or [])}
            sql2 = "SELECT id, relayer_order_id FROM real_orders WHERE status='open' AND relayer_order_id IS NOT NULL AND user_id=" + chr(36) + "1"
            db_open = await conn.fetch(sql2, REAL_USER_ID)
            for row in db_open:
                if row["relayer_order_id"] not in clob_ids:
                    oid = row["relayer_order_id"]
                    # Check trades first — FAK orders show up as confirmed taker trades when filled
                    if oid in confirmed_taker_fills:
                        new_status = "filled"
                        actual_size = confirmed_taker_fills[oid]
                        await conn.execute(
                            "UPDATE real_orders SET status=$1, size_usd=$2, updated_at=NOW() WHERE id=$3",
                            new_status, actual_size, row["id"],
                        )
                    else:
                        # Fallback: get_order for GTC/non-FAK orders
                        try:
                            detail = await _aio.get_event_loop().run_in_executor(
                                None, lambda o=oid: client.get_order(o)
                            )
                            status_raw = (detail.get("status", "") if detail else "").upper()
                            if status_raw in ("MATCHED", "FILLED"):
                                new_status = "filled"
                            else:
                                new_status = "cancelled"
                        except Exception as exc:
                            logger.warning(f"sync_real_orders: get_order failed for {oid}: {exc}")
                            new_status = "cancelled"
                        await conn.execute(
                            "UPDATE real_orders SET status=$1, updated_at=NOW() WHERE id=$2",
                            new_status, row["id"],
                        )
        return inserted
    except Exception as e:
        logger.warning(f"sync_real_orders_from_clob: {e}")
        return 0


async def cancel_stale_open_orders(max_age_minutes: int = 60) -> int:
    """
    Cancel CLOB limit orders that have been open longer than max_age_minutes
    without any fill. Returns count of cancelled orders.
    """
    if not POLY_PRIVATE_KEY or not POLY_API_KEY:
        return 0
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            stale = await conn.fetch(
                """SELECT id, relayer_order_id, market_id, size_usd
                   FROM real_orders
                   WHERE user_id = $1
                     AND status = 'open'
                     AND relayer_order_id IS NOT NULL
                     AND created_at < NOW() - ($2 * INTERVAL '1 minute')
                """,
                REAL_USER_ID,
                max_age_minutes,
            )

        if not stale:
            return 0

        import asyncio as _aio
        client = _get_clob_client()
        loop = _aio.get_event_loop()

        # Check trades first — FAK orders that filled show as confirmed trades,
        # so we should mark them 'filled' not 'cancelled'
        all_trades = await loop.run_in_executor(None, client.get_trades)
        confirmed_taker_fills = {
            t["taker_order_id"]: round(float(t.get("price", 0)) * float(t.get("size", 0)), 2)
            for t in (all_trades or [])
            if t.get("status") == "CONFIRMED"
        }

        truly_stale = []
        filled_rows = []
        for row in stale:
            oid = row["relayer_order_id"]
            if oid in confirmed_taker_fills:
                filled_rows.append((row["id"], confirmed_taker_fills[oid]))
            else:
                truly_stale.append(row)

        # Restore confirmed fills
        if filled_rows:
            async with pool.acquire() as conn:
                for db_id, actual_size in filled_rows:
                    await conn.execute(
                        "UPDATE real_orders SET status='filled', size_usd=$1, updated_at=NOW() WHERE id=$2",
                        actual_size, db_id,
                    )
            logger.info(f"cancel_stale_open_orders: rescued {len(filled_rows)} filled FAK orders from stale list")

        if not truly_stale:
            return 0

        order_ids = [row["relayer_order_id"] for row in truly_stale]
        db_ids = [row["id"] for row in truly_stale]

        resp = await loop.run_in_executor(None, lambda: client.cancel_orders(order_ids))
        logger.info(f"cancel_stale_open_orders: cancelled {len(order_ids)} orders (>{max_age_minutes}min): {resp}")

        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE real_orders SET status='cancelled', updated_at=NOW() WHERE id = ANY($1)",
                db_ids,
            )

        for row in truly_stale:
            logger.info(
                f"Stale order cancelled: id={row['id']} relayer={row['relayer_order_id']} "
                f"market={row['market_id']} size=${row['size_usd']}"
            )

        return len(order_ids)
    except Exception as exc:
        logger.warning(f"cancel_stale_open_orders error: {exc}")
        return 0


STOP_LOSS_THRESHOLD = 0.70  # exit if adverse side crosses 70%


async def run_stop_loss_check(bot=None) -> int:
    """
    Scan filled real positions. If the adverse side (market is >80% confident
    against us) — sell the tokens back via CLOB and mark as stop_loss.
    Returns number of positions closed.
    """
    if not get_real_enabled() or not POLY_PRIVATE_KEY or not POLY_API_KEY:
        return 0
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT ro.id, ro.market_id, ro.token_id, ro.side,
                          ro.size_usd, ro.price, ro.stop_loss_attempts,
                          m.last_price_yes, m.last_price_no, m.title, m.slug
                   FROM real_orders ro
                   LEFT JOIN markets m ON ro.market_id = m.market_id
                   WHERE ro.user_id = $1 AND ro.status = 'filled'""",
                REAL_USER_ID,
            )

        if not rows:
            return 0

        closed = 0
        for row in rows:
            order_id = row["id"]
            side = str(row["side"] or "")
            last_yes = float(row["last_price_yes"] or 0.5)
            last_no = float(row["last_price_no"] or 0.5)

            adverse_price = last_yes if side == "NO" else last_no
            our_price = last_no if side == "NO" else last_yes

            if adverse_price <= STOP_LOSS_THRESHOLD:
                continue

            size_usd = float(row["size_usd"])
            entry_price = float(row["price"])
            token_id = str(row["token_id"] or "")
            market_id = str(row["market_id"] or "")
            title = str(row["title"] or market_id)
            slug = str(row["slug"] or "")
            market_url = f"https://polymarket.com/event/{slug}" if slug else ""

            tokens_held = round(size_usd / entry_price, 2)
            sell_price = max(0.01, round(our_price * 0.97, 4))

            # If our tokens are worth almost nothing — skip CLOB sell, record full loss directly
            WORTHLESS_THRESHOLD = 0.03
            if our_price <= WORTHLESS_THRESHOLD:
                pnl = round(-size_usd, 2)
                logger.warning(
                    f"STOP-LOSS (worthless): order #{order_id} {side} in {market_id} | "
                    f"adverse={adverse_price:.1%}, our_price={our_price:.3f} — writing off full loss"
                )
                pool2 = await get_pool()
                async with pool2.acquire() as conn2:
                    await conn2.execute(
                        """UPDATE real_orders
                           SET status='stop_loss', pnl_usd=$1, resolved_at=NOW(), updated_at=NOW()
                           WHERE id=$2""",
                        pnl, order_id,
                    )
                closed += 1
                if bot:
                    from config import ADMIN_IDS
                    msg = (
                        f"🛑 Stop-loss (списание)\n"
                        f"<b>{title}</b>\n"
                        f"Держали: {side} | Вход: {entry_price:.3f} | Цена: ~{our_price:.3f}\n"
                        f"Рынок против нас: {adverse_price:.0%} | PnL: {pnl:+.2f} USDC"
                        + (f'\n<a href="{market_url}">Открыть рынок</a>' if market_url else "")
                    )
                    for uid in ADMIN_IDS:
                        try:
                            await bot.send_message(uid, msg, parse_mode="HTML")
                        except Exception:
                            pass
                continue

            logger.warning(
                f"STOP-LOSS triggered: order #{order_id} {side} in {market_id} | "
                f"adverse={adverse_price:.1%} > {STOP_LOSS_THRESHOLD:.0%} | "
                f"selling {tokens_held} tokens @ {sell_price:.3f} (GTC)"
            )

            try:
                import asyncio as _aio
                from py_clob_client_v2.clob_types import OrderArgs, OrderType

                loop = _aio.get_event_loop()
                client = await loop.run_in_executor(None, _get_clob_client)
                order_args = OrderArgs(
                    token_id=token_id,
                    price=sell_price,
                    size=tokens_held,
                    side="SELL",
                )
                signed_order = await loop.run_in_executor(
                    None, lambda: client.create_order(order_args)
                )
                resp = await loop.run_in_executor(
                    None, lambda: client.post_order(signed_order, OrderType.GTC)
                )

                sell_order_id = None
                if isinstance(resp, dict):
                    sell_order_id = (
                        resp.get("orderID") or resp.get("order_id") or resp.get("id")
                    )

                proceeds = round(tokens_held * sell_price, 2)
                pnl = round(proceeds - size_usd, 2)

                pool2 = await get_pool()
                async with pool2.acquire() as conn2:
                    await conn2.execute(
                        """UPDATE real_orders
                           SET status='stop_loss', pnl_usd=$1, resolved_at=NOW(), updated_at=NOW()
                           WHERE id=$2""",
                        pnl, order_id,
                    )

                closed += 1
                logger.info(
                    f"STOP-LOSS: GTC sell placed #{order_id}, sell_order={sell_order_id}, pnl={pnl:+.2f}"
                )

                if bot:
                    from config import ADMIN_IDS
                    msg = (
                        f"🛑 Stop-loss сработал\n"
                        f"<b>{title}</b>\n"
                        f"Держали: {side} | Вход: {entry_price:.3f} | Сейчас: {our_price:.3f}\n"
                        f"Рынок против нас: {adverse_price:.0%} | Продаём {tokens_held} токенов @ {sell_price:.3f}\n"
                        f"PnL (ожидаемый): {pnl:+.2f} USDC"
                        + (f'\n<a href="{market_url}">Открыть рынок</a>' if market_url else "")
                    )
                    for uid in ADMIN_IDS:
                        try:
                            await bot.send_message(uid, msg, parse_mode="HTML")
                        except Exception:
                            pass

            except Exception as exc:
                logger.error(f"STOP-LOSS: sell failed for order #{order_id}: {exc}")
                attempts = int(row.get("stop_loss_attempts", 0)) + 1
                pool2 = await get_pool()
                async with pool2.acquire() as conn2:
                    if attempts >= 5:
                        # After 5 failed sell attempts, write off as full loss to stop infinite retry
                        pnl = round(-size_usd, 2)
                        logger.warning(
                            f"STOP-LOSS: {attempts} sell failures for order #{order_id} — writing off ${pnl:.2f}"
                        )
                        await conn2.execute(
                            """UPDATE real_orders
                               SET status='stop_loss', pnl_usd=$1, resolved_at=NOW(),
                                   updated_at=NOW(), stop_loss_attempts=$2
                               WHERE id=$3""",
                            pnl, attempts, order_id,
                        )
                        closed += 1
                    else:
                        await conn2.execute(
                            "UPDATE real_orders SET stop_loss_attempts=$1, updated_at=NOW() WHERE id=$2",
                            attempts, order_id,
                        )

        return closed
    except Exception as exc:
        logger.error(f"run_stop_loss_check failed: {exc}")
        return 0
