"""Explicit, bounded live data-collection regime; disabled by default.

Does not place orders. Legacy performance bans are not evidence for this new
station-verified regime, but manual pauses and execution/data guards still apply.
"""
from datetime import datetime, timezone
import math

EXPERIMENT_CITIES = (
    'london', 'denver', 'houston', 'new york', 'singapore',
    'chicago', 'helsinki', 'dallas',
)
EXPERIMENT_ID = 'station_verified_collection_v1'


def experiment_order_cap(profile):
    """Validated configured ceiling; legacy profiles retain $3 until changed.

    This reader never writes settings or enables execution. Malformed values
    fail closed. The maximum supported ceiling is the owner's requested $3.50.
    """
    raw = (profile or {}).get('max_order_usd', 3.0)
    if isinstance(raw, bool):
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return min(value, 3.5)


def get_experiment(settings=None):
    if settings is None:
        from data.bot_settings import get_bot_settings
        settings = get_bot_settings()
    value = settings.get('real_experiment', {})
    if not isinstance(value, dict) or value.get('enabled') is not True:
        return None
    return value


def experiment_cities(settings=None):
    profile = get_experiment(settings)
    if not profile:
        return []
    return [c for c in profile.get('cities', []) if c in EXPERIMENT_CITIES]


def experiment_window_reason(profile, now=None):
    if not profile:
        return None
    now = now or datetime.now(timezone.utc)
    try:
        start = datetime.fromisoformat(profile['started_at'])
        end = datetime.fromisoformat(profile['expires_at'])
        if start.tzinfo is None or end.tzinfo is None or end <= start:
            raise ValueError('invalid experiment window')
        if now < start:
            return 'experiment not started'
        if now >= end:
            return 'experiment expired: review results before new entries'
    except (KeyError, TypeError, ValueError):
        return 'experiment window invalid: new entries blocked'
    return None


def experiment_label(settings=None):
    p = get_experiment(settings)
    if not p:
        return ''
    cities = ', '.join(c.title() for c in experiment_cities(settings))
    return (f'{EXPERIMENT_ID}: {cities}. 1 позиция одновременно, '
            f'до 12 входов, максимум \u0024{experiment_order_cap(p):.2f} на вход. Порог модели: 16% до расходов, '
            f'10% после лимитной цены и расчётной комиссии. До {p.get("expires_at", "INVALID")}. '
            'Обычные слоты двух городов и старые автоблокировки не применяются. '
            'Ручные паузы, баланс, станция, качество и риск проверяются. '
            'Это сбор статистики, не подтверждённая прибыльная стратегия.')
