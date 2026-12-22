"""Tests for aux_pin.py's model-id handling against a throwaway HOME (never the live config)."""
import os
import pathlib
import subprocess
import sys

import yaml

BASE = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = BASE / "aux_pin.py"
NEW = "mlx-community/Qwen4-35B-A3B-oQ8e-mtp.REAL"
OLD = "/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp"

TASKS = ["background_review", "memory_extraction", "moa_reference", "title_generation",
         "profile_describer", "monitor", "memory_query_rewrite"]


def config_text(model):
    lines = ["providers:", "  ollama-cloud-team:", "    base_url: https://ollama.com/v1", "auxiliary:"]
    for i, t in enumerate(TASKS):
        provider = "studio-mlx" if i in (0, 1, 2) else "studio-mlx-2"
        url = "http://100.91.246.26:52600/v1" if provider == "studio-mlx" else "http://100.66.38.13:52600/v1"
        lines += [
            f"  {t}:",
            f"    provider: {provider}",
            f"    model: {model}",
            f"    base_url: {url}",
            "    reasoning_effort: low",
            "    fallback_chain:",
            "      - provider: ollama-cloud-team",
            "        model: gemma4:31b",
            "        base_url: https://ollama.com/v1",
        ]
    return "\n".join(lines) + "\n"


def run(home, *args):
    env = dict(os.environ, HOME=str(home))
    return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, capture_output=True, text=True)


def test_pin_and_revert_use_exo_model_id(tmp_path):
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
        assert doc["auxiliary"][t]["model"] == NEW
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
