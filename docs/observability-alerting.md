# Sugarkube observability alerting strategy

This is the canonical alerting strategy for Sugarkube. It defines the agreed target architecture,
routing policy, alert inventory, and rollout/drill plan for turning the staging observability stack
described in [`docs/observability-design.md`](./observability-design.md) and
[`docs/observability-operations.md`](./observability-operations.md) into something that actually pages
a human. The secret-file-backed synthetic Alertmanager → PagerDuty path has now been manually proven
through fire, phone receipt, acknowledgement, and resolution. The host-heartbeat timers are installed
on `sugarkube3`, `sugarkube4`, and `sugarkube5`. The watchdog configuration and operator workflows
are repository-ready for staging and production, while their Secret installation, deployment, and
live delivery proof remain post-merge work. The explicitly allowlisted five-alert DSPACE route is
deployed and live-proven in staging. The production routing policy accepts exact production-labelled
DSPACE and Cloudflare alerts but does not claim their separately managed rule sources are deployed.

## 1. Goals and non-goals

### Goals

- Actionable alerts with low noise: every alert that pages has a runbook and a real operator action.
- Phone notifications that can be acknowledged, not just a webhook that fires into the void.
- Detection of individual staging-node failures (a single Pi going down), not just cluster-wide
  symptoms.
- Detection of failure of the monitoring stack itself — if Prometheus or Alertmanager goes down, that
  must not silently mean "no alerts, therefore everything is fine."
- Resolved notifications, so an operator who was paged also finds out when the problem clears.
- Repeatable staging failure drills that prove delivery works before anything routes to production.
- Secret-safe, repository-driven configuration: routing keys and ping URLs never enter Git.

### Non-goals (later stages)

- Production DSPACE and Cloudflare rule-source rollout. Their production routing eligibility does
  not deploy the rules or application telemetry (see
  [`docs/observability-design.md`](./observability-design.md) §13).
- Advanced SLOs, burn-rate alerting, or multi-window error budgets.
- Exhaustive application-level synthetic checks beyond the deployed, bounded DSPACE `/chat`
  producer/consumer contract.

## 2. Chosen target architecture

PagerDuty plus Healthchecks.io is the preferred target architecture:

- Prometheus evaluates in-cluster alerting rules.
- Alertmanager routes an explicit allowlist of tested Sugarkube alerts to PagerDuty. The default
  route stays on the existing no-op `"null"` receiver; only named, reviewed alerts move off it.
- PagerDuty provides push notifications, acknowledgement, escalation policies, and incident history.
- Healthchecks.io supplies an independent dead-man path for failures the in-cluster stack cannot
  reliably report on its own — most importantly, the monitoring stack's own host going down.
- Healthchecks.io notifications also flow to PagerDuty, so the phone workflow stays a single,
  consistent surface regardless of which path detected the problem.

The redundancy is deliberate: if the node hosting Prometheus or Alertmanager goes down, that stack may
be unable to send its own alert about itself. An external heartbeat service that expects a periodic
ping — and pages when the ping stops arriving — is the only mechanism that can catch that failure
mode, because it does not depend on anything running inside the cluster it is watching.

```mermaid
flowchart LR
  subgraph Cluster[Sugarkube k3s cluster]
    Prom[Prometheus] -->|evaluates rules| AM[Alertmanager]
    AM -->|allowlisted alerts, send_resolved| PD[PagerDuty]
  end

  subgraph Nodes[Staging nodes]
    N3[sugarkube3 systemd timer]
    N4[sugarkube4 systemd timer]
    N5[sugarkube5 systemd timer]
    WD[Watchdog: via Prometheus + Alertmanager]
  end

  N3 --> HC[Healthchecks.io]
  N4 --> HC
  N5 --> HC
  WD --> HC
  HC -->|missing ping| PD
  PD --> Phone[Phone: push, ack, escalation]
```

## 3. External heartbeats

Planned checks:

- One host-level heartbeat per staging node — `sugarkube3`, `sugarkube4`, `sugarkube5` — each a
  `systemd` timer running directly on that node, pinging its own dedicated Healthchecks.io check.
