// LLM Control -> Engines: mutually exclusive local engines behind one front.
(function () {
  const S = { hostId: '', data: null, hosts: null, timer: null,
    registerEdit: null, registerSchema: null };

  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, ch => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }
  function $(id) { return document.getElementById(id); }
  function setStatus(text, bad) {
    const el = $('enginesStatus');
    if (!el) return;
    el.textContent = text || '';
    el.style.color = bad ? 'var(--crit)' : '';
  }
  async function api(url, options) {
    const r = await fetch(url, options);
    const text = await r.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch (_) {}
    if (!r.ok) {
      const err = data.error || data.detail || ('HTTP ' + r.status);
      throw new Error(typeof err === 'string' ? err : JSON.stringify(err));
    }
    return data;
  }
  const jsonOptions = (method, body) => ({
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body == null ? undefined : JSON.stringify(body),
  });

  async function loadHosts() {
    try {
      const d = await api('/api/agents/hosts');
      S.hosts = d.hosts || [];
      const sel = $('engineHostSel');
      if (!sel) return;
      sel.innerHTML = S.hosts.map(h => (
        `<option value="${esc(h.agent_id)}">${esc(h.hostname || h.agent_id.slice(0, 8))}` +
        `${h.online ? '' : ' · offline'}</option>`)).join('');
      if (!S.hosts.length) {
        sel.innerHTML = '<option value="">No approved hosts</option>';
        $('enginesRoot').innerHTML = '<div class="sub">No approved agent reports a provider yet.</div>';
        return;
      }
      let saved = '';
      try { saved = window.localStorage.getItem('lsmEngineHost') || ''; } catch (_) {}
      const pick = S.hosts.some(h => h.agent_id === saved) ? saved : S.hosts[0].agent_id;
      sel.value = pick;
      await loadForHost(pick);
    } catch (e) {
      setStatus('Host list failed: ' + e.message, true);
    }
  }

  async function loadForHost(agentId) {
    S.hostId = agentId || '';
    if (!S.hostId) return;
    try { window.localStorage.setItem('lsmEngineHost', S.hostId); } catch (_) {}
    setStatus('Loading…');
    try {
      S.data = await api(`/api/agents/${encodeURIComponent(S.hostId)}/engines`);
      S.data.engineHostId = S.hostId;
      render();
      setStatus('');
    } catch (e) {
      S.data = null;
      const root = $('enginesRoot');
      if (root) root.innerHTML =
        `<div class="sub" style="color:var(--crit);">Engine API: ${esc(e.message)}</div>`;
      setStatus('', true);
    }
    schedule();
  }

  function schedule() {
    if (S.timer) clearTimeout(S.timer);
    S.timer = null;
    if (!S.data || (typeof _activeTab !== 'undefined' && (_activeTab !== 'llm' ||
        !_subTabState || _subTabState.llm !== 'engines'))) return;
    const pending = (S.data.running_groups || []).length > 0 ||
      Object.values(S.data.fronts || {}).some(f => f && f.phase === 'draining');
    if (pending) S.timer = setTimeout(() => loadForHost(S.hostId), 1500);
  }

  function groupForm() {
    return `
      <div class="sub" style="margin:12px 0 6px;">No engine group on this host yet. A group contains engines that must never run together (for example vLLM and Basalt on one GPU).</div>
      <div class="llm-toolbar" style="flex-wrap:wrap;gap:8px;">
        <input id="engNewId" type="text" value="main" placeholder="group id" aria-label="Group id" style="width:110px;padding:6px 8px;background:var(--bg-elev);color:var(--fg);border:1px solid var(--border);border-radius:4px;">
        <input id="engNewListen" type="text" value="0.0.0.0:8000" placeholder="listen host:port" aria-label="Public listen address" style="width:160px;padding:6px 8px;background:var(--bg-elev);color:var(--fg);border:1px solid var(--border);border-radius:4px;">
        <input id="engNewModels" type="text" value="swift-qwen4" placeholder="stable API aliases, comma-separated" aria-label="Stable API aliases" style="min-width:220px;padding:6px 8px;background:var(--bg-elev);color:var(--fg);border:1px solid var(--border);border-radius:4px;">
        <input id="engNewGpu" type="number" value="0" min="0" placeholder="GPU" aria-label="GPU index" style="width:80px;padding:6px 8px;background:var(--bg-elev);color:var(--fg);border:1px solid var(--border);border-radius:4px;">
        <button class="mcbtn mcbtn-primary mcbtn-sm" onclick="enginesCreateGroup()">Create group</button>
      </div>`;
  }

  function engineLabel(reg) {
    if (!reg) return '?';
    return reg.label || reg.id;
  }

  function actionSummary(job, byId) {
    const from = job.from_engine ? engineLabel(byId[job.from_engine]) : null;
    const target = engineLabel(byId[job.target_engine]);
    if (job.kind === 'stop') return 'stopped ' + (from || 'engine');
    if (!from) return 'started ' + target;
    return from + ' → ' + target;
  }

  function render() {
    const root = $('enginesRoot');
    const d = S.data;
    if (!root || !d) return;
    const registry = d.registry || [];
    const groups = d.groups || [];
    const isAdmin = !!(window._me && window._me.admin_access);
    const byId = Object.fromEntries(registry.map(r => [r.id, r]));
    const allMembers = new Set(groups.flatMap(g => (g.members || []).map(m => m.engine_id)));
    const free = registry.filter(r => !allMembers.has(r.id));
    let html = '';

    if (!registry.length && !groups.length) {
      html += `
        <div class="sub" style="max-width:920px;line-height:1.5;">
          No engines are registered on the agent host yet. Verify the systemd unit on the host, then use
          <b>Register engine</b> here (admin) to validate it and add a narrow allow-list entry. The manager never chooses
          an arbitrary unit or shell command; registration does not start the engine. Local root
          <code>engine_registry.py register</code> remains available for special cases such as an auth file.
        </div>`;
    }

    if (!groups.length) {
      if (registry.length) html += groupForm();
      root.innerHTML = html;
      return;
    }
    if (free.length) {
      // Select options are emitted per group below.
    }

    for (const g of groups) {
      const f = (d.fronts || {})[g.id] || {};
      const jobs = (d.jobs || []).filter(j => j.group === g.id);
      const running = (d.running_groups || []).includes(g.id) ||
        jobs.some(j => j.status === 'running');
      const active = f.active_engine || null;
      const phase = f.phase || 'unavailable';
      const phaseLabel = phase === 'serving' ? 'serving' :
        phase === 'draining' ? 'draining active requests' :
        phase === 'stopped' ? 'stopped' :
        phase === 'failed' ? 'failed' : 'front unavailable';
      const members = g.members || [];
      html += `
        <div class="llm-section" style="margin-top:14px;border:1px solid var(--border);border-radius:8px;padding:12px 14px;background:var(--bg-card);">
          <div style="display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;">
            <b>${esc(g.id)}</b>
            <span class="mc-pill ${phase === 'serving' ? 'p-active' : 'p-unloaded'}">${esc(phaseLabel)}</span>
            <span class="sub">front ${esc(g.public_listen)}</span>
            <span class="sub">GPU ${g.gpu == null ? 'any' : esc(g.gpu)} · drain ${esc(g.drain_timeout_s)}s</span>
            <span class="sub" style="margin-left:auto;">active: <b>${esc(active ? engineLabel(byId[active]) : 'none')}</b> · inflight ${esc(f.inflight == null ? '?' : f.inflight)}</span>
          </div>
          <div class="sub" style="margin-top:8px;">The client URL and stable alias stay the same; <code>/v1/models</code> reports the active engine's real model list. A switch drains existing requests, stops the old engine, checks freed VRAM, starts and warms the new one, and rolls back on failure.</div>
          ${f.last_error ? `<div class="sub" style="color:var(--crit);margin-top:6px;">Front error: ${esc(f.last_error)}</div>` : ''}
          <div class="model-cards mc-grid" style="margin-top:10px;">
            ${members.length ? members.map(m => {
              const r = byId[m.engine_id] || { id: m.engine_id, type: '?', unit: '?', api_url: '?' };
              const isActive = active === m.engine_id;
              const canRemove = !isActive && !running;
              return `
                <div class="mc-card" style="padding:12px;">
                  <div style="display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;">
                    <b>${esc(engineLabel(r))}</b>
                    <span class="mc-pill ${isActive && phase === 'serving' ? 'p-active' : 'p-unloaded'}">${isActive ? (phase === 'serving' ? 'Active' : 'Selected') : 'Standby'}</span>
                    <span class="sub">${esc(r.type)}</span>
                  </div>
                  <div class="sub" style="margin-top:5px;">${esc(r.unit)} · ${esc(r.api_url)}</div>
                  <div class="sub" style="margin-top:4px;">model: ${esc((r.actual_models || []).join(', ') || 'native model metadata not set')}</div>
                  <div class="sub" style="margin-top:4px;">API alias: ${esc((m.required_models || []).join(', '))} · min free VRAM ${esc(m.min_free_vram_mib || 0)} MiB</div>
                  <div class="llm-toolbar" style="margin-top:10px;gap:6px;flex-wrap:wrap;">
                    <button class="mcbtn ${isActive ? 'mcbtn-ghost' : 'mcbtn-primary'} mcbtn-sm"
                      onclick="enginesStart('${esc(g.id).replace(/'/g, '')}','${esc(m.engine_id).replace(/'/g, '')}')"
                      ${isActive || running ? 'disabled' : ''}
                      title="${isActive ? 'This engine is already active' : 'Stop the current engine if needed, then start and warm this one'}">▶ Start</button>
                    <button class="mcbtn mcbtn-ghost mcbtn-sm"
                      onclick="enginesStop('${esc(g.id).replace(/'/g, '')}')"
                      ${!isActive || running ? 'disabled' : ''}
                      title="${isActive ? 'Drain requests and stop this engine; the public endpoint will return 503' : 'Only the active engine can be stopped'}">■ Stop</button>
                    <button class="mcbtn mcbtn-ghost mcbtn-sm"
                      onclick="enginesRestart('${esc(g.id).replace(/'/g, '')}','${esc(m.engine_id).replace(/'/g, '')}')"
                      ${!isActive || running ? 'disabled' : ''}
                      title="${isActive ? 'Drain, stop, start and warm this engine again' : 'Only the active engine can be restarted'}">↻ Restart</button>
                    ${isAdmin ? `<button class="mcbtn mcbtn-ghost mcbtn-sm" onclick="enginesOpenRegister('${esc(m.engine_id).replace(/'/g, '')}')">Edit</button>` : ''}
                    ${canRemove ? `<button class="mcbtn mcbtn-ghost mcbtn-sm" onclick="enginesRemoveMember('${esc(g.id).replace(/'/g, '')}','${esc(m.engine_id).replace(/'/g, '')}')">Remove</button>` : ''}
                  </div>
                </div>`;
            }).join('') : '<div class="sub">No engines in this group. Add a registered engine below.</div>'}
          </div>
          <div class="llm-toolbar" style="margin-top:10px;gap:8px;flex-wrap:wrap;">
            ${free.length ? `
              <select id="engAddSel_${esc(g.id)}" class="select">
                ${free.map(r => `<option value="${esc(r.id)}">${esc(engineLabel(r))} · ${esc(r.type)}</option>`).join('')}
              </select>
              <input id="engAddVram_${esc(g.id)}" type="number" min="0" value="0" title="Minimum free VRAM (MiB)" aria-label="Minimum free VRAM" style="width:110px;padding:6px 8px;background:var(--bg-elev);color:var(--fg);border:1px solid var(--border);border-radius:4px;">
              <button class="mcbtn mcbtn-ghost mcbtn-sm" onclick="enginesAddMember('${esc(g.id).replace(/'/g, '')}')" ${running ? 'disabled' : ''}>Add registered engine</button>` :
              `<span class="sub">Every registered engine already belongs to a group. Register another engine locally to add it here.</span>`}
          </div>
          ${jobs.length ? `
            <div class="sub" style="margin-top:10px;">
              Last action: <b>${esc(jobs[0].status)}</b> · ${esc(jobs[0].phase)} · ${esc(actionSummary(jobs[0], byId))}
              ${jobs[0].error ? `<span style="color:var(--crit);"> · ${esc(jobs[0].error)}</span>` : ''}
              ${jobs[0].rollback_error ? `<span style="color:var(--crit);"> · rollback: ${esc(jobs[0].rollback_error)}</span>` : ''}
              <span class="sub">(${esc(jobs[0].id)})</span>
            </div>` : ''}
        </div>`;
    }
    root.innerHTML = html;
  }

  async function createGroup() {
    const id = ($('engNewId') || {}).value.trim();
    const listen = ($('engNewListen') || {}).value.trim();
    const models = (($('engNewModels') || {}).value || '').split(',').map(x => x.trim()).filter(Boolean);
    const gpuRaw = (($('engNewGpu') || {}).value || '').trim();
    if (!id || !listen || !models.length) { setStatus('group id, listen address and stable API aliases are required', true); return; }
    try {
      await api(`/api/agents/${encodeURIComponent(S.hostId)}/engine-groups/${encodeURIComponent(id)}`,
        jsonOptions('PUT', { public_listen: listen, public_models: models, gpu: gpuRaw === '' ? null : Number(gpuRaw) }));
      await loadForHost(S.hostId);
    } catch (e) { setStatus('Create group failed: ' + e.message, true); }
  }

  async function addMember(groupId) {
    const sel = $('engAddSel_' + groupId);
    const vramEl = $('engAddVram_' + groupId);
    if (!sel || !sel.value) return;
    const vram = Math.max(0, parseInt((vramEl && vramEl.value) || '0', 10) || 0);
    try {
      await api(`/api/agents/${encodeURIComponent(S.hostId)}/engine-groups/${encodeURIComponent(groupId)}/members/${encodeURIComponent(sel.value)}`,
        jsonOptions('PUT', { min_free_vram_mib: vram }));
      await loadForHost(S.hostId);
    } catch (e) { setStatus('Add engine failed: ' + e.message, true); }
  }

  async function removeMember(groupId, engineId) {
    const ok = (typeof _themedConfirm === 'function')
      ? await _themedConfirm({ title: 'Remove engine from group?',
          bodyHtml: 'The engine can no longer be switched through this endpoint. Its systemd unit is not changed.',
          confirmLabel: 'Remove', cancelLabel: 'Cancel' })
      : window.confirm('Remove engine from group?');
    if (!ok) return;
    try {
      await api(`/api/agents/${encodeURIComponent(S.hostId)}/engine-groups/${encodeURIComponent(groupId)}/members/${encodeURIComponent(engineId)}`,
        { method: 'DELETE' });
      await loadForHost(S.hostId);
    } catch (e) { setStatus('Remove engine failed: ' + e.message, true); }
  }

  async function switchEngine(groupId, target, intent) {
    const d = S.data || {};
    const byId = Object.fromEntries((d.registry || []).map(r => [r.id, r]));
    const front = (d.fronts || {})[groupId] || {};
    const mode = intent || 'switch';
    const isRestart = mode === 'restart';
    const isStart = mode === 'start';
    const hasOtherActive = !!front.active_engine && front.active_engine !== target;
    const title = isRestart ? 'Restart the active engine?' :
      isStart ? 'Start this engine?' : 'Switch the active engine?';
    const confirmLabel = isRestart ? 'Restart' : isStart ? 'Start' : 'Switch';
    const bodyHtml = isRestart
      ? `Requests already running are allowed to finish; new requests receive 503 until the engine is ready. ` +
        `The active engine is drained, stopped, started again and warmed. Clients keep the same URL and stable alias, while /v1/models shows the real model list.`
      : isStart
        ? `Requests already running are allowed to finish; new requests receive 503 while the target starts. ` +
          (hasOtherActive ? `The current active engine is drained and stopped first. ` : '') +
          `Starting ${esc(engineLabel(byId[target]))} brings it up behind the stable endpoint; clients keep the same URL and alias, while /v1/models shows the real model list.`
        : `Requests already running are allowed to finish; new requests receive 503 until the engine is ready. ` +
          `On one GPU this includes stopping the current engine and loading ${esc(engineLabel(byId[target]))}; clients keep the same URL and stable alias, while /v1/models will show the real model list of the new engine.`;
    const yes = (typeof _themedConfirm === 'function')
      ? await _themedConfirm({
          title, bodyHtml, confirmLabel, cancelLabel: 'Cancel',
        })
      : window.confirm(confirmLabel + ' the engine? Existing requests drain; new requests get 503 while the engine starts.');
    if (!yes) return;
    setStatus(isRestart ? 'Restarting engine…' : isStart ? 'Starting engine…' : 'Starting switch…');
    try {
      await api(`/api/agents/${encodeURIComponent(S.hostId)}/engine-groups/${encodeURIComponent(groupId)}/switch`,
        jsonOptions('POST', { target_engine: target }));
      await loadForHost(S.hostId);
    } catch (e) { setStatus((isRestart ? 'Restart' : isStart ? 'Start' : 'Switch') + ' refused: ' + e.message, true); }
  }

  async function stopEngine(groupId) {
    const d = S.data || {};
    const byId = Object.fromEntries((d.registry || []).map(r => [r.id, r]));
    const front = (d.fronts || {})[groupId] || {};
    const label = engineLabel(byId[front.active_engine]);
    if (!front.active_engine) { setStatus('There is no active engine to stop', true); return; }
    const yes = (typeof _themedConfirm === 'function')
      ? await _themedConfirm({
          title: 'Stop the active engine?',
          bodyHtml: `Requests already running are allowed to finish. New requests receive 503 once ${esc(label)} is stopped. ` +
            `No other engine will be started automatically; use Start to bring one up again.`,
          confirmLabel: 'Stop', cancelLabel: 'Cancel',
        })
      : window.confirm(`Stop ${label}? Existing requests drain; new requests get 503; no fallback starts automatically.`);
    if (!yes) return;
    setStatus('Stopping engine…');
    try {
      await api(`/api/agents/${encodeURIComponent(S.hostId)}/engine-groups/${encodeURIComponent(groupId)}/stop`,
        jsonOptions('POST', {}));
      await loadForHost(S.hostId);
    } catch (e) { setStatus('Stop refused: ' + e.message, true); }
  }

  function _csv(s) {
    return String(s || '').split(',').map(x => x.trim()).filter(Boolean);
  }

  function _mapFromText(s) {
    const out = {};
    String(s || '').split(',').forEach(part => {
      const i = part.indexOf('=');
      if (i < 0) return;
      const native = part.slice(0, i).trim(), alias = part.slice(i + 1).trim();
      if (native && alias) out[native] = alias;
    });
    return out;
  }

  function renderRegisterForm() {
    const body = $('engineRegisterBody');
    if (!body) return;
    const schema = S.registerSchema || {};
    const existing = S.registerEdit
      ? ((S.data && S.data.registry) || []).find(r => r.id === S.registerEdit) || null
      : null;
    const types = schema.types || ['vllm', 'basalt'];
    const defaults = schema.default_urls || {};
    const r = existing || {
      id: '', type: types[0], unit: '', api_url: defaults[types[0]] || '',
      label: '', gpu: null, models: [], actual_models: [], model_map: {},
    };
    const units = (schema.units || []).slice();
    if (r.unit && !units.some(u => u.unit === r.unit)) units.unshift({ unit: r.unit, registered_id: r.id });
    const unitOpts = units.map(u => {
      const used = u.registered_id && u.registered_id !== r.id ? ' (in use)' : '';
      return `<option value="${esc(u.unit)}">${esc(u.unit)}${u.registered_id ? ' · registered as ' + esc(u.registered_id) : ''}${used}</option>`;
    }).join('');
    const typeOpts = types.map(t => `<option value="${esc(t)}"${t === r.type ? ' selected' : ''}>${t === 'vllm' ? 'vLLM' : t === 'basalt' ? 'Basalt' : esc(t)}</option>`).join('');
    const mapText = Object.entries(r.model_map || {}).map(([k, v]) => k + '=' + v).join(', ');
    $('engineRegisterTitle').textContent = existing ? 'Edit registered engine' : 'Register engine';
    $('engineRegisterSum').textContent = existing ? existing.id : (S.hostId ? 'New engine on this host' : '');
    body.innerHTML = `<div class="eng-reg">
      <div class="eng-reg-field"><label for="engRegUnit">Systemd unit</label>
        <input id="engRegUnit" list="engRegUnits" value="${esc(r.unit || '')}" placeholder="vllm-alt.service">
        <datalist id="engRegUnits">${unitOpts}</datalist>
        <div class="eng-reg-help">Choose an installed systemd service or type its exact name. The unit is not started.</div></div>
      <div class="eng-reg-grid">
        <div class="eng-reg-field"><label for="engRegType">Engine type</label><select id="engRegType" class="select">${typeOpts}</select></div>
        <div class="eng-reg-field"><label for="engRegId">Engine ID</label><input id="engRegId" value="${esc(r.id)}" ${existing ? 'disabled' : ''} placeholder="vllm-alt"></div>
      </div>
      <div class="eng-reg-grid">
        <div class="eng-reg-field"><label for="engRegLabel">Label</label><input id="engRegLabel" value="${esc(r.label || '')}" placeholder="vLLM alternate"></div>
        <div class="eng-reg-field"><label for="engRegGpu">GPU index</label><input id="engRegGpu" type="number" min="0" value="${r.gpu == null ? '' : esc(r.gpu)}" placeholder="optional"></div>
      </div>
      <div class="eng-reg-field"><label for="engRegUrl">Loopback API URL</label><input id="engRegUrl" value="${esc(r.api_url || '')}" placeholder="${esc(defaults.vllm || 'http://127.0.0.1:8001')}"></div>
      <div class="eng-reg-field"><label for="engRegModels">Stable API alias(es)</label><input id="engRegModels" value="${esc((r.models || []).join(', '))}" placeholder="swift-qwen4"><div class="eng-reg-help">Clients keep using these ids. Comma-separated.</div></div>
      <div class="eng-reg-field"><label for="engRegActual">Actual model ID(s)</label><input id="engRegActual" value="${esc((r.actual_models || []).join(', '))}" placeholder="Qwen4-35B-A3B-NVFP4"><div class="eng-reg-help">What /v1/models reports as the real connected model. Comma-separated.</div></div>
      <div class="eng-reg-field"><label for="engRegMap">Model mapping</label><input id="engRegMap" value="${esc(mapText)}" placeholder="Qwen4-35B-A3B-NVFP4=swift-qwen4"><div class="eng-reg-help">native-id=served-alias, comma-separated. Leave empty to map each actual model to the first alias.</div></div>
      <div id="engRegError" class="eng-reg-error"></div>
      <div class="llm-toolbar" style="margin-top:12px;"><button type="button" class="mcbtn mcbtn-primary mcbtn-sm" id="engRegSubmit">${existing ? 'Save registration' : 'Register engine'}</button><button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" onclick="enginesCloseRegister()">Cancel</button></div>
    </div>`;
    const unit = $('engRegUnit'), type = $('engRegType'), id = $('engRegId'), url = $('engRegUrl');
    const syncId = () => {
      if (S.registerEdit || !id || id.value.trim()) return;
      if (unit && unit.value) id.value = unit.value.replace(/\.service$/, '');
    };
    if (unit) unit.addEventListener('change', () => { syncId(); });
    if (type) type.addEventListener('change', () => {
      if (!S.registerEdit && url && defaults[type.value]) url.value = defaults[type.value];
      if (!S.registerEdit && !id.value.trim()) syncId();
    });
    const submit = $('engRegSubmit');
    if (submit) submit.addEventListener('click', submitRegister);
  }

  async function openRegister(engineId) {
    if (window._me && window._me.admin_access === false) {
      setStatus('Admin role is required to register engines', true); return;
    }
    if (!S.hostId) { setStatus('Select a host first', true); return; }
    S.registerEdit = engineId || null;
    try {
      S.registerSchema = await api(`/api/agents/${encodeURIComponent(S.hostId)}/engines/registry/schema`);
      renderRegisterForm();
      const overlay = $('engineRegisterOverlay');
      if (overlay) overlay.classList.add('open');
    } catch (e) {
      setStatus('Registry schema failed: ' + e.message, true);
    }
  }

  function closeRegister() {
    const overlay = $('engineRegisterOverlay');
    if (overlay) overlay.classList.remove('open');
    S.registerEdit = null;
  }

  async function submitRegister() {
    const body = $('engineRegisterBody');
    const err = $('engRegError');
    if (!body || !err) return;
    err.textContent = '';
    const type = ($('engRegType') || {}).value || '';
    const id = (($('engRegId') || {}).value || '').trim();
    const unit = ($('engRegUnit') || {}).value || '';
    const label = (($('engRegLabel') || {}).value || '').trim();
    const url = (($('engRegUrl') || {}).value || '').trim();
    const gpuRaw = (($('engRegGpu') || {}).value || '').trim();
    const models = _csv(($('engRegModels') || {}).value);
    const actual = _csv(($('engRegActual') || {}).value);
    let mapping = _mapFromText(($('engRegMap') || {}).value);
    if (!Object.keys(mapping).length && actual.length && models.length) {
      mapping = Object.fromEntries(actual.map(m => [m, models[0]]));
    }
    const bad = message => { err.textContent = message; return false; };
    if (!id || !unit || !type || !url) return bad('Unit, engine ID, type and URL are required.');
    if (!models.length) return bad('At least one stable API alias is required.');
    if (!actual.length) return bad('At least one actual model ID is required.');
    if (actual.some(m => !mapping[m])) return bad('Each actual model needs a model mapping. Use native=served-alias.');
    if (Object.values(mapping).some(a => !models.includes(a))) return bad('Model mapping targets must be stable aliases.');
    const btn = $('engRegSubmit'); if (btn) btn.disabled = true;
    try {
      await api(`/api/agents/${encodeURIComponent(S.hostId)}/engines/registry/${encodeURIComponent(id)}`,
        jsonOptions('PUT', { id, type, unit, url, label, gpu: gpuRaw === '' ? null : Number(gpuRaw),
          models, actual_models: actual, model_map: mapping }));
      closeRegister();
      await loadForHost(S.hostId);
      if (typeof showToast === 'function') showToast('Engine registry', `${id} registered. It was not started; add it to a group to use it.`, 'info');
    } catch (e) {
      err.textContent = e.message;
    } finally { if (btn) btn.disabled = false; }
  }

  window.enginesEnter = function () {
    if (!S.hosts) loadHosts();
    else if (S.hostId && S.data) schedule();
  };
  window.enginesRefresh = function () { if (S.hostId) loadForHost(S.hostId); };
  window.enginesLoadForHost = loadForHost;
  window.enginesCreateGroup = createGroup;
  window.enginesAddMember = addMember;
  window.enginesRemoveMember = removeMember;
  window.enginesSwitch = switchEngine;
  window.enginesStart = (groupId, target) => switchEngine(groupId, target, 'start');
  window.enginesRestart = (groupId, target) => switchEngine(groupId, target, 'restart');
  window.enginesStop = stopEngine;
  window.enginesOpenRegister = openRegister;
  window.enginesCloseRegister = closeRegister;
})();
