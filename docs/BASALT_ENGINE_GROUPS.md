# Basalt and mutually exclusive engines on one host

This branch adds Basalt as a first-class engine and lets one agent manage a
group of engines that must never run at the same time. The main use case is a
single GPU: stop vLLM, start Basalt (or the reverse), while clients continue
using one stable OpenAI-compatible URL and model id.

The switch itself is not zero-downtime. On one GPU the model must be stopped,
VRAM released, and the other model loaded. The contract that stays unchanged
is the client endpoint, the model id, authorization and streaming API. New
requests receive `503` with `Retry-After` during the switch; requests already
in flight finish against the old engine.

## Components

| Component | Role |
| --- | --- |
| Agent provider `basalt` | Collects `/v1/models`, `/health` and Prometheus metrics; exposes Basalt model load/unload, logs, server status and OpenAI passthrough |
| `engine_groups.py` | Agent-side coordinator: group config, switch job, drain, stop/start, VRAM gate, readiness, rollback, persisted last good engine |
| `engine_registry.py` | Local root CLI that validates an existing systemd unit, registers it and writes an exact sudoers allow-list |
| `engine_front.py` | Unprivileged stable HTTP front. Proxy `/v1/*` byte-for-byte; never parses prompts or rewrites `model` |
| Manager `engines.py` + Engines tab | Admin API/UI, audit and status. The manager is not in the inference request path |

Three files define the local contract:

- `/etc/llm-systems-agent/engines.json` — **root-owned** registered engines.
  The manager cannot edit it. Each record is `{id, type, unit, api_url, label,
  models?, gpu?, auth_file?}`. `type` is `vllm` or `basalt`; `api_url` must be
  a loopback URL.
- `<agent dir>/state/engines/groups.json` — agent-owned groups. A group names
  `public_listen`, `public_models`, `gpu`, timeouts and its member engine ids.
  The manager edits membership through the agent's validated API.
- `<agent dir>/state/engines/state.json` — last successfully committed engine
  and recent switch jobs. It is written atomically.

`engine_front.py` gets a generated `front-<group>.json` and a private Unix
control socket in the same state directory. The front has no public control
endpoint. Its public listener is only the configured `public_listen`.

## 1. Prepare the engines on the host

Both engines must be normal systemd services. Do not enable either engine for
boot: the agent owns their lifecycle. Enabling both at boot would put them on
the same GPU before the group coordinator can choose one.

vLLM in a group should listen on loopback, for example `127.0.0.1:8001`, and
must serve the public model id:

```ini
# /etc/systemd/system/vllm-main.service (example; keep your model args)
[Service]
ExecStart=/path/to/vllm serve /path/to/model \
  --host 127.0.0.1 --port 8001 --served-model-name swift-qwen4
Restart=on-failure
```

Basalt should use a different loopback port, for example `127.0.0.1:8080`.
Its config must expose the same public id as its alias:

```json
{
  "models": [{ "model": "models/Qwen4-35B-A3B-NVFP4.basalt", "alias": "swift-qwen4", "gpu": 0 }],
  "server": { "port": 8080 }
}
```

Run the already-installed Basalt binary from a unit that reproduces the
working manual command (path and arguments depend on the installation):

```ini
# /etc/systemd/system/basalt-main.service (example)
[Service]
Type=simple
WorkingDirectory=/root/basalt
ExecStart=/root/basalt/<basalt-executable> <existing-server-arguments>
Restart=on-failure
```

Both units should bind only loopback. If the installed Basalt command already
reads `basalt_config.json`, keep that argument; systemd only replaces the
manual shell process so start/stop is controlled through one unit.

The public name in `--served-model-name` and Basalt's `alias` must match the
group's `public_models`. The front deliberately does not rewrite the `model`
field: there is no request-body buffering for a 1M-token chat request.

Run `systemctl daemon-reload` after editing a unit. Keep an existing direct
port exposed separately if direct access is still needed; do not expose the
internal engine ports as the stable endpoint.

