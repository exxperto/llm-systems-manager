"""Basalt provider — systemd lifecycle, Prometheus metrics, journal log and OpenAI passthrough."""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

import requests
from fastapi import Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from . import _shared
from . import residency
from .vllm import _fam_sum, _parse_prom_families


PROVIDER_SPEC = {
    "name": "basalt",
    "capability_key": "basalt",
    "push_endpoint": "/api/remote/provider-state",
}

log = logging.getLogger("llm-systems-agent.providers.basalt")

_ctx = None
_session: Optional[requests.Session] = None
_session_lock = threading.Lock()
_rate_state: dict[str, Any] = {}
_residency_inputs: dict[str, Any] = {"models": [], "server": "unknown"}


def set_context(ctx) -> None:
    global _ctx
    _ctx = ctx


def _require_ctx():
    if _ctx is None:
        raise RuntimeError("providers.basalt.set_context() not called")
    return _ctx


def _get_session() -> requests.Session:
    global _session
    if _session is None:
        with _session_lock:
            if _session is None:
                _session = requests.Session()
    return _session


def _api_base() -> str:
    return str(_require_ctx().config.BASALT_API_URL).rstrip("/")


def _upstream_headers() -> dict[str, str]:
    """Optional upstream Authorization value read from a secret file, never config JSON."""
    path = str(getattr(_require_ctx().config, "BASALT_API_KEY_FILE", "") or "")
    if not path:
        return {}
    try:
        value = Path(path).read_text(encoding="utf-8").strip()
    except OSError as e:
        log.warning("basalt api key file is unreadable: %s", e)
        return {}
    if not value:
        return {}
    return {"Authorization": value if value.lower().startswith("bearer ") else f"Bearer {value}"}


def _require_enabled() -> None:
    if not bool(getattr(_require_ctx().config, "BASALT_ENABLED", False)):
        raise HTTPException(status_code=503, detail="basalt not enabled on this agent")


def _direct_action_blocked(action: str) -> bool:
    """A grouped engine is managed only through the group switch coordinator."""
    try:
        from .. import engine_groups  # type: ignore
    except Exception:
        return False
    try:
        return engine_groups.provider_is_grouped("basalt") and action in ("start", "stop", "restart")
    except Exception:
        return False


def _model_status(entry: dict) -> str:
    raw = entry.get("status")
    if isinstance(raw, dict):
        raw = raw.get("value")
    status = str(raw or "").lower()
    if status == "starting":
        status = "loading"
    return status if status in ("loaded", "loading", "unloaded", "failed", "starting") else "unknown"


def _models_from_payload(payload: Any) -> list[dict]:
    rows = payload.get("data") if isinstance(payload, dict) else None
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        out.append({
            "id": str(row.get("id")),
            "status": _model_status(row),
            "context_length": row.get("context_length") or row.get("max_model_len"),
        })
    return out


def _set_residency(rows: Optional[list[dict]], now: float) -> None:
    if rows is None:
        _residency_inputs.update({"models": [], "server": "down"})
        return
    entries = []
    for row in rows:
        status = row["status"]
        if status == "starting":
            status = "loading"
        if status not in residency.STATUSES:
            status = "unknown"
        entries.append(residency.model_entry("basalt", row["id"], status, now))
    _residency_inputs.update({"models": entries, "server": "up"})


