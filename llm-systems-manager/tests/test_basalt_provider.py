"""Manager-side Basalt provider spec and fleet rollup."""
from __future__ import annotations

import time

import providers


def test_basalt_is_a_gateway_provider():
    spec = providers.get("basalt")
    assert spec is not None
    assert spec.label == "Basalt"
    assert spec.gateway_enabled is True
    assert spec.unloadable is True
    assert "basalt" in providers.names()


def test_fleet_aggregate_counts_loaded_models_and_rates():
    now = time.time()
    samples = {
        "host-a": {
            "last_seen": now,
            "sample": {
                "system": {"gpu": {"temperature_c": 60, "vram_usage_percent": 80}},
                "basalt": {
                    "state": "running",
                    "models": ["swift-qwen4", "idle-model"],
                    "loaded_models": ["swift-qwen4"],
                    "model": "swift-qwen4",
                    "requests_running": 2, "requests_waiting": 1,
                    "tokens_per_second": 30.5, "prompt_tokens_per_second": 100.0,
                    "kv_cache_usage_pct": 25.0,
                    "max_context": 1048576,
                    "total_tokens_generated": 500, "total_tokens_prompted": 1000,
                },
            },
        },
        "host-b": {"last_seen": now - 3600, "sample": {"basalt": {"state": "running"}}},
    }
    agg = providers.get("basalt").aggregator(samples)
    assert agg["provider"] == "basalt"
    assert agg["agent_count_online"] == 1
    assert agg["agent_count_total"] == 2
    assert agg["server_on_count"] == 1
    assert agg["active_models"] == ["swift-qwen4"]
    assert agg["requests_running_total"] == 2
    assert agg["throughput"]["total_tps"] == 30.5
    assert agg["agents"][1]["server_on"] is False
    assert agg["agents"][0]["loaded_models"] == ["swift-qwen4"]
