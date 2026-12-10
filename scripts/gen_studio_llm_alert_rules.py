#!/usr/bin/env python3
"""Generate ansible/roles/grafana/files/alerting_rules_studio_llm.yml (Grafana unified-alerting provisioning).

Two groups:
  studio-llm       (5m)  metrics from ~/.hermes/scripts/local_lane_report.py on amd-workstation (node_exporter textfile
                         hermes_local_lane.prom, refreshed every 6 h): latency, cache, errors, disk, swap.
  studio-llm-lane  (1m)  per-node liveness from ansible/files/workstation/studio-llm-probe.py (user timer, every minute): is the node
                         observable, is the lane down without a rig hold, is Studio 2's rig guard still ticking.
Per the standing rule, alerts originate in Grafana; the collectors only write metrics.

Run:  python3 scripts/gen_studio_llm_alert_rules.py  (rewrites the YAML; commit both)
"""
import pathlib

import yaml

OUT = pathlib.Path(__file__).resolve().parent.parent / "ansible/roles/grafana/files/alerting_rules_studio_llm.yml"

# uid, title, expr (an expression that is > 0 / true when bad), for, severity, summary, description, noDataState
R = [
    ("studio_llm_report_stale", "Local lane report has stopped updating",
     "(time() - hermes_local_lane_report_timestamp_seconds > bool 32400) or absent_over_time(hermes_local_lane_report_timestamp_seconds[10h])",
     "30m", "warning", "The Studio local-lane report is more than 9 hours old (it runs every 6 h)",
     "hermes_local_lane_report_timestamp_seconds is older than 9 h or missing. The cron job 'local-lane-report' on amd-workstation "
     "(script ~/.hermes/scripts/local_lane_report.py) has stopped, or it cannot reach the Studio. Every other lane alert is blind while this fires.",
     "OK"),
    ("studio_llm_down", "Local lane is not serving",
     "hermes_local_lane_up < bool 1",
     "10m", "critical", "The Studio 1 local lane (:52600) is not ready",
     "The lane's /health says no model is ready. Hermes falls back to cloud for the aux tasks and delegation, so nothing is broken for the "
     "user, but the local share is zero. See ~/Library/Logs/studio-llm.log on macstudio-m4-1; the watchdog should restart it within 5 minutes. "
     "Redeploy/rollback: ansible-playbook ansible/deploy_studio_llm.yml --limit studio-1 -e studio_llm_do_restart=true.",
     "OK"),
    ("studio_llm_server_errors", "Local lane is returning server errors",
     "hermes_local_lane_http_500_6h > bool 5",
     "0s", "warning", "More than 5 HTTP 500s from the local lane in the last 6 h",
     "A client is sending something the server rejects (historically reasoning_effort 'medium'/'max', which Qwen4 does not accept) or the server "
     "is failing (Metal out of memory, APC admission). Check: grep -a 'Unexpected error' ~/Library/Logs/studio-llm.log on macstudio-m4-1.",
     "OK"),
    ("studio_llm_model_refused", "A client asked the local lane for a model it does not serve",
     "hermes_local_lane_http_404_6h > bool 0",
     "0s", "warning", "HTTP 404 model_not_found from the pinned local lane",
     "The server is pinned to one model (MLX_VLM_PIN_MODEL). A client is still configured with a different model name, so its calls fail "
     "and fall back to cloud. Find it with: grep -a ' 404 ' ~/Library/Logs/studio-llm.log (client IP) and fix its model name.",
     "OK"),
    ("studio_llm_reload", "Local lane reloaded its model unexpectedly",
     "hermes_local_lane_model_reloads_6h > bool 2",
     "0s", "warning", "More than two model loads in the last 6 h",
     "Each load is ~20-70 s of downtime. A planned deploy adds one. Several mean crashes, a watchdog restart loop, or clients "
     "requesting other models on an unpinned server.",
     "OK"),
    ("studio_llm_cache_misses", "Local lane prefix cache is not helping real traffic",
     "(hermes_local_lane_cache_continuations_6h >= bool 20) * (hermes_local_lane_cache_hit_ratio_6h < bool 0.6)",
     "6h", "warning", "Under 60% of tool-loop turns are served from the prefix cache",
     "Each miss re-reads 15-60K tokens (13-50 s). Causes seen: snapshot slots evicted by tiny requests (APC_EXACT_MIN_TOKENS), too few "
     "slots (APC_CHECKPOINT_ENTRIES), or a prompt prefix that changes between turns. Check the volatile tier in agent/system_prompt.py.",
     "OK"),
    ("studio_llm_interactive_wait", "A user's request waited for a slot on the local lane",
     'hermes_local_lane_interactive_wait_seconds_6h{quantile="0.9"} > 20 and on(instance, job) hermes_local_lane_interactive_requests_6h >= 5',
     "1h", "warning", "Streaming (user) requests are waiting more than 20 s for a slot (p90, last 6 h)",
     "Every slot is held by something else. The server runs user sessions (stream=True) ahead of background jobs (stream=False) and keeps one "
     "slot free for them (MLX_VLM_INTERACTIVE_RESERVE=1), so a long wait means several user sessions at once, or the lane is running a build "
     "without the priority patch. Check class= and queue_wait= on the 'Prefill started' lines in ~/Library/Logs/studio-llm.log on macstudio-m4-1.",
     "OK"),
    ("studio_llm_slow_decode", "Local lane decode is slow",
     "(hermes_local_lane_decode_tok_s{quantile=\"0.5\"} < bool 30)",
     "6h", "warning", "Median decode on the local lane is under 30 tok/s",
     "Measured healthy: ~75 tok/s on code with one session, ~33-41 tok/s with three decoding. Under 30 at the median means contention "
     "(long prefills, more than 3 sessions) or MTP not drafting. Verify with the lane report and the drafter-loaded check.",
     "OK"),
    ("studio_llm_disk_low", "Studio 1 model disk is almost full",
     "hermes_local_lane_disk_free_gb < bool 25",
     "30m", "warning", "Under 25 GB free on Studio 1",
     "A model is 62 GB. A stray download or a new release venv can fill the disk and break a restart. Free space (old weights under "
     "~/.exo/models) before the next deploy.",
     "OK"),
    ("studio_llm_swapping", "Studio 1 is swapping",
     "hermes_local_lane_swap_used_mb > bool 4096",
     "1h", "warning", "More than 4 GB of swap in use on Studio 1",
     "The lane (62 GB weights + 16 GB prefix cache + KV) should not swap on a 128 GB Mac. Something else is using memory.",
     "OK"),
    ("studio_llm_aux_not_local", "A local aux task is mostly running on cloud",
     "(sum by (task) (hermes_local_lane_task_calls{where=\"cloud\"}) > bool 10) * (sum by (task) (hermes_local_lane_task_calls{where=\"cloud\"}) "
     "> bool sum by (task) (hermes_local_lane_task_calls{where=\"local\"}))",
     "12h", "warning", "A task configured for the local lane ran mostly on cloud",
     "background_review, memory_extraction or session_search is routed to studio-mlx, but over half of its recent calls went to cloud: "
     "errors on the local call (see studio_llm_server_errors) or a config that points elsewhere.",
     "OK"),
]