def _derive_basalt_fields(fams: dict, prev: Optional[dict], now_mono: float) -> dict[str, Any]:
    gen = _fam_sum(fams, "basalt_generation_tokens_total")
    prompt = _fam_sum(fams, "basalt_prompt_tokens_total")
    live_gen = _fam_sum(fams, "basalt_decode_tokens_per_second")
    live_prompt = _fam_sum(fams, "basalt_prefill_tokens_per_second")
    tps = round(live_gen, 2) if live_gen is not None else None
    pps = round(live_prompt, 2) if live_prompt is not None else None
    if prev and tps is None and gen is not None and prev.get("gen") is not None:
        dt = now_mono - float(prev.get("mono") or 0)
        if dt > 0 and gen >= prev["gen"]:
            tps = round((gen - prev["gen"]) / dt, 2)
    if prev and pps is None and prompt is not None and prev.get("prompt") is not None:
        dt = now_mono - float(prev.get("mono") or 0)
        if dt > 0 and prompt >= prev["prompt"]:
            pps = round((prompt - prev["prompt"]) / dt, 2)
    used = _fam_sum(fams, "basalt_kv_cache_used_tokens")
    cap = _fam_sum(fams, "basalt_kv_cache_capacity_tokens")
    kv_pct = round(used / cap * 100.0, 1) if used is not None and cap and cap > 0 else None
    run = _fam_sum(fams, "basalt_requests_running")
    wait = _fam_sum(fams, "basalt_requests_waiting")
    preempt = _fam_sum(fams, "basalt_requests_preempted")
    slots = _fam_sum(fams, "basalt_request_slots")
    gpu_used = _fam_sum(fams, "basalt_gpu_memory_used_bytes")
    gpu_total = _fam_sum(fams, "basalt_gpu_memory_total_bytes")
    return {
        "requests_running": int(run) if run is not None else None,
        "requests_waiting": int(wait) if wait is not None else None,
        "request_slots": int(slots) if slots is not None else None,
        "requests_preempted": int(preempt) if preempt is not None else None,
        "kv_cache_used_tokens": int(used) if used is not None else None,
        "kv_cache_capacity_tokens": int(cap) if cap is not None else None,
        "kv_cache_usage_pct": kv_pct,
        "gpu_memory_used_bytes": int(gpu_used) if gpu_used is not None else None,
        "gpu_memory_total_bytes": int(gpu_total) if gpu_total is not None else None,
        "tokens_per_second": tps,
        "prompt_tokens_per_second": pps,
        "total_tokens_generated": int(gen) if gen is not None else None,
        "total_tokens_prompted": int(prompt) if prompt is not None else None,
    }


def _derive_basalt_json_fields(data: dict, prev: Optional[dict],
                               now_mono: float) -> dict[str, Any]:
    """Current Basalt /metrics is JSON (stats object), not Prometheus text."""
    totals = data.get("totals") if isinstance(data.get("totals"), dict) else {}
    gaps = data.get("gaps") if isinstance(data.get("gaps"), dict) else {}
    live = data.get("live") if isinstance(data.get("live"), dict) else {}
    slots = live.get("slots") if isinstance(live.get("slots"), dict) else {}
    engine = data.get("engine") if isinstance(data.get("engine"), dict) else {}
    gen = gaps.get("decode_tokens")
    prompt = totals.get("prompt")
    gen = int(gen) if isinstance(gen, (int, float)) and not isinstance(gen, bool) else None
    prompt = int(prompt) if isinstance(prompt, (int, float)) and not isinstance(prompt, bool) else None
    live_tps = live.get("tok_s")
    live_pps = live.get("prefill_tok_s_mean")
    tps = round(float(live_tps), 2) if isinstance(live_tps, (int, float)) else None
    pps = round(float(live_pps), 2) if isinstance(live_pps, (int, float)) else None
    if prev and tps is None and gen is not None and prev.get("gen") is not None:
        dt = now_mono - float(prev.get("mono") or 0)
        if dt > 0 and gen >= prev["gen"]:
            tps = round((gen - prev["gen"]) / dt, 2)
    if prev and pps is None and prompt is not None and prev.get("prompt") is not None:
        dt = now_mono - float(prev.get("mono") or 0)
        if dt > 0 and prompt >= prev["prompt"]:
            pps = round((prompt - prev["prompt"]) / dt, 2)
    active = slots.get("active", live.get("active"))
    wait = slots.get("queue_depth", live.get("queued"))
    slot_total = slots.get("total", engine.get("batch_slots"))
    preempt = engine.get("preempted", engine.get("preemptions"))
    return {
        "requests_running": int(active) if isinstance(active, (int, float)) else None,
        "requests_waiting": int(wait) if isinstance(wait, (int, float)) else None,
        "request_slots": int(slot_total) if isinstance(slot_total, (int, float)) else None,
        "requests_preempted": int(preempt) if isinstance(preempt, (int, float)) else None,
        "tokens_per_second": tps,
        "prompt_tokens_per_second": pps,
        "total_tokens_generated": gen,
        "total_tokens_prompted": prompt,
    }


