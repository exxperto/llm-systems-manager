"""Mutually exclusive engine groups and their drain/stop/start/rollback coordinator.

The root-owned registry (ENGINE_REGISTRY_FILE) lists units the agent may control.
Group membership lives in an agent-owned JSON file and is editable through the
manager. Runtime control uses the local engine front's Unix socket; this module
never exposes a public inference listener.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import requests
from fastapi import Header, HTTPException

try:
    from _utils import atomic_write_text  # type: ignore
except ImportError:  # pragma: no cover - old agent bundles
    def atomic_write_text(path, content, mode=None, encoding="utf-8"):  # type: ignore
        p = Path(path)
        tmp = p.with_suffix(p.suffix + ".tmp")
        if mode is None:
            fh = open(tmp, "w", encoding=encoding)
        else:
            tmp.unlink(missing_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            fh = os.fdopen(fd, "w", encoding=encoding)
        with fh:
            if mode is not None:
                os.fchmod(fh.fileno(), mode)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(p)

log = logging.getLogger("llm-systems-agent.engine-groups")

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_UNIT_RE = re.compile(r"^[A-Za-z0-9_.@-]+\.service$")
_SUPPORTED_TYPES = ("vllm", "basalt")
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
REGISTER_HELPER = "/usr/local/libexec/llm-engine-register.py"
DEFAULT_REGISTRY_PATH = "/etc/llm-systems-agent/engines.json"
_ENGINE_UNIT_CANDIDATE_RE = re.compile(r"^(vllm|basalt)([-_@].*)?\.service$")
_ctx = None
_control: "EngineControl | None" = None


class EngineControlError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = int(status)


class FrontTransportError(RuntimeError):
    pass


def _validate_id(value: str, what: str = "id") -> str:
    value = str(value or "")
    if not _ID_RE.match(value):
        raise EngineControlError(f"invalid {what}: {value!r}")
    return value


def _validate_url(value: str) -> str:
    url = str(value or "").rstrip("/")
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.hostname not in _LOCAL_HOSTS:
        raise EngineControlError(
            "engine api_url must be http(s) on loopback (127.0.0.1/localhost/::1)")
    return url


def _validate_engine(rec: Any) -> dict:
    if not isinstance(rec, dict):
        raise EngineControlError("engine registry entry must be an object")
    eid = _validate_id(rec.get("id"), "engine_id")
    etype = str(rec.get("type") or "")
    if etype not in _SUPPORTED_TYPES:
        raise EngineControlError(f"unsupported engine type for {eid}: {etype!r}")
    unit = str(rec.get("unit") or "")
    if not _UNIT_RE.match(unit):
        raise EngineControlError(f"invalid systemd unit for {eid}: {unit!r}")
    out = {
        "id": eid,
        "type": etype,
        "unit": unit,
        "api_url": _validate_url(rec.get("api_url")),
        "label": str(rec.get("label") or eid),
    }
    if "models" in rec:
        models = rec.get("models")
        if not isinstance(models, list) or not all(isinstance(x, str) and x for x in models):
            raise EngineControlError(f"models for {eid} must be a list of non-empty strings")
        out["models"] = list(models)
    if "actual_models" in rec:
        actual = rec.get("actual_models")
        if not isinstance(actual, list) or not all(
                isinstance(x, str) and x.strip() for x in actual):
            raise EngineControlError(
                f"actual_models for {eid} must be a list of non-empty strings")
        out["actual_models"] = list(dict.fromkeys(x.strip() for x in actual))
    if "model_map" in rec:
        model_map = rec.get("model_map")
        if not isinstance(model_map, dict) or not all(
                isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
                for k, v in model_map.items()):
            raise EngineControlError(
                f"model_map for {eid} must map native ids to served model ids")
        out["model_map"] = {k.strip(): v.strip() for k, v in model_map.items()}
    if rec.get("auth_file"):
        out["auth_file"] = str(rec["auth_file"])
    if "gpu" in rec and rec.get("gpu") is not None:
        out["gpu"] = int(rec["gpu"])
    return out


def normalise_registry(data: Any) -> dict[str, dict]:
    if data is None:
        return {}
    rows = data.get("engines") if isinstance(data, dict) else data
    if isinstance(rows, dict):
        rows = [{"id": k, **(v if isinstance(v, dict) else {})} for k, v in rows.items()]
    if not isinstance(rows, list):
        raise EngineControlError("engine registry must contain an engines list")
    out: dict[str, dict] = {}
    for rec in rows:
        norm = _validate_engine(rec)
        if norm["id"] in out:
            raise EngineControlError(f"duplicate engine id: {norm['id']}")
        out[norm["id"]] = norm
    return out


def _listen_parts(value: Any) -> tuple[str, int]:
    text = str(value or "").strip()
    if not text or ":" not in text:
        raise EngineControlError("public_listen must be host:port")
    host, _, port_s = text.rpartition(":")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        port = int(port_s)
    except ValueError:
        raise EngineControlError("public_listen port must be a number")
    if not host or not (0 < port < 65536):
        raise EngineControlError("public_listen must be host:port with 1..65535")
    return host, port


def _float_field(value: Any, default: float, minimum: float) -> float:
    try:
        out = float(value if value is not None else default)
    except (TypeError, ValueError):
        raise EngineControlError("timeout must be a number")
    if not math.isfinite(out):
        raise EngineControlError("timeout must be finite")
    if out < minimum:
        raise EngineControlError(f"timeout must be >= {minimum}")
    return out


def normalise_group(gid: str, raw: Any, registry: dict[str, dict],
                    previous: Optional[dict] = None) -> dict:
    gid = _validate_id(gid, "group_id")
    if not isinstance(raw, dict):
        raise EngineControlError("group must be an object")
    base = dict(previous or {})
    base.update(raw)
    host, port = _listen_parts(base.get("public_listen"))
    public_models = base.get("public_models")
    if not isinstance(public_models, list) or not public_models or not all(
            isinstance(x, str) and x.strip() for x in public_models):
        raise EngineControlError("public_models must be a non-empty list of model ids")
    public_models = [x.strip() for x in public_models]
    try:
        gpu = None if base.get("gpu") in (None, "") else int(base.get("gpu"))
    except (TypeError, ValueError):
        raise EngineControlError("gpu must be an integer or null")
    members = base.get("members") or []
    if not isinstance(members, list):
        raise EngineControlError("members must be a list")
    out_members = []
    seen_ids: set[str] = set()
    seen_types: set[str] = set()
    for m in members:
        if not isinstance(m, dict):
            raise EngineControlError("group member must be an object")
        eid = _validate_id(m.get("engine_id"), "engine_id")
        if eid in seen_ids:
            raise EngineControlError(f"duplicate member: {eid}")
        seen_ids.add(eid)
        rec = registry.get(eid)
        if rec is None:
            raise EngineControlError(f"engine is not registered on this host: {eid}")
        if rec["type"] in seen_types:
            raise EngineControlError(
                f"this version allows one {rec['type']} engine per group")
        seen_types.add(rec["type"])
        required = m.get("required_models")
        if required is None:
            required = list(public_models)
        if not isinstance(required, list) or not all(isinstance(x, str) and x for x in required):
            raise EngineControlError("required_models must be a list of model ids")
        required = list(dict.fromkeys(required))
        if not set(public_models).issubset(set(required)):
            raise EngineControlError(
                f"{eid} must require every public model of the group")
        if rec.get("models") is not None and not set(required).issubset(set(rec["models"])):
            raise EngineControlError(f"{eid} is not configured for required models {required}")
        mapped = set((rec.get("model_map") or {}).values())
        if not mapped.issubset(set(required)):
            raise EngineControlError(
                f"{eid} model_map targets {sorted(mapped - set(required))} which are not required models")
        try:
            min_free = int(m.get("min_free_vram_mib") or 0)
        except (TypeError, ValueError):
            raise EngineControlError("min_free_vram_mib must be an integer")
        if min_free < 0:
            raise EngineControlError("min_free_vram_mib must be >= 0")
        out_members.append({
            "engine_id": eid,
            "required_models": required,
            "min_free_vram_mib": min_free,
        })
    if gpu is None and any(m["min_free_vram_mib"] > 0 for m in out_members):
        raise EngineControlError("gpu must be set when a member declares min_free_vram_mib")
    return {
        "id": gid,
        "public_listen": f"{host}:{port}",
        "public_models": public_models,
        "gpu": gpu,
        "drain_timeout_s": _float_field(base.get("drain_timeout_s"), 30.0, 0.0),
        "stop_timeout_s": _float_field(base.get("stop_timeout_s"), 90.0, 0.0),
        "ready_timeout_s": _float_field(base.get("ready_timeout_s"), 900.0, 1.0),
        "public_api_keys_sha256": [
            str(x).lower() for x in (base.get("public_api_keys_sha256") or [])
            if isinstance(x, str) and x
        ],
        "members": out_members,
    }


def _sanitise_registry(registry: dict[str, dict]) -> list[dict]:
    out = []
    for rec in registry.values():
        row = {k: v for k, v in rec.items() if k != "auth_file"}
        row["has_auth"] = bool(rec.get("auth_file"))
        out.append(row)
    return sorted(out, key=lambda r: r["id"])


class FrontControlClient:
    def __init__(self, socket_path: str, timeout: float = 5.0):
        self.socket_path = socket_path
        self.timeout = float(timeout)

    def request(self, payload: dict, timeout: Optional[float] = None) -> dict:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout or self.timeout)
        try:
            s.connect(self.socket_path)
            s.sendall((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
            chunks = []
            total = 0
            while True:
                part = s.recv(65536)
                if not part:
                    break
                chunks.append(part)
                total += len(part)
                if b"\n" in part:
                    break
                if total > 1_048_576:
                    raise FrontTransportError("front control reply is too large")
        except OSError as e:
            raise FrontTransportError(f"front control unavailable: {e}") from e
        finally:
            s.close()
        raw = b"".join(chunks).split(b"\n", 1)[0]
        if not raw:
            raise FrontTransportError("front control returned no data")
        try:
            reply = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise FrontTransportError("invalid front control response") from e
        if not isinstance(reply, dict) or not reply.get("ok"):
            err = (reply or {}).get("error") if isinstance(reply, dict) else "control error"
            raise EngineControlError(str(err or "front control error"), int(reply.get("status") or 409) if isinstance(reply, dict) else 409)
        return reply


def _real_systemctl(action: str, unit: str, timeout: float) -> dict:
    try:
        r = subprocess.run(
            ["sudo", "-n", "/usr/bin/systemctl", action, unit],
            capture_output=True, text=True, timeout=timeout,
        )
        return {"ok": r.returncode == 0, "rc": r.returncode,
                "error": (r.stderr or r.stdout or "").strip() or None}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _real_unit_active(unit: str, timeout: float = 10.0) -> Optional[bool]:
    try:
        r = subprocess.run(["systemctl", "is-active", unit],
                           capture_output=True, text=True, timeout=timeout)
        state = (r.stdout or "").strip().lower()
        return r.returncode == 0 and state == "active"
    except Exception:
        return None


def _real_port_open(api_url: str, timeout: float = 0.4) -> bool:
    p = urlparse(api_url)
    if not p.hostname:
        return False
    port = p.port or (443 if p.scheme == "https" else 80)
    try:
        with socket.create_connection((p.hostname, port), timeout=timeout):
            return True
    except OSError:
        return False


def _real_engine_register(payload: dict) -> dict:
    """Run the root-owned registration helper through its exact sudoers rule."""
    try:
        r = subprocess.run(
            ["sudo", "-n", "/usr/bin/python3", REGISTER_HELPER, "register-stdin"],
            input=json.dumps(payload, ensure_ascii=False), capture_output=True,
            text=True, timeout=20,
        )
    except Exception as e:
        raise EngineControlError(f"engine registration helper failed: {e}", 503)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "registration failed").strip()
        if detail.startswith("error: "):
            detail = detail[7:]
        raise EngineControlError(detail, 400)
    try:
        rec = json.loads((r.stdout or "").strip() or "{}")
    except ValueError:
        raise EngineControlError("registration helper returned invalid JSON", 503)
    if not isinstance(rec, dict) or not rec.get("id"):
        raise EngineControlError("registration helper returned no engine record", 503)
    return rec


def _installed_service_units() -> list[str]:
    try:
        r = subprocess.run(
            ["systemctl", "list-unit-files", "--type=service", "--no-legend",
             "--no-pager"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return []
    if r.returncode != 0:
        return []
    out = []
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if parts and _ENGINE_UNIT_CANDIDATE_RE.match(parts[0]):
            out.append(parts[0])
    return sorted(set(out))[:500]


def _real_gpu_free_mib(index: int) -> Optional[float]:
    try:
        r = subprocess.run(
            ["nvidia-smi", "-i", str(index), "--query-gpu=memory.free",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=4,
        )
        if r.returncode != 0:
            return None
        return float((r.stdout or "").strip().splitlines()[0])
    except Exception:
        return None


class EngineControl:
    def __init__(
        self,
        registry_path: str,
        groups_path: str,
        state_path: str,
        front_config_dir: str,
        *,
        systemctl_runner: Callable[[str, str, float], dict] = _real_systemctl,
        unit_active_fn: Callable[[str], Optional[bool]] = _real_unit_active,
        port_open_fn: Callable[[str], bool] = _real_port_open,
        gpu_free_fn: Callable[[int], Optional[float]] = _real_gpu_free_mib,
        front_client_factory: Optional[Callable[[str], Any]] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        poll_interval_s: float = 0.5,
        request_get: Optional[Callable[..., Any]] = None,
        request_post: Optional[Callable[..., Any]] = None,
        register_runner: Optional[Callable[[dict], dict]] = None,
    ):
        self.registry_path = str(registry_path)
        self.groups_path = str(groups_path)
        self.state_path = str(state_path)
        self.front_config_dir = str(front_config_dir)
        self.systemctl_runner = systemctl_runner
        self.unit_active_fn = unit_active_fn
        self.port_open_fn = port_open_fn
        self.gpu_free_fn = gpu_free_fn
        self.front_client_factory = front_client_factory or (
            lambda path: FrontControlClient(path))
        self.clock = clock
        self.sleep = sleep
        self.poll_interval_s = max(0.01, float(poll_interval_s))
        self.http_get = request_get or requests.get
        self.http_post = request_post or requests.post
        self.register_runner = register_runner or _real_engine_register
        self.log = log
        self._lock = threading.RLock()
        self._running_groups: set[str] = set()
        self._state = self._read_json(self.state_path, {"last_committed": {}, "jobs": {}})
        if not isinstance(self._state.get("last_committed"), dict):
            self._state["last_committed"] = {}
        if not isinstance(self._state.get("jobs"), dict):
            self._state["jobs"] = {}

    @staticmethod
    def _read_json(path: str, default: Any) -> Any:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return default

    def _persist(self, path: str, obj: Any, mode: Optional[int] = None) -> None:
        atomic_write_text(path, json.dumps(obj, indent=2, sort_keys=True), mode=mode)

    def load_registry(self) -> dict[str, dict]:
        return normalise_registry(self._read_json(self.registry_path, {"engines": []}))

    def load_groups(self) -> dict[str, dict]:
        registry = self.load_registry()
        raw = self._read_json(self.groups_path, {"groups": {}})
        rows = raw.get("groups") if isinstance(raw, dict) else raw
        if isinstance(rows, list):
            rows = {str(g.get("id")): g for g in rows if isinstance(g, dict) and g.get("id")}
        if not isinstance(rows, dict):
            raise EngineControlError("engine groups file is malformed")
        out = {}
        used_engines: set[str] = set()
        used_gpus: dict[int, str] = {}
        for gid, raw_group in rows.items():
            group = normalise_group(gid, raw_group, registry)
            for m in group["members"]:
                if m["engine_id"] in used_engines:
                    raise EngineControlError(
                        f"engine {m['engine_id']} belongs to more than one group")
                used_engines.add(m["engine_id"])
            if group.get("gpu") is not None:
                if group["gpu"] in used_gpus:
                    raise EngineControlError(
                        f"gpu {group['gpu']} is shared by groups {used_gpus[group['gpu']]} and {gid}")
                used_gpus[group["gpu"]] = gid
            out[gid] = group
        return out

    def _save_groups(self, groups: dict[str, dict]) -> None:
        self._persist(self.groups_path, {"groups": groups})

    def upsert_group(self, group_id: str, payload: dict) -> dict:
        with self._lock:
            registry = self.load_registry()
            groups = self.load_groups()
            prev = groups.get(group_id) or {}
            if group_id in self._running_groups:
                raise EngineControlError(f"a switch is running for group {group_id}", 409)
            merged = dict(prev)
            for k, v in (payload or {}).items():
                if k not in ("id",):
                    merged[k] = v
            group = normalise_group(group_id, merged, registry, previous=prev)
            if prev:
                old_ids = {m["engine_id"] for m in prev.get("members") or []}
                new_ids = {m["engine_id"] for m in group["members"]}
                if old_ids != new_ids:
                    last = self._state.get("last_committed", {}).get(group_id)
                    if last in old_ids and last not in new_ids:
                        raise EngineControlError(
                            f"cannot remove the last committed engine {last} from group {group_id}", 409)
                    sock = self._front_paths(group_id)[1]
                    try:
                        front = self.front_client_factory(sock).request({"cmd": "status"})
                    except Exception:
                        front = {}
                    active = front.get("active_engine")
                    if active in old_ids and active not in new_ids:
                        raise EngineControlError(
                            f"cannot remove the active engine {active} from group {group_id}", 409)
                    if front.get("phase") == "draining":
                        raise EngineControlError(
                            f"cannot change membership while group {group_id} is draining", 409)
            for other_id, other in groups.items():
                if other_id == group_id:
                    continue
                other_engine_ids = {m["engine_id"] for m in other["members"]}
                for m in group["members"]:
                    if m["engine_id"] in other_engine_ids:
                        raise EngineControlError(
                            f"engine {m['engine_id']} already belongs to group {other_id}")
                if (group.get("gpu") is not None
                        and other.get("gpu") == group.get("gpu")):
                    raise EngineControlError(
                        f"gpu {group['gpu']} already belongs to group {other_id}")
            groups[group_id] = group
            self._save_groups(groups)
            self._write_front_configs(groups, registry)
            err = self._configure_running_front(group, registry)
            if err:
                if prev:
                    groups[group_id] = prev
                else:
                    groups.pop(group_id, None)
                self._save_groups(groups)
                self._write_front_configs(groups, registry)
                raise EngineControlError(
                    f"the live front rejected the new configuration: {err}", 503)
            return group

    def registry_schema(self) -> dict:
        """Installed service candidates and engine defaults for the registration UI."""
        registry = self.load_registry()
        by_unit = {rec["unit"]: rec["id"] for rec in registry.values()}
        units = [{"unit": u, "registered_id": by_unit.get(u)}
                 for u in _installed_service_units()]
        return {
            "ok": True,
            "types": list(_SUPPORTED_TYPES),
            "default_urls": {"vllm": "http://127.0.0.1:8001",
                             "basalt": "http://127.0.0.1:8080"},
            "units": units,
            "web_registration": self.registry_path == DEFAULT_REGISTRY_PATH,
        }

    def update_registry(self, engine_id: str, body: Any) -> dict:
        """Register or update an engine through the root-owned narrow helper.

        Registration only expands the allow-list and metadata; it never starts
        or stops a unit. Existing grouped engines keep their identity
        (type/unit/url), and all groups are revalidated before writing.
        """
        if not isinstance(body, dict):
            raise EngineControlError("registration body must be an object")
        if body.get("id") not in (None, engine_id):
            raise EngineControlError("engine id in the body must match the URL", 400)
        if self.registry_path != DEFAULT_REGISTRY_PATH:
            raise EngineControlError(
                "UI engine registration requires the default registry path; "
                "use the local root CLI for a custom registry", 409)
        payload = dict(body)
        payload["id"] = engine_id
        try:
            import engine_registry as _registry
            norm = _registry.validate_web_record(payload)
        except ValueError as e:
            raise EngineControlError(str(e), 400)
        with self._lock:
            registry = self.load_registry()
            groups = self.load_groups()
            member_gids = [gid for gid, group in groups.items()
                           if any(m["engine_id"] == engine_id for m in group["members"])]
            if any(gid in self._running_groups for gid in member_gids):
                raise EngineControlError(
                    f"cannot change registry while group {member_gids[0]} has a running action", 409)
            prev = registry.get(engine_id)
            if prev is not None and member_gids:
                for field in ("type", "unit", "api_url"):
                    if prev.get(field) != norm.get(field):
                        raise EngineControlError(
                            f"cannot change {field} of {engine_id}: it belongs to group {member_gids[0]}; "
                            "remove it from the group first", 409)
            candidate = dict(registry)
            try:
                candidate[engine_id] = _validate_engine(norm)
                for gid in member_gids:
                    normalise_group(gid, groups[gid], candidate)
            except EngineControlError as e:
                raise EngineControlError(f"registration would break a group: {e}", 400)
            for other_id, other in registry.items():
                if other_id == engine_id:
                    continue
                if other.get("unit") == norm.get("unit"):
                    raise EngineControlError(
                        f"unit {norm.get('unit')} is already registered as {other_id}", 409)
                if other.get("api_url") == norm.get("api_url"):
                    raise EngineControlError(
                        f"URL {norm.get('api_url')} is already registered as {other_id}", 409)
            helper_payload = {k: v for k, v in norm.items() if k != "api_url"}
            helper_payload["url"] = norm["api_url"]
            written = self.register_runner(helper_payload)
            new_registry = self.load_registry()
            self._write_front_configs(groups, new_registry)
            front_errors = []
            for group in groups.values():
                err = self._configure_running_front(group, new_registry)
                if err:
                    self.log.warning("registered %s but front config push failed for %s: %s",
                                     engine_id, group["id"], err)
                    front_errors.append(f"{group['id']}: {err}")
            if front_errors:
                raise EngineControlError(
                    "registration was saved, but the live front rejected the new configuration: "
                    + "; ".join(front_errors), 503)
            return written

    def add_member(self, group_id: str, engine_id: str, payload: Optional[dict] = None) -> dict:
        payload = dict(payload or {})
        with self._lock:
            groups = self.load_groups()
            group = groups.get(group_id)
            if group is None:
                raise EngineControlError(f"unknown group: {group_id}", 404)
            if any(m["engine_id"] == engine_id for m in group["members"]):
                raise EngineControlError(f"engine {engine_id} is already in group {group_id}", 409)
            members = list(group["members"]) + [{
                "engine_id": engine_id,
                "required_models": payload.get("required_models", group["public_models"]),
                "min_free_vram_mib": payload.get("min_free_vram_mib", 0),
            }]
            req = {"members": members}
            return self.upsert_group(group_id, req)

    def remove_member(self, group_id: str, engine_id: str) -> dict:
        with self._lock:
            groups = self.load_groups()
            group = groups.get(group_id)
            if group is None:
                raise EngineControlError(f"unknown group: {group_id}", 404)
            members = [m for m in group["members"] if m["engine_id"] != engine_id]
            if len(members) == len(group["members"]):
                raise EngineControlError(f"engine {engine_id} is not in group {group_id}", 404)
            return self.upsert_group(group_id, {"members": members})

    def _front_paths(self, group_id: str) -> tuple[str, str]:
        base = Path(self.front_config_dir)
        return str(base / f"front-{group_id}.json"), str(base / f"front-{group_id}.sock")

    def _upstream_authorization(self, registry: dict[str, dict],
                                engine_ids: Optional[set[str]] = None) -> dict[str, str]:
        out = {}
        for eid, rec in registry.items():
            if engine_ids is not None and eid not in engine_ids:
                continue
            path = rec.get("auth_file")
            if not path:
                continue
            try:
                value = Path(path).read_text(encoding="utf-8").strip()
            except OSError as e:
                self.log.warning("engine auth file for %s is unreadable: %s", eid, e)
                continue
            if value:
                out[eid] = value if value.lower().startswith("bearer ") else f"Bearer {value}"
        return out

    def _front_config(self, group: dict, registry: dict[str, dict]) -> dict:
        gid = group["id"]
        config_path, sock = self._front_paths(gid)
        host, port = _listen_parts(group["public_listen"])
        upstreams = {}
        engine_labels = {}
        engine_types = {}
        engine_actual_models = {}
        engine_model_map = {}
        for m in group["members"]:
            rec = registry.get(m["engine_id"])
            if rec:
                upstreams[m["engine_id"]] = rec["api_url"]
                engine_labels[m["engine_id"]] = rec.get("label") or m["engine_id"]
                engine_types[m["engine_id"]] = rec.get("type") or ""
                engine_actual_models[m["engine_id"]] = list(rec.get("actual_models") or [])
                required = set(m.get("required_models") or [])
                engine_model_map[m["engine_id"]] = {
                    native: served
                    for native, served in (rec.get("model_map") or {}).items()
                    if served in required
                }
        return {
            "group": gid,
            "listen_host": host,
            "listen_port": port,
            "upstreams": upstreams,
            "engine_labels": engine_labels,
            "engine_types": engine_types,
            "engine_actual_models": engine_actual_models,
            "engine_model_map": engine_model_map,
            "public_models": list(group.get("public_models") or []),
            "active_engine": self._state.get("last_committed", {}).get(gid),
            "public_api_keys_sha256": group.get("public_api_keys_sha256") or [],
            "upstream_authorization": self._upstream_authorization(
                registry, {m["engine_id"] for m in group["members"]}),
            "control_socket": sock,
            "state_file": str(Path(self.front_config_dir) / f"front-{gid}.state.json"),
            "retry_after_s": 5,
        }

    def _write_front_configs(self, groups: dict[str, dict], registry: dict[str, dict]) -> None:
        Path(self.front_config_dir).mkdir(parents=True, exist_ok=True)
        for group in groups.values():
            path, _sock = self._front_paths(group["id"])
            cfg = self._front_config(group, registry)
            self._persist(path, cfg, mode=0o600)

    def _configure_running_front(self, group: dict,
                                 registry: dict[str, dict]) -> Optional[str]:
        _config_path, sock = self._front_paths(group["id"])
        if not Path(sock).exists():
            return None
        cfg = self._front_config(group, registry)
        try:
            self.front_client_factory(sock).request({
                "cmd": "configure",
                "upstreams": cfg["upstreams"],
                "public_api_keys_sha256": cfg["public_api_keys_sha256"],
                "upstream_authorization": cfg["upstream_authorization"],
                "engine_labels": cfg["engine_labels"],
                "engine_types": cfg["engine_types"],
                "engine_actual_models": cfg["engine_actual_models"],
                "engine_model_map": cfg["engine_model_map"],
                "public_models": cfg["public_models"],
            })
            return None
        except Exception as e:
            self.log.warning("could not push engine front config: %s", e)
            return str(e)

    def initialize_front_configs(self) -> dict[str, str]:
        with self._lock:
            registry = self.load_registry()
            groups = self.load_groups()
            self._write_front_configs(groups, registry)
            for group in groups.values():
                err = self._configure_running_front(group, registry)
                if err:
                    self.log.warning("front config was not accepted for %s: %s",
                                     group["id"], err)
            return {gid: self._front_paths(gid)[0] for gid in groups}

    def _persist_state(self) -> None:
        jobs = self._state.get("jobs") or {}
        if len(jobs) > 50:
            ordered = sorted(jobs.values(), key=lambda j: float(j.get("created_at") or 0))
            keep = {j["id"]: j for j in ordered[-50:]}
            self._state["jobs"] = keep
        self._persist(self.state_path, self._state, mode=0o600)

    def _set_phase(self, job: dict, phase: str, **detail) -> None:
        job["phase"] = phase
        job["updated_at"] = time.time()
        event = {"phase": phase, "ts": job["updated_at"]}
        event.update({k: v for k, v in detail.items() if v is not None})
        job.setdefault("events", []).append(event)
        with self._lock:
            self._state["jobs"][job["id"]] = dict(job)
            self._persist_state()

    def get_job(self, job_id: str) -> Optional[dict]:
        with self._lock:
            job = self._state["jobs"].get(job_id)
            return json.loads(json.dumps(job)) if job else None

    def _new_job(self, group_id: str, target_engine: Optional[str], from_engine: Optional[str],
                 kind: str = "switch") -> dict:
        now = time.time()
        job = {
            "id": f"sw-{time.strftime('%Y%m%d%H%M%S', time.gmtime(now))}-{secrets.token_hex(3)}",
            "kind": kind, "group": group_id, "target_engine": target_engine,
            "from_engine": from_engine, "status": "running", "phase": "created",
            "error": None, "rollback_error": None, "created_at": now, "updated_at": now,
            "events": [],
        }
        with self._lock:
            self._state["jobs"][job["id"]] = job
            self._persist_state()
        return job

    def start_switch(self, group_id: str, target_engine: str) -> dict:
        with self._lock:
            groups = self.load_groups()
            group = groups.get(group_id)
            if group is None:
                raise EngineControlError(f"unknown group: {group_id}", 404)
            if not any(m["engine_id"] == target_engine for m in group["members"]):
                raise EngineControlError(
                    f"engine {target_engine} is not a member of group {group_id}", 400)
            if group_id in self._running_groups:
                raise EngineControlError(f"a switch is already running for group {group_id}", 409)
            sock = self._front_paths(group_id)[1]
            try:
                front = self.front_client_factory(sock).request({"cmd": "status"})
            except Exception as e:
                raise EngineControlError(f"engine front is unavailable: {e}", 503)
            old = front.get("active_engine")
            if old is not None and not any(m["engine_id"] == old for m in group["members"]):
                raise EngineControlError(f"active engine {old!r} is not in group {group_id}", 409)
            target_rec = self.load_registry().get(target_engine)
            if (target_engine != old and target_rec
                    and self.unit_active_fn(target_rec["unit"]) is True):
                raise EngineControlError(
                    f"{target_engine} is already running outside the front; stop it before switching", 409)
            job = self._new_job(group_id, target_engine, old)
            self._running_groups.add(group_id)
        t = threading.Thread(target=self._run_job_thread, args=(job["id"],),
                             name=f"engine-switch-{group_id}", daemon=True)
        t.start()
        return job

    def run_switch_sync(self, group_id: str, target_engine: str) -> dict:
        """Create and execute a switch in the caller's thread (tests and one-shot tooling)."""
        with self._lock:
            groups = self.load_groups()
            group = groups.get(group_id)
            if group is None:
                raise EngineControlError(f"unknown group: {group_id}", 404)
            if not any(m["engine_id"] == target_engine for m in group["members"]):
                raise EngineControlError(
                    f"engine {target_engine} is not a member of group {group_id}", 400)
            if group_id in self._running_groups:
                raise EngineControlError(f"a switch is already running for group {group_id}", 409)
            sock = self._front_paths(group_id)[1]
            try:
                front = self.front_client_factory(sock).request({"cmd": "status"})
            except Exception as e:
                raise EngineControlError(f"engine front is unavailable: {e}", 503)
            old = front.get("active_engine")
            target_rec = self.load_registry().get(target_engine)
            if (target_engine != old and target_rec
                    and self.unit_active_fn(target_rec["unit"]) is True):
                raise EngineControlError(
                    f"{target_engine} is already running outside the front; stop it before switching", 409)
            job = self._new_job(group_id, target_engine, old)
            self._running_groups.add(group_id)
        self._run_switch(job["id"])
        return self.get_job(job["id"]) or job

    def stop_group(self, group_id: str) -> dict:
        """Stop the active engine and leave the group intentionally stopped."""
        with self._lock:
            group = self.load_groups().get(group_id)
            if group is None:
                raise EngineControlError(f"unknown group: {group_id}", 404)
            if group_id in self._running_groups:
                raise EngineControlError(f"an engine action is already running for group {group_id}", 409)
            sock = self._front_paths(group_id)[1]
            try:
                front = self.front_client_factory(sock).request({"cmd": "status"})
            except Exception as e:
                raise EngineControlError(f"engine front is unavailable: {e}", 503)
            old = front.get("active_engine")
            if old is None or not any(m["engine_id"] == old for m in group["members"]):
                raise EngineControlError(f"group {group_id} has no active engine to stop", 409)
            job = self._new_job(group_id, None, old, kind="stop")
            self._running_groups.add(group_id)
        t = threading.Thread(target=self._run_job_thread, args=(job["id"],),
                             name=f"engine-stop-{group_id}", daemon=True)
        t.start()
        return job

    def run_stop_sync(self, group_id: str) -> dict:
        """Stop in the caller's thread (tests and one-shot tooling)."""
        with self._lock:
            group = self.load_groups().get(group_id)
            if group is None:
                raise EngineControlError(f"unknown group: {group_id}", 404)
            if group_id in self._running_groups:
                raise EngineControlError(f"an engine action is already running for group {group_id}", 409)
            sock = self._front_paths(group_id)[1]
            try:
                front = self.front_client_factory(sock).request({"cmd": "status"})
            except Exception as e:
                raise EngineControlError(f"engine front is unavailable: {e}", 503)
            old = front.get("active_engine")
            if old is None or not any(m["engine_id"] == old for m in group["members"]):
                raise EngineControlError(f"group {group_id} has no active engine to stop", 409)
            job = self._new_job(group_id, None, old, kind="stop")
            self._running_groups.add(group_id)
        self._run_stop(job["id"])
        return self.get_job(job["id"]) or job

    def _run_job_thread(self, job_id: str) -> None:
        try:
            job = self.get_job(job_id) or {}
            if job.get("kind") == "stop":
                self._run_stop(job_id)
            else:
                self._run_switch(job_id)
        except Exception as e:  # last-resort guard: never lose the lock
            self.log.exception("unhandled engine action error")
            job = self.get_job(job_id)
            if job:
                try:
                    _cfg, sock = self._front_paths(job["group"])
                    cmd = "fail" if job.get("kind") == "stop" else "abort"
                    message = {"cmd": cmd}
                    if cmd == "fail":
                        message["error"] = f"unhandled stop error: {e}"
                    self.front_client_factory(sock).request(message)
                except Exception:
                    pass
            try:
                self._finish_failed(job_id, f"unhandled engine action error: {e}")
            except Exception:
                pass

    def _finish_failed(self, job_id: str, error: str, phase: str = "failed",
                       rollback_error: Optional[str] = None) -> None:
        with self._lock:
            job = self._state["jobs"].get(job_id)
            if not job:
                return
            job["status"] = "failed"
            job["error"] = error
            job["rollback_error"] = rollback_error
            job["updated_at"] = time.time()
            job["phase"] = phase
            job.setdefault("events", []).append(
                {"phase": phase, "ts": job["updated_at"], "error": error})
            self._state["jobs"][job_id] = job
            grp = job.get("group")
            if grp:
                self._running_groups.discard(grp)
            self._persist_state()

    def _finish_ok(self, job_id: str) -> None:
        with self._lock:
            job = self._state["jobs"].get(job_id)
            if not job:
                return
            job["status"] = "succeeded"
            job["phase"] = "committed"
            job["error"] = None
            job["updated_at"] = time.time()
            job.setdefault("events", []).append(
                {"phase": "committed", "ts": job["updated_at"]})
            self._state["jobs"][job_id] = job
            self._running_groups.discard(job.get("group"))
            self._persist_state()

    def _finish_stopped(self, job_id: str) -> None:
        with self._lock:
            job = self._state["jobs"].get(job_id)
            if not job:
                return
            job["status"] = "succeeded"
            job["phase"] = "stopped"
            job["error"] = None
            job["updated_at"] = time.time()
            job.setdefault("events", []).append(
                {"phase": "stopped", "ts": job["updated_at"]})
            self._state["jobs"][job_id] = job
            self._running_groups.discard(job.get("group"))
            self._persist_state()

    def _job_for(self, job_id: str) -> dict:
        job = self.get_job(job_id)
        if job is None:
            raise EngineControlError(f"unknown switch job: {job_id}", 404)
        return job

    def _wait_inflight_zero(self, front, timeout: float) -> tuple[bool, int]:
        deadline = self.clock() + timeout
        last = 0
        while True:
            status = front.request({"cmd": "status"})
            last = int(status.get("inflight") or 0)
            if last == 0:
                return True, 0
            if self.clock() >= deadline:
                return False, last
            self.sleep(min(self.poll_interval_s, max(0.0, deadline - self.clock())))

    def _stop_and_wait(self, engine: dict, timeout: float) -> tuple[bool, Optional[str]]:
        if self.unit_active_fn(engine["unit"]) is False and not self.port_open_fn(engine["api_url"]):
            return True, None
        res = self.systemctl_runner("stop", engine["unit"], timeout)
        if not res.get("ok"):
            return False, str(res.get("error") or "systemctl stop failed")
        deadline = self.clock() + timeout
        while True:
            active = self.unit_active_fn(engine["unit"])
            port_open = self.port_open_fn(engine["api_url"])
            if active is False and not port_open:
                return True, None
            if self.clock() >= deadline:
                return False, "engine did not stop before the timeout"
            self.sleep(min(self.poll_interval_s, max(0.0, deadline - self.clock())))

    def _wait_gpu(self, gpu: int, needed_mib: int, timeout: float) -> tuple[bool, Optional[str]]:
        if needed_mib <= 0:
            return True, None
        deadline = self.clock() + timeout
        last = None
        while True:
            free = self.gpu_free_fn(gpu)
            last = free
            if free is not None and free >= needed_mib:
                return True, None
            if self.clock() >= deadline:
                return False, (f"not enough free VRAM on GPU {gpu}: "
                               f"{last if last is not None else 'unknown'} MiB < {needed_mib} MiB")
            self.sleep(min(self.poll_interval_s, max(0.0, deadline - self.clock())))

    def _auth_headers(self, engine: dict) -> dict[str, str]:
        path = engine.get("auth_file")
        if not path:
            return {}
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return {}
        if not value:
            return {}
        return {"Authorization": value if value.lower().startswith("bearer ") else f"Bearer {value}"}

    def _http_get(self, url: str, engine: dict, timeout: float = 3.0):
        try:
            return self.http_get(url, headers=self._auth_headers(engine), timeout=timeout)
        except TypeError:
            # injected test doubles often accept just (url, timeout=...)
            return self.http_get(url, timeout=timeout)

    def _wait_ready(self, engine: dict, required_models: list[str], timeout: float) -> tuple[bool, Optional[str]]:
        deadline = self.clock() + timeout
        base = engine["api_url"].rstrip("/")
        load_attempted: set[str] = set()
        last_error = None
        while True:
            try:
                h = self._http_get(f"{base}/health", engine)
                health_ok = bool(getattr(h, "ok", False)) or getattr(h, "status_code", 500) == 200
                models_resp = self._http_get(f"{base}/v1/models", engine)
                data = []
                if bool(getattr(models_resp, "ok", False)):
                    try:
                        payload = models_resp.json() or {}
                        data = payload.get("data") or []
                    except Exception:
                        data = []
                listed = {str(m.get("id")) for m in data if isinstance(m, dict) and m.get("id")}
                if engine["type"] == "vllm":
                    if health_ok and set(required_models).issubset(listed):
                        return True, None
                    last_error = "vLLM is not ready with the required model yet"
                else:
                    loaded = set()
                    for m in data:
                        if not isinstance(m, dict) or not m.get("id"):
                            continue
                        st = m.get("status")
                        if isinstance(st, dict):
                            st = st.get("value")
                        if str(st or "").lower() in ("loaded",) or (
                                not st and health_ok):
                            loaded.add(str(m["id"]))
                    missing = [m for m in required_models if m not in loaded]
                    if health_ok and not missing:
                        return True, None
                    if health_ok and missing:
                        for model in missing:
                            if model in load_attempted:
                                continue
                            load_attempted.add(model)
                            try:
                                r = self.http_post(
                                    f"{base}/v1/load", json={"model": model},
                                    headers=self._auth_headers(engine),
                                    timeout=min(30.0, max(1.0, timeout)))
                                if not bool(getattr(r, "ok", False)):
                                    last_error = f"Basalt refused to load {model}"
                            except Exception as e:
                                last_error = f"Basalt load request for {model} failed: {type(e).__name__}"
                            break
                    last_error = last_error or "Basalt model is still loading"
            except Exception as e:
                last_error = f"readiness probe failed: {type(e).__name__}"
            if self.clock() >= deadline:
                return False, last_error or "engine readiness timeout"
            self.sleep(min(self.poll_interval_s, max(0.0, deadline - self.clock())))

    def _run_switch(self, job_id: str) -> None:
        job = self._job_for(job_id)
        gid, target_id = job["group"], job["target_engine"]
        registry = self.load_registry()
        group = self.load_groups().get(gid)
        if group is None:
            self._finish_failed(job_id, f"group disappeared: {gid}")
            return
        target = registry[target_id]
        member = next(m for m in group["members"] if m["engine_id"] == target_id)
        _config_path, sock = self._front_paths(gid)
        front = self.front_client_factory(sock)
        try:
            status = front.request({"cmd": "status"})
        except Exception as e:
            self._finish_failed(job_id, f"front is unavailable: {e}")
            return
        old_id = status.get("active_engine")
        if old_id != job.get("from_engine"):
            self._finish_failed(job_id, "active engine changed before the switch started")
            return
        old = registry.get(old_id) if old_id else None
        old_member = next((m for m in group["members"] if m["engine_id"] == old_id), None)
        if old_id and old is None:
            self._finish_failed(job_id, f"active engine {old_id} is no longer registered")
            return

        try:
            front.request({"cmd": "begin_switch", "expected_active": old_id,
                           "switch_id": job_id})
        except Exception as e:
            try:
                front.request({"cmd": "abort"})
            except Exception:
                pass
            self._finish_failed(job_id, f"could not drain the active engine: {e}")
            return
        self._set_phase(job, "draining")
        drained, remaining = self._wait_inflight_zero(front, float(group["drain_timeout_s"]))
        if not drained:
            try:
                front.request({"cmd": "abort"})
            except Exception as e:
                self._finish_failed(job_id, f"drain timeout; front rollback failed: {e}")
                return
            self._finish_failed(
                job_id, f"active requests did not finish within the drain timeout ({remaining} left)",
                phase="drain_timeout")
            return

        stopped_old = False
        if old is not None:
            self._set_phase(job, "stopping_old", engine=old_id)
            ok, err = self._stop_and_wait(old, float(group["stop_timeout_s"]))
            if not ok:
                self._release_front(
                    front, old_id, job_id, f"stopping {old_id} failed: {err}",
                    old=old, old_member=old_member)
                return
            stopped_old = True

        gpu = group.get("gpu")
        needed = int(member.get("min_free_vram_mib") or 0)
        if gpu is not None and needed > 0:
            self._set_phase(job, "waiting_vram", gpu=gpu, need_mib=needed)
            ok, err = self._wait_gpu(int(gpu), needed, float(group["stop_timeout_s"]))
            if not ok:
                self._rollback(job, old, old_member, stopped_old, f"VRAM check failed: {err}")
                return

        self._set_phase(job, "starting_new", engine=target_id)
        started = self.systemctl_runner("start", target["unit"], 60.0)
        if not started.get("ok"):
            self._rollback(job, old, old_member, stopped_old,
                           f"starting {target_id} failed: {started.get('error') or 'systemctl start failed'}")
            return
        self._set_phase(job, "waiting_ready", engine=target_id)
        ready, err = self._wait_ready(target, list(member.get("required_models") or []),
                                     float(group["ready_timeout_s"]))
        if not ready:
            self._rollback(job, old, old_member, stopped_old,
                           f"{target_id} did not become ready: {err}")
            return
        try:
            front.request({"cmd": "activate", "engine": target_id})
        except Exception as e:
            self._rollback(job, old, old_member, stopped_old,
                           f"could not activate {target_id} in the front: {e}")
            return
        with self._lock:
            self._state.setdefault("last_committed", {})[gid] = target_id
            self._persist_state()
        self._finish_ok(job_id)

    def _run_stop(self, job_id: str) -> None:
        """Drain requests, stop the active engine and persist a deliberate stop."""
        job = self._job_for(job_id)
        gid = job["group"]
        registry = self.load_registry()
        group = self.load_groups().get(gid)
        if group is None:
            self._finish_failed(job_id, f"group disappeared: {gid}")
            return
        _config_path, sock = self._front_paths(gid)
        front = self.front_client_factory(sock)
        try:
            status = front.request({"cmd": "status"})
        except Exception as e:
            self._finish_failed(job_id, f"front is unavailable: {e}")
            return
        old_id = status.get("active_engine")
        if old_id != job.get("from_engine") or old_id is None:
            self._finish_failed(job_id, "active engine changed before the stop started")
            return
        old = registry.get(old_id)
        old_member = next((m for m in group["members"] if m["engine_id"] == old_id), None)
        if old is None or old_member is None:
            self._finish_failed(job_id, f"active engine {old_id} is no longer registered")
            return
        try:
            front.request({"cmd": "begin_switch", "expected_active": old_id,
                           "switch_id": job_id})
        except Exception as e:
            self._finish_failed(job_id, f"could not drain the active engine: {e}")
            return
        self._set_phase(job, "draining")
        drained, remaining = self._wait_inflight_zero(front, float(group["drain_timeout_s"]))
        if not drained:
            try:
                front.request({"cmd": "abort"})
            except Exception as e:
                self._finish_failed(job_id, f"drain timeout; front rollback failed: {e}")
                return
            self._finish_failed(
                job_id, f"active requests did not finish within the drain timeout ({remaining} left)",
                phase="drain_timeout")
            return
        self._set_phase(job, "stopping_old", engine=old_id)
        ok, err = self._stop_and_wait(old, float(group["stop_timeout_s"]))
        if not ok:
            self._release_front(front, old_id, job_id,
                                f"stopping {old_id} failed: {err}",
                                old=old, old_member=old_member)
            return
        try:
            front.request({"cmd": "stop"})
        except Exception as e:
            self._front_fail_best_effort(front, f"stopped {old_id}, but the front did not record it: {e}")
            self._finish_failed(job_id, f"{old_id} was stopped, but the front did not record the stop: {e}")
            return
        with self._lock:
            self._state.setdefault("last_committed", {}).pop(gid, None)
            self._persist_state()
        self._finish_stopped(job_id)

    def _front_fail_best_effort(self, front, error: str) -> None:
        try:
            front.request({"cmd": "fail", "error": error})
        except Exception:
            pass

    def _release_front(self, front, old_id: Optional[str], job_id: str, error: str,
                       old: Optional[dict] = None,
                       old_member: Optional[dict] = None) -> None:
        healthy = False
        if old is not None:
            healthy, _err = self._wait_ready(
                old, list((old_member or {}).get("required_models") or []), 2.0)
        try:
            if old_id is not None and healthy:
                front.request({"cmd": "abort"})
            else:
                front.request({"cmd": "fail", "error": error})
        except Exception as e:
            self._finish_failed(job_id, f"{error}; front rollback failed: {e}")
            return
        self._finish_failed(job_id, error)

    def _rollback(self, job: dict, old: Optional[dict], old_member: Optional[dict],
                  old_was_stopped: bool, reason: str) -> None:
        job_id = job["id"]
        old_id = old["id"] if old else None
        self._set_phase(job, "rolling_back", error=reason)
        _config_path, sock = self._front_paths(job["group"])
        front = self.front_client_factory(sock)
        target = self.load_registry().get(job["target_engine"])
        # If the target is the same engine being restarted it may be running.
        target_down = True
        if target is not None:
            try:
                self.systemctl_runner("stop", target["unit"], 60.0)
                target_down = self._wait_engine_down(target, 60.0)
            except Exception as e:
                target_down = False
                self.log.warning("rollback could not stop target %s: %s", target.get("id"), e)
        if not target_down:
            reason = f"{reason}; target {job['target_engine']} could not be stopped"
            try:
                front.request({"cmd": "fail", "error": reason})
            except Exception:
                pass
            self._finish_failed(job_id, reason, phase="rollback_failed",
                                rollback_error="target engine may still be running")
            return
        if old is None:
            try:
                front.request({"cmd": "fail", "error": reason})
            except Exception:
                pass
            self._finish_failed(job_id, reason, phase="failed")
            return
        if old_was_stopped:
            started = self.systemctl_runner("start", old["unit"], 60.0)
            if not started.get("ok"):
                self._finish_failed(
                    job_id, reason, phase="rollback_failed",
                    rollback_error=f"could not restart {old_id}: {started.get('error') or 'start failed'}")
                try:
                    front.request({"cmd": "fail", "error": reason})
                except Exception:
                    pass
                return
        ready, err = self._wait_ready(
            old, list((old_member or {}).get("required_models") or []),
            float((self.load_groups().get(job["group"]) or {}).get("ready_timeout_s") or 900.0))
        if not ready:
            try:
                front.request({"cmd": "fail", "error": reason})
            except Exception:
                pass
            self._finish_failed(
                job_id, reason, phase="rollback_failed",
                rollback_error=f"{old_id} did not recover: {err}")
            return
        try:
            front.request({"cmd": "activate", "engine": old_id})
        except Exception as e:
            try:
                front.request({"cmd": "fail", "error": reason})
            except Exception:
                pass
            self._finish_failed(
                job_id, reason, phase="rollback_failed",
                rollback_error=f"front could not restore {old_id}: {e}")
            return
        self._finish_failed(job_id, reason, phase="rolled_back")

    def _wait_engine_down(self, engine: dict, timeout: float) -> bool:
        deadline = self.clock() + timeout
        while True:
            active = self.unit_active_fn(engine["unit"])
            port_open = self.port_open_fn(engine["api_url"])
            if active is False and not port_open:
                return True
            if self.clock() >= deadline:
                return False
            self.sleep(min(self.poll_interval_s, max(0.0, deadline - self.clock())))

    def state_payload(self) -> dict:
        registry = self.load_registry()
        groups = self.load_groups()
        fronts = {}
        for gid in groups:
            sock = self._front_paths(gid)[1]
            try:
                fronts[gid] = self.front_client_factory(sock).request({"cmd": "status"})
            except Exception as e:
                fronts[gid] = {"ok": False, "state": "unavailable", "error": str(e)}
        with self._lock:
            state = json.loads(json.dumps(self._state))
            running_groups = sorted(self._running_groups)
        jobs = sorted(state.get("jobs", {}).values(),
                      key=lambda j: float(j.get("created_at") or 0), reverse=True)[:20]
        return {
            "ok": True,
            "registry": _sanitise_registry(registry),
            "groups": list(groups.values()),
            "fronts": fronts,
            "last_committed": state.get("last_committed", {}),
            "jobs": jobs,
            "running_groups": running_groups,
            "front_configs": {gid: self._front_paths(gid)[0] for gid in groups},
        }

    def restore_on_start(self) -> list[dict]:
        """Reconcile after an agent restart: restore only the last committed engine."""
        with self._lock:
            changed = False
            for job in self._state.get("jobs", {}).values():
                if job.get("status") == "running":
                    job["status"] = "failed"
                    job["phase"] = "interrupted"
                    job["error"] = "agent restarted during the switch"
                    job["updated_at"] = time.time()
                    changed = True
            if changed:
                self._persist_state()
        started = []
        try:
            registry = self.load_registry()
            groups = self.load_groups()
        except Exception as e:
            self.log.warning("engine restore skipped: %s", e)
            return started
        for gid, group in groups.items():
            last = self._state.get("last_committed", {}).get(gid)
            try:
                sock = self._front_paths(gid)[1]
                front_c = self.front_client_factory(sock)
                status = front_c.request({"cmd": "status"})
                member_ids = {m["engine_id"] for m in group["members"]}
                active_front = status.get("active_engine")
                was_stopped = status.get("phase") == "stopped"
                if (status.get("phase") == "serving" and active_front in member_ids):
                    engine = registry.get(active_front)
                    if engine and self.unit_active_fn(engine["unit"]) is True:
                        # A crash after front.activate() but before persisting the
                        # job is still a successful, ready engine. Adopt it.
                        if active_front != last:
                            with self._lock:
                                self._state.setdefault("last_committed", {})[gid] = active_front
                                self._persist_state()
                        continue
                target = last
                needs_restore = bool(target and target in member_ids)
                # An interrupted switch leaves the front draining. The old worker
                # is gone, so release the drain before deciding what can serve.
                if status.get("phase") == "draining":
                    front_c.request({"cmd": "abort"})
                # Stop any partially started member, including a target left
                # running before the previous agent died. start_switch's preflight
                # deliberately refuses an engine running outside the front.
                cleanup_ok = True
                cleanup_error = None
                for member in group["members"]:
                    rec = registry.get(member["engine_id"])
                    if rec and self.unit_active_fn(rec["unit"]) is True:
                        ok, err = self._stop_and_wait(rec, float(group["stop_timeout_s"]))
                        if not ok:
                            cleanup_ok = False
                            cleanup_error = f"restore could not stop {member['engine_id']}: {err}"
                            break
                if not cleanup_ok:
                    self._front_fail_best_effort(front_c, cleanup_error or "engine restore failed")
                    self.log.warning(cleanup_error)
                    continue
                if not needs_restore:
                    if was_stopped:
                        # A deliberate Stop must survive an agent/front restart.
                        continue
                    self._front_fail_best_effort(front_c, "no last committed engine to restore")
                    continue
                started.append(self.start_switch(gid, target))
            except Exception as e:
                self.log.warning("engine restore skipped for group %s: %s", gid, e)
        return started


