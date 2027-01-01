set shell := ["bash", "-euo", "pipefail", "-c"]
set export := true
set positional-arguments := true

export SUGARKUBE_CLUSTER := env('SUGARKUBE_CLUSTER', 'sugar')
export SUGARKUBE_SERVERS := env('SUGARKUBE_SERVERS', '1')
export K3S_CHANNEL := env('K3S_CHANNEL', 'stable')
export SUGARKUBE_MDNS_ABSENCE_GATE := env('SUGARKUBE_MDNS_ABSENCE_GATE', '1')
export SUGARKUBE_MDNS_ABSENCE_TIMEOUT_MS := env('SUGARKUBE_MDNS_ABSENCE_TIMEOUT_MS', '15000')
export SUGARKUBE_MDNS_ABSENCE_BACKOFF_START_MS := env('SUGARKUBE_MDNS_ABSENCE_BACKOFF_START_MS', '500')
export SUGARKUBE_MDNS_ABSENCE_BACKOFF_CAP_MS := env('SUGARKUBE_MDNS_ABSENCE_BACKOFF_CAP_MS', '4000')
export SUGARKUBE_MDNS_ABSENCE_JITTER := env('SUGARKUBE_MDNS_ABSENCE_JITTER', '0.25')
export SUGARKUBE_MDNS_ABSENCE_DBUS := env('SUGARKUBE_MDNS_ABSENCE_DBUS', '1')

default: up
    @true

up-dev:
    just --justfile "{{ justfile_directory() }}/justfile" up env=dev

up-staging:
    just --justfile "{{ justfile_directory() }}/justfile" up env=staging

up-prod:
    just --justfile "{{ justfile_directory() }}/justfile" up env=prod

up env='dev':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    if [ -z "${env_name}" ]; then
        printf 'ERROR: env must not be empty. Use env=dev|staging|prod.\n' >&2
        exit 1
    fi
    if [ "${env_name}" = "int" ]; then
        printf 'WARNING: env name "int" is deprecated; using env=staging.\n' >&2
        env_name="staging"
    fi

    # Select per-environment token if available
    if [ "${env_name}" = "dev" ] && [ -n "${SUGARKUBE_TOKEN_DEV-}" ]; then
        printf -v SUGARKUBE_TOKEN '%s' "${SUGARKUBE_TOKEN_DEV}"
        export SUGARKUBE_TOKEN
    fi
    if [ "${env_name}" = "staging" ] && [ -n "${SUGARKUBE_TOKEN_STAGING-}" ]; then
        printf -v SUGARKUBE_TOKEN '%s' "${SUGARKUBE_TOKEN_STAGING}"
        export SUGARKUBE_TOKEN
    fi
    if [ "${env_name}" = "prod" ] && [ -n "${SUGARKUBE_TOKEN_PROD-}" ]; then
        printf -v SUGARKUBE_TOKEN '%s' "${SUGARKUBE_TOKEN_PROD}"
        export SUGARKUBE_TOKEN
    fi

    export SUGARKUBE_ENV="${env_name}"
    export SUGARKUBE_SERVERS="{{ SUGARKUBE_SERVERS }}"
    # Default kubeconfig ownership/path to the sudo caller first, then current user, unless overridden.
    export SUGARKUBE_KUBECONFIG_USER="${SUGARKUBE_KUBECONFIG_USER:-${SUDO_USER:-$(id -un)}}"
    if [ -z "${SUGARKUBE_KUBECONFIG_HOME:-}" ] && [ "${SUGARKUBE_KUBECONFIG_USER}" = "$(id -un)" ] && [ -n "${HOME:-}" ]; then
        export SUGARKUBE_KUBECONFIG_HOME="${HOME}"
    elif [ -n "${SUGARKUBE_KUBECONFIG_HOME:-}" ]; then
        export SUGARKUBE_KUBECONFIG_HOME
    fi

    export SUGARKUBE_SUMMARY_FILE="$(mktemp -t sugarkube-summary.XXXXXX)"

    if [ -z "${SUGARKUBE_SUMMARY_LIB:-}" ] && [ -f "{{ invocation_directory() }}/scripts/lib/summary.sh" ]; then
        SUGARKUBE_SUMMARY_LIB="{{ invocation_directory() }}/scripts/lib/summary.sh"
    fi
    : "${SUGARKUBE_SUMMARY_LIB:=/home/pi/sugarkube/scripts/lib/summary.sh}"
    if [ ! -f "${SUGARKUBE_SUMMARY_LIB}" ] && [ -f "/home/pi/sugarkube/scripts/lib/summary.sh" ]; then
        SUGARKUBE_SUMMARY_LIB="/home/pi/sugarkube/scripts/lib/summary.sh"
    fi
    export SUGARKUBE_SUMMARY_LIB

    if [ "${SAVE_DEBUG_LOGS:-0}" = "1" ]; then
        if [ -z "${SUGARKUBE_LOG_FILTER:-}" ] && [ -f "{{ invocation_directory() }}/scripts/filter_debug_log.py" ]; then
            SUGARKUBE_LOG_FILTER="{{ invocation_directory() }}/scripts/filter_debug_log.py"
        fi
        : "${SUGARKUBE_LOG_FILTER:=/home/pi/sugarkube/scripts/filter_debug_log.py}"
        if [ ! -f "${SUGARKUBE_LOG_FILTER}" ] && [ -f "/home/pi/sugarkube/scripts/filter_debug_log.py" ]; then
            SUGARKUBE_LOG_FILTER="/home/pi/sugarkube/scripts/filter_debug_log.py"
        fi
        if [ -f "${SUGARKUBE_LOG_FILTER}" ]; then
            : "${SAVE_DEBUG_LOGS_DIR:=logs/up}"
            if mkdir -p "${SAVE_DEBUG_LOGS_DIR}" 2>/dev/null; then
                commit_hash="$(git -C "{{ invocation_directory() }}" rev-parse --short HEAD 2>/dev/null || git rev-parse --short HEAD 2>/dev/null || echo unknown)"
                timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
                hostname_safe="$(hostname | tr ' ' '-' | tr -cd '[:alnum:]._-')"
                log_basename="${timestamp}_${commit_hash}_${hostname_safe}_just-up-${SUGARKUBE_ENV}.log"
                log_dir="${SAVE_DEBUG_LOGS_DIR%/}"
                log_path="${log_dir}/${log_basename}"
                export SUGARKUBE_DEBUG_LOG_FILE="${log_path}"
                exec > >(python3 "${SUGARKUBE_LOG_FILTER}" --log "${log_path}" --source "just up ${SUGARKUBE_ENV}") 2>&1
            else
                printf 'WARNING: SAVE_DEBUG_LOGS=1 but unable to create %s\n' "${SAVE_DEBUG_LOGS_DIR}" >&2
            fi
        else
            printf 'WARNING: SAVE_DEBUG_LOGS=1 but %s is missing\n' "${SUGARKUBE_LOG_FILTER}" >&2
        fi
    fi

    if [ -f "${SUGARKUBE_SUMMARY_LIB}" ]; then
        # shellcheck disable=SC1090
        source "${SUGARKUBE_SUMMARY_LIB}"
    else
        summary::init() { :; }
        summary::section() { :; }
        summary::step() { :; }
        summary::kv() { :; }
        summary::emit() { :; }
    fi

    # Always emit summary on exit (best-effort)
    trap 'summary::emit || true' EXIT

    if ! command -v summary_run >/dev/null 2>&1; then
        summary_run() {
            local _label="$1"
            shift || true
            "$@"
            return "$?"
        }
    fi
    if ! command -v summary_skip >/dev/null 2>&1; then
        summary_skip() { :; }
    fi
    if ! command -v summary_finalize >/dev/null 2>&1; then
        summary_finalize() { :; }
    fi

    __sugarkube_up_cleanup_common() {
        local status="$1"
        if [ "${SUGARKUBE_DISABLE_WLAN_DURING_BOOTSTRAP:-1}" = "1" ] && \
            [ -f "${SUGARKUBE_RUNTIME_DIR:-${SUGARKUBE_RUN_DIR:-/run/sugarkube}}/wlan-disabled" ]; then
            sudo -E bash scripts/toggle_wlan.sh --restore || true
        fi
        if command -v summary::emit >/dev/null 2>&1; then
            summary::emit || true
        elif command -v summary_finalize >/dev/null 2>&1; then
            summary_finalize
        fi
        if [ -n "${SUGARKUBE_SUMMARY_FILE:-}" ]; then
            rm -f "${SUGARKUBE_SUMMARY_FILE}" 2>/dev/null || true
        fi
        if [ "${SAVE_DEBUG_LOGS:-0}" = "1" ] && [ -n "${SUGARKUBE_DEBUG_LOG_FILE:-}" ] && [ -f "${SUGARKUBE_DEBUG_LOG_FILE}" ]; then
            printf '\n[debug] Log saved to %s\n' "${SUGARKUBE_DEBUG_LOG_FILE}" >&2
        fi
        return "${status}"
    }

    __sugarkube_up_exit_trap() {
        local status="$?"
        __sugarkube_up_cleanup_common "${status}"
    }

    __sugarkube_up_signal_trap() {
        local signal="$1"
        local status="$?"
        trap - EXIT INT TERM
        __sugarkube_up_cleanup_common "${status}"
        case "${signal}" in
            INT) exit 130 ;;
            TERM) exit 143 ;;
        esac
    }

    trap '__sugarkube_up_exit_trap' EXIT
    trap '__sugarkube_up_signal_trap INT' INT
    trap '__sugarkube_up_signal_trap TERM' TERM

    summary_run "Dependencies" sudo -E scripts/install_deps.sh

    summary_run "Memory cgroup" "{{ scripts_dir }}/check_memory_cgroup.sh"

    # Preflight network/mDNS configuration
    if [ "${SUGARKUBE_CONFIGURE_AVAHI:-1}" = "1" ]; then
        summary_run "Avahi configure" sudo -E bash scripts/configure_avahi.sh
    else
        summary_skip "Avahi configure" "disabled"
    fi

    # Optionally bring WLAN down for deterministic bootstrap
    if [ "${SUGARKUBE_DISABLE_WLAN_DURING_BOOTSTRAP:-1}" = "1" ]; then
        summary_run "WLAN disable" sudo -E bash scripts/toggle_wlan.sh --down
    else
        summary_skip "WLAN disable" "disabled"
    fi

    if [ "${SUGARKUBE_SET_K3S_NODE_IP:-1}" = "1" ]; then
        if summary_run "Node IP configure" sudo -E bash scripts/configure_k3s_node_ip.sh; then
            :
        else
            status=$?
            printf 'ERROR: required Ethernet preparation failed; K3s installation blocked.\n' >&2
            exit "${status}"
        fi
    else
        summary_skip "Node IP configure" "disabled"
    fi

    # Proceed with discovery/join for subsequent nodes
    summary_run "k3s discover/install" sudo -E bash scripts/k3s-discover.sh

deps:
    sudo -E scripts/install_deps.sh

tailscale-install:
    scripts/tailscale_remote_ops.sh install

tailscale-up auth_key='':
    #!/usr/bin/env bash
    set -euo pipefail
    # Auth keys should be passed via env to avoid shell-interpolating secret values.
    if [ -n '{{ auth_key }}' ]; then
        export SUGARKUBE_TAILSCALE_AUTH_KEY='{{ auth_key }}'
    fi
    scripts/tailscale_remote_ops.sh up

tailscale-status:
    scripts/tailscale_remote_ops.sh status

tailscale-ssh-check target:
    scripts/tailscale_remote_ops.sh ssh-check "{{ target }}"

prereqs:
    @echo "[deprecated] Use 'just deps' instead of 'just prereqs'." >&2
    sudo -E scripts/install_deps.sh

# Check cluster health by displaying all nodes (guards against running before k3s is installed).
status:
    if ! command -v k3s >/dev/null 2>&1; then printf '%s\n' 'k3s is not installed yet.' 'Visit https://github.com/futuroptimist/sugarkube/blob/main/docs/raspi_cluster_setup.md.' 'Follow the instructions in that guide before rerunning this command.'; exit 0; fi
    sudo k3s kubectl get nodes -o wide

# Show a summarized status of the HA cluster, Helm CLI, and Traefik ingress.

# This is a read-only health dashboard for debugging and quick checks.
cluster-status:
    #!/usr/bin/env bash
    set -euo pipefail

    scripts/ensure_user_kubeconfig.sh || true
    if [ -z "${KUBECONFIG:-}" ]; then
        export KUBECONFIG="${HOME}/.kube/config"
    fi

    kubectl_ok=0
    if kubectl version >/dev/null 2>&1; then
        kubectl_ok=1
    fi

    if [ ! -r "${KUBECONFIG}" ]; then
        echo "WARNING: kubeconfig missing at ${KUBECONFIG}; kubectl may fail." >&2
    fi

    echo "=== Cluster nodes (kubectl get nodes) ==="
    if [ "${kubectl_ok}" -eq 0 ]; then
        echo "kubectl is not configured for this cluster (or the API server is unreachable)."
        echo "Check that KUBECONFIG is set correctly and that the k3s server is running."
    else
        kubectl get nodes -o wide
    fi

    echo
    echo "=== Helm status (CLI on this node) ==="
    helm version --short || echo "Helm is not installed or not on PATH."
    which helm || echo "No helm binary found on PATH."

    echo
    echo "=== Traefik status (pods and service in kube-system) ==="
    if [ "${kubectl_ok}" -eq 0 ]; then
        echo "Skipping Traefik checks because kubectl cannot reach the cluster."
    else
        kubectl -n kube-system get pods -l app.kubernetes.io/name=traefik \
          || echo "No Traefik pods"
        kubectl -n kube-system get svc -l app.kubernetes.io/name=traefik \
          || echo "No Traefik service"
    fi

    echo
    echo "=== Ingress classes (cluster-wide) ==="
    if [ "${kubectl_ok}" -eq 0 ]; then
        echo "Skipping ingress class checks because kubectl cannot reach the cluster."
    else
        kubectl get ingressclass || echo "No ingress classes found."
    fi

# Run twice per server during initial bring-up to build a 3-node HA control plane.
ha3 env='dev':
    SUGARKUBE_SERVERS=3 just --justfile "{{ justfile_directory() }}/justfile" up {{ quote(env) }}

ha3-dev:
    just --justfile "{{ justfile_directory() }}/justfile" ha3 env=dev

ha3-staging:
    just --justfile "{{ justfile_directory() }}/justfile" ha3 env=staging

ha3-prod:
    just --justfile "{{ justfile_directory() }}/justfile" ha3 env=prod

# Remove the control-plane NoSchedule taint from all nodes so they can run workloads.
# This is intended for the homelab topology where all three HA control-plane nodes

