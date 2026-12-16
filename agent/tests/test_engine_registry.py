"""Root registry writer: exact systemd allow-list and record validation."""
from __future__ import annotations

import pytest

from engine_registry import read_registry, remove_engine, render_sudoers, write_registry


def test_records_and_narrow_sudoers(tmp_path):
    reg = str(tmp_path / "engines.json")
    sudo = str(tmp_path / "sudoers")
    write_registry(reg, sudo, "llmsys", {
        "id": "vllm-main", "type": "vllm", "unit": "vllm-main.service",
        "url": "http://127.0.0.1:8001", "models": ["swift-qwen4"]})
    write_registry(reg, sudo, "llmsys", {
        "id": "basalt-main", "type": "basalt", "unit": "basalt-main.service",
        "url": "http://127.0.0.1:8080", "models": ["swift-qwen4"]})
    rows = read_registry(reg)
    assert [r["id"] for r in rows] == ["basalt-main", "vllm-main"]
    text = render_sudoers("llmsys", rows)
    assert "/usr/bin/systemctl start basalt-main.service" in text
    assert "systemctl stop vllm-main.service" in text
    assert "*" not in text and "daemon-reload" not in text
    assert remove_engine(reg, sudo, "llmsys", "basalt-main")
    assert [r["id"] for r in read_registry(reg)] == ["vllm-main"]
    assert "basalt-main" not in open(sudo, encoding="utf-8").read()


def test_actual_models_and_model_map_roundtrip(tmp_path):
    reg = str(tmp_path / "engines.json")
    sudo = str(tmp_path / "sudoers")
    write_registry(reg, sudo, "llmsys", {
        "id": "basalt-main", "type": "basalt", "unit": "basalt-main.service",
        "url": "http://127.0.0.1:8080", "models": ["swift-qwen4"],
        "actual_models": ["Qwen4-35B-A3B-NVFP4"],
        "model_map": {"Qwen4-35B-A3B-NVFP4": "swift-qwen4"},
    })
    row = read_registry(reg)[0]
    assert row["actual_models"] == ["Qwen4-35B-A3B-NVFP4"]
    assert row["model_map"] == {"Qwen4-35B-A3B-NVFP4": "swift-qwen4"}


@pytest.mark.parametrize("patch", [
    {"url": "http://10.0.0.5:8000"},
    {"unit": "evil.service; rm -rf /"},
    {"id": "../bad"},
    {"type": "other"},
])
def test_invalid_registration_rejected(tmp_path, patch):
    rec = {"id": "ok", "type": "basalt", "unit": "basalt.service",
           "url": "http://127.0.0.1:8080"}
    rec.update(patch)
    with pytest.raises(ValueError):
        write_registry(str(tmp_path / "e.json"), str(tmp_path / "sudo"),
                       "llmsys", rec)
