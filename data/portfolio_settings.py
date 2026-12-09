import json
import os

_FILE = os.path.join(os.path.dirname(__file__), "portfolio_settings.json")
_DEFAULT = {"demo_enabled": True}


def get_portfolio_settings() -> dict:
    if os.path.exists(_FILE):
        try:
            with open(_FILE) as f:
                return {**_DEFAULT, **json.load(f)}
        except Exception:
            pass
    return dict(_DEFAULT)


def save_portfolio_settings(settings: dict) -> None:
    with open(_FILE, "w") as f:
        json.dump(settings, f)