def collect_basalt_for_metrics() -> dict[str, Any]:
    """Snapshot for a metric sample and provider-state push; {} when disabled."""
    ctx = _require_ctx()
    if not bool(getattr(ctx.config, "BASALT_ENABLED", False)):
        return {}
    now_mono = time.monotonic()
    out: dict[str, Any] = {
        "state": "down", "model": None, "models": [], "model_statuses": [],
        "loaded_models": [],
    }
    rows: Optional[list[dict]] = None
    try:
        r = _get_session().get(
            f"{_api_base()}/v1/models", headers=_upstream_headers(), timeout=3)
        if r.ok:
            rows = _models_from_payload(r.json())
            out["model_statuses"] = rows
            out["models"] = [row["id"] for row in rows]
            out["loaded_models"] = [row["id"] for row in rows if row["status"] == "loaded"]
            out["model"] = out["loaded_models"][0] if out["loaded_models"] else None
            statuses = {row["status"] for row in rows}
            out["state"] = ("running" if "loaded" in statuses
                            else "loading" if statuses & {"loading", "starting"}
                            else "idle" if rows else "down")
    except Exception as e:
        log.debug("basalt /v1/models unreachable: %s", e)
    if out["state"] != "down":
        try:
            h = _get_session().get(
                f"{_api_base()}/health", headers=_upstream_headers(), timeout=3)
            if h.ok:
                health = h.json() if isinstance(h.json(), dict) else {}
                out["health"] = health
                out["health_loaded"] = bool(health.get("loaded"))
                out["max_context"] = health.get("max_context")
                if health.get("loading") is True:
                    out["state"] = "loading"
        except Exception as e:
            log.debug("basalt /health failed: %s", e)
        try:
            m = _get_session().get(
                f"{_api_base()}/metrics", headers=_upstream_headers(), timeout=3)
            if m.ok:
                try:
                    payload = m.json()
                except ValueError:
                    payload = None
                if isinstance(payload, dict) and any(k in payload for k in ("totals", "live", "gaps")):
                    out.update(_derive_basalt_json_fields(payload, _rate_state, now_mono))
                    totals = payload.get("totals") or {}
                    gaps = payload.get("gaps") or {}
                    gen = gaps.get("decode_tokens")
                    prompt = totals.get("prompt")
                else:
                    fams = _parse_prom_families(m.text)
                    out.update(_derive_basalt_fields(fams, _rate_state, now_mono))
                    gen = _fam_sum(fams, "basalt_generation_tokens_total")
                    prompt = _fam_sum(fams, "basalt_prompt_tokens_total")
                _rate_state.update(
                    mono=now_mono,
                    gen=gen,
                    prompt=prompt,
                )
        except Exception as e:
            log.debug("basalt /metrics scrape failed: %s", e)
    else:
        _rate_state.clear()
    _set_residency(rows, time.time())
    return out


def residency_inputs() -> tuple[list[dict], str]:
    return list(_residency_inputs["models"]), str(_residency_inputs["server"])


def _systemctl(action: str, timeout: int = 30) -> dict[str, Any]:
    try:
        r = subprocess.run(
            ["sudo", "-n", "/usr/bin/systemctl", action,
             _require_ctx().config.BASALT_SYSTEMD_UNIT],
            capture_output=True, text=True, timeout=timeout,
        )
        log.info("basalt %s: rc=%s %s", action, r.returncode, r.stderr.strip())
        return {"ok": r.returncode == 0, "error": r.stderr.strip() or None}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def basalt_server_status_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _require_enabled()
    try:
        r = subprocess.run(
            ["systemctl", "status", _require_ctx().config.BASALT_SYSTEMD_UNIT, "--no-pager", "-l"],
            capture_output=True, text=True, timeout=10,
        )
        return {"ok": True, "output": r.stdout + r.stderr}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _lifecycle(action: str, timeout: int) -> dict[str, Any]:
    _require_ctx().check_bearer(None); _require_enabled()
    if _direct_action_blocked(action):
        raise HTTPException(status_code=409, detail="basalt is managed by an engine group; use switch")
    return _systemctl(action, timeout)


def basalt_server_start_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _require_enabled()
    if _direct_action_blocked("start"):
        raise HTTPException(status_code=409, detail="basalt is managed by an engine group; use switch")
    return _systemctl("start")


def basalt_server_stop_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _require_enabled()
    if _direct_action_blocked("stop"):
        raise HTTPException(status_code=409, detail="basalt is managed by an engine group; use switch")
    return _systemctl("stop")


def basalt_server_restart_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _require_enabled()
    if _direct_action_blocked("restart"):
        raise HTTPException(status_code=409, detail="basalt is managed by an engine group; use switch")
    return _systemctl("restart", timeout=120)


