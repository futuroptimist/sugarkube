# token.place relay on Sugarkube

This guide documents the **relay-only** token.place deployment on Sugarkube.

- Sugarkube runs only `relay.py`.
- No in-cluster backend/GPU service is required.
- Compute nodes remain external (`server.py`, Tauri desktop app, Windows/Apple Silicon/Raspberry Pi nodes, etc.).
- Runtime is intentionally one replica, one Gunicorn worker, and in-memory state; verify the rendered Kubernetes Deployment contract includes `spec.strategy.type: Recreate` before rollout.
- In-memory state loss on pod restart is accepted at this stage.

For the broader app overview, see [`docs/apps/tokenplace.md`](./tokenplace.md).

## Canonical artifacts and release IDs

- Image: `ghcr.io/futuroptimist/tokenplace-relay`
- Chart: `oci://ghcr.io/futuroptimist/charts/tokenplace`
- Release: `tokenplace`
- Namespace: `tokenplace`
- Version pin: `docs/apps/tokenplace.version`
- Prod approved tag pin: `docs/apps/tokenplace.prod.tag`

## Values files

- Base values: `docs/examples/tokenplace.values.dev.yaml`
- Staging overlay: `docs/examples/tokenplace.values.staging.yaml`
- Prod overlay: `docs/examples/tokenplace.values.prod.yaml`

Defaults:

- Staging host: `staging.token.place`
- Production host: `token.place`

## Staging install/upgrade

First install:

```bash
just kubeconfig-env staging
TOKENPLACE_TAG=main-deadbee # replace with the immutable tag you want to deploy
just helm-oci-install release=tokenplace namespace=tokenplace chart=oci://ghcr.io/futuroptimist/charts/tokenplace values=docs/examples/tokenplace.values.dev.yaml,docs/examples/tokenplace.values.staging.yaml version_file=docs/apps/tokenplace.version default_tag="$TOKENPLACE_TAG" env=staging
```

Existing release upgrade:

```bash
just kubeconfig-env staging
TOKENPLACE_TAG=main-deadbee # replace with the immutable tag you want to deploy
just helm-oci-upgrade release=tokenplace namespace=tokenplace chart=oci://ghcr.io/futuroptimist/charts/tokenplace values=docs/examples/tokenplace.values.dev.yaml,docs/examples/tokenplace.values.staging.yaml version_file=docs/apps/tokenplace.version default_tag="$TOKENPLACE_TAG" env=staging
```

Preferred wrapper:

```bash
TOKENPLACE_TAG=main-deadbee # replace with the immutable tag you want to deploy
just tokenplace-oci-deploy env=staging tag="$TOKENPLACE_TAG"
```

## Staging validation

```bash
kubectl -n tokenplace get deploy,po,svc,ingress
kubectl -n tokenplace rollout status deploy/tokenplace --timeout=180s
curl -fsS https://staging.token.place/livez
curl -fsS https://staging.token.place/healthz
curl -fsS https://staging.token.place/
```

## Production promotion, deploy, and rollback

Promote the approved staging branch-SHA image tag. Semantic release tags such as
`v0.1.0` are distribution aliases, not production deployment coordinates.


```bash
TOKENPLACE_TAG=main-deadbee # replace with the approved staging branch-SHA tag
just tokenplace-oci-promote-prod tag="$TOKENPLACE_TAG"
```

Generic production upgrade with prod overlay:

```bash
just kubeconfig-env prod
TOKENPLACE_TAG=main-deadbee # replace with the approved staging branch-SHA tag
just helm-oci-upgrade release=tokenplace namespace=tokenplace chart=oci://ghcr.io/futuroptimist/charts/tokenplace values=docs/examples/tokenplace.values.dev.yaml,docs/examples/tokenplace.values.prod.yaml version_file=docs/apps/tokenplace.version default_tag="$TOKENPLACE_TAG" env=prod
```

Rollback using previous immutable tag:

```bash
just kubeconfig-env prod
TOKENPLACE_PREVIOUS_TAG=main-deadbee # replace with the prior immutable tag
just helm-oci-upgrade release=tokenplace namespace=tokenplace chart=oci://ghcr.io/futuroptimist/charts/tokenplace values=docs/examples/tokenplace.values.dev.yaml,docs/examples/tokenplace.values.prod.yaml version_file=docs/apps/tokenplace.version default_tag="$TOKENPLACE_PREVIOUS_TAG" env=prod
```

Rollback to previous Helm revision:

```bash
just kubeconfig-env prod
TOKENPLACE_REVISION=12 # replace with the known-good Helm revision
just tokenplace-rollback release=tokenplace namespace=tokenplace revision="$TOKENPLACE_REVISION" env=prod
```

Production validation:

```bash
kubectl -n tokenplace get deploy,po,svc,ingress
kubectl -n tokenplace rollout status deploy/tokenplace --timeout=180s
curl -fsS https://token.place/livez
curl -fsS https://token.place/healthz
curl -fsS https://token.place/
```

## Cloudflare tunnel guidance

Use the same DSPACE-style tunnel model:

- Cloudflare hostname routes point to Traefik, typically
  `http://traefik.kube-system.svc.cluster.local:80`.
- Staging/prod tunnel and DNS routes are configured outside Helm.
- The chart deploy does not create Cloudflare routes.
- Staging/prod overlays set `ingress.tls.enabled: true` so rendered Kubernetes Ingress includes `spec.tls` (with `tokenplace-staging-tls` and `tokenplace-prod-tls`).
- `cert-manager` and the referenced `ClusterIssuer` are assumed to already exist.

Helpful commands:

```bash
just cf-tunnel-route host=staging.token.place
just cf-tunnel-route host=token.place
```

## Troubleshooting

For GHCR login or PAT renewal, follow the
[credential renewal runbook](../ghcr_authentication.md), then verify chart visibility:

```bash
helm show chart oci://ghcr.io/futuroptimist/charts/tokenplace --version "$(grep -E '^[0-9]+\.[0-9]+\.[0-9]+' docs/apps/tokenplace.version | head -n1)"
```

App and logs:

```bash
just tokenplace-status
just tokenplace-debug-logs-env env=staging
just tokenplace-debug-logs-env env=prod
```

Ingress/Traefik/Tunnel:

```bash
just cluster-status
just traefik-status
just cf-tunnel-debug
```


## 0.1.0 release alignment

- Chart version: `0.1.0`
- Chart `appVersion`: `0.1.0`
- Git tag: `v0.1.0`
- Release image tag: `v0.1.0`
- Staging candidate image tag: `main-<shortsha>`

See [application workload inventory](workload-inventory.md) for supported chart
layouts and the offline render checks.


Do not carry one-off Helm `--set env.XDG_*=/tmp` overrides forward from the initial
staging incident. Use the reviewed chart defaults and environment-specific overlays.