# ---- per-node LIVENESS rules (group studio-llm-lane, evaluated every minute) -------------------------------------------------------------------
# Source: hermes_lane_probe_* from ansible/files/workstation/studio-llm-probe.py (user timer on amd-workstation, every minute). Not from the
# 6-hourly report: a carried 6 h sample cannot see a crash, a dead rig guard or a mid-game hold in time.
#
# Studio 2 is DELIBERATELY taken down by the rig-first guard (a game rig always wins), so "down" must mean "down and nobody asked for it":
# lane_held (a rig hold or a manual hold-local-llm) mutes it. Each rule's bad condition evaluates to 1 (the threshold is "> 0").
# Everything is wrapped in max/min by (node): one series per node, never a leftover duplicate.
NODES = [
    # label, ssh host, severity when it is down, rig-first guard runs there
    ("studio-1", "macstudio-m4-1", "critical", False),
    ("studio-2", "macstudio-m4-2", "warning", True),
]


def lane_rules():
    out = []
    for node, host, sev, guard in NODES:
        n = node.replace("-", "_")
        pretty = node.replace("studio-", "Studio ")
        sel = f'{{node="{node}"}}'
        out.append((
            f"studio_lane_blind_{n}", f"{pretty} local lane cannot be observed",
            f"(time() - max(hermes_lane_probe_timestamp_seconds{sel}) > bool 300) or absent_over_time(hermes_lane_probe_timestamp_seconds{sel}[10m])",
            "3m", "warning", f"No successful state read of {pretty} for 5 minutes",
            f"The probe (user timer studio-llm-probe on amd-workstation, every minute) has not read {host}'s lane state for 5 minutes: the probe "
            f"stopped (systemctl --user status studio-llm-probe.timer), the workstation's metrics stopped reaching VictoriaMetrics, or {host} "
            "is unreachable over ssh. Every liveness alert for this node is blind while this fires. Try: ssh " + host + " uptime.",
            "Alerting", node))
        out.append((
            f"studio_lane_down_{n}", f"{pretty} local lane is down",
            f"(1 - max by (node) (max_over_time(hermes_lane_probe_up{sel}[5m]))) unless on(node) "
            f"(max by (node) (max_over_time(hermes_lane_probe_lane_held{sel}[5m])) >= 1)",
            "5m", sev, f"The {pretty} lane (:52600) has had no ready model for 10 minutes and nothing is holding it off",
            (f"/health has reported no ready model on every probe for 5 minutes, and neither a rig hold nor hold-local-llm is set, so this is "
             f"not a game rig and not a manual stop. Hermes falls back to cloud, so nothing is broken for the user. See ~/Library/Logs/"
             f"studio-llm.log on {host}; the watchdog should have restarted it within 5 minutes."
             + (" A rig that starts takes the lane down on purpose (that is muted here): before restarting anything check `ls ~/.exo/rig-hold` on "
                f"{host}, and never start the server by hand next to a running rig. Redeploy: ansible-playbook ansible/deploy_studio_llm.yml "
                f"--limit {node}." if guard else
                f" Redeploy/rollback: ansible-playbook ansible/deploy_studio_llm.yml --limit {node} -e studio_llm_do_restart=true.")),
            "OK", node))
        if not guard:
            continue
        out.append((
            f"studio_lane_guard_stale_{n}", f"{pretty} rig guard has stopped ticking",
            f"max by (node) (hermes_lane_probe_guard_tick_age_seconds{sel}) > bool 300",
            "2m", "critical", f"The rig-first guard on {pretty} has not completed a poll for 5 minutes",
            f"The guard (cron, every minute, polls every 5 s) is what keeps the LLM server off the game rigs on {host}. Its heartbeat file "
            "~/.exo/rig-guard-tick is older than 5 minutes or missing (999999). At 7 minutes the dead-man cron stops the server and the launcher "
            "refuses to start it, so the lane is cut until the guard is back. Check: ssh " + host + " 'crontab -l | grep guard; ls -l ~/.exo/"
            "rig-guard-tick ~/.exo/rig-guard.lock; tail -5 ~/Library/Logs/studio-llm.log'. A rig-guard.lock directory older than 3 minutes is a dead "
            "run's; the next run takes it over.",
            "OK", node))
        out.append((
            f"studio_lane_hold_stuck_{n}", f"{pretty} rig hold is not being cleared",
            f"max by (node) (hermes_lane_probe_rig_signal_age_seconds{sel}) > bool 900",
            "3m", "warning", f"A rig hold on {pretty} is 15 minutes past its last rig signal",
            "rig-hold exists but no rig signal has been seen for more than 15 minutes. The guard removes it after 600 s of quiet, so the guard is "
            f"not clearing it (dead, or stuck on a lock). The lane stays off until it does. See ~/Library/Logs/studio-llm.log on {host}.",
            "OK", node))
        out.append((
            f"studio_lane_up_during_hold_{n}", f"{pretty} LLM server is running during a rig hold",
            f"min by (node) (min_over_time(hermes_lane_probe_up{sel}[4m])) * on(node) min by (node) (min_over_time(hermes_lane_probe_rig_hold{sel}[4m]))",
            "1m", "critical", f"The {pretty} LLM server has been serving for 4 minutes while a rig hold is set",
            "The guard stops the server within seconds of a rig signal and the launcher refuses to start while rig-hold exists, so a server that "
            f"is ready for 4 straight minutes during a hold means a game rig is sharing the GPU with it. Stop it now: ssh {host} "
            "'pkill -f \"mlx_vlm.server.*52600\"' (never a rig process), then check the guard.",
            "OK", node))
    return out