# also act as workers.
ha3-untaint-control-plane:
    #!/usr/bin/env bash
    set -Eeuo pipefail

    scripts/ensure_user_kubeconfig.sh || true

    # Use user kubeconfig if available
    if [ -z "${KUBECONFIG:-}" ] && [ -r "$HOME/.kube/config" ]; then
        export KUBECONFIG="$HOME/.kube/config"
    fi

    # Probe whether kubectl can reach the cluster
    if ! kubectl get nodes >/dev/null 2>&1; then
        echo "ERROR: kubectl cannot reach the cluster (kubectl get nodes failed)." >&2
        echo "Check whether k3s is running and KUBECONFIG is set correctly." >&2
        echo "Tip: if you have a working k3s kubeconfig at /etc/rancher/k3s/k3s.yaml," >&2
        echo "you can create a user kubeconfig with:" >&2
        echo "  sudo mkdir -p \"$HOME/.kube\"" >&2
        echo "  sudo cp /etc/rancher/k3s/k3s.yaml \"$HOME/.kube/config\"" >&2
        echo "  sudo chown \"$(id -u):$(id -g)\" \"$HOME/.kube/config\"" >&2
        echo "  chmod 600 \"$HOME/.kube/config\"" >&2
        echo "Then re-run this command as your normal user." >&2
        exit 1
    fi

    if ! command -v jq >/dev/null 2>&1; then
        echo "ERROR: 'jq' is required but not installed. Please install 'jq' and try again." >&2
        exit 1
    fi

    echo "Untainting control-plane nodes so they can schedule workloads..."

    nodes=$(kubectl get nodes -o name)
    if [ -z "${nodes}" ]; then
        echo "No nodes found. Is the cluster up and kubeconfig configured?" >&2
        exit 1
    fi

    for node in ${nodes}; do
        node_name=${node#node/}

        echo
        echo "Node: ${node_name}"
        echo "Current taints:"
        kubectl get node "${node_name}" \
            -o custom-columns=NAME:.metadata.name,TAINTS:.spec.taints

        echo "Removing control-plane/master taints (if present)..."
        kubectl taint nodes "${node_name}" node-role.kubernetes.io/control-plane- || true
        kubectl taint nodes "${node_name}" node-role.kubernetes.io/master- || true

        remaining_taints=$(kubectl get node "${node_name}" -o json | jq -r '
            .spec.taints // []
            | map(select(
                (.key == "node-role.kubernetes.io/control-plane") or
                (.key == "node-role.kubernetes.io/master")
            ))
            | length
        ')

        if [ "${remaining_taints}" -eq 0 ]; then
            echo "Result: ${node_name} has no control-plane/master taints."
        else
            echo "Result: ${node_name} still has control-plane/master taints:"
            kubectl get node "${node_name}" \
                -o custom-columns=NAME:.metadata.name,TAINTS:.spec.taints
        fi
    done

    echo
    echo "Done. Current node taints:"
    kubectl get nodes -o custom-columns=NAME:.metadata.name,TAINTS:.spec.taints

# Capture sanitized logs to logs/up/ during cluster bring-up (useful for troubleshooting and documentation).
save-logs env='dev':
    SAVE_DEBUG_LOGS=1 just --justfile "{{ justfile_directory() }}/justfile" up {{ quote(env) }}

save-logs-dev:
    just --justfile "{{ justfile_directory() }}/justfile" save-logs env=dev

save-logs-staging:
    just --justfile "{{ justfile_directory() }}/justfile" save-logs env=staging

save-logs-prod:
    just --justfile "{{ justfile_directory() }}/justfile" save-logs env=prod

# Display the k3s node token needed for additional nodes to join the cluster.
cat-node-token:
    sudo cat /var/lib/rancher/k3s/server/node-token

mdns-harden:
    sudo -E bash scripts/configure_avahi.sh

mdns-selfcheck env='dev':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    if [ -z "${env_name}" ]; then
        printf 'ERROR: env must not be empty. Use env=dev|staging|prod.\n' >&2
        exit 1
    fi
    if [ "${env_name}" = "int" ]; then
        printf 'WARNING: env name "int" is deprecated; using env=staging.\n' >&2
        env_name="staging"
    fi

    export SUGARKUBE_ENV="${env_name}"
    env \
    SUGARKUBE_EXPECTED_HOST="$(hostname).local" \
    SUGARKUBE_SELFCHK_ATTEMPTS=10 \
    SUGARKUBE_SELFCHK_BACKOFF_START_MS=500 \
    SUGARKUBE_SELFCHK_BACKOFF_CAP_MS=500 \
    scripts/mdns_selfcheck.sh

node-ip-dropin:
    sudo -E bash scripts/configure_k3s_node_ip.sh

wlan-down:
    sudo -E bash scripts/toggle_wlan.sh --down

wlan-up:
    sudo -E bash scripts/toggle_wlan.sh --restore

mdns-reset:
    sudo bash -lc $'set -e\nif [ -f /etc/avahi/avahi-daemon.conf.bak ]; then\n  cp /etc/avahi/avahi-daemon.conf.bak /etc/avahi/avahi-daemon.conf\n  systemctl restart avahi-daemon\nfi\nfor SVC in k3s.service k3s-agent.service; do\n  if systemctl list-unit-files | grep -q "^$SVC"; then\n    rm -rf "/etc/systemd/system/$SVC.d/10-node-ip.conf" || true\n  fi\ndone\nsystemctl daemon-reload\n'

# Copy k3s kubeconfig to ~/.kube/config for the current user and persist KUBECONFIG.
kubeconfig env='':
    #!/usr/bin/env bash
    set -Eeuo pipefail
    env_input={{ quote(env) }}
    if [ -n "${env_input}" ]; then
        env_name="${env_input}"
        while [ "${env_name#env=}" != "${env_name}" ]; do
            env_name="${env_name#env=}"
        done
        if [ -z "${env_name}" ]; then
            printf 'ERROR: env must not be empty. Use env=dev|staging|prod.\n' >&2
            exit 1
        fi
        printf 'WARNING: `just kubeconfig env=...` is deprecated; use `just kubeconfig-env env=%s`.\n' "${env_name}" >&2
        just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env "${env_name}"
        exit 0
    fi
    export SUGARKUBE_KUBECONFIG_USER="$(id -un)"
    export SUGARKUBE_KUBECONFIG_HOME="${HOME}"
    sudo -E bash "{{ invocation_directory() }}/scripts/ensure_user_kubeconfig.sh"
    if [ ! -r "${HOME}/.kube/config" ]; then
        printf 'k3s kubeconfig not found at /etc/rancher/k3s/k3s.yaml yet; install k3s first.\n' >&2
        exit 0
    fi
    printf 'Kubeconfig ready at %s\n' "${HOME}/.kube/config"
    printf 'Reminder: open a new shell or run "source ~/.bashrc".\n'

kubeconfig-user:
    just --justfile "{{ justfile_directory() }}/justfile" kubeconfig

# Copy k3s kubeconfig to ~/.kube/config and rename context for the specified environment.
kubeconfig-env env='dev':
    #!/usr/bin/env bash
    set -euo pipefail
    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    if [ -z "${env_name}" ]; then
        printf 'ERROR: env must not be empty. Use env=dev|staging|prod.\n' >&2
        exit 1
    fi
    if [ "${env_name}" = "int" ]; then
        printf 'WARNING: env name "int" is deprecated; using env=staging.\n' >&2
        env_name="staging"
    fi
    user="${USER:-$(id -un)}"
    mkdir -p ~/.kube
    tmp_config="$(mktemp "${HOME}/.kube/config.candidate.XXXXXX")"
    cleanup() { rm -f "${tmp_config}"; }
    trap cleanup EXIT
    sudo cp /etc/rancher/k3s/k3s.yaml "${tmp_config}"
    sudo chown "$user":"$user" "${tmp_config}"
    chmod 600 "${tmp_config}"
    detected_env="$(python3 scripts/cluster_identity.py assert --kubeconfig "${tmp_config}" --env "${env_name}")"
    scope_name="sugar-${detected_env}"
    python3 scripts/update_kubeconfig_scope.py "${tmp_config}" "${scope_name}"
    mv "${tmp_config}" "${HOME}/.kube/config"
    trap - EXIT
    chmod 700 ~/.kube
    chmod 600 ~/.kube/config

# Read-only cluster identity detector based on Kubernetes node labels.
cluster-env-detect kubeconfig='':
    #!/usr/bin/env bash
    set -Eeuo pipefail
    kubeconfig_path={{ quote(kubeconfig) }}
    if [ -z "${kubeconfig_path}" ]; then
      kubeconfig_path="${KUBECONFIG:-${HOME}/.kube/config}"
    fi
    python3 scripts/cluster_identity.py detect --kubeconfig "${kubeconfig_path}"

# Fail closed unless the connected cluster's node labels match env.
assert-cluster-env env kubeconfig='':
    #!/usr/bin/env bash
    set -Eeuo pipefail
    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
      env_name="${env_name#env=}"
    done
    kubeconfig_path={{ quote(kubeconfig) }}
    if [ -z "${kubeconfig_path}" ]; then
      kubeconfig_path="${KUBECONFIG:-${HOME}/.kube/config}"
    fi
    python3 scripts/cluster_identity.py assert --kubeconfig "${kubeconfig_path}" --env "${env_name}"

kubeconfig-dev:
    just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env env=dev

kubeconfig-staging:
    just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env env=staging

kubeconfig-prod:
    just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env env=prod

origin_cert_guidance := """
  NOTE: cloudflared is still behaving like a locally-managed tunnel (looking for cert.pem / credentials.json).
  This happens when the connector token is invalid for remote-managed mode or the tunnel itself is not set to
  config_src="cloudflare".

  Please verify all of the following:
    - Copy the connector token from the Cloudflare dashboard snippet that looks like:

        cloudflared tunnel --no-autoupdate run --token <TOKEN>

      For a separately approved initial installation, the owner uses only <TOKEN> in $CF_TUNNEL_TOKEN
      (not an Access service token or the full command). Do not read or print the existing Secret value.
    - In the dashboard/API, confirm the tunnel is remote-managed (config_src="cloudflare"), not a locally-managed
      tunnel created solely with cert.pem + credentials.json.
    - Stop for owner diagnosis. Reconcile exact context, workload, release and Secret reference read-only.
      Reset, reinstall, token rotation or tunnel replacement require separate explicit owner approval.
"""

cf-tunnel-install env='dev' token='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    if [ -z "${env_name}" ]; then
        printf 'ERROR: env must not be empty. Use env=dev|staging|prod.\n' >&2
        exit 1
    fi
    if [ "${env_name}" = "int" ]; then
        printf 'WARNING: env name "int" is deprecated; using env=staging.\n' >&2
        env_name="staging"
    fi

    export KUBECONFIG="${HOME}/.kube/config"

    # Initial install only: prevent a requested dev alias from bypassing the live
    # connector maintenance guard. Check before namespace, credentials or Helm changes.
    assert_initial_tunnel_install() {
        # Inspect only Deployment names and labels; include exact name even if labels drift.
        existing_deployments=$(kubectl get deployment -A -o jsonpath='{range .items[*]}{.metadata.namespace}{"/"}{.metadata.name}{"|"}{.metadata.labels.app\.kubernetes\.io/name}{"\n"}{end}')
        existing_releases=$(helm list -A --all -o json)
        if grep -Eq '(^[^/]+/cloudflare-tunnel\||\|cloudflare-tunnel$)' <<<"${existing_deployments}" ||
           ! jq -e 'type == "array" and all(.[]; .name != "cloudflare-tunnel")' <<<"${existing_releases}" >/dev/null; then
            echo "STOP: existing tunnel or ambiguous discovery. Use guarded image-only maintenance." >&2
            exit 2
        fi
    }
    assert_initial_tunnel_install

    print_origin_cert_guidance() {
        cat >&2 <<'ORIGIN_CERT_GUIDANCE'
    {{ origin_cert_guidance }}
    ORIGIN_CERT_GUIDANCE
    }

    kubectl get namespace cloudflare >/dev/null 2>&1 || kubectl create namespace cloudflare

    create_initial_secret=no
    if kubectl -n cloudflare get secret tunnel-token -o name >/dev/null 2>&1; then
    echo "Using existing cloudflare/tunnel-token Secret; its value was not read or changed."
    else
    : "${token:=${CF_TUNNEL_TOKEN:-}}"
    if [ -z "${token}" ]; then
    echo "Set CF_TUNNEL_TOKEN or pass token=<tunnel-token> for the initial installation." >&2
    exit 1
    fi

    # Tolerate common Cloudflare dashboard copy/paste patterns so the Secret always gets just the JWT.
    token="$(printf '%s' "${token}" | tr -d '\r\n' | sed -e 's/^ *//' -e 's/ *$//')"
    if printf '%s' "${token}" | grep -qi '^export '; then
    token="${token#export }"
    token="$(printf '%s' "${token}" | sed -e 's/^ *//' -e 's/ *$//')"
    fi
    for prefix in token= TUNNEL_TOKEN= CF_TUNNEL_TOKEN=; do
    case "${token}" in
    ${prefix}*) token="${token#${prefix}}" ;;
    esac
    done
    if printf '%s' "${token}" | grep -q "cloudflared"; then
    token="$(printf '%s' "${token}" | awk '{print $NF}')"
    fi
    token="$(printf '%s' "${token}" | sed -e 's/^ *//' -e 's/ *$//')"

    token_len=${#token}
    if [ "${token_len}" -lt 16 ]; then
    echo "ERROR: CF_TUNNEL_TOKEN appears too short; copy the full token from the dashboard." >&2
    exit 1
    fi
    if ! printf '%s' "${token}" | grep -q '^eyJ'; then
    echo "WARNING: CF_TUNNEL_TOKEN does not look like a JWT (missing 'eyJ' prefix)." >&2
    echo "Ensure you copied the connector token from the 'tunnel run --token' snippet." >&2
    fi

    # Validate input before the initial Helm claim, but do not create the Secret yet.
    create_initial_secret=yes
    fi

    helm repo add cloudflare https://cloudflare.github.io/helm-charts --force-update
    helm repo update cloudflare

    values_file="{{ justfile_directory() }}/config/cloudflare-tunnel/values.yaml"
    monitoring_file="{{ justfile_directory() }}/config/cloudflare-tunnel/monitoring.yaml"
    chart_version="0.3.2"
    values_yaml=$(printf '%s\n' \
    'fullnameOverride: cloudflare-tunnel' \
    'image:' \
    '  repository: cloudflare/cloudflared' \
    '  tag: 2026.12.2@sha256:1984c699f48667554b8249e4f4953bf3d217ec20a9f6974a3770fb79712087e4' \
    'cloudflare:' \
    "  tunnelName: \"${CF_TUNNEL_NAME:-sugarkube-${env_name}}\"" \
    "  tunnelId: \"${CF_TUNNEL_ID:-}\"" \
    '  secretName: tunnel-token' \
    '  ingress: []')
    helm_values=(--version "${chart_version}" --values -)
    if [ "${env_name}" = "staging" ]; then
    helm_values=(--version "${chart_version}" --values "${values_file}" \
    --set-string "cloudflare.tunnelName=${CF_TUNNEL_NAME:-sugarkube-${env_name}}" \
    --set-string "cloudflare.tunnelId=${CF_TUNNEL_ID:-}")
    fi

    # Recheck after chart prep; Helm install refuses a concurrent/existing release.
    assert_initial_tunnel_install
    if ! helm install cloudflare-tunnel cloudflare/cloudflare-tunnel \
      --namespace cloudflare --create-namespace --wait=false "${helm_values[@]}" <<<"${values_yaml}"; then
        echo "Initial Helm install failed; stop without patching any existing connector." >&2
        exit 1
    fi

    # Helm's create-only release and Deployment name coordinate canonical installers.
    # Do not await Ready: a missing required Secret can prevent startup.
    assert_claimed_tunnel_install() {
        claimed_deployments=$(kubectl get deployment -A -o jsonpath='{range .items[*]}{.metadata.namespace}{"/"}{.metadata.name}{"|"}{.metadata.labels.app\.kubernetes\.io/name}{"\n"}{end}')
        claimed_connectors=$(grep -E '(^[^/]+/cloudflare-tunnel\||\|cloudflare-tunnel$)' <<<"${claimed_deployments}" || true)
        claimed_releases=$(helm list -A --all -o json)
        claimed_owner=$(kubectl -n cloudflare get deployment cloudflare-tunnel -o jsonpath='{.metadata.uid}{"|"}{.metadata.annotations.meta\.helm\.sh/release-name}{"|"}{.metadata.annotations.meta\.helm\.sh/release-namespace}')
        if [ "${claimed_connectors}" != 'cloudflare/cloudflare-tunnel|cloudflare-tunnel' ] ||
           ! jq -e 'type == "array" and ([.[] | select(.name == "cloudflare-tunnel")] | length == 1 and all(.[]; .namespace == "cloudflare" and .status == "deployed" and .chart == "cloudflare-tunnel-0.3.2"))' <<<"${claimed_releases}" >/dev/null ||
           ! grep -Eq '^[^|]+\|cloudflare-tunnel\|cloudflare$' <<<"${claimed_owner}"; then
            echo "STOP: initial tunnel ownership or connector discovery changed; no token creation or deployment patch." >&2
            exit 2
        fi
    }
    assert_claimed_tunnel_install
    if [ "${create_initial_secret}" = yes ]; then
        # The initial release now owns the exact connector. Create only; a concurrent
        # token Secret is not overwritten. Keep the token out of argv.
        printf '%s' "${token}" | jq -Rs '{"apiVersion":"v1","kind":"Secret","metadata":{"name":"tunnel-token","namespace":"cloudflare"},"type":"Opaque","stringData":{"token":.}}' |
          kubectl -n cloudflare create -f -
    fi

    # Force remote-managed token-mode authentication by injecting the TUNNEL_TOKEN env var and running cloudflared
    # exactly as documented for Kubernetes token deployments. Remove config/creds volumes entirely so the pod never
    # mounts credentials.json or any origin certificate material.
    deployment_patch='[
    {"op":"replace","path":"/spec/template/spec/volumes","value":[]},
    {"op":"replace","path":"/spec/template/spec/containers/0/env","value":[{"name":"TUNNEL_TOKEN","valueFrom":{"secretKeyRef":{"name":"tunnel-token","key":"token"}}}]},
    {"op":"replace","path":"/spec/template/spec/containers/0/volumeMounts","value":[]},
    {"op":"replace","path":"/spec/template/spec/containers/0/image","value":"cloudflare/cloudflared:2026.12.2@sha256:1984c699f48667554b8249e4f4953bf3d217ec20a9f6974a3770fb79712087e4"},
    {"op":"replace","path":"/spec/template/spec/containers/0/command","value":["cloudflared","tunnel","--no-autoupdate","--metrics","0.0.0.0:2000","run"]},
    {"op":"replace","path":"/spec/template/spec/containers/0/args","value":[]}
    ]'

    kubectl -n cloudflare patch deployment cloudflare-tunnel --type json --patch "${deployment_patch}"
    if [ "${env_name}" = "staging" ]; then
    staging_patch='[
    {"op":"replace","path":"/spec/template/spec/containers/0/image","value":"cloudflare/cloudflared:2026.12.2@sha256:1984c699f48667554b8249e4f4953bf3d217ec20a9f6974a3770fb79712087e4"},
    {"op":"replace","path":"/spec/replicas","value":2},
    {"op":"replace","path":"/spec/strategy","value":{"type":"RollingUpdate","rollingUpdate":{"maxUnavailable":0,"maxSurge":1}}},
    {"op":"add","path":"/spec/template/spec/affinity","value":{"podAntiAffinity":{"requiredDuringSchedulingIgnoredDuringExecution":[{"topologyKey":"kubernetes.io/hostname","labelSelector":{"matchLabels":{"app.kubernetes.io/name":"cloudflare-tunnel","app.kubernetes.io/instance":"cloudflare-tunnel"}}}]}}},
    {"op":"remove","path":"/spec/template/spec/containers/0/livenessProbe"},
    {"op":"add","path":"/spec/template/spec/containers/0/readinessProbe","value":{"httpGet":{"path":"/ready","port":2000},"initialDelaySeconds":10,"periodSeconds":10,"timeoutSeconds":2,"failureThreshold":3,"successThreshold":1}}
    ]'
    kubectl -n cloudflare patch deployment cloudflare-tunnel --type json --patch "${staging_patch}"
    # Production and development do not necessarily install the ServiceMonitor CRD.
    # These staging owner-scoped resources remain on ClusterIP and select only this release.
    kubectl apply -f "${monitoring_file}"
    fi

    # Allow up to 180s for rollout to complete; this accounts for image pull times and the deployment reaching ready state.
    if ! kubectl -n cloudflare rollout status deployment/cloudflare-tunnel --timeout=180s; then
    echo "cloudflare-tunnel rollout did not become ready; diagnostics:" >&2
    helm -n cloudflare status cloudflare-tunnel || true
    kubectl -n cloudflare get deploy,po -l app.kubernetes.io/name=cloudflare-tunnel || true
    kubectl -n cloudflare logs deploy/cloudflare-tunnel --tail=50 || true

    # Never delete both connectors to force a retry: that defeats the HA rollout contract and can
    # synchronize their restart backoff. Leave the live rollout intact for owner diagnosis.
    logs=$(kubectl -n cloudflare logs deploy/cloudflare-tunnel --tail=50 2>/dev/null || true)
    if printf '%s' "${logs}" | grep -Eq "Cannot determine default origin certificate path|client didn't specify origincert path"; then
        print_origin_cert_guidance
    fi
    exit 1
    fi

    printf '%s\n' \
    'Cloudflare Tunnel chart deployed in token mode.' \
    '- Secret: cloudflare/tunnel-token (key: token)' \
    "- Tunnel name: ${CF_TUNNEL_NAME:-sugarkube-${env_name}}" \
    '- Verify readiness: kubectl -n cloudflare get deploy,po -l app.kubernetes.io/name=cloudflare-tunnel' \
    '- Readiness endpoint: /ready must return 200'

# Read-only staging verification; never reads Secret data.
cf-tunnel-verify env='staging':
    scripts/verify_cloudflare_tunnel.sh {{ quote(env) }}

# Plan (default) or execute the staging-only, same-process Cloudflare WAN dependency-loss drill.
cf-tunnel-wan-dependency-loss-drill *args:
    scripts/cloudflare_wan_dependency_loss_drill.sh "$@"

# Hard reset the Cloudflare Tunnel resources in the cluster for a fresh cf-tunnel-install.
cf-tunnel-reset:
    #!/usr/bin/env bash
    set -Eeuo pipefail

    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"

    # Delete deployment, pods, and configmap; keep the Secret so the token isn't lost by default.
    kubectl -n cloudflare delete deploy cloudflare-tunnel --ignore-not-found=true
    kubectl -n cloudflare delete pod -l app.kubernetes.io/name=cloudflare-tunnel --ignore-not-found=true
    kubectl -n cloudflare delete configmap cloudflare-tunnel --ignore-not-found=true

    # Optionally, keep this commented out but documented for a full nuke:
    # kubectl -n cloudflare delete secret tunnel-token --ignore-not-found=true

    # Delete the Helm release (if present) to guarantee a clean slate.
    if helm -n cloudflare list --filter '^cloudflare-tunnel$' | grep -q cloudflare-tunnel; then
        helm -n cloudflare uninstall cloudflare-tunnel || true
    fi

    echo "Cloudflare Tunnel reset commands returned. Verify release/workload absence and retained Secret metadata; separate owner approval is required before initial installation."

# Show Cloudflare Tunnel status and recent logs (for debugging rollout failures).
cf-tunnel-debug:
    #!/usr/bin/env bash
    set -Eeuo pipefail

    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"

    print_origin_cert_guidance() {
        cat >&2 <<'ORIGIN_CERT_GUIDANCE'
    {{ origin_cert_guidance }}
    ORIGIN_CERT_GUIDANCE
    }

    echo "=== Helm release ==="
    helm -n cloudflare status cloudflare-tunnel || echo "No Helm release."

    echo
    echo "=== Deployment + pods ==="
    kubectl -n cloudflare get deploy,po -l app.kubernetes.io/name=cloudflare-tunnel -o wide || true

    echo
    echo "=== ConfigMap ==="
    echo "No ConfigMap created in token-only mode; configuration is passed via CLI args."

    echo
    echo "=== Deployment container + volumes ==="
    kubectl -n cloudflare get deploy cloudflare-tunnel -o yaml | sed -n '/containers:/,/volumes:/p' || true

    echo
    echo "=== Recent logs from one pod ==="
    POD=$(kubectl -n cloudflare get pods -l app.kubernetes.io/name=cloudflare-tunnel -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || echo "")
    if [ -n "$POD" ]; then
        logs=$(kubectl -n cloudflare logs "$POD" --tail=50 2>/dev/null || true)
        printf '%s\n' "${logs}"

        if printf '%s' "${logs}" | grep -Eq "Cannot determine default origin certificate path|client didn't specify origincert path"; then
            print_origin_cert_guidance
        fi
    else
        echo "No Cloudflare Tunnel pods to show logs for."
    fi

# Install cert-manager on clusters that do not run Flux.
cert-manager-install version='v1.14.4':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"

    helm repo add jetstack https://charts.jetstack.io --force-update
    helm repo update jetstack

    helm upgrade --install cert-manager jetstack/cert-manager \
        --namespace cert-manager \
        --create-namespace \
        --version "{{ version }}" \
        --set installCRDs=true \
        --set global.leaderElection.namespace=cert-manager \
        --set-string extraArgs[0]=--dns01-recursive-nameservers-only \
        --set-string 'extraArgs[1]=--dns01-recursive-nameservers=1.1.1.1:53\,8.8.8.8:53' \
        --wait \
        --timeout 5m

    kubectl -n cert-manager wait --for=condition=Available deployment/cert-manager deployment/cert-manager-webhook deployment/cert-manager-cainjector --timeout=300s

# Create/update the staging Cloudflare DNS API token Secret from hidden input or stdin.
cert-manager-cloudflare-token-secret env:
    #!/usr/bin/env bash
    set -Eeuo pipefail
    env_input={{ quote(env) }}
    if [[ "${env_input}" == env=* ]]; then env_input="${env_input#env=}"; fi
    if [[ -z "${env_input}" || "${env_input}" == *=* ]]; then
        printf 'ERROR: env must be a non-empty value (for example, env=staging).\n' >&2
        exit 2
    fi
    export SUGARKUBE_ENV="${env_input}"
    python3 "{{ justfile_directory() }}/scripts/staging_cert_manager.py" install-token

# Report one staging certificate and its complete redacted ACME resource chain.
cert-manager-certificate-status namespace certificate env:
    #!/usr/bin/env bash
    set -Eeuo pipefail
    namespace_input={{ quote(namespace) }}; certificate_input={{ quote(certificate) }}; env_input={{ quote(env) }}
    if [[ "${namespace_input}" == namespace=* ]]; then namespace_input="${namespace_input#namespace=}"; fi
    if [[ "${certificate_input}" == certificate=* ]]; then certificate_input="${certificate_input#certificate=}"; fi
    if [[ "${env_input}" == env=* ]]; then env_input="${env_input#env=}"; fi
    for entry in "namespace:${namespace_input}" "certificate:${certificate_input}" "env:${env_input}"; do
        key="${entry%%:*}"; value="${entry#*:}"
        if [[ -z "${value}" || "${value}" == *=* ]]; then printf 'ERROR: %s must be a non-empty value (for example, %s=<value>).\n' "${key}" "${key}" >&2; exit 2; fi
    done
    SUGARKUBE_ENV="${env_input}" python3 "{{ justfile_directory() }}/scripts/staging_cert_manager.py" status --namespace "${namespace_input}" --certificate "${certificate_input}"

# Fail-closed structural authorization checks before attempting a staging renewal.
cert-manager-certificate-verify-authorization namespace certificate env:
    #!/usr/bin/env bash
    set -Eeuo pipefail
    namespace_input={{ quote(namespace) }}; certificate_input={{ quote(certificate) }}; env_input={{ quote(env) }}
    if [[ "${namespace_input}" == namespace=* ]]; then namespace_input="${namespace_input#namespace=}"; fi
    if [[ "${certificate_input}" == certificate=* ]]; then certificate_input="${certificate_input#certificate=}"; fi
    if [[ "${env_input}" == env=* ]]; then env_input="${env_input#env=}"; fi
    for entry in "namespace:${namespace_input}" "certificate:${certificate_input}" "env:${env_input}"; do
        key="${entry%%:*}"; value="${entry#*:}"
        if [[ -z "${value}" || "${value}" == *=* ]]; then printf 'ERROR: %s must be a non-empty value (for example, %s=<value>).\n' "${key}" "${key}" >&2; exit 2; fi
    done
    SUGARKUBE_ENV="${env_input}" python3 "{{ justfile_directory() }}/scripts/staging_cert_manager.py" verify-authorization --namespace "${namespace_input}" --certificate "${certificate_input}"

# Renew and verify exactly one staging certificate with a bounded wait and HTTPS checks.
cert-manager-certificate-recover namespace certificate host env timeout='600':
    #!/usr/bin/env bash
    set -Eeuo pipefail
    namespace_input={{ quote(namespace) }}; certificate_input={{ quote(certificate) }}; host_input={{ quote(host) }}; env_input={{ quote(env) }}; timeout_input={{ quote(timeout) }}
    if [[ "${namespace_input}" == namespace=* ]]; then namespace_input="${namespace_input#namespace=}"; fi
    if [[ "${certificate_input}" == certificate=* ]]; then certificate_input="${certificate_input#certificate=}"; fi
    if [[ "${host_input}" == host=* ]]; then host_input="${host_input#host=}"; fi
    if [[ "${env_input}" == env=* ]]; then env_input="${env_input#env=}"; fi
    if [[ "${timeout_input}" == timeout=* ]]; then timeout_input="${timeout_input#timeout=}"; fi
    for entry in "namespace:${namespace_input}" "certificate:${certificate_input}" "host:${host_input}" "env:${env_input}" "timeout:${timeout_input}"; do
        key="${entry%%:*}"; value="${entry#*:}"
        if [[ -z "${value}" || "${value}" == *=* ]]; then printf 'ERROR: %s must be a non-empty value (for example, %s=<value>).\n' "${key}" "${key}" >&2; exit 2; fi
    done
    SUGARKUBE_ENV="${env_input}" python3 "{{ justfile_directory() }}/scripts/staging_cert_manager.py" recover --namespace "${namespace_input}" --certificate "${certificate_input}" --host "${host_input}" --timeout "${timeout_input}"

# Apply non-Flux ClusterIssuers with an explicit email (no kustomize vars).
cert-manager-issuers-apply email:
    #!/usr/bin/env bash
    set -Eeuo pipefail

    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"
    email="{{ email }}"
    email="$(printf '%s' "${email}" | tr -d '\r\n' | sed -E 's/^[[:space:]]+|[[:space:]]+$//g')"
    case "${email}" in
        email=*|CERT_MANAGER_EMAIL=*)
            email="${email#*=}"
            email="$(printf '%s' "${email}" | tr -d '\r\n' | sed -E 's/^[[:space:]]+|[[:space:]]+$//g')"
            ;;
    esac
    if [ -z "${email}" ] || ! printf '%s' "${email}" | grep -Eq '^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$'; then
        echo "Pass a valid email, e.g. just cert-manager-issuers-apply email=ops@example.com." >&2
        exit 1
    fi
    CERT_MANAGER_EMAIL="${email}" python3 -c 'import pathlib, os, sys; tpl = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"); sys.stdout.write(tpl.replace("${CERT_MANAGER_EMAIL}", os.environ["CERT_MANAGER_EMAIL"]))' \
        "{{ justfile_directory() }}/platform/cert-manager/clusterissuers.nonflux.yaml" \
        | kubectl apply -f -

# Show cert-manager + issuer readiness and useful validation checks.
cert-manager-status:
    #!/usr/bin/env bash
    set -Eeuo pipefail
    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"

    echo "=== cert-manager controllers ==="
    kubectl -n cert-manager get deploy,po

    echo
    echo "=== cert-manager CRDs ==="
    kubectl get crd | grep 'cert-manager.io' || true

    echo
    echo "=== ClusterIssuers ==="
    kubectl get clusterissuer letsencrypt-staging letsencrypt-production -o wide

    echo
    echo "=== Certificates ==="
    kubectl get certificates --all-namespaces || true

    echo
    echo "=== Cloudflare DNS token secret ==="
    kubectl -n cert-manager get secret cloudflare-api-token

    echo
    echo "=== Recent cert-manager logs ==="
    kubectl -n cert-manager logs deploy/cert-manager --tail=80 || true

# Install the Helm CLI on the current node (idempotent; safe to re-run).

