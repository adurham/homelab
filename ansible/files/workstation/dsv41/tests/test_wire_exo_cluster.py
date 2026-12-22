"""Tests for ops/wire_exo_cluster.py on throwaway config copies (never the live config)."""
import importlib.util
import pathlib

import yaml

BASE = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = BASE / "ops" / "wire_exo_cluster.py"
OLD = "/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp"
NEW = "mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL"
MASTER = "http://192.168.86.77:52600/v1"

SAMPLE = f"""\
# top comment survives
providers:
  studio-mlx:
    name: Studio 1 (mlx-vlm)
    base_url: http://100.91.246.26:52600/v1
    request_class_header: X-MLX-Class
    api_mode: chat_completions
  studio-mlx-2:
    name: Studio 2 (mlx-vlm, rigs-first)
    base_url: http://100.66.38.13:52600/v1
    api_mode: chat_completions
  other:
    base_url: https://example.invalid/v1
auxiliary:
  background_review:
    provider: studio-mlx
    model: {OLD}
    base_url: http://100.91.246.26:52600/v1
    reasoning_effort: low
    fallback_chain:
      - provider: ollama-cloud-team
        model: deepseek-v4.1-flash:1214
        base_url: https://ollama.com/v1
  title_generation:
    provider: studio-mlx-2
    model: {OLD}
    base_url: http://100.66.38.13:52600/v1
    reasoning_effort: low
delegation:
  backends:
    model_map:
      options:
        - name: jr-coder
          provider: studio-mlx
          model: {OLD}
          reasoning_effort: none
        - name: reviewer
          provider: ollama-cloud-team
          model: deepseek-v4.1-flash:1214
        - name: local-tester
          provider: studio-mlx-2
          model: {NEW}
          reasoning_effort: none
"""

DUPE_SAMPLE = f"""\
providers:
  studio-mlx:
    base_url: http://100.91.246.26:52600/v1
    request_class_header: X-MLX-Class
  studio-mlx-2:
    base_url: http://100.66.38.13:52600/v1
    request_class_header: X-MLX-Class
delegation:
  backends:
    model_map:
      options:
        - name: local-tester
          provider: studio-mlx
          model: {NEW}
          reasoning_effort: none
        - name: local-tester
          provider: studio-mlx-2
          model: {NEW}
          reasoning_effort: none
        - name: local-code-analyzer
          provider: studio-mlx-2
          model: {NEW}
          reasoning_effort: none
"""


def load():
    spec = importlib.util.spec_from_file_location("wire_exo_cluster", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_transform_collapses_to_one_provider_and_rewrites_references():
    mod = load()
    new_text, rep = mod.transform(SAMPLE)
    doc = yaml.safe_load(new_text)
    assert rep["changed"] is True
    assert set(doc["providers"]) == {"studio-mlx", "other"}
    assert doc["providers"]["studio-mlx"]["base_url"] == MASTER
    assert doc["providers"]["studio-mlx"]["request_class_header"] == "X-MLX-Class"
    assert doc["auxiliary"]["background_review"]["base_url"] == MASTER
    assert doc["auxiliary"]["background_review"]["model"] == NEW
    assert doc["auxiliary"]["title_generation"]["provider"] == "studio-mlx"
    assert doc["auxiliary"]["title_generation"]["base_url"] == MASTER
    assert doc["auxiliary"]["title_generation"]["model"] == NEW
    opts = doc["delegation"]["backends"]["model_map"]["options"]
    assert [o["name"] for o in opts] == ["jr-coder", "reviewer", "local-tester"]
    assert all(o["provider"] == "studio-mlx" for o in opts if o["name"] in ("jr-coder", "local-tester"))
    assert "studio-mlx-2" not in new_text
    assert "# top comment survives" in new_text
    # second pass is a no-op
    again, rep2 = mod.transform(new_text)
    assert again == new_text and rep2["changed"] is False
    assert rep2["provider_refs"] == [] and rep2["base_urls"] == [] and rep2["models"] == []


def test_dedupes_identical_model_map_options():
    mod = load()
    new_text, rep = mod.transform(DUPE_SAMPLE)
    doc = yaml.safe_load(new_text)
    opts = doc["delegation"]["backends"]["model_map"]["options"]
    assert [o["name"] for o in opts] == ["local-tester", "local-code-analyzer"]
    assert len(rep["options_removed"]) == 1
    assert "studio-mlx-2" not in doc["providers"]


def test_check_touches_nothing_and_apply_backs_up(tmp_path):
    mod = load()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(SAMPLE)
    assert mod.main(["--config", str(cfg), "--check"]) == 1
    assert cfg.read_text() == SAMPLE
    assert list(tmp_path.glob("config.yaml.bak-*")) == []
    assert mod.main(["--config", str(cfg)]) == 0
    assert MASTER in cfg.read_text() and "studio-mlx-2" not in cfg.read_text()
    backups = list(tmp_path.glob("config.yaml.bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == SAMPLE
    assert mod.main(["--config", str(cfg), "--check"]) == 0
    assert mod.main(["--config", str(cfg)]) == 0
    assert len(list(tmp_path.glob("config.yaml.bak-*"))) == 1


def test_aborts_when_studio_mlx_missing(tmp_path):
    mod = load()
    cfg = tmp_path / "config.yaml"
    cfg.write_text("providers:\n  studio-mlx-2:\n    base_url: x\nauxiliary: {}\n")
    try:
        mod.transform(cfg.read_text())
    except SystemExit as e:
        assert "studio-mlx" in str(e)
    else:
        raise AssertionError("expected SystemExit")
