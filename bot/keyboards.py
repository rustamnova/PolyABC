from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup


def main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="💰 Реальный"), KeyboardButton(text="🤖 AI-анализ")],
        ],
        resize_keyboard=True,
    )


def admin_main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            *main_menu_kb().keyboard,
            [KeyboardButton(text="🛠 Управление")],
        ],
        resize_keyboard=True,
    )


def weather_market_kb(market_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔬 Анализировать", callback_data=f"weather:analyze:{market_id}")],
            [InlineKeyboardButton(text="◀️ Назад", callback_data="back:main")],
        ]
    )


def analysis_mode_kb(market_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Быстрый", callback_data=f"analyze:quick:{market_id}"),
                InlineKeyboardButton(text="Глубокий", callback_data=f"analyze:deep:{market_id}"),
            ],
            [InlineKeyboardButton(text="◀️ Назад", callback_data="back:main")],
        ]
    )


def signal_actions_kb(market_id: str, signal_id: int, slug: str | None = None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    if slug:
        rows.append(
            [
                InlineKeyboardButton(text="🔗 Polymarket", url=f"https://polymarket.com/event/{slug}"),
                InlineKeyboardButton(text="🔄 Обновить", callback_data=f"signal:refresh:{signal_id}"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(text="🔬 Переанализировать", callback_data=f"weather:analyze:{market_id}"),
                InlineKeyboardButton(text="◀️ Назад", callback_data="back:main"),
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(text="🔬 Переанализировать", callback_data=f"weather:analyze:{market_id}"),
                InlineKeyboardButton(text="🔄 Обновить", callback_data=f"signal:refresh:{signal_id}"),
            ]
        )
        rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="back:main")])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def trade_confirm_kb(market_id: str, side: str, size: float) -> InlineKeyboardMarkup:
    size_str = f"{size:.2f}".replace(".", "_")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"✅ Открыть ${size:.2f}",
                    callback_data=f"trade:confirm:{market_id}:{side}:{size_str}",
                ),
                InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"),
            ],
        ]
    )


def back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="back:main")]]
    )


def back_portfolio_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="◀️ Портфель", callback_data="back:portfolio")]]
    )


def back_to_real_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="◀️ Реальный портфель", callback_data="back:real_portfolio")]]
    )


def pagination_kb(page: int, total: int, prefix: str) -> InlineKeyboardMarkup | None:
    buttons = []
    row = []
    if page > 0:
        row.append(InlineKeyboardButton(text="◀️ Пред", callback_data=f"{prefix}:page:{page - 1}"))
    if (page + 1) * 10 < total:
        row.append(InlineKeyboardButton(text="След ▶️", callback_data=f"{prefix}:page:{page + 1}"))
    if row:
        buttons.append(row)
    return InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None


