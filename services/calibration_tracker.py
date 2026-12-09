"""
Calibration tracker for system-managed paper trades and model metrics.

This module keeps a separate ledger from user paper trading so we can
continuously answer: "If we had taken this signal, what would have happened?"
"""
from datetime import timedelta
from typing import Optional

from loguru import logger

from config import (
    CALIBRATION_ENABLED,
    CALIBRATION_MAX_STAKE_USD,
    CALIBRATION_MIN_EDGE,
    CALIBRATION_MIN_STAKE_USD,
)
from data.weather_api import detect_market_type, extract_temp_range
from db.database import get_pool
from db.repo.portfolio_repo import close_trade


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _safe_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def determine_binary_outcome(title: str, actual_temp_c: Optional[float]) -> Optional[str]:
    """
    Convert a resolved temperature into the binary YES/NO outcome used by Polymarket.

    For interval markets we use lower-inclusive / upper-exclusive semantics so
    adjacent bins do not overlap.
    """
    if actual_temp_c is None:
        return None

    bounds = extract_temp_range(title or "")
    if bounds is None:
        return None

    lower, upper = bounds
    market_type = detect_market_type(title or "")

    if lower is None and upper is not None:
        return "YES" if actual_temp_c < upper else "NO"
    if upper is None and lower is not None:
        return "YES" if actual_temp_c >= lower else "NO"
    if lower is not None and upper is not None:
        if market_type in {"max_temp", "min_temp", "range_temp"}:
            return "YES" if lower <= actual_temp_c < upper else "NO"
    return None


def compute_binary_pnl(side: str, entry_price: float, stake_usd: float, actual_outcome: str) -> float:
    if not 0 < entry_price < 1:
        return 0.0

    if actual_outcome == side:
        return round(stake_usd * (1.0 / entry_price - 1.0), 2)
    return round(-stake_usd, 2)


async def register_signal_for_calibration(signal_id: int) -> Optional[int]:
    """
    Open one system-managed calibration trade for a market the first time we see
    a qualifying BUY signal. Additional signals on the same market are still
    stored in `signals`, but they don't create duplicate open paper positions.
    """
    if not CALIBRATION_ENABLED:
        return None

    pool = await get_pool()
    async with pool.acquire() as conn:
        sig = await conn.fetchrow(
            """
            SELECT
                s.id AS signal_id,
                s.market_id,
                s.advice,
                s.p_market,
                s.p_model,
                s.p_final,
                s.edge,
                s.position_usd,
                s.execution_quality,
                m.title,
                m.end_date
            FROM signals s
            JOIN markets m ON m.market_id = s.market_id
            WHERE s.id = $1
            """,
            signal_id,
        )
        if not sig:
            return None

        advice = sig["advice"]
        edge = abs(_safe_float(sig["edge"]))
        if advice not in ("BUY_YES", "BUY_NO") or edge < CALIBRATION_MIN_EDGE:
            return None

        # Only track signals that would qualify for demo trading (full/good execution).
        # This aligns calibration metrics with live demo — avoids measuring thin/wide signals.
        exec_quality = str(sig.get("execution_quality") or "")
        if exec_quality not in ("full", "good"):
            return None

        p_market_yes = _safe_float(sig["p_market"])
        if not 0 < p_market_yes < 1:
            return None

        # Skip markets where the crowd is already very confident (>92% or <8%).
        # These produce unrealistically cheap contracts (entry_price < 0.08) that
        # inflate ROI by 10-100x when they win — same filter as demo_trader.
        if p_market_yes >= 0.92 or p_market_yes <= 0.08:
            return None

        side = "YES" if advice == "BUY_YES" else "NO"
        entry_price = p_market_yes if side == "YES" else 1.0 - p_market_yes
        # Hard floor: never trade contracts cheaper than 5 cents (200x leverage is unrealistic)
        if entry_price < 0.05:
            return None
        if not 0 < entry_price < 1:
            return None

        recommended_stake = _safe_float(sig["position_usd"], CALIBRATION_MIN_STAKE_USD)
        stake_usd = round(
            _clamp(recommended_stake, CALIBRATION_MIN_STAKE_USD, CALIBRATION_MAX_STAKE_USD),
            2,
        )

        row = await conn.fetchrow(
            """
            INSERT INTO calibration_trades (
                signal_id, market_id, side, stake_usd, entry_price,
                p_market, p_model, p_final, edge
            )
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
            ON CONFLICT DO NOTHING
            RETURNING id
            """,
            sig["signal_id"],
            sig["market_id"],
            side,
            stake_usd,
            entry_price,
            sig["p_market"],
            sig["p_model"],
            sig["p_final"],
            sig["edge"],
        )

    if row:
        logger.info(
            f"Calibration trade opened: market={sig['market_id']} side={side} "
            f"stake=${stake_usd:.2f} entry={entry_price:.3f}"
        )
        return int(row["id"])
    return None