- One observability watchdog heartbeat whose successful path traverses Prometheus and Alertmanager
  before reaching Healthchecks.io (for example, a Prometheus rule that is always true, routed through
  Alertmanager to a webhook receiver that pings Healthchecks.io for each Alertmanager notification).
  Alertmanager does not notify on every Prometheus rule evaluation: its `group_wait`,
  `group_interval`, and `repeat_interval` control notification timing. A missed ping means either
  Prometheus stopped evaluating, Alertmanager stopped routing, or the path between them and the
  outside world broke — not that a specific rule fired.

The watchdog route must have an explicit timing contract rather than inheriting the general alert
route. The initial target is a 1-minute rule evaluation interval, `group_wait: 30s`, a watchdog-specific
`group_interval: 1m`, and `repeat_interval: 5m`. Because the repeat interval is an exact multiple of
the group interval, the maximum healthy notification gap after the initial notification is 5 minutes.
Configure the Healthchecks.io check for a 5-minute expected period plus at least 2 minutes of grace,
allowing for delivery jitter without hiding a sustained failure. If these values change, keep
`repeat_interval` an exact multiple of `group_interval`, preserve the invariant that the maximum
healthy notification gap is no longer than the Healthchecks.io period, and update the Alertmanager
timing, Healthchecks.io period/grace, and drill together.

Node heartbeats are host-level `systemd` timers rather than Kubernetes CronJobs deliberately: a
CronJob only proves the k3s control plane can still schedule pods somewhere in the cluster, not that a
particular physical node is powered on and reachable. A `systemd` timer running on the node itself is
the only check that actually proves that node is alive.

Each Healthchecks.io check gets its own unique ping URL. The repository-owned service uses systemd's
`LoadCredential=` support from the Debian Bookworm systemd baseline and a root-owned, mode-`0600`
file. The delivery process reads the runtime credential and supplies it to curl through its config
stdin, so the URL is absent from the unit command, process arguments, status, and normal journal
output. Never commit or transcribe the value.

The three existing **Sugarkube Staging** checks expect a ping every minute and allow two minutes of
grace. A continuously missing node heartbeat should therefore page through the existing
Healthchecks.io → PagerDuty integration after approximately the one-minute period plus two-minute
grace (allowing modest scheduling and delivery jitter).

What each check detects, and does not:

