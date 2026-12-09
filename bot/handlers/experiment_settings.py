"""Admin-only manual UI. No exchange calls or automatic experiment extension."""
import html
from aiogram import Router, F
from aiogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
from config import ADMIN_IDS
from data.bot_settings import get_bot_settings, save_bot_settings
from data.experiment_control import profile, revision, updated
from data.experiment_policy import experiment_window_reason

router=Router()

def screen(settings):
    p=profile(settings)
    enabled=p['enabled']
    reason=experiment_window_reason(p) if enabled else None
    text=(f"🧪 <b>Эксперимент: {'ВКЛ' if enabled else 'ВЫКЛ'}</b>\n\n"
          f"Срок (UTC): {html.escape(str(p['expires_at']))}\n"
          + (f"Ограничение: {html.escape(reason)}\n" if reason else '')
          + "\nПри выключении возвращается обычная стратегия с её городами, "
          "автоблокировками и лимитами. Экспериментальные ограничения срока, "
          "числа входов, размера ставки и допуска заменяются обычными правилами.\n\n"
          "Переключатель реальной торговли не меняется. Если он включён, "
          "обычный режим может открыть реальные сделки на следующем скане. "
          "Исполнение не гарантируется: остальные проверки продолжают действовать.\n\n"
          "Включение эксперимента не продлевает даты; истёкший срок блокирует входы.")
    kb=Markup(inline_keyboard=[
        [Button(text='Выключить эксперимент' if enabled else 'Включить эксперимент',callback_data=f'exp:ask:{0 if enabled else 1}')],
        [Button(text='◀️ Настройки',callback_data='real:settings')]])
    return text,kb

@router.callback_query(F.data.startswith('exp:'))
async def experiment_callback(cb):
    if not cb.from_user or cb.from_user.id not in ADMIN_IDS:
        await cb.answer('Только для администратора.',show_alert=True)
        return
    settings=get_bot_settings()
    try:
        parts=cb.data.split(':')
        if parts==['exp','view']:
            text,kb=screen(settings)
        elif len(parts)==3 and parts[1]=='ask' and parts[2] in ('0','1'):
            p=profile(settings)
            target=parts[2]=='1'
            if p['enabled']==target:
                raise ValueError('Режим уже изменён. Откройте настройки заново.')
            text=("<b>Подтвердите изменение режима</b>\n\n" +
                ("Включить эксперимент с прежними датами. Истёкший эксперимент заблокирует новые входы."
                 if target else "Выключить эксперимент и вернуть обычные правила допуска и лимиты. "
                 "При включённой реальной торговле возможны новые сделки на реальные деньги.") +
                "\n\nБудет изменён только флаг эксперимента; даты, настройки ставок и переключатель реальной торговли сохраняются.")
            kb=Markup(inline_keyboard=[
                [Button(text='Подтверждаю: включить' if target else 'Подтверждаю: выключить',callback_data=f'exp:apply:{int(target)}:{revision(settings)}')],
                [Button(text='Отмена',callback_data='exp:view')]])
        elif len(parts)==4 and parts[1]=='apply' and parts[2] in ('0','1'):
            new=updated(settings,parts[2]=='1',parts[3])
            save_bot_settings(new)
            text,kb=screen(new)
        else:
            raise ValueError('Неизвестное действие.')
    except ValueError as exc:
        await cb.answer(str(exc),show_alert=True)
        return
    await cb.answer()
    await cb.message.edit_text(text,parse_mode='HTML',reply_markup=kb)