async def settle_calibration_trades(
    market_id: str,
    actual_temp_c: Optional[float],
    actual_outcome: Optional[str],
    source: str,
) -> int:
    from services.official_outcomes import OFFICIAL_SOURCES
    if actual_outcome not in {"YES", "NO"} or source not in OFFICIAL_SOURCES:
        return 0

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, side, stake_usd, entry_price
            FROM calibration_trades
            WHERE market_id = $1 AND status = 'open'
            """,
            market_id,
        )
        if not rows:
            return 0

        resolved_side_price = 1.0
        settled = 0
        for row in rows:
            stake_usd = _safe_float(row["stake_usd"])
            entry_price = _safe_float(row["entry_price"])
            pnl = compute_binary_pnl(row["side"], entry_price, stake_usd, actual_outcome)
            roi_pct = round((pnl / stake_usd) * 100.0, 4) if stake_usd else 0.0

            await conn.execute(
                """
                UPDATE calibration_trades
                SET status='closed',
                    actual_temp_c=$2,
                    actual_outcome=$3,
                    exit_price=$4,
                    pnl=$5,
                    roi_pct=$6,
                    source=$7,
                    resolved_at=NOW()
                WHERE id=$1
                """,
                row["id"],
                actual_temp_c,
                actual_outcome,
                resolved_side_price if row["side"] == actual_outcome else 0.0,
                pnl,
                roi_pct,
                source,
            )
            settled += 1

    return settled


async def settle_user_paper_trades(market_id: str, actual_outcome: Optional[str]) -> int:
    if actual_outcome not in {"YES", "NO"}:
        return 0

    pool = await get_pool()
    async with pool.acquire() as conn:
        official = await conn.fetchval(
            "SELECT actual_outcome FROM resolutions WHERE market_id=$1 "
            "AND source IN ('polymarket_gamma','polymarket_closed_position')", market_id)
        if official != actual_outcome:
            return 0
        rows = await conn.fetch(
            """
            SELECT id, side, size_usd, entry_price
            FROM paper_trades
            WHERE market_id = $1 AND status = 'open'
            """,
            market_id,
        )

    closed = 0
    for row in rows:
        stake_usd = _safe_float(row["size_usd"])
        entry_price = _safe_float(row["entry_price"])
        exit_price = 1.0 if row["side"] == actual_outcome else 0.0
        pnl = compute_binary_pnl(row["side"], entry_price, stake_usd, actual_outcome)
        await close_trade(int(row["id"]), exit_price, pnl)
        closed += 1

    return closed


async def get_calibration_report(days: int = 30) -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                ct.*,
                m.title
            FROM calibration_trades ct
            JOIN markets m ON m.market_id = ct.market_id
            WHERE ct.opened_at > NOW() - $1::INTERVAL
            ORDER BY ct.opened_at DESC
            """,
            timedelta(days=days),
        )

    trades = [dict(r) for r in rows]
    closed = [t for t in trades if t["status"] == "closed"
              and t.get("actual_outcome") in {"YES", "NO"}
              and t.get("source") in {"polymarket_gamma", "polymarket_closed_position"}]
    open_count = sum(1 for t in trades if t["status"] == "open")

    total_stake = sum(_safe_float(t.get("stake_usd")) for t in closed)
    total_pnl = sum(_safe_float(t.get("pnl")) for t in closed)
    wins = sum(1 for t in closed if _safe_float(t.get("pnl")) > 0)
    avg_edge_pct = 0.0
    if closed:
        avg_edge_pct = sum(abs(_safe_float(t.get("edge"))) for t in closed) / len(closed) * 100.0

    brier_scores = []
    buckets = {
        "50-60": {"count": 0, "wins": 0, "pnl": 0.0},
        "60-70": {"count": 0, "wins": 0, "pnl": 0.0},
        "70-80": {"count": 0, "wins": 0, "pnl": 0.0},
        "80-90": {"count": 0, "wins": 0, "pnl": 0.0},
        "90-100": {"count": 0, "wins": 0, "pnl": 0.0},
    }

    for trade in closed:
        p_final = _safe_float(trade.get("p_final"), 0.5)
        y_yes = 1.0 if trade.get("actual_outcome") == "YES" else 0.0
        brier_scores.append((p_final - y_yes) ** 2)

        conviction = p_final if trade["side"] == "YES" else 1.0 - p_final
        conviction_pct = conviction * 100.0
        # Skip trades where model confidence in bet direction is below 50%
        # (e.g. NO bet when p_final > 0.5 — model actually favors YES)
        if conviction_pct < 50:
            continue
        if conviction_pct < 60:
            bucket = "50-60"
        elif conviction_pct < 70:
            bucket = "60-70"
        elif conviction_pct < 80:
            bucket = "70-80"
        elif conviction_pct < 90:
            bucket = "80-90"
        else:
            bucket = "90-100"

        bucket_row = buckets[bucket]
        bucket_row["count"] += 1
        if _safe_float(trade.get("pnl")) > 0:
            bucket_row["wins"] += 1
        bucket_row["pnl"] += _safe_float(trade.get("pnl"))

    bucket_report = []
    for name, data in buckets.items():
        count = data["count"]
        if count == 0:
            continue
        bucket_report.append(
            {
                "bucket": name,
                "count": count,
                "win_rate": round(data["wins"] / count * 100.0, 1),
                "pnl": round(data["pnl"], 2),
            }
        )

    # Edge buckets: weak (8-12%), medium (12-20%), strong (20%+)
    edge_buckets = {
        "weak_8_12": {"label": "Слабый 8-12%", "count": 0, "wins": 0, "pnl": 0.0},
        "medium_12_20": {"label": "Средний 12-20%", "count": 0, "wins": 0, "pnl": 0.0},
        "strong_20plus": {"label": "Сильный 20%+", "count": 0, "wins": 0, "pnl": 0.0},
    }
    for trade in closed:
        edge_abs = abs(_safe_float(trade.get("edge"))) * 100
        if edge_abs < 12:
            bk = "weak_8_12"
        elif edge_abs < 20:
            bk = "medium_12_20"
        else:
            bk = "strong_20plus"
        edge_buckets[bk]["count"] += 1
        if _safe_float(trade.get("pnl")) > 0:
            edge_buckets[bk]["wins"] += 1
        edge_buckets[bk]["pnl"] += _safe_float(trade.get("pnl"))

    edge_bucket_report = []
    for key, data in edge_buckets.items():
        count = data["count"]
        if count == 0:
            continue
        edge_bucket_report.append({
            "label": data["label"],
            "count": count,
            "win_rate": round(data["wins"] / count * 100.0, 1),
            "pnl": round(data["pnl"], 2),
        })

    # City win rates (from market title — extract city via signals join)
    city_stats: dict = {}
    for trade in closed:
        # city stored in calibration_trades via signal join isn't direct — use title heuristic
        # We'll use the market title's first word as city proxy (good enough for grouping)
        title = str(trade.get("title") or "")
        # Try to extract city from title pattern "Will the highest temperature in CITY be..."
        city_raw = ""
        if " in " in title:
            after_in = title.split(" in ", 1)[1]
            city_raw = after_in.split(" be ")[0].split(" on ")[0].split(" between ")[0].strip().lower()
        if not city_raw:
            continue
        if city_raw not in city_stats:
            city_stats[city_raw] = {"count": 0, "wins": 0, "pnl": 0.0}
        city_stats[city_raw]["count"] += 1
        if _safe_float(trade.get("pnl")) > 0:
            city_stats[city_raw]["wins"] += 1
        city_stats[city_raw]["pnl"] += _safe_float(trade.get("pnl"))

    city_report = []
    for city, data in city_stats.items():
        if data["count"] < 3:
            continue
        city_report.append({
            "city": city,
            "count": data["count"],
            "win_rate": round(data["wins"] / data["count"] * 100.0, 1),
            "pnl": round(data["pnl"], 2),
        })
    city_report.sort(key=lambda x: x["win_rate"], reverse=True)

    return {
        "days": days,
        "total_trades": len(trades),
        "open_trades": open_count,
        "closed_trades": len(closed),
        "win_rate": round((wins / len(closed) * 100.0) if closed else 0.0, 1),
        "total_stake": round(total_stake, 2),
        "total_pnl": round(total_pnl, 2),
        "roi_pct": round((total_pnl / total_stake * 100.0) if total_stake else 0.0, 2),
        "avg_edge_pct": round(avg_edge_pct, 2),
        "avg_brier": round(sum(brier_scores) / len(brier_scores), 4) if brier_scores else None,
        "buckets": bucket_report,
        "edge_buckets": edge_bucket_report,
        "city_stats": city_report,
    }