| Check | Detects | Does not detect |
| --- | --- | --- |
| Per-node `systemd` timer (`sugarkube3`/`4`/`5`) | That specific node is powered on, booted, and can reach the internet | Whether k3s, workloads, or Prometheus on that node are healthy |
| Observability watchdog | Prometheus is evaluating rules and Alertmanager is routing them successfully out of the cluster | Which specific in-cluster alert, if any, is currently firing |
| PagerDuty (in-cluster alerts) | Anything an allowlisted Prometheus rule can observe | Total loss of the node hosting Prometheus/Alertmanager itself (that's what the watchdog + node heartbeats are for) |

## 4. PagerDuty routing policy

- Preserve the root/default null receiver at first. Nothing routes to PagerDuty by default.
- Route only explicitly named, reviewed, and tested Sugarkube alerts to PagerDuty — an allowlist, not
  the chart's entire default rule set. Do not forward `kube-prometheus-stack`'s bundled rules
  wholesale before auditing each one individually.
- The deployed staging workload receiver uses `monitoring/alertmanager-pagerduty`
  for actionable alerts. The historical `SugarkubePagerDutyTest` drill proved
  delivery on the shared route; it did not prove incident isolation.
- The staging overlay now defines `SugarkubePagerDutyIsolatedTest` and mounts a
  separate `monitoring/alertmanager-pagerduty-test` Secret. Only the synthetic
  test receiver uses it. The staging workload allowlist, default null receiver,
  Healthchecks watchdog, and production routing are unchanged. The isolated
  path still needs a separately approved rollout and live drill.
- Set `send_resolved: true` on the PagerDuty receiver so incidents auto-resolve when the underlying
  alert clears.
- Define sensible `group_by`, `group_wait`, `group_interval`, and `repeat_interval` values so a single
  incident (e.g. one node flapping) doesn't generate a storm of separate pages.
- Require labels on every routed alert: `severity`, `cluster`, `environment`, and a relevant resource
  identity label (node name, app, namespace, or route as applicable).
- Require a useful `summary`, `description`, and a `runbook_url` annotation on every routed alert —
  no alert reaches PagerDuty without a documented next step.
- Distinguish urgent, paging `severity: critical` alerts from `severity: warning`/informational
  signals; only `critical` alerts should page a phone by default.

## 5. Planned alert inventory

The six additional [staging release gates](observability-dspace-release-gates.md) have a separate
source-only group and exact staging route. This does not establish loaded rules, delivery,
provider traffic, recovery, or production coverage.

This inventory combines deployed DSPACE alerts with later alert-design candidates; the notes state
the current status.

| Alert | Intent | Notes |
| --- | --- | --- |
| Node not ready/down | Detect a staging node going offline | First audit `kube-prometheus-stack`'s bundled `KubeNodeNotReady` rule; reuse it if its semantics/labels fit. Add a narrowly scoped custom rule only if the bundled rule doesn't. Target roughly a 5-minute threshold before paging. |
| `DspaceMetricsTargetDown` | DSPACE's authenticated `ServiceMonitor` target(s) stop being scraped | Complements the node/API-level `PrometheusScrapeDown` signal in [`docs/observability-design.md`](./observability-design.md) §6 with a DSPACE-specific name for routing. |
| `DspaceInstrumentationDown` | DSPACE's own `dspace_instrumentation_up` gauge reports unhealthy | App-reported health, distinct from scrape-target health. |
| `DspaceMixedBuildRevisions` | DSPACE pods in a release are running more than one build revision at once | Signals a stuck or partial rollout. |
| `PublicEndpointDown` | A blackbox probe's `probe_success` is 0 | Reuses the signal already defined in [`docs/observability-design.md`](./observability-design.md) §6/§11. |
| `PublicProbeMissing` | An expected blackbox probe target has no recent data at all (distinct from a probe that ran and failed) | Matches the "missing probe data" state already surfaced in the staging dashboard's availability summary panel. |
| `TLSExpiringSoon` | `probe_ssl_earliest_cert_expiry` crosses a warning/critical threshold | Reuses the signal already defined in [`docs/observability-design.md`](./observability-design.md) §6. |
| `DspaceChatSyntheticFailed` | An isolated, non-mutating `/chat` result fails or becomes stale | Deployed in staging with a five-minute producer pinned to DSPACE runner revision `92dad0cba4414aa111fd78bf03607c0aacc4043e`; live-proven in the owner-scoped #2329 drill. |

## 6. Rollout and drill plan

A safe, phased sequence — each step depends on the previous one succeeding:

1. Establish PagerDuty and Healthchecks.io accounts and integrations manually (outside this repo).
2. Deploy and verify the repository's secret-safe receiver foundation (`routing_key_file`, no inline
   secrets); the root remains the null receiver and only the synthetic test is allowlisted.
3. **Proven:** manually fire the synthetic PagerDuty test alert, receive and acknowledge the phone
   incident, resolve the alert, and observe resolution after Alertmanager's expected default
   resolution delay (about five minutes).
4. Maintain the installed external node heartbeats on `sugarkube3`, `sugarkube4`, and `sugarkube5`,
   and complete their node-power-off drill. Deploy and verify the repository-ready observability
   watchdog in a post-merge rollout.
   Confirm the watchdog's dedicated Alertmanager timing and the Healthchecks.io period/grace match
   the contract in §3; observe multiple repeat notifications before declaring the path healthy.
5. Audit the existing `kube-prometheus-stack` bundled node rules (starting with `KubeNodeNotReady`).
6. Enable the node-down route in Alertmanager's allowlist.
7. Identify which staging nodes currently host Prometheus and Alertmanager.
8. Power down a *different* staging node first — never the one hosting Prometheus/Alertmanager for
   the first drill.
9. Confirm the full path: the alert fires, the phone receives it, it can be acknowledged, the node
   recovers, and a resolved notification arrives.
10. Only after that external-redundancy path is proven, intentionally power down the node hosting
    Prometheus/Alertmanager and confirm Healthchecks.io — not PagerDuty via Alertmanager — detects the
    missing heartbeat and still reaches a phone.
11. Drill the watchdog timing separately: stop its Alertmanager receiver immediately after a
    successful ping and confirm Healthchecks.io declares it late after the 5-minute period plus grace,
    then restore it and confirm the next notification recovers the check. Record observed notification
    gaps and detection latency; fail the drill if a healthy gap exceeds the configured period.
12. Add custom application and blackbox alerts one at a time, each with its own drill before the next
    is added.

