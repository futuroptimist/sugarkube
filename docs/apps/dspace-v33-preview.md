# DSPACE v3.3 public preview lane

**Preparation only.** No namespace, release, DNS, tunnel, credentials, or monitoring
changes are applied by merging this work. This lane never qualifies the canonical
3.1.0 release, and its deployment must wait until the staging soak concludes or an
explicitly approved separate window. The owner performs each live operation;
GitHub Actions only builds and tests artifacts, not cluster state.

The planned URL is `https://v3-3-staging.democratized.space`. This is not an active
route. It is an experimental view of the reviewed `v3.3` branch, not a semantic
application release. The application displays its actual package version and
source revision until 3.3 is released. See the [main preview design](../main-preview.md)
and [DSPACE release runbook](dspace.md) for the distinction from staging.

| Boundary | Preview lane |
| --- | --- |
| Cluster | Explicit staging context `sugar-staging`; every node has `sugarkube.cluster=sugar` and `sugarkube.env=staging` (or legacy `int`) |
| Namespace / release / private Service | `dspace-v33-preview` (not `dspace`) |
| Application | `DSPACE_ENV=preview`, QA cheats disabled, server chat proxy disabled |
| Image | `ghcr.io/democratizedspace/dspace-preview:v3.3-<full-sha>@<verified-arm64-child-digest>` |
| Chart | Separate local `dspace-v33-preview` chart 0.1.0, exact source and archive hash |
| Data and credentials | Browser-local data, no persistent storage, no Secret or service account token in workload |
| Capacity | 1 ARM64 pod, no surge; 500m / 768 MiB requests, 1 CPU / 1536 MiB limits |
| Metrics | Disabled (no ServiceMonitor, alert, synthetic probe, or canonical labels) |
| Network | Restricted pod security, namespace-wide deny ingress and egress, only shared Traefik ingress to HTTP 8080 |
| Public access | Separate activation, exact proposed host only, no default Ingress |

The Prometheus metric label `cluster="sugarkube-int"` is not a Kubernetes node
identity. Keep the exact node-label and environment checks; do not relabel nodes
or bypass the guard to force a preview rollout.

The [namespace boundary](../../apps/dspace-v33-preview-boundary.yaml) and
[chart](../../apps/dspace-v33-preview/Chart.yaml) are not imported by Flux or Kustomize.
The namespace owns its quota and network policies outside the Helm release so no
application rollback can remove the boundary. The fixed quota permits one pod
and no persistent claims, load balanced services or node ports. The Recreate
strategy avoids a second pod while upgrading. The separate application identity
cannot match the canonical `dspace` Service or its release-integrity selectors.

Namespace policy is **not** proof that the active networking implementation
enforces isolation. In particular node-local traffic may be exempt from normal
network policy. Keep the private candidate, or use a separate cluster, if the
actual sampled isolation checks fail. Do not add broad egress, network bypasses,
registry credentials, live inference tokens, telemetry keys or canonical release
secrets. The preview image itself must reject public server chat. An explicitly
configured direct browser provider is not a preview server proxy. The initial
image must be anonymously pullable on the preview cluster; if the separate
package is not readable, stop and separately review access or a preview-only
credential design. Never borrow the canonical image pull Secret.

## Owner operations

Use the exact reviewed Sugarkube checkout and Helm 3.17.3 on the operator host.
Have Python with PyYAML and official `oras` and GitHub CLI available. Neither CI
nor local development runs live commands. `capacity` is a read-only, separately
authorized planning step; run from the staging operator host with the explicit
staging kubeconfig. It reports conservative requested capacity, matching cluster
labels, existing preview boundary, ingress host collision and DNS resolution
status without outputting pod details, IP addresses, tokens or raw records.

```bash
KO="$HOME/.kube/config-sugarkube-staging"
python3 scripts/dspace_v33_preview_operator.py capacity --kubeconfig "$KO"
```

This requires one eligible Ready ARM64 node with at least 1 CPU, 1280 MiB memory,
and 256 MiB ephemeral-storage request headroom (including safety margin). These
are scheduling observations, not proof of future load or policy enforcement.
An existing namespace must match the dedicated labels, exact quota, and both
network policies; an existing release requires its actual expected revision.
A DNS response does not prove ownership or a valid route. The staging tunnel
and external DNS configuration are managed outside this lane; do not add routes
or change managed DNS during planning.