def top_dates_kb(dates: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for d in dates:
        rows.append([
            InlineKeyboardButton(
                text=f"📅 {d['label']} — {d['count']} рынков",
                callback_data=f"top:date:{d['date']}:0",
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def top_date_page_kb(date_str: str, page: int, total: int, per_page: int = 8) -> InlineKeyboardMarkup:
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️ Пред", callback_data=f"top:date:{date_str}:{page - 1}"))
    total_pages = (total + per_page - 1) // per_page
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
    if (page + 1) * per_page < total:
        nav.append(InlineKeyboardButton(text="След ▶️", callback_data=f"top:date:{date_str}:{page + 1}"))
    rows = []
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="◀️ К датам", callback_data="top:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_period_kb(active: int = 0) -> InlineKeyboardMarkup:
    periods = [(1, "1д"), (3, "3д"), (7, "7д"), (30, "30д")]
    period_row = []
    for days, label in periods:
        text = f"[{label}]" if days == active else label
        period_row.append(InlineKeyboardButton(text=text, callback_data=f"demo:history:{days}"))
    export_row = []
    for days, label in periods:
        export_row.append(InlineKeyboardButton(text=f"📥 {label}", callback_data=f"demo:export:{days}"))
    wins_losses_row = [
        InlineKeyboardButton(text="✅ Удачные", callback_data=f"demo:wins:{active}"),
        InlineKeyboardButton(text="❌ Неудачные", callback_data=f"demo:losses:{active}"),
    ]
    return InlineKeyboardMarkup(inline_keyboard=[
        period_row,
        wins_losses_row,
        export_row,
        [InlineKeyboardButton(text="◀️ Портфель", callback_data="back:portfolio")],
    ])


def real_history_period_kb(active: int = 0) -> InlineKeyboardMarkup:
    periods = [(1, "1д"), (3, "3д"), (7, "7д"), (30, "30д")]
    period_row = []
    for days, label in periods:
        text = f"[{label}]" if days == active else label
        period_row.append(InlineKeyboardButton(text=text, callback_data=f"real:history:{days}"))
    return InlineKeyboardMarkup(inline_keyboard=[
        period_row,
        [InlineKeyboardButton(text="◀️ Реальный портфель", callback_data="back:real_portfolio")],
    ])


def demo_portfolio_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Позиции", callback_data="demo:open"),
                InlineKeyboardButton(text="📜 История", callback_data="demo:history"),
            ],
            [
                InlineKeyboardButton(text="📈 Статистика 7д", callback_data="demo:stats7"),
                InlineKeyboardButton(text="⚙️ Настройки", callback_data="demo:settings"),
            ],
        ]
    )


def demo_settings_kb(enabled: bool, bet_min: float, bet_max: float, budget: float = 1000.0) -> InlineKeyboardMarkup:
    icon = "✅" if enabled else "❌"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{icon} Демо-торговля", callback_data="demo_cfg:toggle")],
        [
            InlineKeyboardButton(text="-$100", callback_data="demo_cfg:budget:-100"),
            InlineKeyboardButton(text=f"Бюджет ${budget:.0f}", callback_data="demo_cfg:noop"),
            InlineKeyboardButton(text="+$100", callback_data="demo_cfg:budget:+100"),
        ],
        [
            InlineKeyboardButton(text="-$1", callback_data="demo_cfg:bet_min:-1"),
            InlineKeyboardButton(text=f"Мин ${bet_min:.0f}", callback_data="demo_cfg:noop"),
            InlineKeyboardButton(text="+$1", callback_data="demo_cfg:bet_min:+1"),
        ],
        [
            InlineKeyboardButton(text="-$1", callback_data="demo_cfg:bet_max:-1"),
            InlineKeyboardButton(text=f"Макс ${bet_max:.0f}", callback_data="demo_cfg:noop"),
            InlineKeyboardButton(text="+$1", callback_data="demo_cfg:bet_max:+1"),
        ],
        [InlineKeyboardButton(text="◀️ Портфель", callback_data="back:portfolio")],
    ])


def real_portfolio_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Позиции", callback_data="real:open"),
                InlineKeyboardButton(text="📜 История", callback_data="real:history"),
            ],
            [
                InlineKeyboardButton(text="📈 Статистика", callback_data="real:stats"),
                InlineKeyboardButton(text="⚙️ Настройки", callback_data="real:settings"),
            ],
        ]
    )


def real_settings_kb(
    enabled: bool,
    budget: float,
    bet_min: float,
    bet_max: float,
    goal: float = 200.0,
    primary_city: str = "london",
    primary_second_enabled: bool = False,
    secondary_city: str = "",
    secondary_city_enabled: bool = False,
    primary_bet_min: float | None = None,
    primary_bet_max: float | None = None,
    secondary_second_enabled: bool = False,
    secondary_bet_min: float | None = None,
    secondary_bet_max: float | None = None,
    risk_pct: float = 20.0,
) -> InlineKeyboardMarkup:
    icon = "✅" if enabled else "❌"
    primary_icon = "✅" if primary_second_enabled else "❌"
    secondary_icon = "✅" if secondary_city_enabled else "❌"
    secondary_label = secondary_city.title() if secondary_city else "не выбран"
    primary_range = (
        f" · ${primary_bet_min:.1f}–${primary_bet_max:.1f}"
        if primary_bet_min is not None and primary_bet_max is not None else ""
    )
    secondary_range = (
        f" · до {2 if secondary_second_enabled else 1}"
        f" · ${secondary_bet_min:.1f}–${secondary_bet_max:.1f}"
        if secondary_bet_min is not None and secondary_bet_max is not None else ""
    )
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{icon} Реальная торговля", callback_data="real_cfg:toggle")],
        [InlineKeyboardButton(text="🧪 Эксперимент: вкл./выкл.", callback_data="exp:view")],
        [InlineKeyboardButton(text="🛡 Минимальный капитал кошелька", callback_data="eqf:view")],
        [InlineKeyboardButton(
            text=f"{primary_icon} {primary_city.title()}: до {2 if primary_second_enabled else 1}{primary_range}",
            callback_data=f"real_cfg:city_profile:{primary_city.replace(' ', '_')}",
        )],
        [InlineKeyboardButton(
            text=f"{secondary_icon} Второй город: {secondary_label}{secondary_range}",
            callback_data="real_cfg:city_menu",
        )],
        [
            InlineKeyboardButton(text="-$10", callback_data="real_cfg:budget:-10"),
            InlineKeyboardButton(text=f"Бюджет ${budget:.0f}", callback_data="real_cfg:noop"),
            InlineKeyboardButton(text="+$10", callback_data="real_cfg:budget:+10"),
        ],
        [
            InlineKeyboardButton(text="-$0.5", callback_data="real_cfg:bet_min:-0.5"),
            InlineKeyboardButton(text=f"Мин ${bet_min:.1f}", callback_data="real_cfg:noop"),
            InlineKeyboardButton(text="+$0.5", callback_data="real_cfg:bet_min:+0.5"),
        ],
        [
            InlineKeyboardButton(text="-$0.5", callback_data="real_cfg:bet_max:-0.5"),
            InlineKeyboardButton(text=f"Макс ${bet_max:.1f}", callback_data="real_cfg:noop"),
            InlineKeyboardButton(text="+$0.5", callback_data="real_cfg:bet_max:+0.5"),
        ],
        [
            InlineKeyboardButton(text="-$10", callback_data="real_cfg:goal:-10"),
            InlineKeyboardButton(text=f"Цель ${goal:.0f}", callback_data="real_cfg:noop"),
            InlineKeyboardButton(text="+$10", callback_data="real_cfg:goal:+10"),
        ],
        [
            InlineKeyboardButton(text="−1%", callback_data="real_cfg:risk:-1"),
            InlineKeyboardButton(text=f"Риск {risk_pct:.0f}%", callback_data="real_cfg:noop"),
            InlineKeyboardButton(text="+1%", callback_data="real_cfg:risk:+1"),
        ],
        [InlineKeyboardButton(text="◀️ Портфель", callback_data="back:real_portfolio")],
    ])