def configure(ctx) -> None:
    global _ctx, _control
    _ctx = ctx
    cfg = ctx.config
    state_dir = str(getattr(cfg, "ENGINE_STATE_DIR", "") or
                    os.path.join(str(cfg.AGENT_INSTALL_DIR), "state", "engines"))
    groups_file = str(getattr(cfg, "ENGINE_GROUPS_FILE", "") or
                      os.path.join(state_dir, "groups.json"))
    _control = EngineControl(
        registry_path=str(getattr(cfg, "ENGINE_REGISTRY_FILE", "") or
                          "/etc/llm-systems-agent/engines.json"),
        groups_path=groups_file,
        state_path=os.path.join(state_dir, "state.json"),
        front_config_dir=state_dir,
    )


def _require_ctx():
    if _ctx is None:
        raise HTTPException(status_code=503, detail="engine groups are not configured")
    return _ctx


def set_context(ctx) -> None:
    configure(ctx)


def _require_control() -> EngineControl:
    if _control is None:
        raise HTTPException(status_code=503, detail="engine groups are not configured")
    return _control


def provider_is_grouped(provider: str) -> bool:
    control = _control
    if control is None:
        return False
    try:
        registry = control.load_registry()
        groups = control.load_groups()
    except Exception:
        return False
    grouped = {m["engine_id"] for g in groups.values() for m in g["members"]}
    return any(eid in grouped and rec.get("type") == provider
               for eid, rec in registry.items())