async def check_readiness_for_real_money(min_trades: int = 100) -> dict:
    """
    Check if the strategy is ready to transition from demo to real money.
    Criteria:
      1. ≥ min_trades closed calibration trades
      2. Overall win rate > 53%
      3. ROI > +2% over the period
      4. No city with win rate < 30% (min 10 trades)
      5. Strong-edge signals (20%+) win rate > 55%
    """
    report = await get_calibration_report(days=30)
    closed = report["closed_trades"]
    win_rate = report["win_rate"]
    roi = report["roi_pct"]

    criteria = {
        "enough_trades": {"pass": closed >= min_trades, "value": closed, "need": f"≥{min_trades}"},
        "win_rate": {"pass": win_rate > 53.0, "value": round(win_rate, 1), "need": ">53%"},
        "roi_positive": {"pass": roi > 2.0, "value": round(roi, 1), "need": ">2%"},
        "no_bad_cities": {"pass": True, "value": "ok", "need": "WR>30% per city"},
        "strong_edge_ok": {"pass": True, "value": "N/A", "need": "WR>55% @edge≥20%"},
    }

    # Check no city with <30% win rate (min 10 trades)
    for city in report.get("city_stats", []):
        if city["count"] >= 10 and city["win_rate"] < 30:
            criteria["no_bad_cities"]["pass"] = False
            criteria["no_bad_cities"]["value"] = f"{city['city']} {city['win_rate']:.0f}%"
            break

    # Check strong-edge win rate
    for eb in report.get("edge_buckets", []):
        if "20%" in eb["label"] and eb["count"] >= 10:
            wr = eb["win_rate"]
            criteria["strong_edge_ok"]["value"] = f"{wr:.0f}%"
            criteria["strong_edge_ok"]["pass"] = wr > 55.0

    all_pass = all(c["pass"] for c in criteria.values())
    progress = sum(1 for c in criteria.values() if c["pass"])

    return {
        "ready": all_pass,
        "progress": f"{progress}/{len(criteria)}",
        "criteria": criteria,
        "closed_trades": closed,
    }

