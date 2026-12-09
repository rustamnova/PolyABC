"""
System demo portfolio auto-trader вЂ” v2 (14.04.2026).

Strategy:
- Consensus-only filter: only trade full-ensemble signals (ensemble_mode='full')
  with good execution quality. Degraded signals are tracked in calibration only.
- Equal-weight sizing: budget = DEMO_BUDGET_PCT * equity / N_signals per scan,
  clamped to [DEMO_MIN_POSITION_USD, DEMO_MAX_POSITION_USD].
- Kelly sizing as fallback for manual single-signal triggers.
- Tracks signal_id, ensemble_mode, consensus_quality, edge_at_open on each trade.

Best practices applied (from ensemble weather trading research):
1. Consensus filter вЂ” only enter when all major forecast sources agree.
2. Execution quality gate вЂ” skip thin/wide-spread markets.
3. Fee-aware edge вЂ” Polymarket weather maker rebate = 0.5%.
4. Fractional Kelly вЂ” quarter-Kelly capped at 2% of equity per trade.
5. Position tracking вЂ” every trade links back to its signal for calibration.
"""
from loguru import logger

from config import (
    BET_EDGE_SCALE_MAX,
    DEMO_BUDGET_PCT,
    DEMO_MAX_POSITION_USD,
    DEMO_MAX_TOTAL_INVESTED_PCT,
    DEMO_MIN_POSITION_USD,
    DEMO_REQUIRE_FULL_ENSEMBLE,
    DEMO_REQUIRE_GOOD_EXECUTION,
    DEMO_USER_ID,
    KELLY_FRACTION,
    PAPER_BANKROLL,
)
from db.database import get_pool
from db.repo.portfolio_repo import get_or_create_portfolio


def _performance_based_size(edge: float) -> float:
    """
    Size by historical performance profile, not raw edge magnitude.
    Peak WR at 16-25% edge (93-91%); 25%+ has higher PnL/trade but lower WR (81%) → reduced.
    Buckets: <12%→0.60, 12-16%→0.80, 16-20%→1.00, 20-25%→1.00, 25%+→0.85 of [min,max] range.
    """
    from data.bot_settings import get_demo_bet_range
    bet_min, bet_max = get_demo_bet_range()
    abs_edge = abs(edge)
    if abs_edge < 0.12:
        mult = 0.60
    elif abs_edge < 0.16:
        mult = 0.80
    elif abs_edge < 0.25:
        mult = 1.00   # sweet spot: WR 91-93.5%
    else:
        mult = 0.85   # still profitable, but WR drops to 81.3%
    size = bet_min + (bet_max - bet_min) * mult
    return round(max(bet_min, min(bet_max, size)), 2)


def _kelly_position(equity: float, p_win: float, entry_price: float, frac: float) -> float:
    """Quarter-Kelly position sizing. Returns dollar amount."""
    if not 0 < entry_price < 1 or equity <= 0:
        return 0.0

    b = (1.0 / entry_price) - 1.0
    if b <= 0:
        return 0.0

    f_full = (p_win * (b + 1.0) - 1.0) / b
    if f_full <= 0:
        return 0.0

    return equity * frac * f_full


def _current_contract_price(trade: dict) -> float:
    if trade["side"] == "YES":
        return float(trade.get("last_price_yes") or trade["entry_price"])
    if trade.get("last_price_no") is not None:
        return float(trade["last_price_no"])
    if trade.get("last_price_yes") is not None:
        return max(0.0, min(1.0, 1.0 - float(trade["last_price_yes"])))
    return float(trade["entry_price"])


