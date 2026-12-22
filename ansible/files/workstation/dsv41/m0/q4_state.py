#!/usr/bin/python3
"""q4_state.py -- interpret the Qwen4 home-lane cluster /state document (master API :52600) for the dsv41 helpers.

The home lane is ONE 2-node exo cluster on the Studio 1 master API (http://192.168.86.77:52600; the Studio 2 worker
runs --no-api). Reads a JSON /state document from stdin and prints one word for `verdict`:
  ready        at least MIN_READY (default 2) instances of the pinned model have every runner RunnerReady/RunnerRunning,
               on at least MIN_READY distinct nodes (nodeToRunner keys; fallback: instance ids when node ids are absent)
  loading      an instance exists but the cluster does not yet have MIN_READY ready instances on distinct nodes
  noinstance   /state answered but holds no instance
  notjson      not an exo /state document (fork lane, 404 body, empty): callers fall back to /v1/models
`model` prints the modelId of the first resident instance (nothing when there is none).

Usage: q4_state.py verdict [MIN_READY] | model < state.json
Always exits 0 so shell callers can read the output without status juggling.
"""
import json
import sys

READY_STATES = ("RunnerReady", "RunnerRunning")
DEFAULT_MIN_READY = 2


def _runner_ready(status):
    return isinstance(status, dict) and any(k in status for k in READY_STATES)


def _instance_body(inst):
    if not isinstance(inst, dict):
        return None
    for key in ("MlxRingInstance", "MlxJacclInstance"):
        body = inst.get(key)
        if isinstance(body, dict):
            return body
    if isinstance(inst.get("shardAssignments"), dict):
        return inst
    return None


def _instance_nodes(body):
    assignments = body.get("shardAssignments") or {}
    node_map = assignments.get("nodeToRunner")
    if isinstance(node_map, dict) and node_map:
        return set(node_map.keys())
    return set()


def verdict_of(doc, min_ready=DEFAULT_MIN_READY, min_nodes=None):
    if min_nodes is None:
        min_nodes = min_ready if min_ready >= 2 else 1
    if not isinstance(doc, dict) or "instances" not in doc:
        return "notjson"
    instances = doc.get("instances") or {}
    runners = doc.get("runners") or {}
    if not isinstance(instances, dict) or not instances:
        return "noinstance"
    saw_instance = False
    ready_count = 0
    ready_nodes = set()
    for iid, inst in instances.items():
        body = _instance_body(inst)
        if body is None:
            continue
        saw_instance = True
        assignments = body.get("shardAssignments") or {}
        runner_ids = list((assignments.get("runnerToShard") or {}).keys())
        if not runner_ids:
            continue
        if all(_runner_ready(runners.get(r)) for r in runner_ids):
            ready_count += 1
            nodes = _instance_nodes(body)
            ready_nodes |= (nodes or {"inst:%s" % iid})
    if ready_count >= min_ready and len(ready_nodes) >= min_nodes:
        return "ready"
    return "loading" if saw_instance else "noinstance"


def model_of(doc):
    if not isinstance(doc, dict):
        return ""
    instances = doc.get("instances") or {}
    if not isinstance(instances, dict):
        return ""
    for inst in instances.values():
        body = _instance_body(inst)
        if body is None:
            continue
        model_id = (body.get("shardAssignments") or {}).get("modelId")
        if model_id:
            return str(model_id)
    return ""


def main(argv):
    if len(argv) < 2 or argv[1] not in ("verdict", "model"):
        sys.stderr.write("usage: q4_state.py verdict [MIN_READY] | model < state.json\n")
        return 2
    min_ready = DEFAULT_MIN_READY
    if argv[1] == "verdict" and len(argv) >= 3:
        try:
            min_ready = int(argv[2])
        except ValueError:
            sys.stderr.write("q4_state.py: MIN_READY must be an integer\n")
            return 2
    try:
        doc = json.load(sys.stdin)
    except Exception:
        doc = None
    if argv[1] == "verdict":
        print(verdict_of(doc, min_ready=min_ready))
    else:
        print(model_of(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
