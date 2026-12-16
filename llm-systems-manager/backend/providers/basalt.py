"""Basalt provider spec."""
from __future__ import annotations

import time

from . import ProviderSpec, gpu_rollup_add, int_or_none, new_gpu_rollup, register


def _loaded_model_ids(block: dict) -> list[str]:
    loaded = block.get("loaded_models")
    if isinstance(loaded, list):
        return [str(x) for x in loaded if x]
    rows = block.get("model_statuses")
    if isinstance(rows, list):
        return [str(r.get("id")) for r in rows
                if isinstance(r, dict) and r.get("id") and r.get("status") == "loaded"]
    model = block.get("model")
    return [str(model)] if model else []


def _fleet_aggregate(samples: dict[str, dict]) -> dict:
    """samples: {agent_id: {"sample": dict, "last_seen": float}} from STORE.all_for('basalt')."""
    now = time.time()
    online = 0
    server_on = 0
    req_running = 0
    req_waiting = 0
    total_tps = 0.0
    total_pps = 0.0
    max_kv = 0.0
    gpu_acc = new_gpu_rollup()
    models: set[str] = set()
    agent_rows: list[dict] = []
    for aid, wrap in samples.items():
        s = wrap.get("sample") or {}
        last_seen = float(wrap.get("last_seen") or 0)
        is_online = (now - last_seen) < SPEC.online_threshold_s if last_seen else False
        row_gpu: dict = {}
        b = s.get("basalt") or {}
        state = str(b.get("state") or "down")
        loaded = _loaded_model_ids(b)
        all_models = {str(x) for x in (b.get("models") or []) if x}
        running = state in ("running", "idle")
        tps = b.get("tokens_per_second") if is_online else None
        pps = b.get("prompt_tokens_per_second") if is_online else None
        rr = b.get("requests_running")
        rw = b.get("requests_waiting")
        kv = b.get("kv_cache_usage_pct")
        if is_online:
            online += 1
            if state == "running":
                server_on += 1
                models.update(loaded)
            if isinstance(rr, (int, float)):
                req_running += int(rr)
            if isinstance(rw, (int, float)):
                req_waiting += int(rw)
            if isinstance(tps, (int, float)):
                total_tps += float(tps)
            if isinstance(pps, (int, float)):
                total_pps += float(pps)
            if isinstance(kv, (int, float)) and kv > max_kv:
                max_kv = float(kv)
            row_gpu = gpu_rollup_add(gpu_acc, s)
        agent_rows.append({
            "agent_id": aid,
            "online": is_online,
            "server_on": running and is_online,
            "state": state if is_online else "offline",
            "model": loaded[0] if (is_online and loaded) else None,
            "loaded_models": loaded if is_online else [],
            "models": sorted(all_models) if is_online else [],
            "requests_running": int(rr) if (is_online and isinstance(rr, (int, float))) else None,
            "requests_waiting": int(rw) if (is_online and isinstance(rw, (int, float))) else None,
            "tokens_per_second": tps if isinstance(tps, (int, float)) else None,
            "prompt_tokens_per_second": pps if isinstance(pps, (int, float)) else None,
            "ctx": int_or_none(b.get("max_context")) if is_online else None,
            "kv_cache_usage_pct": kv if isinstance(kv, (int, float)) else None,
            "total_tokens_generated": int_or_none(b.get("total_tokens_generated")) if is_online else None,
            "total_tokens_prompted": int_or_none(b.get("total_tokens_prompted")) if is_online else None,
            "power_watts": row_gpu.get("power_watts"),
            "thermal_crit": bool(row_gpu.get("thermal_crit")),
            "age_s": round(now - last_seen, 1) if last_seen else None,
        })
    return {
        "provider": "basalt",
        "agent_count_total": len(samples),
        "agent_count_online": online,
        "server_on_count": server_on,
        "requests_running_total": req_running,
        "requests_waiting_total": req_waiting,
        "throughput": {"total_tps": total_tps, "total_pps": total_pps},
        "max_kv_cache_pct": max_kv,
        "total_gpu_power_watts": gpu_acc["total_power_watts"],
        "gpu": gpu_acc,
        "active_models": sorted(models),
        "active_model_count": len(models),
        "agents": agent_rows,
    }


SPEC = ProviderSpec(
    name="basalt",
    label="Basalt",
    capability_key="basalt",
    online_threshold_s=15.0,
    default_picker="pool",
    pin_dict_key="basalt_model_pins",
    single_resident=False,
    unloadable=True,
    gateway_enabled=True,
    sub_tab_keys=("basalt",),
    aggregator=_fleet_aggregate,
    tools=("benchmark", "reportcard"),
)

register(SPEC)