async def record_forecast_calibration(
    market_id: str,
    actual_temp_c: float,
    source: str = "metar_proxy",
) -> bool:
    """
    After a temperature market resolves, record the forecast error for calibration.

    Links the most recent signal for this market to get the model forecast,
    then stores (model_forecast_c, actual_temp_c, forecast_error_c) in
    forecast_calibration for per-city bias analysis.

    Returns True if a record was saved, False otherwise.
    """
    if actual_temp_c is None or source != "station_verified_metar_v2":
        return False

    pool = await get_pool()
    async with pool.acquire() as conn:
        # Get the most recent signal with forecast data for this market
        sig = await conn.fetchrow(
            """
            SELECT s.id, s.city, s.forecast_temp_c, s.uncertainty_c, s.target_date,
                   m.station_code
            FROM signals s
            JOIN markets m ON m.market_id = s.market_id
            WHERE s.market_id = $1
              AND s.forecast_temp_c IS NOT NULL
              AND s.weather_station_verified=TRUE
              AND s.metar_icao=m.station_code
            ORDER BY s.created_at DESC
            LIMIT 1
            """,
            market_id,
        )
        if not sig:
            logger.debug(f"forecast_calibration: no signal with forecast for {market_id}")
            return False

        model_forecast_c = float(sig["forecast_temp_c"])
        forecast_error_c = round(actual_temp_c - model_forecast_c, 2)
        city = sig["city"]
        station_code = sig["station_code"]
        target_date = sig["target_date"]
        signal_id = sig["id"]
        uncertainty_c = float(sig["uncertainty_c"]) if sig["uncertainty_c"] is not None else None

        # Upsert: one record per market
        await conn.execute(
            """
            INSERT INTO forecast_calibration
                (market_id, signal_id, city, station_code, target_date,
                 model_forecast_c, uncertainty_c, actual_temp_c, forecast_error_c, resolved_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, NOW())
            ON CONFLICT (market_id) DO UPDATE SET
                actual_temp_c = EXCLUDED.actual_temp_c,
                forecast_error_c = EXCLUDED.forecast_error_c,
                resolved_at = NOW()
            """,
            market_id, signal_id, city, station_code, target_date,
            model_forecast_c, uncertainty_c, actual_temp_c, forecast_error_c,
        )

    logger.info(
        f"forecast_calibration: {city} {target_date} "
        f"model={model_forecast_c:.1f}°C actual={actual_temp_c:.1f}°C "
        f"error={forecast_error_c:+.1f}°C"
    )
    return True


