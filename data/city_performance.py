"""
City performance tracking: auto-disable/enable cities based on historical stats.
Reads real_orders + signals. Persists auto-disabled list to bot_settings.json.
"""
from loguru import logger
from db.database import get_pool
from data.bot_settings import get_bot_settings, save_bot_settings

# Auto-disable thresholds
DISABLE_WINRATE = 0.45
DISABLE_PF = 1.0
# Auto-enable for weight boost
ENABLE_WINRATE = 0.60
ENABLE_PF = 1.5
MIN_TRADES = 5  # minimum resolved trades to make any decision
RECENT_AUDIT_DAYS = 14
RECENT_DISABLE_MIN_TRADES = 5
RECENT_ENABLE_MIN_TRADES = 3
RECENT_DISABLE_MIN_LOSSES = 3
RECENT_DISABLE_LOSS_RATE = 0.50

_AUTO_KEY = "real_auto_disabled_cities"
_PAUSED_KEY = "real_paused_cities"
_RECOVERY_KEY = "real_recovery_mode"
_RECOVERY_MAX_BET_KEY = "real_recovery_max_bet_usd"
_RECOVERY_GOAL_KEY = "real_goal_usd"


async def get_all_city_stats() -> dict:
    """City → {total, wins, losses, stop_losses, winrate, pnl, profit_factor, avg_edge, avg_price}."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT
                LOWER(TRIM(s.city)) as city,
                COUNT(*) as total,
                COUNT(CASE WHEN ro.status='resolved_win' THEN 1 END) as wins,
                COUNT(CASE WHEN ro.status='resolved_loss' THEN 1 END) as losses,
                COUNT(CASE WHEN ro.status='stop_loss' THEN 1 END) as stop_losses,
                COALESCE(SUM(ro.pnl_usd), 0)::float as total_pnl,
                COALESCE(AVG(CAST(s.edge AS float)), 0)::float as avg_edge,
                COALESCE(AVG(CAST(ro.price AS float)), 0)::float as avg_price,
                COALESCE(SUM(CASE WHEN ro.pnl_usd > 0 THEN ro.pnl_usd ELSE 0 END), 0)::float as gross_win,
                COALESCE(SUM(CASE WHEN ro.pnl_usd <= 0 THEN ABS(ro.pnl_usd) ELSE 0 END), 0)::float as gross_loss
            FROM real_orders ro
            JOIN signals s ON ro.signal_id = s.id
            WHERE ro.status IN ('resolved_win', 'resolved_loss', 'stop_loss')
              AND s.city IS NOT NULL
            GROUP BY LOWER(TRIM(s.city))
        """)

    stats = {}
    for row in rows:
        city = row["city"]
        total = int(row["total"])
        wins = int(row["wins"])
        losses = int(row["losses"])
        resolved_binary = wins + losses
        winrate = wins / resolved_binary if resolved_binary > 0 else 0.0
        gw = float(row["gross_win"])
        gl = float(row["gross_loss"])
        pf = gw / gl if gl > 0 else (10.0 if gw > 0 else 0.0)
        stats[city] = {
            "total": total,
            "wins": wins,
            "losses": losses,
            "stop_losses": int(row["stop_losses"]),
            "winrate": round(winrate, 4),
            "pnl": round(float(row["total_pnl"]), 2),
            "profit_factor": round(pf, 3),
            "avg_edge": round(float(row["avg_edge"]), 4),
            "avg_price": round(float(row["avg_price"]), 3),
        }
    return stats


async def get_recent_city_stats(days: int = RECENT_AUDIT_DAYS) -> dict:
    """Recent city stats used as a safety gate before auto-enabling real trading."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT
                LOWER(TRIM(s.city)) as city,
                COUNT(*) as total,
                COUNT(CASE WHEN ro.status='resolved_win' THEN 1 END) as wins,
                COUNT(CASE WHEN ro.status IN ('resolved_loss', 'stop_loss') THEN 1 END) as losses,
                COALESCE(SUM(ro.pnl_usd), 0)::float as total_pnl
            FROM real_orders ro
            JOIN signals s ON ro.signal_id = s.id
            WHERE ro.status IN ('resolved_win', 'resolved_loss', 'stop_loss')
              AND s.city IS NOT NULL
              AND ro.created_at >= NOW() - ($1::int * INTERVAL '1 day')
            GROUP BY LOWER(TRIM(s.city))
        """, int(days))

    return {
        row["city"]: {
            "total": int(row["total"]),
            "wins": int(row["wins"]),
            "losses": int(row["losses"]),
            "pnl": round(float(row["total_pnl"]), 2),
        }
        for row in rows
    }


