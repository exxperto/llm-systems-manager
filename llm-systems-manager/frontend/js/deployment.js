// Read-only deployment profile: engine-only single-host surfaces hide features
// that need multiple hosts, a generic gateway or llama.cpp provider pages.
(function () {
  let P = window.__DEPLOYMENT_PROFILE__ || {};
  const $ = id => document.getElementById(id);
  const hide = (el, on) => { if (el) el.style.display = on ? 'none' : ''; };

  function activeEngineType() {
    const groups = (window.EngineMode && typeof EngineMode.groups === 'function')
      ? EngineMode.groups() : [];
    const g = groups.find(x => x.phase === 'serving' && x.active_engine) || groups[0];
    const e = g && (g.engines || []).find(x => x.id === g.active_engine);
    return e ? e.type : '';
  }

  function applyToolsProfile() {
    if (!P.single_host_engine) return;
    const type = activeEngineType();
    const launcher = $('toolsLauncher');
    if (launcher) {
      launcher.querySelectorAll('[data-tool="quality"]').forEach(el => { el.style.display = 'none'; });
      const at = launcher.querySelector('[data-tool="autotune"]');
      if (at) at.style.display = ['llama', 'lms', 'vllm'].includes(type) ? '' : 'none';
    }
  }

  function apply() {
    document.body.classList.toggle('single-host', !!P.single_host);
    document.body.classList.toggle('single-host-engine', !!P.single_host_engine);
    if (!P.single_host_engine) return;
    // Admin Gateway, pool/pins and Model Autopilot are not usable with an
    // exclusive engine group; the stable engine front is the only API.
    ['subTabBtnAdminRouting', 'admin-routing', 'subTabBtnDashAll', 'dash-all',
      'apHelpBtn'].forEach(id => hide($(id), true));
    if (typeof _activeTab !== 'undefined' && _activeTab === 'dashboard'
        && typeof _subTabState !== 'undefined' && _subTabState.dashboard === 'all'
        && typeof switchSubTab === 'function') {
      switchSubTab('dashboard', 'energy');
    }
    // Report Card is local-only for the registered model: no cross-host
    // comparison and no standard reference-preset replacement.
    ['rcCompare', 'rcCompareHost', 'rcSubmitWrap'].forEach(id => hide($(id), true));
    const mode = $('rcMode');
    if (mode) {
      const std = mode.querySelector('option[value="standard"]');
      if (std) std.hidden = true;
      if (mode.value === 'standard') {
        mode.value = 'custom';
        if (typeof rcOnModeChange === 'function') rcOnModeChange();
      }
    }
    // Benchmark autopilot ranking / multi-host sweep.
    const fleet = $('blFleetTgl');
    if (fleet && fleet.closest('.bl-grp')) fleet.closest('.bl-grp').style.display = 'none';
    ['blFleetNote', 'blFleetHint', 'blFleetCard'].forEach(id => hide($(id), true));
    applyToolsProfile();
  }

  window.DeploymentProfile = {
    profile: P,
    singleHost: () => !!P.single_host,
    singleHostEngine: () => !!P.single_host_engine,
    apply,
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', apply);
  else apply();
  setTimeout(apply, 800);
  fetch('/api/deployment-profile', { headers: { Accept: 'application/json' } })
    .then(r => (r.ok ? r.json() : null))
    .then(d => { if (d && d.ok) { P = d; if (window.DeploymentProfile) window.DeploymentProfile.profile = d; apply(); } })
    .catch(() => {});
  const launcher = $('toolsLauncher');
  if (launcher && window.MutationObserver) {
    new MutationObserver(applyToolsProfile).observe(launcher, { childList: true, subtree: true });
  }
})();
