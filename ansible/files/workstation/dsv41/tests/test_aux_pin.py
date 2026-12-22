"""Tests for aux_pin.py's cluster route/model-id handling against a throwaway HOME (never the live config)."""
import os
import pathlib
import subprocess
import sys

import yaml

BASE = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = BASE / "aux_pin.py"
NEW = "mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL"
OLD = "/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp"
MASTER_BASE = "http://192.168.86.77:52600/v1"

TASKS = ["background_review", "memory_extraction", "moa_reference", "title_generation",
         "profile_describer", "monitor", "memory_query_rewrite"]


def config_text(model):
    lines = [
        "providers:",
        "  ollama-cloud-team:",
        "    base_url: https://ollama.com/v1",
        "  studio-mlx:",
        f"    base_url: {MASTER_BASE}",
        "auxiliary:",
    ]
    for t in TASKS:
        lines += [
            f"  {t}:",
            "    provider: studio-mlx",
            f"    model: {model}",
            f"    base_url: {MASTER_BASE}",
            "    reasoning_effort: low",
            "    fallback_chain:",
            "      - provider: ollama-cloud-team",
            "        model: deepseek-v4.1-flash:1214",
            "        base_url: https://ollama.com/v1",
        ]
    return "\n".join(lines) + "\n"


def run(home, *args):
    env = dict(os.environ, HOME=str(home))
    return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, capture_output=True, text=True)


def test_pin_and_revert_use_cluster_provider_and_master_api(tmp_path):
    cfg = tmp_path / ".hermes" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(config_text(NEW))
    r = run(tmp_path)  # pin hosted
    assert r.returncode == 0, r.stderr
    doc = yaml.safe_load(cfg.read_text())
    assert doc["auxiliary"]["background_review"]["provider"] == "ollama-cloud-team"
    r = run(tmp_path, "--revert")
    assert r.returncode == 0, r.stderr
    doc = yaml.safe_load(cfg.read_text())
    for t in TASKS:
        assert doc["auxiliary"][t]["provider"] == "studio-mlx"
        assert doc["auxiliary"][t]["model"] == NEW
        assert doc["auxiliary"][t]["base_url"] == MASTER_BASE
    assert "fallback_chain" in doc["auxiliary"]["background_review"]


def test_revert_rewrites_fork_path_to_exo_id(tmp_path):
    cfg = tmp_path / ".hermes" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(config_text(OLD))
    r = run(tmp_path, "--revert")
    assert r.returncode == 0, r.stderr
    doc = yaml.safe_load(cfg.read_text())
    for t in TASKS:
        assert doc["auxiliary"][t]["model"] == NEW
        assert doc["auxiliary"][t]["base_url"] == MASTER_BASE
