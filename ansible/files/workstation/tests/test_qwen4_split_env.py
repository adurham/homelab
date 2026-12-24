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
    "EXO_MAX_CONCURRENT_REQUESTS": "{{ studio_llm_exo_max_concurrent_split }}",
}


def values(path):
    return dict(line.split("=", 1) for line in lines(path) if not line.startswith("unset "))


def test_the_links_are_set_as_deepseeks():
    link = {name: value for name, value in values(FILE).items() if LINK.match(name)}
    assert link["MLX_JACCL_RELIABLE_MAX_SZ"] == "2"
    assert values(SPLIT) == {**link, **OWN}


def test_studio_1s_half_is_out_before_it_is_killed():
    """When Studio 2 is gone: exo kills a runner 29 s after it was told to stop (RUNNER_STOP_TIMEOUT in its supervisor)"""
    assert int(values(SPLIT)["MLX_EVENT_WAIT_TIMEOUT_MS"]) < 25_000


def test_neither_model_starts_without_its_file():
    needed = [name.replace("{{ studio_llm_exo_model_id }}", MODEL) for name in DEFAULTS["studio_llm_exo_runner_envs"]]
    assert needed == ["{{ studio_llm_guest_model_id }}", f"{MODEL}@2"]
    assert (
        DEFAULTS["studio_llm_exo_env_base"]["EXO_RUNNER_ENV_REQUIRED"] == "{{ studio_llm_exo_runner_envs | join(',') }}"
    )
    assert SPLIT.exists() and FILE.exists()


def test_split_it_keeps_as_many_prompts_as_two_whole_ones():
    assert DEFAULTS["studio_llm_exo_max_prefix_sessions_split"] == 2 * DEFAULTS["studio_llm_exo_max_prefix_sessions"]
    assert DEFAULTS["studio_llm_exo_max_concurrent_split"] > DEFAULTS["studio_llm_exo_max_concurrent"]
