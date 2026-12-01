import pytest

from utils import dashboard_access as da
from utils.config import Config

ADMIN_ROLE = "111"
SENIOR_ROLE = "222"


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(Config, "ADMIN_ROLE_ID", ADMIN_ROLE, raising=False)
    monkeypatch.setattr(Config, "SENIOR_MOD_ROLE_ID", SENIOR_ROLE, raising=False)
    monkeypatch.setattr(Config, "BABY_ISLANDER_ROLE_ID", None, raising=False)
    grants = {}
    monkeypatch.setattr(da, "_load_grants", lambda: dict(grants))
    da.clear_grants_cache()
    yield grants
    da.clear_grants_cache()


def test_roles_only(_setup):
    assert da.dashboard_access(None) is None
    assert da.dashboard_access({"is_admin": True}) == da.FULL
    assert da.dashboard_access({"roles": [ADMIN_ROLE]}) == da.FULL
    assert da.dashboard_access({"roles": [SENIOR_ROLE]}) == da.LIMITED
    assert da.dashboard_access({"user_id": "5", "roles": []}) is None


def test_grant_gives_access(_setup):
    _setup["5"] = da.LIMITED
    assert da.dashboard_access({"user_id": "5", "roles": []}) == da.LIMITED
    assert da.dashboard_access({"discord_id": "5"}) == da.LIMITED
    assert da.dashboard_access({"user_id": "u_patreon_9", "connected_accounts": {"discord": {"id": "5"}}}) == da.LIMITED


def test_grant_only_raises(_setup):
    _setup["5"] = da.LIMITED
    assert da.dashboard_access({"user_id": "5", "roles": [ADMIN_ROLE]}) == da.FULL
    _setup["6"] = da.FULL
    assert da.dashboard_access({"user_id": "6", "roles": [SENIOR_ROLE]}) == da.FULL


def test_cache_cleared_on_write(_setup):
    assert da.dashboard_access({"user_id": "7"}) is None
    _setup["7"] = da.FULL
    assert da.dashboard_access({"user_id": "7"}) is None  # still cached
    da.clear_grants_cache()
    assert da.dashboard_access({"user_id": "7"}) == da.FULL


def test_grant_lookup_failure_falls_back_to_roles(monkeypatch):
    def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(da, "_load_grants", boom)
    da.clear_grants_cache()
    assert da.dashboard_access({"user_id": "5", "roles": [SENIOR_ROLE]}) == da.LIMITED


def test_grant_lookup_failure_keeps_last_good_grants(monkeypatch, _setup):
    _setup["5"] = da.LIMITED
    assert da.dashboard_access({"user_id": "5"}) == da.LIMITED
    def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(da, "_load_grants", boom)
    monkeypatch.setattr(da, "_grants_loaded_at", 0.0)  # expired
    assert da.dashboard_access({"user_id": "5"}) == da.LIMITED
