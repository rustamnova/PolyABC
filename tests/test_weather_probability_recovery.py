from analysis.weather_analyzer import _blend_weather_with_market, _taker_net_edge


def test_market_prior_shrinks_weather_only_edge() -> None:
    p_market = 0.425
    p_weather = 0.129

    p_final = _blend_weather_with_market(
        p_market=p_market,
        p_weather=p_weather,
        confidence="high",
        liquidity=10_000,
    )

    assert p_weather < p_final < p_market
    assert (p_market - p_final) < (p_market - p_weather)
    assert (p_market - p_final) < 0.24


def test_thin_market_still_does_not_copy_weather_probability() -> None:
    p_market = 0.40
    p_weather = 0.10

    p_final = _blend_weather_with_market(
        p_market=p_market,
        p_weather=p_weather,
        confidence="medium",
        liquidity=500,
    )

    assert p_weather < p_final < p_market
    assert p_final > 0.20


def test_maker_rebate_cannot_approve_a_fak_trade() -> None:
    # A 15% gross edge used to pass the 14.4% analyzer threshold through the
    # maker branch, even though real_trader always submitted a FAK taker order.
    net_edge = _taker_net_edge(gross_edge=0.15, market_spread=0.0)

    assert abs(net_edge - 0.13) < 1e-12
    assert net_edge < 0.144
