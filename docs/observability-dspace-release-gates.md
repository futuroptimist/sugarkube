# DSPACE staging release gates

These six proposed critical alerts are **staging source only**, independent of the existing
[five release-integrity rules](observability-dspace-release-integrity.md).
The thresholds are provisional operator criteria, not thresholds learned from a traffic baseline.
This source change does not qualify a rollout, live delivery, recovery, production, or the complete
DSPACE release. The old integrity rules and their route are unchanged.

## Data and confidence

The scope is the staging DSPACE deployment with its exact five scrape labels:
`app=dspace`, `namespace=dspace`, `environment=staging`, `release=dspace`, and
`cluster=sugarkube-int`. Applicable instrumentation and label enumerations are defined in
[the pinned application metrics source](https://github.com/democratizedspace/dspace/blob/027028c029eb8c3bb374c3a18ad651214b329928/frontend/src/utils/metrics.js)
and [the pinned server Chat handler](https://github.com/democratizedspace/dspace/blob/027028c029eb8c3bb374c3a18ad651214b329928/frontend/src/pages/api/chat.ts).
The [pinned monitor](https://github.com/democratizedspace/dspace/blob/027028c029eb8c3bb374c3a18ad651214b329928/charts/dspace/templates/servicemonitor.yaml)
defines the 30-second application scrape interval.

The ratio and latency gates require all currently ready pods to have a unique healthy,
instrumented target with the currently approved revision. Their full 10- or 15-minute cohort
must remain stable. Observed eligible series must have fresh, reset-free, adequately sampled
history. Every target must contribute an eligible series; a partly measured cohort does not
produce a denominator. Histograms require the complete bounded bucket set and matching count.
[Prometheus 3 normalizes classic histogram boundaries](https://prometheus.io/docs/prometheus/latest/migration/#le-and-quantile-label-values)
on ingestion (for example, the integer boundary becomes a decimal label). The rule accepts
the canonical decimal representation and the corresponding legacy integer representation only
when each histogram has exactly one series per normalized boundary, all ten distinct boundaries,
and no unexpected boundary in the observation window. Equivalent duplicate or transitional
incomplete series make the denominator unqualified; aggregation uses normalized boundaries.
These deliberately conservative checks suppress ratios on missing, stale, reset, or mixed
rollout evidence rather than interpreting missing traffic as zero. A qualified zero denominator
means observed zero activity, a small denominator means insufficient volume, and an absent
denominator means unqualified evidence. Only a positive qualified denominator can supply a
zero numerator when no failure series is observed. These are operational signals, not a
mathematical proof that every request was recorded.

The current default token.place and explicit OpenAI user-key paths can call providers directly
from the browser. The declared server dependency and Chat counters do not prove that any
such request was observed. The optional operator-enabled server path is separate; the two
provider alerts only measure actual server-observed calls. Do not enable that path or generate
traffic just to make these alerts evaluable. Missing provider samples, including a disabled
server path, must remain unqualified, not a green provider result. Neither these alerts nor HTTP
success proves client-side decryption, rendering, privacy, or a complete Chat journey.

## Alert classes

### DspaceApplicationUnavailable

Fresh Kubernetes desired replicas are positive and available replicas are zero for five minutes.
The signal is deployment availability, not public application reachability. Inspect deployment,
pod and service readiness, and separately check the actual external route using the approved
operator procedure. Missing Kubernetes measurements alone do not page this rule.

### DspaceHttp5xxRatioHigh

At least five percent of eligible HTTP requests over ten minutes return a bounded 5xx status
with at least 20 estimated requests, sustained for five minutes. The denominator includes the
canonical bounded serving routes, including the unknown-route bucket and static assets; metrics
and health probes are excluded. Inspect the bounded status and route distribution; do not expose
request contents or treat an unknown route as a specific endpoint.

### DspaceHttpLatencyRegression

The 95th percentile of GET or HEAD server request durations for known interactive pages exceeds
500 milliseconds over ten minutes with at least 20 estimated observations, sustained for five
minutes. Proxy, health, static and unknown routes are excluded. Compare the same bounded route
cohort to a separately qualified baseline. The aggregate HTTP percentile from a historical soak
is not an interactive-route baseline.

### DspaceTokenplaceDependencyFailureRatioHigh

At least ten percent of eligible server-observed token.place dependency calls over fifteen
minutes report a bounded non-success outcome, with at least ten estimated calls, sustained
for five minutes. Validation and unknown errors are included: the signal does not assign
causality to the relay. Determine the actual provider topology and examine bounded outcome
counts. Browser-direct token.place traffic is outside this metric.

### DspaceChatTimeoutOrRateLimitSpike

At least three timeout or rate-limited outcomes and ten percent of eligible server-observed
Chat calls for the same bounded provider (token.place or OpenAI) over fifteen minutes,
sustained for five minutes. Do not combine providers or infer a browser-only failure.
Inspect the matching provider and bounded outcome distribution; the existing natural
synthetic Chat integrity check is a separate signal.

### DspaceRepeatedPodRestarts

At least three estimated container restarts on the same current running, non-deleting pod
identity with a nonempty UID over fifteen minutes, sustained for two minutes. Counter resets, stale history, and
separate replacement pod identities do not combine into a repeated-restart signal. Check
the pod's bounded restart status and deployment state without collecting private log contents.

## Routing and qualification

The staging Helm helper selects the additional canonical rule group; production does not
load it. Only these exact six names with application DSPACE, staging environment, staging
cluster and critical severity are eligible for the existing DSPACE PagerDuty receiver.
Other names or labels fall through to the existing null receiver. The separate synthetic-test
route and its dedicated file reference remain unchanged, as do the existing workload and
watchdog routes. Local rule and route fixtures are synthetic offline evidence only.

Before any separate approved live rollout, verify the full rendered staging values and
rule overlay, exact loaded rule expressions, labels, durations, receiver and file references.
Observe real, fresh eligible traffic and sufficient denominator per applicable provider.
Use a separately approved isolated exercise for positive and negative notification,
recovery, and external application reachability evidence; never generate real incident pages
as part of offline qualification. Do not assume the former staging soak or source-level tests
establish these six live alert classes. Production remains a separate decision.
