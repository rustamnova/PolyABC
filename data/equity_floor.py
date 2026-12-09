"""User-controlled ordinary-mode entry floor; no exchange operations."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

from data.experiment_control import revision

KEY = 'real_min_equity_usd'
DEFAULT = 20.0
MIN_CENTS = 100
MAX_CENTS = 100000


def validate(value):
    try:
        amount = Decimal(str(value))
        if (not amount.is_finite() or amount < Decimal('1') or
                amount > Decimal('1000') or amount * 100 != (amount * 100).to_integral_value()):
            raise ValueError
        return float(amount)
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError('Порог должен быть от $1 до $1000 с точностью до цента.') from None


def configured(settings):
    if not isinstance(settings, dict):
        raise ValueError('Некорректный файл настроек.')
    return validate(settings.get(KEY, DEFAULT))


def load_settings():
    # Unlike the legacy reader, malformed/unreadable data must not silently
    # restore a lower default after the owner has configured a higher floor.
    from data.bot_settings import _FILE
    try:
        settings = json.loads(Path(_FILE).read_text(encoding='utf-8'))
        configured(settings)
        return settings
    except (OSError, ValueError, TypeError):
        raise ValueError('Не удалось прочитать порог капитала. Новые входы заблокированы.') from None


def minimum_live_equity(profile=None):
    if profile:
        return 5.0  # Preserve the separate experimental policy.
    try:
        return configured(load_settings())
    except ValueError:
        return float('inf')  # Fail closed, never silently relax the floor.


def updated(settings, cents, expected):
    configured(settings)
    if revision(settings) != expected:
        raise ValueError('Настройки уже изменились. Откройте экран заново.')
    if type(cents) is not int:
        raise ValueError('Некорректный порог.')
    target = validate(Decimal(cents) / 100)
    if target == configured(settings):
        raise ValueError('Порог не изменён.')
    result = deepcopy(settings)
    result[KEY] = target
    return result
