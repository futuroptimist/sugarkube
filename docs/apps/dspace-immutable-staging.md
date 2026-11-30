# Stage an immutable DSPACE pair without a release alias

This command uses the existing guarded staging deployment. It does not publish
artifacts, require a release tag, create a separate pre-deploy evidence record,
or authorize production. DSPACE owns release selection and final QA evidence.

1. Select the reviewed DSPACE source, its immutable AMD64 and ARM64 image
   index, and its chart from the same source. Use DSPACE's existing coordinates
   and the unmodified native candidate image summary. Authenticate the summary
   from the official successful **Verify immutable candidate image** run and
   attempt as described in the [coordinate preflight](dspace-staging-coordinate-preflight.md).
2. From the authorized staging operator host, use the existing staging
   kubeconfig and Helm and ORAS authentication. The owner runs the guarded
   deployment with those exact inputs:

   ```sh
   just dspace-immutable-staging-deploy \
     /path/to/dspace-staging-coordinates.json \
     /path/to/candidate-image-summary.json \
     /path/to/private-rollout.json \
     /path/to/chat-smoke-runner \
     <operator-github-login>
   ```

   The wrapper verifies the registry bytes by digest, both native platform
   manifests, and the image and chart source identity. It pins both digests
   and uses the provided chart version for this invocation only.
   Render validation uses a local chart archive after Sugarkube verifies the OCI
   manifest digest and the Helm content layer size and digest. ORAS fetches
   both. This keeps registry status messages out of the resource inventory
   check. Helm still deploys the same digest-qualified OCI coordinate. Its
   deployment description binds the reservation to a hash of the actual
   candidate. After a successful rollout and runtime smoke test, preserve the
   private rollout output. It is operational evidence, not a QA checkoff
   or release authorization.

   The default image tag is the immutable main branch source tag. To use a
   different source-qualified tag or provider, supply the optional config,
   image tag and provider positional arguments. The selected tag must still
   resolve to the approved digest. No semantic image alias is read.
3. To reverify the exact rollout from the same trusted staging context:

   ```sh
   just dspace-reverify-immutable-staging \
     /path/to/private-rollout.json /path/to/chat-smoke-runner
   ```

   This read-only check validates both artifact digests again, checks Helm's
   revision, description and stored values, reruns the runtime verifier, and
   rejects drift. It prints the original rollout bytes' SHA-256 and the live
   runtime verification result. It does not write a release or promotion
   receipt. Never substitute planned coordinates or an earlier preflight
   result for the live check.

The historical manifest and production promotion path remain unchanged. An
immutable staging rollout is not accepted by the existing production promotion
gate or as a manifest rollback target. Keep a separate, previously approved
rollback target. To return to an immutable pair, use the guarded staging deploy
with that exact pair and collect its new rollout evidence.
