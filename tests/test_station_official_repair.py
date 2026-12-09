import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal

from services.rules_parser import extract_resolution_station, parse_market_rules
from services.official_outcomes import final_binary_outcome
from services.official_paper_reconciler import result_values
from data.weather_api import resolve_station_context, _forecast_location, _target_local_date, _city_timezone

def test_noaa_station_beats_city_and_event_default():
    rules = parse_market_rules({'title':'Highest temperature in Denver',
        'resolutionSource':'https://www.weather.gov/wrh/timeseries?site=kden'},
        {'question':'Highest temperature in Denver',
         'resolutionSource':'https://www.weather.gov/wrh/timeseries?site=kbkf'})
    assert rules['station_code']=='KBKF'
    assert rules['timezone']=='America/Denver'
    assert rules['is_tradeable']

def test_missing_station_does_not_guess_city():
    rules = parse_market_rules({'title':'Highest temperature in Denver',
        'resolutionSource':'https://weather.gov'})
    assert rules['station_code'] is None
    assert not rules['is_tradeable']

def test_spoofed_host_and_conflicting_station_rejected():
    assert extract_resolution_station('https://weather.gov.attacker.test/?site=KBKF') is None
    assert extract_resolution_station('https://weather.gov/?site=KBKF&site=KDEN') is None
    assert extract_resolution_station('https://www.wunderground.com/history/daily/gb/london/EGLC/date/2026-09-24')=='EGLC'

def test_station_coordinates_and_summer_timezone():
    context=asyncio.run(resolve_station_context('london','EGLC'))
    assert _forecast_location('london',context)[:3]==(51.505,0.055,'EGLC')
    summer=datetime(2026,7,1,tzinfo=timezone.utc).astimezone(_city_timezone('london',context))
    assert summer.hour==1
    denver=asyncio.run(resolve_station_context('denver','KBKF'))
    assert _forecast_location('denver',denver)[:3]==(39.713,-104.758,'KBKF')

def test_weather_date_is_calendar_label_even_east_of_utc():
    target=datetime(2026,9,24,12,tzinfo=timezone.utc)
    assert str(_target_local_date('auckland',target))=='2026-09-24'

def payload(**kwargs):
    return dict(closed=True,umaResolutionStatus='resolved',outcomes=['Yes','No'],outcomePrices=['1','0'],**kwargs)

def test_finality_not_inferred_from_quote_or_closed_alone():
    p=payload()
    assert final_binary_outcome(p)=='YES'
    for changes in ({'closed':False},{'umaResolutionStatus':'proposed'},
                    {'outcomePrices':['.98','.02']},{'outcomePrices':['NaN','0']},
                    {'outcomePrices':['1','1']},{'outcomes':['No','No']}):
        assert final_binary_outcome({**p,**changes}) is None

def test_official_outcomes_correct_four_reported_shadows():
    trades=[('NO',2.5,.52,'YES'),('NO',2.5,.495,'NO'),
            ('NO',2.5,.56,'YES'),('NO',2.5,.595,'NO')]
    assert sum(result_values(*t)[0] for t in trades)==Decimal('-.75')

def test_forecasts_are_isolated_by_station(monkeypatch):
    from data import weather_api as weather
    contexts=[]
    async def provider(city,date,station_context=None):
        contexts.append(station_context)
        return {'temp_max_c':20,'temp_min_c':10,'precip_mm':0}
    async def ensemble(city,date,station_context=None):
        contexts.append(station_context)
        lat,lon,icao,offset=weather._forecast_location(city,station_context)
        return {'temp_max_c':20,'temp_min_c':10,'precip_mm':0,'n_models':2,
                'lat':lat,'lon':lon,'icao':icao,'tz_offset':offset,'date':'2026-09-25'}
    monkeypatch.setattr(weather,'fetch_openmeteo_ensemble',ensemble)
    monkeypatch.setattr(weather,'fetch_weatherapi',provider)
    monkeypatch.setattr(weather,'fetch_metno',provider)
    weather._forecast_cache.clear()
    day=datetime(2026,9,25,12,tzinfo=timezone.utc)
    result=asyncio.run(weather.fetch_combined_forecast('london',day,station_code='EGLC'))
    assert result['icao']=='EGLC' and result['station_verified']
    assert len(contexts)==3 and all(c['icao']=='EGLC' for c in contexts)
    assert ('london','EGLC','2026-09-25') in weather._forecast_cache