### 1. Select reviewed artifacts and plan

From the upstream DSPACE repository, the owner manually dispatches
`Build and publish GHCR image` (`.github/workflows/ci-image.yml`) on the reviewed
`v3.3` branch SHA, using the preview-only dispatch. Use the artifact
`dspace-v33-preview-receipt-<run-id>-<attempt>` (`preview-image-receipt.json`).
A canonical image, main tag, staging approval or production receipt is never an
input. The operator guard independently checks exact successful owner dispatch,
compares the downloaded receipt bytes, verifies the OCI manifest/index bytes,
checks both Linux platform children and image config source/build identity, and
pins the verified ARM64 child. The DSPACE PR and its actual producer run are
independent prerequisites; this infrastructure PR cannot supply them.

Package the chart from its exact reviewed Sugarkube source, record archive bytes
and the source revision, and keep both unchanged. Chart archive members must
byte-match the reviewed source, not just its chart version. Keep the receipt,
archive, and checksum outside the checkout. Use a private working directory:

```bash
umask 077
WORK=$(mktemp -d "$HOME/dspace-preview.XXXXXXXX")
helm package apps/dspace-v33-preview --destination "$WORK"
CHART="$WORK/dspace-v33-preview-0.1.0.tgz"
CHART_SOURCE=$(git rev-parse HEAD)
CHART_DIGEST="sha256:$(sha256sum "$CHART" | awk '{print $1}')"
# Set RECEIPT to the exact downloaded preview-image-receipt.json.
python3 scripts/dspace_v33_preview_operator.py plan \
  --image-receipt "$RECEIPT" --chart-archive "$CHART" \
  --chart-source "$CHART_SOURCE" --chart-digest "$CHART_DIGEST" \
  --action install --expected-revision 0
```

The plan performs an offline actual Helm render and fails on unknown fields,
wrong namespace, release, source, coordinates or any unapproved resource in the
render. It never contacts a registry, GitHub, Kubernetes or DNS. It prints the
exact confirmation binding source, chart digest, action and expected revision.

### 2. Private candidate install, upgrade or rollback

Repeat the same arguments with `preflight --kubeconfig "$KO"` instead of `plan`.
It verifies the actual upstream workflow artifact and registry bytes, then the
staging identity, capacity, boundary, release revision, and hostname inventory.
This is read-only and is not a runtime or public qualification.

Only after separate owner authorization and the applicable soak boundary, run
`apply` with the same arguments, `--kubeconfig "$KO"`, the complete exact
`--confirm` string from the plan and one explicit window acknowledgement:
`--maintenance-approved after-soak` or `--maintenance-approved separate-owner-window`.
These flags record the owner's authorization, not an automated soak proof. The
apply guard also requires that GitHub CLI identifies the owner account; a missing
login stops the operation rather than borrowing another identity.
Do not run concurrent operations or authorize a changed baseline from a stale
plan. A new private namespace is created only during an approved initial
install, before the actual pod; if creation fails partially, inspect the lane
and review exact missing objects rather than retrying blindly. A boundary
mismatch is never overwritten by this command.

The guard creates exactly one private release or applies a new reviewed artifact
with `--action upgrade --expected-revision <current>`. It never uses
`--reuse-values`, never updates the canonical release, and never creates an
Ingress on install or upgrade. Runtime verification requires one ready ARM64
pod, the exact digest and stored chart values, and live application identity,
QA-disabled root markup, telemetry disabled, disabled relay configuration, and
an unauthenticated chat denial. The command prints a sanitized JSON receipt;
retain it with the exact image receipt and chart archive for rollback. It does
not claim public availability. On a failure after mutation, stop and inspect
only the preview lane; do not treat a failed receipt as known good.

Rollback is an approved new Helm revision from the previous verified **private**
image receipt and chart archive, with `--action rollback --expected-revision
<current> --rollback-proof <previous-successful-private-receipt.json>`. This
returns the lane to private mode, rather than trusting unreviewed Helm history
or deleting the namespace. Retain exact chart source and image artifacts for
both current and previous versions. The tool never operates on `dspace` or
canonical staging release history.

### 3. Separately approve public activation

