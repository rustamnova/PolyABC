import ast
import importlib.util
from datetime import datetime, timezone
from pathlib import Path

path = Path(__file__).resolve().parents[1] / "scripts" / "observe_trading.py"
spec = importlib.util.spec_from_file_location("observer", path)
observer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observer)
NOW = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)


def test_zero_analysis_not_silent_success():
    health, alerts = observer.journal_health(
        "2026-11-01T08:30:03+00:00 host Weather scan done: 2000 markets, 0 signals", NOW)
    assert "ZERO_ANALYSIS" in alerts
    assert health["recent_scans"][0]["markets"] == 2000


def test_missing_logs_and_rate_limit():
    _, alerts = observer.journal_health("HTTP 429", NOW)
    assert set(alerts) == {"NO_SCAN_IN_24H", "API_RATE_LIMIT_24H"}


def test_healthy_scan_and_stale_scan():
    _, alerts = observer.journal_health(
        "2026-11-01T08:30:03+00:00 host Weather scan done: 2000 markets, 125 signals", NOW)
    assert not alerts
    _, alerts = observer.journal_health(
        "2026-10-31T08:30:03+00:00 host Weather scan done: 2000 markets, 125 signals", NOW)
    assert alerts == ["SCAN_STALE"]


def test_only_select_queries_and_no_trading_imports():
    for sql in observer.QUERIES.values():
        assert sql.lstrip().upper().startswith("SELECT ")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imports = [node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    service_imports = {name for name in imports if name and name.startswith("services.")}
    assert service_imports <= {"services.report_change_gate"}
    assert not any(name and name.startswith(("db.", "trading", "py_clob")) for name in imports)
    source = path.read_text(encoding="utf-8")
    assert '"default_transaction_read_only": "on"' in source
    assert 'transaction(readonly=True' in source


def test_missing_equity_is_not_zero_cash():
    text = observer.summary({"latest_equity": [], "orders": [], "ledger_pnl_usd": 0,
                             "alerts": ["EQUITY_STALE_OR_MISSING"]})
    assert "нет снимка" in text
