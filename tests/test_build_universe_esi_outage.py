import pytest

from eve_trader import actions, candidate_discovery
from eve_trader.esi_client import ESIError


def test_esi_outage_is_a_user_facing_error(monkeypatch):
    def down(client):
        raise ESIError("offline")

    monkeypatch.setattr(candidate_discovery, "build_candidate_universe", down)
    monkeypatch.setattr(actions.storage, "save_candidate_universe",
                        lambda *a, **k: pytest.fail("nothing to save"))
    with pytest.raises(actions.ActionError, match="market groups"):
        actions.do_build_universe()
