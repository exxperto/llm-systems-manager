"""Basalt live benchmark routes on the shared llama bench runtime.

Basalt exposes an OpenAI-compatible streaming API. Live speed-bench can drive
it through the same timing shim used for vLLM; offline llama-bench and the
llama/vLLM flag autotuner are not available for Basalt.
"""
from __future__ import annotations

import logging
import threading
import uuid
from typing import Any, Optional

from fastapi import Header, HTTPException, Query
from fastapi.responses import StreamingResponse

from . import _shared
from . import basalt as _b
from . import llama as _ll
from . import llama_bench_live as _bl
from . import lms_timings_shim as _shim
from . import run_conditions

log = logging.getLogger("llm-systems-agent.providers.basalt_tools")

_bench_kind: Optional[str] = None


def _ctx():
    return _b._require_ctx()


def _url() -> str:
    return _b._api_base()


def _models() -> list[dict]:
    try:
        r = _b._get_session().get(f"{_url()}/v1/models",
                                  headers=_b._upstream_headers(), timeout=3)
        if r.ok:
            payload = r.json() or {}
            rows = payload.get("data") if isinstance(payload, dict) else None
            return [{"id": str(x.get("id")), "status": "loaded"}
                    for x in (rows or []) if isinstance(x, dict) and x.get("id")]
    except Exception:
        log.debug("basalt /v1/models unreachable", exc_info=True)
    return []


def _served_ids() -> list[str]:
    return [m["id"] for m in _models()]


def _busy() -> bool:
    return bool(_ll._bench_active or _ll._autotune_active)


def _busy_kind() -> Optional[str]:
    if _ll._autotune_active:
        return "autotune"
    return _bench_kind if _ll._bench_active else None


def _claim(kind: str = "live") -> Optional[dict]:
    global _bench_kind
    with _ll._bench_lock:
        if _busy():
            return {"ok": False, "error": "Another benchmark or autotune is in progress"}
        _ll._bench_active = True
        _bench_kind = kind
        with _ll._bench_cond:
            _ll._bench_replay.start_run(uuid.uuid4().hex[:12])
    _ll._bench_cancel_event.clear()
    return None


def _bench_server() -> dict:
    out: dict = {"up": False, "url": _url(), "provider": "basalt", "models": [],
                 "loaded_id": None, "slots_idle": 0, "slots_total": 0,
                 "spec": None, "build": "basalt"}
    rows = _models()
    if not rows:
        return out
    out["up"] = True
    out["models"] = rows
    out["loaded_id"] = rows[0]["id"]
    out["slots_total"] = 1
    out["slots_idle"] = 1
    return out


def conditions_facts(model_id: str) -> dict:
    return {"backend": "Basalt", "backend_build": "basalt", "model_id": model_id}


def basalt_bench_live_preflight(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization)
    _b._require_enabled()
    cfg = _ctx().config
    return {"ok": True, "provider": "basalt", "server": _bench_server(),
            "runtime": _ll._bench_live_runtime(), "datasets": _bl.read_marker(cfg.AGENT_INSTALL_DIR),
            "benches": list(_bl.BENCHES), "busy": _busy(), "busy_kind": _busy_kind()}


def basalt_run_conditions(model: str = Query(...),
                          authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization)
    _b._require_enabled()
    if model not in _served_ids():
        raise HTTPException(404, "unknown model")
    return run_conditions.start(conditions_facts(model), *run_conditions.samples())


def basalt_bench_live_setup(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization)
    _b._require_enabled()
    benches = [b for b in (body.get("prefetch") or []) if b in _bl.BENCHES]
    refused = _claim()
    if refused:
        return refused
    threading.Thread(target=_ll._bench_live_setup_job, args=(benches,), daemon=True).start()
    return {"ok": True, "run_id": _ll._bench_replay.run_id}


def basalt_bench_live_run(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization)
    _b._require_enabled()
    try:
        req = _bl.validate_run_request(body or {})
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    if (body or {}).get("builds"):
        raise HTTPException(status_code=400, detail="builds needs the llama provider")
    if _busy():
        return {"ok": False, "error": "Another benchmark or autotune is in progress"}
    server = _bench_server()
    if not server["up"]:
        return {"ok": False, "error": "Basalt server is not running"}
    if not any(m.get("id") == req["model_id"] for m in server["models"]):
        return {"ok": False, "error": f"Basalt does not serve {req['model_id']}"}
    rt = _ll._bench_live_runtime()
    if not rt["python"] or not rt["script"]:
        return {"ok": False, "error": "speed-bench runtime not installed", "runtime": rt}
    refused = _claim()
    if refused:
        return refused
    threading.Thread(target=_bench_run_shimmed,
                     args=(req, server, rt["python"], rt["script"]), daemon=True).start()
    return {"ok": True, "run_id": _ll._bench_replay.run_id}


def _bench_run_shimmed(req: dict, server: dict, python: str, script: str) -> None:
    started = False
    try:
        with _shim.Shim(server["url"], native=False, label="Basalt") as sh:
            srv = dict(server, url=sh.url, lms_url=server["url"], timings="shim")
            _ll._bench_put({"type": "line", "model_id": req["model_id"],
                            "text": "[basalt] timings: OpenAI streaming marks (first token / last token)"})
            started = True
            _ll._bench_live_run_all(req, srv, python, script, provider="basalt")
    except Exception as e:
        if started:
            raise
        _ll._bench_put({"type": "line", "model_id": req["model_id"], "text": f"error: {e}"})
        _ll._bench_put({"type": "done", "ok": False, "cancelled": False, "count": 0})
        _ll._bench_proc = None
        _ll._bench_pgid = None
        with _ll._bench_lock:
            _ll._bench_active = False


def basalt_bench_stream(authorization: Optional[str] = Header(default=None),
                        token: Optional[str] = Query(default=None),
                        last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID")) -> StreamingResponse:
    _ctx().check_stream_auth(authorization, token, "/basalt/bench/stream")
    _b._require_enabled()
    return _shared.bench_replay_sse(_ll._bench_replay, _ll._bench_cond,
                                    lambda: _ll._bench_active, last_event_id)


def basalt_bench_cancel(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization)
    _b._require_enabled()
    return _ll._bench_cancel_impl([])


def basalt_tools_state(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization)
    return {"ok": True, "bench_active": bool(_ll._bench_active),
            "autotune_active": bool(_ll._autotune_active), "quality_active": False}


_ROUTES: tuple = (
    ("GET", "/basalt/bench/live/preflight", basalt_bench_live_preflight),
    ("GET", "/basalt/run-conditions", basalt_run_conditions),
    ("POST", "/basalt/bench/live/setup", basalt_bench_live_setup),
    ("POST", "/basalt/bench/live/run", basalt_bench_live_run),
    ("GET", "/basalt/bench/stream", basalt_bench_stream),
    ("POST", "/basalt/bench/cancel", basalt_bench_cancel),
    ("GET", "/basalt/tools/state", basalt_tools_state),
)


def set_context(ctx) -> None:
    """Context lives in basalt.py; kept for providers.configure_all symmetry."""
    return None


def register_routes(app) -> None:
    for method, path, handler in _ROUTES:
        app.add_api_route(path, handler, methods=[method])
