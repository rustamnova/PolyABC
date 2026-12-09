import json
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from data import bot_settings
from data.experiment_policy import experiment_window_reason, experiment_label
from services import real_trader


@pytest.fixture
def settings(tmp_path, monkeypatch):
    path = tmp_path / 'settings.json'
    monkeypatch.setattr(bot_settings, '_FILE', str(path))
    data = {
        'real_experiment': {'enabled': True, 'cities': ['london','dallas','helsinki'],
            'started_at': '2026-10-15T00:00:00+00:00',
            'expires_at': '2026-11-14T00:00:00+00:00'},
        'real_min_bet_usd': 1.25, 'real_max_bet_usd': 3,
        'real_max_active_risk_pct': 20, 'real_max_open_positions': 9,
        'real_auto_disabled_cities': ['dallas'],
        'real_paused_cities': ['helsinki'],
    }
    path.write_text(json.dumps(data))
    return data


def test_collection_scope_respects_manual_pauses_not_legacy_audit(settings):
    assert bot_settings.get_real_allowed_cities() == ['london','dallas','helsinki']
    assert real_trader._city_allowed('dallas')
    assert not real_trader._city_allowed('helsinki')
    assert not real_trader._city_allowed('seoul')
    assert bot_settings.get_real_max_open_positions() == 1
    assert bot_settings.get_real_city_position_limit('dallas') == 1


def test_collection_sizing_and_thresholds_do_not_use_legacy_win_rates(settings):
    assert real_trader._compute_bet_size({'city': 'dallas', 'edge': 0.9}) == 1.25
    assert real_trader._configured_hard_cap('dallas') == 3
    assert real_trader._required_edge_for_city('london') == 0.16
    assert real_trader._required_edge_for_city('dallas') == 0.16
    assert real_trader._exposure_cap_for_equity(22.33) == 0.20
    bot_settings.set_real_max_active_risk_pct(10)
    assert real_trader._exposure_cap_for_equity(22.33) == 0.10


def test_expiry_blocks_without_silently_switching_strategy(settings):
    p = settings['real_experiment']
    assert experiment_window_reason(p, datetime(2026,10,16,tzinfo=timezone.utc)) is None
    assert 'expired' in experiment_window_reason(p, datetime(2026,11,14,tzinfo=timezone.utc))
    assert 'not started' in experiment_window_reason(p, datetime(2026,10,14,tzinfo=timezone.utc))
    assert 'invalid' in experiment_window_reason({'enabled':True})
    assert '1 позиция' in experiment_label(settings)


def test_disabling_experiment_restores_legacy_policy(settings):
    settings['real_experiment']['enabled'] = False
    bot_settings.save_bot_settings(settings)
    assert bot_settings.get_real_allowed_cities() == ['london']
    assert not real_trader._city_allowed('dallas')
    assert real_trader._required_edge_for_city('london') == 0.24


def test_guard_blocks_pending_position_and_entry_limit(settings):
    import asyncio
    class Connection:
        def __init__(self, values): self.values = iter(values)
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def fetchval(self, *args): return next(self.values)
    class Pool:
        def __init__(self, values): self.conn = Connection(values)
        def acquire(self): return self.conn
    async def check(values):
        async def pool(): return Pool(values)
        with patch.object(real_trader,'get_pool',pool), patch.object(real_trader,'experiment_window_reason',return_value=None):
            return await real_trader._real_equity_guard()
    assert 'one position' in asyncio.run(check([1]))[1]
    assert '12 entries' in asyncio.run(check([0,12]))[1]


@pytest.mark.parametrize('change,expected', [
    ({}, 'preview'),
    ({'weather_station_verified': False}, 'station_unverified'),
    ({'metar_icao': 'KDEN'}, 'station_unverified'),
    ({'created_at': datetime(2020,1,1,tzinfo=timezone.utc)}, 'fresh signal'),
    ({'p_final': 0.48}, 'net edge'),
    ({'last_price_yes': 0.40, 'p_final': 0.1}, 'min order'),
])
def test_preview_uses_full_admission_but_never_signs_or_writes(settings, monkeypatch, change, expected):
    import asyncio
    signal = dict(market_id='example',advice='BUY_NO',edge=0.1919,p_market=0.5,
        p_final=0.3081,ensemble_mode='full',execution_quality='good',parse_confidence='high',
        city='dallas',days_ahead=1,source_spread_c=1,n_models=8,
        weather_station_verified=True,metar_icao='KDAL',
        resolution_url='https://www.weather.gov/wrh/timeseries?site=KDAL',
        clob_token_ids=['yes','no'],last_price_yes=0.5,created_at=datetime.now(timezone.utc))
    signal.update(change)
    class Connection:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def fetchrow(self, *args): return signal
        async def fetchval(self, *args): return 0
    class Pool:
        def acquire(self): return Connection()
    async def pool(): return Pool()
    async def balance(): return 22.334922
    async def used(): return 0
    async def guard(): return True, 'test guard'
    def never(): raise AssertionError('Preview must not sign or submit orders')
    monkeypatch.setattr(real_trader,'get_pool',pool)
    monkeypatch.setattr(real_trader,'get_clob_balance',balance)
    monkeypatch.setattr(real_trader,'_get_latest_live_equity_value',balance)
    monkeypatch.setattr(real_trader,'_get_budget_used',used)
    monkeypatch.setattr(real_trader,'_real_equity_guard',guard)
    monkeypatch.setattr(real_trader,'get_real_enabled',lambda:True)
    monkeypatch.setattr(real_trader,'get_real_budget_usd',lambda:100)
    monkeypatch.setattr(real_trader,'POLY_PRIVATE_KEY','test-placeholder')
    monkeypatch.setattr(real_trader,'POLY_API_KEY','test-placeholder')
    monkeypatch.setattr(real_trader,'_get_clob_client',never)
    result=asyncio.run(real_trader.place_real_order(1,preview_only=True))
    if expected == 'preview':
        assert result['preview_only'] is True
        assert result['size_usd'] == 2.65
    else:
        assert result is None
        assert expected in real_trader._last_real_skip_reason