# Downloads a pinned release archive and verifies checksum before install.
helm-install:
    #!/usr/bin/env bash
    set -Eeuo pipefail

    if command -v helm >/dev/null 2>&1; then
        echo "Helm is already installed; nothing to do."
        helm version --short || true
        exit 0
    fi

    raw_helm_version="${HELM_VERSION:-v3.18.0}"
    helm_version="${raw_helm_version#v}"
    helm_version="v${helm_version}"
    if [[ ! "${helm_version}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+([-.][0-9A-Za-z.]+)?$ ]]; then
        echo "Invalid HELM_VERSION '${raw_helm_version}'. Use formats like '3.18.0' or 'v3.18.0'." >&2
        exit 1
    fi

    os="$(uname -s | tr '[:upper:]' '[:lower:]')"
    arch="$(uname -m)"
    case "${arch}" in
        x86_64) arch="amd64" ;;
        aarch64 | arm64) arch="arm64" ;;
        armv6l | armv7l) arch="arm" ;;
        *)
            echo "Unsupported architecture: ${arch}" >&2
            exit 1
            ;;
    esac
    filename="helm-${helm_version}-${os}-${arch}.tar.gz"
    base_url="https://get.helm.sh"

    tmpdir="$(mktemp -d)"
    trap 'rm -rf "${tmpdir}"' EXIT

    echo "Helm not found; installing ${helm_version} (${os}/${arch})..."
    curl -fsSL "${base_url}/${filename}" -o "${tmpdir}/${filename}"
    curl -fsSL "${base_url}/${filename}.sha256sum" -o "${tmpdir}/${filename}.sha256sum"
    (
        cd "${tmpdir}"
        if command -v sha256sum >/dev/null 2>&1; then
            sha256sum -c "${filename}.sha256sum"
        elif command -v shasum >/dev/null 2>&1; then
            expected_checksum="$(cut -d" " -f1 "${filename}.sha256sum")"
            actual_checksum="$(shasum -a 256 "${filename}" | awk '{print $1}')"
            if [ "${actual_checksum}" != "${expected_checksum}" ]; then
                echo "Checksum verification failed for ${filename}." >&2
                exit 1
            fi
            echo "${filename}: OK"
        else
            echo "No checksum tool found (need sha256sum or shasum)." >&2
            exit 1
        fi
    )

    tar -xzf "${tmpdir}/${filename}" -C "${tmpdir}"
    install_dir="/usr/local/bin"
    if [ ! -w "${install_dir}" ]; then
        install_dir="${HOME}/.local/bin"
        mkdir -p "${install_dir}"
        echo "Note: /usr/local/bin is not writable; installing Helm to ${install_dir}." >&2
        echo "Add \"export PATH=\\\"${install_dir}:\\$PATH\\\"\" to your shell profile if Helm is not found in new sessions." >&2
    fi
    install -m 0755 "${tmpdir}/${os}-${arch}/helm" "${install_dir}/helm"
    export PATH="${install_dir}:${PATH}"

    echo "Helm installed:"
    helm version --short

# Print the Helm version if installed.
helm-status:
    #!/usr/bin/env bash
    set -Eeuo pipefail

    if command -v helm >/dev/null 2>&1; then
        helm version --short
    else
        echo "Helm is not installed." >&2
        exit 1
    fi

# Diagnose Gateway API CRD ownership for Traefik (read-only; use apply=1 to delete CRDs).
traefik-crd-doctor apply='0' namespace='kube-system':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    crd_lib="{{ justfile_directory() }}/scripts/lib/traefik_crd.sh"
    if [ ! -f "${crd_lib}" ]; then
        echo "ERROR: Traefik CRD helper script missing at ${crd_lib}." >&2
        exit 1
    fi

    if ! command -v kubectl >/dev/null 2>&1; then
        echo "ERROR: kubectl is required to inspect Gateway API CRDs." >&2
        exit 1
    fi

    # shellcheck disable=SC1090
    source "${crd_lib}"

    namespace="{{ namespace }}"
    apply_arg="${apply:-0}"
    apply_flag="${TRAEFIK_CRD_DOCTOR_APPLY:-${apply_arg#*=}}"

    traefik_crd::classify_all "${namespace}"
    traefik_crd::print_report "${namespace}" "${apply_flag}"

    if [ "${#TRAEFIK_CRD_PROBLEMS[@]}" -gt 0 ]; then
        echo
        traefik_crd::print_problem_details
        traefik_crd::print_suggestions
    fi

    if [ "${apply_flag}" != "1" ]; then
        if [ "${#TRAEFIK_CRD_PROBLEMS[@]}" -gt 0 ]; then
            exit 1
        fi
        exit 0
    fi

    if [ "${#TRAEFIK_CRD_PROBLEMS[@]}" -eq 0 ]; then
        echo "No problematic Gateway API CRDs detected; nothing to apply."
        exit 0
    fi

    traefik_crd::print_apply_warning
    echo
    echo "Planned destructive commands:"
    echo "  kubectl delete crd ${TRAEFIK_CRD_PROBLEMS[*]}"
    echo "You can re-run 'just traefik-crd-doctor' after apply and then 'just traefik-status' to"
    echo "verify Traefik. Use 'just traefik-install' only if you intentionally manage Traefik"
    echo "outside the k3s addon."
    echo
    read -r -p "Proceed with these changes? [y/N]: " reply
    case "${reply}" in
        y|Y) ;;
        *) echo "Aborting without changes."; exit 1 ;;
    esac

    traefik_crd::apply_delete

    echo
    echo "Re-running diagnosis after apply..."
    traefik_crd::classify_all "${namespace}"
    traefik_crd::print_report "${namespace}" "${apply_flag}"

    if [ "${#TRAEFIK_CRD_PROBLEMS[@]}" -gt 0 ]; then
        exit 1
    fi

# Install Traefik as the cluster ingress using Helm.
# Run as a normal user (not root); ensures $HOME/.kube/config is readable by copying

# /etc/rancher/k3s/k3s.yaml if needed and uses it via KUBECONFIG for kubectl/helm.
traefik-install namespace='kube-system' version='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    if [ "$(id -u)" -eq 0 ] || [ -n "${SUDO_USER:-}" ]; then
        echo "ERROR: Do not run 'just traefik-install' with sudo." >&2
        echo "Run it as your normal user (e.g. pi) after kubeconfig is configured." >&2
        exit 1
    fi

    if [ -r "${HOME}/.kube/config" ]; then
        echo "User kubeconfig exists and is readable at ${HOME}/.kube/config."
    else
        if [ -f /etc/rancher/k3s/k3s.yaml ]; then
            echo "Creating a user kubeconfig from /etc/rancher/k3s/k3s.yaml..."
            sudo mkdir -p "${HOME}/.kube"
            sudo cp /etc/rancher/k3s/k3s.yaml "${HOME}/.kube/config"
            sudo chown -R "$(id -u):$(id -g)" "${HOME}/.kube"
            chmod 700 "${HOME}/.kube"
            chmod 600 "${HOME}/.kube/config"
        else
            echo "ERROR: No readable kubeconfig at ${HOME}/.kube/config." >&2
            echo "       /etc/rancher/k3s/k3s.yaml not found; install k3s or set up kubeconfig." >&2
            exit 1
        fi

        if ! kubectl version --client >/dev/null 2>&1; then
            echo "WARNING: kubectl client not found or not working." >&2
            echo "Helm may still fail if kubectl is missing." >&2
        fi
    fi

    export KUBECONFIG="${HOME}/.kube/config"

    if ! kubectl get nodes >/dev/null 2>&1; then
        echo "kubectl cannot reach the cluster (kubectl get nodes failed)." >&2
        echo "Check KUBECONFIG and k3s server status. Aborting Traefik install." >&2
        exit 1
    fi

    if kubectl -n "{{ namespace }}" get helmchart traefik >/dev/null 2>&1; then
        echo "WARNING: Traefik is already managed by the k3s HelmChart addon in" >&2
        echo "'{{ namespace }}'." >&2
        echo "Docs recommend verifying with 'just traefik-status' and" >&2
        echo "'just traefik-crd-doctor' instead." >&2
        echo "Continuing because 'just traefik-install' is an advanced override." >&2
    fi

    if ! command -v jq >/dev/null 2>&1; then
        echo "ERROR: 'jq' is required but not installed. Please install 'jq' and try again." >&2
        exit 1
    fi

    nodes_json=$(kubectl get nodes -o json)
    if echo "${nodes_json}" | jq -e '
        (.items | length > 0) and
        all(
          .items[];
          any(
            (.spec.taints // [])[]?;
            ((.key == "node-role.kubernetes.io/control-plane" or
              .key == "node-role.kubernetes.io/master") and
             .effect == "NoSchedule")
          )
        )
    ' >/dev/null; then
        echo "All nodes in this cluster are tainted as control-plane with NoSchedule and there are no" >&2
        echo "worker nodes. Traefik pods (which do not tolerate that taint by default) will remain" >&2
        echo "Pending and Helm will time out. For the dev ha3 topology, run 'just" >&2
        echo "ha3-untaint-control-plane' first to make the nodes schedulable, then re-run 'just" >&2
        echo "traefik-install'." >&2
        exit 1
    fi

    if ! command -v helm >/dev/null 2>&1; then
        echo "Helm is not installed. Run 'just helm-install' first" >&2
        echo "(see docs/raspi_cluster_operations.md), then re-run 'just traefik-install'." >&2
        exit 1
    fi

    helm repo add traefik https://traefik.github.io/charts --force-update
    helm repo update

    crd_lib="{{ justfile_directory() }}/scripts/lib/traefik_crd.sh"
    if [ ! -f "${crd_lib}" ]; then
        echo "ERROR: Traefik CRD helper script missing at ${crd_lib}." >&2
        exit 1
    fi

    # shellcheck disable=SC1090
    source "${crd_lib}"

    traefik_crd::classify_all "{{ namespace }}"
    traefik_crd::print_report "{{ namespace }}"

    if [ "${#TRAEFIK_CRD_PROBLEMS[@]}" -gt 0 ]; then
        echo "ERROR: Found existing Gateway API CRDs that are NOT owned by a Traefik Helm release in namespace '{{ namespace }}':" >&2
        echo "  ${TRAEFIK_CRD_PROBLEMS[*]}" >&2
        echo >&2
        traefik_crd::print_problem_details >&2
        echo >&2
        echo "Run 'just traefik-crd-doctor' for a detailed report and suggested kubectl commands." >&2
        exit 1
    fi

    if [ "${#TRAEFIK_CRD_PRESENT[@]}" -eq 0 ]; then
        echo "No existing Gateway API CRDs detected; Traefik will create them via the main chart."
    else
        echo "Existing Gateway API CRDs appear to be managed by a Traefik Helm release; proceeding with Helm install."
    fi

    helm_args=(
        upgrade --install traefik traefik/traefik
        --namespace "{{ namespace }}"
        --create-namespace
        --wait
        --timeout 5m
        --set service.type=ClusterIP
        --set experimental.kubernetesGateway.enabled=true
        --set providers.kubernetesGateway.enabled=true
        --set gateway.enabled=true
        --set gatewayClass.enabled=true
    )

    if [ -n "{{ version }}" ]; then
        helm_args+=(--version "{{ version }}")
    fi

    echo "Installing or upgrading Traefik via Helm in namespace '{{ namespace }}'..."
    if ! helm "${helm_args[@]}"; then
        echo "ERROR: Helm failed to install or upgrade the 'traefik' release in namespace '{{ namespace }}'." >&2
        echo "Helm status output:" >&2
        helm status traefik --namespace "{{ namespace }}" || echo "helm status failed" >&2
        if command -v kubectl >/dev/null 2>&1; then
            echo "Recent Traefik-related events (if any):" >&2
            kubectl -n "{{ namespace }}" get events --sort-by=.lastTimestamp \
                | grep -i traefik | tail -n 20 || true
        fi
        exit 1
    fi

    echo "Checking for Traefik Service 'traefik' in namespace '{{ namespace }}'..."
    if ! kubectl -n "{{ namespace }}" get svc traefik >/dev/null 2>&1; then
        echo "WARNING: Helm reports 'traefik' is deployed, but the Service 'traefik' was not found in namespace '{{ namespace }}'." >&2
        echo "Current Traefik-related Services in '{{ namespace }}':" >&2
        kubectl -n "{{ namespace }}" get svc | grep -i traefik || echo "  (none)" >&2
        echo "Current Traefik-related Deployments and Pods in '{{ namespace }}':" >&2
        kubectl -n "{{ namespace }}" get deploy,pods | grep -i traefik || echo "  (none)" >&2
        echo "You may need to inspect Helm status and pod logs for details:" >&2
        echo "  helm status traefik -n {{ namespace }}" >&2
        echo "  kubectl -n {{ namespace }} describe deploy traefik" >&2
        echo "  kubectl -n {{ namespace }} logs -l app.kubernetes.io/name=traefik" >&2
        exit 1
    fi

    echo "Traefik Service 'traefik' is present in namespace '{{ namespace }}'."

    traefik_crd::classify_all "{{ namespace }}"
    if [ "${#TRAEFIK_CRD_UNMANAGED[@]}" -gt 0 ]; then
        traefik_crd::adopt_unmanaged "{{ namespace }}" traefik
    fi

traefik-status namespace='kube-system':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    export KUBECONFIG="${HOME}/.kube/config"

    kubectl -n "{{ namespace }}" get svc,po -l app.kubernetes.io/name=traefik

cf-tunnel-route host='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    raw_host="{{ host }}"
    normalized_host="${raw_host#host=}"

    if [ -z "${normalized_host}" ]; then
        echo "Set host=<FQDN> (e.g., dspace-v3.example.com)." >&2
        exit 1
    fi

    svc_fqdn="traefik.kube-system.svc.cluster.local:80"

    printf '%s\n' \
        'Use the Cloudflare dashboard to create a route for:' \
        "  Hostname: ${normalized_host}" \
        "  Service URL: http://${svc_fqdn}" \
        '' \
        'Discover Traefik services:' \
        '  kubectl -n kube-system get svc -l app.kubernetes.io/name=traefik' \
        '' \
        'Dashboard steps are documented in docs/cloudflare_tunnel.md.'

_helm-oci-deploy release='' namespace='' chart='' values='' host='' version='' version_file='' tag='' default_tag='' env='' description='' app='' allow_install='false' mutation_marker='' preflight_complete='false':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    need_user_kubeconfig=0
    if [ -z "${KUBECONFIG:-}" ] && [ ! -r "${HOME}/.kube/config" ]; then
      need_user_kubeconfig=1
    elif [ "${KUBECONFIG:-}" = "/etc/rancher/k3s/k3s.yaml" ] && [ ! -r "${KUBECONFIG}" ]; then
      need_user_kubeconfig=1
    fi

    if [ "${need_user_kubeconfig}" -eq 1 ]; then
      scripts/ensure_user_kubeconfig.sh || true
    fi
    if [ -z "${KUBECONFIG:-}" ]; then
      export KUBECONFIG="${HOME}/.kube/config"
    fi
    raw_args=(
        {{ quote(release) }} {{ quote(namespace) }} {{ quote(chart) }} {{ quote(values) }} {{ quote(host) }} {{ quote(version) }}
        {{ quote(version_file) }} {{ quote(tag) }} {{ quote(default_tag) }} {{ quote(env) }} {{ quote(description) }} {{ quote(app) }}
    )

    release=""
    namespace=""
    chart=""
    values=""
    host=""
    version=""
    version_file=""
    tag=""
    default_tag=""
    requested_env=""
    description=""
    app=""

    normalize_prefixed_value() {
        local key="${1}"
        local value="${2}"

        # Trim surrounding whitespace without parsing quotes or backslashes as shell syntax.
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"

        while [[ "${value}" == "${key}="* ]]; do
            value="${value#${key}=}"
        done

        printf '%s' "${value}"
    }

    assign_if_empty() {
        local var_name="${1}"
        local var_value="${2}"

        if [ -z "${!var_name}" ]; then
            printf -v "${var_name}" '%s' "${var_value}"
        fi
    }

    for raw_index in "${!raw_args[@]}"; do
        raw_arg="${raw_args[${raw_index}]}"

        if [ -z "${raw_arg}" ]; then
            continue
        fi

        case "${raw_arg}" in
            release=*) release="${raw_arg#release=}" ;;
            namespace=*) namespace="${raw_arg#namespace=}" ;;
            chart=*) chart="${raw_arg#chart=}" ;;
            values=*) values="${raw_arg#values=}" ;;
            host=*) host="${raw_arg#host=}" ;;
            version=*) version="${raw_arg#version=}" ;;
            version_file=*) version_file="${raw_arg#version_file=}" ;;
            tag=*) tag="${raw_arg#tag=}" ;;
            default_tag=*) default_tag="${raw_arg#default_tag=}" ;;
            env=*) requested_env="${raw_arg#env=}" ;;
            description=*) description="${raw_arg#description=}" ;;
            app=*) app="${raw_arg#app=}" ;;
            *)
                case "${raw_index}" in
                    0) assign_if_empty release "${raw_arg}" ;;
                    1) assign_if_empty namespace "${raw_arg}" ;;
                    2) assign_if_empty chart "${raw_arg}" ;;
                    3) assign_if_empty values "${raw_arg}" ;;
                    4) assign_if_empty host "${raw_arg}" ;;
                    5) assign_if_empty version "${raw_arg}" ;;
                    6) assign_if_empty version_file "${raw_arg}" ;;
                    7) assign_if_empty tag "${raw_arg}" ;;
                    8) assign_if_empty default_tag "${raw_arg}" ;;
                    9) assign_if_empty requested_env "${raw_arg}" ;;
                    10) assign_if_empty description "${raw_arg}" ;;
                    11) assign_if_empty app "${raw_arg}" ;;
                esac
                ;;
        esac
    done

    release="$(normalize_prefixed_value release "${release}")"
    namespace="$(normalize_prefixed_value namespace "${namespace}")"
    chart="$(normalize_prefixed_value chart "${chart}")"
    values="$(normalize_prefixed_value values "${values}")"
    host="$(normalize_prefixed_value host "${host}")"
    version="$(normalize_prefixed_value version "${version}")"
    version_file="$(normalize_prefixed_value version_file "${version_file}")"
    tag="$(normalize_prefixed_value tag "${tag}")"
    default_tag="$(normalize_prefixed_value default_tag "${default_tag}")"
    requested_env="$(normalize_prefixed_value env "${requested_env}")"
    description="$(normalize_prefixed_value description "${description}")"
    app="$(normalize_prefixed_value app "${app}")"
    if [ -z "${requested_env}" ] && [ -n "${SUGARKUBE_ENV:-}" ]; then
      requested_env="${SUGARKUBE_ENV}"
    fi
    if [ -z "${requested_env}" ]; then
      echo "ERROR: env is required for helm-oci-install/helm-oci-upgrade." >&2
      echo "Pass env=<dev|staging|prod> or deliberately export SUGARKUBE_ENV before invoking this Helm helper." >&2
      exit 1
    fi
    if [ "${requested_env}" = "int" ]; then
      requested_env="staging"
    fi
    case "${requested_env}" in
      dev|staging|prod) ;;
      *) echo "ERROR: env must be one of dev|staging|prod." >&2; exit 1 ;;
    esac
    export SUGARKUBE_ENV="${requested_env}"

    image_tag="${tag}"
    if [ -z "${image_tag}" ] && [ -n "${default_tag}" ]; then
        image_tag="${default_tag}"
    fi
    if [ -n "${image_tag}" ]; then
      image_tag="$(python3 "{{ justfile_directory() }}/scripts/app_config.py" validate-tag "${image_tag}" --env "${requested_env}")"
    fi

    allow_install="$(normalize_prefixed_value allow_install {{ quote(allow_install) }})"

    if [ -z "${release}" ] || [ -z "${namespace}" ] || [ -z "${chart}" ]; then
        echo "Set release, namespace, and chart to deploy." >&2
        exit 1
    fi

    # Validate the explicit override now; values-derived hosts are checked by preflight.
    host="$(python3 "{{ justfile_directory() }}/scripts/app_chart.py" resolve-host \
      --values '' --host "${host}")"

    python3 "{{ justfile_directory() }}/scripts/cluster_identity.py" assert --kubeconfig "${KUBECONFIG}" --env "${requested_env}" >/dev/null

    chart_version="${version}"
    if [ -z "${chart_version}" ] && [ -n "${version_file}" ]; then
        if [ ! -f "${version_file}" ]; then
            echo "ERROR: resolved chart version file for env=${requested_env} does not exist: ${version_file}" >&2
            exit 2
        fi
        chart_version="$(
            sed -e 's/#.*$//' -e '/^[[:space:]]*$/d' "${version_file}" | head -n1 | tr -d '[:space:]' || true
        )"
        if [ -z "${chart_version}" ]; then
            echo "ERROR: resolved chart version file for env=${requested_env} is empty: ${version_file}" >&2
            exit 2
        fi
        if ! [[ "${chart_version}" =~ ^v?[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z][0-9A-Za-z.-]*)?(\+[0-9A-Za-z][0-9A-Za-z.-]*)?$ ]]; then
            echo "ERROR: resolved chart version file for env=${requested_env} contains malformed version '${chart_version}' at ${version_file}; expected semver like 3.1.0." >&2
            exit 2
        fi
    fi

    digest_chart=false
    if [[ "${chart}" == *@* ]]; then
      if ! [[ "${chart}" =~ ^oci://[^@[:space:]]+@sha256:[0-9a-f]{64}$ ]]; then
        echo "ERROR: digest-qualified OCI chart must match oci://...@sha256:<64 lowercase hex>." >&2
        exit 2
      fi
      digest_chart=true
    fi

    version_args=()
    if [ -n "${chart_version}" ] && [ "${digest_chart}" = false ]; then
        version_args+=(--version "${chart_version}")
    fi

    echo "app: ${release}"
    echo "env: ${SUGARKUBE_ENV:-unknown}"
    echo "image tag: ${image_tag:-<none>}"
    echo "chart ref: ${chart}"
    echo "chart version: ${chart_version:-<unversioned>}"
    echo "chart pin: ${version_file:-<inline version>}"
    echo 'NOTE: chart pins are explicit. `tag=...` changes only the image tag.'
    printf 'Run `just app-chart-status app=%s` before release deploys to check for newer published chart versions.\n' "${release}"
    printf 'Use `just app-chart-bump app=%s version=<version>` to intentionally update %s.\n' "${release}" "${version_file:-docs/apps/${release}.version}"
    if [ "${digest_chart}" = true ]; then
      helm show chart "${chart}" >/dev/null
    elif [ -n "${chart_version}" ]; then
      helm show chart "${chart}" --version "${chart_version}" >/dev/null
    fi

    value_args=()
    if [ -n "${values}" ]; then
        IFS=',' read -ra value_files <<< "${values}"
        for value_file in "${value_files[@]}"; do
            value_file="${value_file#"${value_file%%[![:space:]]*}"}"
            value_file="${value_file%"${value_file##*[![:space:]]}"}"
            if [ -n "${value_file}" ]; then
                value_args+=(-f "${value_file}")
            fi
        done
    fi

    set_args=()
    if [ -n "${host}" ]; then
        set_args+=(--set ingress.host="${host}")
    fi
    if [ -n "${image_tag}" ]; then
        set_args+=(--set image.tag="${image_tag}")
        set_args+=(--set image.pullPolicy=Always)
    fi

    if [[ "${chart}" == chart=* ]]; then
        echo "Internal bug: normalized chart still has leading 'chart=': '${chart}'" >&2
        exit 1
    fi

    chart_identity=''
    chart_base="${chart%@sha256:*}"
    case "${chart_base}" in
      oci://ghcr.io/democratizedspace/charts/dspace) chart_identity=dspace ;;
      oci://ghcr.io/futuroptimist/charts/tokenplace) chart_identity=tokenplace ;;
      oci://ghcr.io/futuroptimist/charts/danielsmith) chart_identity=danielsmith ;;
      oci://ghcr.io/futuroptimist/charts/jobbot3000) chart_identity=jobbot3000 ;;
      oci://ghcr.io/futuroptimist/charts/gitshelves) chart_identity=gitshelves ;;
    esac
    if [ -z "${app}" ]; then
      app="${chart_identity}"
    elif [ -n "${chart_identity}" ] && [ "${app}" != "${chart_identity}" ]; then
      echo "ERROR: explicit app=${app} conflicts with canonical chart identity ${chart_identity}." >&2
      exit 2
    fi
    if [ -z "${app}" ]; then
      echo "ERROR: direct Helm helpers require app=<onboarded-app> for mandatory render validation." >&2
      exit 2
    fi
    if [ -n "${app}" ]; then
      case "${app}" in
        dspace|tokenplace|danielsmith|jobbot3000|gitshelves) ;;
        *) echo "ERROR: app=${app} is not an onboarded Sugarkube application." >&2; exit 2 ;;
      esac
      if [ -z "${image_tag}" ]; then
        echo "ERROR: onboarded app=${app} requires a nonempty immutable image tag before Helm preflight." >&2
        exit 2
      fi
      if [ {{ quote(preflight_complete) }} != true ]; then
        python3 "{{ justfile_directory() }}/scripts/app_chart.py" preflight \
          --app "${app}" --env "${requested_env}" --tag "${image_tag}" \
          --chart "${chart}" --version "${chart_version}" --version-file "${version_file}" \
          --values "${values}" --release "${release}" --namespace "${namespace}" \
          --host "${host}" --pull-policy Always
      fi
    fi

    wait_for_rollouts() {
        local rollout_timeout="${SUGARKUBE_HELM_ROLLOUT_TIMEOUT:-180s}"

        if ! command -v kubectl >/dev/null 2>&1; then
            echo "WARNING: kubectl is not installed; skipping rollout-status feedback." >&2
            return 0
        fi

        # Parse stdout only; kubectl warnings and errors must remain on stderr.
        local kubectl_output=""
        if ! kubectl_output="$(
            kubectl -n "${namespace}" get deploy,statefulset,daemonset \
                -l "app.kubernetes.io/instance=${release}" -o name
        )"; then
            echo "ERROR: failed to query rollout workloads for release '${release}' in namespace '${namespace}' via label app.kubernetes.io/instance=${release}:" >&2
            echo "       ${kubectl_output}" >&2
            return 1
        fi

        local -a rollout_targets=()
        if [ -n "${kubectl_output}" ]; then
            mapfile -t rollout_targets <<< "${kubectl_output}"
        fi

        if [ ${#rollout_targets[@]} -eq 0 ]; then
            if ! kubectl_output="$(
                kubectl -n "${namespace}" get deploy,statefulset,daemonset \
                    -l "release=${release}" -o name
            )"; then
                echo "ERROR: failed to query rollout workloads for release '${release}' in namespace '${namespace}' via label release=${release}:" >&2
                echo "       ${kubectl_output}" >&2
                return 1
            fi

            if [ -n "${kubectl_output}" ]; then
                mapfile -t rollout_targets <<< "${kubectl_output}"
            fi
        fi

        if [ ${#rollout_targets[@]} -eq 0 ]; then
            if kubectl -n "${namespace}" get deploy "${release}" >/dev/null 2>&1; then
                rollout_targets=("deploy/${release}")
            fi
        fi

        if [ ${#rollout_targets[@]} -eq 0 ]; then
            echo "No rollout-tracked workloads found for release '${release}' in namespace '${namespace}'."
            return 0
        fi

        echo "Waiting for rollout completion (timeout: ${rollout_timeout})..."
        local target
        for target in "${rollout_targets[@]}"; do
            echo "  -> ${target}"
            if ! kubectl -n "${namespace}" rollout status "${target}" --timeout="${rollout_timeout}"; then
                echo "ERROR: rollout did not complete for ${target}." >&2
                return 1
            fi
        done
    }

    ensure_upgrade_target_exists() {
        if [ "${allow_install}" = "true" ]; then
            return 0
        fi

        if ! command -v helm >/dev/null 2>&1; then
            echo "ERROR: helm is not installed; cannot verify existing release before upgrade." >&2
            return 1
        fi

        local install_hint_args=("release=${release}" "namespace=${namespace}" "chart=${chart}")
        local upgrade_hint_args=("release=${release}" "namespace=${namespace}" "chart=${chart}")
        if [ -n "${values}" ]; then
            install_hint_args+=("values=${values}")
            upgrade_hint_args+=("values=${values}")
        fi
        if [ -n "${host}" ]; then
            install_hint_args+=("host=${host}")
            upgrade_hint_args+=("host=${host}")
        fi
        if [ -n "${version}" ]; then
            install_hint_args+=("version=${version}")
            upgrade_hint_args+=("version=${version}")
        fi
        if [ -n "${version_file}" ]; then
            install_hint_args+=("version_file=${version_file}")
            upgrade_hint_args+=("version_file=${version_file}")
        fi
        if [ -n "${tag}" ]; then
            install_hint_args+=("tag=${tag}")
            upgrade_hint_args+=("tag=${tag}")
        fi
        if [ -n "${default_tag}" ]; then
            install_hint_args+=("default_tag=${default_tag}")
            upgrade_hint_args+=("default_tag=${default_tag}")
        fi
        install_hint_args+=("env=${requested_env}")
        upgrade_hint_args+=("env=${requested_env}")
        install_hint_args+=("app=${app}")
        upgrade_hint_args+=("app=${app}")

        local install_hint_shape="just helm-oci-install release=${release} namespace=${namespace} chart=${chart} env=${requested_env} [values=...] [version=...] [version_file=...] [host=...] [tag=...] [default_tag=...]"
        local status_output=""
        if ! status_output="$(helm -n "${namespace}" status "${release}" 2>&1)"; then
            if grep -qiE '(release:[[:space:]]*not found|not[[:space:]-]*found)' <<< "${status_output}"; then
                {
                    echo "ERROR: helm-oci-upgrade requires an existing deployed release."
                    echo "Release '${release}' was not found in namespace '${namespace}'."
                    echo
                    echo "Fresh-cluster recovery note: during outage rebuilds (see outages/2026-05-18-sugarkube-ha-staging-dhcp-ip-reassignment),"
                    echo "run an equivalent install invocation first:"
                    echo "  ${install_hint_shape}"
                    echo
                    echo "Resolved example with current inputs:"
                    echo "  just helm-oci-install ${install_hint_args[*]}"
                    echo
                    echo "Helm status output:"
                    echo "  ${status_output}"
                } >&2
            else
                {
                    echo "ERROR: helm-oci-upgrade could not verify release '${release}' in namespace '${namespace}'."
                    echo "Resolve this Helm/Kubernetes access issue and retry the upgrade."
                    echo
                    echo "Helm status output:"
                    echo "  ${status_output}"
                } >&2
            fi
            return 1
        fi

        local release_status=""
        release_status="$(awk -F': *' '/^STATUS:/ {print tolower($2); exit}' <<< "${status_output}")"
        if [ "${release_status}" != "deployed" ]; then
            {
                echo "ERROR: helm-oci-upgrade requires an existing deployed release."
                echo "Release '${release}' in namespace '${namespace}' is '${release_status:-unknown}', not 'deployed'."
                echo
                echo "This is not a fresh-cluster missing-release case."
                echo "Do not run helm-oci-install against an existing non-deployed release object."
                echo
                echo "Repair the existing release first (for example: investigate, rollback, or uninstall cleanup),"
                echo "then retry steady-state upgrade once the release is healthy/deployed:"
                echo "  just helm-oci-upgrade ${upgrade_hint_args[*]}"
                echo
                echo "Helm status output:"
                echo "  ${status_output}"
            } >&2
            return 1
        fi
    }

    ensure_upgrade_target_exists

    render_args=(template "${release}" "${chart}" --namespace "${namespace}")
    if [ ${#value_args[@]} -gt 0 ]; then
        render_args+=("${value_args[@]}")
    fi
    if [ ${#set_args[@]} -gt 0 ]; then
        render_args+=("${set_args[@]}")
    fi
    if [ ${#version_args[@]} -gt 0 ]; then
        render_args+=("${version_args[@]}")
    fi
    helm "${render_args[@]}" | python3 "{{ justfile_directory() }}/scripts/observability_app_metrics.py" validate-render       --app "${app}" --env "${requested_env}" --release-namespace "${namespace}" --release-name "${release}" --input -

    helm_args=(upgrade "${release}" "${chart}" --namespace "${namespace}")

    if [ -n "${description}" ]; then
        helm_args+=(--description "${description}")
    fi

    if [ "${allow_install}" = "true" ]; then
        helm_args+=(--install --create-namespace)
    fi

    if [ ${#value_args[@]} -gt 0 ]; then
        helm_args+=("${value_args[@]}")
    fi

    if [ ${#set_args[@]} -gt 0 ]; then
        helm_args+=("${set_args[@]}")
    fi

    if [ ${#version_args[@]} -gt 0 ]; then
        helm_args+=("${version_args[@]}")
    fi

    mutation_marker={{ quote(mutation_marker) }}
    while [ "${mutation_marker#mutation_marker=}" != "${mutation_marker}" ]; do
      mutation_marker="${mutation_marker#mutation_marker=}"
    done
    [ -z "${mutation_marker}" ] || : > "${mutation_marker}"
    helm "${helm_args[@]}"
    wait_for_rollouts

helm-oci-install release='' namespace='' chart='' values='' host='' version='' version_file='' tag='' default_tag='' env='' description='' app='':
    @just _helm-oci-deploy {{ quote(release) }} {{ quote(namespace) }} {{ quote(chart) }} {{ quote(values) }} {{ quote(host) }} {{ quote(version) }} {{ quote(version_file) }} {{ quote(tag) }} {{ quote(default_tag) }} {{ quote(env) }} {{ quote(description) }} {{ quote(app) }} allow_install='true'

helm-oci-upgrade release='' namespace='' chart='' values='' host='' version='' version_file='' tag='' default_tag='' env='' description='' app='':
    @just _helm-oci-deploy {{ quote(release) }} {{ quote(namespace) }} {{ quote(chart) }} {{ quote(values) }} {{ quote(host) }} {{ quote(version) }} {{ quote(version_file) }} {{ quote(tag) }} {{ quote(default_tag) }} {{ quote(env) }} {{ quote(description) }} {{ quote(app) }} allow_install='false'

# Print resolved Sugarkube app deployment config for an app/environment.
app-config app env='staging' config='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    python3 "{{ justfile_directory() }}/scripts/app_config.py" json \
      --app {{ quote(app) }} \
      --env {{ quote(env) }} \
      --config {{ quote(config) }}

# DSPACE-only fail-closed recovery from previously finalized immutable evidence.
dspace-manifest-rollback env manifest evidence verifier="{{ justfile_directory() }}/scripts/dspace_runtime_verifier.py" confirm='' config='' kubeconfig='' smoke_runner='':
    #!/usr/bin/env bash
    set -Eeuo pipefail
    selected_env={{ quote(env) }}
    manifest_path={{ quote(manifest) }}
    evidence_path={{ quote(evidence) }}
    selected_env="${selected_env#env=}"
    manifest_path="${manifest_path#manifest=}"
    evidence_path="${evidence_path#evidence=}"
    verifier="{{ justfile_directory() }}/scripts/dspace_runtime_verifier.py"
    confirm=''
    config=''
    kubeconfig_path=''
    smoke_runner=''
    optional_values=(
      {{ quote(verifier) }}
      {{ quote(confirm) }}
      {{ quote(config) }}
      {{ quote(kubeconfig) }}
      {{ quote(smoke_runner) }}
    )
    optional_names=(verifier confirm config kubeconfig_path smoke_runner)
    for index in "${!optional_values[@]}"; do
      value="${optional_values[index]}"
      [ -n "${value}" ] || continue
      case "${value}" in
        verifier=*) verifier="${value#verifier=}" ;;
        confirm=*) confirm="${value#confirm=}" ;;
        config=*) config="${value#config=}" ;;
        kubeconfig=*) kubeconfig_path="${value#kubeconfig=}" ;;
        smoke_runner=*) smoke_runner="${value#smoke_runner=}" ;;
        *) printf -v "${optional_names[index]}" '%s' "${value}" ;;
      esac
    done
    if [ -z "${kubeconfig_path}" ]; then
      kubeconfig_path="${KUBECONFIG:-${HOME}/.kube/config}"
    fi
    rollback_command=(
      python3 "{{ justfile_directory() }}/scripts/dspace_manifest_rollback.py"
      --environment "${selected_env}"
      --manifest "${manifest_path}"
      --evidence "${evidence_path}"
      --verifier "${verifier}"
      --confirm "${confirm}"
      --config "${config}"
      --kubeconfig "${kubeconfig_path}"
    )
    if [ -n "${smoke_runner}" ]; then
      rollback_command+=(--smoke-runner "${smoke_runner}")
    fi
    "${rollback_command[@]}"

# Values-only production DSPACE metrics reconciliation at finalized immutable coordinates.
dspace-prod-metrics-reconcile baseline_manifest maintenance_target evidence smoke_runner kubeconfig verifier="{{ justfile_directory() }}/scripts/dspace_runtime_verifier.py" confirm='' config='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    normalize_argument() {
      local name="$1" value="$2" required="$3"
      if [[ "${value}" == "${name}="* ]]; then
        value="${value#"${name}="}"
      else
        case "${value}" in
          manifest=*|baseline_manifest=*|maintenance_target=*|evidence=*|smoke_runner=*|kubeconfig=*|verifier=*|confirm=*|config=*)
            echo "ERROR: ${name} must be positional or use the ${name}= prefix." >&2
            return 2
            ;;
        esac
      fi
      if [[ "${required}" == true && -z "${value}" ]]; then
        echo "ERROR: ${name} must not be empty." >&2
        return 2
      fi
      printf '%s' "${value}"
    }

    baseline_path="$(normalize_argument baseline_manifest {{ quote(baseline_manifest) }} true)"
    target_path="$(normalize_argument maintenance_target {{ quote(maintenance_target) }} true)"
    evidence_path="$(normalize_argument evidence {{ quote(evidence) }} true)"
    smoke_path="$(normalize_argument smoke_runner {{ quote(smoke_runner) }} true)"
    kubeconfig_path="$(normalize_argument kubeconfig {{ quote(kubeconfig) }} true)"
    verifier_path="{{ justfile_directory() }}/scripts/dspace_runtime_verifier.py"
    confirmation=''
    config_path=''
    optional_values=(
      {{ quote(verifier) }}
      {{ quote(confirm) }}
      {{ quote(config) }}
    )
    optional_names=(verifier_path confirmation config_path)
    for index in "${!optional_values[@]}"; do
      value="${optional_values[index]}"
      [ -n "${value}" ] || continue
      case "${value}" in
        verifier=*) verifier_path="$(normalize_argument verifier "${value}" true)" ;;
        confirm=*) confirmation="$(normalize_argument confirm "${value}" false)" ;;
        config=*) config_path="$(normalize_argument config "${value}" false)" ;;
        manifest=*|baseline_manifest=*|maintenance_target=*|evidence=*|smoke_runner=*|kubeconfig=*|verifier=*|confirm=*|config=*)
          echo "ERROR: unexpected argument prefix in ${value%%=*}=." >&2
          exit 2
          ;;
        *) printf -v "${optional_names[index]}" '%s' "${value}" ;;
      esac
    done

    reconciliation_command=(
      python3 "{{ justfile_directory() }}/scripts/dspace_manifest_rollback.py"
      --configuration-reconciliation
      --environment prod
      --baseline-manifest "${baseline_path}"
      --maintenance-target "${target_path}"
      --evidence "${evidence_path}"
      --smoke-runner "${smoke_path}"
      --kubeconfig "${kubeconfig_path}"
      --verifier "${verifier_path}"
      --confirm "${confirmation}"
      --config "${config_path}"
    )
    "${reconciliation_command[@]}"

# One-time, separately authorized repair of the revision-10 DSPACE pull policy incident.
dspace-prod-metrics-pull-policy-recover failed_evidence maintenance_target recovery_evidence smoke_runner kubeconfig verifier="{{ justfile_directory() }}/scripts/dspace_runtime_verifier.py" confirm='' config='':
    #!/usr/bin/env bash
    set -Eeuo pipefail
    failed_path={{ quote(failed_evidence) }}
    target_path={{ quote(maintenance_target) }}
    output_path={{ quote(recovery_evidence) }}
    smoke_path={{ quote(smoke_runner) }}
    kubeconfig_path={{ quote(kubeconfig) }}
    verifier_path={{ quote(verifier) }}
    confirmation={{ quote(confirm) }}
    config_path={{ quote(config) }}
    for variable in failed_path target_path output_path smoke_path kubeconfig_path; do
      value="${!variable}"
      case "${variable}:${value}" in
        failed_path:failed_evidence=*) value="${value#failed_evidence=}" ;;
        target_path:maintenance_target=*) value="${value#maintenance_target=}" ;;
        output_path:recovery_evidence=*) value="${value#recovery_evidence=}" ;;
        smoke_path:smoke_runner=*) value="${value#smoke_runner=}" ;;
        kubeconfig_path:kubeconfig=*) value="${value#kubeconfig=}" ;;
      esac
      [ -n "${value}" ] || { echo "ERROR: ${variable} must not be empty." >&2; exit 2; }
      printf -v "${variable}" '%s' "${value}"
    done
    [[ "${verifier_path}" != verifier=* ]] || verifier_path="${verifier_path#verifier=}"
    [[ "${confirmation}" != confirm=* ]] || confirmation="${confirmation#confirm=}"
    [[ "${config_path}" != config=* ]] || config_path="${config_path#config=}"
    python3 "{{ justfile_directory() }}/scripts/dspace_manifest_rollback.py" \
      --production-metrics-recovery --environment prod \
      --failed-evidence "${failed_path}" --maintenance-target "${target_path}" \
      --evidence "${output_path}" --smoke-runner "${smoke_path}" \
      --kubeconfig "${kubeconfig_path}" --verifier "${verifier_path}" \
      --confirm "${confirmation}" --config "${config_path}"

