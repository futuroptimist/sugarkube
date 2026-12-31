# Observability operations runbook

For token.place application-metrics OOM and quota-exhaustion classification, exact-target pauses,
ordered recovery, and the prepared non-production drill, see the
[token.place incident runbooks](tokenplace-incident-runbooks.md).

This runbook covers the staging and production observability lifecycles. It is intentionally
non-Flux: operators use guarded Helm commands from this repository, with the chart version and
full values chain committed in Git. The production core stack has live acceptance evidence, and its
Alertmanager policy makes exact production-labelled DSPACE and Cloudflare alerts eligible for
PagerDuty delivery. The rule sources and application integrations that could produce those alerts
remain separately deployed and are not claimed by that routing policy. Authenticated DSPACE metrics are
supported separately on the existing application 3.0.1/chart 3.0.2 coordinates; this repository
change alone does not deploy them or promote a release. Follow the
[DSPACE production procedure](apps/dspace.md#production-authenticated-metrics-at-the-existing-release).

## Canonical sources

- Chart version: `platform/observability/helm/kube-prometheus-stack.version` (`87.19.0`).
- Common values: `platform/observability/helm/kube-prometheus-stack.values.common.yaml`.
- Staging overrides: `clusters/staging/observability/kube-prometheus-stack.values.yaml`.
- Production overrides: `clusters/prod/observability/kube-prometheus-stack.values.yaml`.
- Canonical DSPACE rules: `platform/observability/rules/dspace-release-integrity.yaml`.
- Additional staging-only DSPACE release gates: `platform/observability/rules/dspace-release-gates-staging.yaml`;
  [source qualification and limitations](observability-dspace-release-gates.md).
  The six class thresholds and separate exact route require their own approved rollout and
  live alert/recovery evidence; the historical five-rule staging qualification remains separate.
- Authoritative dashboard template:
  `platform/observability/dashboards/sugarkube-observability.template.json`.
- Deterministic generator: `scripts/generate_observability_dashboards.py`.
- Generated staging artifact:
  `clusters/staging/observability/dashboards/sugarkube-staging-observability.json`.
- Generated production artifact:
  `clusters/prod/observability/dashboards/sugarkube-prod-observability.json`.
- Helper: `scripts/observability_helm.sh` through `just observability-*` recipes.
- Alert delivery, routing, and drill strategy: [`docs/observability-alerting.md`](observability-alerting.md).
- DSPACE release-integrity triage and focused drills:
  [`docs/observability-dspace-release-integrity.md`](observability-dspace-release-integrity.md).
- Canonical staging node inventory: `clusters/staging/nodes.txt`.
- Host-heartbeat helper and assets: `scripts/observability_node_heartbeat.sh`,
  `scripts/sugarkube-node-heartbeat`, and `scripts/systemd/sugarkube-node-heartbeat.*`.

The dashboard is owned by Sugarkube and provisioned by the pinned Grafana
subchart. Every render, install, and upgrade passes the same standalone JSON
with Helm `--set-file`; the provider mounts it under
`/var/lib/grafana/dashboards/sugarkube`. The helper selects exactly one environment
dashboard: **Sugarkube Staging
Observability** (`sugarkube-staging-observability`) or **Sugarkube Production
Observability** (`sugarkube-prod-observability`). Grafana's chart-rendered
Prometheus datasource has stable UID `prometheus`, which both dashboards
reference directly.

Both environment artifacts intentionally share the same 11-row, 64-object panel layout. Regenerate
rather than hand-editing either artifact:

```bash
python3 scripts/generate_observability_dashboards.py --write
python3 scripts/generate_observability_dashboards.py --check
```

Their panel arrays differ only where `${PRIMARY_PROVIDER}` is substituted: staging uses the metric
label `tokenplace`, while production uses `openai`. Otherwise, only the UID, title, environment tag,
hidden `environment` constant, and hidden `cluster` constant differ. The visible `app` and `route`
selectors have the same `All = .*` shape in both profiles. The validator compares each artifact to
the authoritative template and rejects one-sided title, query, visualization, transformation,
target-mode, ID, order, or grid drift.

The staging and repository-ready production blackbox lifecycle is documented in
[blackbox monitoring](observability-blackbox.md). That guarded lifecycle
exclusively owns each environment’s narrowly scoped Prometheus-to-exporter
NetworkPolicy; it is not part of an active Flux or cluster Kustomize graph.
The observed live baseline had no monitoring default-deny or
`allow-monitoring-ingress` policy. The blackbox policy therefore selects only
the exporter and isolates only ingress to it, allowing the canonical Prometheus
pods to reach TCP 9115. The former egress policy selected Prometheus and was
unsafe because that selection isolated every Prometheus egress path, including
DNS, while permitting only exporter traffic. The corrected policy leaves
Prometheus DNS and all other egress unaffected. The exporter remains
ClusterIP-only.

The old Flux/Longhorn files under `platform/observability/*.yaml` and `clusters/*/patches/kube-prometheus-stack-values.yaml` are inactive, unvalidated future/legacy configuration. They are deliberately absent from the platform resources and cluster overlay patches, so Flux does not reconcile the manually managed release. They must not be applied to staging or production as currently written, and operators must not combine Flux and manual Helm lifecycle paths for the same `kube-prometheus-stack` release.

## Prerequisites

- A working staging kubeconfig whose current context is `sugar-staging`.
- `kubectl`, `helm`, `python3`, and `just` installed locally.
- The `prometheus-community` Helm repository reachable for rendering/install/upgrade.
- Namespace `monitoring` may be absent before a fresh install; the install recipe creates it.
- Operator-managed Grafana admin Secret exists before Grafana starts:
  - Secret name: `grafana-admin-credentials`.
  - Username key: `admin-user`.
  - Password key: `admin-password`.

Never put example credentials or plaintext Secret data in commands, logs, docs, commits, or PRs.

## Production core-stack foundation

Read-only discovery on 2026-08-08 at merge SHA
`b650f760ffaeaa6f6d820bb2f4f99bf897b6854d` found context `sugar-prod`, identity
`env=prod` / `cluster=sugar`, and Ready nodes `sugarkube0`, `sugarkube1`, and
`sugarkube2`. Each node had four CPUs, about 8 GiB allocatable memory, and ample
local storage. The default `local-path` StorageClass used
`WaitForFirstConsumer`, did not allow expansion, and there were no PVs or PVCs.
The `monitoring` namespace, observability releases, and `monitoring.coreos.com`
APIs/CRDs were absent. No production application-metrics or blackbox lifecycle
was verified, and current application releases predate the staging metrics integrations.

The shared staging and production desired state is one Prometheus replica with
`90d` retention and a `100GB` retention-size limit, backed by one `128Gi`
ReadWriteOnce PVC using `local-path`. The baseline also runs one Alertmanager
replica; production keeps a null default while exact reviewed DSPACE, Cloudflare, and synthetic-test
label sets are eligible for PagerDuty and the observability watchdog routes to Healthchecks.io.
These routes define policy, not rule deployment: production DSPACE and Cloudflare rule sources and
their application telemetry must be deployed and verified separately. The common values
file is authoritative for retention and storage, while environment overlays
continue to contain only environment-specific differences.

### Retention sizing and local-path migration boundary

The sizing review dated **2026-08-25** measured the following:

| Environment | PV-host capacity | Available | Block growth | Projected 90-day steady state | Backing requirement (25% growth + 20% compaction reserve) | Sample-formula range |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Staging | 467.9 GiB | 395.9 GiB | 0.61 GiB/day | 55.1 GiB | 86.1 GiB | 48.1–96.1 GiB |
| Production | 937.3 GiB | 872.1 GiB | 0.55 GiB/day | 49.6 GiB | 77.5 GiB | 43.5–87.0 GiB |

Time-retention deletions occurred in both environments; size-retention deletions
were zero. Prometheus [defines retention-size suffixes as powers of
two](https://prometheus.io/docs/prometheus/latest/storage/) (`1KB = 1024B`), so
its `100GB` cap means `100GiB`. It exceeds the `96.1GiB` modeled upper bound and
leaves `28GiB`, or 21.875% of the `128Gi` request, outside the cap for the WAL,
head chunks, and compaction.

Prometheus 3.13 receives this policy through its loaded configuration rather
than deprecated StatefulSet command-line flags. `observability-verify` therefore
uses the read-only Kubernetes API service proxy to check the loaded time and
size retention, successful configuration reload state, and the authoritative
runtime byte-limit metric. Size values are compared semantically, so the Helm
contract's `100GB` and Prometheus's `100GiB` both mean `107374182400` bytes.

Each cluster has one Prometheus replica and one local-path PV. That PV is a
directory on **one node**; capacity is neither pooled across nodes nor
replicated. The PVC's `128Gi` request records desired capacity in Kubernetes,
but `rancher.io/local-path` does not enforce that directory limit: the selected
node's backing filesystem remains the physical limit. The StorageClass uses
`WaitForFirstConsumer` and has expansion unset/false.

Existing Bound claims still request `20Gi`. They cannot be expanded to `128Gi`
by a normal values-only Helm upgrade. The lifecycle preflight therefore permits
a fresh install or an already-converged Bound `128Gi` RWO/local-path claim, but
fails closed with `PVC migration required` for the existing claim, any mismatch,
or incomplete discovery. It never changes a PVC or PV. **Do not use a
values-only upgrade to force an in-place resize.** Repository desired state is
not evidence that either live claim has migrated.

A later, explicitly authorized operator migration must proceed staging first:

1. Confirm backups/recovery requirements, current PV node placement, Prometheus
   health, filesystem headroom, and an approved outage or data-migration plan.
2. Stop at the preflight diagnostic and record the claim, PV, StorageClass, and
   node; do not bypass it or ask Helm to resize the Bound claim.
3. Under a separate change authorization, perform the chosen controlled PVC
   recreation or migration using the approved data-preservation procedure.
4. Reconcile the chart only after the replacement staging claim requests
   `128Gi` and preserves the single-replica, RWO, local-path placement contract.
5. Verify staging, observe it through an agreed soak period, and obtain separate
   production authorization before repeating the controlled procedure there.
6. After each migration, verify Prometheus health; effective `90d` and `100GB`
   flags; the `128Gi` PVC request; unchanged PV placement contract; backing
   filesystem headroom; and retained-history age growing beyond seven days.

Production live actions require an explicit kubeconfig and the `sugar-prod`
context; do not run the node-local staging kubeconfig recipe on `sugarkube3`:

```bash
export KUBECONFIG="$HOME/.kube/config-sugarkube-prod"
test "$(kubectl config current-context)" = sugar-prod
python3 scripts/cluster_identity.py assert --kubeconfig "$KUBECONFIG" --env prod
```

The checked-in production Grafana Secret declaration and the example age
recipient are scaffolding, not deployable live ciphertext. **Do not decrypt or
apply that file.** Also do not reconcile the full production overlay: it
contains observability resources whose CRDs do not exist until the core stack
is installed.

Generate and retain the production credentials in the operator's password
manager. Enter them only through the guarded hidden-TTY lifecycle; never paste
them into a command, environment variable, log, transcript, or file. With the
production context and identity checks above still in effect, install (or
intentionally rotate) and then check the Secret contract:

```bash
just observability-grafana-secret-install env=prod
just observability-grafana-secret-check env=prod
```

The install recipe creates only the `monitoring` Namespace, if absent, and
`monitoring/grafana-admin-credentials` with both required keys:

- Username key: `admin-user`.
- Password key: `admin-password`.

Both keys must be nonempty. The check recipe verifies only that key contract; it
does not return either value. The Helm install and upgrade preflight preserves
the same contract check.

## Production dashboard evidence and contract

The production core stack was successfully installed as Helm revision 1. Read-only evidence captured
on 2026-08-08 from repository SHA `2984f3fd5b39d391621f414ae01150cf6c0a7a59`
showed 23 of 23 active targets healthy in two distinct scrapes and three Ready nodes. The nine jobs
were `apiserver` (3), `coredns` (1), `kube-prometheus-stack-alertmanager` (2),
`kube-prometheus-stack-grafana` (1), `kube-prometheus-stack-operator` (1),
`kube-prometheus-stack-prometheus` (2), `kube-state-metrics` (1), `kubelet` (9), and
`node-exporter` (3). Sanitized candidate results showed three CPU values near 2.39–4.04%, three
memory values near 15.00–25.17%, three root-filesystem values near 6.26–6.50%, eleven zero
deployment deficits, six zero namespace problem-pod results, twenty zero restart-rate results, one
Prometheus-PVC value near 6.50%, and about 174,263 active series. No raw target, URL, instance,
address, error, or identity-label value was retained.

The production dashboard gives each signal the following operational meaning:

- **Scrape availability by job** takes the minimum `up` value per job, so any failed target makes
  that job unhealthy. **Ready nodes** deduplicates the Ready condition per node before summing;
  three is the observed visual expectation, not an alert threshold. **Node readiness** retains each
  node and distinguishes Ready (`1`), not Ready (`0`), and `NO DATA`.
- **Deployment replica deficit** independently takes the maximum desired and available gauges per
  namespace/deployment before subtracting and clamping negative values. **Unready pods by
  namespace** and **Problem pods by namespace** deduplicate pod (and bounded phase) gauges before
  summing. An emitted zero remains visible; an absent series stays `NO DATA`.
- **Container restart rate** deduplicates each namespace/pod/container counter, applies `rate` over
  Grafana's `$__rate_interval`, and then sums only containers belonging to the same namespace/pod.
  It does not impose a fixed production window.
- **Node CPU utilization**, **Node memory utilization**, and **Root filesystem utilization** join
  node-exporter samples to `node_uname_info` internally on `instance`, then group and display only
  `nodename`. The final output never exposes a scrape address or device. All three use a 0–100%
  scale, and CPU uses `$__rate_interval`.
- **Prometheus PVC utilization** takes bounded maxima for the available-byte numerator and
  capacity-byte denominator independently by namespace/PVC before division. **Prometheus active
  series** uses the maximum by pod and deliberately stays per pod; future replicas must not be
  summed into a misleading total.
- **Observability component build identity** uses one instant table union query over the four
  build-info metrics. Its fixed, bounded **Component** column contains only `prometheus`,
  `alertmanager`, `grafana`, or `node-exporter`, while the **Pod**, **Version**, and **Revision**
  columns preserve a row for each pod/version/revision identity without exposing raw instance or
  address labels or producing separate selectable query frames.
  `kube_state_metrics_build_info` was absent from the live inventory and is intentionally omitted,
  without a substitute signal.

All data panels explicitly render `NO DATA` for absence. Legitimate event-rate and health zeroes
are capability-gated; no query uses an unconditional `or vector(0)` substitution. The datasource
is single-cluster. Prometheus `externalLabels` are added
for remote/exported series, not to samples returned by local Prometheus queries, so dashboard
expressions must not select `cluster="sugarkube-prod"` (or any other external cluster label).

Grafana remains LAN-only at <http://sugarkube0.local:30300>, with the same NodePort on the other
production nodes and no public endpoint. Grafana persistence remains disabled: mutable UI-created
state is ephemeral, but the immutable dashboard is Helm-provisioned through its ConfigMap and
should reappear automatically after Grafana pod replacement. API verification remains the
acceptance proof after the replacement.

### Dashboard data gaps, history, and private image capture

Staging and production dashboards are generated from the same template. Environment,
cluster identity, and primary chat provider remain profile-specific; the six-hour default
time range is unchanged. Run `python scripts/generate_observability_dashboards.py --check`
and the dashboard validator for each generated JSON before changing provisioned dashboards.

A successful scrape does not prove that the application exports every metric family.
DSPACE instrumentation must come from a metrics-capable application release. Chat and
dependency rates show an idle zero only behind the existing complete health gate;
latency percentiles require actual observations. Missing instrumentation or histograms
remain **NO DATA**. The optional danielsmith.io cache, controlled performance, and visitor journey
panels now explain their producer dependencies in their panel descriptions. Missing
producers require an application release or collector configuration, not fabricated
dashboard values. Confirm those producers separately before interpreting an empty panel
as a dashboard defect; production application-release parity is still an external dependency.

Both environments retain the desired `90d` / `100GB` policy and `128Gi` storage request.
Select a longer dashboard range, such as the last 90 days, to view retained time series.
Instant inventory tables intentionally show the state at the selected end time. Retention
is a deletion limit, not a guarantee of 90 days of samples: size pressure can remove older
blocks first, downtime creates gaps, and a new or replaced volume cannot recover old data.
Grafana persistence does not store Prometheus history. Before any later approved deployment,
verify loaded retention, the runtime byte limit, the oldest available sample, and the existing
PVC migration boundary described above in **each** environment. The seven-day blackbox
missing-target lookback is a discovery window; it does not reduce stored retention.

The pinned kube-prometheus-stack chart `87.19.0` uses Grafana chart `12.8.0`, which supports
the remote image renderer service and an existing authentication Secret. Common values
prepare renderer image `5.12.5`, `/healthz`, and Secret `grafana-renderer-auth`, but keep
the renderer **disabled**. Its [upstream requirements](https://github.com/grafana/grafana-image-renderer/blob/v5.12.5/docs/sources/_index.md)
recommend 16 GiB of memory and four CPU cores; the documented 8 GiB Pi nodes cannot meet
that budget. ARM64 is supported. Use a separately provisioned rendering host, or a suitable
dedicated Kubernetes node, before enabling it in a separately reviewed release. Do not
enable it on the current Pi nodes by merely changing the flag. No live renderer availability
or screenshot was verified by the offline changes in this section.

For an in-cluster dedicated node, supply scheduling constraints, enable
`grafana.imageRenderer.enabled`, and provision the chart's required `token` Secret key
securely before deployment. For an external renderer, keep the deployment disabled,
configure `grafana.grafana.ini.rendering.server_url` and `callback_url`, and use
`grafana.envValueFrom` to supply the `GF_RENDERING_RENDERER_TOKEN` authentication setting
from the existing Secret. The chart's `imageRenderer.serverURL` and `renderingCallbackURL`
are only applied when its deployment is enabled. Ensure the renderer can reach Grafana
on a private route. Both ends must use the same authentication
credential. The callback must reach the internal Grafana service; it is not the operator's
localhost tunnel. Render and inspect the pinned chart before requesting deployment approval.
Use the remote service rather than the deprecated browser plugin.

After renderer availability is verified in the later live stage, capture a panel with:

```bash
python scripts/capture_grafana_dashboard.py \
  --url https://grafana.example.internal --environment staging \
  --panel-id 35 --from now-30d --to now \
  --output-dir /tmp/sugarkube-grafana-captures
```

The helper prompts privately for a Grafana service account credential, or reads the injected
`GRAFANA_CAPTURE_CREDENTIAL` binding. Use a read-only account authorized for this dashboard.
Prefer HTTPS; HTTP is supported for an operator-managed private tunnel. Credentials never
appear in command arguments, metadata, or diagnostic output, and redirects are rejected.
Only a successful PNG response with the requested dimensions is retained. Omit `--panel-id`
for a dashboard viewport and set `--height` as needed (up to 16000 pixels); the default 1200
pixel viewport is not a promise that all dashboard rows fit. Use panel captures for complete
evidence of individual queries. Each PNG has a UTC timestamp and a JSON sidecar with absolute
time bounds, dashboard identity, and dimensions. Files have private permissions. These are
private image captures, not Grafana's public snapshot API. Keep them outside the checkout
or in ignored `artifacts/`, review their content before sharing, and archive them separately
for posterity: Prometheus retention does not retain screenshots.

### Post-merge production procedure

1. Export `KUBECONFIG="$HOME/.kube/config-sugarkube-prod"`, verify the current context is
   `sugar-prod`, and run the production cluster-identity assertion shown above.
2. Keep the externally managed `127.0.0.1:16443` API tunnel running.
3. Run `just observability-render env=prod >/tmp/sugarkube-prod-render.yaml` and inspect it.
4. Run `just observability-upgrade env=prod`, **not install**, because Helm revision 1 exists.
5. Run `just observability-verify env=prod`.
6. Run `just observability-dashboard-verify env=prod`.
7. Delete only the Grafana pod, wait for the Grafana deployment rollout, and run dashboard
   verification again.
8. Visually inspect every panel at <http://sugarkube0.local:30300> with credentials retrieved from the operator vault.
9. Record the Git SHA, Helm revision, and private operator-evidence path.

Production application producers and integrations remain explicitly deferred. Until they are
separately deployed and verified, production intentionally shows `NO DATA` throughout **DSPACE
HTTP**, **DSPACE runtime and release**, **DSPACE feature traffic**, **Blackbox monitoring**,
**DSPACE release integrity**, **token.place relay and compute capacity**, and **token.place HTTP
and release**. Those panels are not placeholders and never convert absent telemetry into a healthy
zero. Event-rate zeroes require DSPACE instrumentation capability; image-pin, metrics-target, and
chat-synthetic fallbacks require `dspace_release_approved_info`. With the capability absent, the
query returns no series. The blackbox missing-data summary retains its seven-day discovery logic,
but no blackbox history still yields `NO DATA`.

Production application rule sources and telemetry, persistent Grafana UI state, and HA remain
deferred. Repository desired state records an Alertmanager paging policy independently of those rule
sources, as well as the retention and storage contract, while live deployment and the existing
`20Gi`-to-`128Gi` PVC migration remain separately authorized. This dashboard provisions none of
those integrations. Merging this dashboard change does
not deploy either generated artifact: staging and production each require a separate guarded Helm
upgrade, visual acceptance, API verification, and retained evidence.

## Read-only preflight and status

```bash
just observability-render env=staging
just observability-status env=staging
just observability-verify env=staging
just observability-dashboard-verify env=staging
```

`env=int` is accepted only through the repository's deprecated alias normalization to
`staging`. Missing and unknown environments fail before Helm or kubectl activity;
`env=prod` and `env=production` select the guarded production core lifecycle.

Each helper prints the resolved environment, current Kubernetes context,
namespace, release, chart, pinned version, ordered values sources, and Grafana
LAN URL. Both environments report their selected dashboard source. Staging uses
the common
values, staging values, and a mode-`0600` temporary overlay generated from the
canonical DSPACE rules. Production uses common values followed by production
values and its production dashboard; it does not use the staging DSPACE rules
overlay. The helper reports stable canonical sources, never a random temporary
pathname.

## Render, install, and upgrade distinction

- `just observability-render env=staging` renders the complete pinned chart and values chain. It is read-only.
- `just observability-install env=staging` is for a fresh cluster. It renders first, checks the staging context, and fails if the Helm release already exists.
- `just observability-upgrade env=staging` is for steady-state changes. It renders first, checks the staging context, and fails if the Helm release does not exist.

For an existing, explicitly scoped staging upgrade whose chart archive has
already been independently reviewed, the optional paired environment inputs
`SUGARKUBE_OBSERVABILITY_CHART_ARCHIVE` and
`SUGARKUBE_OBSERVABILITY_CHART_SHA256` bind the operation to a local regular
archive and its lowercase SHA-256. Both inputs are required together, and only
explicit staging upgrade accepts them. The helper verifies the archive bytes
and pinned chart name/version, stages a private read-only copy, and checks the
same copy immediately before rendering and upgrading. In this mode there is
no chart-repository lookup or fallback. All existing context, integration
presence, render, existing-release and storage guards remain in effect; the
normal version-based path is unchanged. The archive binding does not authorize
an upgrade, establish current live health, or alter production policy.

The mutating recipes never use `--reuse-values`; the committed version, the two
committed values files, the generated canonical-rule overlay in that order, and
the dashboard source are always supplied. Before
cluster access or mutation, the helper rejects malformed dashboard JSON,
changed identity, duplicate panel IDs, missing metric families, unsafe
event-driven queries, or invalid datasource references. It then validates that
the pinned render contains exactly one copy in the intended Grafana provider.
The existing staging blackbox exporter release is upgraded after this change
with `just observability-blackbox-upgrade env=staging`; it is not reinstalled.
Repository tests do not perform any live cluster mutation, and repository state
is not rollout evidence.

## Fresh install procedure

1. Select the staging kubeconfig:
   ```bash
   just kubeconfig-env env=staging
   ```
2. Confirm the rendered manifests contain one Prometheus replica, one Alertmanager replica, `local-path` 128 Gi Prometheus storage, Grafana NodePort `30300`, no Grafana Ingress, no Prometheus/Alertmanager NodePort, no Longhorn references, and no embedded credentials:
   ```bash
   just observability-render env=staging
   ```
3. Confirm `grafana-admin-credentials` exists without printing values, and provision the
   existing integration Secrets and the separate PagerDuty test Secret before installing:
   ```bash
   kubectl -n monitoring get secret grafana-admin-credentials
   ```
4. Install:
   ```bash
   just observability-install env=staging
   ```
5. Verify:
   ```bash
   just observability-verify env=staging
   just observability-dashboard-verify env=staging
   ```

## Steady-state upgrade procedure

1. Review changes to the version file, both committed values files, and the
   canonical DSPACE rule source.
2. Render and inspect the full output:
   ```bash
   just observability-render env=staging
   ```
3. Upgrade the existing release:
   ```bash
   just observability-upgrade env=staging
   ```
4. Verify:
   ```bash
   just observability-verify env=staging
   just observability-dashboard-verify env=staging
   ```

## Runtime expectations

### token.place Phase 1 dashboard slice

The two token.place rows use one environment-neutral layout. Their metric families have been
verified live in staging; production remains `NO DATA` until equivalent producers are verified.
They do not define alert thresholds:

- **token.place scrape availability** reports Prometheus `up` per relay pod,
  while **token.place instrumentation health** reports the application's own
  instrumentation self-check per relay pod. A value of one is healthy, zero is
  visibly unhealthy, and a missing series is `NO DATA`.
- **token.place compute-node counts** shows registered and healthy nodes.
  **token.place oldest compute-node lease age** shows the worst reported lease
  age, and **token.place compute-node eviction rate** splits the summed
  process-local counter rate by the bounded `reason` label.
- **token.place relay queue depth** and **token.place oldest queued-request
  age** split the logical queue gauges by bounded `provider_mode`.
  **token.place in-flight requests by pod** and **token.place oldest in-flight
  age by pod** deliberately retain relay-pod ownership: the application has not
  established that values from future relay replicas may safely be combined.
  **token.place terminal outcome rate** sums process-local counters and groups
  them by the bounded `outcome` label.
- **token.place HTTP request rate** groups summed counter rates by normalized
  `route` and bounded `status_class`. **token.place HTTP 5xx ratio** divides the
  summed 5xx rate by the summed request rate, and **token.place HTTP latency
  percentiles** derives p50, p95, and p99 from summed histogram-bucket rates by
  normalized route.
- **token.place build identity** is an instant table containing only `pod`,
  `version`, and `revision`.

Every token.place query selects the canonical `app=tokenplace`,
`release=tokenplace`, the hidden `$cluster`, and `namespace=tokenplace` labels plus the hidden
selected `$environment`. Logical gauges use `max` to deduplicate
values that future relay replicas may repeat instead of incorrectly adding
them. Process-local event counters use summed rates. No token.place state or
event query substitutes zero for an absent series: an emitted zero remains
zero, while absent instrumentation remains `NO DATA`. Queries and legends do
not expose raw targets, instances, node identities, request identifiers,
URLs, payloads, credentials, or other sensitive or unbounded labels.

A real encrypted staging request provided the Phase 1 functional evidence:
the single canonical Prometheus target was healthy; registered and healthy
nodes were both 1; in-flight requests moved `0 → 1 → 0`; the maximum observed
in-flight age was approximately 49.52 seconds; completed outcomes moved
`1 → 2`; queue depth and queued age stayed at 0; compute-node evictions stayed
at 0; and maximum lease age was approximately 28.15 seconds. The emitted
bounded outcomes were `completed`, `cancelled`, `expired`, `timed_out`,
`rate_limited`, `dependency_failure`, and `failed`. This is observed staging
evidence, not justification for alert thresholds.

The dashboard source and its fail-closed checks are deployed in staging. Helm revision 8 uses chart
`87.19.0`; that revision, its live ConfigMap, and repository `main` contain the same 44-panel
dashboard, whose canonical JSON SHA-256 is
`59cb188e015574a50a703c5000128d446896b1526f2d9fed9f7dde4ade32717b`. Functional chat
availability, schedulable-node capacity, availability-reason, and shared-state
health panels remain Phase 2 work and are not presented as implemented here.

- Helm release: `kube-prometheus-stack` in namespace `monitoring`.
- Prometheus: one replica, `90d` retention, `100GB` retention size, `local-path` `ReadWriteOnce` PVC requesting `128Gi`, CPU request `200m`, memory request `512Mi`, memory limit `2Gi`, admin API disabled, and external label `cluster=sugarkube-int`.
- Alertmanager: one replica with root/default no-op receiver named exactly
  `"null"`. The existing watchdog route, its order, and its 30-second group wait,
  one-minute group interval, and five-minute repeat interval remain preserved.
  Historical evidence: the exact-label `SugarkubePagerDutyTest` route was deployed
  and has passed its manual fire, acknowledgement, and recovery drill on the shared
  integration. That is not isolation evidence. The repository's new staging alert
  is `SugarkubePagerDutyIsolatedTest`, pending staging rollout and qualification.
  The deployed staging allowlist also routes exactly
  `DspaceBuildRevisionMismatch`,
  `DspaceMixedBuildRevisions`, `DspaceDeploymentImagePinMismatch`,
  `DspaceChatSyntheticFailed`, and `DspaceMetricsTargetDown` to
  `pagerduty-dspace`. All five rules are loaded, healthy, and inactive in steady state. The
  owner-scoped #2329 drill proved live firing, acknowledgement, and resolution for the first,
  second, and fourth alerts; it did not deliberately fire all five.
  Its receiver uses the existing Secret-mounted PagerDuty integration and
  `send_resolved: true`; unrelated alerts continue to fall through to `"null"`.
  Deployment, collector/runner details, the sanitized verification record, and the reusable drill
  remain in the focused
  [DSPACE release-integrity runbook](observability-dspace-release-integrity.md).
- Grafana: persistence disabled, no Ingress, LAN-only NodePort `30300`.
- The provisioned dashboard defaults to six hours and a 30-second refresh. Its
  top-level public availability summary reports **Healthy endpoints**, **Failed
  endpoints**, and a yellow **Missing probe data** count for the selected probe
  filters. Healthy and failed are current `probe_success` results; missing compares
  current samples with lifecycle-owned targets discovered through `up` during the
  seven-day dashboard query lookback, so disappeared discovery targets remain
  visible throughout retained history. Exact long-term target inventory remains
  verified by `just observability-blackbox-verify env=staging`.
  The repository-defined matrix contains 21 probes across five supported apps.
  After the GitShelves workload, Cloudflare route, and Probes are separately applied,
  `21/0/0` is fully healthy, `20/1/0` has one observed failure, and `20/0/1`
  identifies one expected target without current probe data. The previously verified
  live evidence covers 16 probes; it does not establish the five GitShelves probes as live. If no expected target
  data exists, all three values remain `NO DATA` rather than implying health. The
  detailed endpoint matrix remains the diagnostic view. DSPACE user
  request rate excludes `/healthz`, `/livez`, and
  `/metrics`, whose traffic has a separate operational-rate panel. Status-class
  distribution is an instant categorical summary over the selected time window.
  The `Probe application` and `Probe route` controls filter blackbox panels while
  preserving the internal bounded `app` and `route` labels and avoiding raw
  target URLs. Runtime, build identity, feature traffic, latency, error ratio,
  probe duration, HTTP status, and TLS lifetime views remain available.
- dChat and token.place dependency traffic may be absent until those features
  receive requests. Their queries deliberately fall back to zero: **no requests
  observed** is expected and is not an instrumentation failure.
- Grafana URL: `http://sugarkube3.local:30300`; the same NodePort is available through the other staging nodes.
- Prometheus, Alertmanager, and administrative services remain ClusterIP-only.
- No public ingress, public DNS, Cloudflare route, router forwarding, or public observability endpoint is part of this lifecycle.
- Verification waits up to the configured Helm timeout for each workload and requires every desired node-exporter pod to be ready. After workload readiness, it also waits for DSPACE target discovery and the first successful scrape. By default, it schedules 20 observations 15 seconds apart and gives each proxy request a finite 14-second budget, so the final request finishes within a 299-second overall deadline. Request time consumes the cadence delay rather than extending it. Override the positive-integer settings with `SUGARKUBE_OBSERVABILITY_TARGET_HEALTH_INTERVAL_SECONDS` and `SUGARKUBE_OBSERVABILITY_TARGET_HEALTH_ATTEMPTS`; the request budget and deadline are derived from those controls. Missing, unknown, down, and partially healthy target sets are retried, but Kubernetes transport failures, invalid UTF-8, malformed JSON, non-string target health, invalid Prometheus response structures, and unsuccessful Prometheus API statuses fail immediately.

## Troubleshooting signals

- **Context mismatch:** helper exits before mutation and prints the expected `sugar-staging` context. Rerun `just kubeconfig-env env=staging`.
- **Missing CRDs:** `observability-verify` fails on Prometheus Operator CRD checks; render/install/upgrade the pinned chart rather than applying Flux CRDs manually.
- **Unbound PVC:** verify `kubectl -n monitoring get pvc` shows `Bound` and storage class `local-path`; investigate local-path provisioner and node disk health without pinning Prometheus to a node in Git.
- **Missing Grafana Secret:** create or repair the operator-managed `grafana-admin-credentials` Secret out of band without committing values.
- **Dashboard API verification:** `just observability-dashboard-verify
  env=staging` checks the stable UID through Grafana's API. It validates context
  and cluster identity first, reads the existing Secret without printing it,
  uses a mode-`0600` temporary netrc, and asks this invocation's `kubectl` to
  bind an ephemeral `127.0.0.1` port. Authentication begins only after that
  child reports the exact owned forwarding endpoint. The right side of
  kubectl's forwarding message is the resolved pod/container port, so it may
  differ from the requested Service port `80`. Success, failure, and
  interruption all terminate and wait for the child and remove the netrc and
  temporary directory. HTTP 401/403 responses fail immediately with redacted
  diagnostics; only connection and readiness failures are retried. It performs
  no Helm or Kubernetes mutation. A ConfigMap check alone is not acceptance
  evidence.
- **Failed workloads:** use `just observability-status env=staging`, `kubectl -n monitoring describe`, and pod logs to identify image pulls, scheduling, resources, or PVC failures.

## Rollback

Use Helm rollback to the prior known-good revision, then restore the prior complete Git values/version before the next upgrade attempt:

```bash
helm -n monitoring history kube-prometheus-stack
helm -n monitoring rollback kube-prometheus-stack <prior-revision> --wait --timeout 20m
# From a worktree checked out at the Git commit that produced <prior-revision>:
just observability-verify env=staging
# Run this only when that revision provisioned the dashboard.
just observability-dashboard-verify env=staging
```

The verification helper validates the configuration contract from its own Git
revision. Do not run the current helper against an older Helm revision: for
example, a revision from before PagerDuty support correctly lacks the current
Secret mount and synthetic route. If the matching repository revision is not
available, use `kubectl -n monitoring rollout status` for each workload shown by
`just observability-status env=staging`, inspect pod readiness and logs, and
check the Prometheus and Alertmanager endpoints without treating the current
configuration validator as rollback acceptance evidence. If `<prior-revision>`
predates the first dashboard-as-code rollout, a missing dashboard is likewise
the expected rollback state, so omit `observability-dashboard-verify`.

Do not use `--reuse-values` for the next forward upgrade; commit the full intended version and values chain first.

## PagerDuty staging fire and resolve runbook

Repository changes do not deploy monitoring or deliver a page. Apply and drill
with separate approvals. Keep DSPACE and its existing PagerDuty incident untouched.

1. In PagerDuty, provision a dedicated staging drill service with a **direct**
   Events API V2 integration, not a global integration or the existing
   Sugarkube Staging integration. Do not share alert grouping with the existing
   workload service. For the approved drill window, confirm that its escalation
   policy has the agreed, consenting test recipient on call. PagerDuty drops
   triggers when no one is on call; a suppressed alert does not prove delivery.
2. Outside Git, provision `monitoring/alertmanager-pagerduty-test` with key
   `routing-key` using the interactive procedure below. Do not copy or rotate
   `monitoring/alertmanager-pagerduty`. A different file path is not proof of a
   different PagerDuty key: confirm the new value came from the direct test
   service. Never put either key in chat, command arguments, or the PR.
3. Review `just observability-render env=staging`. Only the synthetic receiver
   may use the new file. Confirm the workload and watchdog routes are unchanged
   and the production render is unchanged. Install and upgrade fail before Helm
   mutation if the staging test credential is missing or empty.
4. After the separately approved monitoring apply, run
   `just observability-verify env=staging` from its matching checkout. Confirm the
   test service is clear of open drill incidents. Record the existing workload
   incident's state without changing it. Do not run the drill from an older
   checkout or after rollback to the shared receiver.
5. With the approved recipient ready, use
   `just observability-pagerduty-test env=staging action=fire`. The helper checks
   the loaded route over the same local port-forward before sending anything;
   an accepted Alertmanager response is not delivery proof. Observe and record
   the new PagerDuty test incident and actual notification receipt before
   submitting recovery. The synthetic alert expires after 15 minutes.
6. Resolve the same test alert with
   `just observability-pagerduty-test env=staging action=resolve`. Confirm the
   same test incident resolves and the existing incident did not acquire this
   alert or change state because of the drill. Record the test incident ID and
   fire, receipt, and recovery times without including secrets. The separate
   scheduled-run miss and soak checks are not satisfied by this drill.
7. For rollback, restore the previous monitoring Helm revision and verify it
   from its matching checkout. Keep the new Secret until no loaded or rollback
   configuration needs its mount. The previous shared test route is not an
   approved fallback for firing or resolving a drill.


### Provisioning the staging test credential

Run this in an interactive terminal after confirming that the test service is
dedicated and checking the context. It is not a command for a pasted tool
transcript. Leave shell tracing disabled while handling the value.

```bash
(
  set +x
  set -euo pipefail
  test "$(kubectl config current-context)" = sugar-staging
  trap 'unset pagerduty_test_key' EXIT
  read -r -s -p 'Dedicated staging test integration key: ' pagerduty_test_key
  printf '\n'
  test -n "$pagerduty_test_key"
  printf %s "$pagerduty_test_key" |
    kubectl -n monitoring create secret generic alertmanager-pagerduty-test \
      --from-file=routing-key=/dev/stdin --dry-run=client -o yaml |
    kubectl apply -f -
)
```

When rotating a previously installed credential, use the same hidden-input
pattern with the intended Secret name and keep workload and test integrations
separate. In a separately approved maintenance window, reload Alertmanager,
check the StatefulSet rollout, and run `just observability-verify env=staging`.
Only retire the previous key after confirming the new path and rollback
requirements. Do not rotate the existing workload key as part of this drill.

## Per-node Healthchecks.io heartbeat rollout

The heartbeat is platform/node observability and does not inspect Kubernetes, Helm, DSPACE, or any
other application. Debian Bookworm's systemd baseline supports `LoadCredential=`; the root-owned
mode-`0600` source credential is exposed only to the service's private runtime credential directory.
Installation requires explicit `env=staging` or `env=prod`, checks the local short hostname against
that environment's `clusters/<env>/nodes.txt`, and reads only from the controlling terminal with echo
disabled. Do not pass a URL as an argument, environment variable, pipe, transcript, or command.

The staging heartbeat timers are installed on `sugarkube3`, `sugarkube4`, and `sugarkube5`.
Production installation supports `sugarkube0`, `sugarkube1`, and `sugarkube2`; create a separate
Healthchecks.io check for each production node with a one-minute period and two-minute grace. Use the following
procedure only for initial provisioning, reprovisioning, or URL rotation.
Perform it on the affected physical node with its own rotated URL; `<ROTATED-NODE-PING-URL>` below is
a label, not text to paste.

1. Log in to the node, update `main`, and confirm that you are operating on the intended host:

   ```bash
   cd ~/sugarkube
   git switch main
   git pull --ff-only
   hostname -s
   ```

   Confirm that the output is the node currently being installed before continuing.
2. From an interactive terminal run `sudo just observability-node-heartbeat-install env=staging` (use `env=prod` on a production node).
   At the hidden prompt, paste that node's `<ROTATED-NODE-PING-URL>` and press Enter.
3. Run `sudo just observability-node-heartbeat-status env=staging`, then
   `sudo just observability-node-heartbeat-verify env=staging` (substitute `env=prod` for production). Verification explicitly starts one
   oneshot, waits for a successful result within its configured finite timeout, and leaves the
   recurring timer enabled.
4. In the matching Healthchecks.io project, confirm only the corresponding node check
   changes from **New** to **Up**. Repeat on the next physical node with its distinct URL.

The timer runs 30 seconds after boot and every minute thereafter, with no more than five seconds of
randomized delay. Each check has two minutes of grace, so a sustained outage should page PagerDuty
after approximately one minute plus two minutes of grace.

For the safe first drill, identify a node that does **not** host Prometheus or Alertmanager, power it
down, confirm its Healthchecks.io check transitions late/down and the existing integration pages
PagerDuty, acknowledge the incident, restore power, then confirm the next heartbeat returns the check
to **Up** and the PagerDuty incident recovers/resolves. Do not start with the observability-hosting
node.

Rollback is destructive locally: run
`sudo just observability-node-heartbeat-uninstall env=staging` (or `env=prod`), then type `uninstall` at the terminal
confirmation. This disables the timer and removes only this feature's unit, executable, and local
credential. It does **not** delete or change Healthchecks.io checks, integrations, or PagerDuty
configuration. Deleting the credential means reinstall requires the node's rotated URL again.

The Alertmanager-driven observability watchdog configuration and operator workflows are
repository-ready, but await post-merge installation, deployment, and proof. In-cluster
`KubeNodeNotReady` routing and all application alert rules explicitly remain later tasks.

## Reprovisioning proof and post-merge checklist

Visual inspection of every panel, variable default, unit, mapping, and threshold
remains part of staging acceptance. Prove that code provisioning, rather than
Grafana persistence or a manual UI save, owns the dashboard by restarting the
single Grafana pod and querying the API again:

```bash
cd ~/sugarkube
git status --short
git pull --ff-only
just kubeconfig-env env=staging

just observability-render env=staging \
  >/tmp/kube-prometheus-stack.dashboard.rendered.yaml

just observability-upgrade env=staging
just observability-verify env=staging
just observability-dashboard-verify env=staging
just observability-blackbox-verify env=staging

# Restart the single Grafana pod, wait for rollout, and prove that the
# Helm-provisioned dashboard reappears without manual UI changes.
kubectl -n monitoring delete pod \
  -l 'app.kubernetes.io/name=grafana,app.kubernetes.io/instance=kube-prometheus-stack'

kubectl -n monitoring rollout status \
  deployment/kube-prometheus-stack-grafana \
  --timeout=20m

just observability-dashboard-verify env=staging
```

For rollback, use the existing Helm rollback procedure above. The prior Helm
revision restores its dashboard ConfigMap; after a forward fix, the standard
upgrade lifecycle again supplies the complete values chain and dashboard file.

## Manually verified staging observations

The reprovisioning proof above is scripted and repeatable: `observability-dashboard-verify` is the
acceptance evidence, and it runs the same way every time. The following two observations are not
scripted or CI-enforced today — they are operator-recorded manual checks, noted here so they aren't
lost, and distinct from the automated evidence above:

- **Prometheus data/target continuity across a pod restart.** Operators have manually restarted the
  single Prometheus pod in staging and confirmed that retained series and target discovery survive
  the restart, backed by the persistent `local-path` PVC described under Runtime expectations. Unlike
  the Grafana dashboard reprovisioning proof, this is not currently wired into a `just` recipe or test
  — treat it as a manual drill result, not a guarantee that holds for every future change.
- **DSPACE `ServiceMonitor` target health.** Operators have manually observed DSPACE's authenticated
  `ServiceMonitor` reporting two healthy Prometheus targets in staging. `scripts/observability_helm.sh`
  only asserts "at least one target, all healthy" (`verify_dspace_targets`), so the exact count of two
  is an observed fact at time of writing, not a value the verification script enforces.

## Follow-ups intentionally out of scope

Additional dashboards, Grafana persistence, central multi-cluster Grafana, and production
observability codification are separate follow-ups. The existing blackbox NetworkPolicy is unchanged.
The synthetic Alertmanager → PagerDuty route is deployed and delivery-tested. External node-heartbeat
timers are installed on `sugarkube3`, `sugarkube4`, and `sugarkube5`; their node-power-off drill
remains outstanding. The watchdog's secret-safe configuration and operator workflows are
repository-ready, as tracked in [`docs/observability-alerting.md`](observability-alerting.md). Its
Secret installation, deployment, live confirmation, and failure-drill evidence remain post-merge
operator work.

## Observability watchdog

The `SugarkubeObservabilityWatchdog` rule is configured in staging and production to evaluate
`vector(1)` every minute after deployment. Its exact environment, cluster, and
`observability-watchdog` labels route only to the secret-file-backed
Healthchecks receiver. Alertmanager waits 30 seconds, groups by alert name, cluster, and environment,
and repeats every five minutes; configure the Healthchecks check for a **five-minute period and
two-minute grace**. Keep “last ping” confirmation manual: no Healthchecks account credential belongs
in this repository.

### Install, deploy, and verify

1. Select the `sugar-staging` context and run
   `just observability-watchdog-secret-install env=staging`. Input is hidden and must not be supplied
   in argv or environment variables. Check only its contract with
   `just observability-watchdog-secret-check env=staging`.
2. Run `just observability-render env=staging >/dev/null`, then
   `just observability-upgrade env=staging`. Install and upgrade refuse mutation unless both the
   PagerDuty `routing-key` and watchdog `ping-url` Secret contracts are nonempty.
3. Run `just observability-watchdog-verify env=staging`, then manually confirm Healthchecks **Last
   Ping** advances. The command checks the firing rule and exact labels, active Alertmanager alert,
   live CR/generated configuration, mount contract, and a bounded six-minute delivery-log window;
   it accesses neither credential.

Expected first delivery after deployment is within roughly 90 seconds (one-minute evaluation plus
30-second group wait), and repeats are five minutes apart. After a delivery stops, Healthchecks
should become late and page after its five-minute period plus two-minute grace. After the silence
expires or is cleared, recovery is expected on the next five-minute repeat; manually confirm both
the new Healthchecks ping and the PagerDuty incident's resolution. These are post-merge staging
checks, not deployment evidence from this change.

### Production rollout and rollback

Provision the production PagerDuty service/integration and the production Healthchecks.io check
`sugarkube-observability-watchdog` externally. They must be distinct from staging. Configure the
watchdog for a five-minute period and two-minute grace, and ensure its Healthchecks-to-PagerDuty
integration is enabled. The following manually provisioned Kubernetes contracts must already exist:

- `monitoring/alertmanager-pagerduty`, key `routing-key`;
- `monitoring/alertmanager-healthchecks-watchdog`, key `ping-url`.

Do not retrieve either value. Before enabling PagerDuty, inspect the currently firing production
alerts in Prometheus/Alertmanager and resolve unexpected actionable alerts. Then stage the rollout:

1. With an explicit production kubeconfig, render and review without applying:
   `just observability-render env=prod >/tmp/observability-prod.yaml`. Confirm the root remains
   null-by-default, only the reviewed critical allowlists reach PagerDuty, and Watchdog reaches only
   Healthchecks with `continue: false`.
2. Run `just observability-watchdog-secret-check env=prod`, then
   `just observability-upgrade env=prod`. The upgrade checks both Secret names and expected nonempty
   keys without returning their values.
3. Run `just observability-verify env=prod` and
   `just observability-watchdog-verify env=prod`. The latter checks the production rule, active alert,
   loaded configuration, both CR Secret references, both pod mounts, and at least one bounded
   five-minute repeat. It does not ping Healthchecks manually or send a PagerDuty test event.
4. Explicitly confirm in Healthchecks that **Last Ping** advances. For any separately deployed rule
   source that emits an eligible production label set, explicitly confirm in PagerDuty that its
   actionable alerts deliver and resolve. The checked-in routes do not claim those rule sources are
   deployed, and automated verification cannot substitute for these external confirmations.

If delivery configuration fails, first pause the external watchdog check or integration so rollback
does not itself page. Use `helm -n monitoring history kube-prometheus-stack` to identify the last
known-good null-only Helm revision, then roll back to that exact revision with
`helm -n monitoring rollback kube-prometheus-stack <null-only-revision> --wait --timeout 20m`.
Verify the rolled-back release from a checkout of the Git commit that produced that revision, using
that checkout's matching verifier. This PR's current verifier intentionally rejects null-only
production configuration, so running `just observability-verify env=prod` from this checkout against
the rolled-back release is expected to fail and must not be treated as rollback evidence. Diagnose
offline without reading Secret values, and re-enable delivery only after a corrected render passes
all current contract checks.

### Controlled failure drill and recovery

First manually confirm a recent successful Healthchecks ping. Run
`just observability-watchdog-drill-start env=staging`. It creates only an eight-minute Alertmanager
silence with the watchdog's exact four labels; automatic expiry preserves recovery if the operator
disconnects. The command sends JSON directly to Alertmanager through a temporary, automatically
allocated `127.0.0.1` port-forward and removes that listener when it finishes. It never shuts down a
node and never manually pings the URL. Inspect it with
`just observability-watchdog-drill-status env=staging`, or remove only that owned silence early with
`just observability-watchdog-drill-clear env=staging`. Automated tests inspect the payload and do not
wait eight minutes.

During the drill, manually confirm Healthchecks transitions to late/down, the Healthchecks-managed
PagerDuty integration creates an incident, and the incident can be acknowledged. After automatic
expiry (or early clear), confirm a new Alertmanager delivery returns Healthchecks to up and the
PagerDuty incident recovers and resolves. Re-run live verification.

> **ROLLBACK CHECKPOINT:** Before rolling back to any revision that removes the watchdog receiver,
> pause the Healthchecks check or its PagerDuty integration. Otherwise rollback itself generates a
> page. After pausing, perform the documented Helm rollback, verify the intended prior structure,
> and retain or remove the Kubernetes Secret only according to that revision's contract.

## Declarative application metrics verification

Sugarkube keeps application-specific Prometheus metrics contracts in the
strict JSON inventory at `platform/observability/app-metrics.json`. The live
verifier is generic: application names, metric families, bounded labels, Secret
names, ServiceMonitor names, retry bounds, and public `/metrics` status checks
come from that inventory.

For token.place staging, install or rotate the metrics bearer token before the
application deployment:

```bash
just observability-app-metrics-secret-install app=tokenplace env=staging
```

Validate that the configured Secret and key exist without decoding or printing
the value:

```bash
just observability-app-metrics-secret-check app=tokenplace env=staging
```

After staging deploys, verify the configured ServiceMonitor, Secret reference,
Prometheus target health, required metric families, bounded label enums, and the
expected unauthenticated public `401` response:

```bash
just observability-app-metrics-verify app=tokenplace env=staging
```

`just observability-verify env=staging` also runs every configured application
metrics verifier after the existing DSPACE checks. Production application metrics
verification is intentionally rejected until production observability is codified.
Merging this repository support does not deploy any application, create any
Secret, dashboard, alert rule, schedulability check, shared-state check, or live
drill.

The `/chat synthetic result and freshness` panel formats the result and age separately.
Success is green `SUCCESS` (1); an observed failure is red `FAILED` (0). Age is in seconds
and turns red at the 900-second freshness limit. The alert separately requires age greater
than 900 seconds for five minutes. Both queries are instant reads evaluated at the selected
time range end, not aggregates over the range. An absolute historical end shows historical
status and must not be interpreted as current health.

## danielsmith.io GitHub metadata cache collection

The pinned, disabled-by-default collector contract, exact bounded vocabulary, passive transport
boundary, offline validation, and later authorized installation procedure are documented in
[danielsmith.io GitHub-cache collector contract](danielsmith-github-cache.md). No collector schedule or live
rollout is authorized by repository provisioning.

The **danielsmith.io cache collection health** panel preserves a reported transport failure
as zero when monitoring is enabled and the collection timestamp is no more than 910 seconds
old. Disabled, absent, future-dated, or stale transport remains **NO DATA**. This display
change does not activate a collector or establish that one is installed.

## danielsmith.io controlled-performance collection

danielsmith.io revision `26f0745d91f6522e0fd8d618929db74d563d6f07` owns the exact
`PerformanceResultV1` contract. The shared Sugarkube base contains the visitor-journey
**routing prerequisite**, but no scheduler or producer for this performance result.
Step 08a is therefore blocked on #2810 / Step 06 for scheduler integration and a
deterministic result handoff test. This change is only passive adapter and dashboard
preparation: it does not add a timer, browser run, or real-user monitoring. Once Step
06 lands, its scheduler must invoke the controlled profile and pass the sanitized JSON
file to the passive adapter:

```bash
python3 /usr/local/libexec/sugarkube/daniel_performance_metrics.py \
  --result /run/danielsmith/performance-result.json \
  --environment staging \
  --output /var/lib/node_exporter/textfile_collector/daniel-performance.prom
```

Omit `--result` when the shared scheduler has no result. That publishes an explicit
unavailable collection and result state without publishing durations. Malformed
documents and documents larger than 65,536 bytes similarly publish bounded
`malformed` or `oversized` status. The textfile is replaced atomically with mode `0644`; the
existing node-exporter textfile scrape and Prometheus retention remain unchanged.
This change intentionally installs no service or schedule and performs no runtime
mutation.

The collector accepts only the exact schema. It publishes one-hot result,
renderer-class, renderer-state, fallback-status, and measurement-status domains;
application-ready, controlled keyboard interaction, and optional frame summary
statistics; and the validated deployment environment. The measurement's Unix
timestamp is exported so dashboard queries can hide results older than 24 hours.
Timestamps more than the repository-standard 60-second clock skew into the future are
rejected using the collector clock; malformed status replaces prior duration data.
The build tag is validated but deliberately not exported, preventing successive
deployments from creating unbounded Prometheus series. Browser sessions, typed
input, individual events, raw console errors, arbitrary URLs, raw renderer strings,
and extra environment fields are rejected rather than exported. Hardware, software,
unknown, immersive, and fallback timing populations remain separate through fixed
renderer class, renderer state, and fallback status labels. Frame durations exist
only for a validated 120-sample
`controlled_hardware_v1` Chromium result; software, fallback, unsupported, and
not-collected results expose a reason and leave the duration series absent.

The **danielsmith.io controlled performance** dashboard row contains **danielsmith.io
collection/document status**, **danielsmith.io measurement age**, **danielsmith.io performance result
state**, **danielsmith.io application-ready duration**, **danielsmith.io controlled interaction
latency**, **danielsmith.io renderer and fallback state**, and **danielsmith.io controlled frame
time**. All queries retain environment scope and display `NO DATA`; none synthesize
zero. Duration series carry renderer identity directly. Freshness joins retain the
node-exporter `instance` and `job` target identity before aggregation, so two targets
cannot create many-to-many matches or let one target's fresh timestamp revive another
target's stale data. Results older than 24 hours disappear from result and duration
panels while measurement age remains visible and document status distinguishes a
valid application-level unavailable result from malformed, oversized, or missing
input. There are no performance alerts or production limits.
The application may report `regression` only against a producer-supplied controlled
comparison, and the dashboard must not be interpreted as a production threshold.

After #2810 / Step 06, a deterministic integration test must prove scheduler handoff.
Later authorized staging qualification must prove file ownership and freshness,
textfile scraping, each result state, fallback behavior,
and `NO DATA` for unsupported frames. It must record the browser version, viewport,
renderer class, profile, build, and measured baseline. Production qualification
must repeat that evidence on representative hardware before anyone proposes a
threshold, paging alert, or promotion. Rollback removes only the adapter invocation
and `daniel-performance.prom`; it must not disable the shared visitor scheduler.

### Cross-application resource, placement, and release overview

The **Cross-application resource, placement and release overview** row compares only the
`dspace`, `tokenplace`, and `danielsmith` namespaces in the environment and cluster profile
selected by this dashboard. Its dedicated **Workload** selector is intentionally separate from
the probe-oriented **Probe application** selector. Kubernetes metrics are selected by namespace
from the profile's Prometheus datasource; the queries do not assume that kube-state-metrics or
cAdvisor emits application or environment labels.

Desired and ready replicas are deduplicated and kept separate by namespace and Deployment, so
rolling-update identities remain visible. Placement is an instant-only count of distinct nodes and
includes a pod only when it is Ready, Running, and non-terminating; a merely scheduled, historical,
or terminating pod is not treated as serving. Memory working set remains observable for every
non-infrastructure container, while its namespace limit is shown only when that same deduplicated
container population has complete, positive limit coverage. CPU throttling uses that independently
observed working-set population and requires each of its containers to have both CFS metrics and a
positive denominator. A missing or zero limit,
partial metric coverage, or an unsupported metric remains **NO DATA**, not a partial total or a
healthy zero.

**Deployment image coordinates** are the `image_spec` strings attached to serving pod
specifications. They are distinct from the runtime status `image` label and help locate a configured
deployment, but are not proof of the bytes currently running or of an application build.
**Application build identity** separately shows bounded, application-reported
version and revision data when a producer supplies it; absent identity remains **NO DATA**. Use the
[DSPACE release-integrity runbook](observability-dspace-release-integrity.md) and the existing
DSPACE release-integrity row for runtime proof, and use the specialized token.place rows and
[token.place incident runbooks](tokenplace-incident-runbooks.md) for relay diagnostics rather than
inferring either from this overview.
