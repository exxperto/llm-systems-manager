"""Load the Basalt provider leaf without importing the platform-specific package init."""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parent.parent
if str(_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(_AGENT_ROOT))


def _pkg() -> None:
    if "providers" in sys.modules:
        return
    pkg = types.ModuleType("providers")
    pkg.__path__ = [str(_AGENT_ROOT / "providers")]
    sys.modules["providers"] = pkg


def _load(name: str):
    _pkg()
    full = f"providers.{name}"
    if full in sys.modules:
        return sys.modules[full]
    spec = importlib.util.spec_from_file_location(full, _AGENT_ROOT / "providers" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full] = mod
    spec.loader.exec_module(mod)
    return mod


def load_basalt():
    _load("vllm")
    return _load("basalt")
