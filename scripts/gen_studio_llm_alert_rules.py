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

# uid, title, expr (an expression that is > 0 / true when bad), for, severity, summary, description, noDataState[, node label]
#
# Report-based rules (6-hourly). Rules that make sense on BOTH nodes aggregate `by (node)`: one instance per node, and {{ $labels.node }} in the
# text. Rules that only make sense on Studio 1 select node="studio-1" and carry the label: Studio 2 is taken down by the rig-first guard on
# purpose, so every rig cycle is a model reload, a cold cache, and a window with almost no traffic - reload / cache / wait / decode alerts there
# would be noise. Liveness of both nodes is the studio-llm-lane group below, not these.
MAC = "(studio-1 = macstudio-m4-1, studio-2 = macstudio-m4-2)"
R = [
    (
        f"studio_llm_report_stale_{node.replace('-', '_')}",
        f"{node.replace('studio-', 'Studio ')} local lane report has stopped updating",
        f'(time() - max(hermes_local_lane_report_timestamp_seconds{{node="{node}"}}) > bool 32400) or '
        f'absent_over_time(hermes_local_lane_report_timestamp_seconds{{node="{node}"}}[10h])',
        "30m",
        "warning",
        f"The {node.replace('studio-', 'Studio ')} local-lane report is more than 9 hours old (it runs every 6 h)",
        f"hermes_local_lane_report_timestamp_seconds{{node=\"{node}\"}} is older than 9 h or missing. The cron job 'local-lane-report' on "
        f"amd-workstation (script ~/.hermes/scripts/local_lane_report.py) has stopped, or it cannot read {host} over ssh. "
        "Every report-based alert for this node is blind while this fires.",
        "OK",
        node,
    )
    for node, host in (("studio-1", "macstudio-m4-1"), ("studio-2", "macstudio-m4-2"))
] + [
    (
        "studio_llm_server_errors",
        "Local lane is returning server errors",
        "max by (node) (hermes_local_lane_http_500_6h) > bool 5",
        "0s",
        "warning",
        "More than 5 server errors from the {{ $labels.node }} local lane in the last 6 h",
        "Fork: >5 HTTP 500s in the log (a client sending something the server rejects, historically reasoning_effort "
        "'medium'/'max', or the server failing: Metal out of memory, APC admission). Exo: >5 ErrorChunk events from exo "
        "/metrics (exo_generation_requests_total / exo_chunk_events_total{kind=ErrorChunk}); exo writes no HTTP access "
        f"log. Check ~/Library/Logs/studio-llm.log on the Mac behind {{{{ $labels.node }}}} {MAC}"
        ". Exo also writes its own debug log at ~/.exo/exo_log/exo.log.",
        "OK",
    ),
    (
        "studio_llm_model_refused",
        "A client asked the local lane for a model it does not serve",
        "max by (node) (hermes_local_lane_http_404_6h) > bool 0",
        "0s",
        "warning",
        "HTTP 404 model_not_found from the pinned {{ $labels.node }} local lane",
        "Fork (MLX_VLM_PIN_MODEL) only: a client is still configured with a different model name, so its calls fail "
        "and fall back to cloud. Find it with: grep -a ' 404 ' ~/Library/Logs/studio-llm.log on the Mac behind "
        f"{{{{ $labels.node }}}} {MAC} (client IP) and fix its model name. Exo does not log HTTP access lines and has no "
        "404 counter, so this rule has no data on the exo backend; verify clients against GET /v1/models.",
        "OK",
    ),
    (
        "studio_llm_reload",
        "Local lane reloaded its model unexpectedly",
        'max by (node) (hermes_local_lane_model_reloads_6h{node="studio-1"}) > bool 2',
        "0s",
        "warning",
        "More than two model loads in the last 6 h",
        "Each load is ~20-70 s of downtime. A planned deploy adds one. Several mean crashes, a watchdog restart loop, or "
        "clients requesting other models on an unpinned server. Fork counts 'Loading model' log lines; exo counts "
        "'warming up inference for instance' log lines, or, since it loads its models on request, only models that went down by themselves "
        "('Residency: went down' lines). (Studio 1 only: every rig cycle on Studio 2 is a reload by design.)",
        "OK",
        "studio-1",
    ),
    (
        "studio_llm_cache_misses",
        "Local lane prefix cache is not helping real traffic",
        '(max by (node) (hermes_local_lane_cache_continuations_6h{node="studio-1"}) >= bool 20) * '
        '(max by (node) (hermes_local_lane_cache_hit_ratio_6h{node="studio-1"}) < bool 0.6)',
        "6h",
        "warning",
        "Under 60% of tool-loop turns are served from the prefix cache",
        "Fork: each miss re-reads 15-60K tokens (13-50 s); causes seen: snapshot slots evicted by tiny requests "
        "(APC_EXACT_MIN_TOKENS), too few slots (APC_CHECKPOINT_ENTRIES), more than ~3 concurrent conversations on one node "
        "(measured on Studio 2: 4 children gave a 23% hit rate, 2 gave 95%), or a prompt prefix that changes between "
        "turns. Check the volatile tier in agent/system_prompt.py. Exo: the ratio is (partial+exact)/all completed "
        "requests from exo_prefix_cache_hits_total{hit_kind}, and the denominator is all classified requests (exo has no "
        "continuation detector) - treat the threshold as provisional until live exo data exists. (Studio 1 only.)",
        "OK",
        "studio-1",
    ),
    (
        "studio_llm_interactive_wait",
        "A user's request waited for a slot on the local lane",
        '(max by (node) (hermes_local_lane_interactive_wait_seconds_6h{quantile="0.9",node="studio-1"}) > 20) and on(node) '
        '(max by (node) (hermes_local_lane_interactive_requests_6h{node="studio-1"}) >= 5)',
        "1h",
        "warning",
        "Streaming (user) requests are waiting more than 20 s for a slot (p90, last 6 h)",
        "Fork only: every slot is held by something else. The server runs user sessions (stream=True) ahead of background "
        "jobs (stream=False) and keeps one slot free for them (MLX_VLM_INTERACTIVE_RESERVE=1), so a long wait means "
        "several user sessions at once, or the lane is running a build without the priority patch. Check class= and "
        "queue_wait= on the 'Prefill started' lines in ~/Library/Logs/studio-llm.log on macstudio-m4-1. Exo does not "
        "expose per-request queue wait or class counts (no interactive_wait_seconds/interactive_requests series), so "
        "this rule is silent on exo; use queue_deferrals in the lane report as a contention signal. (Studio 1 only.)",
        "OK",
        "studio-1",
    ),
    (
        "studio_llm_slow_decode",
        "Local lane decode is slow",
        '(max by (node) (hermes_local_lane_decode_tok_s{quantile="0.5",node="studio-1"}) < bool 30)',
        "6h",
        "warning",
        "Median decode on the local lane is under 30 tok/s",
        "Measured healthy on the fork: ~75 tok/s on code with one session, ~33-41 tok/s with three decoding. Under 30 at "
        "the median means contention (long prefills, more than 3 sessions) or MTP not drafting. Fork stats come from "
        "'Decode completed' log lines (>=150 tokens); exo stats are the exo_generation_tps histogram p50 over the report "
        "window (Qwen4's completions only, coarse buckets) - see the lane report. Verify with the lane report. (Studio 1 only.)",
        "OK",
        "studio-1",
    ),
    (
        "studio_llm_disk_low",
        "A Studio model disk is almost full",
        "max by (node) (hermes_local_lane_disk_free_gb) < bool 25",
        "30m",
        "warning",
        "Under 25 GB free on {{ $labels.node }}",
        "A model is 62 GB. A stray download or a new release venv can fill the disk and break a restart. Free space (old weights under "
        f"~/.exo/models) before the next deploy. Mac behind {{{{ $labels.node }}}} {MAC}.",
        "OK",
    ),
    (
        "studio_llm_swapping",
        "A Studio is swapping",
        "(max by (node) (hermes_local_lane_swap_used_mb) > bool 4096) unless on(node) (max by (node) (hermes_lane_probe_lane_held) >= 1)",
        "1h",
        "warning",
        "More than 4 GB of swap in use on {{ $labels.node }}",
        "The lane (62 GB weights + 16 GB prefix cache + KV) should not swap on a 128 GB Mac. Something else is using memory. Muted while a "
        "rig hold is set: a game rig legitimately uses the memory the lane gave up.",
        "OK",
    ),
    (
        "studio_llm_aux_not_local",
        "A local aux task is mostly running on cloud",
        '(sum by (task) (hermes_local_lane_task_calls{where="cloud"}) > bool 10) * (sum by (task) (hermes_local_lane_task_calls{where="cloud"}) '
        '> bool sum by (task) (hermes_local_lane_task_calls{where="local"})) '
        'unless on() (avg_over_time(hermes_lane_probe_exo_guest_loaded{node="studio-1"}[24h]) > 0.25)',
        "12h",
        "warning",
        "A task configured for the local lane ran mostly on cloud",
        "background_review, memory_extraction or session_search is routed to studio-mlx, but over half of its recent calls went to cloud: "
        "errors on the local call (see studio_llm_server_errors) or a config that points elsewhere. Muted when DeepSeek had the Studios for "
        "more than a quarter of the day: these calls go to the cloud then on purpose.",
        "OK",
    ),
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
            ("The probe has reported no ready model on every poll for 5 minutes (fork: /health model_ready=0; exo: its residency "
             "controller has stopped, or no model serves and none is being loaded: curl http://192.168.86.77:52600/residency), and "
             "neither a rig hold nor hold-local-llm is set, so this is "
             f"not a game rig and not a manual stop. Hermes falls back to cloud, so nothing is broken for the user. See ~/Library/Logs/"
             f"studio-llm.log on {host}; the watchdog should have restarted it within 5 minutes."
             + (" A rig that starts takes the lane down on purpose (that is muted here): before restarting anything check `ls ~/.exo/rig-hold` on "
                f"{host}, and never start the server by hand next to a running rig. Redeploy: ansible-playbook ansible/deploy_studio_llm.yml "
                f"--limit {node}." if guard else
                f" Redeploy/rollback: ansible-playbook ansible/deploy_studio_llm.yml --limit {node} -e studio_llm_do_restart=true.")),
            "OK", node))
        out.append((
            f"studio_lane_cap_refusal_storm_{n}", f"{pretty} admission-cap refusal storm",
            f"sum_over_time((rate(hermes_lane_probe_admission_refused_total{sel}[2m]) * 60 >= bool 5)[5m:1m]) >= bool 3",
            "0s", "warning", f"{pretty} is refusing >= 5 requests/min for >= 3 of the last 5 minutes",
            f"Fork only: AdmissionMiddleware on {host} has refused >= 5 normal/background requests per minute in at least 3 of the last 5 "
            "minutes. Healthy burst overflow finishes in ~10-15 s (1-2 minutes); sustained refusals mean broken fallback retries or heavy "
            "over-capacity "
            "fanout. Check: grep -a 'Admission refused:' ~/Library/Logs/studio-llm.log on " + host + " and ~/.hermes/logs/agent.log. "
            "Exo has no admission-refusal middleware (it defers work at EXO_MAX_CONCURRENT_REQUESTS and the probe reports "
            "admission_refused_total=0), so this rule never fires on exo; use hermes_local_lane_queue_deferrals_6h as the contention signal.",
            "OK", node))
        out.append((
            f"studio_lane_at_cap_wedged_{n}", f"{pretty} lane wedged at admission cap",
            f"(max by (node) (hermes_lane_probe_admission_cap{sel}) > bool 0) * "
            f"(max by (node) (hermes_lane_probe_in_flight{sel}) >= bool max by (node) (hermes_lane_probe_admission_cap{sel})) * "
            f"(max by (node) (hermes_lane_probe_last_completed_age_seconds{sel}) >= bool 600) * "
            f"(max by (node) (hermes_lane_probe_up{sel}) > bool 0)",
            "2m", "warning", f"{pretty} has been at its admission cap with no completed request for 10+ minutes",
            f"in_flight >= admission_cap on {host} and no completed request has been seen for >= 10 minutes while the model says ready. "
            "Fork: in_flight is the latest logged in_flight, admission_cap is MLX_VLM_ADMISSION_MAX_INFLIGHT, last_completed is the age of the "
            "last 'Request completed' log line. Exo: in_flight is the count of Pending/Running generation tasks in /state, admission_cap is "
            "EXO_MAX_CONCURRENT_REQUESTS, last_completed is the age of the last exo_generation_requests_total advance observed by the probe "
            f"(resets when the exo process restarts). Check ~/Library/Logs/studio-llm.log on {host} (and ~/.exo/exo_log/exo.log on exo).",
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
            "'pkill -f \"mlx_vlm.server.*52600\"; pkill -f \"[-]m exo .*--api-port 52600\"' (a lane server only, never a rig process), then check the guard.",
            "OK", node))
    # exo loads and unloads its models on request (GET /residency): what its controller could not do, and a pause nobody ended
    out.append((
        "studio_residency_gave_up", "exo gave something up: a model, or the other Studio",
        'max(increase(hermes_lane_probe_exo_residency_alerts_total{node="studio-1"}[15m])) > bool 0',
        "0s", "warning", "exo's residency controller has raised an alert in the last 15 minutes",
        "A load failed twice (it waits before the next try, up to an hour), a model's process can't be stopped, a model keeps crashing, or the models "
        "were swapped more than 6 times within an hour (no swap for 15 minutes then). Or 'lost a device': nothing came from Studio 2 over any network for "
        "20 s and its exo hadn't stopped (Qwen4 is whole on Studio 1 then, until it is back); or 'the link doesn't run over thunderbolt': for a minute, or "
        "again and again (everything works meanwhile, over the LAN or Tailscale; 'links' in the answer below says why). Meanwhile Qwen4 serves if it can, and "
        "calls for the other model fall back to the cloud. A game on Studio 2 and a model that made room for the other one don't raise this. What happened: "
        "curl -s http://192.168.86.77:52600/residency (the end of 'log'), or grep 'RESIDENCY ALERT' ~/Library/Logs/studio-llm.log on macstudio-m4-1.",
        "OK", None))
    out.append((
        "studio_residency_whole", "Qwen4 has been on one Studio for hours though both are free",
        'max(min_over_time(hermes_lane_probe_exo_home_whole_seconds{node="studio-1"}[10m])) > bool 36000',
        "5m", "warning", "Qwen4 has run whole on Studio 1 for more than 10 hours, with Studio 2 in the cluster and no DeepSeek loaded",
        "It should be split over both by then (that takes ten quiet minutes, and five after four hours), for the memory and the longer context. "
        "It serves meanwhile. Why not: curl -s http://192.168.86.77:52600/residency | jq .homeForm: byHand (somebody set the form: "
        "curl -X POST http://192.168.86.77:52600/residency/form/auto), splitProblem (the Thunderbolt cable, or memory on Studio 2), splitFailures "
        "(loads that failed; 'log' in the same answer says how).",
        "OK", None))
    out.append((
        "studio_residency_paused", "exo's loading of models has been paused for hours",
        'max(min_over_time(hermes_lane_probe_exo_residency_paused{node="studio-1"}[2h])) > bool 0',
        "5m", "warning", "Somebody paused exo's residency controller more than 2 hours ago",
        "While it is paused exo loads and unloads nothing: DeepSeek can't be had, and a model that crashes stays away. If the work is done: "
        "curl -X POST http://192.168.86.77:52600/residency/resume",
        "OK", None))
    out.append((
        "studio_lane_broken_fallback", "Hermes delegation fallback config has unusable routes",
        "max(hermes_lane_probe_broken_fallback_warnings_15m) > bool 0",
        "0s", "warning", "A Hermes delegation role declared fallback_providers with no usable routes in the last 15 min",
        "~/.hermes/logs/agent.log logged 'fallback_providers has no usable routes' (typically a bare string entry instead of a "
        "{provider, model} dict). Fix the profile's config.yaml so overflow does not die on 503 at_capacity.",
        "OK", None))
    out.append((
        "studio_lane_at_capacity_terminal_failure", "A delegated child died on Studio at_capacity",
        "max(hermes_lane_probe_at_capacity_failures_15m) > bool 0",
        "0s", "warning", "At least one delegated child failed terminally with HTTP 503 at_capacity in the last 15 min",
        "A delegated subagent under ~/.hermes/cache/delegation/live/ failed with error at_capacity instead of falling back to cloud. "
        "Inspect the failing task-*.log and that role's fallback_providers chain.",
        "OK", None))
    return out


LANE = lane_rules()

HEADER = """# Local inference lane alerts (Studio 1 and Studio 2, Qwen4 on :52600; fork or exo backend).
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


# Grafana does not delete a provisioned alert rule just because it left the file; it needs an explicit deleteRules entry (idempotent).
# studio_llm_down read the 6-hourly report, which cannot tell a rig taking Studio 2 down on purpose from a crash (replaced by
# studio_lane_down_<node>); studio_llm_report_stale became one rule per node.
RETIRED = ["studio_llm_down", "studio_llm_report_stale"]

doc = {
    "apiVersion": 1,
    "deleteRules": [{"orgId": 1, "uid": uid} for uid in RETIRED],
    "groups": [group("studio-llm", "5m", R), group("studio-llm-lane", "1m", LANE)],
}
OUT.write_text(HEADER + yaml.dump(doc, Dumper=IndentedDumper, sort_keys=False, width=1_000_000, allow_unicode=True))
print(f"wrote {OUT} with {len(R)} + {len(LANE)} rules")