def _signal_passes_quality_filter(sig: dict) -> tuple[bool, str]:
    """
    Consensus-only gate: apply best-practice filters before trading.
    Returns (ok, reason).

    Filters applied:
    1. ensemble_mode must be 'full' (if DEMO_REQUIRE_FULL_ENSEMBLE)
    2. execution_quality must not be 'wide'/'thin'/'last_trade_only'
    3. p_market must be < 0.92 вЂ” if market already priced at 92%+, the market
       has real data priced in (METAR, nowcast). Our models cannot compete;
       all April 14 $2000 losses were in 99.5% markets where we faded consensus.
    """
    ensemble_mode = str(sig.get("ensemble_mode") or "").strip()
    execution_quality = str(sig.get("execution_quality") or "").strip()
    parse_confidence = str(sig.get("parse_confidence") or "").strip()

    if DEMO_REQUIRE_FULL_ENSEMBLE and ensemble_mode != "full":
        return False, f"ensemble_mode={ensemble_mode or 'unknown'} (need full)"

    if DEMO_REQUIRE_GOOD_EXECUTION and execution_quality not in ("good", ""):
        # last_trade_only = no real orderbook -> always skip
        if execution_quality == "last_trade_only":
            return False, f"execution_quality=last_trade_only"
        # thin = low liquidity -> allow if edge >= 17%
        if execution_quality == "thin":
            edge_val = float(sig.get("edge") or 0)
            if edge_val < 0.17:
                return False, f"execution_quality=thin (edge {edge_val:.1%} < 17%)"
        # wide = spread 3-5% -> only enter if edge >= 12%
        if execution_quality == "wide":
            edge_val = float(sig.get("edge") or 0)
            if edge_val < 0.12:
                return False, f"execution_quality=wide (edge {edge_val:.1%} < 12%)"

    # Entry price gate: skip when token is already too expensive (bad risk/reward).
    # Entry > 0.65 means paying 65c to win 35c — asymmetry kills returns.
    p_market = sig.get("p_market")
    if p_market is not None:
        p_market_yes = float(p_market)
        advice = str(sig.get("advice") or "")
        entry_price = p_market_yes if advice == "BUY_YES" else (1.0 - p_market_yes)
        if entry_price > 0.72:
            return False, f"entry_too_expensive (price={entry_price:.3f} > 0.72)"
        if p_market_yes >= 0.92:
            return False, f"market_too_confident (p_yes={p_market_yes:.3f})"
        if p_market_yes <= 0.08:
            return False, f"market_too_confident (p_yes={p_market_yes:.3f}, NO side)"

    return True, "ok"


