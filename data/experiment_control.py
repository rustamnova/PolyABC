"""Pure explicit experiment toggle used only by the admin confirmation UI."""
from copy import deepcopy
import hashlib
import json

def revision(settings):
    # Bind confirmation to the entire current settings document.
    return hashlib.sha256(json.dumps(settings,sort_keys=True).encode()).hexdigest()[:16]

def profile(settings):
    value=settings.get('real_experiment')
    if not isinstance(value,dict) or type(value.get('enabled')) is not bool:
        raise ValueError('Профиль эксперимента отсутствует или повреждён.')
    if not value.get('started_at') or not value.get('expires_at'):
        raise ValueError('В профиле отсутствуют даты. Изменение отменено.')
    return value

def updated(settings, target, expected):
    if type(target) is not bool:
        raise ValueError('Некорректное действие.')
    current=profile(settings)
    if revision(settings)!=expected:
        raise ValueError('Настройки уже изменились. Откройте экран заново.')
    if current['enabled']==target:
        raise ValueError('Режим уже установлен. Откройте экран заново.')
    result=deepcopy(settings)
    result['real_experiment']['enabled']=target
    return result
