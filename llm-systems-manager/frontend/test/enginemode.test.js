import { describe, test, expect } from 'vitest';
import { srcFile, runHarness } from './helpers/harness.js';

const overview = {
  ok: true,
  mode: 'multi_engine',
  explicit_mode: 'multi_engine',
  grouped_types: ['basalt', 'vllm'],
  groups: [{
    agent_id: 'a'.repeat(32), hostname: 'gpu-ai', group_id: 'main',
    public_listen: '0.0.0.0:8000', public_models: ['swift-qwen4'],
    gpu: 0, phase: 'serving', active_engine: 'basalt-main', inflight: 0,
    last_error: null, last_committed: 'basalt-main', running: false, job: null,
    engines: [
      { id: 'vllm-main', type: 'vllm', label: 'vLLM', models: ['swift-qwen4'],
        actual_models: ['swift-qwen4-35b-a3b-w4a16'], required_models: ['swift-qwen4'] },
      { id: 'basalt-main', type: 'basalt', label: 'Basalt', models: ['swift-qwen4'],
        actual_models: ['Qwen4-35B-A3B-NVFP4'], required_models: ['swift-qwen4'] },
    ],
  }],
};

function stubSource() {
  return `
    window.__fetchCalls = [];
    window.__overview = ${JSON.stringify(overview)};
    window._subTabState = { llm: 'vllm', dashboard: 'vllm' };
    window.switchSubTab = (parent, sub) => { window._subTabState[parent] = sub; };
    window.checkConfig = () => {
      document.getElementById('subTabBtnLlmVllm').style.display = '';
      document.getElementById('subTabBtnDashVllm').style.display = '';
    };
    window.showToast = () => {};
    window.fetch = (url, opts) => {
      window.__fetchCalls.push({ url, opts });
      if (url === '/api/engine-overview') {
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(window.__overview) });
      }
      if (url === '/api/runtime-mode') {
        const mode = JSON.parse(opts.body).mode;
        window.__overview = { ...window.__overview, mode, explicit_mode: mode };
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, mode }) });
      }
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
    };
  `;
}

const body = `
  <div id="runtimeModeSwitch">
    <button type="button" data-runtime-mode="multi_host" aria-pressed="false">Multi-host</button>
    <button type="button" data-runtime-mode="multi_engine" aria-pressed="false">Multi-engine</button>
  </div>
  <div id="engineStateBanner"><span id="engineStateText"></span></div>
  <button id="subTabBtnLlmEngines"></button>
  <button id="subTabBtnLlmVllm"></button>
  <button id="subTabBtnDashVllm"></button>
  <div id="vllmEngineManagedNote" hidden></div>
  <div id="ov-b-engine"></div>`;

describe('engine operating mode', () => {
  test('mode switch lives in Settings, not in the top toolbar', () => {
    const html = srcFile('index.html');
    const header = html.slice(html.indexOf('<header'), html.indexOf('</header>'));
    expect(header).not.toContain('runtimeModeSwitch');
    const modeSection = html.slice(html.indexOf('id="sdMode"'), html.indexOf('id="sdNoCards"'));
    expect(modeSection).toContain('id="runtimeModeSwitch"');
    expect(modeSection).toContain('Operating mode');
  });

  test('multi-engine overview focuses the active engine and its real model', async () => {
    const win = runHarness({
      sources: [stubSource(), srcFile('js/enginemode.js')],
      bodyHtml: body,
    });
    await new Promise(r => setTimeout(r, 30));
    expect(win.document.body.classList.contains('runtime-multi-engine')).toBe(true);
    expect(win.document.getElementById('engineStateText').textContent)
      .toContain('Basalt · Qwen4-35B-A3B-NVFP4');
    const panel = win.document.getElementById('ov-b-engine').textContent;
    expect(panel).toContain('Qwen4-35B-A3B-NVFP4');
    expect(panel).toContain('swift-qwen4-35b-a3b-w4a16');
    expect(panel).toContain('swift-qwen4');
    expect(win.document.getElementById('subTabBtnLlmVllm').style.display).toBe('none');
    expect(win._subTabState.llm).toBe('engines');
    expect(win.document.getElementById('subTabBtnLlmEngines').style.display).toBe('');
    expect(win.document.getElementById('vllmEngineManagedNote').hidden).toBe(false);
  });

  test('the mode switch posts multi-host and remembers the preference', async () => {
    const win = runHarness({
      sources: [stubSource(), srcFile('js/enginemode.js')],
      bodyHtml: body,
    });
    await new Promise(r => setTimeout(r, 30));
    await win.EngineMode.setMode('multi_host');
    expect(win.document.body.classList.contains('runtime-multi-host')).toBe(true);
    expect(win.document.querySelector('[data-runtime-mode="multi_host"]').getAttribute('aria-pressed')).toBe('true');
    expect(win.document.querySelector('[data-runtime-mode="multi_engine"]').getAttribute('aria-pressed')).toBe('false');
    const post = win.__fetchCalls.find(c => c.url === '/api/runtime-mode' && c.opts && c.opts.method === 'POST');
    expect(JSON.parse(post.opts.body)).toEqual({ mode: 'multi_host' });
    expect(win.__overview.explicit_mode).toBe('multi_host');
  });
});