LANE = lane_rules()

HEADER = """# Local inference lane alerts (Studio 1 and Studio 2, Qwen4 + the adurham/mlx-vlm fork).
# Generated by scripts/gen_studio_llm_alert_rules.py; edit the generator, not this file.
# Group studio-llm (5m): the 6-hourly report, ~/.hermes/scripts/local_lane_report.py on amd-workstation -> node_exporter textfile -> VictoriaMetrics.
# Group studio-llm-lane (1m): per-node liveness, studio-llm-probe.py on amd-workstation (user timer, every minute).
"""


class IndentedDumper(yaml.SafeDumper):
    """Indent block sequences under their key (yamllint's default), which PyYAML does not do on its own."""

    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, False)


def rule(uid, title, expr, for_, sev, summary, desc, nodata, node=None):
    labels = {"severity": sev, "lane": "studio-llm"}
    if node:
        labels["node"] = node
    query = {
        "datasource": {"type": "prometheus", "uid": "victoriametrics"},
        "editorMode": "code",
        "expr": expr,
        "instant": True,
        "intervalMs": 1000,
        "maxDataPoints": 43200,
        "range": False,
        "refId": "A",
    }
    threshold = {
        "conditions": [
            {
                "evaluator": {"params": [0], "type": "gt"},
                "operator": {"type": "and"},
                "query": {"params": ["A"]},
                "reducer": {"type": "last", "params": []},
                "type": "query",
            }
        ],
        "datasource": {"name": "Expression", "type": "__expr__", "uid": "__expr__"},
        "expression": "A",
        "intervalMs": 1000,
        "maxDataPoints": 43200,
        "refId": "C",
        "type": "threshold",
    }
    return {
        "uid": uid,
        "title": title,
        "condition": "C",
        "data": [
            {"refId": "A", "relativeTimeRange": {"from": 600, "to": 0}, "datasourceUid": "victoriametrics", "model": query},
            {"refId": "C", "datasourceUid": "__expr__", "model": threshold},
        ],
        "noDataState": nodata,
        "execErrState": "Error",
        "for": for_,
        "annotations": {"summary": summary, "description": desc},
        "labels": labels,
        "isPaused": False,
    }


def group(name, interval, rules):
    return {"orgId": 1, "name": name, "folder": "Infrastructure", "interval": interval, "rules": [rule(*r) for r in rules]}


doc = {"apiVersion": 1, "groups": [group("studio-llm", "5m", R), group("studio-llm-lane", "1m", LANE)]}
OUT.write_text(HEADER + yaml.dump(doc, Dumper=IndentedDumper, sort_keys=False, width=1_000_000, allow_unicode=True))
print(f"wrote {OUT} with {len(R)} + {len(LANE)} rules")
