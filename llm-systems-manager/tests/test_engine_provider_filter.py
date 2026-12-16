"""Grouped engines must not leak into the generic provider/TTL gateway index."""
from __future__ import annotations

import engines
import agent_registry
import pytest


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


def test_runtime_mode_persists_and_rejects_unknown(tmp_path):
    path = tmp_path / "runtime_mode.json"
    engines.set_runtime_mode_path(path)
    assert engines.stored_runtime_mode() is None
    assert engines.save_runtime_mode("multi_engine") == "multi_engine"
    assert engines.stored_runtime_mode() == "multi_engine"
    with pytest.raises(ValueError):
        engines.save_runtime_mode("something_else")
    engines.set_runtime_mode_path(None)


def test_engine_overview_reports_active_real_model_and_auto_mode(monkeypatch):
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
    engines.set_runtime_mode_path(None)
    d = engines.engine_overview_payload()
    assert d["mode"] == "multi_engine"
    assert d["grouped_types"] == ["basalt", "vllm"]
    g = d["groups"][0]
    assert g["active_engine"] == "basalt-main"
    assert g["public_models"] == ["swift-qwen4"]
    assert next(e for e in g["engines"] if e["id"] == "basalt-main")["actual_models"] == [
        "Qwen4-35B-A3B-NVFP4"]
