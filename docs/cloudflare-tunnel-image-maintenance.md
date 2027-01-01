# Guarded Cloudflare Tunnel image maintenance

This is the image-only maintenance path for the existing token-mode
`cloudflare/cloudflare-tunnel` Deployment. It does not qualify any deployment
automatically. The owner performs each live operation in a separately approved
window. Never run it in CI or invoke the legacy `cf-tunnel-install` to update a
live tunnel. That installer now stops on an existing connector regardless of
requested environment; its initial-install path remains available only for a
genuinely absent connector and release, with a create-only missing Secret after
the exact Helm claim. It does not reconcile an existing release, update its
token or perform an automatic reset, retry or rollback. Its non-staging branch
is not a production promotion path.

## Security pin and scope

Cloudflare's [October 20 certificate advisory](https://blog.cloudflare.com/emudhra-certificate-compromise/)
requires cloudflared 2026.10.2 or later. The [official 2026.12.2 release](https://github.com/cloudflare/cloudflared/releases/tag/2026.12.2)
is the reviewed candidate. Anonymous Docker registry manifest bytes and the
registry digest header agreed on the index and the two Linux child images:

| Architecture | SHA-256 digest |
| --- | --- |
| Index | `1984c699f48667554b8249e4f4953bf3d217ec20a9f6974a3770fb79712087e4` |
| AMD64 | `dc11db6ef602e6817b15649c3273ed7f468119fbe90d2879bcac2d2b5b52cf8a` |
| ARM64 | `e159df716ebed6bb27ebd57165c16744c034756bd1b28fff63390367bc9197a3` |

The official chart 0.3.2 archive SHA-256 is
`aeee41826367a6f082a5bf119ef357f54401611c52b641b94d279634d5aa0d27`.
Its Deployment template combines the repository and tag; the reviewed
Helm 3.19 offline render of the exact archive and current values emits the
full tag-plus-index reference, preventing a transient mutable image at initial
installation.

Keep the existing chart, token reference, namespace, configuration, public
routes, metrics, and ready replica count unchanged. No DNS, credentials,
Flux, Helm reinstall, reset, or application deployment belongs in this change.
The old WAN loss drill retains its historical pinned image and revision; do not
reinterpret that drill as proof for the new version.

## Owner prerequisites and staged execution

Before planning, review the existing [production resilience audit](production-resilience-audit.md)
and [DHCP recovery and backup requirements](ethernet-dhcp-recovery.md).
Retain the independently qualified node identity/quorum, verified backups,
network stability, and relevant recovery readiness evidence. For production,
complete a fresh read-only production audit; do not infer parity from staging.
The reviewed prerequisite receipt is stored privately. Provide its SHA-256
as an explicit owner attestation, not an automated proof of backup integrity.
Separately inventory the tunnel's actual approved dashboard hostnames and pass
the complete comma-separated list in `--approved-hosts`. Staging includes the
five existing apps and the public v3.3 preview at
`v3-3-staging.democratized.space`. The preview uses the verified health, config,
and play routes, not an assumed live probe. If the inventory differs, stop for
a reviewed update. This CLI has no Cloudflare credential or dashboard access.
Production remains blocked if any existing rollout prerequisites are unmet.
Maintenance checks existing connector labels cluster-wide, then exact
Deployment identity in the expected namespace; it is not an inventory of
unlabeled lookalike workloads. The initial-only installer separately refuses
any exact connector name or matching connector label in every namespace.

Run the script on an authorized operator host with an explicit kubeconfig and
its matching current context. Start with staging. These examples are an
interface description, not approval to execute on a live cluster:

```bash
python3 scripts/cloudflare_tunnel_image_upgrade.py plan \
  --env staging --kubeconfig "$STAGING_KUBECONFIG" \
  --prerequisite-sha256 "$REVIEWED_PREREQUISITE_SHA256" \
  --approved-hosts "$OWNER_CONFIRMED_HOSTS" --plan "$PRIVATE_PLAN"
```

The plan is read-only with respect to the cluster. It records a sanitized
snapshot, checks exact Helm release ownership and chart revision, expected
three ARM64 nodes, two current Ready pods on separate nodes with exact verified
image specifications and runtime digest representations,
the existing zero-unavailable / one-surge strategy, readiness-only probes,
a disruption budget, metrics discovery, fresh per-pod edge connections,
inactive alert rules and approved application health endpoints. It requires a
third Ready schedulable node with a free pod slot and no blocking taints, and
rejects nonzero resource requests or additional scheduling constraints rather
than assuming scheduler fit. This is not a scheduler simulation or an absolute
guarantee of admission. If production lacks any prerequisite, stop; do not
change its strategy or monitoring in this upgrade.

Review the private plan and its printed SHA-256. Apply only with a new explicit
owner approval of that exact checksum and a bounded maintenance window. Give
the window end as a timezone-qualified RFC3339 timestamp (for example, UTC with
`Z` or an explicit offset). The parser accepts Prometheus fractional seconds
through nanosecond precision and uses Python datetime microsecond precision
without changing the freshness or approval-window checks:

```bash
python3 scripts/cloudflare_tunnel_image_upgrade.py apply \
  --env staging --kubeconfig "$STAGING_KUBECONFIG" \
  --prerequisite-sha256 "$REVIEWED_PREREQUISITE_SHA256" \
  --approved-hosts "$OWNER_CONFIRMED_HOSTS" --plan "$PRIVATE_PLAN" \
  --confirm "$APPROVED_PLAN_SHA256" --window-end "$APPROVED_END_UTC"
```

The plan binds its canonical local path, the explicitly selected kubeconfig
path and file-content fingerprint, and a stable operation ID to its checksum.
The kubeconfig contents are never printed or retained, only the private
fingerprint. A canonical regular file no larger than one MiB is read through
one local descriptor, with identity and size checks before and after the read.
The helper rechecks it after preflight, before the patch, during
observation and before completion. Keep the selected local file and any
referenced files unchanged for the full operation. These checks are not an
atomic lock against concurrent local file replacement.

The attempt registry under `~/.local/state/sugarkube/cloudflare-image-attempts`
is owner-private and keyed by exact deployment/release/target identity, so a copied
or regenerated plan cannot silently retry the same operation on that operator
host. This is not a shared lock across hosts; an uncertain attempt on another host
requires explicit reconciliation of its private receipts before any further action.
Do not move or
delete the attempt records. An uncertain attempt requires owner diagnosis.
The plan expires after ten minutes. The apply rechecks the snapshot and
requires at least six minutes and no more than an hour remaining. An exclusive
private attempt receipt is written and synced before a single conditional
Deployment image patch. The registry directory and its parent entries through
the owner home are synced before mutation; if the local filesystem does not
support this durability check, the operation stops. After those checks and
the kubeconfig fingerprint, the approval checksum and maintenance window
are rechecked immediately before patch submission. The Deployment UID,
resource version, container name and old image must match.
There is no automatic retry, second patch, mutation to fix scheduling, or
automatic rollback. A stop after submission does not cancel the controller's
rollout: inspect read-only state before considering a new approved operation.
Private observation records retain each successful sampled pod/edge/route check.
A runtime may report either the reviewed multiarchitecture index digest or the
verified ARM64 child manifest digest. The [containerd implementation](https://github.com/containerd/containerd/blob/main/internal/cri/server/container_status.go)
explicitly permits the multiarchitecture index in its CRI image reference.
The [Kubernetes kubelet implementation](https://github.com/kubernetes/kubernetes/blob/v1.35.4/pkg/kubelet/kuberuntime/kuberuntime_container.go)
prefers the separate image ID when present and falls back to that reference.
The receipt records the actual digest and whether it was the verified index or
ARM64 manifest; an index is not direct observation of the child manifest.
The node identity and ARM64 architecture and the exact image specification
must still qualify. Unknown digests, including unqualified configuration
digests, stop the check.

The completion receipt includes a fresh image/replica, release, edge and route
check. A settled Deployment with two qualified target pods may still have
owned previous-image pods terminating, as described in the [Deployment documentation](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/#terminating-pods).
The helper waits read-only within the original approved deadline; unrelated
or excess pods fail closed. If both exact target pods are Ready before their
first healthy scrape, no other nonterminating pod exists, the approved routes
pass, and no fresh connector metric is invalid or unhealthy, the observation
is explicitly pending rather than evidence of a healthy edge. A mixed rollout
without a freshly healthy edge stops. Completion still requires fresh healthy
metrics for both target pods. Expected deleting pods are identified by the old
image specification, owner and node, not counted as Ready or qualified runtime
image evidence. Completion requires exactly two nonterminating target pods
with qualified runtime digests and no remaining terminating connectors. Polling cannot prove every controller transition was observed; the existing
zero-unavailable/one-surge strategy controls rollout ordering. There is no
cross-resource atomicity guarantee for node, route, metrics, or disruption-budget
state; any observed drift stops the helper. Observe public routes throughout the maintenance window. Test real
application behavior and long-lived connection recovery separately after the
change. Cloudflare [documents](https://developers.cloudflare.com/tunnel/guides/update-cloudflared/)
that stopping an old replica can disconnect existing long-lived HTTP,
WebSocket and TCP sessions. Do not promise uninterrupted streams.

After the staging receipt and app checks are accepted, separately approve a
production plan and window with its production kubeconfig and receipts.
The same interface accepts `--env prod`; it never alters production strategy
to satisfy a preflight. Do not combine it with the DSPACE production cutover.

## Emergency rollback

The previous image versions predate the security fix. Rollback is not a
normal maintenance action and must be separately approved, time-bound, and
followed by corrective action. If the forward deployment is settled but the
new version causes a regression, generate a new plan with
`--rollback-from "$FORWARD_PLAN" --emergency-rollback`. The original attempt
receipt must match; the existing release and image-independent template must
be unchanged. The rollback pins the exact old verified manifest rather than
an old mutable tag. Apply the newly approved plan with
`--emergency-rollback` and its own checksum and window. All same HA and
freshness conditions apply. Partial or uncertain rollouts require separate
owner diagnosis; never force a rollback or reinstall.
