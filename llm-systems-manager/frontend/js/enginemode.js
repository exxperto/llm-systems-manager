// Operating-mode presentation: original multi-host fleet vs switchable engines on one host.
(function () {
  const M = {
    mode: 'multi_host', explicitMode: null, loaded: false, groups: [],
    groupedTypes: new Set(), busy: false, timer: null,
  };
  const $ = id => document.getElementById(id);
  const esc = v => String(v == null ? '' : v).replace(/[&<>"']/g, ch => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
  const has = (obj, key) => Object.prototype.hasOwnProperty.call(obj || {}, key);

  function setDisplay(el, on) { if (el) el.style.display = on ? '' : 'none'; }
  function isMultiEngine() { return M.mode === 'multi_engine'; }

  function applyShell() {
    document.body.classList.toggle('runtime-multi-engine', isMultiEngine());
    document.body.classList.toggle('runtime-multi-host', !isMultiEngine());
    document.querySelectorAll('#runtimeModeSwitch [data-runtime-mode]').forEach(btn => {
      btn.setAttribute('aria-pressed', btn.dataset.runtimeMode === M.mode ? 'true' : 'false');
    });
    const meta = $('sdModeMeta');
    if (meta) meta.textContent = isMultiEngine() ? 'multi-engine' : 'multi-host';
  }

  function applyVisibility() {
    if (!M.loaded) return;
    const hasGroups = M.groups.length > 0;
    setDisplay($('subTabBtnLlmEngines'), hasGroups);
    const groupedVllm = M.groupedTypes.has('vllm');
    const hideVllm = isMultiEngine() && groupedVllm;
    if (hideVllm) {
      setDisplay($('subTabBtnLlmVllm'), false);
      setDisplay($('subTabBtnDashVllm'), false);
    }
    const note = $('vllmEngineManagedNote');
    if (note) note.hidden = !groupedVllm;
    document.body.classList.toggle('has-vllm-group', groupedVllm);
    if (hideVllm && typeof _subTabState !== 'undefined') {
      if (_subTabState.llm === 'vllm' && typeof switchSubTab === 'function') {
        switchSubTab('llm', 'engines');
      }
      if (_subTabState.dashboard === 'vllm' && typeof switchSubTab === 'function') {
        switchSubTab('dashboard', 'all');
      }
    }
  }

  function activeEngine(g) {
    return (g.engines || []).find(e => e.id === g.active_engine) || null;
  }
  function targetEngine(g) {
    const id = g.job && g.job.target_engine;
    return id ? (g.engines || []).find(e => e.id === id) || { label: id } : null;
  }
  function primaryGroup() {
    return M.groups.find(g => g.job) ||
      M.groups.find(g => g.phase === 'serving' && g.active_engine) ||
      M.groups.find(g => g.active_engine) || M.groups[0] || null;
  }
  function frontBase(g) {
    const listen = String(g.public_listen || '');
    const at = listen.lastIndexOf(':');
    let host = at > 0 ? listen.slice(0, at) : '';
    const port = at > 0 ? listen.slice(at + 1) : '';
    if (!host || host === '0.0.0.0' || host === '::' || host === '[::]') {
      host = (window.location && window.location.hostname) || 'localhost';
    }
    if (host === '127.0.0.1' || host === 'localhost') {
      host = (window.location && window.location.hostname) || host;
    }
    return `http://${host}${port ? ':' + port : ''}/v1`;
  }
  function modelName(g) {
    const e = activeEngine(g);
    return (e && (e.actual_models || [])[0]) || (g.public_models || [])[0] || 'active';
  }

  function renderHeader() {
    const banner = $('engineStateBanner');
    const text = $('engineStateText');
    if (!banner || !text) return;
    const g = primaryGroup();
    let cls = 'state-unknown';
    let label = 'Engines · not configured';
    let title = 'No exclusive engine group is registered yet.';
    if (g) {
      if (g.job) {
        const target = targetEngine(g);
        cls = 'state-loading';
        if (g.job.kind === 'stop') {
          label = 'Engines · stopping';
          title = `Stopping the active engine on ${g.hostname} (${g.job.phase || g.job.status}).`;
        } else {
          label = `Switching → ${target ? target.label : g.job.target_engine}`;
          title = `Engine switch in progress on ${g.hostname} (${g.job.phase || g.job.status}).`;
        }
      } else if (g.phase === 'serving' && activeEngine(g)) {
        const e = activeEngine(g);
        cls = 'state-awake';
        label = `${e.label} · ${modelName(g)}`;
        title = `${g.hostname} / ${g.group_id}: ${e.label} is serving ${modelName(g)}.`;
      } else if (g.phase === 'draining') {
        cls = 'state-loading';
        label = 'Engines · draining requests';
        title = `${g.hostname} / ${g.group_id}: draining in-flight requests before switching.`;
      } else if (g.phase === 'failed') {
        label = 'Engines · attention needed';
        title = g.last_error || 'The engine group has no serving engine.';
      } else if (g.phase === 'stopped') {
        label = 'Engines · stopped';
        title = `${g.hostname} / ${g.group_id}: stopped by an operator; the public endpoint returns 503 until an engine is started.`;
      } else {
        label = 'Engines · standby';
        title = `${g.hostname} / ${g.group_id}: no active engine.`;
      }
    }
    banner.className = `state-banner ${cls}`;
    banner.title = title;
    text.textContent = label;
  }

  function engineMemberHtml(g, e) {
    const active = g.active_engine === e.id;
    const switching = !!(g.job && g.job.target_engine === e.id);
    let state = 'standby';
    if (switching) state = 'loading';
    else if (active && g.job && g.job.kind === 'stop') state = 'stopping';
    else if (active) state = g.phase === 'serving' ? 'active' : 'selected';
    const models = (e.actual_models || []).length
      ? e.actual_models.join(' · ')
      : (e.required_models || e.models || []).join(' · ');
    return `<div class="engine-member${active ? ' is-active' : ''}">
        <b>${esc(e.label)}</b>
        <span class="mc-pill ${state === 'active' ? 'p-active' : state === 'loading' ? 'p-unloaded' : 'p-unloaded'}">${esc(state)}</span>
        ${models ? `<small>${esc(models)}</small>` : '<small>no native model metadata</small>'}
      </div>`;
  }

  function groupHeroHtml(g) {
    const e = activeEngine(g);
    const activeLabel = e ? e.label : (g.active_engine || 'none');
    const activeModel = e ? modelName(g) : 'No active engine';
    const actual = e ? (e.actual_models || []) : [];
    let jobLine = '';
    if (g.job) {
      const target = targetEngine(g);
      jobLine = g.job.kind === 'stop'
        ? `<div class="engine-hero-status switching">stopping ${esc(activeLabel)}${g.inflight ? ` · waiting for ${esc(g.inflight)} request(s)` : ''}</div>`
        : `<div class="engine-hero-status switching">${esc(g.job.phase || 'switching')} → ${esc(target ? target.label : g.job.target_engine)}
          ${g.inflight ? ` · waiting for ${esc(g.inflight)} request(s)` : ''}</div>`;
    } else if (g.phase === 'failed') {
      jobLine = `<div class="engine-hero-status error">${esc(g.last_error || 'No engine is serving this group')}</div>`;
    } else if (g.phase === 'stopped') {
      jobLine = '<div class="engine-hero-status switching">Stopped by an operator · the public endpoint returns 503 until an engine is started</div>';
    } else if (g.phase === 'serving') {
      jobLine = `<div class="engine-hero-status">Stable endpoint is serving this engine${g.inflight ? ` · ${esc(g.inflight)} in flight` : ''}</div>`;
    } else {
      jobLine = `<div class="engine-hero-status switching">${esc(g.phase || 'unavailable')}</div>`;
    }
    const modelChips = actual.length
      ? actual.map(m => `<span class="engine-model-chip">${esc(m)}</span>`).join('')
      : (e ? '<span class="engine-model-chip alias">native model metadata not set</span>' : '');
    const aliasChips = e ? (g.public_models || []).map(a =>
      `<span class="engine-model-chip alias">${esc(a)} <small>stable alias</small></span>`).join('') : '';
    const members = (g.engines || []).map(en => engineMemberHtml(g, en)).join('');
    const live = g.live || {};
    const liveBits = [];
    if (typeof live.tokens_per_second === 'number') liveBits.push(`${live.tokens_per_second.toFixed(1)} tok/s`);
    if (typeof live.requests_running === 'number') liveBits.push(`${live.requests_running} running`);
    if (typeof live.kv_cache_usage_pct === 'number') liveBits.push(`KV ${live.kv_cache_usage_pct}%`);
    const liveLine = liveBits.length
      ? `<div class="engine-live"><span class="engine-live-dot"></span>${esc(liveBits.join(' · '))}</div>` : '';
    return `<div class="engine-hero">
      <div class="engine-hero-main">
        <div class="engine-hero-kicker">Active on ${esc(g.hostname)} · group ${esc(g.group_id)}</div>
        <div class="engine-hero-heading">
          <span class="engine-type-tag">${esc(e && e.type ? e.type : 'engine')}</span>
          <span class="engine-hero-title">${esc(activeModel)}</span>
        </div>
        <div class="engine-hero-sub">${e
          ? `Requests are answered by <b>${esc(activeLabel)}</b>. The stable alias remains accepted for clients that already use it.`
          : 'The stable endpoint is not serving. Start an engine from Engines to make this endpoint answer again.'}</div>
        <div class="engine-model-chips">${modelChips}${aliasChips}</div>
        ${liveLine}
        ${jobLine}
      </div>
      <div class="engine-hero-side">
        <div class="engine-kv-row"><span>Public endpoint</span><code>${esc(frontBase(g))}</code></div>
        <div class="engine-kv-row"><span>Engine set</span><div class="engine-members">${members}</div></div>
        <div class="engine-hero-actions">
          <button type="button" class="mcbtn mcbtn-ghost mcbtn-sm" onclick="openEnginesView()">Manage engines →</button>
        </div>
      </div>
    </div>`;
  }

  function renderPanel() {
    const host = $('ov-b-engine');
    if (!host) return;
    if (!M.loaded) {
      host.innerHTML = '<div class="engine-hero-empty">Checking engine groups…</div>';
      return;
    }
    if (!M.groups.length) {
      host.innerHTML = '<div class="engine-hero-empty">No switchable engine groups are registered on this host yet.</div>';
      return;
    }
    host.innerHTML = M.groups.map(groupHeroHtml).join('');
  }

  function enforceAllProviders() {
    if (!isMultiEngine()) return;
    if (window.ovState && window.ovState.prov && window.ovState.prov !== 'all'
        && typeof window.ovSetFilter === 'function') {
      window.ovSetFilter('all');
    }
  }

  function schedule() {
    if (M.timer) clearTimeout(M.timer);
    const pending = M.groups.some(g => g.job || g.phase === 'draining');
    const delay = document.hidden ? 30000 : (pending ? 2000 : 6000);
    M.timer = setTimeout(refresh, delay);
  }

  async function refresh() {
    if (M.busy) return;
    if (document.hidden) { schedule(); return; }
    try {
      const r = await fetch('/api/engine-overview', { headers: { Accept: 'application/json' } });
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const d = await r.json();
      if (!d || d.ok === false) throw new Error((d && d.error) || 'engine overview failed');
      M.groups = Array.isArray(d.groups) ? d.groups : [];
      M.groupedTypes = new Set(d.grouped_types || []);
      if (typeof d.mode === 'string') M.mode = d.mode;
      M.explicitMode = d.explicit_mode || null;
      M.loaded = true;
      applyShell();
      applyVisibility();
      renderHeader();
      renderPanel();
      setTimeout(enforceAllProviders, 250);
    } catch (e) {
      renderHeader();
    }
    schedule();
  }

  async function setMode(mode) {
    if (M.busy || (mode !== 'multi_host' && mode !== 'multi_engine')) return;
    M.busy = true;
    document.querySelectorAll('#runtimeModeSwitch [data-runtime-mode]').forEach(b => { b.disabled = true; });
    try {
      const r = await fetch('/api/runtime-mode', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
      M.mode = d.mode || mode;
      M.explicitMode = M.mode;
      applyShell();
      if (typeof checkConfig === 'function') checkConfig();
      if (typeof renderSettingsPanel === 'function'
          && document.getElementById('settingsOverlay')?.classList.contains('open')) {
        renderSettingsPanel();
      }
      applyVisibility();
      renderHeader();
      renderPanel();
      if (typeof showToast === 'function') {
        showToast('Operating mode',
          M.mode === 'multi_engine'
            ? 'Multi-engine: active engine and its real model list are now in focus.'
            : 'Multi-host: original multi-host view restored.',
          'info');
      }
      await refresh();
    } catch (e) {
      if (typeof showToast === 'function') showToast('Operating mode', e.message || 'Could not change mode', 'error');
    } finally {
      M.busy = false;
      document.querySelectorAll('#runtimeModeSwitch [data-runtime-mode]').forEach(b => { b.disabled = false; });
    }
  }

  function openEnginesView() {
    if (typeof switchTab === 'function') switchTab('llm');
    if (typeof switchSubTab === 'function') switchSubTab('llm', 'engines');
  }

  window.openEnginesView = openEnginesView;
  window.EngineMode = {
    refresh, applyVisibility, setMode,
    isMultiEngine,
    isProviderGrouped: type => M.groupedTypes.has(type),
    mode: () => M.mode,
    groups: () => M.groups.slice(),
  };

  function init() {
    if (window.__RUNTIME_MODE__ === 'multi_host' || window.__RUNTIME_MODE__ === 'multi_engine') {
      M.mode = window.__RUNTIME_MODE__;
    }
    applyShell();
    const sw = $('runtimeModeSwitch');
    if (sw) {
      sw.addEventListener('click', ev => {
        const btn = ev.target.closest('[data-runtime-mode]');
        if (btn) setMode(btn.dataset.runtimeMode);
      });
    }
    document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
    refresh();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
