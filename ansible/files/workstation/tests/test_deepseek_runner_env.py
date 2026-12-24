"""DeepSeek's runner environment (roles/studio_llm/templates/runner-env) against what its lane was launched with on 2026-12-22 (data/), the build every
measurement of it was made with. exo lays the file over its own environment, which is Qwen4's: what that has and DeepSeek never had must be taken back.
"""

import pathlib
import re

import yaml

ROLE = pathlib.Path(__file__).resolve().parents[3] / "roles/studio_llm"
FILE = ROLE / "templates/runner-env/LibertAIDAI--DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw.env.j2"
LAUNCH = pathlib.Path(__file__).parent / "data/deepseek_launch_20261222.env"
HOME = "/Users/adam.durham"

# Belongs to the node or to the API's process, not to a model's runner
NODES_OWN = re.compile(r"EXO_(API_SLIM_INPUT|DISCOVERY_\w+|JACCL_COORD_\w+|JIT_\w+|ZENOH_NAMESPACE)$")
# Different on purpose; the file says why
CHANGED = {"EXO_PRIORITY_QUEUE": "0", "EXO_UNCENSOR_HOOK_ALWAYS": "1"}
# In the lane's environment, and read by nothing in a runner of this model
HARMLESS = re.compile(
    r"EXO_(OFFLINE|DISCOVERY_\w+|LINK_\w+|RESIDENCY_CONFIG|RUNNER_ENV_\w+|STABLE_RANK_ORDER|JACCL_COORD_IP_PREFIX|JIT_ENABLED|MAX_CONCURRENT_REQUESTS)$"
)


def lines(path):
    return [line for line in path.read_text().splitlines() if line.strip() and not line.startswith("#")]


def launched():
    return dict(line.split("=", 1) for line in lines(LAUNCH))


def file():
    """What the file sets, and what it takes out"""
    text = [line.replace("{{ studio_llm_user_home }}", HOME) for line in lines(FILE)]
    gone = [line.removeprefix("unset ") for line in text if line.startswith("unset ")]
    return dict(line.split("=", 1) for line in text if not line.startswith("unset ")), gone


def test_every_value_is_the_one_it_was_launched_with():
    sets, _ = file()
    assert {name: value for name, value in sets.items() if launched().get(name) != value} == CHANGED


def test_nothing_of_the_launch_is_left_out():
    sets, _ = file()
    assert [name for name in launched() if name not in sets and not NODES_OWN.match(name)] == []


def test_what_is_qwen4s_does_not_reach_it():
    sets, gone = file()
    lane = yaml.safe_load((ROLE / "defaults/main.yml").read_text())["studio_llm_exo_env_base"]
    assert [name for name in lane if name not in sets and name not in gone and not HARMLESS.match(name)] == []
    assert "EXO_MAX_CONCURRENT_REQUESTS" in gone  # the role adds it to the lane's
    assert not set(gone) & set(launched())


def test_its_conversations_are_written_to_the_ssd_when_it_is_unloaded():
    sets, _ = file()
    assert (sets["EXO_DSV41_SHUTDOWN_PARK"], sets["EXO_DSV41_CKPT"]) == ("1", "1")
    # exo's controller waits 150 s for its processes to be gone (unload_max_s): this, and 30 s until exo kills one
    assert int(sets["EXO_SHUTDOWN_TASK_TIMEOUT_SECONDS"]) + 30 < 150
