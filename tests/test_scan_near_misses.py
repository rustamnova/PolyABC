from services.scan_near_misses import friendly_reason, rank_near_misses, reason_code


def test_configured_city_is_ranked_before_unconfigured_higher_edge():
    rows = [
        {"signal_id": 1, "city": "moscow", "edge": 0.40, "slug": "m", "reason": "city 'moscow' not allowed"},
        {"signal_id": 2, "city": "houston", "edge": 0.31, "slug": "h", "reason": "city 'houston' not allowed"},
    ]
    result = rank_near_misses(rows, ["london", "houston"])
    assert result[0]["signal_id"] == 2
    assert result[0]["configured_city"] is True
    assert "автоаудитом" in result[0]["reason_display"]


def test_duplicate_event_is_shown_once_with_best_edge():
    rows = [
        {"signal_id": 1, "city": "london", "edge": 0.24, "slug": "same", "reason": "already have active position"},
        {"signal_id": 2, "city": "london", "edge": 0.29, "slug": "same", "reason": "already have position in same event"},
    ]
    result = rank_near_misses(rows, ["london"])
    assert [row["signal_id"] for row in result] == [2]


def test_reason_labels_cover_risk_and_price():
    assert reason_code("projected active risk $7 > $6 cap") == "risk"
    assert "лимит риска" in friendly_reason("projected active risk $7 > $6 cap")
    assert reason_code("quality filter: entry_too_expensive") == "price"
    assert "цена входа" in friendly_reason("quality filter: entry_too_expensive")
