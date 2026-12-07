"""GET /api/telemetry must never show a Dodo code that GET /api/islands would hide."""
import pytest

from utils import catalog_map_service
from utils import sysbot_telemetry


def _entry(code, online=True, valid=True):
    return {"is_online": online, "is_dodo_valid": valid, "raw_dodo": code, "visitor_list": []}


@pytest.fixture
def telemetry(monkeypatch):
    from utils import nhl_map_parser

    cache = {
        "kilig": _entry("FREE1"),
        "tala": _entry("STALE", valid=False),
        "kundiman": _entry("Nocod", online=False),
        "sinta": _entry("ORDR1"),
        "hiraya": _entry("SUBB1"),
    }
    monkeypatch.setattr(catalog_map_service.Config, "ALL_ISLAND_PORT_ORDER",
                        ["Kilig", "Tala", "Kundiman", "Sinta", "Hiraya"], raising=False)
    monkeypatch.setattr(catalog_map_service.Config, "ORDER_BOT_ISLAND", "Sinta", raising=False)
    monkeypatch.setattr(sysbot_telemetry, "get_all_cached_telemetry", lambda mask_sub_dodo=True: cache)
    monkeypatch.setattr(sysbot_telemetry, "get_all_islands_health", lambda: {})
    monkeypatch.setattr(sysbot_telemetry, "get_island_load_overview", lambda: {})
    monkeypatch.setattr(sysbot_telemetry, "get_live_visitor_overview", lambda: {})
    monkeypatch.setattr(nhl_map_parser, "get_island_map_telemetry", lambda: {})


def _codes(viewer):
    islands = catalog_map_service.build_telemetry_payload(viewer=viewer)["islands"]
    return {k: v["dodo_code"] for k, v in islands.items()}


def test_anonymous_sees_only_live_free_codes(telemetry):
    assert _codes(None) == {
        "KILIG": "FREE1",
        "TALA": None,       # SysBot says the code is not valid
        "KUNDIMAN": None,   # offline
        "SINTA": None,      # Order Bot island: bot-only
        "HIRAYA": None,     # sub island: reveal endpoint only
    }


def test_order_and_sub_codes_hidden_even_from_admins(telemetry):
    """Sub codes only come from POST /api/islands/<name>/dodo; telemetry just says a reveal is allowed."""
    islands = catalog_map_service.build_telemetry_payload(viewer={"roles": [], "is_admin": True})["islands"]
    assert islands["SINTA"]["dodo_code"] is None
    assert islands["HIRAYA"]["dodo_code"] is None
    assert islands["HIRAYA"]["dodo_accessible"] is True
    assert islands["KILIG"]["dodo_code"] == "FREE1"
