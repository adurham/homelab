"""Tests for ops/wire_exo_home.py on throwaway config copies (never the live config)."""
import importlib.util
import pathlib

import yaml

BASE = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = BASE / "ops" / "wire_exo_home.py"
OLD = "/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp"
NEW = "mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL"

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
"""


def load():
    spec = importlib.util.spec_from_file_location("wire_exo_home", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_transform_rewrites_models_and_adds_header():
    mod = load()
    new_text, rep = mod.transform(SAMPLE)
    doc = yaml.safe_load(new_text)
    assert rep["models_replaced"] == 3 and rep["changed"] is True
    assert doc["providers"]["studio-mlx"]["request_class_header"] == "X-MLX-Class"
    assert doc["providers"]["studio-mlx-2"]["request_class_header"] == "X-MLX-Class"
    assert doc["auxiliary"]["background_review"]["model"] == NEW
    assert doc["auxiliary"]["title_generation"]["model"] == NEW
    assert doc["delegation"]["backends"]["model_map"]["options"][0]["model"] == NEW
    assert doc["delegation"]["backends"]["model_map"]["options"][1]["model"] == "deepseek-v4.1-flash:1214"
    assert "# top comment survives" in new_text
    # second pass is a no-op
    again, rep2 = mod.transform(new_text)
    assert again == new_text and rep2["changed"] is False and rep2["models_replaced"] == 0


def test_updates_wrong_existing_header_value():
    mod = load()
    text = SAMPLE.replace("request_class_header: X-MLX-Class", "request_class_header: X-Other")
    new_text, rep = mod.transform(text)
    doc = yaml.safe_load(new_text)
    assert doc["providers"]["studio-mlx"]["request_class_header"] == "X-MLX-Class"
    assert "X-Other" not in new_text
    assert any("set to" in h for h in rep["headers"])


def test_check_touches_nothing_and_apply_backs_up(tmp_path):
    mod = load()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(SAMPLE)
    assert mod.main(["--config", str(cfg), "--check"]) == 1
    assert cfg.read_text() == SAMPLE
    assert list(tmp_path.glob("config.yaml.bak-*")) == []
    assert mod.main(["--config", str(cfg)]) == 0
    assert NEW in cfg.read_text() and OLD not in cfg.read_text()
    backups = list(tmp_path.glob("config.yaml.bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == SAMPLE
    # already wired: --check exits 0 and a second apply writes nothing
    assert mod.main(["--config", str(cfg), "--check"]) == 0
    assert mod.main(["--config", str(cfg)]) == 0
    assert len(list(tmp_path.glob("config.yaml.bak-*"))) == 1


def test_aborts_when_provider_missing(tmp_path):
    mod = load()
    cfg = tmp_path / "config.yaml"
    cfg.write_text("providers:\n  studio-mlx:\n    base_url: x\nauxiliary: {}\n")
    try:
        mod.transform(cfg.read_text())
    except SystemExit as e:
        assert "studio-mlx-2" in str(e)
    else:
        raise AssertionError("expected SystemExit")
