# DSPACE 3.1.0 staging before release tagging

This is an owner-run **staging** path. The Git tag and GHCR alias `v3.1.0` remain
untouched. It neither publishes images or charts nor authorizes production.
It does not change Helm `appVersion` or reserve a chart version.

1. Select the reviewed DSPACE source, its immutable AMD64/ARM64 image index,
   and a new chart from the same source. Obtain the existing
   `dspace-staging-coordinates.json` and the unmodified native
   `candidate-image-summary.json` for that image. Authenticate the summary from
   the official successful **Verify immutable candidate image** run and attempt
   as described in the [coordinate preflight](dspace-staging-coordinate-preflight.md).
   The owner authorizes this exact pair by running the normal guarded deployment.
   There is no new pre-deploy evidence file or corresponding pull request.
2. From an authorized staging operator host, with the existing staging kubeconfig
   and Helm/ORAS authentication, the owner runs:

   ```sh
   just dspace-immutable-staging-deploy \
     /path/to/dspace-staging-coordinates.json \
     /path/to/candidate-image-summary.json \
     /path/to/private-rollout.json \
     /path/to/chat-smoke-runner \
     <operator-github-login>
   ```

   The wrapper uses the existing guarded app deployment and runtime verifier.
   It checks the registry bytes by digest and verifies both native platform
   manifests, the image source and version, and the chart source and version. It
   uses the candidate chart version for this invocation only, not the checked-in
   legacy staging pin. The deployment pins both digests and records the successful
   Helm binding and runtime verification privately. Neither coordinates nor
   the rollout file alone are a release receipt.
3. Complete the [consolidated staging checks][run-sheet] on that exact pair:
   QA, observability, soak, and rollback verification. For the owner-reviewed
   staging sign-off, generate a local template from the actual rollout rather
   than retyping the coordinates:

   ```sh
   python3 scripts/dspace_finalized_staging_release.py \
     --rollout /path/to/private-rollout.json --print-acceptance-template \
     > /path/to/private-acceptance.json
   ```

   The generated template marks every check as not passed. Fill in the actual
   result for each check and a stable reference to its evidence, the UTC
   acceptance time, and the owner-reviewed acceptance reference. Archive the
   exact rollout bytes alongside the acceptance and supporting evidence. Do not
   include credentials, signed URLs, kubeconfig, or raw cluster objects.
4. After all required checks pass and the owner accepts their results, record the
   pair. The finalizer checks the exact rollout hash, pair, Helm revision, and
   acceptance record. It rereads the staging context, OCI artifacts and live
   Helm binding, reruns runtime verification, and checks for revision drift
   before writing anything.

   ```sh
   just dspace-finalize-staging-release \
     /path/to/private-rollout.json \
     /path/to/private-acceptance.json \
     /path/to/chat-smoke-runner
   ```

   Review and merge the generated
   `deployment-evidence/dspace/staging/release-candidates/<full-source-sha>.json`
   in Sugarkube. Keep the supporting rollout/acceptance evidence accessible to
   reviewers. DSPACE consumes only the exact reviewed Sugarkube commit, pinned
   by the release owner. The JSON itself is not a signature. Stop if staging
   drifts, any result is missing, or the source, chart, or image changes.
   Never substitute a preflight receipt or treat the template as evidence.

The historical manifest and production path are unchanged. A pre-alias staging
rollout or final release receipt is not accepted by the existing production
promotion gate. Connecting this new evidence to guarded production promotion
requires a separate compatibility change and separate production approval.

[run-sheet]: https://github.com/democratizedspace/dspace/pull/4939
