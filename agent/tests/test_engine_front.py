"""Stable engine front: lifecycle phases, auth and transparent streaming proxy."""
from __future__ import annotations

import hashlib
import json
import asyncio

import httpx
import pytest

from engine_front import FrontState, _inference_path_allowed, create_app
from engine_groups import FrontControlClient


class _Stream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


def test_state_drain_and_switch_guard():
    state = FrontState({"upstreams": {"a": "http://127.0.0.1:1", "b": "http://127.0.0.1:2"},
                        "active_engine": "a"})
    assert state.acquire() == "a"
    assert state.acquire() == "a"
    assert state.inflight == 2
    state.begin_switch("a", "sw1")
    assert state.acquire() is None
    assert state.inflight == 2
    with pytest.raises(Exception):
        state.begin_switch("a", "sw2")
    state.activate("b")
    assert state.status()["phase"] == "serving"
    assert state.status()["active_engine"] == "b"
    state.release(); state.release()
    assert state.inflight == 0


def test_state_public_key_auth_and_upstream_auth_override():
    token = "public-token"
    state = FrontState({
        "upstreams": {"a": "http://127.0.0.1:1"},
        "public_api_keys_sha256": [hashlib.sha256(token.encode()).hexdigest()],
        "upstream_authorization": {"a": "Bearer internal"},
        "active_engine": "a",
    })
    assert state.authorized("Bearer public-token")
    assert not state.authorized("Bearer wrong")
    assert not state.authorized(None)


def test_operator_stop_survives_restart_and_allows_start(tmp_path):
    state_file = tmp_path / "state.json"
    cfg = {
        "upstreams": {"a": "http://127.0.0.1:1", "b": "http://127.0.0.1:2"},
        "active_engine": "a",
        "state_file": str(state_file),
    }
    state = FrontState(cfg)
    assert state.status()["phase"] == "serving"
    state.begin_switch("a", "sw-stop")
    state.stop()
    assert state.status()["phase"] == "stopped"
    assert state.status()["active_engine"] is None
    assert state.acquire() is None
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved == {"active_engine": None, "stopped": True}

    # A front restart must not resurrect the old configured engine.
    restarted = FrontState(cfg)
    assert restarted.status()["phase"] == "stopped"
    assert restarted.acquire() is None
    restarted.begin_switch(None, "sw-start")
    restarted.activate("b")
    assert restarted.status()["phase"] == "serving"
    assert json.loads(state_file.read_text(encoding="utf-8")) == {
        "active_engine": "b", "stopped": False}


class _Resp:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status
        self.ok = 200 <= status < 300

    def json(self):
        return self._data


def test_only_inference_paths_are_proxied():
    assert _inference_path_allowed("POST", "/v1/chat/completions")
    assert _inference_path_allowed("GET", "/v1/models")
    assert _inference_path_allowed("GET", "/v1/models/swift-qwen4")
    assert not _inference_path_allowed("POST", "/v1/load")
    assert not _inference_path_allowed("POST", "/v1/unload")
    assert not _inference_path_allowed("POST", "/v1/../sleep")
    assert not _inference_path_allowed("GET", "/v1/models/../metrics")
    assert not _inference_path_allowed("GET", "/v1/models/%2e%2e/load")
    assert not _inference_path_allowed("GET", "/metrics")
    assert not _inference_path_allowed("DELETE", "/v1/models/swift-qwen4")


def _engine_http(url, headers=None, timeout=None):
    if url.endswith("/health"):
        return _Resp({"loaded": True}, 200)
    if url.endswith("/v1/models"):
        return _Resp({"data": [{"id": "swift-qwen4", "status": "loaded"}]}, 200)
    if url.endswith("/v1/load"):
        return _Resp({"ok": True}, 200)
    return _Resp({}, 404)