Point the agent's provider settings at the same internal endpoints as the
registry: `BASALT_ENABLED: true`, `BASALT_API_URL` (for example
`http://127.0.0.1:8080`), `BASALT_SYSTEMD_UNIT: basalt-main.service`, and
`VLLM_API_URL` / `VLLM_SYSTEMD_UNIT` for vLLM. The registry is authoritative
for group control, while these settings feed the per-provider metrics views;
if they point at the public front port, vLLM or Basalt telemetry will probe
the wrong process.

## 2. Register engines (local root, once)

Run this on the inference host. Registration validates that the unit exists
and adds only its exact `start`, `stop` and `restart` commands to a narrow
sudoers file. It does not create a unit or install an engine.

```bash
sudo python3 /opt/llm-systems-agent/engine_registry.py register \
  --id vllm-main --type vllm --unit vllm-main.service \
  --url http://127.0.0.1:8001 --gpu 0 --models swift-qwen4 \
  --actual-model swift-qwen4-35b-a3b-w4a16 \
  --model-map swift-qwen4-35b-a3b-w4a16=swift-qwen4

sudo python3 /opt/llm-systems-agent/engine_registry.py register \
  --id basalt-main --type basalt --unit basalt-main.service \
  --url http://127.0.0.1:8080 --gpu 0 --models swift-qwen4 \
  --actual-model Qwen4-35B-A3B-NVFP4 \
  --model-map Qwen4-35B-A3B-NVFP4=swift-qwen4
```

`--models` is the engine's served API alias (the stable client contract).
`--actual-model` is what `/v1/models` should report as the real connected
model, and `--model-map native=served` makes that reported id routable: the
front translates it to the engine's served alias before forwarding. The
stable alias remains accepted without translation. If the fields are omitted,
the front falls back to the upstream's own `/v1/models` response.

If the engine requires a key on its loopback API, put the header value in a
file readable by the agent/front service user and pass `--auth-file`. For
example, the file contains `Bearer <token>`; the value is injected into the
front's generated 0600 config and is not returned by the manager API. Do not
add a raw token to `engines.json`.

After changing an engine's unit or URL, run `register` again with the same id.
After changing membership or a group's public port, regenerate/restart the
front as described below.

## 3. Create the group and start the front

The Engines tab is under **LLM Control → Engines**. It is an admin view. For a
host with no groups it offers a small **Create group** form. Example values:

- group id: `main`
- public listen: `0.0.0.0:8000` (use the address clients already use)
- public models: `swift-qwen4`
- GPU: `0`
- drain timeout: 30 s, stop timeout: 90 s, ready timeout: 900 s (defaults)

Creating the group generates `/opt/llm-systems-agent/state/engines/front-main.json`.
Add the registered engines there. The UI lets you add a registered engine and
set `min_free_vram_mib`; use a conservative value for the target model (for
example the observed non-KV VRAM footprint). The group API also accepts
`required_models` per member.

Install the front template as a systemd template unit, then start the group's
instance after its config exists:

```bash
sudo sed \
  -e 's|__USER__|llmsys|g' \
  -e 's|__PYTHON__|/usr/bin/python3|g' \
  -e 's|__AGENT_DIR__|/opt/llm-systems-agent|g' \
  -e 's|__STATE_DIR__|/opt/llm-systems-agent/state/engines|g' \
  /opt/llm-systems-agent/install/llm-engine-front@.service.tmpl \
  > /etc/systemd/system/llm-engine-front@.service
sudo systemctl daemon-reload
sudo systemctl enable --now llm-engine-front@main.service
```

The front must be able to read the generated JSON and state file
owned by the agent user. The front service should have the same `User=` as the
agent. A packaged agent binary can run the same front without Python:
`llm-systems-agent --engine-front --config /path/to/front-main.json`; use that
in the template's `ExecStart` for binary-only installs.
`curl http://127.0.0.1:8000/__engine_front/health` reports its local
phase and active engine. Before the first switch it is normally `failed` with
no active engine; the first switch can still start the target.