The DSPACE release-integrity staging work was completed as an independent track; it did not depend
on completing the outstanding node, watchdog, or other application-alert work in steps 4–12. That
track installed and scheduled the reviewed, immutable external `/chat` smoke runner, then executed
and exactly cleaned up the bounded staging drill in the
[release-integrity runbook](./observability-dspace-release-integrity.md).

Rollback and noise control:

- Any alert that pages without a clear operator action gets removed from the PagerDuty allowlist
  immediately, not silenced indefinitely — a silenced-but-still-allowlisted alert is easy to forget.
- Prefer narrowing a noisy rule's threshold or window over routing it to a lower urgency; if neither
  fixes it within a reasonable time, pull it from the allowlist and revisit later.
- Each drill step should be individually reversible: routing changes are additive to the allowlist, so
  removing one alert's route never affects the others.

## 7. Alternatives considered

- **PagerDuty alone** — lacks an independent dead-man path. If the node running Prometheus/
  Alertmanager goes down, PagerDuty never hears about it, because nothing is left to tell it.
- **Better Stack** — could provide a more consolidated hosted alternative (uptime monitoring plus
  incident management in one product), but wasn't chosen as the initial direction; worth revisiting if
  PagerDuty + Healthchecks.io proves awkward to operate.
- **Pushover** — lighter-weight and cheaper than PagerDuty. Its emergency-priority notifications can
  retry until acknowledged and expose receipt and callback state, but it does not provide the chosen
  PagerDuty-style on-call scheduling, escalation-policy, and incident-management-history workflow.
- **Self-hosted Healthchecks** — would reduce the external dependency, but if hosted on the same
  cluster it's meant to watch, it loses the independence that makes an external dead-man switch
  useful in the first place.

PagerDuty plus an externally hosted Healthchecks.io is the preferred initial direction because it is
the only combination here that gives both an acknowledgeable phone workflow *and* a dead-man path that
survives the monitoring stack's own node going down. Nothing about this preference implies any part of
the broader architecture is deployed; see the rollout plan and status below for the components that
are explicitly verified, including the staging DSPACE route.

## 8. Status and dependencies

- The five canonical DSPACE rules, route, dashboard section, and bounded consumer are deployed in
  staging. The five-minute producer is enabled and pinned to the DSPACE #4806 runner revision;
  Prometheus ingests both fresh bounded series. All five alerts are healthy and inactive in steady
  state, and the owner-scoped #2329 drill proved firing, PagerDuty delivery and acknowledgement,
  resolution, and exact cleanup for three of them. See the
  [sanitized verification record](./observability-dspace-release-integrity.md#sanitized-staging-verification-record).
- Shallow public-endpoint blackbox monitoring (`PublicEndpointDown`, `PublicProbeMissing`,
  `TLSExpiringSoon`) is already live in staging today, independently of that dependency — see
  [`docs/observability-blackbox.md`](./observability-blackbox.md).
- The synthetic Alertmanager → PagerDuty fire/acknowledge/resolve drill succeeded, including the
  expected roughly five-minute Alertmanager resolution delay.
- Per-node heartbeat timers are installed on `sugarkube3`, `sugarkube4`, and `sugarkube5`; their
  node-power-off drill remains outstanding. The watchdog configuration and workflows are
  repository-ready too, but its Secret
  installation, Helm deployment, live Last Ping confirmation, and PagerDuty failure/recovery drill
  remain post-merge. `KubeNodeNotReady` routing and other application alerts remain later work.

## Staging and production observability watchdog delivery

The repository-ready staging and production dead-man paths are distinct from the per-node heartbeat: Prometheus
continuously fires `SugarkubeObservabilityWatchdog`, Alertmanager sends it to a Healthchecks
`url_file` receiver, and the external Healthchecks-to-PagerDuty integration detects missing
deliveries. Ordinary Prometheus alerts still reach the null receiver unless explicitly allowlisted; the existing exact
synthetic PagerDuty route is unchanged. External endpoint probes test public HTTP/TLS reachability,
not Prometheus/Alertmanager delivery, while node heartbeats test individual physical hosts. See the
[watchdog operations runbook](./observability-operations.md#observability-watchdog) for the five-minute
period, two-minute grace, installation, drill, recovery, and rollback checkpoints.