def provider_switch_running(provider: str) -> bool:
    control = _control
    if control is None:
        return False
    try:
        registry = control.load_registry()
        groups = control.load_groups()
        with control._lock:
            running = set(control._running_groups)
        for gid in running:
            group = groups.get(gid)
            if not group:
                continue
            if any((registry.get(m["engine_id"]) or {}).get("type") == provider
                   for m in group["members"]):
                return True
    except Exception:
        return False
    return False


def _err(e: Exception, default_status: int = 500) -> HTTPException:
    if isinstance(e, EngineControlError):
        return HTTPException(status_code=e.status, detail=str(e))
    return HTTPException(status_code=default_status, detail=str(e))


def engine_state_endpoint(authorization: Optional[str] = Header(default=None)) -> dict:
    _require_ctx().check_bearer(authorization)
    return _require_control().state_payload()


def engine_registry_schema_endpoint(authorization: Optional[str] = Header(default=None)) -> dict:
    _require_ctx().check_bearer(authorization)
    return _require_control().registry_schema()


def engine_registry_put_endpoint(engine_id: str, body: dict,
                                 authorization: Optional[str] = Header(default=None)) -> dict:
    _require_ctx().check_bearer(authorization)
    try:
        engine = _require_control().update_registry(engine_id, body or {})
        return {"ok": True, "engine": engine}
    except Exception as e:
        raise _err(e, 400)