# Read-only DSPACE runtime, frontend, replica, and remote /chat proof.
dspace-release-verify env manifest smoke_runner config='' kubeconfig='' expected_helm_revision='':
    #!/usr/bin/env bash
    set -Eeuo pipefail
    selected_env={{ quote(env) }}
    manifest_path={{ quote(manifest) }}
    smoke_path={{ quote(smoke_runner) }}
    config_path=''
    kubeconfig_path=''
    expected_revision=''
    while [ "${manifest_path#manifest=}" != "${manifest_path}" ]; do manifest_path="${manifest_path#manifest=}"; done
    while [ "${selected_env#env=}" != "${selected_env}" ]; do selected_env="${selected_env#env=}"; done
    while [ "${smoke_path#smoke_runner=}" != "${smoke_path}" ]; do smoke_path="${smoke_path#smoke_runner=}"; done
    config_arg={{ quote(config) }}
    kubeconfig_arg={{ quote(kubeconfig) }}
    expected_revision_arg={{ quote(expected_helm_revision) }}
    optional_arguments=("${config_arg}" "${kubeconfig_arg}" "${expected_revision_arg}")
    for index in "${!optional_arguments[@]}"; do
      argument="${optional_arguments[${index}]}"
      [ -n "${argument}" ] || continue
      case "${argument}" in
        config=*) config_path="${argument#config=}" ;;
        kubeconfig=*) kubeconfig_path="${argument#kubeconfig=}" ;;
        expected_helm_revision=*) expected_revision="${argument#expected_helm_revision=}" ;;
        *)
          if [ "${index}" = 0 ]; then
            config_path="${argument}"
          elif [ "${index}" = 1 ]; then
            kubeconfig_path="${argument}"
          else
            expected_revision="${argument}"
          fi
          ;;
      esac
    done
    if [ ! -f "${smoke_path}" ] || [ ! -x "${smoke_path}" ]; then
      echo "ERROR: smoke_runner must be an existing executable file." >&2
      exit 2
    fi
    if [ -z "${kubeconfig_path}" ]; then
      export KUBECONFIG="${HOME}/.kube/config"
      just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env "${selected_env}"
      kubeconfig_path="${KUBECONFIG}"
    fi
    just --justfile "{{ justfile_directory() }}/justfile" assert-cluster-env "${selected_env}" "${kubeconfig_path}" >/dev/null
    if [ -n "${expected_revision}" ]; then
      live_revision="$(helm --kubeconfig "${kubeconfig_path}" status dspace --namespace dspace -o json | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')"
      if [ "${live_revision}" != "${expected_revision}" ]; then
        echo "ERROR: DSPACE verification failed (staging drift)" >&2
        exit 2
      fi
    fi
    verifier_args=( \
      --environment "${selected_env}" --release dspace --namespace dspace \
      --manifest "${manifest_path}" --smoke-runner "${smoke_path}" \
      --kubeconfig "${kubeconfig_path}" )
    [ -z "${config_path}" ] || verifier_args+=(--config "${config_path}")
    umask 077
    capability_proof="$(mktemp)"
    runtime_proof="$(mktemp)"
    trap 'rm -f "${capability_proof}" "${runtime_proof}"' EXIT
    "{{ justfile_directory() }}/scripts/dspace_runtime_verifier.py" capabilities \
      "${verifier_args[@]}" >"${capability_proof}"
    python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" verifier-capabilities \
      --input "${capability_proof}" --environment "${selected_env}" \
      --release dspace --namespace dspace
    [ -z "${expected_revision}" ] || verifier_args+=(--expected-helm-revision "${expected_revision}")
    timeout 360 "{{ justfile_directory() }}/scripts/dspace_runtime_verifier.py" verify \
      "${verifier_args[@]}" >"${runtime_proof}"
    python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" verifier-proof \
      --input "${runtime_proof}" --manifest "${manifest_path}" \
      --environment "${selected_env}" --release dspace --namespace dspace

