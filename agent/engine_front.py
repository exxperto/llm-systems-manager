#!/usr/bin/env python3
"""Stable OpenAI-compatible front for mutually exclusive local engines.

This process is deliberately separate from the agent: agent restarts do not
interrupt an in-flight stream. It proxies /v1/* byte-for-byte to the active
upstream. It never parses prompts or logs request bodies and never rewrites the
model field: engines in one group must expose the same public model id.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional
from urllib.parse import unquote

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

log = logging.getLogger("llm-systems-engine-front")

_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
})
_RESPONSE_SKIP = _HOP_BY_HOP | frozenset({"content-length"})
_REQUEST_SKIP = _HOP_BY_HOP | frozenset({"host", "content-length"})
_INFERENCE_POST_PATHS = frozenset({
    "/v1/chat/completions", "/v1/completions", "/v1/embeddings",
    "/v1/responses", "/v1/messages", "/v1/messages/count_tokens",
    "/v1/score", "/v1/rerank",
    "/v1/audio/transcriptions", "/v1/audio/speech",
    "/v1/images/generations", "/v1/images/edits",
    "/v1/tokenize", "/v1/detokenize",
})


def _atomic_json(path: str, data: dict) -> None:
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def _openai_error(message: str, status: int, err_type: str = "unavailable") -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": err_type, "code": status}},
        headers={"Retry-After": "5"},
    )


def _inference_path_allowed(method: str, path: str) -> bool:
    """Only proxy inference and read-only model discovery.

    Never forward vLLM/Basalt management routes (/sleep, /load, /unload,
    /metrics, ...). Paths with dot segments or backslashes are rejected before
    httpx could normalize them into a different upstream path.
    """
    if not isinstance(path, str) or not path.startswith("/v1/"):
        return False
    if "\\" in path or "//" in path:
        return False
    for candidate in (path, unquote(path)):
        if any(seg in (".", "..") for seg in candidate.split("/")):
            return False
    method = str(method or "").upper()
    if method in ("GET", "HEAD"):
        return path == "/v1/models" or path.startswith("/v1/models/")
    if method == "POST":
        return path in _INFERENCE_POST_PATHS
    return False


class ControlConflict(Exception):
    pass


class FrontState:
    """Serving phase and active upstream. All mutations happen in the event loop."""

    def __init__(self, config: dict):
        self.upstreams = {str(k): str(v).rstrip("/") for k, v in
                          (config.get("upstreams") or {}).items()}
        self.public_keys = {str(x).lower() for x in
                            (config.get("public_api_keys_sha256") or []) if x}
        self.upstream_authorization = {
            str(k): str(v) for k, v in (config.get("upstream_authorization") or {}).items()
            if v
        }
        self.retry_after_s = max(1, int(config.get("retry_after_s") or 5))
        self.state_file = str(config.get("state_file") or "")
        self.active: Optional[str] = self._persisted_active()
        if self.active not in self.upstreams:
            self.active = None
        if self.active is None:
            initial = config.get("active_engine")
            self.active = initial if initial in self.upstreams else None
        self.phase = "serving" if self.active else "failed"
        self.last_error = None if self.active else "no active engine"
        self.inflight = 0
        self.switch_id: Optional[str] = None

    def _persisted_active(self) -> Optional[str]:
        if not self.state_file:
            return None
        try:
            data = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
            return data.get("active_engine")
        except (OSError, ValueError, AttributeError):
            return None

    def status(self) -> dict:
        return {
            "ok": True, "phase": self.phase, "active_engine": self.active,
            "inflight": self.inflight, "last_error": self.last_error,
            "switch_id": self.switch_id, "upstreams": sorted(self.upstreams),
        }

    def acquire(self) -> Optional[str]:
        if self.phase != "serving" or not self.active:
            return None
        if self.active not in self.upstreams:
            return None
        self.inflight += 1
        return self.active

    def release(self) -> None:
        self.inflight = max(0, self.inflight - 1)

    def authorized(self, authorization: Optional[str]) -> bool:
        if not self.public_keys:
            return True
        token = ""
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        if not token:
            return False
        return hashlib.sha256(token.encode("utf-8")).hexdigest().lower() in self.public_keys

    def begin_switch(self, expected_active: Optional[str], switch_id: Optional[str]) -> None:
        if self.phase == "draining":
            raise ControlConflict("a switch is already draining requests")
        if self.phase not in ("serving", "failed"):
            raise ControlConflict(f"cannot begin a switch from phase {self.phase}")
        if expected_active != self.active:
            raise ControlConflict(
                f"active engine changed: expected {expected_active!r}, current {self.active!r}")
        self.phase = "draining"
        self.last_error = None
        self.switch_id = switch_id

    def activate(self, engine: str) -> None:
        if engine not in self.upstreams:
            raise ControlConflict(f"unknown engine: {engine}")
        self.active = engine
        self.phase = "serving"
        self.last_error = None
        self.switch_id = None
        _atomic_json(self.state_file, {"active_engine": engine})

    def abort(self) -> None:
        self.phase = "serving" if self.active in self.upstreams else "failed"
        self.last_error = None if self.phase == "serving" else "no active engine"
        self.switch_id = None

    def fail(self, message: str) -> None:
        self.phase = "failed"
        self.last_error = str(message or "switch failed")
        self.switch_id = None

    def configure(self, payload: dict) -> None:
        upstreams = payload.get("upstreams")
        if isinstance(upstreams, dict):
            self.upstreams = {str(k): str(v).rstrip("/") for k, v in upstreams.items()}
        if isinstance(payload.get("public_api_keys_sha256"), list):
            self.public_keys = {str(x).lower() for x in payload["public_api_keys_sha256"] if x}
        if isinstance(payload.get("upstream_authorization"), dict):
            self.upstream_authorization = {
                str(k): str(v) for k, v in payload["upstream_authorization"].items() if v
            }
        if self.active not in self.upstreams:
            self.active = None
            if self.phase == "serving":
                self.phase = "failed"
                self.last_error = "active engine is no longer configured"


def _forward_headers(request: Request, state: FrontState, engine: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in _REQUEST_SKIP:
            continue
        out[k] = v
    for key in [k for k in out if k.lower() == "authorization"]:
        out.pop(key, None)
    inject = state.upstream_authorization.get(engine)
    if inject:
        out["Authorization"] = inject
    elif not state.public_keys:
        original = request.headers.get("authorization")
        if original:
            out["Authorization"] = original
    return out


def _response_headers(upstream: httpx.Response) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in upstream.headers.items():
        if k.lower() in _RESPONSE_SKIP:
            continue
        out[k] = v
    return out


async def _control_call(state: FrontState, message: dict) -> dict:
    cmd = message.get("cmd")
    try:
        if cmd == "status":
            return state.status()
        if cmd == "begin_switch":
            state.begin_switch(message.get("expected_active"), message.get("switch_id"))
            return state.status()
        if cmd == "activate":
            state.activate(str(message.get("engine") or ""))
            return state.status()
        if cmd == "abort":
            state.abort()
            return state.status()
        if cmd == "fail":
            state.fail(str(message.get("error") or "switch failed"))
            return state.status()
        if cmd == "configure":
            state.configure(message)
            return state.status()
        return {"ok": False, "error": f"unknown control command: {cmd}"}
    except ControlConflict as e:
        return {"ok": False, "error": str(e), "status": 409}


async def _handle_control(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                          state: FrontState) -> None:
    try:
        raw = await asyncio.wait_for(reader.readline(), timeout=5)
        if not raw or len(raw) > 1_048_576:
            return
        try:
            message = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            reply = {"ok": False, "error": "invalid JSON", "status": 400}
        else:
            reply = await _control_call(state, message if isinstance(message, dict) else {})
        writer.write((json.dumps(reply, separators=(",", ":")) + "\n").encode("utf-8"))
        await writer.drain()
    except (ConnectionError, asyncio.TimeoutError):
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


def create_app(config: dict, *, client: Optional[httpx.AsyncClient] = None) -> FastAPI:
    state = FrontState(config)
    control_socket = str(config.get("control_socket") or "")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.front = state
        app.state.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=None, write=None, pool=None),
            follow_redirects=False, trust_env=False,
        )
        owns_client = client is None
        server = None
        if control_socket and hasattr(asyncio, "start_unix_server"):
            path = Path(control_socket)
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            server = await asyncio.start_unix_server(
                lambda r, w: _handle_control(r, w, state), path=str(path))
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        elif control_socket:
            log.warning("Unix control sockets are not supported on this platform; "
                        "the engine front starts without local control")
        try:
            yield
        finally:
            if server is not None:
                server.close()
                await server.wait_closed()
                try:
                    Path(control_socket).unlink()
                except FileNotFoundError:
                    pass
            if owns_client:
                await app.state.client.aclose()

    app = FastAPI(title="LLM Systems Engine Front", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.front = state

    @app.get("/__engine_front/health")
    async def front_health():
        return JSONResponse({
            "ok": state.phase == "serving",
            **state.status(),
        })

    @app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
    async def proxy_v1(path: str, request: Request):
        state = request.app.state.front
        if not _inference_path_allowed(request.method, request.url.path):
            return JSONResponse(
                status_code=404,
                content={"error": {"message": "this path is not exposed by the engine front",
                                   "type": "invalid_request_error", "code": 404}})
        if not state.authorized(request.headers.get("authorization")):
            return JSONResponse(
                status_code=401,
                content={"error": {"message": "invalid API key", "type": "auth", "code": 401}},
                headers={"WWW-Authenticate": "Bearer"},
            )
        engine = state.acquire()
        if engine is None:
            resp = _openai_error("engine is switching; retry shortly", 503, "engine_switching")
            resp.headers["Retry-After"] = str(state.retry_after_s)
            return resp

        released = False

        def release_once() -> None:
            nonlocal released
            if not released:
                state.release()
                released = True

        client_obj: httpx.AsyncClient = request.app.state.client
        base = state.upstreams[engine]
        query = request.url.query
        url = f"{base}{request.url.path}" + (f"?{query}" if query else "")
        has_body = request.method in _BODY_METHODS or bool(request.headers.get("content-length"))
        content = request.stream() if has_body else None
        try:
            headers = _forward_headers(request, state, engine)
            upstream_req = client_obj.build_request(
                request.method, url, headers=headers, content=content)
            upstream = await client_obj.send(upstream_req, stream=True)
        except asyncio.CancelledError:
            release_once()
            raise
        except Exception as e:
            release_once()
            log.warning("front upstream dial failed for %s: %s", engine, type(e).__name__)
            return _openai_error("active engine is unavailable", 502, "upstream_unavailable")

        async def body() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("front upstream stream ended for %s: %s", engine, type(e).__name__)
            finally:
                await upstream.aclose()
                release_once()

        response = StreamingResponse(
            body(), status_code=upstream.status_code,
            headers=_response_headers(upstream),
            background=BackgroundTask(release_once),
        )
        return response

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="LLM Systems stable engine front")
    parser.add_argument("--config", required=True, help="JSON config written by the agent")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()
    logging.basicConfig(level=getattr(logging, str(args.log_level).upper(), logging.INFO))
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    listen_host = str(config.get("listen_host") or "127.0.0.1")
    listen_port = int(config.get("listen_port") or 8000)
    app = create_app(config)
    uvicorn.run(app, host=listen_host, port=listen_port, log_level=args.log_level.lower(),
                proxy_headers=False, server_header=False)


if __name__ == "__main__":
    main()