async def get_city_bias(city: str, days: int = 60) -> Optional[float]:
    """
    Return the mean forecast error for a city over the last N days.
    Positive bias = model systematically underestimates (model < actual).
    Negative bias = model systematically overestimates.

    Returns None if fewer than 3 data points.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT forecast_error_c
            FROM (
                SELECT DISTINCT ON (lower(city), target_date)
                       forecast_error_c, resolved_at
                FROM forecast_calibration
                WHERE lower(city) = lower($1)
                  AND resolved_at > NOW() - ($2 * INTERVAL '1 day')
                  AND resolved_at >= target_date::timestamp + INTERVAL '1 day'
                  AND forecast_error_c IS NOT NULL
                  AND quality_version=2
                  AND target_date IS NOT NULL
                ORDER BY lower(city), target_date, resolved_at DESC
            ) AS completed_days
            ORDER BY resolved_at DESC
            """,
            city,
            days,
        )
    if len(rows) < 3:
        return None

    errors = [float(r["forecast_error_c"]) for r in rows]
    return round(sum(errors) / len(errors), 2)


async def get_all_city_biases(days: int = 60, min_samples: int = 5) -> dict:
    """
    Return per-city weighted bias using exponential time decay.

    Only complete weather days are eligible and each city/date contributes one
    observation.  A market has several temperature bins, so counting raw rows
    would otherwise multiply the weight of the same forecast.  Older records
    resolved before the target day ended are also excluded because their
    "actual daily maximum" was only a partial-day temperature.

    Recent observations count more: weight = exp(-ln(2) / half_life * days_ago).
    Half-life = 21 days (observation 3 weeks old counts half as much as today).
    Requires min_samples observations; returns only |bias| >= 0.3°C.
    """
    import math
    HALF_LIFE_DAYS = 21.0
    decay_lambda = math.log(2) / HALF_LIFE_DAYS

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT city,
                   forecast_error_c,
                   EXTRACT(EPOCH FROM (NOW() - resolved_at)) / 86400.0 AS days_ago
            FROM (
                SELECT DISTINCT ON (lower(city), target_date)
                       lower(city) AS city,
                       forecast_error_c,
                       resolved_at,
                       target_date
                FROM forecast_calibration
                WHERE resolved_at > NOW() - ($1 * INTERVAL '1 day')
                  AND resolved_at >= target_date::timestamp + INTERVAL '1 day'
                  AND forecast_error_c IS NOT NULL
                  AND quality_version=2
                  AND city IS NOT NULL
                  AND target_date IS NOT NULL
                ORDER BY lower(city), target_date, resolved_at DESC
            ) AS completed_days
            ORDER BY city, resolved_at DESC
            """,
            days,
        )

    from collections import defaultdict
    city_rows: dict = defaultdict(list)
    for r in rows:
        city_rows[r["city"]].append((float(r["forecast_error_c"]), float(r["days_ago"])))

    result = {}
    for city, observations in city_rows.items():
        if len(observations) < min_samples:
            continue
        weights = [math.exp(-decay_lambda * d) for _, d in observations]
        w_sum = sum(weights)
        w_mean = sum(e * w for (e, _), w in zip(observations, weights)) / w_sum
        # weighted variance
        w_var = sum(w * (e - w_mean) ** 2 for (e, _), w in zip(observations, weights)) / w_sum
        w_std = math.sqrt(w_var)
        # effective sample size (Kish approximation)
        ess = w_sum ** 2 / sum(w ** 2 for w in weights)
        result[city] = {
            "mean_bias_c": round(w_mean, 2),
            "std_bias_c": round(w_std, 2),
            "n": len(observations),
            "ess": round(ess, 1),
        }

    return dict(sorted(result.items(), key=lambda x: abs(x[1]["mean_bias_c"]), reverse=True))
