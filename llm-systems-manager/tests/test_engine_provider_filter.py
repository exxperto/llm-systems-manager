"""Grouped engines must not leak into the generic provider/TTL gateway index."""
from __future__ import annotations

import engines
import agent_registry


def test_grouped_types_from_host_state():
    state = {
        "registry": [
            {"id": "vllm-main", "type": "vllm"},
            {"id": "basalt-main", "type": "basalt"},
            {"id": "loose", "type": "vllm"},
        ],
        "groups": [
            {"id": "main", "members": [
                {"engine_id": "vllm-main"}, {"engine_id": "basalt-main"}]},
        ],
    }
    assert engines.grouped_types_from_state(state) == {"vllm", "basalt"}
    assert engines.grouped_types_from_state({"registry": [], "groups": []}) == set()
    assert engines.grouped_types_from_state(None) == set()


def test_transient_state_error_keeps_last_grouped_answer(monkeypatch):
    engines._GROUP_CACHE.clear()
    agent = {"agent_id": "a" * 32, "token": "t"}
    state = {"registry": [{"id": "vllm-main", "type": "vllm"}],
             "groups": [{"id": "main", "members": [{"engine_id": "vllm-main"}]}]}

    class Resp:
        status_code = 200

        @staticmethod
        def json():
            return state

    monkeypatch.setattr(agent_registry, "agent_request",
                        lambda *a, **k: (Resp(), [], None))
    assert engines.grouped_engine_types(agent, now=1000.0) == {"vllm"}

    def fail(*a, **k):
        raise OSError("temporary")

    monkeypatch.setattr(agent_registry, "agent_request", fail)
    assert engines.grouped_engine_types(agent, now=1100.0) == {"vllm"}
