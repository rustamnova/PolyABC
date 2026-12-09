"""
Shared bot utilities.
"""
from datetime import datetime, timezone, timedelta

_MSK = timedelta(hours=3)


def fmt_dt(dt, fmt: str = "%d.%m %H:%M") -> str:
    """Format a datetime as 'DD.MM HH:MM UTC (HH:MM МСК)'.
    Accepts datetime objects or ISO strings. Returns '—' on None/error.
    """
    if dt is None:
        return "—"
    try:
        if isinstance(dt, str):
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        utc_str = dt.strftime(fmt)
        msk = dt + _MSK
        msk_str = msk.strftime("%H:%M")
        return f"{utc_str} UTC ({msk_str} МСК)"
    except Exception:
        return str(dt)[:16]


def fmt_time(dt) -> str:
    """Format only HH:MM UTC (HH:MM МСК) — no date."""
    if dt is None:
        return "—"
    try:
        if isinstance(dt, str):
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        utc_str = dt.strftime("%H:%M")
        msk_str = (dt + _MSK).strftime("%H:%M")
        return f"{utc_str} UTC ({msk_str} МСК)"
    except Exception:
        return str(dt)[:16]


def _to_utc(dt) -> datetime | None:
    if dt is None:
        return None
    try:
        if isinstance(dt, str):
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def fmt_market_timers(signal_created_at, end_date) -> str:
    """Return two counters: 'сигнал Xч назад | закроется через Yч (HH:MM МСК)'.
    Shows urgency: how stale the signal is, and how soon the market closes.
    """
    now = datetime.now(timezone.utc)
    parts = []

    created = _to_utc(signal_created_at)
    if created:
        age_h = (now - created).total_seconds() / 3600
        if age_h < 1:
            age_str = f"{int(age_h * 60)}мин"
        elif age_h < 24:
            age_str = f"{age_h:.1f}ч"
        else:
            age_str = f"{age_h / 24:.1f}д"
        parts.append(f"⏱ сигнал {age_str} назад")

    end = _to_utc(end_date)
    if end:
        diff_h = (end - now).total_seconds() / 3600
        msk_close = (end + _MSK).strftime("%H:%M %d.%m")
        if diff_h < 0:
            parts.append("🔴 рынок закрыт")
        elif diff_h < 1:
            parts.append(f"🔴 закроется через {int(diff_h * 60)}мин ({msk_close} МСК)")
        elif diff_h < 6:
            parts.append(f"🟠 закроется через {diff_h:.1f}ч ({msk_close} МСК)")
        elif diff_h < 24:
            parts.append(f"🟡 закроется через {diff_h:.1f}ч ({msk_close} МСК)")
        else:
            parts.append(f"🟢 закроется через {diff_h:.1f}ч ({msk_close} МСК)")

    return " | ".join(parts) if parts else ""


def safe_truncate(text: str, limit: int = 4096) -> str:
    """Truncate text at a newline boundary to avoid cutting HTML mid-tag."""
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit("\n", 1)[0]
    if not cut:
        cut = text[:limit]
    return cut + "\n<i>... (список обрезан)</i>"


def fmt_market_title(title: str) -> str:
    """Shorten Polymarket weather market title to compact form.

    "Will the highest temperature in Toronto be 18°C on April 18" -> "Toronto max 18°C"
    "Will the highest temperature in Seoul be 21°C or higher"     -> "Seoul max >=21°C"
    "Will the highest temperature in Chicago be between 68-69°F"  -> "Chicago max 68-69°F"
    """
    import re
    if not title:
        return ""
    t = title.strip()

    city_m = re.search(r"in ([A-Za-z\s]+?) be ", t)
    city = city_m.group(1).strip() if city_m else ""

    temp_m = re.search(r" be (.+?)(?:\s+on\s|\s*$)", t, re.IGNORECASE)
    temp_raw = temp_m.group(1).strip() if temp_m else ""

    # "X°C or higher" -> ">=X°C"
    temp_raw = re.sub(r"([\d.]+\s*[°℃CF]+)\s+or\s+higher", r">=" + r"\1", temp_raw, flags=re.IGNORECASE)
    # "between 68-69°F" -> "68-69°F"
    temp_raw = re.sub(r"between\s+", "", temp_raw, flags=re.IGNORECASE)
    # Remove trailing date fluff
    temp_raw = re.sub(r"\s+on\s+.*$", "", temp_raw, flags=re.IGNORECASE).strip()

    if city and temp_raw:
        return f"{city} max {temp_raw}"
    return t[:40]
