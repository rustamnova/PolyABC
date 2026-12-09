"""Pure finality validation shared by real, paper and calibration settlement."""
import json
import math

OFFICIAL_SOURCES = {"polymarket_gamma", "polymarket_closed_position"}

def as_list(value):
    if isinstance(value, list):
        return value
    try:
        result = json.loads(value)
        return result if isinstance(result, list) else []
    except (ValueError, TypeError):
        return []

def final_binary_outcome(market: dict):
    """A 98-cent quote or merely expired market is NOT a final resolution."""
    if market.get("closed") is not True:
        return None
    if str(market.get("umaResolutionStatus") or "").lower() != "resolved":
        return None
    outcomes = [str(x).upper() for x in as_list(market.get("outcomes"))]
    try:
        prices = [float(x) for x in as_list(market.get("outcomePrices"))]
    except (ValueError, TypeError):
        return None
    if sorted(outcomes) != ["NO", "YES"] or len(prices) != 2:
        return None
    if not all(math.isfinite(x) for x in prices) or sorted(prices) != [0.0, 1.0]:
        return None
    return outcomes[prices.index(1.0)]