A successful local preview does not authorize public DNS or tunnel changes.
Review the exact route and the owner-managed DNS, tunnel, TLS and external DNS
behavior separately; creating an Ingress may cause external DNS to publish a
record automatically. This PR does not change their configuration. Do not
activate during the canonical soak. First rerender `--action activate
--expected-revision <current>` with the exact currently installed image and
chart, and review the explicit public-ingress delta. The only permitted host is
the one above. No other release or host gets touched.

The separately authorized activation command additionally requires
`--network-targets /reviewed/preview-network-targets.json` (owner-local, never
commit it). Use a mapping of the following names to two-element `[IP, TCP-port]`
arrays, with actual approved reachable coordinates:

- `kube-api`, `canonical-staging`, `staging-relay`, `cluster-dns`: actual Service
  addresses and ports (validated by the guard).
- `node-api`: the actual preview node's internal API address, port 6443. If the
  node-local exemption makes this reachable from the candidate, **do not activate**.
- `production`, `production-relay`: current resolved addresses of
  `democratized.space` and `token.place`, port 443.
- `private-lan`, `public-egress`: owner-approved, independently reachable test
  endpoints. No production requests or payloads; only bounded TCP connection
  checks. Cluster DNS additionally tests a known cluster DNS query over UDP.

Run on the authorized staging host with `dig`, where the positive controls
can reach each coordinate; if any control is unreachable or unverified the
proof fails. If the owner's Mac cannot reach ClusterIP services, an explicitly
authorized activation may instead use `--staging-node-positive-controls`.
This option is activation-only (not plan, preflight, install, upgrade or
rollback) and runs the same live positive controls via the existing
`pi@sugarkube3` SSH identity. The operator requires strict host-key checking,
the exact three staging nodes, matching staging-node hostname and internal
IPv4, and a Ready control node. The LAN sample must be a different Ready
staging node (not the preview node), port 22, and the public-egress sample
must resolve to `github.com:443`. The remote command receives only the nine
approved target coordinates on stdin and returns only bounded booleans,
including the cluster UDP DNS positive check. Do not install tools, move
credentials, or change SSH trust to make this work; a missing tool,
unrecognized host or failed control stops activation. No retained diagnostic
receipt can substitute for this fresh check. The default local path is
unchanged. The operator first rechecks the deployed private artifact and
runtime, then performs the bounded positive control from the host and sampled
negative checks from the exact preview pod. All samples must be blocked,
including node-local API and DNS. This test does not prove the behavior of
arbitrary network destinations or guarantee protection from a privileged node
administrator. The exact namespace/pod/release are checked again before the
Ingress is enabled. On activation, the guard renders the Service against the
actual qualified pod UID, atomically labels only that UID on the proven node,
and creates a separate UID-named public Service and its single reviewed Ingress.
The private Service remains unchanged; its existing endpoint records cannot be
reused for public traffic. The guard verifies ownership and ready target identity
of the public EndpointSlice records against the actual qualified pod and node.
The Deployment template never carries the qualification label. A replacement
pod therefore cannot receive public requests, even if it appears between the
network test and the final runtime verification or later restarts on a new node.
The offline public plan contains only a synthetic UID; it is replaced with the
actual qualified identity before a live operation. If a post-activation proof
fails, the guard withdraws the reviewed preview Ingress (not DNS), verifies its
absence and stops; inspect isolated Helm state before retrying. If a replacement
occurs later, the public Service has no qualified endpoint. Restore the lane to
private and qualify the new pod before reactivating. If a sample fails, retain
the private candidate and review network isolation or use a separate cluster;
never loosen the gate.

Once separately approved DNS, tunnel and TLS routing is complete, verify the
actual public HTTPS root, `/healthz`, `/config.json`, `/build-info.json`, browser
QA-cheat absence, chat proxy denial, and the representative World entry from a
signed-out desktop and mobile browser; compare identity with the private
receipt. Verify that existing staging and production hosts still serve their
original approved artifacts and that no preview target joins the staging
release-integrity alert group. Do not count a successfully created Ingress as
public verification. If verification fails, keep or restore the last approved
private artifact and diagnose only this preview. External DNS uses an upsert
policy; removal of Ingress does not guarantee that its DNS record is removed.
Any DNS cleanup requires the owner's independent approval.
