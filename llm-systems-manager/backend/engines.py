"""Manager API for hosts with mutually exclusive engines.

The agent owns the registry, group config, switch job and front. The manager
only authenticates/authorizes the operator, forwards the call to that agent and
returns its response. Nothing about a switch is stored only in the manager.
"""

from __future__ import annotations

import time
from typing import Optional

from flask import Response, jsonify, request as flask_request

_GROUP_CACHE: dict[str, tuple[float, set[str]]] = {}
_GROUP_CACHE_TTL_S = 15.0


def grouped_types_from_state(state: dict) -> set[str]:
    """Provider types represented by at least one member of an engine group."""
    if not isinstance(state, dict):
        return set()
    types = {
        str(r.get("id")): str(r.get("type") or "")
        for r in (state.get("registry") or []) if isinstance(r, dict) and r.get("id")
    }
    out: set[str] = set()
    for group in state.get("groups") or []:
        if not isinstance(group, dict):
            continue
        for member in group.get("members") or []:
            if isinstance(member, dict):
                etype = types.get(str(member.get("engine_id") or ""))
                if etype:
                    out.add(etype)
    return out


def grouped_engine_types(agent: Optional[dict], now: "float | None" = None,
                         refresh: bool = True) -> set[str]:
    """Cached provider types on this agent whose engines are behind a local front.

    The generic LSM gateway must not advertise those engines' model ids: an
    exclusive group can expose the same id from two providers, and routing it
    by provider/TTL would bypass the switch coordinator. The local front is its
    public endpoint. Older agents (404) simply have no grouped providers.
    """
    if not isinstance(agent, dict):
        return set()
    aid = str(agent.get("agent_id") or "")
    if not aid:
        return set()
    stamp = time.time() if now is None else float(now)
    hit = _GROUP_CACHE.get(aid)
    if hit is not None and (stamp - hit[0]) < _GROUP_CACHE_TTL_S:
        return set(hit[1])
    previous = set(hit[1]) if hit is not None else set()
    if not refresh:
        return previous
    token = agent.get("token") or ""
    if not token:
        return previous
    types: set[str] = set()
    fresh = False
    try:
        import agent_registry  # type: ignore  # lazy: avoid early manager import cycles
        r, _tried, _err = agent_registry.agent_request(
            "GET", agent, "/engines/state",
            headers={"Authorization": f"Bearer {token}"}, timeout=2)
        if r is not None and r.status_code == 200:
            types = grouped_types_from_state(r.json() or {})
            fresh = True
    except Exception:
        fresh = False
    if not fresh:
        # A transient timeout must not turn a known grouped engine back into a
        # directly routable one for a TTL. Keep the last safe answer instead.
        types = previous
    _GROUP_CACHE[aid] = (stamp, types)
    return types


