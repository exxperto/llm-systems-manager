import { describe, test, expect } from 'vitest';
import { srcFile, runHarness } from './helpers/harness.js';

const overview = {
  ok: true,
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
    window.fetch = (url, opts) => {
      window.__fetchCalls.push({ url, opts });
      if (url === '/api/engine-overview') {
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(window.__overview) });
      }
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
    };
  `;
}

const body = `
  <div id="engineStateBanner"><span id="engineStateText"></span></div>
  <button id="subTabBtnLlmEngines"></button>
  <button id="subTabBtnLlmVllm"></button>
  <button id="subTabBtnDashVllm"></button>
  <div id="ov-b-engine"></div>`;

describe('engine-centric UI', () => {
  test('there is no operating-mode switch left in the shell', () => {
    const html = srcFile('index.html');
    const header = html.slice(html.indexOf('<header'), html.indexOf('</header>'));
    expect(header).not.toContain('runtimeModeSwitch');
    expect(html).not.toContain('id="sdMode"');
    expect(html).not.toContain('Multi-host');
    expect(html).not.toContain('Operating mode');
  });

  test('overview focuses the active engine and hides retired provider tabs', async () => {
    const win = runHarness({
      sources: [stubSource(), srcFile('js/enginemode.js')],
      bodyHtml: body,
    });
    await new Promise(r => setTimeout(r, 30));
    expect(win.document.getElementById('engineStateText').textContent)
      .toContain('Basalt · Qwen4-35B-A3B-NVFP4');
    const panel = win.document.getElementById('ov-b-engine').textContent;
    expect(panel).toContain('Qwen4-35B-A3B-NVFP4');
    expect(panel).toContain('swift-qwen4-35b-a3b-w4a16');
    expect(panel).toContain('swift-qwen4');
    expect(win.document.getElementById('subTabBtnLlmVllm').style.display).toBe('none');
    expect(win._subTabState.llm).toBe('engines');
    expect(win.document.getElementById('subTabBtnLlmEngines').style.display).toBe('');
    expect(win.__fetchCalls.some(c => c.url === '/api/runtime-mode')).toBe(false);
    expect(win.EngineMode.setMode).toBeUndefined();
  });
});
