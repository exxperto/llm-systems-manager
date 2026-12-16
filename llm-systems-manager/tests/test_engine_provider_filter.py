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


def test_engine_overview_reports_active_real_model(monkeypatch):
    state = {
        "registry": [
            {"id": "vllm-main", "type": "vllm", "label": "vLLM",
             "models": ["swift-qwen4"], "actual_models": ["swift-qwen4-35b-a3b-w4a16"]},
            {"id": "basalt-main", "type": "basalt", "label": "Basalt",
             "models": ["swift-qwen4"], "actual_models": ["Qwen4-35B-A3B-NVFP4"]},
        ],
        "groups": [{"id": "main", "public_listen": "0.0.0.0:8000",
                    "public_models": ["swift-qwen4"], "gpu": 0,
                    "members": [{"engine_id": "vllm-main"}, {"engine_id": "basalt-main"}]}],
        "fronts": {"main": {"phase": "serving", "active_engine": "basalt-main", "inflight": 0}},
        "jobs": [], "last_committed": {"main": "basalt-main"}, "running_groups": [],
    }

    class Resp:
        status_code = 200

        @staticmethod
        def json():
            return state

    agents = {"a" * 32: {"status": "approved", "hostname": "gpu-ai", "token": "t",
                         "capabilities": {"vllm": True, "basalt": True}}}
    monkeypatch.setattr(agent_registry, "load_agents", lambda: {"agents": agents})
    monkeypatch.setattr(agent_registry, "agent_request", lambda *a, **k: (Resp(), [], None))
    d = engines.engine_overview_payload()
    assert d["grouped_types"] == ["basalt", "vllm"]
    g = d["groups"][0]
    assert g["active_engine"] == "basalt-main"
    assert g["public_models"] == ["swift-qwen4"]
    assert next(e for e in g["engines"] if e["id"] == "basalt-main")["actual_models"] == [
        "Qwen4-35B-A3B-NVFP4"]


def test_deployment_profile_is_single_host_engine(monkeypatch):
    monkeypatch.setattr(agent_registry, "load_agents", lambda: {"agents": {
        "a": {"status": "approved"}, "b": {"status": "pending"}}})
    monkeypatch.setattr(engines, "engine_overview_payload", lambda: {
        "ok": True, "groups": [{"id": "main"}]})
    d = engines.deployment_profile_payload()
    assert d["single_host"] is True
    assert d["engine_groups"] is True
    assert d["single_host_engine"] is True
    assert d["gateway_available"] is False and d["autopilot_available"] is False
