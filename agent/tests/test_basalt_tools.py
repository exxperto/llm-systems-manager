"""Basalt live benchmark prep: provider registry wiring without a real server."""
from __future__ import annotations

import types

from _vllm_tools_load import _AGENT_ROOT, _file_module, load


def test_basalt_benchmark_preflight_and_conditions():
    llama, _vllm, _vtools, restore = load()
    read_marker = None
    runtime = None
    try:
        basalt = _file_module("providers.basalt", _AGENT_ROOT / "providers" / "basalt.py")
        tools = _file_module("providers.basalt_tools", _AGENT_ROOT / "providers" / "basalt_tools.py")
        read_marker = tools._bl.read_marker
        runtime = llama._bench_live_runtime

        class Ctx:
            config = types.SimpleNamespace(
                AGENT_INSTALL_DIR="/tmp", BASALT_API_URL="http://127.0.0.1:1",
                BASALT_ENABLED=True, BASALT_API_KEY_FILE="")

            @staticmethod
            def check_bearer(_authorization=None):
                return None

            @staticmethod
            def check_stream_auth(_authorization=None, _token=None, _path=None):
                return None

        basalt.set_context(Ctx())
        tools._models = lambda: [{"id": "Qwen4-35B-A3B-NVFP4", "status": "loaded"}]
        llama._bench_live_runtime = lambda: {"python": "py", "script": "speed.py"}
        tools._bl.read_marker = lambda _dir: {}
        pre = tools.basalt_bench_live_preflight()
        assert pre["provider"] == "basalt"
        assert pre["server"]["up"] is True
        assert pre["server"]["loaded_id"] == "Qwen4-35B-A3B-NVFP4"
        assert tools.conditions_facts("Qwen4-35B-A3B-NVFP4")["backend"] == "Basalt"
        assert tools.basalt_tools_state()["bench_active"] is False
    finally:
        if read_marker is not None:
            tools._bl.read_marker = read_marker
        if runtime is not None:
            llama._bench_live_runtime = runtime
        restore()