Do not enable engine units. On agent startup `restore_on_start()` starts only
the last successfully committed engine. If the previous switch was
interrupted, the front stays unavailable until that restore completes.

## 4. Switch from the UI

Select **Switch to this engine**. The manager only forwards the request to the
agent. The persisted job goes through:

1. `draining` — the front refuses new requests and reports in-flight count.
   Existing streams continue. If they do not finish within `drain_timeout_s`,
   the switch is aborted before stopping the old engine.
2. `stopping_old` — stop the old registered unit and wait for inactive unit,
   closed TCP port, and the configured free-VRAM threshold.
3. `waiting_vram` — if the group has a GPU and the target member declares
   `min_free_vram_mib`, wait for that much free memory. An unreadable GPU
   measurement times out; it is never assumed to be free.
4. `starting_new` — start the target unit.
5. `waiting_ready` — poll `/health` and `/v1/models`; for Basalt also call
   `/v1/load` when the required public model is not loaded yet. vLLM must list
   the required model after its health check passes.
6. `committed` — activate the target in the front and persist it as last good.

If start or readiness fails, the coordinator stops the target, restarts the
old engine, waits for it to be ready, and restores the front. A failure of
that rollback leaves the front in `failed` (503) instead of starting a third
engine or retrying in a loop. The job's `phase`, `error`, `rollback_error` and
event list are returned by the API and shown in the UI.

Direct `/vllm/server/start`, `/vllm/server/stop`, `/vllm/server/restart` and
the corresponding Basalt routes return `409` while that provider type is in a
group. Model-level Basalt load/unload and logs remain available, except that a
load/unload call is refused while a switch job for that group is running.
Restarting the active engine is a switch to that same engine (drain, stop,
start).

## 5. Stable endpoint, keys and model id

Clients keep the group's public URL and `public_models`. For the current
gpu-ai setup that means preserving `http://10.7.54.65:8000/v1` and
`swift-qwen4` while vLLM moves to a loopback port and Basalt's alias becomes
`swift-qwen4`.

The front forwards `/v1/*` with method, query string, headers, byte bodies and
SSE chunks. It removes hop-by-hop headers; it does not log bodies or keys.
Authorization modes:

- no `public_api_keys_sha256` and no upstream auth file: the client's
  `Authorization` header is passed through as before;
- `public_api_keys_sha256` on the group: the front requires a matching
  `Authorization: Bearer` token. Store only SHA-256 hex digests. It then does
  not forward that public token to the engine;
- an engine's registered `auth_file`: the front injects its value for requests
  to that upstream. This can be combined with the previous mode so vLLM and
  Basalt may use different internal tokens behind one client-visible key.

The group JSON is editable through the agent API (`PUT
/engines/groups/<group>`); the manager UI currently exposes membership and
timeouts, not API-key editing. The public key hashes and upstream auth files
are operational settings, so configure them from a trusted terminal.
For a token, the digest is `printf %s "$TOKEN" | sha256sum` (use the digest,
not the token, in `public_api_keys_sha256`).

The generic LSM OpenAI gateway (`/api/gateway/v1`) remains available for
ungrouped engines. Engines in a group are intentionally excluded from its
provider/model index: the group front is their public endpoint. Otherwise a
duplicate public model id would be resolved by provider order and a TTL, which
would bypass the drain/stop/start protocol.

### What `/v1/models` tells a client

When the active engine has `actual_models` and `model_map` registered, the
front builds the model list from the operator-declared actual model names
instead of returning only the stable alias. Each row carries:

- `id` — the active engine's real model identity, e.g. `Qwen4-35B-A3B-NVFP4`
  or `swift-qwen4-35b-a3b-w4a16`;
- `engine` (`id`, `type`, `label`), `engine_id`, `engine_type`,
  `engine_label`;
