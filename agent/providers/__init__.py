"""Provider modules — configure_all(ctx) + register_all_routes(app) wire every one."""

import engine_groups  # top-level sibling, configured with the other modules

from . import basalt, basalt_tools, lms, llama, lms_tools, terminal, vllm, vllm_tools

_MODULES = (lms, llama, lms_tools, terminal, vllm, vllm_tools, basalt, basalt_tools, engine_groups)


def configure_all(ctx) -> None:
    for m in _MODULES:
        m.set_context(ctx)


def register_all_routes(app) -> None:
    for m in _MODULES:
        m.register_routes(app)