def _front_fixture(tmp_path):
    upstream_seen = {}

    def upstream(request: httpx.Request) -> httpx.Response:
        body = request.content
        upstream_seen["path"] = request.url.path
        upstream_seen["auth"] = request.headers.get("authorization")
        upstream_seen["body"] = body
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              stream=_Stream([b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n']))

    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    app = create_app({
        "upstreams": {"vllm": "http://127.0.0.1:8001"},
        "active_engine": "vllm",
        "control_socket": str(tmp_path / "front.sock"),
        "state_file": str(tmp_path / "state.json"),
    }, client=upstream_client)
    return app, upstream_seen


@pytest.mark.asyncio
async def test_proxy_preserves_stream_and_auth(tmp_path):
    app, seen = _front_fixture(tmp_path)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://front") as c:
            r = await c.post(
                "/v1/chat/completions?trace=1",
                headers={"Authorization": "Bearer client-key"},
                json={"model": "swift-qwen4", "stream": True,
                      "messages": [{"role": "user", "content": "ping"}]})
    assert r.status_code == 200
    assert "data:" in r.text
    assert seen["path"] == "/v1/chat/completions"
    assert seen["auth"] == "Bearer client-key"
    assert json.loads(seen["body"])["model"] == "swift-qwen4"
    assert app.state.front.inflight == 0


@pytest.mark.asyncio
async def test_draining_rejects_new_requests(tmp_path):
    app, _seen = _front_fixture(tmp_path)
    async with app.router.lifespan_context(app):
        app.state.front.begin_switch("vllm", "sw1")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://front") as c:
            r = await c.post("/v1/chat/completions", json={"model": "swift-qwen4"})
    assert r.status_code == 503
    assert r.json()["error"]["type"] == "engine_switching"


@pytest.mark.asyncio
async def test_intentional_stop_reports_engine_stopped(tmp_path):
    app, _seen = _front_fixture(tmp_path)
    async with app.router.lifespan_context(app):
        app.state.front.stop()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://front") as c:
            r = await c.post("/v1/chat/completions", json={"model": "swift-qwen4"})
    assert r.status_code == 503
    assert r.json()["error"]["type"] == "engine_stopped"
    assert "stopped" in r.json()["error"]["message"]


@pytest.mark.asyncio
async def test_management_routes_are_not_proxied(tmp_path):
    app, seen = _front_fixture(tmp_path)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://front") as c:
            r = await c.post("/v1/load", json={"model": "swift-qwen4"})
    assert r.status_code == 404
    assert seen == {}


@pytest.mark.asyncio
async def test_public_auth_and_internal_key_injection(tmp_path):
    token = "client-secret"
    seen = {}

    def upstream(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"ok": True})

    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    app = create_app({
        "upstreams": {"vllm": "http://127.0.0.1:8001"},
        "active_engine": "vllm",
        "public_api_keys_sha256": [hashlib.sha256(token.encode()).hexdigest()],
        "upstream_authorization": {"vllm": "Bearer upstream-secret"},
    }, client=upstream_client)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://front") as c:
            bad = await c.get("/v1/models")
            good = await c.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    assert bad.status_code == 401
    assert good.status_code == 200
    assert seen["auth"] == "Bearer upstream-secret"


@pytest.mark.asyncio
async def test_models_report_actual_model_and_requests_translate(tmp_path):
    seen = {"post_models": [], "headers": {}}

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={
                "object": "list",
                "data": [{"id": "swift-qwen4", "object": "model",
                          "root": "/models/hf/swift-qwen4-35b-a3b-w4a16"}],
            })
        if request.url.path == "/v1/chat/completions":
            seen["post_models"].append(json.loads(request.content)["model"])
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    app = create_app({
        "upstreams": {"basalt-main": "http://127.0.0.1:8080",
                      "vllm-main": "http://127.0.0.1:8001"},
        "active_engine": "basalt-main",
        "public_models": ["swift-qwen4"],
        "engine_actual_models": {
            "basalt-main": ["Qwen4-35B-A3B-NVFP4"],
            "vllm-main": ["swift-qwen4-35b-a3b-w4a16"],
        },
        "engine_model_map": {
            "basalt-main": {"Qwen4-35B-A3B-NVFP4": "swift-qwen4"},
            "vllm-main": {"swift-qwen4-35b-a3b-w4a16": "swift-qwen4"},
        },
        "engine_labels": {"basalt-main": "Basalt", "vllm-main": "vLLM"},
        "engine_types": {"basalt-main": "basalt", "vllm-main": "vllm"},
    }, client=upstream_client)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://front") as c:
            models = await c.get("/v1/models")
            native = await c.post("/v1/chat/completions",
                                  json={"model": "Qwen4-35B-A3B-NVFP4", "messages": []})
            alias = await c.post("/v1/chat/completions",
                                 json={"model": "swift-qwen4", "messages": []})
    body = models.json()
    assert models.status_code == 200
    assert [m["id"] for m in body["data"]] == ["Qwen4-35B-A3B-NVFP4"]
    assert body["data"][0]["engine"] == {
        "id": "basalt-main", "type": "basalt", "label": "Basalt"}
    assert body["data"][0]["aliases"] == ["swift-qwen4"]
    assert body["data"][0]["served_as"] == "swift-qwen4"
    assert body["active_engine"]["id"] == "basalt-main"
    assert models.headers["x-llm-engine"] == "basalt-main"
    assert native.status_code == 200 and alias.status_code == 200
    assert seen["post_models"] == ["swift-qwen4", "swift-qwen4"]


@pytest.mark.skipif(not hasattr(asyncio, "start_unix_server"),
                    reason="Unix sockets are unavailable on this platform")
@pytest.mark.asyncio
async def test_front_control_socket_matches_agent_client(tmp_path):
    sock = str(tmp_path / "front.sock")
    app = create_app({
        "upstreams": {"vllm": "http://127.0.0.1:8001",
                      "basalt": "http://127.0.0.1:8080"},
        "active_engine": "vllm", "control_socket": sock,
        "state_file": str(tmp_path / "state.json"),
    })
    async with app.router.lifespan_context(app):
        client = FrontControlClient(sock)
        status = await asyncio.to_thread(client.request, {"cmd": "status"})
        assert status["active_engine"] == "vllm"
        await asyncio.to_thread(client.request, {
            "cmd": "begin_switch", "expected_active": "vllm", "switch_id": "sw"})
        assert app.state.front.phase == "draining"
        await asyncio.to_thread(client.request, {"cmd": "activate", "engine": "basalt"})
        assert app.state.front.active == "basalt"
        saved = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
        assert saved["active_engine"] == "basalt"
