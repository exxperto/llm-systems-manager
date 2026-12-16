"""Engine-group switch state machine with fake systemd, GPU, HTTP and front."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import engine_registry
import engine_groups
from engine_groups import EngineControl, EngineControlError


class _Resp:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status
        self.ok = 200 <= status < 300

    def json(self):
        return self._data


class FakeFront:
    def __init__(self, active="vllm-main"):
        self.active = active
        self.phase = "serving"
        self.inflight = 0
        self.last_error = None
        self.upstreams = {"vllm-main", "basalt-main"}
        self.fail_activate = None

    def request(self, payload):
        cmd = payload.get("cmd")
        if cmd == "status":
            return {"ok": True, "phase": self.phase, "active_engine": self.active,
                    "inflight": self.inflight, "last_error": self.last_error}
        if cmd == "begin_switch":
            if self.phase == "draining":
                raise EngineControlError("already draining", 409)
            if payload.get("expected_active") != self.active:
                raise EngineControlError("active changed", 409)
            self.phase = "draining"
            return {"ok": True}
        if cmd == "abort":
            self.phase = "serving"
            return {"ok": True}
        if cmd == "activate":
            if payload.get("engine") not in self.upstreams:
                raise EngineControlError("unknown upstream", 400)
            if self.fail_activate == payload.get("engine"):
                raise EngineControlError("injected activate failure", 500)
            self.active = payload["engine"]
            self.phase = "serving"
            return {"ok": True}
        if cmd == "fail":
            self.phase = "failed"
            self.last_error = payload.get("error")
            return {"ok": True}
        if cmd == "stop":
            self.active = None
            self.phase = "stopped"
            self.last_error = None
            return {"ok": True}
        if cmd == "configure":
            if isinstance(payload.get("upstreams"), dict):
                self.upstreams = set(payload["upstreams"])
            return {"ok": True}
        raise AssertionError(payload)


def _registry():
    return {"engines": [
        {"id": "vllm-main", "type": "vllm", "unit": "vllm-main.service",
         "api_url": "http://127.0.0.1:8001", "models": ["swift-qwen4"],
         "actual_models": ["swift-qwen4-35b-a3b-w4a16"],
         "model_map": {"swift-qwen4-35b-a3b-w4a16": "swift-qwen4"}},
        {"id": "basalt-main", "type": "basalt", "unit": "basalt-main.service",
         "api_url": "http://127.0.0.1:8080", "models": ["swift-qwen4"],
         "actual_models": ["Qwen4-35B-A3B-NVFP4"],
         "model_map": {"Qwen4-35B-A3B-NVFP4": "swift-qwen4"}},
    ]}


class Harness:
    def __init__(self, tmp_path: Path, *, fail_start: str | None = None,
                 inflight: int = 0, gpu_free: float = 1000.0):
        self.dir = tmp_path
        self.registry_path = tmp_path / "engines.json"
        self.registry_path.write_text(json.dumps(_registry()), encoding="utf-8")
        self.front = FakeFront("vllm-main")
        self.front.inflight = inflight
        self.fail_start = fail_start
        self.units = {"vllm-main.service": True, "basalt-main.service": False}
        self.urls = {"vllm-main.service": "http://127.0.0.1:8001",
                     "basalt-main.service": "http://127.0.0.1:8080"}
        self.calls: list[tuple[str, str]] = []
        self.started_ready = set()
        now = {"t": 0.0}
        (tmp_path / "state").mkdir()
        self.control = EngineControl(
            str(self.registry_path),
            str(tmp_path / "groups.json"),
            str(tmp_path / "state" / "switch.json"),
            str(tmp_path / "state"),
            systemctl_runner=self._systemctl,
            unit_active_fn=lambda unit: self.units.get(unit, False),
            port_open_fn=lambda url: any(
                self.units.get(unit) and self.urls[unit] == url for unit in self.urls),
            gpu_free_fn=lambda index: gpu_free,
            front_client_factory=lambda _sock: self.front,
            clock=lambda: now["t"],
            sleep=lambda sec: now.__setitem__("t", now["t"] + sec),
            poll_interval_s=0.2,
            request_get=self._http_get,
            request_post=lambda *a, **k: _Resp({"ok": True}),
        )
        self.now = now

    def _systemctl(self, action, unit, timeout):
        self.calls.append((action, unit))
        if action == "stop":
            self.units[unit] = False
            return {"ok": True}
        if action == "start":
            if self.fail_start == unit:
                return {"ok": False, "error": "injected start failure"}
            self.units[unit] = True
            return {"ok": True}
        return {"ok": False, "error": "unexpected action"}

    def _http_get(self, url, headers=None, timeout=None):
        if url.endswith("/health"):
            return _Resp({"loaded": True})
        if url.endswith("/v1/models"):
            is_basalt = ":8080" in url
            row = {"id": "swift-qwen4"}
            if is_basalt:
                row["status"] = "loaded"
            return _Resp({"data": [row]})
        return _Resp({}, 404)

    def make_group(self):
        self.control.upsert_group("main", {
            "public_listen": "0.0.0.0:8000",
            "public_models": ["swift-qwen4"],
            "gpu": 0,
            "drain_timeout_s": 2,
            "stop_timeout_s": 2,
            "ready_timeout_s": 5,
        })
        self.control.add_member("main", "vllm-main", {"min_free_vram_mib": 0})
        self.control.add_member("main", "basalt-main", {"min_free_vram_mib": 100})


def test_switch_drains_stops_waits_for_vram_and_activates(tmp_path):
    h = Harness(tmp_path)
    h.make_group()
    job = h.control.run_switch_sync("main", "basalt-main")
    assert job["status"] == "succeeded"
    assert job["phase"] == "committed"
    assert h.front.active == "basalt-main"
    assert h.front.phase == "serving"
    assert h.calls == [("stop", "vllm-main.service"), ("start", "basalt-main.service")]
    assert h.control.load_groups()["main"]["members"][1]["min_free_vram_mib"] == 100
    assert h.control._state["last_committed"]["main"] == "basalt-main"


def test_drain_timeout_leaves_old_engine_serving(tmp_path):
    h = Harness(tmp_path, inflight=2)
    h.make_group()
    job = h.control.run_switch_sync("main", "basalt-main")
    assert job["status"] == "failed"
    assert job["phase"] == "drain_timeout"
    assert h.front.active == "vllm-main"
    assert h.front.phase == "serving"
    assert h.calls == []


def test_stop_drains_and_stops_without_starting_fallback_then_start_works(tmp_path):
    h = Harness(tmp_path)
    h.make_group()
    stopped = h.control.run_stop_sync("main")
    assert stopped["kind"] == "stop"
    assert stopped["status"] == "succeeded"
    assert stopped["phase"] == "stopped"
    assert h.front.phase == "stopped" and h.front.active is None
    assert h.units["vllm-main.service"] is False
    assert h.calls == [("stop", "vllm-main.service")]
    assert "main" not in h.control._state.get("last_committed", {})

    # The same start path recovers from an operator stop.
    started = h.control.run_switch_sync("main", "basalt-main")
    assert started["status"] == "succeeded"
    assert h.front.active == "basalt-main" and h.front.phase == "serving"
    assert h.control._state["last_committed"]["main"] == "basalt-main"


def test_stop_drain_timeout_leaves_active_engine_serving(tmp_path):
    h = Harness(tmp_path, inflight=2)
    h.make_group()
    job = h.control.run_stop_sync("main")
    assert job["status"] == "failed" and job["phase"] == "drain_timeout"
    assert h.front.active == "vllm-main"
    assert h.front.phase == "serving"
    assert h.calls == []


def test_restore_preserves_deliberate_stop(tmp_path):
    h = Harness(tmp_path)
    h.make_group()
    h.control.run_stop_sync("main")
    h.control.start_switch = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("stopped group must not autostart"))
    assert h.control.restore_on_start() == []
    assert h.front.phase == "stopped"
    assert h.front.active is None
    assert not any(h.units.values())


def test_start_failure_rolls_back_to_old_engine(tmp_path):
    h = Harness(tmp_path, fail_start="basalt-main.service")
    h.make_group()
    job = h.control.run_switch_sync("main", "basalt-main")
    assert job["status"] == "failed"
    assert job["phase"] == "rolled_back"
    assert h.front.active == "vllm-main"
    assert h.front.phase == "serving"
    assert ("start", "vllm-main.service") in h.calls
    assert h.control._state["last_committed"].get("main") is None


def test_vram_shortfall_rolls_back_before_starting_target(tmp_path):
    h = Harness(tmp_path, gpu_free=50.0)
    h.make_group()
    job = h.control.run_switch_sync("main", "basalt-main")
    assert job["status"] == "failed"
    assert job["phase"] == "rolled_back"
    assert ("start", "basalt-main.service") not in h.calls
    assert h.front.active == "vllm-main"


def test_registration_and_group_validation(tmp_path):
    h = Harness(tmp_path)
    h.control.upsert_group("main", {
        "public_listen": "0.0.0.0:8000", "public_models": ["swift-qwen4"],
        "gpu": 0, "members": [],
    })
    with pytest.raises(EngineControlError, match="not registered"):
        h.control.add_member("main", "missing")
    h.control.add_member("main", "vllm-main")
    h.control.add_member("main", "basalt-main", {"min_free_vram_mib": 10})
    with pytest.raises(EngineControlError, match="already belongs"):
        h.control.upsert_group("other", {
            "public_listen": "0.0.0.0:8001", "public_models": ["swift-qwen4"],
            "gpu": 1, "members": [{"engine_id": "vllm-main"}],
        })
    # Required models must include the group's public model id.
    with pytest.raises(EngineControlError, match="public model"):
        h.control.upsert_group("main", {
            "members": [{"engine_id": "vllm-main", "required_models": ["other"]}]})
    with pytest.raises(EngineControlError, match="finite"):
        h.control.upsert_group("main", {"drain_timeout_s": float("nan")})


def test_front_config_never_contains_upstream_bearer(tmp_path):
    h = Harness(tmp_path)
    auth = tmp_path / "basalt.auth"
    auth.write_text("Bearer top-secret", encoding="utf-8")
    data = json.loads(h.registry_path.read_text(encoding="utf-8"))
    data["engines"][1]["auth_file"] = str(auth)
    h.registry_path.write_text(json.dumps(data), encoding="utf-8")
    h.make_group()
    cfg = json.loads((tmp_path / "state" / "front-main.json").read_text(encoding="utf-8"))
    assert cfg["upstreams"]["basalt-main"] == "http://127.0.0.1:8080"
    # Front runs as the same unprivileged service user and needs the injected
    # value, so it is in its 0600 config; the manager/agent state API must hide it.
    assert cfg["upstream_authorization"]["basalt-main"] == "Bearer top-secret"
    assert cfg["engine_actual_models"]["basalt-main"] == ["Qwen4-35B-A3B-NVFP4"]
    assert cfg["engine_model_map"]["basalt-main"] == {"Qwen4-35B-A3B-NVFP4": "swift-qwen4"}
    assert cfg["engine_labels"]["basalt-main"] == "basalt-main"
    state = h.control.state_payload()
    assert "top-secret" not in json.dumps(state)
    assert all("auth_file" not in row for row in state["registry"])


def test_restore_adopts_ready_engine_activated_before_crash(tmp_path):
    h = Harness(tmp_path)
    h.make_group()
    h.control._state["last_committed"]["main"] = "vllm-main"
    h.front.active = "basalt-main"       # front activated target, state not yet persisted
    h.front.phase = "serving"
    h.units["basalt-main.service"] = True
    h.units["vllm-main.service"] = False
    h.control.start_switch = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no switch needed"))
    assert h.control.restore_on_start() == []
    assert h.control._state["last_committed"]["main"] == "basalt-main"


def test_restore_stops_partial_target_and_restores_last(tmp_path):
    h = Harness(tmp_path)
    h.make_group()
    h.control._state["last_committed"]["main"] = "vllm-main"
    h.front.phase = "draining"
    h.units["basalt-main.service"] = True   # target left running before crash
    h.units["vllm-main.service"] = False
    calls = []
    h.control.start_switch = lambda gid, target: calls.append((gid, target)) or {"id": "restore"}
    assert h.control.restore_on_start() == [{"id": "restore"}]
    assert h.front.phase == "serving"
    assert ("stop", "basalt-main.service") in h.calls
    assert calls == [("main", "vllm-main")]


def test_restore_without_committed_engine_releases_front_and_stops_partial_target(tmp_path):
    h = Harness(tmp_path)
    h.make_group()
    h.front.phase = "draining"
    h.front.active = None
    h.units["basalt-main.service"] = True
    h.units["vllm-main.service"] = False
    h.control.start_switch = lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing to restore"))
    assert h.control.restore_on_start() == []
    assert h.front.phase == "failed"
    assert ("stop", "basalt-main.service") in h.calls


def test_failed_front_restore_does_not_leave_front_draining(tmp_path):
    h = Harness(tmp_path, fail_start="basalt-main.service")
    h.make_group()
    h.front.fail_activate = "vllm-main"
    job = h.control.run_switch_sync("main", "basalt-main")
    assert job["phase"] == "rollback_failed"
    assert h.front.phase == "failed"


def test_web_registration_uses_helper_writes_registry_and_validates_groups(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.make_group()
    sudo = str(tmp_path / "engine-sudoers")
    monkeypatch.setattr(engine_groups, "DEFAULT_REGISTRY_PATH", str(h.registry_path))

    def runner(payload):
        rec = engine_registry.write_registry(h.registry_path, sudo, "llmsys", payload)
        return {**rec, "url": rec["api_url"]}

    h.control.register_runner = runner
    rec = h.control.update_registry("vllm-alt", {
        "type": "vllm", "unit": "vllm-alt.service", "url": "http://127.0.0.1:8011",
        "label": "vLLM alt", "models": ["swift-qwen4"],
        "actual_models": ["swift-qwen4-alt"],
        "model_map": {"swift-qwen4-alt": "swift-qwen4"},
    })
    assert rec["id"] == "vllm-alt"
    assert any(r["id"] == "vllm-alt" for r in h.control.state_payload()["registry"])
    # A new engine is not added to any group or started by registration.
    assert all(m["engine_id"] != "vllm-alt" for m in h.control.load_groups()["main"]["members"])
    assert ("start", "vllm-alt.service") not in h.calls

    before = Path(h.registry_path).read_text(encoding="utf-8")
    with pytest.raises(EngineControlError, match="would break a group"):
        h.control.update_registry("basalt-main", {
            "type": "basalt", "unit": "basalt-main.service", "url": "http://127.0.0.1:8080",
            "models": ["other"], "actual_models": ["other-native"],
            "model_map": {"other-native": "other"},
        })
    assert Path(h.registry_path).read_text(encoding="utf-8") == before
    with pytest.raises(EngineControlError, match="cannot change unit"):
        h.control.update_registry("basalt-main", {
            "type": "basalt", "unit": "basalt-other.service", "url": "http://127.0.0.1:8080",
            "models": ["swift-qwen4"], "actual_models": ["Qwen4-35B-A3B-NVFP4"],
            "model_map": {"Qwen4-35B-A3B-NVFP4": "swift-qwen4"},
        })