def _agent_engine_state(agent: dict) -> "dict | None":
    import agent_registry  # type: ignore
    token = agent.get("token") or ""
    if not token:
        return None
    r, _tried, _err = agent_registry.agent_request(
        "GET", agent, "/engines/state",
        headers={"Authorization": f"Bearer {token}"}, timeout=2)
    if r is None or r.status_code != 200:
        return None
    try:
        data = r.json() or {}
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def engine_overview_payload() -> dict:
    """Groups and active engines for the UI mode switch and active-engine card."""
    import agent_registry  # type: ignore
    try:
        agents = (agent_registry.load_agents() or {}).get("agents") or {}
    except Exception:
        agents = {}
    groups = []
    grouped_types: set[str] = set()
    for aid, agent in agents.items():
        if agent.get("status") != "approved":
            continue
        caps = agent.get("capabilities") or {}
        if not (caps.get("vllm") or caps.get("basalt")):
            continue
        state = _agent_engine_state(agent)
        if state is None:
            continue
        registry = {str(r.get("id")): r for r in (state.get("registry") or [])
                    if isinstance(r, dict) and r.get("id")}
        fronts = state.get("fronts") or {}
        jobs = state.get("jobs") or []
        for group in state.get("groups") or []:
            if not isinstance(group, dict):
                continue
            gid = str(group.get("id") or "")
            front = fronts.get(gid) or {}
            engines = []
            for member in group.get("members") or []:
                if not isinstance(member, dict):
                    continue
                eid = str(member.get("engine_id") or "")
                rec = registry.get(eid) or {}
                etype = str(rec.get("type") or "")
                if etype:
                    grouped_types.add(etype)
                engines.append({
                    "id": eid,
                    "type": etype,
                    "label": str(rec.get("label") or eid),
                    "models": list(rec.get("models") or []),
                    "actual_models": list(rec.get("actual_models") or []),
                    "model_map": dict(rec.get("model_map") or {}),
                    "required_models": list(member.get("required_models") or []),
                    "min_free_vram_mib": int(member.get("min_free_vram_mib") or 0),
                })
            running_job = next(
                (j for j in jobs if isinstance(j, dict) and j.get("group") == gid
                 and j.get("status") == "running"), None)
            active_rec = registry.get(str(front.get("active_engine") or "")) or {}
            live = {}
            try:
                import provider_state  # type: ignore
                wrap = provider_state.STORE.get(str(active_rec.get("type") or ""), aid) or {}
                block = ((wrap.get("sample") or {}).get(str(active_rec.get("type") or ""))
                         or {})
                live = {k: block.get(k) for k in (
                    "state", "model", "requests_running", "requests_waiting",
                    "tokens_per_second", "prompt_tokens_per_second", "kv_cache_usage_pct",
                ) if block.get(k) is not None}
            except Exception:
                live = {}
            groups.append({
                "agent_id": aid,
                "hostname": agent.get("hostname") or aid[:8],
                "group_id": gid,
                "public_listen": group.get("public_listen") or "",
                "public_models": list(group.get("public_models") or []),
                "gpu": group.get("gpu"),
                "phase": front.get("phase") or "unavailable",
                "active_engine": front.get("active_engine"),
                "inflight": int(front.get("inflight") or 0),
                "last_error": front.get("last_error"),
                "last_committed": (state.get("last_committed") or {}).get(gid),
                "running": gid in (state.get("running_groups") or []),
                "job": ({k: running_job.get(k) for k in
                         ("id", "kind", "status", "phase", "target_engine", "from_engine")}
                        if running_job else None),
                "live": live,
                "engines": engines,
            })
    return {
        "ok": True,
        "groups": groups,
        "grouped_types": sorted(grouped_types),
    }


def deployment_profile_payload() -> dict:
    """Read-only product profile used to hide multi-host/legacy surfaces."""
    import agent_registry  # type: ignore
    try:
        agents = (agent_registry.load_agents() or {}).get("agents") or {}
    except Exception:
        agents = {}
    approved = [a for a in agents.values()
                if isinstance(a, dict) and a.get("status") == "approved"]
    overview = engine_overview_payload()
    single_host = len(approved) <= 1
    has_groups = bool(overview.get("groups"))
    return {
        "ok": True,
        "single_host": single_host,
        "engine_groups": has_groups,
        "single_host_engine": bool(single_host and has_groups),
        # The generic gateway cannot route grouped engines; Autopilot needs
        # multiple eligible hosts/pools. Neither is offered in our profile.
        "gateway_available": False,
        "autopilot_available": False,
    }


def _agent(agent_id: str) -> Optional[dict]:
    try:
        import agent_registry  # type: ignore
        data = agent_registry.load_agents() or {}
    except Exception:
        return None
    return (data.get("agents") or {}).get(agent_id)