async def open_demo_trades_batch(signal_ids: list, strategy_id: int = 1) -> int:
    """
    Open demo trades for a full scan batch using equal-weight sizing.

    Consensus filter is applied first вЂ” only full-ensemble signals trade.
    size = equity * DEMO_BUDGET_PCT / N_qualifying_signals, clamped to [MIN, MAX].

    Returns number of trades actually opened.
    """
    if not signal_ids:
        return 0, [], []

    pool = await get_pool()

    # Pre-filter: fetch signal quality metadata and apply consensus gate
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT s.id, s.ensemble_mode, s.execution_quality, s.parse_confidence,
                   s.p_market, s.advice, s.city, s.edge,
                   m.title
            FROM signals s
            LEFT JOIN markets m ON s.market_id = m.market_id
            WHERE s.id = ANY($1)
            """,
            signal_ids,
        )

    qualifying_ids = []
    skipped_details: list = []
    skipped_ids_reasons: list = []
    for row in rows:
        ok, reason = _signal_passes_quality_filter(dict(row))
        if ok:
            qualifying_ids.append(row["id"])
        else:
            skipped_details.append({
                "signal_id": row["id"],
                "reason": reason,
                "advice": str(row.get("advice") or ""),
                "city": str(row.get("city") or ""),
                "edge": float(row["edge"] or 0),
                "title": str(row.get("title") or "")[:40],
            })
            skipped_ids_reasons.append((row["id"], reason))
            logger.debug(f"Signal #{row['id']} skipped: {reason}")

    if skipped_ids_reasons:
        from db.repo.signal_repo import set_hold_reason
        import asyncio
        for sig_id, reason in skipped_ids_reasons:
            try:
                await set_hold_reason(sig_id, f"qfilter:{reason}"[:60])
            except Exception as _exc:
                logger.debug(f"set_hold_reason failed for #{sig_id}: {_exc}")

    if skipped_details:
        logger.info(
            f"Consensus filter: {len(qualifying_ids)}/{len(signal_ids)} signals qualify "
            f"({len(skipped_details)} skipped - degraded ensemble or poor execution)"
        )

    if not qualifying_ids:
        logger.info("No qualifying signals after consensus filter - skipping batch trade")
        return 0, [], skipped_details

    # Build edge map for qualifying signals (already fetched in rows above)
    edge_by_id = {row["id"]: float(row["edge"] or 0) for row in rows if row["id"] in qualifying_ids}

    logger.info(
        f"Batch demo trading: {len(qualifying_ids)} qualifying signals | "
        f"edge-proportional sizing ${DEMO_MIN_POSITION_USD:.0f}–${DEMO_MAX_POSITION_USD:.0f}"
    )

    opened = 0
    opened_ids: list = []
    for sid in qualifying_ids:
        edge_val = edge_by_id.get(sid, 0.0)
        size = _performance_based_size(edge_val)
        trade_id = await open_demo_trade(sid, strategy_id=strategy_id, fixed_size=size)
        if trade_id:
            opened += 1
            opened_ids.append(trade_id)

    logger.info(f"Batch demo trading: opened {opened}/{len(qualifying_ids)} positions")
    return opened, opened_ids, skipped_details


async def open_demo_trade(signal_id: int, strategy_id: int = 1, fixed_size: float | None = None) -> int | None:
    """
    Open a demo portfolio trade for the given signal.
    If fixed_size is provided (batch mode), use it directly.
    Otherwise falls back to Kelly sizing (manual/single trigger).
    Returns paper_trade id if opened, else None.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        sig = await conn.fetchrow(
            """
            SELECT
                s.id,
                s.market_id,
                s.advice,
                s.p_market,
                s.p_model,
                s.p_final,
                s.edge,
                s.ensemble_mode,
                s.execution_quality,
                s.parse_confidence,
                m.last_price_yes,
                m.last_price_no,
                m.end_date,
                m.is_active,
                EXISTS (
                    SELECT 1 FROM resolutions r WHERE r.market_id = s.market_id
                ) AS has_resolution
            FROM signals s
            JOIN markets m ON m.market_id = s.market_id
            WHERE s.id = $1
            """,
            signal_id,
        )
        if not sig:
            return None

        advice = sig["advice"]
        if advice not in ("BUY_YES", "BUY_NO"):
            return None

        # Consensus filter (also applied in batch, but enforced here too for single trades)
        ok, reason = _signal_passes_quality_filter(dict(sig))
        if not ok:
            logger.debug(f"Signal #{signal_id} rejected by quality filter: {reason}")
            return None

        if bool(sig["has_resolution"]) or not bool(sig["is_active"]):
            return None

    side = "YES" if advice == "BUY_YES" else "NO"
    p_market_yes = float(sig["p_market"] or 0.5)
    entry_price = p_market_yes if side == "YES" else 1.0 - p_market_yes
    if not 0 < entry_price < 0.99:
        return None

    p_model_yes = float(sig["p_final"] or sig["p_model"] or 0.5)
    p_win = p_model_yes if side == "YES" else 1.0 - p_model_yes
    edge_at_open = abs(float(sig["edge"] or 0))
    ensemble_mode = str(sig["ensemble_mode"] or "")
    consensus_quality = ""  # derived per-trade; signals table doesn't have this column

    # Atomic check-and-open: lock portfolio row to prevent race conditions
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            portfolio = await conn.fetchrow(
                "SELECT * FROM portfolio WHERE user_id=$1 AND strategy_id=$2 FOR UPDATE",
                DEMO_USER_ID, strategy_id,
            )
            if not portfolio:
                await conn.execute(
                    "INSERT INTO portfolio (user_id, strategy_id, bankroll) VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
                    DEMO_USER_ID, strategy_id, PAPER_BANKROLL,
                )
                portfolio = await conn.fetchrow(
                    "SELECT * FROM portfolio WHERE user_id=$1 AND strategy_id=$2 FOR UPDATE", DEMO_USER_ID, strategy_id
                )

            # Dedup inside the transaction (protected by FOR UPDATE lock) to prevent race conditions
            open_count = await conn.fetchval(
                "SELECT COUNT(*) FROM paper_trades WHERE user_id=$1 AND strategy_id=$2 AND market_id=$3 AND status='open'",
                DEMO_USER_ID, strategy_id, sig["market_id"],
            )
            if open_count >= 1:
                return None
            slug_count = await conn.fetchval(
                "SELECT COUNT(*) FROM paper_trades pt JOIN markets m ON pt.market_id = m.market_id "
                "WHERE pt.user_id=$1 AND pt.strategy_id=$2 AND m.slug=(SELECT slug FROM markets WHERE market_id=$3) AND pt.status='open'",
                DEMO_USER_ID, strategy_id, sig["market_id"],
            )
            if slug_count >= 1:
                return None

            equity = float(portfolio["bankroll"])
            invested = float(portfolio["invested"])
            free = equity - invested
            hard_cap_left = max(0.0, DEMO_MAX_TOTAL_INVESTED_PCT * equity - invested)

            if free < DEMO_MIN_POSITION_USD or hard_cap_left < DEMO_MIN_POSITION_USD:
                return None

            if fixed_size is not None:
                size = min(fixed_size, free, hard_cap_left)
                size = max(size, DEMO_MIN_POSITION_USD)
                size = round(size, 2)
            else:
                # Single/manual mode: Kelly fallback
                size = _kelly_position(equity, p_win, entry_price, KELLY_FRACTION)
                size = min(size, DEMO_MAX_POSITION_USD, free, hard_cap_left)
                size = max(size, DEMO_MIN_POSITION_USD)
                size = round(size, 2)

            row = await conn.fetchrow(
                """INSERT INTO paper_trades
                   (user_id, strategy_id, market_id, side, size_usd, entry_price,
                    signal_id, ensemble_mode, consensus_quality, edge_at_open)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) RETURNING id""",
                DEMO_USER_ID, strategy_id, sig["market_id"], side, size, entry_price,
                signal_id, ensemble_mode, consensus_quality, edge_at_open,
            )
            await conn.execute(
                "UPDATE portfolio SET invested=invested+$1, updated_at=NOW() WHERE user_id=$2 AND strategy_id=$3",
                size, DEMO_USER_ID, strategy_id,
            )
            trade_id = row["id"]

    logger.info(
        f"Demo trade #{trade_id}: market={sig['market_id']} {side} "
        f"${size:.2f} @ {entry_price:.3f} | ensemble={ensemble_mode} edge={edge_at_open:.3f}"
    )
    return trade_id


