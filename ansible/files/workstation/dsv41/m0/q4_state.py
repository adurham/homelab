#!/usr/bin/python3
"""q4_state.py -- interpret a Qwen4 home-lane /state document for the dsv41 shell helpers.

Reads a JSON /state document from stdin (the exo backend answers GET /state on :52600; the fork backend has no
such endpoint). Prints one word:
  verdict  ready        every runner of a resident instance is RunnerReady or RunnerRunning
           loading      an instance exists but at least one runner is not ready yet
           noinstance   /state answered but holds no instance
           notjson      not an exo /state document (fork lane, 404 body, empty): callers fall back to /v1/models
  model    the modelId of the first resident instance (nothing when there is none)

Always exits 0 so shell callers can read the output without status juggling.
"""
import json
import sys

READY_STATES = ("RunnerReady", "RunnerRunning")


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


def verdict_of(doc):
    if not isinstance(doc, dict) or "instances" not in doc:
        return "notjson"
    instances = doc.get("instances") or {}
    runners = doc.get("runners") or {}
    if not isinstance(instances, dict) or not instances:
        return "noinstance"
    saw_instance = False
    for inst in instances.values():
        body = _instance_body(inst)
        if body is None:
            continue
        saw_instance = True
        assignments = body.get("shardAssignments") or {}
        runner_ids = list((assignments.get("runnerToShard") or {}).keys())
        if runner_ids and all(_runner_ready(runners.get(r)) for r in runner_ids):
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
    if len(argv) != 2 or argv[1] not in ("verdict", "model"):
        sys.stderr.write("usage: q4_state.py verdict|model < state.json\n")
        return 2
    try:
        doc = json.load(sys.stdin)
    except Exception:
        doc = None
    if argv[1] == "verdict":
        print(verdict_of(doc))
    else:
        print(model_of(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
