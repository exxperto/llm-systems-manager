// LLM Control -> Engines: mutually exclusive local engines behind one front.
(function () {
  const S = { hostId: '', data: null, hosts: null, timer: null };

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
    const byId = Object.fromEntries(registry.map(r => [r.id, r]));
    const allMembers = new Set(groups.flatMap(g => (g.members || []).map(m => m.engine_id)));
    const free = registry.filter(r => !allMembers.has(r.id));
    let html = '';

    if (!registry.length && !groups.length) {
      html += `
        <div class="sub" style="max-width:920px;line-height:1.5;">
          No engines are registered on the agent host yet. Registration is a local root operation; it validates the existing
          systemd unit and writes a narrow allow-list. The manager never chooses an arbitrary unit or shell command.
          On the host, create/verify <code>vllm-main.service</code> and <code>basalt-main.service</code>, then run the local
          <code>engine_registry.py register</code> command for each one. Start/stop is controlled only through this group after that.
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
})();