- `served_as` — the engine's native served alias;
- `aliases` — the stable public alias, e.g. `swift-qwen4`;
- the upstream row's status and any metadata it supplied (context, root, …).

The response also contains `active_engine` and `public_models` at the top
level. `/v1/models` therefore answers both questions: which engine is
connected now and which real models it serves. A request that uses the
reported actual id is translated to `served_as`; requests using the stable
alias continue to work unchanged. Every proxied response carries
`X-LLM-Engine` and `X-LLM-Engine-Type` headers so a client can confirm which
engine answered.

The translation only parses an inference body when it contains a mapped
actual-model string. Bodies using the stable alias are passed through
byte-for-byte.

## Start, Stop and Restart

In **LLM Control → Engines** every registered member has explicit controls:

- **Start** is offered on a standby engine. It runs the normal coordinated
  switch: drain requests, stop the currently active engine (if any), check
  VRAM, start and warm the target, then activate it. Start is disabled on the
  engine that is already active.
- **Stop** is offered on the active engine. It drains requests, stops that
  engine and leaves the group intentionally stopped: `/v1/models` and
  inference return 503 and no fallback is started. The stop is persisted in
  the front state and clears `last_committed`, so neither a front restart nor
  an agent restart auto-starts the engine again. **Start** on any standby
  engine brings the group back through the normal switch path.
- **Restart** is offered on the active engine. It drains, stops, starts and
  warms the same engine, then serves again. It is the same coordinator path as
  a restart of the active engine in a switch.

All three controls are disabled while another action is running. The group
header shows the front address, GPU, drain and active engine; the stable alias
is shown on each engine card rather than as an extra token in the status line.

## Registering an engine from the UI

An administrator can open **LLM Control → Engines → Register engine**. The form
reads the installed systemd services and the supported engine types from the
agent (read-only `GET /engines/registry/schema`), then sends the record through
`PUT /api/agents/<agent>/engines/registry/<engine_id>`.

Registration is deliberately not a generic root shell:

- the agent invokes a root-owned helper copy of `engine_registry.py`
  (`/usr/local/libexec/llm-engine-register.py register-stdin`) through one exact
  sudoers rule; the helper takes one bounded JSON object on stdin and always
  uses the fixed registry/sudoers paths and agent user;
- only installed root-owned `.service` units named `vllm-*.service` /
  `basalt-*.service` (or exactly `vllm.service` / `basalt.service`), types
  `vllm` and `basalt`, loopback URLs and valid model metadata are accepted;
  duplicate id/unit/URL conflicts and
  unsupported fields are rejected;
- the form requires stable API alias(es), actual model ID(s) and a native →
  served model mapping; the mapping can be left empty to derive
  `actual → first alias`;
- registration only updates the allow-list and metadata. It never starts or
  stops a unit and does not add the engine to a group. After saving, use
  **Add registered engine** to put it into a group;
- an engine already in a group cannot change its `type`, `unit` or `url` from
  the UI while grouped; metadata updates are revalidated against every group
  before writing;
- `auth_file` is not accepted by the web helper. Use the local root CLI for that
  special case.

The root-owned helper and exact sudoers rule are installed by the agent
installer; the agent-owned `/opt/llm-systems-agent/engine_registry.py` is not
given a sudo rule, so the unprivileged agent cannot gain arbitrary root access.
The helper derives the sudoers user from `SUDO_USER` (the actual agent user),
never from browser input.

## Engine-centric interface (the only operating mode)

The original multi-host provider view and its Multi-host / Multi-engine
switch have been removed. LSM now presents one engine-centric interface:

- the header shows the active engine and its native model instead of a
  `vLLM · down` provider pill;
- Overall replaces provider cards and provider filters with the active-engine
  card: group engines, native models, stable alias, live throughput/requests/KV
  and the public endpoint;
- legacy provider tabs are hidden from LLM Control and Dashboards; **Engines**
  is the inference-control surface and **Tools** is the measurement surface;