# Generic immutable-tag app deploy backed by docs/examples/apps/*.env or local app configs.
app-deploy app env='staging' tag='' config='' manifest='' evidence='' staging_evidence='' smoke_runner='' kubeconfig='' staging_config='' staging_kubeconfig='' confirm='':
    #!/usr/bin/env bash
    set -Eeuo pipefail
    image_coordinate=''
    runtime_proof=''

    inputs=({{ quote(app) }} {{ quote(env) }} {{ quote(tag) }} {{ quote(config) }} {{ quote(manifest) }} {{ quote(evidence) }} {{ quote(staging_evidence) }} {{ quote(smoke_runner) }} {{ quote(kubeconfig) }} {{ quote(staging_config) }} {{ quote(staging_kubeconfig) }} {{ quote(confirm) }})
    destinations=(app_input env_input tag_input config_input release_manifest evidence_output staging_record runtime_smoke kubeconfig_input staging_config_input staging_kubeconfig_input production_confirmation)
    prefixes=(app env tag config manifest evidence staging_evidence smoke_runner kubeconfig staging_config staging_kubeconfig confirm)
    for destination in "${destinations[@]}"; do printf -v "${destination}" '%s' ''; done
    for index in "${!inputs[@]}"; do
      argument=${inputs[index]}; named=false
      for prefix in "${prefixes[@]}"; do [[ ${argument} == "${prefix}="* ]] && named=true; done
      ${named} || printf -v "${destinations[index]}" '%s' "${argument}"
    done
    for argument in "${inputs[@]}"; do for prefix_index in "${!prefixes[@]}"; do
      prefix=${prefixes[prefix_index]}
      if [[ ${argument} == "${prefix}="* ]]; then printf -v "${destinations[prefix_index]}" '%s' "${argument#*=}"; break; fi
    done; done

    config_exports="$(python3 "{{ justfile_directory() }}/scripts/app_config.py" shell \
      --app "${app_input}" \
      --env "${env_input}" \
      --config "${config_input}" \
      --tag "${tag_input}" \
      --require-tag)"
    eval "${config_exports}"

    [ -n "${runtime_smoke}" ] || runtime_smoke="${DSPACE_SMOKE_RUNNER:-}"
    if [ "${SUGARKUBE_APP}" = dspace ] && { [ "${SUGARKUBE_ENV}" = staging ] || [ "${SUGARKUBE_ENV}" = prod ]; }; then
      if [ -z "${release_manifest}" ]; then
        echo "ERROR: manifest=<approved-candidate.json> is required for DSPACE ${SUGARKUBE_ENV}." >&2
        exit 2
      fi
      # Use one private manifest snapshot through preflight, reservation and finalization.
      manifest_snapshot="$(mktemp)"
      trap 'rm -f "${manifest_snapshot:-}" "${runtime_proof:-}"' EXIT
      cp -- "${release_manifest}" "${manifest_snapshot}"
      release_manifest="${manifest_snapshot}"
      if [ -z "${runtime_smoke}" ]; then
        echo "ERROR: smoke_runner=<executable> is required for DSPACE ${SUGARKUBE_ENV}." >&2
        exit 2
      fi
      if [ ! -f "${runtime_smoke}" ] || [ ! -x "${runtime_smoke}" ]; then
        echo "ERROR: smoke_runner must be an existing executable file for DSPACE ${SUGARKUBE_ENV}." >&2
        exit 2
      fi
      if [ "${SUGARKUBE_ENV}" = prod ]; then
        if [ -z "${staging_record}" ]; then
          echo "ERROR: staging_evidence=<finalized-staging.json> is required for DSPACE prod." >&2
          exit 2
        fi
        staging_revision="$(python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" staging-gate \
          --manifest "${release_manifest}" --staging-evidence "${staging_record}")"
        staging_kubeconfig_path=${staging_kubeconfig_input}
        if [ -z "${staging_kubeconfig_path}" ]; then echo "ERROR: staging_kubeconfig=<path> is required for DSPACE prod." >&2; exit 2; fi
        if [ "${staging_kubeconfig_path}" = "${kubeconfig_input}" ]; then echo "ERROR: staging and production kubeconfigs must be distinct." >&2; exit 2; fi
        just --justfile "{{ justfile_directory() }}/justfile" assert-cluster-env staging "${staging_kubeconfig_path}" >/dev/null
        just --justfile "{{ justfile_directory() }}/justfile" dspace-release-verify \
          staging "${staging_record}" "${runtime_smoke}" "${staging_config_input}" \
          "${staging_kubeconfig_path}" "${staging_revision}"
        python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" authorize-production \
          --manifest "${release_manifest}" --confirm "${production_confirmation}"
      fi
      chart_version="${SUGARKUBE_VERSION:-}"
      if [ -z "${chart_version}" ]; then
        chart_version="$(sed -e 's/#.*$//' -e '/^[[:space:]]*$/d' "${SUGARKUBE_VERSION_FILE}" | head -n1)"
      fi
      deployment_coordinates="$(python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" preflight \
        --manifest "${release_manifest}" --environment "${SUGARKUBE_ENV}" \
        --image-tag "${SUGARKUBE_TAG}" --chart-version "${chart_version}" \
        --chart-ref "${SUGARKUBE_CHART}" --allow-immutable-staging --print-deployment-coordinates)"
      chart_coordinate="${deployment_coordinates%%$'\n'*}"
      image_coordinate="${deployment_coordinates#*$'\n'}"
      immutable_chart_version=''
      if [[ "${image_coordinate}" == *$'\n'* ]]; then
        [[ "${SUGARKUBE_ENV}" = staging ]] || { echo "ERROR: immutable rollout is staging only." >&2; exit 2; }
        immutable_chart_version="${image_coordinate#*$'\n'}"
        image_coordinate="${image_coordinate%%$'\n'*}"
        export SUGARKUBE_VERSION="${immutable_chart_version}"
        export SUGARKUBE_VERSION_FILE=''
        chart_version="${immutable_chart_version}"
      fi
      [[ "${image_coordinate}" =~ ^[a-z0-9._-]+@sha256:[0-9a-f]{64}$ ]] || { echo "ERROR: missing reviewed image digest" >&2; exit 2; }
      if [ -z "${evidence_output}" ]; then
        evidence_output="$(python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" evidence-path --manifest "${release_manifest}")"
      fi
    fi

    if [ -n "${kubeconfig_input}" ]; then export KUBECONFIG="${kubeconfig_input}"; else export KUBECONFIG="${HOME}/.kube/config"; just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env "${SUGARKUBE_ENV}"; fi
    just --justfile "{{ justfile_directory() }}/justfile" assert-cluster-env "${SUGARKUBE_ENV}" "${KUBECONFIG}" >/dev/null
    resolved_host="$(python3 "{{ justfile_directory() }}/scripts/app_chart.py" resolve-host --values "${SUGARKUBE_VALUES}")"
    python3 "{{ justfile_directory() }}/scripts/app_chart.py" preflight \
      --app "${SUGARKUBE_APP}" \
      --env "${SUGARKUBE_ENV}" \
      --tag "${image_coordinate:-${SUGARKUBE_TAG}}" \
      --chart "${chart_coordinate:-${SUGARKUBE_CHART}}" \
      --version "${SUGARKUBE_VERSION:-}" \
      --version-file "${SUGARKUBE_VERSION_FILE:-}" \
      --values "${SUGARKUBE_VALUES}" \
      --release "${SUGARKUBE_RELEASE}" \
      --namespace "${SUGARKUBE_NAMESPACE}" \
      --host "${resolved_host}" \
      --pull-policy Always
    if [ "${SUGARKUBE_APP}" = dspace ] && { [ "${SUGARKUBE_ENV}" = staging ] || [ "${SUGARKUBE_ENV}" = prod ]; }; then
      evidence_reservation="$(python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" reserve \
        --manifest "${release_manifest}" --output "${evidence_output}" \
        --environment "${SUGARKUBE_ENV}" --release "${SUGARKUBE_RELEASE}" --namespace "${SUGARKUBE_NAMESPACE}")"
      helm_description="sugarkube-release-manifest:${evidence_reservation}"
      if [ -n "${immutable_chart_version}" ]; then
        helm_description="$(python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" \
          helm-invocation-description --manifest "${release_manifest}" --reservation "${evidence_reservation}")"
      fi
      mutation_marker="$(mktemp)"
      rm -f "${mutation_marker}"
    fi
    if ! just --justfile "{{ justfile_directory() }}/justfile" _helm-oci-deploy \
      "${SUGARKUBE_RELEASE}" "${SUGARKUBE_NAMESPACE}" "${chart_coordinate:-${SUGARKUBE_CHART}}" \
      "${SUGARKUBE_VALUES}" "${resolved_host}" "${SUGARKUBE_VERSION:-}" "${SUGARKUBE_VERSION_FILE:-}" \
      "${image_coordinate:-${SUGARKUBE_TAG}}" '' "${SUGARKUBE_ENV}" "${helm_description:-}" "${SUGARKUBE_APP}" \
      true "${mutation_marker:-}" true; then
      if [ -n "${evidence_reservation:-}" ] && [ ! -e "${mutation_marker}" ]; then
        rm -f "$(realpath -m "${evidence_output}").reservation"
      fi
      exit 1
    fi
    [ -z "${mutation_marker:-}" ] || rm -f "${mutation_marker}"
    if [ "${SUGARKUBE_APP}" = dspace ] && { [ "${SUGARKUBE_ENV}" = staging ] || [ "${SUGARKUBE_ENV}" = prod ]; }; then
      runtime_proof="$(mktemp)"
      trap 'rm -f "${manifest_snapshot:-}" "${runtime_proof:-}"' EXIT
      just --justfile "{{ justfile_directory() }}/justfile" dspace-release-verify \
        "${SUGARKUBE_ENV}" "${release_manifest}" "${runtime_smoke}" "${config_input}" "${KUBECONFIG}" >"${runtime_proof}"
      python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" finalize \
        --manifest "${release_manifest}" --output "${evidence_output}" \
        --environment "${SUGARKUBE_ENV}" --image-tag "${SUGARKUBE_TAG}" \
        --chart-version "${chart_version}" --kubeconfig "${KUBECONFIG}" \
        --release "${SUGARKUBE_RELEASE}" --namespace "${SUGARKUBE_NAMESPACE}" \
        --chart-ref "${SUGARKUBE_CHART}" --reservation "${evidence_reservation}" \
        --runtime-verification "${runtime_proof}"
    fi

# Generic upgrade-only app redeploy backed by app config files.
app-redeploy app env='staging' tag='' config='' manifest='' evidence='' staging_evidence='' smoke_runner='' kubeconfig='' staging_config='' staging_kubeconfig='' confirm='':
    #!/usr/bin/env bash
    set -Eeuo pipefail
    image_coordinate=''
    runtime_proof=''

    inputs=({{ quote(app) }} {{ quote(env) }} {{ quote(tag) }} {{ quote(config) }} {{ quote(manifest) }} {{ quote(evidence) }} {{ quote(staging_evidence) }} {{ quote(smoke_runner) }} {{ quote(kubeconfig) }} {{ quote(staging_config) }} {{ quote(staging_kubeconfig) }} {{ quote(confirm) }})
    destinations=(app_input env_input tag_input config_input release_manifest evidence_output staging_record runtime_smoke kubeconfig_input staging_config_input staging_kubeconfig_input production_confirmation)
    prefixes=(app env tag config manifest evidence staging_evidence smoke_runner kubeconfig staging_config staging_kubeconfig confirm)
    for destination in "${destinations[@]}"; do printf -v "${destination}" '%s' ''; done
    for index in "${!inputs[@]}"; do
      argument=${inputs[index]}; named=false
      for prefix in "${prefixes[@]}"; do [[ ${argument} == "${prefix}="* ]] && named=true; done
      ${named} || printf -v "${destinations[index]}" '%s' "${argument}"
    done
    for argument in "${inputs[@]}"; do for prefix_index in "${!prefixes[@]}"; do
      prefix=${prefixes[prefix_index]}
      if [[ ${argument} == "${prefix}="* ]]; then printf -v "${destinations[prefix_index]}" '%s' "${argument#*=}"; break; fi
    done; done

    config_exports="$(python3 "{{ justfile_directory() }}/scripts/app_config.py" shell \
      --app "${app_input}" \
      --env "${env_input}" \
      --config "${config_input}" \
      --tag "${tag_input}" \
      --require-tag)"
    eval "${config_exports}"

    [ -n "${runtime_smoke}" ] || runtime_smoke="${DSPACE_SMOKE_RUNNER:-}"
    if [ "${SUGARKUBE_APP}" = dspace ] && { [ "${SUGARKUBE_ENV}" = staging ] || [ "${SUGARKUBE_ENV}" = prod ]; }; then
      if [ -z "${release_manifest}" ]; then echo "ERROR: manifest=<approved-candidate.json> is required for DSPACE ${SUGARKUBE_ENV}." >&2; exit 2; fi
      # Use one private manifest snapshot through preflight, reservation and finalization.
      manifest_snapshot="$(mktemp)"
      trap 'rm -f "${manifest_snapshot:-}" "${runtime_proof:-}"' EXIT
      cp -- "${release_manifest}" "${manifest_snapshot}"
      release_manifest="${manifest_snapshot}"
      if [ -z "${runtime_smoke}" ]; then echo "ERROR: smoke_runner=<executable> is required for DSPACE ${SUGARKUBE_ENV}." >&2; exit 2; fi
      if [ ! -f "${runtime_smoke}" ] || [ ! -x "${runtime_smoke}" ]; then echo "ERROR: smoke_runner must be an existing executable file for DSPACE ${SUGARKUBE_ENV}." >&2; exit 2; fi
      if [ "${SUGARKUBE_ENV}" = prod ]; then
        if [ -z "${staging_record}" ]; then echo "ERROR: staging_evidence=<finalized-staging.json> is required for DSPACE prod." >&2; exit 2; fi
        staging_revision="$(python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" staging-gate --manifest "${release_manifest}" --staging-evidence "${staging_record}")"
        staging_kubeconfig_path=${staging_kubeconfig_input}
        if [ -z "${staging_kubeconfig_path}" ]; then echo "ERROR: staging_kubeconfig=<path> is required for DSPACE prod." >&2; exit 2; fi
        if [ "${staging_kubeconfig_path}" = "${kubeconfig_input}" ]; then echo "ERROR: staging and production kubeconfigs must be distinct." >&2; exit 2; fi
        just --justfile "{{ justfile_directory() }}/justfile" assert-cluster-env staging "${staging_kubeconfig_path}" >/dev/null
        just --justfile "{{ justfile_directory() }}/justfile" dspace-release-verify staging "${staging_record}" "${runtime_smoke}" "${staging_config_input}" "${staging_kubeconfig_path}" "${staging_revision}"
        python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" authorize-production \
          --manifest "${release_manifest}" --confirm "${production_confirmation}"
      fi
      chart_version="${SUGARKUBE_VERSION:-}"
      if [ -z "${chart_version}" ]; then chart_version="$(sed -e 's/#.*$//' -e '/^[[:space:]]*$/d' "${SUGARKUBE_VERSION_FILE}" | head -n1)"; fi
      deployment_coordinates="$(python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" preflight --manifest "${release_manifest}" --environment "${SUGARKUBE_ENV}" --image-tag "${SUGARKUBE_TAG}" --chart-version "${chart_version}" \
        --chart-ref "${SUGARKUBE_CHART}" --print-deployment-coordinates)"
      chart_coordinate="${deployment_coordinates%%$'\n'*}"
      image_coordinate="${deployment_coordinates#*$'\n'}"
      [[ "${image_coordinate}" =~ ^[a-z0-9._-]+@sha256:[0-9a-f]{64}$ ]] || { echo "ERROR: missing reviewed image digest" >&2; exit 2; }
      if [ -z "${evidence_output}" ]; then evidence_output="$(python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" evidence-path --manifest "${release_manifest}")"; fi
    fi

    if [ -n "${kubeconfig_input}" ]; then export KUBECONFIG="${kubeconfig_input}"; else export KUBECONFIG="${HOME}/.kube/config"; just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env "${SUGARKUBE_ENV}"; fi
    just --justfile "{{ justfile_directory() }}/justfile" assert-cluster-env "${SUGARKUBE_ENV}" "${KUBECONFIG}" >/dev/null
    resolved_host="$(python3 "{{ justfile_directory() }}/scripts/app_chart.py" resolve-host --values "${SUGARKUBE_VALUES}")"
    python3 "{{ justfile_directory() }}/scripts/app_chart.py" preflight \
      --app "${SUGARKUBE_APP}" \
      --env "${SUGARKUBE_ENV}" \
      --tag "${image_coordinate:-${SUGARKUBE_TAG}}" \
      --chart "${chart_coordinate:-${SUGARKUBE_CHART}}" \
      --version "${SUGARKUBE_VERSION:-}" \
      --version-file "${SUGARKUBE_VERSION_FILE:-}" \
      --values "${SUGARKUBE_VALUES}" \
      --release "${SUGARKUBE_RELEASE}" \
      --namespace "${SUGARKUBE_NAMESPACE}" \
      --host "${resolved_host}" \
      --pull-policy Always
    if [ "${SUGARKUBE_APP}" = dspace ] && { [ "${SUGARKUBE_ENV}" = staging ] || [ "${SUGARKUBE_ENV}" = prod ]; }; then
      evidence_reservation="$(python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" reserve \
        --manifest "${release_manifest}" --output "${evidence_output}" \
        --environment "${SUGARKUBE_ENV}" --release "${SUGARKUBE_RELEASE}" --namespace "${SUGARKUBE_NAMESPACE}")"
      helm_description="sugarkube-release-manifest:${evidence_reservation}"
      mutation_marker="$(mktemp)"
      rm -f "${mutation_marker}"
    fi
    if ! just --justfile "{{ justfile_directory() }}/justfile" _helm-oci-deploy \
      "${SUGARKUBE_RELEASE}" "${SUGARKUBE_NAMESPACE}" "${chart_coordinate:-${SUGARKUBE_CHART}}" \
      "${SUGARKUBE_VALUES}" "${resolved_host}" "${SUGARKUBE_VERSION:-}" "${SUGARKUBE_VERSION_FILE:-}" \
      "${image_coordinate:-${SUGARKUBE_TAG}}" '' "${SUGARKUBE_ENV}" "${helm_description:-}" "${SUGARKUBE_APP}" \
      false "${mutation_marker:-}" true; then
      if [ -n "${evidence_reservation:-}" ] && [ ! -e "${mutation_marker}" ]; then
        rm -f "$(realpath -m "${evidence_output}").reservation"
      fi
      exit 1
    fi
    [ -z "${mutation_marker:-}" ] || rm -f "${mutation_marker}"
    if [ "${SUGARKUBE_APP}" = dspace ] && { [ "${SUGARKUBE_ENV}" = staging ] || [ "${SUGARKUBE_ENV}" = prod ]; }; then
      runtime_proof="$(mktemp)"
      trap 'rm -f "${manifest_snapshot:-}" "${runtime_proof:-}"' EXIT
      just --justfile "{{ justfile_directory() }}/justfile" dspace-release-verify "${SUGARKUBE_ENV}" "${release_manifest}" "${runtime_smoke}" "${config_input}" "${KUBECONFIG}" >"${runtime_proof}"
      python3 "{{ justfile_directory() }}/scripts/dspace_release_manifest.py" finalize --manifest "${release_manifest}" --output "${evidence_output}" \
        --environment "${SUGARKUBE_ENV}" --image-tag "${SUGARKUBE_TAG}" --chart-version "${chart_version}" --kubeconfig "${KUBECONFIG}" \
        --release "${SUGARKUBE_RELEASE}" --namespace "${SUGARKUBE_NAMESPACE}" \
        --chart-ref "${SUGARKUBE_CHART}" --reservation "${evidence_reservation}" --runtime-verification "${runtime_proof}"
    fi

# Promote an app to prod with an explicit immutable tag, or the configured prod tag file.
app-promote-prod app tag='' config='' manifest='' evidence='' staging_evidence='' smoke_runner='' kubeconfig='' staging_config='' staging_kubeconfig='' confirm='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    inputs=({{ quote(app) }} {{ quote(tag) }} {{ quote(config) }} {{ quote(manifest) }} {{ quote(evidence) }} {{ quote(staging_evidence) }} {{ quote(smoke_runner) }} {{ quote(kubeconfig) }} {{ quote(staging_config) }} {{ quote(staging_kubeconfig) }} {{ quote(confirm) }})
    destinations=(app_input tag_input config_input manifest_input evidence_input staging_evidence_input smoke_runner_input kubeconfig_input staging_config_input staging_kubeconfig_input production_confirmation)
    prefixes=(app tag config manifest evidence staging_evidence smoke_runner kubeconfig staging_config staging_kubeconfig confirm)
    for destination in "${destinations[@]}"; do printf -v "${destination}" '%s' ''; done
    for index in "${!inputs[@]}"; do
      argument=${inputs[index]}; named=false
      for prefix in "${prefixes[@]}"; do [[ ${argument} == "${prefix}="* ]] && named=true; done
      ${named} || printf -v "${destinations[index]}" '%s' "${argument}"
    done
    for argument in "${inputs[@]}"; do for prefix_index in "${!prefixes[@]}"; do
      prefix=${prefixes[prefix_index]}
      if [[ ${argument} == "${prefix}="* ]]; then printf -v "${destinations[prefix_index]}" '%s' "${argument#*=}"; break; fi
    done; done

    config_exports="$(python3 "{{ justfile_directory() }}/scripts/app_config.py" shell \
      --app "${app_input}" \
      --env prod \
      --config "${config_input}" \
      --tag "${tag_input}" \
      --prod-tag-fallback \
      --require-tag)"
    eval "${config_exports}"
    just --justfile "{{ justfile_directory() }}/justfile" app-deploy \
      "${SUGARKUBE_APP}" prod "${SUGARKUBE_TAG}" "${SUGARKUBE_CONFIG_PATH}" \
      "${manifest_input}" "${evidence_input}" "${staging_evidence_input}" "${smoke_runner_input}" \
      "${kubeconfig_input}" "${staging_config_input}" "${staging_kubeconfig_input}" "${production_confirmation}"

# Show the pinned chart version and whether a newer semver chart appears published.
app-chart-status app env='staging' config='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    eval "$(python3 "{{ justfile_directory() }}/scripts/app_config.py" shell \
      --app {{ quote(app) }} \
      --env {{ quote(env) }} \
      --config {{ quote(config) }})"
    python3 "{{ justfile_directory() }}/scripts/app_chart.py" status \
      --app "${SUGARKUBE_APP}" \
      --chart "${SUGARKUBE_CHART}" \
      --version-file "${SUGARKUBE_VERSION_FILE:-}"

# Explicitly bump a Sugarkube app chart pin after validating the chart exists.
app-chart-bump app version env='staging' config='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    eval "$(python3 "{{ justfile_directory() }}/scripts/app_config.py" shell \
      --app {{ quote(app) }} \
      --env {{ quote(env) }} \
      --config {{ quote(config) }})"
    bump_version={{ quote(version) }}
    while [ "${bump_version#version=}" != "${bump_version}" ]; do
      bump_version="${bump_version#version=}"
    done
    python3 "{{ justfile_directory() }}/scripts/app_chart.py" bump \
      --app "${SUGARKUBE_APP}" \
      --chart "${SUGARKUBE_CHART}" \
      --version-file "${SUGARKUBE_VERSION_FILE:-}" \
      --version "${bump_version}"

# Verify configured HTTPS paths for a Sugarkube app.
app-verify app env='staging' config='' print_only='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    config_input={{ quote(config) }}
    print_only_input={{ quote(print_only) }}
    if [ "${config_input#print_only=}" != "${config_input}" ]; then
      print_only_input="${config_input}"
      config_input=""
    fi
    while [ "${config_input#config=}" != "${config_input}" ]; do
      config_input="${config_input#config=}"
    done

    eval "$(python3 "{{ justfile_directory() }}/scripts/app_config.py" shell \
      --app {{ quote(app) }} \
      --env {{ quote(env) }} \
      --config "${config_input}")"

    if [ -z "${KUBECONFIG:-}" ]; then
      export KUBECONFIG="${HOME}/.kube/config"
    fi

    while [ "${print_only_input#print_only=}" != "${print_only_input}" ]; do
      print_only_input="${print_only_input#print_only=}"
    done
    print_only_args=()
    if [ "${print_only_input:-${SUGARKUBE_APP_VERIFY_PRINT_ONLY:-}}" = "1" ]; then
      print_only_args+=(--print-only)
    fi

    python3 "{{ justfile_directory() }}/scripts/app_verify.py" "${print_only_args[@]}"

# Verify app-owned public CORS headers for a Sugarkube app without mutating ingress or edge resources.
app-cors-verify app env='staging' config='' origin='https://cors-smoke.invalid' print_only='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    config_input={{ quote(config) }}
    origin_input={{ quote(origin) }}
    print_only_input={{ quote(print_only) }}
    if [ "${config_input#print_only=}" != "${config_input}" ]; then
      print_only_input="${config_input}"
      config_input=""
    fi
    if [ "${origin_input#print_only=}" != "${origin_input}" ]; then
      print_only_input="${origin_input}"
      origin_input="https://cors-smoke.invalid"
    fi
    if [ "${origin_input#config=}" != "${origin_input}" ]; then
      config_input="${origin_input}"
      origin_input="https://cors-smoke.invalid"
    fi
    if [ "${config_input#origin=}" != "${config_input}" ]; then
      origin_input="${config_input}"
      config_input=""
    fi
    while [ "${config_input#config=}" != "${config_input}" ]; do
      config_input="${config_input#config=}"
    done
    while [ "${origin_input#origin=}" != "${origin_input}" ]; do
      origin_input="${origin_input#origin=}"
    done
    while [ "${print_only_input#print_only=}" != "${print_only_input}" ]; do
      print_only_input="${print_only_input#print_only=}"
    done

    eval "$(python3 "{{ justfile_directory() }}/scripts/app_config.py" shell \
      --app {{ quote(app) }} \
      --env {{ quote(env) }} \
      --config "${config_input}")"

    if [ -z "${KUBECONFIG:-}" ]; then
      export KUBECONFIG="${HOME}/.kube/config"
    fi

    print_only_args=()
    if [ "${print_only_input:-${SUGARKUBE_CORS_VERIFY_PRINT_ONLY:-}}" = "1" ]; then
      print_only_args+=(--print-only)
    fi

    python3 "{{ justfile_directory() }}/scripts/app_cors_verify.py" \
      --origin "${origin_input}" \
      "${print_only_args[@]}"

