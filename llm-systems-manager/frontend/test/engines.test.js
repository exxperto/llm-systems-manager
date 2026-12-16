import { describe, test, expect, beforeEach, vi } from 'vitest';
import { srcFile, evalGlobal } from './helpers/harness.js';

const src = srcFile('js/engines.js');
const state = {
  registry: [
    { id: 'vllm-main', type: 'vllm', label: 'vLLM', unit: 'vllm-main.service', api_url: 'http://127.0.0.1:8001' },
    { id: 'basalt-main', type: 'basalt', label: 'Basalt', unit: 'basalt-main.service', api_url: 'http://127.0.0.1:8080' },
  ],
  groups: [{
    id: 'main', public_listen: '0.0.0.0:8000', public_models: ['swift-qwen4'], gpu: 0,
    drain_timeout_s: 30,
    members: [
      { engine_id: 'vllm-main', required_models: ['swift-qwen4'], min_free_vram_mib: 0 },
      { engine_id: 'basalt-main', required_models: ['swift-qwen4'], min_free_vram_mib: 100 },
    ],
  }],
  fronts: { main: { phase: 'serving', active_engine: 'vllm-main', inflight: 0 } },
  jobs: [],
  running_groups: [],
};

const jsonResponse = (obj) => ({ ok: true, status: 200, text: async () => JSON.stringify(obj) });

describe('Engines UI', () => {
  let calls;
  beforeEach(() => {
    calls = [];
    document.body.innerHTML = `
      <select id="engineHostSel"></select>
      <div id="enginesStatus"></div>
      <div id="enginesRoot"></div>
      <div class="settings-overlay" id="engineRegisterOverlay"><div id="engineRegisterTitle"></div><div id="engineRegisterSum"></div><div id="engineRegisterBody"></div></div>`;
    const store = {};
    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      value: {
        clear() { for (const k of Object.keys(store)) delete store[k]; },
        getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
        setItem(k, v) { store[k] = String(v); },
      },
    });
    window._activeTab = 'llm';
    window._subTabState = { llm: 'engines' };
    window._themedConfirm = async () => true;
    window._me = { admin_access: true };
    window.fetch = vi.fn(async (url, opts) => {
      calls.push({ url, opts });
      if (url === '/api/agents/hosts') {
        return jsonResponse({ hosts: [{ agent_id: 'a', hostname: 'gpu-ai', online: true }] });
      }
      if (url === '/api/agents/a/engines') return jsonResponse(state);
      if (url.includes('/engines/registry/schema')) return jsonResponse({
        ok: true, types: ['vllm', 'basalt'],
        default_urls: { vllm: 'http://127.0.0.1:8001', basalt: 'http://127.0.0.1:8080' },
        units: [{ unit: 'vllm-main.service', registered_id: 'vllm-main' },
                { unit: 'vllm-alt.service', registered_id: null }],
      });
      if (url.includes('/engines/registry/')) return jsonResponse({ ok: true, engine: { id: 'vllm-alt' } });
      if (url.includes('/engine-groups/main/switch')) return jsonResponse({ ok: true, job: { id: 'j1' } });
      if (url.includes('/engine-groups/main/stop')) return jsonResponse({ ok: true, job: { id: 'j2' } });
      throw new Error('unexpected fetch ' + url);
    });
    evalGlobal(src);
  });

  test('renders registered engines and active/standby state', async () => {
    window.enginesEnter();
    for (let i = 0; i < 10 && !document.getElementById('enginesRoot').textContent.includes('Start'); i++) {
      await new Promise(r => setTimeout(r, 0));
    }
    const text = document.getElementById('enginesRoot').textContent;
    expect(text).toContain('vLLM');
    expect(text).toContain('Basalt');
    expect(text).toContain('Active');
    expect(text).toContain('▶ Start');
    expect(text).toContain('■ Stop');
    expect(text).toContain('↻ Restart');
    expect(text).not.toContain('front 0.0.0.0:8000 →');
    expect(text).toContain('swift-qwen4');
  });

  test('switch sends the agent API request for the chosen target', async () => {
    window.enginesEnter();
    for (let i = 0; i < 10 && !document.getElementById('enginesRoot').textContent.includes('Start'); i++) {
      await new Promise(r => setTimeout(r, 0));
    }
    await window.enginesSwitch('main', 'basalt-main');
    const switchCall = calls.find(c => c.url.includes('/engine-groups/main/switch'));
    expect(switchCall).toBeTruthy();
    expect(switchCall.url).toBe('/api/agents/a/engine-groups/main/switch');
    expect(switchCall.opts.method).toBe('POST');
    expect(JSON.parse(switchCall.opts.body)).toEqual({ target_engine: 'basalt-main' });
  });

  test('stop sends the stop request for the active group', async () => {
    window.enginesEnter();
    for (let i = 0; i < 10 && !document.getElementById('enginesRoot').textContent.includes('Start'); i++) {
      await new Promise(r => setTimeout(r, 0));
    }
    await window.enginesStop('main');
    const call = calls.find(c => c.url.includes('/engine-groups/main/stop'));
    expect(call).toBeTruthy();
    expect(call.url).toBe('/api/agents/a/engine-groups/main/stop');
    expect(call.opts.method).toBe('POST');
  });

  test('register modal posts a new engine and does not start it', async () => {
    window.enginesEnter();
    for (let i = 0; i < 10 && !document.getElementById('enginesRoot').textContent.includes('Start'); i++) {
      await new Promise(r => setTimeout(r, 0));
    }
    await window.enginesOpenRegister();
    expect(document.getElementById('engineRegisterOverlay').classList.contains('open')).toBe(true);
    document.getElementById('engRegUnit').value = 'vllm-alt.service';
    document.getElementById('engRegUnit').dispatchEvent(new Event('change'));
    document.getElementById('engRegType').value = 'vllm';
    document.getElementById('engRegId').value = 'vllm-alt';
    document.getElementById('engRegLabel').value = 'vLLM alt';
    document.getElementById('engRegUrl').value = 'http://127.0.0.1:8011';
    document.getElementById('engRegModels').value = 'swift-qwen4';
    document.getElementById('engRegActual').value = 'swift-qwen4-alt';
    document.getElementById('engRegMap').value = 'swift-qwen4-alt=swift-qwen4';
    document.getElementById('engRegSubmit').click();
    await new Promise(r => setTimeout(r, 20));
    const call = calls.find(c => c.url.includes('/engines/registry/vllm-alt'));
    expect(call).toBeTruthy();
    expect(call.opts.method).toBe('PUT');
    const body = JSON.parse(call.opts.body);
    expect(body.unit).toBe('vllm-alt.service');
    expect(body.actual_models).toEqual(['swift-qwen4-alt']);
    expect(body.model_map).toEqual({ 'swift-qwen4-alt': 'swift-qwen4' });
    expect(calls.some(c => /\/switch$/.test(c.url) || /\/start$/.test(c.url))).toBe(false);
  });
});
