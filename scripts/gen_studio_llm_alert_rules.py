#!/usr/bin/env python3
"""Generate ansible/roles/grafana/files/alerting_rules_studio_llm.yml (Grafana unified-alerting provisioning).

Metrics come from ~/.hermes/scripts/local_lane_report.py on amd-workstation (node_exporter textfile
hermes_local_lane.prom, refreshed every 6 h), plus the standard node_exporter textfile staleness metric.
Per the standing rule, alerts originate in Grafana; the collector only writes metrics.

Run:  python3 scripts/gen_studio_llm_alert_rules.py  (rewrites the YAML; commit both)
"""
import pathlib, textwrap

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

HEAD = """# Local inference lane (Studio 1, Qwen4 + the adurham/mlx-vlm fork) alerts.
# Generated by scripts/gen_studio_llm_alert_rules.py; edit the generator, not this file.
# Source metrics: ~/.hermes/scripts/local_lane_report.py on amd-workstation -> node_exporter textfile -> VictoriaMetrics.
apiVersion: 1
groups:
- orgId: 1
  name: studio-llm
  folder: Infrastructure
  interval: 5m
  rules:
"""

def rule(uid, title, expr, for_, sev, summary, desc, nodata):
    q = lambda s: "'" + s.replace("'", "''") + "'"
    return textwrap.dedent(f"""\
      - uid: {uid}
        title: {q(title)}
        condition: C
        data:
        - refId: A
          relativeTimeRange:
            from: 600
            to: 0
          datasourceUid: victoriametrics
          model:
            datasource:
              type: prometheus
              uid: victoriametrics
            editorMode: code
            expr: {q(expr)}
            instant: true
            intervalMs: 1000
            maxDataPoints: 43200
            range: false
            refId: A
        - refId: C
          datasourceUid: __expr__
          model:
            conditions:
            - evaluator:
                params:
                - 0
                type: gt
              operator:
                type: and
              query:
                params:
                - A
              reducer:
                type: last
                params: []
              type: query
            datasource:
              name: Expression
              type: __expr__
              uid: __expr__
            expression: A
            intervalMs: 1000
            maxDataPoints: 43200
            refId: C
            type: threshold
        noDataState: {nodata}
        execErrState: Error
        for: {for_}
        annotations:
          summary: {q(summary)}
          description: {q(desc)}
        labels:
          severity: {sev}
          lane: studio-llm
        isPaused: false
""")

def indent(block, n=2):
    return "".join((" " * n + l if l.strip() else l) for l in block.splitlines(True))

OUT.write_text(HEAD + "".join(indent(rule(*r)) for r in R))
print(f"wrote {OUT} with {len(R)} rules")