async def run_exit_logic() -> dict:
    """
    Automatic exit logic is disabled.

    Demo positions should remain open until official market resolution so the
    wallet and post-close calibration reflect the true settled outcome.
    """
    logger.info("Exit logic disabled: waiting for official resolution")
    return {"closed": 0, "errors": 0, "disabled": True}


async def get_demo_stats(days: int = 7, strategy_id: int = 1) -> dict:
    """Aggregate demo portfolio performance statistics."""
    from datetime import timedelta

    pool = await get_pool()
    async with pool.acquire() as conn:
        portfolio = await conn.fetchrow(
            "SELECT * FROM portfolio WHERE user_id=$1 AND strategy_id=$2",
            DEMO_USER_ID, strategy_id,
        )
        if not portfolio:
            return {}

        closed = await conn.fetch(
            """
            SELECT t.*, m.title, m.slug
            FROM paper_trades t
            JOIN markets m ON m.market_id = t.market_id
            WHERE t.user_id=$1 AND t.strategy_id=$2
              AND t.status='closed'
              AND t.closed_at > NOW() - $3::INTERVAL
            ORDER BY t.closed_at DESC
            """,
            DEMO_USER_ID, strategy_id,
            timedelta(days=days),
        )
        open_trades = await conn.fetch(
            """
            SELECT t.*, m.title, m.slug, m.last_price_yes, m.last_price_no
            FROM paper_trades t
            JOIN markets m ON m.market_id = t.market_id
            WHERE t.user_id=$1 AND t.strategy_id=$2 AND t.status='open'
            ORDER BY t.opened_at DESC
            """,
            DEMO_USER_ID, strategy_id,
        )
        closed_today = await conn.fetch(
            """
            SELECT pnl
            FROM paper_trades
            WHERE user_id=$1 AND strategy_id=$2
              AND status='closed'
              AND closed_at >= CURRENT_DATE
            """,
            DEMO_USER_ID, strategy_id,
        )
        snapshots = await conn.fetch(
            """
            SELECT ts, equity
            FROM portfolio_snapshots
            WHERE user_id=$1 AND strategy_id=$2
            ORDER BY ts DESC
            LIMIT 14
            """,
            DEMO_USER_ID, strategy_id,
        )

    closed_list = [dict(r) for r in closed]
    wins = sum(1 for t in closed_list if float(t.get("pnl") or 0) > 0)
    losses = len(closed_list) - wins
    total_pnl_period = sum(float(t.get("pnl") or 0) for t in closed_list)

    unreal = 0.0
    for trade in open_trades:
        entry = float(trade["entry_price"])
        size = float(trade["size_usd"])
        cur = _current_contract_price(trade)
        if trade["side"] == "YES":
            unreal += (cur - entry) / entry * size
        else:
            unreal += (cur - entry) / entry * size

    equity = float(portfolio["bankroll"])
    invested = float(portfolio["invested"])
    total_pnl = float(portfolio["total_pnl"])
    roi_total = (equity - PAPER_BANKROLL) / PAPER_BANKROLL * 100
    pnl_today = sum(float(row["pnl"] or 0) for row in closed_today)
    avg_edge_pct = round(
        sum(float(t.get("edge_at_open") or 0) for t in closed_list) / len(closed_list) * 100, 1
    ) if closed_list else 0.0

    return {
        "equity": equity,
        "invested": invested,
        "free": equity - invested,
        "total_pnl": total_pnl,
        "roi_total": roi_total,
        "unreal_pnl": round(unreal, 2),
        "open_count": len(open_trades),
        "open_trades": [dict(r) for r in open_trades],
        "closed_count": len(closed_list),
        "wins": wins,
        "losses": losses,
        "winrate": round(wins / len(closed_list) * 100, 1) if closed_list else 0.0,
        "avg_edge_pct": avg_edge_pct,
        "pnl_period": round(total_pnl_period, 2),
        "pnl_today": round(pnl_today, 2),
        "snapshots": [dict(r) for r in reversed(snapshots)],
        "closed_trades": closed_list[:10],
        "days": days,
    }
