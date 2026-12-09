"""
Trading handler — places real orders via CLOB Relayer.
While RELAYER_ENABLED=false, saves orders as 'pending_stub'.
"""
from aiogram import Router, F
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

from db.repo.market_repo import get_market
from db.repo.portfolio_repo import get_or_create_portfolio
from db.repo.order_repo import create_order, get_user_orders, count_pending_stub_orders
from trading.order_manager import build_limit_order, place_order, OrderSide, OrderType
from trading.risk_manager import (
    check_market_health, check_position_limits,
    cap_position_size, get_token_id_for_side,
)
from config import RELAYER_ENABLED
from bot.utils import safe_truncate, fmt_dt

router = Router()


def _order_confirm_kb(market_id: str, side: str, size: float, signal_id: int = 0) -> InlineKeyboardMarkup:
    size_s = f"{size:.2f}".replace(".", "_")
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=f"✅ Подтвердить ${size:.2f}",
                callback_data=f"rorder:confirm:{market_id}:{side}:{size_s}:{signal_id}",
            ),
            InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"),
        ],
    ])


@router.callback_query(F.data.startswith("rorder:preview:"))
async def cb_rorder_preview(cb: CallbackQuery):
    """
    Show order preview with risk checks.
    Triggered from signal card: rorder:preview:{market_id}:{side}:{signal_id}
    """
    parts = cb.data.split(":")
    market_id = parts[2]
    side = parts[3]
    signal_id = int(parts[4]) if len(parts) > 4 else 0
    await cb.answer()

    market = await get_market(market_id)
    if not market:
        await cb.message.edit_text("❌ Рынок не найден")
        return

    # Market health check
    ok, reason = check_market_health(market)
    if not ok:
        await cb.message.edit_text(
            f"⛔ <b>Торговля невозможна</b>\n\n{reason}",
            parse_mode="HTML",
        )
        return

    # Token ID
    token_id = get_token_id_for_side(market, side)
    if not token_id:
        await cb.message.edit_text("❌ Нет CLOB token ID для этой стороны")
        return

    # Portfolio + position size
    portfolio = await get_or_create_portfolio(cb.from_user.id)
    bankroll = float(portfolio["bankroll"])
    invested = float(portfolio["invested"])

    # Get Kelly size from latest signal
    from db.database import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn:
        sig = await conn.fetchrow(
            "SELECT position_usd, edge, p_final FROM signals WHERE id=$1 OR market_id=$2 "
            "ORDER BY created_at DESC LIMIT 1",
            signal_id, market_id,
        ) if signal_id else await conn.fetchrow(
            "SELECT position_usd, edge, p_final FROM signals WHERE market_id=$1 "
            "ORDER BY created_at DESC LIMIT 1",
            market_id,
        )

    raw_size = float(sig["position_usd"]) if sig and sig["position_usd"] else 10.0
    size_usd = cap_position_size(raw_size, bankroll, invested)

    ok2, reason2 = check_position_limits(size_usd, bankroll, invested)

    price = float(market.get("last_price_yes") or 0.5)
    if side == "NO":
        price = 1.0 - price

    edge_pct = float(sig["edge"]) * 100 if sig else 0
    p_final = float(sig["p_final"]) if sig else price

    status_line = (
        "🔴 <b>Relayer не подключён</b> — ордер сохранится локально"
        if not RELAYER_ENABLED
        else "🟢 <b>Relayer активен</b> — ордер уйдёт на биржу"
    )

    if not ok2:
        risk_note = f"\n\n⚠️ Риск-контроль: {reason2}"
    else:
        risk_note = ""

    text = (
        f"📋 <b>Предварительный ордер</b>\n\n"
        f"📊 {market['title'][:65]}\n\n"
        f"Сторона: <b>{side}</b>\n"
        f"Цена: {price:.3f}  |  Наша оценка: {p_final:.3f}\n"
        f"Edge: <b>{edge_pct:+.1f}%</b>\n\n"
        f"Размер: <b>${size_usd:.2f}</b>\n"
        f"Ликвидность: ${float(market.get('liquidity') or 0):,.0f}\n\n"
        f"{status_line}{risk_note}"
    )

    await cb.message.edit_text(
        text,
        reply_markup=_order_confirm_kb(market_id, side, size_usd, signal_id) if ok2 else None,
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("rorder:confirm:"))
async def cb_rorder_confirm(cb: CallbackQuery):
    """
    User confirmed the order. Place via Relayer or save as pending_stub.
    rorder:confirm:{market_id}:{side}:{size}:{signal_id}
    """
    parts = cb.data.split(":")
    market_id = parts[2]
    side = parts[3]
    size_usd = float(parts[4].replace("_", "."))
    signal_id = int(parts[5]) if len(parts) > 5 else 0
    await cb.answer("Обрабатываю...")

    market = await get_market(market_id)
    if not market:
        await cb.message.edit_text("❌ Рынок не найден")
        return

    token_id = get_token_id_for_side(market, side)
    price = float(market.get("last_price_yes") or 0.5)
    if side == "NO":
        price = 1.0 - price

    # Build order payload
    order_payload = build_limit_order(
        token_id=token_id,
        side=OrderSide(side),
        size_usd=size_usd,
        price=price,
        order_type=OrderType.GTC,
    )

    # Attempt to place
    result = await place_order(order_payload)

    # Save to DB
    db_status = "placed" if result.get("success") else "pending_stub"
    db_order_id = await create_order({
        "user_id": cb.from_user.id,
        "market_id": market_id,
        "token_id": token_id,
        "side": side,
        "size_usd": size_usd,
        "price": price,
        "order_type": "GTC",
        "relayer_order_id": result.get("orderID"),
        "status": db_status,
    })

    if result.get("success"):
        text = (
            f"✅ <b>Ордер размещён!</b>\n\n"
            f"Рынок: {market['title'][:60]}\n"
            f"Сторона: {side}  |  Цена: {price:.3f}\n"
            f"Размер: ${size_usd:.2f}\n\n"
            f"Relayer ID: <code>{result.get('orderID', 'N/A')}</code>\n"
            f"DB ID: #{db_order_id}"
        )
    else:
        pending = await count_pending_stub_orders(cb.from_user.id)
        text = (
            f"💾 <b>Ордер сохранён локально</b>\n\n"
            f"Рынок: {market['title'][:60]}\n"
            f"Сторона: {side}  |  Цена: {price:.3f}\n"
            f"Размер: ${size_usd:.2f}\n\n"
            f"Когда подключим Relayer — ордер #{db_order_id} уйдёт автоматически.\n"
            f"Всего ожидает: {pending} ордеров"
        )

    await cb.message.edit_text(text, parse_mode="HTML")


@router.callback_query(F.data == "rorder:pending_list")
async def cb_pending_orders(cb: CallbackQuery):
    """Show all pending_stub orders."""
    await cb.answer()
    orders = await get_user_orders(cb.from_user.id, status="pending_stub", limit=15)

    if not orders:
        await cb.message.edit_text("📭 Нет ожидающих ордеров")
        return

    lines = [f"⏳ <b>Ожидают подключения Relayer ({len(orders)}):</b>\n"]
    for o in orders:
        lines.append(
            f"#{o['id']} {o['side']} {str(o.get('title',''))[:40]}\n"
            f"  ${float(o['size_usd']):.2f} @ {float(o['price']):.3f}  "
            f"<i>{fmt_dt(o['created_at'])}</i>\n"
        )

    await cb.message.edit_text(
        safe_truncate("\n".join(lines), 4000),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Назад", callback_data="back:main")]
        ]),
    )
