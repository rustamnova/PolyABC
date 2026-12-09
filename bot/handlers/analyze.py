"""
Market analysis handler
"""
import re
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from loguru import logger

from data.polymarket_api import fetch_market_by_url, fetch_active_markets
from analysis.llm_analyst import analyze_market
from analysis.edge_calculator import evaluate_signal, format_signal_text
from db.repo.market_repo import upsert_market, search_markets
from db.repo.analysis_repo import save_analysis
from db.repo.signal_repo import save_signal
from bot.keyboards import analysis_mode_kb, back_kb, signal_actions_kb
from config import PAPER_BANKROLL
from data.news_search import search_news
from bot.utils import safe_truncate

POLYMARKET_RE = re.compile(
    r"https?://(?:www\.)?polymarket\.com/event/[a-zA-Z0-9\-_]+",
    re.IGNORECASE
)

router = Router()


class AnalyzeState(StatesGroup):
    waiting_url = State()
    waiting_search = State()


@router.message(Command("analyze"))
async def cmd_analyze(message: Message, state: FSMContext):
    await state.set_state(AnalyzeState.waiting_url)
    await message.answer(
        "🔍 <b>Анализ рынка</b>\n\n"
        "Отправь ссылку на рынок Polymarket:\n"
        "<i>https://polymarket.com/event/...</i>\n\n"
        "Или напиши ключевые слова для поиска (напр. <i>Trump election</i>)",
        parse_mode="HTML"
    )


@router.message(AnalyzeState.waiting_url)
async def process_url_or_search(message: Message, state: FSMContext):
    text = message.text.strip()
    await state.clear()

    if POLYMARKET_RE.match(text):
        await _handle_url(message, text)
    else:
        await _handle_search(message, text)


async def _handle_url(message: Message, url: str):
    msg = await message.answer("⏳ Загружаю данные рынка...")

    market = await fetch_market_by_url(url)
    if not market:
        await msg.edit_text(
            "❌ Не удалось загрузить рынок.\n"
            "Проверь ссылку — она должна быть в формате:\n"
            "<code>https://polymarket.com/event/...</code>",
            parse_mode="HTML"
        )
        return

    await upsert_market(market)
    await _show_market_info(msg, market)


async def _handle_search(message: Message, query: str):
    msg = await message.answer(f"🔍 Ищу <b>{query}</b>...", parse_mode="HTML")

    # First search local DB
    markets = await search_markets(query, limit=5)

    if not markets:
        # Fetch from API
        all_markets = await fetch_active_markets(limit=200)
        query_lower = query.lower()
        markets = [
            m for m in all_markets
            if query_lower in m.get("title", "").lower()
            or query_lower in m.get("description", "").lower()
            or query_lower in m.get("category", "").lower()
        ][:5]
        for m in markets:
            await upsert_market(m)

    if not markets:
        await msg.edit_text(f"❌ Рынки по запросу <b>{query}</b> не найдены", parse_mode="HTML")
        return

    if len(markets) == 1:
        await _show_market_info(msg, markets[0])
        return

    lines = ["🔍 <b>Найдено несколько рынков:</b>\n"]
    for i, m in enumerate(markets, 1):
        liq = float(m.get("liquidity") or 0)
        price = float(m.get("last_price_yes") or 0)
        lines.append(
            f"{i}. <b>{m['title'][:60]}</b>\n"
            f"   Категория: {m.get('category','N/A')} | "
            f"Ликвидность: ${liq:,.0f} | YES: {price:.2%}\n"
        )
    lines.append("\n📌 Отправь номер (1-5) или полную ссылку для анализа")

    await msg.edit_text("\n".join(lines), parse_mode="HTML")


async def _show_market_info(msg, market: dict):
    price_yes = float(market.get("last_price_yes") or 0)
    price_no = float(market.get("last_price_no") or 1 - price_yes)
    liq = float(market.get("liquidity") or 0)
    vol24 = float(market.get("volume_24h") or 0)

    text = (
        f"📊 <b>{market['title']}</b>\n\n"
        f"🏷 Категория: {market.get('category', 'N/A')}\n"
        f"💧 Ликвидность: ${liq:,.0f}\n"
        f"📉 Объём 24h: ${vol24:,.0f}\n\n"
        f"💰 <b>Цены:</b>\n"
        f"  YES: {price_yes:.3f} ({price_yes:.1%})\n"
        f"  NO: {price_no:.3f} ({price_no:.1%})\n\n"
        f"Выбери режим анализа:"
    )

    await msg.edit_text(
        text,
        reply_markup=analysis_mode_kb(market["market_id"]),
        parse_mode="HTML"
    )


