#!/usr/bin/env python3
"""Root-only engine registration for the agent's narrow systemd allow-list.

Run on the inference host, not through the manager:

  sudo python3 /opt/llm-systems-agent/engine_registry.py register \
       --id basalt-main --type basalt --unit basalt.service \
       --url http://127.0.0.1:8080 --models swift-qwen4

The web UI cannot write /etc or expand this allow-list. Registration validates
an existing unit and is the only place a new unit enters the allow-list.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_REGISTRY = "/etc/llm-systems-agent/engines.json"
DEFAULT_SUDOERS = "/etc/sudoers.d/llm-systems-agent-engines"
WEB_HELPER = "/usr/local/libexec/llm-engine-register.py"
WEB_AGENT_USER = "llmsys"
WEB_INPUT_MAX = 65536
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_UNIT_RE = re.compile(r"^[A-Za-z0-9_.@-]+\.service$")
_USER_RE = re.compile(r"^[a-z_][a-z0-9_.-]*$")
_LOCAL = {"127.0.0.1", "localhost", "::1"}


def validate_record(rec: dict) -> dict:
    eid = str(rec.get("id") or "")
    if not _ID_RE.match(eid):
        raise ValueError(f"invalid engine id: {eid!r}")
    etype = str(rec.get("type") or "")
    if etype not in ("vllm", "basalt"):
        raise ValueError("type must be vllm or basalt")
    unit = str(rec.get("unit") or "")
    if not _UNIT_RE.match(unit):
        raise ValueError(f"invalid systemd unit: {unit!r}")
    url = str(rec.get("url") or rec.get("api_url") or "").rstrip("/")
    p = urlparse(url)
    if p.scheme not in ("http", "https") or p.hostname not in _LOCAL:
        raise ValueError("engine URL must be http(s) on a loopback address")
    out = {"id": eid, "type": etype, "unit": unit, "api_url": url,
           "label": str(rec.get("label") or eid)}
    models = rec.get("models")
    if models is not None:
        if not isinstance(models, list) or not all(isinstance(x, str) and x for x in models):
            raise ValueError("models must be a list of non-empty strings")
        out["models"] = list(dict.fromkeys(models))
    actual_models = rec.get("actual_models")
    if actual_models is not None:
        if not isinstance(actual_models, list) or not all(
                isinstance(x, str) and x.strip() for x in actual_models):
            raise ValueError("actual_models must be a list of non-empty strings")
        out["actual_models"] = list(dict.fromkeys(x.strip() for x in actual_models))
    model_map = rec.get("model_map")
    if model_map is not None:
        if not isinstance(model_map, dict) or not all(
                isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
                for k, v in model_map.items()):
            raise ValueError("model_map must map native model ids to served model ids")
        out["model_map"] = {k.strip(): v.strip() for k, v in model_map.items()}
    auth_file = rec.get("auth_file")
    if auth_file:
        out["auth_file"] = str(auth_file)
    if rec.get("gpu") is not None:
        out["gpu"] = int(rec["gpu"])
    return out


def read_registry(path: str) -> list[dict]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    rows = raw.get("engines") if isinstance(raw, dict) else raw
    if isinstance(rows, dict):
        rows = [{"id": k, **(v if isinstance(v, dict) else {})} for k, v in rows.items()]
    if not isinstance(rows, list):
        raise ValueError("registry is malformed")
    return [validate_record(r) for r in rows]


def render_sudoers(agent_user: str, engines: list[dict]) -> str:
    if not _USER_RE.match(agent_user):
        raise ValueError(f"invalid agent user: {agent_user!r}")
    lines = [
        "# Managed by llm-systems-agent engine_registry.py. Do not edit.",
        "# Only the exact start/stop/restart commands for registered units.",
        "# is-active/status/journalctl are read-only and require no sudo.",
        "",
    ]
    for rec in sorted(engines, key=lambda r: r["id"]):
        unit = rec["unit"]
        for action in ("start", "stop", "restart"):
            lines.append(
                f"{agent_user} ALL=(root) NOPASSWD: /usr/bin/systemctl {action} {unit}")
    lines.append("")
    return "\n".join(lines)


def _read_optional(path: str) -> "bytes | None":
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        return None


def _replace_file(path: str, temp: Path) -> None:
    # Windows cannot replace a read-only target; Linux has no such restriction.
    if Path(path).exists():
        os.chmod(path, 0o600)
    os.replace(temp, path)


def _restore_file(path: str, old: "bytes | None", mode: int) -> None:
    p = Path(path)
    if old is None:
        p.unlink(missing_ok=True)
        return
    temp = Path(str(p) + ".rollback")
    temp.write_bytes(old)
    os.chmod(temp, mode)
    _replace_file(path, temp)


def _commit_registry_and_sudoers(registry_path: str, sudoers_path: str,
                                 rows: list[dict], agent_user: str) -> None:
    """Stage and validate both files before replacing either, with rollback."""
    Path(registry_path).parent.mkdir(parents=True, exist_ok=True)
    Path(sudoers_path).parent.mkdir(parents=True, exist_ok=True)
    rtmp = Path(str(registry_path) + ".tmp")
    stmp = Path(str(sudoers_path) + ".tmp")
    try:
        rtmp.write_text(json.dumps({"engines": rows}, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
        os.chmod(rtmp, 0o644)
        stmp.write_text(render_sudoers(agent_user, rows), encoding="utf-8")
        os.chmod(stmp, 0o440)
        visudo = shutil.which("visudo")
        if visudo:
            checked = subprocess.run([visudo, "-cf", str(stmp)],
                                     capture_output=True, text=True, timeout=10)
            if checked.returncode != 0:
                raise ValueError(
                    f"sudoers validation failed: {(checked.stderr or checked.stdout).strip()}")
        old_registry = _read_optional(registry_path)
        old_sudoers = _read_optional(sudoers_path)
        try:
            _replace_file(sudoers_path, stmp)
            _replace_file(registry_path, rtmp)
        except Exception:
            try:
                _restore_file(sudoers_path, old_sudoers, 0o440)
                _restore_file(registry_path, old_registry, 0o644)
            except OSError:
                pass
            raise
    finally:
        rtmp.unlink(missing_ok=True)
        stmp.unlink(missing_ok=True)


def write_registry(registry_path: str, sudoers_path: str, agent_user: str,
                   rec: dict) -> dict:
    rows = read_registry(registry_path)
    norm = validate_record(rec)
    for other in rows:
        if other["id"] == norm["id"]:
            continue
        if other["unit"] == norm["unit"]:
            raise ValueError(f"unit {norm['unit']} is already registered as {other['id']}")
        if other["api_url"] == norm["api_url"]:
            raise ValueError(f"URL {norm['api_url']} is already registered as {other['id']}")
    rows = [r for r in rows if r["id"] != norm["id"]]
    rows.append(norm)
    rows.sort(key=lambda r: r["id"])
    _commit_registry_and_sudoers(registry_path, sudoers_path, rows, agent_user)
    return norm


def validate_web_record(rec: dict) -> dict:
    """Registration from the browser: no auth-file, and a routable model map."""
    if not isinstance(rec, dict):
        raise ValueError("registration body must be an object")
    allowed = {"id", "type", "unit", "url", "label", "models",
               "actual_models", "model_map", "gpu"}
    unknown = sorted(set(rec) - allowed)
    if unknown:
        raise ValueError("unsupported registration field(s): " + ", ".join(unknown))
    if not rec.get("models"):
        raise ValueError("at least one stable public model alias is required")
    if not rec.get("actual_models"):
        raise ValueError("at least one actual model id is required")
    if not rec.get("model_map"):
        raise ValueError("model_map is required for actual model ids")
    norm = validate_record(rec)
    stem = norm["unit"][:-len(".service")]
    etype = norm["type"]
    if not (stem == etype or stem.startswith(etype + "-")
            or stem.startswith(etype + "_") or stem.startswith(etype + "@")):
        raise ValueError(
            f"unit must be named {etype}-*.service (or {etype}.service) for engine type {etype}")
    models = set(norm.get("models") or [])
    actual = set(norm.get("actual_models") or [])
    mapping = norm.get("model_map") or {}
    if set(mapping) - actual:
        raise ValueError("model_map keys must be listed in actual_models")
    if set(mapping.values()) - models:
        raise ValueError("model_map targets must be listed in models")
    missing = sorted(actual - set(mapping))
    if missing:
        raise ValueError("each actual model needs a model_map entry: " + ", ".join(missing))
    if norm.get("gpu") is not None and norm["gpu"] < 0:
        raise ValueError("gpu must be a non-negative integer")
    return norm


def _helper_agent_user() -> str:
    """The invoking sudo user (set by sudo), never a caller-supplied field."""
    user = os.environ.get("SUDO_USER") or WEB_AGENT_USER
    if not _USER_RE.match(user) or user == "root":
        raise ValueError("could not determine the agent user for engine sudoers")
    return user


def _check_web_unit(unit: str) -> None:
    """The registered unit must exist and must not be writable by the agent."""
    try:
        r = subprocess.run(
            ["systemctl", "show", "-p", "FragmentPath", "--value", unit],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise ValueError(f"could not inspect systemd unit {unit}: {e}")
    path = (r.stdout or "").strip()
    if r.returncode != 0 or not path:
        raise ValueError(f"systemd unit is not installed: {unit}")
    try:
        p = Path(path).resolve()
        st = p.stat()
    except OSError as e:
        raise ValueError(f"systemd unit file is unavailable: {e}")
    if st.st_uid != 0 or (st.st_mode & 0o022):
        raise ValueError(
            f"systemd unit file {p} must be root-owned and not group/world-writable")


def register_web_record(payload: dict, *, registry_path: str = DEFAULT_REGISTRY,
                        sudoers_path: str = DEFAULT_SUDOERS,
                        agent_user: str = WEB_AGENT_USER) -> dict:
    norm = validate_web_record(payload)
    _check_unit(norm["unit"])
    _check_web_unit(norm["unit"])
    return write_registry(registry_path, sudoers_path, agent_user, norm)


def remove_engine(registry_path: str, sudoers_path: str, agent_user: str,
                  engine_id: str) -> bool:
    rows = read_registry(registry_path)
    kept = [r for r in rows if r["id"] != engine_id]
    if len(kept) == len(rows):
        return False
    _commit_registry_and_sudoers(registry_path, sudoers_path, kept, agent_user)
    return True


def _check_unit(unit: str) -> None:
    r = subprocess.run(["systemctl", "cat", "--no-pager", unit],
                       capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise ValueError(f"systemd unit is not installed: {unit}")


def _parse_models(raw: list[str] | None) -> list[str] | None:
    if raw is None:
        return None
    out: list[str] = []
    for item in raw:
        out.extend(x.strip() for x in item.split(",") if x.strip())
    return out


def _parse_model_map(raw: list[str] | None) -> dict[str, str] | None:
    if raw is None:
        return None
    out: dict[str, str] = {}
    for item in raw:
        for part in item.split(","):
            if not part.strip():
                continue
            if "=" not in part:
                raise ValueError(f"model-map entry must be native=served: {part!r}")
            native, served = (x.strip() for x in part.split("=", 1))
            if not native or not served:
                raise ValueError(f"model-map entry must be native=served: {part!r}")
            out[native] = served
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--registry", default=DEFAULT_REGISTRY)
    p.add_argument("--sudoers", default=DEFAULT_SUDOERS)
    p.add_argument("--agent-user", default=os.environ.get("LSM_AGENT_USER", "llmsys"))
    sub = p.add_subparsers(dest="cmd", required=True)

    reg = sub.add_parser("register", help="validate a unit and add/update its registry record")
    reg.add_argument("--id", required=True)
    reg.add_argument("--type", required=True, choices=("vllm", "basalt"))
    reg.add_argument("--unit", required=True)
    reg.add_argument("--url", required=True)
    reg.add_argument("--label", default="")
    reg.add_argument("--models", action="append", help="public model id(s), comma-separated")
    reg.add_argument("--actual-model", action="append", dest="actual_models",
                     help="actual/display model id(s), comma-separated")
    reg.add_argument("--model-map", action="append", dest="model_map",
                     help="native-id=served-model-id, repeatable or comma-separated")
    reg.add_argument("--auth-file", default="")
    reg.add_argument("--gpu", type=int, default=None)
    reg.add_argument("--skip-unit-check", action="store_true",
                     help="only for building an offline image")

    rm = sub.add_parser("remove", help="remove an engine and its sudoers entries")
    rm.add_argument("--id", required=True)
    sub.add_parser("register-stdin",
                   help="root helper: read one registration JSON object from stdin")
    args = p.parse_args(argv)

    if hasattr(os, "geteuid") and os.geteuid() != 0 and not args.registry.startswith("/tmp"):
        print("must run as root (only /tmp test registries are allowed unprivileged)",
              file=sys.stderr)
        return 2
    try:
        if args.cmd == "register-stdin":
            # Sudoers permits this exact subcommand only; never accept paths,
            # skip-unit-check or a caller-selected agent user over stdin.
            raw = sys.stdin.buffer.read(WEB_INPUT_MAX + 1)
            if len(raw) > WEB_INPUT_MAX:
                raise ValueError("registration body is too large")
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as e:
                raise ValueError(f"invalid registration JSON: {e}")
            rec = register_web_record(payload, agent_user=_helper_agent_user())
            print(json.dumps(rec, ensure_ascii=False))
        elif args.cmd == "register":
            if not args.skip_unit_check:
                _check_unit(args.unit)
            if args.auth_file and not Path(args.auth_file).is_file():
                raise ValueError(f"auth file does not exist: {args.auth_file}")
            rec = write_registry(args.registry, args.sudoers, args.agent_user, {
                "id": args.id, "type": args.type, "unit": args.unit, "url": args.url,
                "label": args.label or args.id, "models": _parse_models(args.models),
                "actual_models": _parse_models(args.actual_models),
                "model_map": _parse_model_map(args.model_map),
                "auth_file": args.auth_file, "gpu": args.gpu,
            })
            print(json.dumps(rec, ensure_ascii=False))
        elif args.cmd == "remove":
            if not remove_engine(args.registry, args.sudoers, args.agent_user, args.id):
                print(f"unknown engine: {args.id}", file=sys.stderr)
                return 1
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
