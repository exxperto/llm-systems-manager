"""Basalt provider: metrics mapping, model states and route surface."""
from __future__ import annotations

from tests._basalt_load import load_basalt

basalt = load_basalt()

SAMPLE = """
# HELP basalt_requests_running Running now.
basalt_requests_running{model_name="swift-qwen4"} 2
basalt_requests_waiting{model_name="swift-qwen4"} 1
basalt_request_slots{model_name="swift-qwen4"} 4
basalt_requests_preempted 0
basalt_generation_tokens_total{model_name="swift-qwen4"} 5000
basalt_prompt_tokens_total{model_name="swift-qwen4"} 1000
basalt_decode_tokens_per_second 42.5
basalt_prefill_tokens_per_second 120.0
basalt_kv_cache_used_tokens 50
basalt_kv_cache_capacity_tokens 100
basalt_gpu_memory_used_bytes{gpu="0"} 1000
basalt_gpu_memory_total_bytes{gpu="0"} 4000
"""


def test_prometheus_fields_and_live_rates():
    fams = basalt._parse_prom_families(SAMPLE)
    out = basalt._derive_basalt_fields(fams, None, 10.0)
    assert out["requests_running"] == 2
    assert out["requests_waiting"] == 1
    assert out["request_slots"] == 4
    assert out["kv_cache_usage_pct"] == 50.0
    assert out["tokens_per_second"] == 42.5
    assert out["prompt_tokens_per_second"] == 120.0
    assert out["total_tokens_generated"] == 5000
    assert out["gpu_memory_used_bytes"] == 1000


def test_counter_rates_fallback_and_reset():
    fams = {
        "basalt_generation_tokens_total": [5000.0],
        "basalt_prompt_tokens_total": [1000.0],
    }
    out = basalt._derive_basalt_fields(
        fams, {"mono": 0.0, "gen": 4000.0, "prompt": 500.0}, 10.0)
    assert out["tokens_per_second"] == 100.0
    assert out["prompt_tokens_per_second"] == 50.0
    reset = basalt._derive_basalt_fields(
        fams, {"mono": 0.0, "gen": 9000.0, "prompt": 2000.0}, 10.0)
    assert reset["tokens_per_second"] is None
    assert reset["prompt_tokens_per_second"] is None
    assert out["kv_cache_usage_pct"] is None


def test_json_metrics_totals_and_live_slots():
    payload = {
        "totals": {"requests": 12, "prompt": 1800},
        "gaps": {"decode_tokens": 900},
        "live": {"state": "running", "tok_s": 42.5, "prefill_tok_s_mean": 120.0,
                 "slots": {"total": 4, "active": 2, "queue_depth": 1}},
        "engine": {"preempted": 0, "batch_slots": 4},
    }
    out = basalt._derive_basalt_json_fields(payload, None, 10.0)
    assert out["total_tokens_generated"] == 900
    assert out["total_tokens_prompted"] == 1800
    assert out["tokens_per_second"] == 42.5
    assert out["prompt_tokens_per_second"] == 120.0
    assert out["requests_running"] == 2
    assert out["requests_waiting"] == 1
    assert out["request_slots"] == 4
    rate = basalt._derive_basalt_json_fields(
        payload, {"mono": 0.0, "gen": 500, "prompt": 1000}, 10.0)
    assert rate["tokens_per_second"] == 42.5
    payload["live"].pop("tok_s")
    payload["live"].pop("prefill_tok_s_mean")
    rate = basalt._derive_basalt_json_fields(
        payload, {"mono": 0.0, "gen": 500, "prompt": 1000}, 10.0)
    assert rate["tokens_per_second"] == 40.0
    assert rate["prompt_tokens_per_second"] == 80.0


def test_model_status_shapes():
    rows = basalt._models_from_payload({"data": [
        {"id": "loaded-model", "status": "loaded"},
        {"id": "loading-model", "status": {"value": "starting"}},
        {"id": "plain"},
        {"no": "id"},
    ]})
    assert rows == [
        {"id": "loaded-model", "status": "loaded", "context_length": None},
        {"id": "loading-model", "status": "loading", "context_length": None},
        {"id": "plain", "status": "unknown", "context_length": None},
    ]


def test_basalt_routes_and_spec():
    assert basalt.PROVIDER_SPEC == {
        "name": "basalt", "capability_key": "basalt",
        "push_endpoint": "/api/remote/provider-state",
    }
    paths = {(m, p) for m, p, _ in basalt._ROUTES}
    assert ("GET", "/basalt/server/status") in paths
    assert ("POST", "/basalt/server/start") in paths
    assert ("POST", "/basalt/load") in paths
    assert ("POST", "/basalt/unload") in paths
    assert ("POST", "/basalt/openai/chat/completions") in paths