def get_auto_disabled_cities() -> set:
    return set(c.lower().strip() for c in get_bot_settings().get(_AUTO_KEY, []))


def set_auto_disabled_cities(cities: set) -> None:
    s = get_bot_settings()
    s[_AUTO_KEY] = sorted(c.lower().strip() for c in cities)
    save_bot_settings(s)


def is_recovery_mode() -> bool:
    """Recovery mode: capital < goal. Enforces max bet cap."""
    from data.bot_settings import get_real_goal_usd
    import json, os
    cache = os.path.join(os.path.dirname(__file__), '..', 'balance_cache.json')
    try:
        with open(cache) as f:
            data = json.load(f)
        clob = float(data.get("clob_balance", 0))
        pos = float(data.get("positions_value", 0))
        total = clob + pos
    except Exception:
        total = 0.0
    goal = get_real_goal_usd()
    return total < goal


def get_recovery_max_bet() -> float:
    s = get_bot_settings()
    return float(s.get(_RECOVERY_MAX_BET_KEY, 3.5))


async def run_city_audit() -> dict:
    """
    Audit all cities. Auto-disable if WR<45% or PF<1 or PnL<0.
    Returns changes summary.
    """
    stats = await get_all_city_stats()
    recent_stats = await get_recent_city_stats()
    paused_cities = set(c.lower().strip() for c in get_bot_settings().get(_PAUSED_KEY, []))
    auto_disabled = get_auto_disabled_cities()
    newly_disabled, newly_enabled = set(), set()

    for city, s in stats.items():
        if s["total"] < MIN_TRADES:
            continue
        wr, pf, pnl, total = s["winrate"], s["profit_factor"], s["pnl"], s["total"]
        recent = recent_stats.get(city, {})
        recent_total = int(recent.get("total", 0))
        recent_losses = int(recent.get("losses", 0))
        recent_pnl = float(recent.get("pnl", 0))
        recent_should_disable = should_disable_for_recent_window(
            recent_total=recent_total,
            recent_losses=recent_losses,
            recent_pnl=recent_pnl,
        )
        should_disable = (
            (wr < DISABLE_WINRATE)
            or (pf < DISABLE_PF)
            or (pnl < 0 and total >= 5)
            or recent_should_disable
        )

        if should_disable and city not in auto_disabled:
            auto_disabled.add(city)
            newly_disabled.add(city)
            reason = "recent" if recent_should_disable else "all_time"
            logger.warning(
                f"city_audit: AUTO-DISABLE {city} reason={reason} WR={wr:.0%} "
                f"PF={pf:.2f} PnL={pnl:.2f} recent={recent_total}/{recent_losses} "
                f"recent_pnl={recent_pnl:.2f}"
            )
        elif not should_disable and city in auto_disabled:
            has_recent_enable_proof = should_reenable_city(
                winrate=wr,
                profit_factor=pf,
                pnl=pnl,
                recent_total=recent_total,
                recent_losses=recent_losses,
                recent_pnl=recent_pnl,
            )
            if city in paused_cities or not has_recent_enable_proof:
                logger.info(
                    f"city_audit: KEEP-DISABLED {city} WR={wr:.0%} PF={pf:.2f} "
                    f"PnL={pnl:.2f} recent={recent_total}/{recent_losses} "
                    f"recent_pnl={recent_pnl:.2f} paused={city in paused_cities}"
                )
                continue
            auto_disabled.discard(city)
            newly_enabled.add(city)
            logger.info(f"city_audit: AUTO-ENABLE {city} WR={wr:.0%} PF={pf:.2f} PnL={pnl:.2f}")

    set_auto_disabled_cities(auto_disabled)
    return {
        "total_cities": len(stats),
        "auto_disabled": sorted(auto_disabled),
        "newly_disabled": sorted(newly_disabled),
        "newly_enabled": sorted(newly_enabled),
        "stats": stats,
    }


