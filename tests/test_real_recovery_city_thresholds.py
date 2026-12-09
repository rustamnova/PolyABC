from services import real_trader
import pytest


@pytest.fixture(autouse=True)
def legacy_mode(monkeypatch):
    """Legacy-policy tests must not inherit the host's active experiment."""
    monkeypatch.setattr(real_trader, 'get_experiment', lambda: None)


def test_denver_uses_evidence_backed_recovery_floor() -> None:
    assert real_trader._is_core_real_city("denver") is True
    assert abs(real_trader._required_edge_for_city("denver") - 0.18) < 1e-12


def test_london_floor_is_not_relaxed_after_recent_shadow_loss() -> None:
    assert abs(real_trader._required_edge_for_city("london") - 0.24) < 1e-12


def test_unreviewed_city_keeps_strict_standard_floor() -> None:
    assert abs(real_trader._required_edge_for_city("madrid") - 0.32) < 1e-12