# Opinionated immutable-tag dspace deploy with rollout verification.
#

# Use this for steady-state release validation flows where explicit image pinning matters.
dspace-oci-deploy env='staging' tag='' manifest='' evidence='' staging_evidence='' smoke_runner='' config='' kubeconfig='' staging_config='' staging_kubeconfig='' confirm='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    inputs=({{ quote(env) }} {{ quote(tag) }} {{ quote(manifest) }} {{ quote(evidence) }} {{ quote(staging_evidence) }} {{ quote(smoke_runner) }} {{ quote(config) }} {{ quote(kubeconfig) }} {{ quote(staging_config) }} {{ quote(staging_kubeconfig) }} {{ quote(confirm) }})
    values=('' '' '' '' '' '' '' '' '' '' ''); destinations=(0 1 6 2 3 4 5 7 8 9 10)
    prefixes=(env tag config manifest evidence staging_evidence smoke_runner kubeconfig staging_config staging_kubeconfig confirm)
    for index in "${!inputs[@]}"; do
      named=false; for prefix in "${prefixes[@]}"; do [[ ${inputs[index]} == "${prefix}="* ]] && named=true; done
      ${named} || values[index]=${inputs[index]}
    done
    for argument in "${inputs[@]}"; do for prefix_index in "${!prefixes[@]}"; do
      if [[ ${argument} == "${prefixes[prefix_index]}="* ]]; then values[${destinations[prefix_index]}]=${argument#*=}; break; fi
    done; done
    just --justfile "{{ justfile_directory() }}/justfile" app-deploy dspace "${values[0]}" "${values[1]}" \
      "${values[6]}" "${values[2]}" "${values[3]}" "${values[4]}" "${values[5]}" "${values[7]}" "${values[8]}" "${values[9]}" "${values[10]}"

# Use the existing guarded mutation, with no semantic alias or saved pre-deploy record.
dspace-immutable-staging-deploy coordinates native_summary rollout_evidence smoke_runner approved_by config='' image_tag='' provider='token-place':
    #!/usr/bin/env bash
    set -Eeuo pipefail
    umask 077
    inputs="$(mktemp -d)"
    trap 'rm -rf -- "${inputs}"' EXIT
    tool="{{ justfile_directory() }}/scripts/dspace_release_manifest.py"
    python3 "${tool}" immutable-staging-input --coordinates {{ quote(coordinates) }} \
      --native-summary {{ quote(native_summary) }} --approved-by {{ quote(approved_by) }} \
      --image-tag {{ quote(image_tag) }} --provider {{ quote(provider) }} >"${inputs}/candidate.json"
    tag="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["imageTag"])' <"${inputs}/candidate.json")"
    just --justfile "{{ justfile_directory() }}/justfile" app-deploy dspace staging "${tag}" \
      "config="{{ quote(config) }} "manifest=${inputs}/candidate.json" \
      "evidence="{{ quote(rollout_evidence) }} "smoke_runner="{{ quote(smoke_runner) }} \
      "kubeconfig=${HOME}/.kube/config-sugarkube-staging"

# Reverify a bound staging rollout. Prints proof without publishing or modifying cluster state.
dspace-reverify-immutable-staging rollout_evidence smoke_runner config='':
    #!/usr/bin/env bash
    set -Eeuo pipefail
    python3 "{{ justfile_directory() }}/scripts/dspace_immutable_staging.py" \
      --rollout {{ quote(rollout_evidence) }} --smoke-runner {{ quote(smoke_runner) }} --config {{ quote(config) }}

# Use this for optional canary/smoke testing before or alongside apex promotion workflows.
dspace-oci-deploy-prod-subdomain tag='' manifest='' evidence='' staging_evidence='' smoke_runner='' kubeconfig='' staging_kubeconfig='' confirm='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    inputs=({{ quote(tag) }} {{ quote(manifest) }} {{ quote(evidence) }} {{ quote(staging_evidence) }} {{ quote(smoke_runner) }} {{ quote(kubeconfig) }} {{ quote(staging_kubeconfig) }} {{ quote(confirm) }})
    values=('' '' '' '' '' '' '' ''); prefixes=(tag manifest evidence staging_evidence smoke_runner kubeconfig staging_kubeconfig confirm)
    for index in "${!inputs[@]}"; do
      named=false; for prefix in "${prefixes[@]}"; do [[ ${inputs[index]} == "${prefix}="* ]] && named=true; done
      ${named} || values[index]=${inputs[index]}
    done
    for argument in "${inputs[@]}"; do for prefix_index in "${!prefixes[@]}"; do
      if [[ ${argument} == "${prefixes[prefix_index]}="* ]]; then values[prefix_index]=${argument#*=}; break; fi
    done; done
    just --justfile "{{ justfile_directory() }}/justfile" app-deploy dspace prod "${values[0]}" \
      "{{ justfile_directory() }}/docs/examples/apps/dspace-prod-subdomain.env" "${values[1]}" "${values[2]}" \
      "${values[3]}" "${values[4]}" "${values[5]}" '' "${values[6]}" "${values[7]}"

# Promote dspace to production apex (democratized.space) using immutable tags.

# If tag is omitted, this reads the pinned value from docs/apps/dspace.prod.tag.
dspace-oci-promote-prod tag='' manifest='' evidence='' staging_evidence='' smoke_runner='' kubeconfig='' staging_kubeconfig='' confirm='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    inputs=({{ quote(tag) }} {{ quote(manifest) }} {{ quote(evidence) }} {{ quote(staging_evidence) }} {{ quote(smoke_runner) }} {{ quote(kubeconfig) }} {{ quote(staging_kubeconfig) }} {{ quote(confirm) }})
    values=('' '' '' '' '' '' '' ''); prefixes=(tag manifest evidence staging_evidence smoke_runner kubeconfig staging_kubeconfig confirm)
    for index in "${!inputs[@]}"; do
      named=false; for prefix in "${prefixes[@]}"; do [[ ${inputs[index]} == "${prefix}="* ]] && named=true; done
      ${named} || values[index]=${inputs[index]}
    done
    for argument in "${inputs[@]}"; do for prefix_index in "${!prefixes[@]}"; do
      if [[ ${argument} == "${prefixes[prefix_index]}="* ]]; then values[prefix_index]=${argument#*=}; break; fi
    done; done
    config_exports="$(python3 "{{ justfile_directory() }}/scripts/app_config.py" shell \
      --app dspace \
      --env prod \
      --tag "${values[0]}" \
      --prod-tag-fallback \
      --require-tag)"
    eval "${config_exports}"
    just --justfile "{{ justfile_directory() }}/justfile" dspace-oci-deploy prod "${SUGARKUBE_TAG}" \
      "${values[1]}" "${values[2]}" "${values[3]}" "${values[4]}" '' "${values[5]}" '' "${values[6]}" "${values[7]}"

# Fast redeploy of dspace from GHCR (emergency mutable-tag refresh).
dspace-oci-redeploy env='staging' tag='' manifest='' evidence='' staging_evidence='' smoke_runner='' config='' kubeconfig='' staging_config='' staging_kubeconfig='' confirm='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    inputs=({{ quote(env) }} {{ quote(tag) }} {{ quote(manifest) }} {{ quote(evidence) }} {{ quote(staging_evidence) }} {{ quote(smoke_runner) }} {{ quote(config) }} {{ quote(kubeconfig) }} {{ quote(staging_config) }} {{ quote(staging_kubeconfig) }} {{ quote(confirm) }})
    values=('' '' '' '' '' '' '' '' '' '' ''); destinations=(0 1 6 2 3 4 5 7 8 9 10)
    prefixes=(env tag config manifest evidence staging_evidence smoke_runner kubeconfig staging_config staging_kubeconfig confirm)
    for index in "${!inputs[@]}"; do
      named=false; for prefix in "${prefixes[@]}"; do [[ ${inputs[index]} == "${prefix}="* ]] && named=true; done
      ${named} || values[index]=${inputs[index]}
    done
    for argument in "${inputs[@]}"; do for prefix_index in "${!prefixes[@]}"; do
      if [[ ${argument} == "${prefixes[prefix_index]}="* ]]; then values[${destinations[prefix_index]}]=${argument#*=}; break; fi
    done; done
    just --justfile "{{ justfile_directory() }}/justfile" app-redeploy dspace "${values[0]}" "${values[1]}" \
      "${values[6]}" "${values[2]}" "${values[3]}" "${values[4]}" "${values[5]}" "${values[7]}" "${values[8]}" "${values[9]}" "${values[10]}"

# Dump dspace and Traefik logs for debugging HTTP 500s.
dspace-debug-logs namespace='dspace':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"

    ns="{{ namespace }}"
    if [ ! -r "${KUBECONFIG}" ]; then
      echo "ERROR: kubeconfig is not readable at ${KUBECONFIG}" >&2
      echo "Run: just kubeconfig-env env=staging   (or env=prod)" >&2
      exit 1
    fi

    echo "Using KUBECONFIG=${KUBECONFIG}"
    kubectl config current-context 2>/dev/null || true

    echo "=== dspace pods in namespace ${ns} ==="
    kubectl get pods -n "${ns}" -o wide || {
      echo "Failed to list dspace pods in namespace ${ns}" >&2
    }

    echo
    echo "=== dspace logs (last 200 lines per pod) ==="
    # Logs for all pods labeled as dspace
    dspace_pods=$(kubectl get pods -n "${ns}" -l app.kubernetes.io/name=dspace -o jsonpath='{.items[*].metadata.name}' 2>/dev/null || true)

    if [ -z "${dspace_pods}" ]; then
      echo "No pods found with label app.kubernetes.io/name=dspace in namespace ${ns}" >&2
    else
      for pod in ${dspace_pods}; do
        echo
        echo "--- dspace pod: ${pod} ---"
        kubectl logs -n "${ns}" "${pod}" --tail=200 || {
          echo "Failed to fetch logs for pod ${pod}" >&2
        }
      done
    fi

    echo
    echo "=== Traefik logs (last 200 lines) ==="
    kubectl logs -n kube-system -l app.kubernetes.io/name=traefik --tail=200 || {
      echo "Failed to fetch Traefik logs" >&2
    }

# Ensure env-scoped kubeconfig first, then print dspace + Traefik logs.
dspace-debug-logs-env env='staging' namespace='dspace':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    if [ -z "${env_name}" ]; then
        printf 'ERROR: env must not be empty. Use env=dev|staging|prod.\n' >&2
        exit 1
    fi
    if [ "${env_name}" = "int" ]; then
        printf 'WARNING: env name "int" is deprecated; using env=staging.\n' >&2
        env_name="staging"
    fi

    # Force the canonical kubeconfig path so this wrapper cannot inherit a
    # different cluster selection from an existing shell-level KUBECONFIG.
    export KUBECONFIG="${HOME}/.kube/config"
    just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env "${env_name}"
    just --justfile "{{ justfile_directory() }}/justfile" dspace-debug-logs namespace="{{ namespace }}"

# Install-or-upgrade token.place from OCI chart with immutable tag policy.
tokenplace-oci-deploy env='staging' tag='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    case "${env_name}" in
      dev|staging|prod) ;;
      *)
        echo "ERROR: env must be one of dev|staging|prod." >&2
        exit 1
        ;;
    esac

    resolved_tag="$(echo '{{ tag }}' | xargs)"
    while [ "${resolved_tag#tag=}" != "${resolved_tag}" ]; do
      resolved_tag="${resolved_tag#tag=}"
    done
    if [ -z "${resolved_tag}" ]; then
      echo "ERROR: tag is required for immutable deploys." >&2
      exit 1
    fi
    python3 "{{ justfile_directory() }}/scripts/app_config.py" validate-tag "${resolved_tag}" --env "${env_name}" >/dev/null
    chart_version=""
    if [ -f docs/apps/tokenplace.version ]; then
      chart_version="$(
        sed -e 's/#.*$//' -e '/^[[:space:]]*$/d' docs/apps/tokenplace.version 2>/dev/null | head -n1 | tr -d '[:space:]' || true
      )"
    fi
    if [ -z "${chart_version}" ]; then
      echo "ERROR: unable to resolve chart version from docs/apps/tokenplace.version." >&2
      exit 1
    fi

    values_chain='docs/examples/tokenplace.values.dev.yaml'
    if [ "${env_name}" = "staging" ]; then
      values_chain='docs/examples/tokenplace.values.dev.yaml,docs/examples/tokenplace.values.staging.yaml'
    elif [ "${env_name}" = "prod" ]; then
      values_chain='docs/examples/tokenplace.values.dev.yaml,docs/examples/tokenplace.values.prod.yaml'
    fi

    # Intentional: tokenplace OCI wrappers select kubeconfig from env before Helm
    # so prod/staging values cannot be applied to an unrelated active context.
    # This is tokenplace-scoped; do not copy into DSPACE from this PR.
    export KUBECONFIG="${HOME}/.kube/config"
    just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env "${env_name}"
    export SUGARKUBE_ENV="${env_name}"
    echo "Deploying tokenplace env=${env_name} chart=oci://ghcr.io/futuroptimist/charts/tokenplace version=${chart_version} image=ghcr.io/futuroptimist/tokenplace-relay:${resolved_tag}"
    just --justfile "{{ justfile_directory() }}/justfile" helm-oci-install \
      release='tokenplace' namespace='tokenplace' \
      chart='oci://ghcr.io/futuroptimist/charts/tokenplace' \
      values="${values_chain}" \
      version_file='docs/apps/tokenplace.version' \
      tag="${resolved_tag}" \
      env="${env_name}" app=tokenplace

    scripts/ensure_user_kubeconfig.sh || true
    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"

    echo
    echo "Resolved images for deployment/tokenplace:"
    kubectl -n tokenplace get deploy/tokenplace -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"="}{.image}{"\n"}{end}' || true

    ingress_host="$(kubectl -n tokenplace get ingress -o jsonpath='{.items[0].spec.rules[0].host}' 2>/dev/null || true)"
    if [ -n "${ingress_host}" ]; then
      echo
      echo "Post-deploy checks:"
      echo "  curl -fsS https://${ingress_host}/"
      echo "  curl -fsS https://${ingress_host}/livez"
      echo "  curl -fsS https://${ingress_host}/healthz"
    fi

tokenplace-oci-promote-prod tag='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    config_exports="$(python3 "{{ justfile_directory() }}/scripts/app_config.py" shell \
      --app tokenplace \
      --env prod \
      --tag {{ quote(tag) }} \
      --prod-tag-fallback \
      --require-tag)"
    eval "${config_exports}"
    just --justfile "{{ justfile_directory() }}/justfile" tokenplace-oci-deploy env=prod tag="${SUGARKUBE_TAG}"

# Upgrade-only token.place OCI redeploy path.
tokenplace-oci-redeploy env='staging' tag='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    case "${env_name}" in
      dev|staging|prod) ;;
      *)
        echo "ERROR: env must be one of dev|staging|prod." >&2
        exit 1
        ;;
    esac

    read_prod_tag() { sed -e 's/#.*$//' -e '/^[[:space:]]*$/d' docs/apps/tokenplace.prod.tag | head -n1 | tr -d '[:space:]'; }

    resolved_tag="$(echo '{{ tag }}' | xargs)"
    while [ "${resolved_tag#tag=}" != "${resolved_tag}" ]; do
      resolved_tag="${resolved_tag#tag=}"
    done
    if [ -z "${resolved_tag}" ] && [ "${env_name}" = "prod" ]; then
      resolved_tag="$(read_prod_tag 2>/dev/null || true)"
      [ -n "${resolved_tag}" ] || { echo "ERROR: prod requires tag=<immutable-tag> or docs/apps/tokenplace.prod.tag." >&2; exit 1; }
    fi
    if [ "${env_name}" != "prod" ] && [ -z "${resolved_tag}" ]; then
      echo "ERROR: env=${env_name} redeploy requires explicit tag=<immutable-tag>." >&2
      echo "Non-prod redeploy intentionally has no baked-in fallback tag so this path is reproducible and reviewable." >&2
      exit 1
    fi
    [ -z "${resolved_tag}" ] || python3 "{{ justfile_directory() }}/scripts/app_config.py" validate-tag "${resolved_tag}" --env "${env_name}" >/dev/null

    values_chain='docs/examples/tokenplace.values.dev.yaml'
    default_tag=''
    if [ "${env_name}" = "staging" ]; then
      values_chain='docs/examples/tokenplace.values.dev.yaml,docs/examples/tokenplace.values.staging.yaml'
    elif [ "${env_name}" = "prod" ]; then
      values_chain='docs/examples/tokenplace.values.dev.yaml,docs/examples/tokenplace.values.prod.yaml'
    fi

    # Intentional: tokenplace OCI wrappers select kubeconfig from env before Helm
    # so prod/staging values cannot be applied to an unrelated active context.
    # This is tokenplace-scoped; do not copy into DSPACE from this PR.
    export KUBECONFIG="${HOME}/.kube/config"
    just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env "${env_name}"
    export SUGARKUBE_ENV="${env_name}"
    just --justfile "{{ justfile_directory() }}/justfile" helm-oci-upgrade \
      release='tokenplace' namespace='tokenplace' \
      chart='oci://ghcr.io/futuroptimist/charts/tokenplace' \
      values="${values_chain}" \
      version_file='docs/apps/tokenplace.version' \
      tag="${resolved_tag}" \
      env="${env_name}" default_tag="${default_tag}" app=tokenplace

    scripts/ensure_user_kubeconfig.sh || true
    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"
    kubectl -n tokenplace rollout status deploy/tokenplace --timeout=180s

# token.place app status helper (generic/parameterized defaults, not final release wiring).
# Override namespace/release/host_key per environment until onboarding locks chart naming.

# See docs/tokenplace_sugarkube_onboarding.md and docs/apps/tokenplace.md.
tokenplace-status namespace='tokenplace' release='tokenplace' host_key='ingress.host':
    @just app-status namespace='{{ namespace }}' release='{{ release }}' host_key='{{ host_key }}'

# Install-or-upgrade token.place via configurable Helm OCI wiring.
# Prefer tokenplace-oci-deploy/tokenplace-oci-redeploy for env-aware kubeconfig
# selection; these generic helpers require explicit values + tag/default_tag to

# avoid active-kubeconfig environment drift.
tokenplace-deploy release='tokenplace' namespace='tokenplace' chart='oci://ghcr.io/futuroptimist/charts/tokenplace' values='' version_file='docs/apps/tokenplace.version' version='' tag='' default_tag='' env='' host='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    validate_immutable_tag() {
      local candidate="$(echo "$1" | tr '[:upper:]' '[:lower:]')"
      # Branch-prefixed tags are allowed only as branch-<7+ hex SHA>; branch
      # names or branch-like moving tags stay rejected.
      if [[ "${candidate}" == *latest* ]] ||
        [[ "${candidate}" =~ ^(main|master|dev|develop|staging|prod|production|release)$ ]] ||
        [[ "${candidate}" =~ -(main|master|dev|develop|staging|prod|production|release)$ ]] ||
        {
          [[ "${candidate}" =~ ^(main|master|dev|develop|staging|prod|production|release)- ]] &&
            ! [[ "${candidate}" =~ ^(main|master|dev|develop|staging|prod|production|release)-[0-9a-f]{7,}$ ]]
        }; then
        echo "ERROR: mutable tag '$1' is not allowed. Use an immutable branch-sha tag (example: main-deadbee)." >&2
        exit 1
      fi
    }

    resolved_tag="$(echo "{{ tag }}" | xargs || true)"
    resolved_default_tag="$(echo "{{ default_tag }}" | xargs || true)"

    if [ -z "{{ values }}" ] || { [ -z "${resolved_tag}" ] && [ -z "${resolved_default_tag}" ]; }; then
      echo "ERROR: tokenplace-deploy requires explicit values=<...> and tag=<immutable-tag> or default_tag=<immutable-tag>." >&2
      exit 1
    fi

    [ -n "${resolved_tag}" ] && validate_immutable_tag "${resolved_tag}"
    [ -n "${resolved_default_tag}" ] && validate_immutable_tag "${resolved_default_tag}"

    just --justfile "{{ justfile_directory() }}/justfile" helm-oci-install \
      release='{{ release }}' namespace='{{ namespace }}' chart='{{ chart }}' values='{{ values }}' \
      version_file='{{ version_file }}' version='{{ version }}' tag="${resolved_tag}" default_tag="${resolved_default_tag}" env='{{ env }}' host='{{ host }}' app=tokenplace

# Upgrade-only path for existing token.place releases.
tokenplace-upgrade release='tokenplace' namespace='tokenplace' chart='oci://ghcr.io/futuroptimist/charts/tokenplace' values='' version_file='docs/apps/tokenplace.version' version='' tag='' default_tag='' env='' host='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    validate_immutable_tag() {
      local candidate="$(echo "$1" | tr '[:upper:]' '[:lower:]')"
      # Branch-prefixed tags are allowed only as branch-<7+ hex SHA>; branch
      # names or branch-like moving tags stay rejected.
      if [[ "${candidate}" == *latest* ]] ||
        [[ "${candidate}" =~ ^(main|master|dev|develop|staging|prod|production|release)$ ]] ||
        [[ "${candidate}" =~ -(main|master|dev|develop|staging|prod|production|release)$ ]] ||
        {
          [[ "${candidate}" =~ ^(main|master|dev|develop|staging|prod|production|release)- ]] &&
            ! [[ "${candidate}" =~ ^(main|master|dev|develop|staging|prod|production|release)-[0-9a-f]{7,}$ ]]
        }; then
        echo "ERROR: mutable tag '$1' is not allowed. Use an immutable branch-sha tag (example: main-deadbee)." >&2
        exit 1
      fi
    }

    resolved_tag="$(echo "{{ tag }}" | xargs || true)"
    resolved_default_tag="$(echo "{{ default_tag }}" | xargs || true)"

    if [ -z "{{ values }}" ] || { [ -z "${resolved_tag}" ] && [ -z "${resolved_default_tag}" ]; }; then
      echo "ERROR: tokenplace-upgrade requires explicit values=<...> and tag=<immutable-tag> or default_tag=<immutable-tag>." >&2
      exit 1
    fi

    [ -n "${resolved_tag}" ] && validate_immutable_tag "${resolved_tag}"
    [ -n "${resolved_default_tag}" ] && validate_immutable_tag "${resolved_default_tag}"

    just --justfile "{{ justfile_directory() }}/justfile" helm-oci-upgrade \
      release='{{ release }}' namespace='{{ namespace }}' chart='{{ chart }}' values='{{ values }}' \
      version_file='{{ version_file }}' version='{{ version }}' tag="${resolved_tag}" default_tag="${resolved_default_tag}" env='{{ env }}' host='{{ host }}' app=tokenplace

