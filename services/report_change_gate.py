"""Notification-only gate. SELECT-only DB; never changes trading policy."""
import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

STATE = Path(__file__).resolve().parents[1] / 'report_notification_state'

def cents(value):
    return int((Decimal(str(value)) * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))

def changed(previous, current, moved=False):
    return previous is None or moved or previous['signature'] != current['signature']

async def snapshot(since=None, alerts=()):
    import asyncpg
    from config import DATABASE_URL
    conn = await asyncpg.connect(DATABASE_URL, command_timeout=20,
        server_settings={'default_transaction_read_only': 'on'})
    try:
        async with conn.transaction(readonly=True, isolation='repeatable_read'):
            eq = await conn.fetchrow('SELECT ts,cash_usd,positions_value_usd,equity_usd FROM real_equity_snapshots ORDER BY ts DESC LIMIT 1')
            if not eq or (datetime.now(timezone.utc)-eq['ts']).total_seconds() > 3600:
                raise ValueError('Missing or stale equity snapshot')
            orders = [dict(r) for r in await conn.fetch('SELECT id,status,side,price,size_usd,pnl_usd FROM real_orders WHERE user_id=1 ORDER BY id')]
            moved = False
            if since:
                bounds = await conn.fetchrow('SELECT min(cash_usd) c0,max(cash_usd) c1,min(positions_value_usd) p0,max(positions_value_usd) p1,min(equity_usd) e0,max(equity_usd) e1 FROM real_equity_snapshots WHERE ts >= $1', datetime.fromisoformat(since))
                moved = any(bounds[a] is not None and cents(bounds[a]) != cents(bounds[b]) for a,b in [('c0','c1'),('p0','p1'),('e0','e1')])
    finally:
        await conn.close()
    from data.bot_settings import get_bot_settings
    settings = get_bot_settings()
    stake_settings = {k:v for k,v in settings.items() if k.startswith('real_') and any(w in k for w in ('bet','budget','risk','max_open','experiment','min_equity'))}
    payload = {'orders': orders, 'cash': cents(eq['cash_usd']),
        'positions': cents(eq['positions_value_usd']), 'equity': cents(eq['equity_usd']),
        'stakes': stake_settings, 'alerts': sorted(alerts)}
    sig = hashlib.sha256(json.dumps(payload,default=str,sort_keys=True).encode()).hexdigest()
    return {'signature':sig,'ts':eq['ts'].isoformat()}, moved

def state_path(channel, recipient):
    if channel not in ('wallet','brief','observer'):
        raise ValueError('Unknown report channel')
    key = hashlib.sha256(str(recipient).encode()).hexdigest()[:24]
    return STATE / (channel + '_' + key + '.json')

def save(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value),encoding='utf-8')
    temp.replace(path)

async def send_if_changed(bot, recipient, text, *, channel, alerts=(), **kwargs):
    path = state_path(channel,recipient)
    try:
        previous = json.loads(path.read_text()) if path.exists() else None
        current, moved = await snapshot(previous['ts'] if previous else None, alerts)
    except Exception:
        # Unknown data must never be silently classified as unchanged.
        return await bot.send_message(recipient, '⚠️ Не удалось проверить изменения данных; сводка требует проверки.\n\n' + text, **kwargs)
    if not changed(previous,current,moved):
        return None
    result = await bot.send_message(recipient,text,**kwargs)
    save(path,current)  # Failed send must remain eligible for retry.
    return result