def real_city_settings_kb(
    primary_city: str,
    secondary_city: str,
    secondary_city_enabled: bool,
    cities: tuple[str, ...],
) -> InlineKeyboardMarkup:
    rows = []
    selectable = [city for city in cities if city != primary_city]
    for i in range(0, len(selectable), 2):
        row = []
        for city in selectable[i:i + 2]:
            marker = "● " if city == secondary_city else ""
            row.append(InlineKeyboardButton(
                text=f"{marker}{city.title()}",
                callback_data=f"real_cfg:city_select:{city.replace(' ', '_')}",
            ))
        rows.append(row)
    toggle_icon = "✅" if secondary_city_enabled else "❌"
    rows.append([InlineKeyboardButton(
        text=f"{toggle_icon} Торговля вторым городом",
        callback_data="real_cfg:city_toggle",
    )])
    if secondary_city:
        rows.append([InlineKeyboardButton(
            text=f"⚙️ Профиль {secondary_city.title()}: сделки и ставка",
            callback_data=f"real_cfg:city_profile:{secondary_city.replace(' ', '_')}",
        )])
    rows.append([InlineKeyboardButton(text="◀️ Настройки", callback_data="real:settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def real_city_profile_kb(
    city: str,
    second_enabled: bool,
    bet_min: float,
    bet_max: float,
) -> InlineKeyboardMarkup:
    encoded = city.replace(" ", "_")
    icon = "✅" if second_enabled else "❌"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"{icon} До {2 if second_enabled else 1} одновременных сделок",
            callback_data=f"real_cfg:city_second:{encoded}",
        )],
        [
            InlineKeyboardButton(
                text="−$0.5",
                callback_data=f"real_cfg:city_bet_min:{encoded}:-0.5",
            ),
            InlineKeyboardButton(
                text=f"Мин ${bet_min:.1f}",
                callback_data="real_cfg:noop",
            ),
            InlineKeyboardButton(
                text="+$0.5",
                callback_data=f"real_cfg:city_bet_min:{encoded}:0.5",
            ),
        ],
        [
            InlineKeyboardButton(
                text="−$0.5",
                callback_data=f"real_cfg:city_bet_max:{encoded}:-0.5",
            ),
            InlineKeyboardButton(
                text=f"Макс ${bet_max:.1f}",
                callback_data="real_cfg:noop",
            ),
            InlineKeyboardButton(
                text="+$0.5",
                callback_data=f"real_cfg:city_bet_max:{encoded}:0.5",
            ),
        ],
        [InlineKeyboardButton(text="◀️ Настройки", callback_data="real:settings")],
    ])