tokenplace-rollback release='tokenplace' namespace='tokenplace' revision='' env='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    if [ -z '{{ release }}' ] || [ -z '{{ namespace }}' ] || [ -z '{{ revision }}' ]; then
      echo "Usage: just tokenplace-rollback release=<name> namespace=<ns> revision=<helm_revision> [env=<dev|staging|prod>]" >&2
      exit 1
    fi
    ns='{{ namespace }}'
    release='{{ release }}'
    env_name='{{ env }}'
    while [ "${env_name#env=}" != "${env_name}" ]; do
      env_name="${env_name#env=}"
    done
    if [ -z "${env_name}" ] && [ -n "${SUGARKUBE_ENV:-}" ]; then
      env_name="${SUGARKUBE_ENV}"
    fi
    if [ "${env_name}" = "int" ]; then
      env_name="staging"
    fi
    export KUBECONFIG="${KUBECONFIG:-${HOME}/.kube/config}"
    if [ -z "${env_name}" ]; then
      echo "ERROR: tokenplace-rollback requires a requested environment." >&2
      echo "Pass env=<dev|staging|prod> or deliberately export SUGARKUBE_ENV before invoking rollback." >&2
      exit 1
    fi
    case "${env_name}" in
      dev|staging|prod) ;;
      *) echo "ERROR: env must be one of dev|staging|prod." >&2; exit 1 ;;
    esac
    just --justfile "{{ justfile_directory() }}/justfile" assert-cluster-env "${env_name}" "${KUBECONFIG}" >/dev/null
    export SUGARKUBE_ENV="${env_name}"

    helm -n "${ns}" rollback "${release}" '{{ revision }}'

    workloads="$(
      {
        kubectl -n "${ns}" get deploy,statefulset \
          -l "app.kubernetes.io/instance=${release}" \
          -o jsonpath='{range .items[*]}{.kind}/{.metadata.name}{"\n"}{end}'
        kubectl -n "${ns}" get deploy,statefulset \
          -l "release=${release}" \
          -o jsonpath='{range .items[*]}{.kind}/{.metadata.name}{"\n"}{end}'
      } | sed '/^$/d' | sort -u
    )"

    if [ -z "${workloads}" ]; then
      echo "No Deployment or StatefulSet found for Helm release ${release} in namespace ${ns}" >&2
      exit 1
    fi

    while IFS= read -r workload; do
      [ -n "${workload}" ] || continue
      kubectl -n "${ns}" rollout status "${workload}" --timeout=180s
    done <<< "${workloads}"

tokenplace-debug-logs namespace='tokenplace':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"
    ns="{{ namespace }}"

    echo "=== token.place pods in namespace ${ns} ==="
    kubectl get pods -n "${ns}" -o wide || true

    selector='app.kubernetes.io/name=tokenplace'
    tokenplace_pods="$(kubectl get pods -n "${ns}" -l "${selector}" -o jsonpath='{.items[*].metadata.name}' 2>/dev/null || true)"
    if [ -z "${tokenplace_pods}" ]; then
      selector='app.kubernetes.io/instance=tokenplace'
      tokenplace_pods="$(kubectl get pods -n "${ns}" -l "${selector}" -o jsonpath='{.items[*].metadata.name}' 2>/dev/null || true)"
    fi

    echo
    echo "=== token.place logs (last 200 lines per pod, selector: ${selector}) ==="
    if [ -z "${tokenplace_pods}" ]; then
      echo "No pods found with supported token.place selectors in namespace ${ns}" >&2
    else
      for pod in ${tokenplace_pods}; do
        echo
        echo "--- pod: ${pod} ---"
        kubectl logs -n "${ns}" "${pod}" --tail='200' || true
      done
    fi

    echo
    echo "=== Traefik logs (last 200 lines) ==="
    kubectl logs -n kube-system -l app.kubernetes.io/name=traefik --tail=200 || true

tokenplace-debug-logs-env env='staging' namespace='tokenplace':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    export KUBECONFIG="${HOME}/.kube/config"
    just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env "${env_name}"
    just --justfile "{{ justfile_directory() }}/justfile" tokenplace-debug-logs namespace="{{ namespace }}"

# Install-or-upgrade danielsmith from OCI chart with immutable tag policy.
danielsmith-oci-deploy env='staging' tag='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    case "${env_name}" in
      dev|staging|prod) ;;
      *)
        echo "ERROR: env must be one of dev|staging|prod." >&2
        exit 1
        ;;
    esac

    validate_immutable_tag() {
      local candidate="${1}"
      local tag_lc
      tag_lc="$(echo "${candidate}" | tr '[:upper:]' '[:lower:]')"
      if [[ "${tag_lc}" == *latest* ]] \
        || [[ "${tag_lc}" =~ ^(main|master|dev|develop|staging|prod|production|release)$ ]] \
        || [[ "${tag_lc}" =~ -(main|master|dev|develop|staging|prod|production|release)$ ]] \
        || ([[ "${tag_lc}" =~ ^(main|master|dev|develop|staging|prod|production|release)- ]] && [[ ! "${tag_lc}" =~ ^(main|master|dev|develop|staging|prod|production|release)-[0-9a-f]{7,}$ ]]) \
        || ([[ "${tag_lc}" =~ -[0-9a-f]{7,}$ ]] && [[ ! "${tag_lc}" =~ ^[a-z0-9][a-z0-9._-]*-[0-9a-f]{7,}$ ]]); then
        echo "ERROR: mutable tag '${candidate}' is not allowed. Use an immutable branch-sha tag (example: main-deadbee)." >&2
        exit 1
      fi
    }

    resolved_tag="$(echo '{{ tag }}' | xargs)"
    while [ "${resolved_tag#tag=}" != "${resolved_tag}" ]; do
      resolved_tag="${resolved_tag#tag=}"
    done
    if [ -z "${resolved_tag}" ]; then
      echo "ERROR: tag is required for immutable deploys." >&2
      exit 1
    fi
    validate_immutable_tag "${resolved_tag}"

    values_chain='docs/examples/danielsmith.values.dev.yaml'
    if [ "${env_name}" = "staging" ]; then
      values_chain='docs/examples/danielsmith.values.dev.yaml,docs/examples/danielsmith.values.staging.yaml'
    elif [ "${env_name}" = "prod" ]; then
      values_chain='docs/examples/danielsmith.values.dev.yaml,docs/examples/danielsmith.values.prod.yaml'
    fi

    export KUBECONFIG="${HOME}/.kube/config"
    just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env "${env_name}"
    export SUGARKUBE_ENV="${env_name}"

    just --justfile "{{ justfile_directory() }}/justfile" helm-oci-install \
      release='danielsmith' namespace='danielsmith' \
      chart='oci://ghcr.io/futuroptimist/charts/danielsmith' \
      values="${values_chain}" \
      version_file='docs/apps/danielsmith.version' \
      tag="${resolved_tag}" \
      env="${env_name}" app=danielsmith

    scripts/ensure_user_kubeconfig.sh || true
    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"

    echo
    workloads="$(
      {
        kubectl -n danielsmith get deploy,statefulset,daemonset \
          -l 'app.kubernetes.io/instance=danielsmith' \
          -o jsonpath='{range .items[*]}{.kind}/{.metadata.name}{"\n"}{end}'
        kubectl -n danielsmith get deploy,statefulset,daemonset \
          -l 'release=danielsmith' \
          -o jsonpath='{range .items[*]}{.kind}/{.metadata.name}{"\n"}{end}'
      } 2>/dev/null | sed '/^$/d' | sort -u
    )"
    if [ -z "${workloads}" ]; then
      echo "No rollout-capable workloads found for release danielsmith in namespace danielsmith" >&2
    else
      echo "Resolved images for danielsmith workloads:"
      while IFS= read -r workload; do
        [ -n "${workload}" ] || continue
        echo "--- ${workload} ---"
        kubectl -n danielsmith get "${workload}" -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"="}{.image}{"\n"}{end}' || true
      done <<< "${workloads}"
    fi

    ingress_host="$(kubectl -n danielsmith get ingress -o jsonpath='{.items[0].spec.rules[0].host}' 2>/dev/null || true)"
    if [ -n "${ingress_host}" ]; then
      echo
      echo "Post-deploy checks:"
      echo "  curl -fsS https://${ingress_host}/"
      echo "  curl -fsS https://${ingress_host}/livez"
      echo "  curl -fsS https://${ingress_host}/healthz"
    fi

danielsmith-oci-promote-prod tag='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    config_exports="$(python3 "{{ justfile_directory() }}/scripts/app_config.py" shell \
      --app danielsmith \
      --env prod \
      --tag {{ quote(tag) }} \
      --prod-tag-fallback \
      --require-tag)"
    eval "${config_exports}"
    just --justfile "{{ justfile_directory() }}/justfile" danielsmith-oci-deploy env=prod tag="${SUGARKUBE_TAG}"

# Upgrade-only danielsmith OCI redeploy path.
danielsmith-oci-redeploy env='staging' tag='':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    case "${env_name}" in
      dev|staging|prod) ;;
      *)
        echo "ERROR: env must be one of dev|staging|prod." >&2
        exit 1
        ;;
    esac

    validate_immutable_tag() {
      local candidate="${1}"
      local tag_lc
      tag_lc="$(echo "${candidate}" | tr '[:upper:]' '[:lower:]')"
      if [[ "${tag_lc}" == *latest* ]] \
        || [[ "${tag_lc}" =~ ^(main|master|dev|develop|staging|prod|production|release)$ ]] \
        || [[ "${tag_lc}" =~ -(main|master|dev|develop|staging|prod|production|release)$ ]] \
        || ([[ "${tag_lc}" =~ ^(main|master|dev|develop|staging|prod|production|release)- ]] && [[ ! "${tag_lc}" =~ ^(main|master|dev|develop|staging|prod|production|release)-[0-9a-f]{7,}$ ]]) \
        || ([[ "${tag_lc}" =~ -[0-9a-f]{7,}$ ]] && [[ ! "${tag_lc}" =~ ^[a-z0-9][a-z0-9._-]*-[0-9a-f]{7,}$ ]]); then
        echo "ERROR: mutable tag '${candidate}' is not allowed. Use an immutable branch-sha tag (example: main-deadbee)." >&2
        exit 1
      fi
    }
    read_prod_tag() { sed -e 's/#.*$//' -e '/^[[:space:]]*$/d' docs/apps/danielsmith.prod.tag | head -n1 | tr -d '[:space:]'; }

    resolved_tag="$(echo '{{ tag }}' | xargs)"
    while [ "${resolved_tag#tag=}" != "${resolved_tag}" ]; do
      resolved_tag="${resolved_tag#tag=}"
    done
    if [ -z "${resolved_tag}" ] && [ "${env_name}" = "prod" ]; then
      resolved_tag="$(read_prod_tag 2>/dev/null || true)"
      [ -n "${resolved_tag}" ] || { echo "ERROR: prod requires tag=<immutable-tag> or docs/apps/danielsmith.prod.tag." >&2; exit 1; }
    fi
    if [ "${env_name}" != "prod" ] && [ -z "${resolved_tag}" ]; then
      echo "ERROR: env=${env_name} redeploy requires explicit tag=<immutable-tag>." >&2
      echo "Non-prod redeploy intentionally has no baked-in fallback tag so this path is reproducible and reviewable." >&2
      exit 1
    fi
    [ -n "${resolved_tag}" ] && validate_immutable_tag "${resolved_tag}"

    values_chain='docs/examples/danielsmith.values.dev.yaml'
    default_tag=''
    if [ "${env_name}" = "staging" ]; then
      values_chain='docs/examples/danielsmith.values.dev.yaml,docs/examples/danielsmith.values.staging.yaml'
    elif [ "${env_name}" = "prod" ]; then
      values_chain='docs/examples/danielsmith.values.dev.yaml,docs/examples/danielsmith.values.prod.yaml'
    fi

    export KUBECONFIG="${HOME}/.kube/config"
    just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env "${env_name}"
    export SUGARKUBE_ENV="${env_name}"

    just --justfile "{{ justfile_directory() }}/justfile" helm-oci-upgrade \
      release='danielsmith' namespace='danielsmith' \
      chart='oci://ghcr.io/futuroptimist/charts/danielsmith' \
      values="${values_chain}" \
      version_file='docs/apps/danielsmith.version' \
      tag="${resolved_tag}" \
      env="${env_name}" default_tag="${default_tag}" app=danielsmith

    scripts/ensure_user_kubeconfig.sh || true
    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"

danielsmith-debug-logs namespace='danielsmith':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"
    ns="{{ namespace }}"

    echo "=== danielsmith pods in namespace ${ns} ==="
    kubectl get pods -n "${ns}" -o wide || true

    selector='app.kubernetes.io/name=danielsmith'
    danielsmith_pods="$(kubectl get pods -n "${ns}" -l "${selector}" -o jsonpath='{.items[*].metadata.name}' 2>/dev/null || true)"
    if [ -z "${danielsmith_pods}" ]; then
      selector='app.kubernetes.io/instance=danielsmith'
      danielsmith_pods="$(kubectl get pods -n "${ns}" -l "${selector}" -o jsonpath='{.items[*].metadata.name}' 2>/dev/null || true)"
    fi

    echo
    echo "=== danielsmith logs (last 200 lines per pod, selector: ${selector}) ==="
    if [ -z "${danielsmith_pods}" ]; then
      echo "No pods found with supported danielsmith selectors in namespace ${ns}" >&2
    else
      for pod in ${danielsmith_pods}; do
        echo
        echo "--- pod: ${pod} ---"
        kubectl logs -n "${ns}" "${pod}" --tail='200' || true
      done
    fi

    echo
    echo "=== Traefik logs (last 200 lines) ==="
    kubectl logs -n kube-system -l app.kubernetes.io/name=traefik --tail=200 || true

danielsmith-debug-logs-env env='staging' namespace='danielsmith':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    export KUBECONFIG="${HOME}/.kube/config"
    just --justfile "{{ justfile_directory() }}/justfile" kubeconfig-env "${env_name}"
    just --justfile "{{ justfile_directory() }}/justfile" danielsmith-debug-logs namespace="{{ namespace }}"

danielsmith-status namespace='danielsmith' release='danielsmith' host_key='ingress.host':
    @just app-status namespace='{{ namespace }}' release='{{ release }}' host_key='{{ host_key }}'

tokenplace-logs namespace='tokenplace' selector='app.kubernetes.io/name=tokenplace' tail='200':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"
    ns="{{ namespace }}"
    selector="{{ selector }}"

    echo "=== token.place pods in namespace ${ns} matching selector ${selector} ==="
    kubectl get pods -n "${ns}" -l "${selector}" -o wide || {
      echo "Failed to list token.place pods with selector ${selector} in namespace ${ns}" >&2
    }

    echo
    echo "=== token.place logs (last {{ tail }} lines per pod, selector: ${selector}) ==="
    tokenplace_pods=$(kubectl get pods -n "${ns}" -l "${selector}" -o jsonpath='{.items[*].metadata.name}' 2>/dev/null || true)

    if [ -z "${tokenplace_pods}" ]; then
      echo "No pods found with selector {{ selector }} in namespace ${ns}" >&2
    else
      for pod in ${tokenplace_pods}; do
        echo
        echo "--- pod: ${pod} ---"
        kubectl logs -n "${ns}" "${pod}" --tail='{{ tail }}' || {
          echo "Failed to fetch logs for pod ${pod}" >&2
        }
      done
    fi

# Validation helper keeps generic defaults as placeholders; set selector/release/health_url per deployment.

# Do not treat tokenplace-relay defaults here as final token.place production naming.
tokenplace-validate namespace='tokenplace' release='tokenplace' health_url='' selector='app.kubernetes.io/name=tokenplace':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    just --justfile "{{ justfile_directory() }}/justfile" tokenplace-status \
      namespace='{{ namespace }}' release='{{ release }}'

    kubectl -n '{{ namespace }}' get pods -l '{{ selector }}'
    if [ -n '{{ health_url }}' ]; then
      health_response="$(curl -fsS '{{ health_url }}')"
      printf '%.400s\n' "${health_response}"
      echo
    else
      echo "No health_url provided; skipping HTTP health check."
    fi

# Port-forward helper uses placeholder defaults for convenience; override service/ports for real app components.

# Keep this recipe generic while token.place release/service naming is still being finalized.
tokenplace-port-forward namespace='tokenplace' service='tokenplace' local_port='5010' remote_port='80':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"
    svc='{{ service }}'

    echo "Port-forwarding ${svc} to localhost:{{ local_port }} (Ctrl+C to stop)..."
    kubectl -n '{{ namespace }}' port-forward svc/${svc} {{ local_port }}:{{ remote_port }}

app-status app='' env='staging' config='' namespace='' release='' host_key='ingress.host':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    kubectl_context_args=()
    helm_context_args=()
    if [ -n {{ quote(app) }} ]; then
        eval "$(python3 "{{ justfile_directory() }}/scripts/app_config.py" shell \
          --app {{ quote(app) }} \
          --env {{ quote(env) }} \
          --config {{ quote(config) }})"
        if [ -z "${KUBECONFIG:-}" ]; then
            export KUBECONFIG="${HOME}/.kube/config"
        fi
        kube_context="sugar-${SUGARKUBE_ENV}"
        kubectl_context_args=(--context "${kube_context}")
        helm_context_args=(--kube-context "${kube_context}")
        namespace="${SUGARKUBE_NAMESPACE}"
        release="${SUGARKUBE_RELEASE}"
        host_key="${SUGARKUBE_STATUS_HOST_KEY:-ingress.host}"
    else
        if [ -z "${KUBECONFIG:-}" ]; then
            export KUBECONFIG="${HOME}/.kube/config"
        fi
        namespace={{ quote(namespace) }}
        release={{ quote(release) }}
        host_key={{ quote(host_key) }}
    fi

    if [ -z "${namespace}" ]; then
        echo "Set app=<name> or namespace=<namespace> to inspect." >&2
        exit 1
    fi

    if ! command -v kubectl >/dev/null 2>&1; then
        echo "kubectl is required to check the deployment." >&2
        exit 1
    fi

    kubectl "${kubectl_context_args[@]}" -n "${namespace}" get pods
    kubectl "${kubectl_context_args[@]}" -n "${namespace}" get ingress

    if [ -n "${release}" ] && command -v helm >/dev/null 2>&1; then
        host="$(
            helm "${helm_context_args[@]}" get values "${release}"                 --namespace "${namespace}"                 --all --output json 2>/dev/null |
                python3 "{{ justfile_directory() }}/scripts/app_config.py" host-value "${host_key}" || true
        )"
    else
        host=""
    fi

    if [ -n "${host}" ]; then
        printf 'Public URL: https://%s\n' "${host}"
    else
        echo "Public URL host not recorded; check the Helm release values."
    fi

wipe:
    #!/usr/bin/env bash
    set -euo pipefail

    sudo -E bash scripts/cleanup_mdns_publishers.sh
    sudo --preserve-env=SUGARKUBE_CLUSTER,SUGARKUBE_ENV,DRY_RUN,ALLOW_NON_ROOT bash scripts/wipe_node.sh

    scripts_dir="{{ justfile_directory() }}/scripts"
    if [ -x "${scripts_dir}/unset_doc_env_vars.sh" ]; then
        # shellcheck disable=SC1090
        source "${scripts_dir}/unset_doc_env_vars.sh"
    else
        printf 'WARNING: %s/unset_doc_env_vars.sh missing; environment variables not cleared.\n' "${scripts_dir}" >&2
    fi

scripts_dir := justfile_directory() + "/scripts"
image_dir := env_var_or_default("IMAGE_DIR", env_var("HOME") + "/sugarkube/images")
image_name := env_var_or_default("IMAGE_NAME", "sugarkube.img")
image_path := image_dir + "/" + image_name
install_cmd := env_var_or_default("INSTALL_CMD", scripts_dir + "/install_sugarkube_image.sh")
flash_cmd := env_var_or_default("FLASH_CMD", scripts_dir + "/flash_pi_media.sh")
flash_report_cmd := env_var_or_default("FLASH_REPORT_CMD", scripts_dir + "/flash_pi_media_report.py")
download_cmd := env_var_or_default("DOWNLOAD_CMD", scripts_dir + "/download_pi_image.sh")
download_args := env_var_or_default("DOWNLOAD_ARGS", "")
flash_args := env_var_or_default("FLASH_ARGS", "--assume-yes")
flash_report_args := env_var_or_default("FLASH_REPORT_ARGS", "")
flash_device := env_var_or_default("FLASH_DEVICE", "")
spot_check_cmd := env_var_or_default("SPOT_CHECK_CMD", scripts_dir + "/spot_check.sh")
spot_check_args := env_var_or_default("SPOT_CHECK_ARGS", "")
eeprom_cmd := env_var_or_default("EEPROM_CMD", scripts_dir + "/eeprom_nvme_first.sh")
boot_order_cmd := env_var_or_default("BOOT_ORDER_CMD", scripts_dir + "/boot_order.sh")
eeprom_args := env_var_or_default("EEPROM_ARGS", "")
clone_cmd := env_var_or_default("CLONE_CMD", scripts_dir + "/clone_to_nvme.sh")
clone_args := env_var_or_default("CLONE_ARGS", "")
clone_target := env_var_or_default("TARGET", "")
clone_wipe := env_var_or_default("WIPE", "0")
clean_mounts_cmd := env_var_or_default("CLEAN_MOUNTS_CMD", scripts_dir + "/cleanup_clone_mounts.sh")
preflight_cmd := env_var_or_default("PREFLIGHT_CMD", scripts_dir + "/preflight_clone.sh")
verify_clone_cmd := env_var_or_default("VERIFY_CLONE_CMD", scripts_dir + "/verify_clone.sh")
finalize_nvme_cmd := env_var_or_default("FINALIZE_NVME_CMD", scripts_dir + "/finalize_nvme.sh")
rollback_helper_cmd := env_var_or_default("ROLLBACK_HELPER_CMD", scripts_dir + "/rollback_to_sd_helper.sh")
validate_cmd := env_var_or_default("VALIDATE_CMD", scripts_dir + "/ssd_post_clone_validate.py")
validate_args := env_var_or_default("VALIDATE_ARGS", "")
post_clone_cmd := env_var_or_default("POST_CLONE_CMD", scripts_dir + "/post_clone_verify.sh")
post_clone_args := env_var_or_default("POST_CLONE_ARGS", "")
migrate_artifacts := env_var_or_default("MIGRATE_ARTIFACTS", justfile_directory() + "/artifacts/migrate-to-nvme")
migrate_skip_eeprom := env_var_or_default("SKIP_EEPROM", "0")
migrate_no_reboot := env_var_or_default("NO_REBOOT", "0")
qr_cmd := env_var_or_default("QR_CMD", justfile_directory() + "/scripts/generate_qr_codes.py")
qr_args := env_var_or_default("QR_ARGS", "")
health_cmd := env_var_or_default("HEALTH_CMD", justfile_directory() + "/scripts/ssd_health_monitor.py")
health_args := env_var_or_default("HEALTH_ARGS", "")
smoke_cmd := env_var_or_default("SMOKE_CMD", justfile_directory() + "/scripts/pi_smoke_test.py")
smoke_args := env_var_or_default("SMOKE_ARGS", "")
qemu_smoke_cmd := env_var_or_default("QEMU_SMOKE_CMD", justfile_directory() + "/scripts/qemu_pi_smoke_test.py")
qemu_smoke_args := env_var_or_default("QEMU_SMOKE_ARGS", "")
qemu_smoke_image := env_var_or_default("QEMU_SMOKE_IMAGE", "")
qemu_smoke_artifacts := env_var_or_default("QEMU_SMOKE_ARTIFACTS", justfile_directory() + "/artifacts/qemu-smoke")
support_bundle_cmd := env_var_or_default("SUPPORT_BUNDLE_CMD", justfile_directory() + "/scripts/collect_support_bundle.py")
support_bundle_args := env_var_or_default("SUPPORT_BUNDLE_ARGS", "")
support_bundle_host := env_var_or_default("SUPPORT_BUNDLE_HOST", "")
field_guide_cmd := env_var_or_default("FIELD_GUIDE_CMD", justfile_directory() + "/scripts/render_field_guide_pdf.py")
field_guide_args := env_var_or_default("FIELD_GUIDE_ARGS", "")
telemetry_cmd := env_var_or_default("TELEMETRY_CMD", justfile_directory() + "/scripts/publish_telemetry.py")
telemetry_args := env_var_or_default("TELEMETRY_ARGS", "")
teams_cmd := env_var_or_default("TEAMS_CMD", justfile_directory() + "/scripts/sugarkube_teams.py")
teams_args := env_var_or_default("TEAMS_ARGS", "")
workflow_notify_cmd := env_var_or_default("WORKFLOW_NOTIFY_CMD", justfile_directory() + "/scripts/workflow_artifact_notifier.py")
workflow_notify_args := env_var_or_default("WORKFLOW_NOTIFY_ARGS", "")
badge_cmd := env_var_or_default("BADGE_CMD", justfile_directory() + "/scripts/update_hardware_boot_badge.py")
badge_args := env_var_or_default("BADGE_ARGS", "")
rehearsal_cmd := env_var_or_default("REHEARSAL_CMD", justfile_directory() + "/scripts/pi_multi_node_join_rehearsal.py")
rehearsal_args := env_var_or_default("REHEARSAL_ARGS", "")
cluster_cmd := env_var_or_default("CLUSTER_CMD", justfile_directory() + "/scripts/pi_multi_node_join_rehearsal.py")
cluster_args := env_var_or_default("CLUSTER_ARGS", "")
cluster_bootstrap_args := env_var_or_default("CLUSTER_BOOTSTRAP_ARGS", "")
token_place_sample_cmd := env_var_or_default("TOKEN_PLACE_SAMPLE_CMD", justfile_directory() + "/scripts/token_place_replay_samples.py")
token_place_sample_args := env_var_or_default("TOKEN_PLACE_SAMPLE_ARGS", "--samples-dir " + justfile_directory() + "/samples/token_place")
mac_setup_cmd := env_var_or_default("MAC_SETUP_CMD", justfile_directory() + "/scripts/sugarkube_setup.py")
mac_setup_args := env_var_or_default("MAC_SETUP_ARGS", "")
start_here_args := env_var_or_default("START_HERE_ARGS", "")
sugarkube_cli := env_var_or_default("SUGARKUBE_CLI", justfile_directory() + "/scripts/sugarkube")
docs_verify_args := env_var_or_default("DOCS_VERIFY_ARGS", "")
simplify_docs_args := env_var_or_default("SIMPLIFY_DOCS_ARGS", "")
nvme_health_args := env_var_or_default("NVME_HEALTH_ARGS", "")