def _call(agent: dict, method: str, path: str, *, body=None, timeout: float = 30.0):
    import agent_registry  # type: ignore
    headers = {"Authorization": f"Bearer {agent.get('token') or ''}"}
    kwargs = {"headers": headers, "timeout": timeout}
    if body is not None:
        kwargs["json"] = body
    r, _tried, _err = agent_registry.agent_request(method, agent, path, **kwargs)
    if r is None:
        return jsonify({"ok": False, "error": "engine control agent is unavailable"}), 502
    ctype = (r.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype == "application/json":
        try:
            return jsonify(r.json()), r.status_code
        except ValueError:
            pass
    return Response(r.content, status=r.status_code,
                    content_type=r.headers.get("content-type") or "application/json")


def _find(agent_id: str):
    agent = _agent(agent_id)
    if agent is None:
        return None, (jsonify({"ok": False, "error": "unknown agent"}), 404)
    if agent.get("status") != "approved":
        return None, (jsonify({"ok": False, "error": "agent is not approved"}), 409)
    return agent, None


def _admin(ctx):
    deny = ctx.require_admin()
    return deny


def register_routes(app, ctx) -> None:
    def _guard(agent_id: str, path: str, method: str = "GET", body=None, timeout: float = 30.0):
        deny = _admin(ctx)
        if deny is not None:
            return deny
        agent, err = _find(agent_id)
        if err is not None:
            return err
        return _call(agent, method, path, body=body, timeout=timeout)

    @app.route("/api/agents/<agent_id>/engines", methods=["GET"])
    def agent_engines(agent_id):
        return _guard(agent_id, "/engines/state")

    @app.route("/api/agents/<agent_id>/engines/registry/schema", methods=["GET"])
    def agent_engine_registry_schema(agent_id):
        return _guard(agent_id, "/engines/registry/schema")

    @app.route("/api/agents/<agent_id>/engines/registry/<engine_id>", methods=["PUT"])
    def agent_engine_registry_put(agent_id, engine_id):
        body = flask_request.get_json(silent=True) or {}
        return _guard(agent_id, f"/engines/registry/{engine_id}", "PUT", body=body)

    @app.route("/api/agents/<agent_id>/engine-groups/<group_id>", methods=["PUT"])
    def agent_engine_group_put(agent_id, group_id):
        body = flask_request.get_json(silent=True) or {}
        return _guard(agent_id, f"/engines/groups/{group_id}", "PUT", body=body)

    @app.route("/api/agents/<agent_id>/engine-groups/<group_id>/members/<engine_id>",
               methods=["PUT", "DELETE"])
    def agent_engine_group_member(agent_id, group_id, engine_id):
        body = None
        if flask_request.method == "PUT":
            body = flask_request.get_json(silent=True) or {}
        return _guard(
            agent_id, f"/engines/groups/{group_id}/members/{engine_id}",
            flask_request.method, body=body)

    @app.route("/api/agents/<agent_id>/engine-groups/<group_id>/switch", methods=["POST"])
    def agent_engine_group_switch(agent_id, group_id):
        body = flask_request.get_json(silent=True) or {}
        target = str(body.get("target_engine") or "").strip()
        if not target:
            return jsonify({"ok": False, "error": "target_engine required"}), 400
        return _guard(
            agent_id, f"/engines/groups/{group_id}/switch", "POST",
            body={"target_engine": target})

    @app.route("/api/agents/<agent_id>/engine-groups/<group_id>/stop", methods=["POST"])
    def agent_engine_group_stop(agent_id, group_id):
        return _guard(
            agent_id, f"/engines/groups/{group_id}/stop", "POST", body={})

    @app.route("/api/agents/<agent_id>/engine-groups/<group_id>/switches/<job_id>",
               methods=["GET"])
    def agent_engine_group_switch_job(agent_id, group_id, job_id):
        deny = _admin(ctx)
        if deny is not None:
            return deny
        agent, err = _find(agent_id)
        if err is not None:
            return err
        response = _call(agent, "GET", f"/engines/jobs/{job_id}")
        if isinstance(response, tuple):
            payload, status = response
            if status == 200:
                data = payload.get_json(silent=True) or {}
                if (data.get("job") or {}).get("group") != group_id:
                    return jsonify({"ok": False, "error": "switch job belongs to another group"}), 404
            return response
        return response

    @app.route("/api/engine-overview", methods=["GET"])
    def engine_overview():
        return jsonify(engine_overview_payload())

    @app.route("/api/deployment-profile", methods=["GET"])
    def deployment_profile():
        return jsonify(deployment_profile_payload())