def group_upsert_endpoint(group_id: str, body: dict,
                           authorization: Optional[str] = Header(default=None)) -> dict:
    _require_ctx().check_bearer(authorization)
    try:
        return {"ok": True, "group": _require_control().upsert_group(group_id, body or {})}
    except Exception as e:
        raise _err(e, 400)


def group_member_put_endpoint(group_id: str, engine_id: str, body: Optional[dict] = None,
                               authorization: Optional[str] = Header(default=None)) -> dict:
    _require_ctx().check_bearer(authorization)
    try:
        return {"ok": True, "group": _require_control().add_member(group_id, engine_id, body)}
    except Exception as e:
        raise _err(e, 400)


def group_member_delete_endpoint(group_id: str, engine_id: str,
                                  authorization: Optional[str] = Header(default=None)) -> dict:
    _require_ctx().check_bearer(authorization)
    try:
        return {"ok": True, "group": _require_control().remove_member(group_id, engine_id)}
    except Exception as e:
        raise _err(e, 400)


def group_switch_endpoint(group_id: str, body: dict,
                          authorization: Optional[str] = Header(default=None)) -> dict:
    _require_ctx().check_bearer(authorization)
    target = str((body or {}).get("target_engine") or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="target_engine required")
    try:
        job = _require_control().start_switch(group_id, target)
        return {"ok": True, "job": job}
    except Exception as e:
        raise _err(e, 400)