def portfolio_manage_kb(demo_enabled: bool, real_enabled: bool) -> InlineKeyboardMarkup:
    demo_icon = "✅" if demo_enabled else "❌"
    real_icon = "✅" if real_enabled else "❌"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=f"{demo_icon} Демо-портфель",
                callback_data="portfoliomng:toggle:demo",
            ),
            InlineKeyboardButton(
                text=f"{real_icon} Реальный портфель",
                callback_data="portfoliomng:toggle:real",
            ),
        ],
        [InlineKeyboardButton(text="◀️ Управление", callback_data="back:admin")],
    ])


def admin_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔄 Запустить скан", callback_data="admin:scan"),
            InlineKeyboardButton(text="📊 Калибровка", callback_data="admin:calibration"),
        ],
        [
            InlineKeyboardButton(text="🧠 Просмотр Skills", callback_data="admin:skills"),
            InlineKeyboardButton(text="⚡ Обновить Skills", callback_data="admin:update_skills"),
        ],
        [
            InlineKeyboardButton(text="🔧 Force Settle", callback_data="admin:force_settle"),
            InlineKeyboardButton(text="🗄 Статистика БД", callback_data="admin:db_stats"),
        ],
    ])


def trade_list_kb(trade_ids: list, back_cb: str = "back:portfolio") -> InlineKeyboardMarkup:
    rows = []
    for i, tid in enumerate(trade_ids[:10], 1):
        rows.append([InlineKeyboardButton(text=f"#{i} Сделка #{tid}", callback_data=f"demo:trade:{tid}")])
    rows.append([InlineKeyboardButton(text="◀️ Портфель", callback_data=back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def real_budget_kb(budget: float, bet_min: float, bet_max: float) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"-$10", callback_data="rbudget:budget:-10"),
            InlineKeyboardButton(text=f"Бюджет ${budget:.0f}", callback_data="rbudget:noop"),
            InlineKeyboardButton(text=f"+$10", callback_data="rbudget:budget:+10"),
        ],
        [
            InlineKeyboardButton(text=f"-$0.5", callback_data="rbudget:bet_min:-0.5"),
            InlineKeyboardButton(text=f"Мин ${bet_min:.1f}", callback_data="rbudget:noop"),
            InlineKeyboardButton(text=f"+$0.5", callback_data="rbudget:bet_min:+0.5"),
        ],
        [
            InlineKeyboardButton(text=f"-$0.5", callback_data="rbudget:bet_max:-0.5"),
            InlineKeyboardButton(text=f"Макс ${bet_max:.1f}", callback_data="rbudget:noop"),
            InlineKeyboardButton(text=f"+$0.5", callback_data="rbudget:bet_max:+0.5"),
        ],
        [
            InlineKeyboardButton(text="◀️ Управление", callback_data="back:admin"),
        ],
    ])

def ai_analysis_kb(model: str = "deepseek", portfolio: str = "demo", period: int = 7) -> InlineKeyboardMarkup:
    def mk(text: str, action: str, m: str, p: str, d: int) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=f"ai:{action}:{m}:{p}:{d}")

    models = [("deepseek", "DeepSeek"), ("grok", "Grok"), ("openai", "OpenAI")]
    portfolios = [("demo", "💼 Демо"), ("real", "💰 Реал"), ("both", "📊 Оба")]
    periods = [1, 3, 7, 30]

    model_row = [
        mk(f"[{label}]" if m == model else label, "menu", m, portfolio, period)
        for m, label in models
    ]
    portfolio_row = [
        mk(f"[{label}]" if p == portfolio else label, "menu", model, p, period)
        for p, label in portfolios
    ]
    period_row = [
        mk(f"[{d}д]" if d == period else f"{d}д", "menu", model, portfolio, d)
        for d in periods
    ]

    return InlineKeyboardMarkup(inline_keyboard=[
        model_row,
        portfolio_row,
        period_row,
        [InlineKeyboardButton(text="🚀 Запустить анализ", callback_data=f"ai:run:{model}:{portfolio}:{period}")],
        [InlineKeyboardButton(text="📅 Отчёт", callback_data="ai:report")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="back:main")],
    ])


def backtest_kb(period: str = "ytd") -> InlineKeyboardMarkup:
    periods = [
        ("7d", "7д"),
        ("30d", "30д"),
        ("ytd", "YTD"),
        ("all", "Вся"),
    ]
    period_row = [
        InlineKeyboardButton(
            text=f"[{label}]" if key == period else label,
            callback_data=f"bt:menu:{key}",
        )
        for key, label in periods
    ]
    return InlineKeyboardMarkup(inline_keyboard=[
        period_row,
        [InlineKeyboardButton(text="🚀 Запустить replay", callback_data=f"bt:run:{period}")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="back:main")],
    ])
