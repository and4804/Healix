# Windows version of inject-bad-release.sh. Creates a real ImagePullBackOff on a workload that HAS a previous
# good revision, so HEALIX can propose a rollback. Run only against the disposable Kind cluster.
$ctx = kubectl config current-context
if (-not $ctx.StartsWith("kind-")) { Write-Error "refusing: context '$ctx' is not a kind cluster"; exit 1 }
kubectl -n healix-demo set image deployment/healthy-web app=nginx:does-not-exist-9.9.9
kubectl -n healix-demo get pods -l app=healthy-web -w
