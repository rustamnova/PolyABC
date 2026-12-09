"""Admin-only draft/confirm UI for the minimum live-equity guard."""
from aiogram import Router, F
from aiogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
from config import ADMIN_IDS
from data.bot_settings import save_bot_settings
from data.equity_floor import configured, load_settings, updated, validate, MIN_CENTS, MAX_CENTS
from data.experiment_control import revision
from data.experiment_policy import get_experiment

router = Router()


def screen(settings, cents=None):
    current = configured(settings)
    cents = round(current * 100) if cents is None else cents
    draft = validate(cents / 100)
    rev = revision(settings)
    mode = ('Эксперимент включён: действует отдельный порог $5.00; '
            'этот параметр применяется только после выключения эксперимента.'
            if get_experiment(settings) else 'Обычный режим: применяется этот порог.')
    text = (
        '<b>Минимальный капитал для новых входов</b>\n\n'
        f'Сохранённый порог: <b>${current:.2f}</b>\n'
        f'Выбранный порог: <b>${draft:.2f}</b> (ещё не сохранён)\n\n'
        f'{mode}\n\n'
        'Сравнивается с live equity: деньги плюс рыночная стоимость позиций, '
        'а не с бюджетом бота. Ниже порога новые входы блокируются.\n\n'
        'Снижение ослабляет защиту капитала и может разрешить новые реальные '
        'сделки при включённой торговле. Прибыль не гарантируется. '
        'Лимиты ставок, риска и остальные проверки сохраняются; '
        'достаточного баланса и подходящего сигнала всё равно может не быть.\n\n'
        'Диапазон настройки: $1–$1000. Это не рекомендация размера кошелька.')
    rows = []
    buttons = []
    for delta in (-500, -100, 100, 500):
        target = cents + delta
        if MIN_CENTS <= target <= MAX_CENTS:
            buttons.append(Button(text=f'{delta / 100:+.0f}$', callback_data=f'eqf:edit:{target}:{rev}'))
    rows.append(buttons)
    rows.append([Button(text=f'${v}', callback_data=f'eqf:edit:{v * 100}:{rev}') for v in (1, 5, 10, 15, 20)])
    if draft != current:
        rows.append([Button(text='Сохранить выбранный порог…', callback_data=f'eqf:ask:{cents}:{rev}')])
    rows.append([Button(text='◀️ Настройки (без сохранения)', callback_data='real:settings')])
    return text, Markup(inline_keyboard=rows)


@router.callback_query(F.data.startswith('eqf:'))
async def equity_floor_callback(cb):
    if not cb.from_user or cb.from_user.id not in ADMIN_IDS:
        await cb.answer('Только для администратора.', show_alert=True)
        return
    try:
        settings = load_settings()
        parts = cb.data.split(':')
        if parts == ['eqf', 'view']:
            text, kb = screen(settings)
        elif len(parts) == 4 and parts[1] in ('edit', 'ask', 'apply'):
            cents = int(parts[2])
            if parts[3] != revision(settings):
                raise ValueError('Настройки уже изменились. Откройте экран заново.')
            target = validate(cents / 100)
            if parts[1] == 'edit':
                text, kb = screen(settings, cents)
            elif parts[1] == 'ask':
                updated(settings, cents, parts[3])  # Validate without saving.
                direction = 'Снижение ослабляет защиту капитала.' if target < configured(settings) else 'Повышение может заблокировать новые входы.'
                text = (
                    '<b>Подтвердите изменение порога</b>\n\n'
                    f'${configured(settings):.2f} → <b>${target:.2f}</b>\n\n'
                    f'{direction} При включённой торговле и выполнении остальных '
                    'условий возможны реальные сделки уже на следующем скане.\n\n'
                    'Меняется только обычный порог капитала. Экспериментальный '
                    'порог $5, переключатель торговли и остальные лимиты не меняются.')
                kb = Markup(inline_keyboard=[
                    [Button(text=f'Подтверждаю порог ${target:.2f}', callback_data=f'eqf:apply:{cents}:{parts[3]}')],
                    [Button(text='Отмена', callback_data='eqf:view')]])
            else:
                new = updated(settings, cents, parts[3])
                save_bot_settings(new)
                text, kb = screen(new)
                text = f'✅ Порог сохранён: ${target:.2f}.\n\n' + text
        else:
            raise ValueError('Неизвестное действие.')
    except (ValueError, OSError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else 'Не удалось сохранить настройки. Проверьте порог заново.'
        await cb.answer(message, show_alert=True)
        return
    await cb.answer()
    await cb.message.edit_text(text, parse_mode='HTML', reply_markup=kb)