_default:
    @just default

help:
    @just --list

# Download the latest release or a specific asset into IMAGE_DIR

# Usage: just download-pi-image DOWNLOAD_ARGS="--release v1.2.3"
download-pi-image:
    "{{ download_cmd }}" --dir "{{ image_dir }}" {{ download_args }}

# Expand an image into IMAGE_PATH, downloading releases when missing

# Usage: just install-pi-image DOWNLOAD_ARGS="--release v1.2.3"
install-pi-image:
    "{{ install_cmd }}" --dir "{{ image_dir }}" --image "{{ image_path }}" {{ download_args }}

# Download (via install-pi-image) and flash to FLASH_DEVICE. Run with sudo.

# Usage: sudo just flash-pi FLASH_DEVICE=/dev/sdX
flash-pi: install-pi-image
    if [ -z "{{ flash_device }}" ]; then echo "Set FLASH_DEVICE to the target device (e.g. /dev/sdX) before running flash-pi." >&2; exit 1; fi
    "{{ flash_cmd }}" --image "{{ image_path }}" --device "{{ flash_device }}" {{ flash_args }}

# Download (via install-pi-image) and flash while generating Markdown/HTML reports.

# Usage: sudo just flash-pi-report FLASH_DEVICE=/dev/sdX FLASH_REPORT_ARGS="--cloud-init ~/user-data"
flash-pi-report: install-pi-image
    if [ -z "{{ flash_device }}" ]; then echo "Set FLASH_DEVICE to the target device (e.g. /dev/sdX) before running flash-pi-report." >&2; exit 1; fi
    "{{ flash_report_cmd }}" --image "{{ image_path }}" --device "{{ flash_device }}" {{ flash_args }} {{ flash_report_args }}

# Run the end-to-end readiness checks

# Usage: just doctor
doctor:
    "{{ justfile_directory() }}/scripts/sugarkube_doctor.sh"

# Surface the Start Here handbook in the terminal

# Usage: just start-here START_HERE_ARGS="--path-only"
start-here:
    "{{ sugarkube_cli }}" docs start-here {{ start_here_args }}

# Revert cmdline.txt and fstab entries back to the SD card defaults
# Usage: sudo just rollback-to-sd
# Run the Raspberry Pi spot check and capture artifacts

# Usage: sudo just spot-check
spot-check:
    "{{ spot_check_cmd }}" {{ spot_check_args }}

# Inspect or align the EEPROM boot order

# Usage: sudo just boot-order sd-nvme-usb
boot-order preset:
    "{{ boot_order_cmd }}" preset "{{ preset }}"

# Deprecated wrapper retained for one release; prefer `just boot-order nvme-first`

# Usage: sudo just eeprom-nvme-first
eeprom-nvme-first:
    @echo "[deprecated] 'just eeprom-nvme-first' will be removed in a future release." >&2
    @echo "[deprecated] Use 'just boot-order nvme-first' next time." >&2
    @echo "[deprecated] Applying BOOT_ORDER=0xF416 (NVMe → SD → USB → repeat)." >&2
    just --justfile "{{ justfile_directory() }}/justfile" boot-order nvme-first

# Clone the active SD card to the preferred NVMe/USB target

# Usage: sudo TARGET=/dev/nvme0n1 WIPE=1 just clone-ssd
clone-ssd:
    if [ -z "{{ clone_target }}" ]; then echo "Set TARGET to the destination device (e.g. /dev/nvme0n1) before running clone-ssd." >&2; exit 1; fi
    sudo --preserve-env=TARGET,WIPE,ALLOW_NON_ROOT,ALLOW_FAKE_BLOCK \
        "{{ clone_cmd }}" --target "{{ clone_target }}" {{ clone_args }}

show-disks:
    lsblk -e7 -o NAME,MAJ:MIN,SIZE,TYPE,FSTYPE,LABEL,UUID,PARTUUID,MOUNTPOINTS

preflight:
    if [ -z "{{ clone_target }}" ]; then echo "Set TARGET to the destination device (e.g. /dev/nvme0n1) before running preflight." >&2; exit 1; fi
    sudo --preserve-env=TARGET,WIPE \
    "{{ preflight_cmd }}"

verify-clone:
    if [ -z "{{ clone_target }}" ]; then echo "Set TARGET to the destination device (e.g. /dev/nvme0n1) before running verify-clone." >&2; exit 1; fi
    sudo --preserve-env=TARGET,MOUNT_BASE \
    env MOUNT_BASE={{ env_var_or_default("MOUNT_BASE", "/mnt/clone") }} \
    "{{ verify_clone_cmd }}"

finalize-nvme:
    sudo --preserve-env=EDITOR,FINALIZE_NVME_EDIT \
    "{{ finalize_nvme_cmd }}"

rollback-to-sd:
    "{{ rollback_helper_cmd }}"

# Clean up residual clone mounts and automounts.
# Usage:
#   just clean-mounts
#   TARGET=/dev/nvme1n1 MOUNT_BASE=/mnt/clone just clean-mounts
#   just clean-mounts -- --verbose --dry-run
#
# Notes:
# - Pass additional flags after `--`.
# - Defaults: TARGET=/dev/nvme0n1, MOUNT_BASE=/mnt/clone

clean-mounts args='':
    sudo --preserve-env=TARGET,MOUNT_BASE \
    env TARGET={{ env_var_or_default("TARGET", "/dev/nvme0n1") }} \
    MOUNT_BASE={{ env_var_or_default("MOUNT_BASE", "/mnt/clone") }} \
    "{{ clean_mounts_cmd }}" {{ args }}

clean-mounts-hard:
    sudo --preserve-env=TARGET,MOUNT_BASE \
    env TARGET={{ env_var_or_default("TARGET", "/dev/nvme0n1") }} \
    MOUNT_BASE={{ env_var_or_default("MOUNT_BASE", "/mnt/clone") }} \
    "{{ clean_mounts_cmd }}" --force

# One-command happy path: spot-check → EEPROM (optional) → clone → reboot

# Usage: sudo just migrate-to-nvme SKIP_EEPROM=1 NO_REBOOT=1
migrate-to-nvme:
    "{{ justfile_directory() }}/scripts/migrate_to_nvme.sh"

# Post-migration verification ensuring both partitions boot from NVMe

# Usage: sudo just post-clone-verify
post-clone-verify:
    "{{ post_clone_cmd }}" {{ post_clone_args }}

# Run post-clone validation against the active root filesystem

# Usage: sudo just validate-ssd-clone VALIDATE_ARGS="--stress-mb 256"
validate-ssd-clone:
    "{{ validate_cmd }}" {{ validate_args }}

# Collect SMART metrics and wear indicators for the active SSD

# Usage: sudo just monitor-ssd-health HEALTH_ARGS="--tag weekly"
monitor-ssd-health:
    "{{ health_cmd }}" {{ health_args }}

# Invoke the NVMe health helper shipped with the repository.
#

# Usage: sudo NVME_HEALTH_ARGS="--device /dev/nvme1n1" just nvme-health
nvme-health:
    command -v nvme >/dev/null 2>&1 || exit 0
    "{{ sugarkube_cli }}" nvme health {{ nvme_health_args }}

# Run pi_node_verifier remotely over SSH

# Usage: just smoke-test-pi SMOKE_ARGS="pi-a.local --reboot"
smoke-test-pi:
    "{{ smoke_cmd }}" {{ smoke_args }}

# Boot a built sugarkube image inside QEMU and collect first-boot reports

# Usage: sudo just qemu-smoke QEMU_SMOKE_IMAGE=deploy/sugarkube.img
qemu-smoke:
    if [ -z "{{ qemu_smoke_image }}" ]; then echo "Set QEMU_SMOKE_IMAGE to the built image (sugarkube.img or .img.xz)." >&2; exit 1; fi
    sudo "{{ qemu_smoke_cmd }}" --image "{{ qemu_smoke_image }}" --artifacts-dir "{{ qemu_smoke_artifacts }}" {{ qemu_smoke_args }}

# Render the printable Pi carrier field guide PDF

# Usage: just field-guide FIELD_GUIDE_ARGS="--wrap 70"
field-guide:
    "{{ field_guide_cmd }}" {{ field_guide_args }}

# Publish anonymized telemetry payloads once.
publish-telemetry:
    "{{ telemetry_cmd }}" {{ telemetry_args }}

# Send a manual Slack/Matrix notification using sugarkube-teams
notify-teams:
    "{{ teams_cmd }}" {{ teams_args }}

# Watch a workflow run and raise desktop notifications when artifacts are ready

# Usage: just notify-workflow WORKFLOW_NOTIFY_ARGS="--run-url https://github.com/..."
notify-workflow:
    "{{ workflow_notify_cmd }}" {{ workflow_notify_args }}

# Update the hardware boot conformance badge JSON

# Usage: just update-hardware-badge BADGE_ARGS="--status warn --notes 'pi-b'"
update-hardware-badge:
    "{{ badge_cmd }}" {{ badge_args }}

# Run multi-node join rehearsals against control-plane and candidate agents

# Usage: just rehearse-join REHEARSAL_ARGS="controller.local --agents pi-a.local"
rehearse-join:
    "{{ rehearsal_cmd }}" {{ rehearsal_args }}

# Apply the k3s join command to each agent and optionally wait for readiness

# Usage: just cluster-up CLUSTER_ARGS="control.local --agents worker-a worker-b --apply --apply-wait"
cluster-up:
    "{{ cluster_cmd }}" {{ cluster_args }}

# Usage: just cluster-bootstrap CLUSTER_BOOTSTRAP_ARGS="--config cluster.toml"
cluster-bootstrap:
    "{{ sugarkube_cli }}" pi cluster {{ cluster_bootstrap_args }}

# Install CLI dependencies inside GitHub Codespaces or fresh containers

# Usage: just codespaces-bootstrap
codespaces-bootstrap:
    sudo apt-get update
    sudo apt-get install -y \
    aspell \
    aspell-en \
    curl \
    gh \
    jq \
    pv \
    python3 \
    python3-pip \
    python3-venv \
    unzip \
    xz-utils
    python3 -m pip install --user --upgrade pip pre-commit pyspelling linkchecker

# Run spellcheck and linkcheck to keep docs automation aligned

# Usage: just docs-verify
docs-verify:
    "{{ sugarkube_cli }}" docs verify {{ docs_verify_args }}

# Install documentation prerequisites and run spell/link checks without touching

# code linters. Usage: just simplify-docs (forwards to sugarkube docs simplify)
simplify-docs:
    "{{ sugarkube_cli }}" docs simplify {{ simplify_docs_args }}

# Generate printable QR codes that link to the quickstart and troubleshooting docs

# Usage: just qr-codes QR_ARGS="--output-dir ~/qr"
qr-codes:
    "{{ qr_cmd }}" {{ qr_args }}

# Replay bundled token.place sample payloads and write reports

# Usage: just token-place-samples TOKEN_PLACE_SAMPLE_ARGS="--dry-run"
token-place-samples:
    "{{ sugarkube_cli }}" token-place samples {{ token_place_sample_args }}

# Run the macOS setup wizard to install brew formulas and scaffold directories

# Usage: just mac-setup MAC_SETUP_ARGS="--apply"
mac-setup:
    "{{ mac_setup_cmd }}" {{ mac_setup_args }}

# Collect Kubernetes, systemd, and compose diagnostics from a running Pi

# Usage: just support-bundle SUPPORT_BUNDLE_HOST=pi.local
support-bundle:
    if [ -z "{{ support_bundle_host }}" ]; then echo "Set SUPPORT_BUNDLE_HOST to the target host before running support-bundle." >&2; exit 1; fi
    "{{ support_bundle_cmd }}" "{{ support_bundle_host }}" {{ support_bundle_args }}

# Bootstrap Flux controllers and sync manifests for an environment
flux-bootstrap env='dev':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    if [ -z "${env_name}" ]; then
        printf 'ERROR: env must not be empty. Use env=dev|staging|prod.\n' >&2
        exit 1
    fi
    if [ "${env_name}" = "int" ]; then
        printf 'WARNING: env name "int" is deprecated; using env=staging.\n' >&2
        env_name="staging"
    fi
    "{{ scripts_dir }}/flux-bootstrap.sh" "${env_name}"

# Reconcile the platform Kustomization via Flux
platform-apply env='dev':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    if [ -z "${env_name}" ]; then
        printf 'ERROR: env must not be empty. Use env=dev|staging|prod.\n' >&2
        exit 1
    fi
    if [ "${env_name}" = "int" ]; then
        printf 'WARNING: env name "int" is deprecated; using env=staging.\n' >&2
        env_name="staging"
    fi
    case "${env_name}" in
        dev|staging|prod) ;;
        *)
            printf 'ERROR: env must be dev, staging or prod.\n' >&2
            exit 1
            ;;
    esac
    legacy="$(kubectl -n flux-system get kustomization flux-system --ignore-not-found -o name)"
    if [ -n "${legacy}" ]; then
        printf 'ERROR: Legacy Flux Kustomization exists; refusing reconciliation pending migration review.\n' >&2
        exit 1
    fi
    expected_path="./clusters/${env_name}"
    current_path="$(kubectl -n flux-system get kustomization platform -o 'jsonpath={.spec.path}')"
    if [ "${current_path}" != "${expected_path}" ]; then
        printf 'ERROR: Flux platform path differs from requested environment; refusing reconciliation.\n' >&2
        exit 1
    fi
    flux reconcile kustomization platform \
    --namespace flux-system \
    --with-source

# Reseal SOPS secrets for an environment
seal-secrets env='dev':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    if [ -z "${env_name}" ]; then
        printf 'ERROR: env must not be empty. Use env=dev|staging|prod.\n' >&2
        exit 1
    fi
    if [ "${env_name}" = "int" ]; then
        printf 'WARNING: env name "int" is deprecated; using env=staging.\n' >&2
        env_name="staging"
    fi
    "{{ scripts_dir }}/seal-secrets.sh" "${env_name}"

# Backwards-compatible alias that calls flux-bootstrap
platform-bootstrap env='dev':
    #!/usr/bin/env bash
    set -Eeuo pipefail

    env_input={{ quote(env) }}
    env_name="${env_input}"
    while [ "${env_name#env=}" != "${env_name}" ]; do
        env_name="${env_name#env=}"
    done
    if [ -z "${env_name}" ]; then
        printf 'ERROR: env must not be empty. Use env=dev|staging|prod.\n' >&2
        exit 1
    fi
    if [ "${env_name}" = "int" ]; then
        printf 'WARNING: env name "int" is deprecated; using env=staging.\n' >&2
        env_name="staging"
    fi
    just --justfile "{{ justfile_directory() }}/justfile" flux-bootstrap "${env_name}"

# Render the canonical non-Flux kube-prometheus-stack chart for staging or production (read-only).
observability-render env='':
    @scripts/observability_helm.sh render '{{ env }}'

# Fresh-install the canonical non-Flux kube-prometheus-stack release for staging or production.
observability-install env='':
    @env_name='{{ env }}'; while [ "${env_name#env=}" != "${env_name}" ]; do env_name="${env_name#env=}"; done; if [ "${env_name}" = staging ] || [ "${env_name}" = int ]; then python3 scripts/observability_app_metrics.py validate; fi
    @scripts/observability_helm.sh install '{{ env }}'

# Upgrade the existing canonical non-Flux kube-prometheus-stack release for staging or production.
observability-upgrade env='':
    @env_name='{{ env }}'; while [ "${env_name#env=}" != "${env_name}" ]; do env_name="${env_name#env=}"; done; if [ "${env_name}" = staging ] || [ "${env_name}" = int ]; then python3 scripts/observability_app_metrics.py validate; fi
    @scripts/observability_helm.sh upgrade '{{ env }}'

# Summarize the canonical non-Flux kube-prometheus-stack release for staging or production (read-only).
observability-status env='':
    @scripts/observability_helm.sh status '{{ env }}'

# Verify the canonical non-Flux core stack for staging or production (read-only).
observability-verify env='':
    @scripts/observability_helm.sh verify '{{ env }}'
    @env_name='{{ env }}'; while [ "${env_name#env=}" != "${env_name}" ]; do env_name="${env_name#env=}"; done; if [ "${env_name}" = staging ] || [ "${env_name}" = int ]; then python3 scripts/observability_app_metrics.py verify-all --env '{{ env }}'; fi

# Prove through the Grafana API that the staging dashboard is loaded (read-only).
observability-dashboard-verify env='':
    @scripts/observability_helm.sh dashboard-verify '{{ env }}'

# Interactively install or rotate the Grafana admin Secret (hidden input).
observability-grafana-secret-install env='':
    @scripts/observability_helm.sh grafana-secret-install '{{ env }}'

# Check the Grafana admin Secret/key contract without reading either value.
observability-grafana-secret-check env='':
    @scripts/observability_helm.sh grafana-secret-check '{{ env }}'

# Explicitly fire or resolve the staging-only synthetic PagerDuty alert (manual only).
observability-pagerduty-test env='' action='':
    @scripts/observability_helm.sh pagerduty-test '{{ env }}' '{{ action }}'

# Interactively install or rotate the staging watchdog ping URL (hidden input).
observability-watchdog-secret-install env='':
    @scripts/observability_helm.sh watchdog-secret-install '{{ env }}'

# Check the watchdog Secret/key contract without reading its value.
observability-watchdog-secret-check env='':
    @scripts/observability_helm.sh watchdog-secret-check '{{ env }}'

# Verify the live rule, alert, receiver structure, mount, and recent delivery logs.
observability-watchdog-verify env='':
    @scripts/observability_helm.sh watchdog-verify '{{ env }}'

# Interactively install or rotate an application's metrics bearer token (hidden input).
observability-app-metrics-secret-install app env='staging':
    #!/usr/bin/env bash
    case "$-" in *x*) printf '%s\n' 'error: shell xtrace is refused' >&2; exit 2;; esac
    python3 scripts/observability_app_metrics.py secret-install --app '{{ app }}' --env '{{ env }}'

# Check an application's metrics Secret/key contract without reading its value.
observability-app-metrics-secret-check app env='staging':
    @python3 scripts/observability_app_metrics.py secret-check --app '{{ app }}' --env '{{ env }}'

# Verify an application's authenticated Prometheus metrics contract.
observability-app-metrics-verify app env='staging':
    @python3 scripts/observability_app_metrics.py verify --app '{{ app }}' --env '{{ env }}'

# Create the exact, automatically expiring watchdog failure-drill silence.
observability-watchdog-drill-start env='':
    @scripts/observability_helm.sh watchdog-drill-create '{{ env }}'

# Inspect only the repository-owned watchdog failure-drill silence.
observability-watchdog-drill-status env='':
    @scripts/observability_helm.sh watchdog-drill-status '{{ env }}'

# Remove only the repository-owned watchdog failure-drill silence early.
observability-watchdog-drill-clear env='':
    @scripts/observability_helm.sh watchdog-drill-clear '{{ env }}'

# Render the pinned environment blackbox exporter and Probe manifests (read-only).
observability-blackbox-render env='':
    @scripts/observability_blackbox.sh render '{{ env }}'

# Render active Probe graphs and reject schedules that can exhaust reviewed quotas.
observability-blackbox-quotas env='':
    #!/usr/bin/env bash
    set -euo pipefail
    requested='{{ env }}'
    if [ -n "${requested}" ]; then
      python3 scripts/validate_probe_quotas.py --env "${requested#env=}"
    else
      python3 scripts/validate_probe_quotas.py --env staging
      python3 scripts/validate_probe_quotas.py --env prod
    fi

# Fresh-install the selected environment blackbox exporter and apply its Probes.
observability-blackbox-install env='':
    @scripts/observability_blackbox.sh install '{{ env }}'

# Upgrade the selected environment blackbox exporter and apply its Probes.
observability-blackbox-upgrade env='':
    @scripts/observability_blackbox.sh upgrade '{{ env }}'

# Summarize the selected environment blackbox resources (read-only).
observability-blackbox-status env='':
    @scripts/observability_blackbox.sh status '{{ env }}'

# Verify exporter readiness, Probe discovery, and successful series (read-only).
observability-blackbox-verify env='':
    @scripts/observability_blackbox.sh verify '{{ env }}'

# Silently configure and enable this staging node's Healthchecks.io heartbeat.
observability-node-heartbeat-install env='':
    @scripts/observability_node_heartbeat.sh install '{{ env }}'

# Show sanitized host heartbeat state without reading its credential.
observability-node-heartbeat-status env='':
    @scripts/observability_node_heartbeat.sh status '{{ env }}'

# Trigger one heartbeat and prove success while leaving its timer enabled.
observability-node-heartbeat-verify env='':
    @scripts/observability_node_heartbeat.sh verify '{{ env }}'

# Disable the heartbeat and destructively remove only its local owned assets.
observability-node-heartbeat-uninstall env='':
    @scripts/observability_node_heartbeat.sh uninstall '{{ env }}'

# Render the staging-only DNS/ingress HA resources without applying them.
staging-ingress-ha-render env='staging':
    scripts/staging_ingress_ha.sh render "{{ env }}"

staging-ingress-ha-status env='staging':
    scripts/staging_ingress_ha.sh status "{{ env }}"

staging-ingress-ha-apply env='staging':
    scripts/staging_ingress_ha.sh apply "{{ env }}"

staging-ingress-ha-upgrade env='staging':
    scripts/staging_ingress_ha.sh upgrade "{{ env }}"

staging-ingress-ha-verify env='staging':
    scripts/staging_ingress_ha.sh verify "{{ env }}"

staging-ingress-ha-rollback env='staging':
    scripts/staging_ingress_ha.sh rollback "{{ env }}"

# Collect sanitized, read-only production DNS/ingress and tunnel parity evidence.
prod-resilience-audit env *args:
    scripts/prod_resilience_audit.sh "{{ env }}" {{ args }}