@router.callback_query(F.data.startswith("analyze:"))
async def cb_analyze(cb: CallbackQuery):
    _, mode, market_id = cb.data.split(":", 2)
    await cb.answer()

    msg = await cb.message.edit_text(
        f"🤖 {'Быстрый анализ' if mode == 'quick' else 'Глубокий анализ'}...\n"
        f"⏳ {'~10 секунд' if mode == 'quick' else '~60 секунд'}"
    )

    # Load market from DB
    from db.repo.market_repo import get_market
    market = await get_market(market_id)
    if not market:
        await msg.edit_text("❌ Рынок не найден в базе данных")
        return

    # Ensure numeric fields
    market["last_price_yes"] = float(market.get("last_price_yes") or 0.5)
    market["liquidity"] = float(market.get("liquidity") or 0)
    market["volume_24h"] = float(market.get("volume_24h") or 0)

    # LLM analysis
    news_articles = []
    if mode == "deep":
        news_articles = await search_news(market, max_results=8)
    llm_result = await analyze_market(market, mode=mode, news_articles=news_articles)

    # Edge calculation
    signal = evaluate_signal(
        market,
        p_model=llm_result["p_model"],
        confidence=llm_result.get("confidence", "medium"),
        bankroll=PAPER_BANKROLL,
    )

    # Save to DB
    analysis_id = await save_analysis({
        "market_id": market_id,
        "user_id": cb.from_user.id,
        "mode": mode,
        **signal,
        "summary": llm_result.get("summary", ""),
        "pros": llm_result.get("pros", []),
        "cons": llm_result.get("cons", []),
        "key_facts": llm_result.get("key_facts", []),
        "model_used": llm_result.get("model_used", "stub"),
        "processing_ms": llm_result.get("processing_ms", 0),
    })

    # Save signal if there's an edge
    signal_id = None
    if signal["advice"] in ("BUY_YES", "BUY_NO") and abs(signal["edge"]) >= 0.05:
        signal_id = await save_signal({**signal, "market_id": market_id})

    # Format response
    signal_text = format_signal_text(market, signal)

    summary = llm_result.get("summary", "")
    pros = llm_result.get("pros", [])
    cons = llm_result.get("cons", [])
    key_facts = llm_result.get("key_facts", [])

    lines = [signal_text, ""]

    # Confidence interval from llm_result
    ci = llm_result.get("confidence_interval")
    if ci and len(ci) == 2:
        lines += [f"📐 <b>Доверит. интервал:</b> [{ci[0]:.1%} — {ci[1]:.1%}]", ""]

    if summary:
        lines += [f"💬 <b>Анализ:</b>", f"{summary}", ""]

    if pros:
        lines += ["✅ <b>За:</b>"] + [f"  • {p}" for p in pros[:3]] + [""]

    if cons:
        lines += ["❌ <b>Против:</b>"] + [f"  • {c}" for c in cons[:3]] + [""]

    if key_facts:
        lines += ["📌 <b>Ключевые факты:</b>"] + [f"  • {f}" for f in key_facts[:3]] + [""]

    # Sources from news (deep mode)
    sources = llm_result.get("sources", [])
    if sources:
        lines += ["📰 <b>Источники:</b>"]
        for s in sources[:4]:
            name = s.get("name", "?")
            s_title = s.get("title", "")[:50]
            lines.append(f"  • {name}: {s_title}")
        lines.append("")

    news_count = llm_result.get("news_count", 0)
    news_str = f" | 📰 {news_count} новостей" if news_count else ""
    lines += [
        f"🔧 Модель: {llm_result.get('model_used', 'N/A')} | "
        f"⏱ {llm_result.get('processing_ms', 0)}ms{news_str}"
    ]

    full_text = safe_truncate("\n".join(lines), 4000)

    kb = signal_actions_kb(market_id, signal_id, market.get("slug")) if signal_id else back_kb()

    await msg.edit_text(full_text, reply_markup=kb, parse_mode="HTML")
