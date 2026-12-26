"""The runner environment of Qwen4 split over both Studios (roles/studio_llm/templates/runner-env): the links between its halves have DeepSeek's settings,
which are the ones they were measured with; nothing else of DeepSeek's reaches it."""

import re

import yaml
from test_deepseek_runner_env import FILE, ROLE, lines

DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
MODEL = DEFAULTS["studio_llm_exo_model_id"]
SPLIT = ROLE / f"templates/runner-env/{MODEL.replace('/', '--')}@2.env.j2"
# What the two halves say to each other, and what macOS makes of a GPU command that waits for the other Studio
LINK = re.compile(
    r"MLX_(JACCL|EVENT_WAIT)_\w+$|IBV_\w+$|EXO_FAST_SYNCH$|AGX_\w+$|MTL_\w+$|EXO_(DISABLE_METAL_TIMEOUT|MAX_ACTIVE_TASKS)$"
)
OWN = {
    # Prompts that arrive together are read one by one, from the prompt cache, and the other answers go on meanwhile
    "EXO_DSV4_BATCHED_PREFILL": "0",
    "EXO_TP_INTERLEAVED_PREFILL": "1",
    # The replies in groups that take turns on the two Studios
    "EXO_PP_GROUPS": "{{ studio_llm_exo_home_split_groups }}",
    "EXO_MAX_CONCURRENT_REQUESTS": "{{ studio_llm_exo_max_concurrent_split }}",
}


def values(path):
    return dict(line.split("=", 1) for line in lines(path) if not line.startswith("unset "))


def test_the_links_are_set_as_deepseeks():
    link = {name: value for name, value in values(FILE).items() if LINK.match(name)}
    assert link["MLX_JACCL_RELIABLE_MAX_SZ"] == "2"
    # Split by layers, too: what the halves send each other are sums
    assert link["MLX_JACCL_SHARDING_MODE"] == "Tensor"
    assert values(SPLIT) == {**link, **OWN}


def test_studio_1s_half_is_out_before_it_is_killed():
    """When Studio 2 is gone: exo kills a runner 29 s after it was told to stop (RUNNER_STOP_TIMEOUT in its supervisor)"""
    assert int(values(SPLIT)["MLX_EVENT_WAIT_TIMEOUT_MS"]) < 25_000


def test_neither_model_starts_without_its_file():
    """(Which ones those are, with the switch on and off: test_studio_exo_launcher.py)"""
    assert (
        DEFAULTS["studio_llm_exo_env_base"]["EXO_RUNNER_ENV_REQUIRED"] == "{{ studio_llm_exo_runner_envs | join(',') }}"
    )
    assert SPLIT.exists() and FILE.exists()


def test_split_it_keeps_more_prompts_than_a_whole_one_in_no_more_memory():
    """Split by tensors each Studio has all of a cached prompt, about 3 GB in use, and 45.5 GiB of Qwen4 itself in place of 56.1"""
    split, whole = (DEFAULTS[f"studio_llm_exo_max_prefix_sessions{form}"] for form in ("_split", ""))
    assert DEFAULTS["studio_llm_exo_home_split_sharding"] == "Tensor"
    assert split > whole and 45.5 + split * 3 <= 56.1 + whole * 3
    assert DEFAULTS["studio_llm_exo_max_concurrent_split"] > DEFAULTS["studio_llm_exo_max_concurrent"]