def should_disable_for_recent_window(
    *, recent_total: int, recent_losses: int, recent_pnl: float
) -> bool:
    """Return True only for a sustained, losing recent city regime.

    Two losses are a review signal, not a trading halt.  A city is disabled by
    the recent window only when at least five trades are available, the window
    is net negative, and losses are both numerous and at least half the sample.
    This keeps a profitable probabilistic strategy running through an ordinary
    short losing streak while still stopping genuine deterioration.
    """
    if recent_total < RECENT_DISABLE_MIN_TRADES or recent_pnl >= 0:
        return False
    loss_rate = recent_losses / recent_total if recent_total else 0.0
    return (
        recent_losses >= RECENT_DISABLE_MIN_LOSSES
        and loss_rate >= RECENT_DISABLE_LOSS_RATE
    )


def should_reenable_city(
    *,
    winrate: float,
    profit_factor: float,
    pnl: float,
    recent_total: int,
    recent_losses: int,
    recent_pnl: float,
) -> bool:
    """Allow recovery from an obsolete auto-disable without requiring 3/3 wins."""
    recent_ok = (
        recent_total >= RECENT_ENABLE_MIN_TRADES
        and recent_pnl >= 0
        and recent_losses / recent_total < RECENT_DISABLE_LOSS_RATE
    )
    strong_history = winrate >= 0.70 and profit_factor >= ENABLE_PF and pnl > 0
    return recent_ok or strong_history


def get_city_weight(city: str, stats: dict | None = None) -> float:
    """Weight multiplier: 0.0=disabled, 0.5–1.5 scale based on WR+PF."""
    c = city.lower().strip()
    if c in get_auto_disabled_cities():
        return 0.0
    if stats is None:
        return 1.0
    s = stats.get(c)
    if not s or s["total"] < MIN_TRADES:
        return 1.0  # neutral for unknown cities
    wr, pf = s["winrate"], s["profit_factor"]
    if wr >= 0.90 and pf >= 2.0:
        return 1.5
    if wr >= ENABLE_WINRATE and pf >= ENABLE_PF:
        return 1.3
    if wr >= 0.80 and pf >= 1.2:
        return 1.2
    if wr >= 0.70 and pf >= 1.0:
        return 1.1
    if wr < 0.50 or pf < 1.0:
        return 0.7
    return 1.0


def compute_bet_score(
    city: str,
    edge: float,
    parse_confidence: str,
    source_spread_c: float,
    n_models: int,
    city_stats: dict | None = None,
) -> float:
    """
    Composite score [0.0, 1.0] for bet sizing.
    Weights: city WR 35%, city PF 20%, edge 25%, signal confidence 10%, spread/models 10%.
    """
    if city_stats:
        s = city_stats.get(city.lower().strip(), {})
        if s and s.get("total", 0) >= MIN_TRADES:
            wr_score = s["winrate"]
            pf_score = min(s["profit_factor"] / 4.0, 1.0)
        else:
            wr_score, pf_score = 0.75, 0.5
    else:
        wr_score, pf_score = 0.75, 0.5

    # Edge: 12% → 0.0, 30% → 1.0
    edge_score = max(0.0, min((edge - 0.12) / 0.18, 1.0))

    # Confidence
    conf_map = {"high": 1.0, "medium": 0.6, "low": 0.2}
    conf_score = conf_map.get(str(parse_confidence or "").lower(), 0.5)

    # Forecast spread quality
    sc = float(source_spread_c or 0)
    if sc < 1.0:
        spread_score = 1.0
    elif sc < 2.0:
        spread_score = 0.8
    elif sc < 3.5:
        spread_score = 0.6
    else:
        spread_score = 0.3

    model_score = min(int(n_models or 0) / 8.0, 1.0)

    score = (
        wr_score * 0.35 +
        pf_score * 0.20 +
        edge_score * 0.25 +
        conf_score * 0.10 +
        spread_score * 0.05 +
        model_score * 0.05
    )
    return round(max(0.0, min(1.0, score)), 4)


def score_to_bet_usd(score: float, min_bet: float = 1.0, max_bet: float = 3.0) -> float:
    """Convert score [0,1] → bet size USD."""
    return round(min_bet + (max_bet - min_bet) * score, 2)
