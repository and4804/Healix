#!/usr/bin/env bash
# Creates a real ImagePullBackOff / bad rollout on a workload that HAS a previous good revision,
# so HEALIX can propose a rollback. Run only against the disposable Kind cluster.
set -euo pipefail
ctx=$(kubectl config current-context)
[[ "$ctx" == kind-* ]] || { echo "refusing: context '$ctx' is not a kind cluster"; exit 1; }
kubectl -n healix-demo set image deployment/healthy-web app=nginx:does-not-exist-9.9.9
kubectl -n healix-demo get pods -l app=healthy-web -w