- there is no runtime-mode preference and no `/api/runtime-mode` endpoint.
  `GET /api/engine-overview` remains the signed-in read model for the active
  engine, groups, real model names and latest live sample.

## Tools and the provider registry

Tools no longer keeps its own provider list. `GET /api/tools/providers` is the
projection of the manager provider registry and lists, for each provider, the
Tools modules it can actually drive:

| Provider | Tools modules |
| --- | --- |
| llama.cpp | benchmark, autotune, reportcard, quality |
| LM Studio | benchmark, autotune, reportcard |
| vLLM | benchmark, autotune, reportcard |
| Basalt | benchmark (live), reportcard (any loaded model) |

Benchmark and Autotune target pickers read this registry and the active engine
from `/api/engine-overview`. The active engine is preferred; standby engines
remain visible so the operator knows they must be started/switched from
Engines first. Basalt's **Benchmark** is the live speed-bench path (there is
no offline llama-bench or flag autotuner for Basalt). **Report Card** supports
Basalt in *Any loaded model* mode; Basalt has no standard reference preset.
Autotune is intentionally absent for Basalt until a Basalt flag tuner exists.

## 6. API

Manager routes (admin session; same CSRF and audit path as the rest of LSM):

| Method and path | Purpose |
| --- | --- |
| `GET /api/agents/<agent_id>/engines` | Registry (no secrets), groups, front status, last jobs |
| `PUT /api/agents/<agent_id>/engine-groups/<group>` | Create/update group settings |
| `PUT /api/agents/<agent_id>/engine-groups/<group>/members/<engine_id>` | Add a registered engine; body `{min_free_vram_mib, required_models?}` |
| `DELETE /api/agents/<agent_id>/engine-groups/<group>/members/<engine_id>` | Remove an engine from a group |
| `POST /api/agents/<agent_id>/engine-groups/<group>/switch` | Body `{"target_engine":"basalt-main"}`; returns a job |
| `GET /api/agents/<agent_id>/engine-groups/<group>/switches/<job_id>` | Job phase/progress/error |

The manager is a thin authenticated proxy to the agent. The agent owns job
execution and survives a manager disconnect. A concurrent switch for the same
group gets `409`, an unknown target `400`, a missing front `503`. Existing
start/stop routes stay for ungrouped providers.

## 7. Verification and rollback on a real host

Before moving traffic, record the current vLLM unit, process arguments,
listening socket, API key hash (do not copy the raw key to logs), model id, a
non-streaming response and a streaming response. Back up the unit and Basalt
config. Confirm the group port is free after vLLM is moved to loopback.

One-time migration to the stable URL is a maintenance action because the
front has to claim the old vLLM port. Run vLLM on its internal loopback port,
start the front on the old public port, verify `/v1/models` and both request
types, then switch to Basalt and back. Check `nvidia-smi` during the gap: the
target must not start until the old engine's memory is gone. Use no real user
traffic for the first switch.

To roll back, stop and disable the front instance, restore the old vLLM unit
and its old bind address/port, set the old Basalt alias if required, then
remove the group from the agent config. Registered engine units can be removed
with `engine_registry.py remove --id ...`; this also removes their narrow
sudoers entries. The front's generated config and last-committed state are
plain files under the agent state directory.

## Limits

- v1 supports one engine of each type per host and one member of each type per
  group. The protocol uses `engine_id`, but provider telemetry in LSM is still
  keyed by provider type and agent. Supporting two vLLM instances on one host
  is a separate storage/routing change.
- One GPU means a real outage while the model is swapped. The front preserves
  the API, not availability. For zero-downtime, use a second GPU/host.
- Basalt full bench/autotune/quality parity, a generic front-side model alias
  layer and registering the group as a target of the main LSM gateway are
  follow-up work.
- The front is an HTTP reverse proxy, not a WebSocket proxy. OpenAI streaming
  uses HTTP SSE and is supported.