_log_state = _shared.LogStream()
_log_tail_lock = threading.Lock()


def basalt_log_tail(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _require_enabled()
    try:
        r = subprocess.run(
            ["journalctl", "-u", _require_ctx().config.BASALT_SYSTEMD_UNIT,
             "-n", "100", "--no-pager", "-o", "cat"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception as e:
        return {"ok": False, "error": str(e)}
    if r.returncode != 0:
        return {"ok": False, "error": r.stderr.strip() or "journalctl failed"}
    return {"ok": True, "lines": [ln for ln in r.stdout.splitlines() if ln.strip()]}


def _log_streamer() -> None:
    _log_state.pump(
        ["journalctl", "-u", _require_ctx().config.BASALT_SYSTEMD_UNIT,
         "-n", "100", "-f", "-o", "cat"])


def basalt_log_stream(
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> StreamingResponse:
    _require_ctx().check_stream_auth(authorization, token, "/basalt/log/stream")
    _require_enabled()
    return _log_state.sse_response(_log_streamer)


def basalt_models_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    ctx = _require_ctx()
    ctx.check_bearer(authorization); _require_enabled()
    try:
        r = _get_session().get(
            f"{_api_base()}/v1/models", headers=_upstream_headers(), timeout=5)
        if r.ok:
            return {"data": (r.json() or {}).get("data") or []}
        return {"data": [], "error": f"basalt /v1/models HTTP {r.status_code}"}
    except Exception as e:
        return {"data": [], "error": str(e)}


def _basalt_model_action(action: str, body: dict, timeout: int) -> dict[str, Any]:
    _require_ctx()
    _require_enabled()
    model = str((body or {}).get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="model required")
    try:
        r = _get_session().post(
            f"{_api_base()}/v1/{action}", json={"model": model},
            headers=_upstream_headers(), timeout=timeout)
        payload = r.json() if "json" in (r.headers.get("content-type") or "") else {}
        return {"ok": r.ok, "status": r.status_code, "data": payload,
                "error": None if r.ok else (payload.get("error") or r.text[:300])}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def basalt_load(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization)
    try:
        from .. import engine_groups  # type: ignore
        if engine_groups.provider_switch_running("basalt"):
            raise HTTPException(status_code=409, detail="basalt switch is in progress")
    except HTTPException:
        raise
    except Exception:
        pass
    return _basalt_model_action("load", body, timeout=900)


def basalt_unload(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization)
    try:
        from .. import engine_groups  # type: ignore
        if engine_groups.provider_switch_running("basalt"):
            raise HTTPException(status_code=409, detail="basalt switch is in progress")
    except HTTPException:
        raise
    except Exception:
        pass
    return _basalt_model_action("unload", body, timeout=300)


async def _openai_forward(sub: str, request: Request, authorization: Optional[str]):
    ctx = _require_ctx()
    ctx.check_bearer(authorization); _require_enabled()
    return await _shared.openai_forward(
        sub, request, ctx.config.BASALT_API_URL, extra_headers=_upstream_headers())


async def basalt_openai_chat(request: Request, authorization: Optional[str] = Header(default=None)):
    return await _openai_forward("chat/completions", request, authorization)


async def basalt_openai_completions(request: Request, authorization: Optional[str] = Header(default=None)):
    return await _openai_forward("completions", request, authorization)


_ROUTES: tuple = (
    ("GET", "/basalt/server/status", basalt_server_status_endpoint),
    ("POST", "/basalt/server/start", basalt_server_start_endpoint),
    ("POST", "/basalt/server/stop", basalt_server_stop_endpoint),
    ("POST", "/basalt/server/restart", basalt_server_restart_endpoint),
    ("GET", "/basalt/log/tail", basalt_log_tail),
    ("GET", "/basalt/log/stream", basalt_log_stream),
    ("GET", "/basalt/models", basalt_models_endpoint),
    ("POST", "/basalt/load", basalt_load),
    ("POST", "/basalt/unload", basalt_unload),
    ("POST", "/basalt/openai/chat/completions", basalt_openai_chat),
    ("POST", "/basalt/openai/completions", basalt_openai_completions),
)


def register_routes(app) -> None:
    for method, path, handler in _ROUTES:
        app.add_api_route(path, handler, methods=[method])