def group_job_endpoint(job_id: str,
                       authorization: Optional[str] = Header(default=None)) -> dict:
    _require_ctx().check_bearer(authorization)
    job = _require_control().get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="switch job not found")
    return {"ok": True, "job": job}


def group_stop_endpoint(group_id: str,
                        authorization: Optional[str] = Header(default=None)) -> dict:
    _require_ctx().check_bearer(authorization)
    try:
        job = _require_control().stop_group(group_id)
        return {"ok": True, "job": job}
    except Exception as e:
        raise _err(e, 400)


def restore_on_start() -> list[dict]:
    return _require_control().restore_on_start()


def initialize_front_configs() -> dict[str, str]:
    return _require_control().initialize_front_configs()


_ROUTES: tuple = (
    ("GET", "/engines/state", engine_state_endpoint),
    ("GET", "/engines/registry/schema", engine_registry_schema_endpoint),
    ("PUT", "/engines/registry/{engine_id}", engine_registry_put_endpoint),
    ("PUT", "/engines/groups/{group_id}", group_upsert_endpoint),
    ("PUT", "/engines/groups/{group_id}/members/{engine_id}", group_member_put_endpoint),
    ("DELETE", "/engines/groups/{group_id}/members/{engine_id}", group_member_delete_endpoint),
    ("POST", "/engines/groups/{group_id}/switch", group_switch_endpoint),
    ("POST", "/engines/groups/{group_id}/stop", group_stop_endpoint),
    ("GET", "/engines/jobs/{job_id}", group_job_endpoint),
)


def register_routes(app) -> None:
    for method, path, handler in _ROUTES:
        app.add_api_route(path, handler, methods=[method])
