<#
.SYNOPSIS
  Create the disposable Kind cluster + HEALIX demo workloads, using Docker OR Podman.
.EXAMPLE
  .\scripts\kind-up.ps1                       # auto-detect engine, 3-node cluster
  .\scripts\kind-up.ps1 -Engine podman -Small # Podman Desktop, single-node (lighter)
  .\scripts\kind-up.ps1 -Engine podman -Small -LoadImage   # also build + load the HEALIX image (run HEALIX in-cluster)
#>
param(
    [ValidateSet("auto", "docker", "podman")][string]$Engine = "auto",
    [switch]$Small,
    [switch]$LoadImage
)
. "$PSScriptRoot\_engine.ps1"
Set-Location (Split-Path $PSScriptRoot -Parent)

foreach ($t in "kind", "kubectl") { if (-not (Test-Tool $t)) { throw "'$t' is not on PATH." } }
$Engine = Resolve-Engine $Engine
Initialize-Engine $Engine
Write-Host "Container engine: $Engine" -ForegroundColor Cyan

$config = if ($Small) { "deploy/kind/kind-config-small.yaml" } else { "deploy/kind/kind-config.yaml" }
$existing = @(kind get clusters 2>$null)
if ($existing -contains "healix") {
    Write-Host "Kind cluster 'healix' already exists; reusing it."
} else {
    # Podman-on-WSL workarounds (both verified against exported node logs, not against a successful run yet):
    #  1) 'podman exec' puts the exec'd process (kubeadm) in the node's top-level cgroup, and Kind's kubelet pre-start script
    #     refuses to run while that cgroup is non-empty. A systemd drop-in first moves such processes into init.scope.
    #  2) The node's cgroup parents in the Podman VM don't enable the cpu/pids/... controllers, so pods fail with
    #     'cpu.weight: no such file or directory'. We enable the controllers on the parents (via a throwaway privileged
    #     container with the host cgroup namespace), then restart the kubelet so Kind's script re-delegates them.
    # Both run in a background job while 'kind create cluster' is working; the kubelet retries, so a few seconds of delay is fine.
    $fixJob = $null
    if ($Engine -eq "podman") {
        $fixJob = Start-Job -ScriptBlock {
            $dropin = @(
                '[Service]',
                'ExecStartPre=',
                'ExecStartPre=-/bin/sh -c ''for p in $$(cat /sys/fs/cgroup/cgroup.procs); do echo $$p > /sys/fs/cgroup/init.scope/cgroup.procs; done''',
                'ExecStartPre=/bin/sh -euc "if [ -f /sys/fs/cgroup/cgroup.controllers ]; then /kind/bin/create-kubelet-cgroup-v2.sh; fi"',
                'ExecStartPre=/bin/sh -euc "if [ ! -f /sys/fs/cgroup/cgroup.controllers ] && [ ! -d /sys/fs/cgroup/systemd/kubelet ]; then mkdir -p /sys/fs/cgroup/systemd/kubelet; fi"'
            )
            $dropB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($dropin -join "`n") + "`n"))
            $hostScript = @(
                'd=/sys/fs/cgroup',
                'show() { echo "$1 controllers=[$(cat $2/cgroup.controllers)] subtree=[$(cat $2/cgroup.subtree_control)] procs=$(wc -l < $2/cgroup.procs) type=$(cat $2/cgroup.type 2>/dev/null)"; }',
                'enable() { for k in cpuset cpu io memory pids; do echo +$k > $1/cgroup.subtree_control || echo "  enable +$k failed in $1"; done; }',
                'grep " /sys/fs/cgroup " /proc/mounts',
                'enable $d; show / $d',
                'for c in $(echo $PARENT | tr / " "); do d=$d/$c; enable $d; show /$c $d; done'
            )
            $hostB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($hostScript -join "`n") + "`n"))
            $dropDone = @{}; $hostDone = @{}
            for ($i = 0; $i -lt 360; $i++) {
                Start-Sleep -Milliseconds 500
                foreach ($node in @(podman ps --format '{{.Names}}' --filter 'name=healix-' 2>$null)) {
                    if (-not $node) { continue }
                    if (-not $hostDone[$node]) {
                        $cg = (podman inspect $node --format '{{.State.CgroupPath}}' 2>$null | Out-String).Trim()
                        $img = (podman inspect $node --format '{{.ImageName}}' 2>$null | Out-String).Trim()
                        if ($cg -and $img) {
                            $parent = $cg.Substring(0, $cg.LastIndexOf('/'))
                            "host cgroup path for ${node}: $cg"
                            podman run --rm --privileged --cgroupns=host --pull=never --entrypoint /bin/sh -e "PARENT=$parent" $img -c "echo $hostB64 | base64 -d | sh" 2>&1 | ForEach-Object { "  host: $_" }
                            $hostDone[$node] = $true
                        }
                    }
                    if (-not $dropDone[$node]) {
                        podman exec $node sh -c "mkdir -p /etc/systemd/system/kubelet.service.d && echo $dropB64 | base64 -d > /etc/systemd/system/kubelet.service.d/12-healix-podman.conf" 2>$null
                        if ($LASTEXITCODE -ne 0) { continue }
                        podman exec $node systemctl daemon-reload 2>$null
                        if ($LASTEXITCODE -eq 0) {
                            $dropDone[$node] = $true
                            "kubelet drop-in installed on $node"
                            if ($hostDone[$node]) { podman exec $node systemctl restart kubelet 2>$null; "kubelet restarted on $node" }
                        }
                    }
                }
            }
        }
    }
    try {
        Run kind create cluster --config $config --retain      # --retain keeps the node so its logs can be exported on failure
    } catch {
        Write-Host "Cluster creation failed. Exporting logs to .\kind-logs and cleaning up..." -ForegroundColor Yellow
        kind export logs "$PWD\kind-logs" --name healix
        kind delete cluster --name healix
        throw
    } finally {
        if ($fixJob) {
            Start-Sleep -Milliseconds 300
            Receive-Job $fixJob | ForEach-Object { Write-Host $_ -ForegroundColor DarkGray }
            Stop-Job $fixJob -ErrorAction SilentlyContinue
            Remove-Job $fixJob -Force -ErrorAction SilentlyContinue
        }
    }
}
Run kubectl config use-context kind-healix
Run kubectl apply -f deploy/demo/workloads.yaml

if ($LoadImage) {
    # Tag as docker.io/library/... so the cluster resolves 'healix:0.1.0' (Podman would otherwise store it as localhost/healix).
    $image = "docker.io/library/healix:0.1.0"
    if ($Engine -eq "podman") {
        Run podman build --format docker -t $image .        # --format docker keeps the Dockerfile HEALTHCHECK
        $tar = Join-Path $env:TEMP "healix-0.1.0.tar"
        Run podman save -o $tar $image
        Run kind load image-archive $tar --name healix       # 'kind load docker-image' does not work with Podman
        Remove-Item $tar -ErrorAction SilentlyContinue
    } else {
        Run docker build -t $image .
        Run kind load docker-image $image --name healix
    }
    Write-Host "Image loaded. To run HEALIX in the cluster, follow 'Run HEALIX in the cluster' in HEALIX.md." -ForegroundColor Cyan
}

Write-Host ""
Write-Host "Cluster ready. Give the demo workloads ~1 minute to start failing, then run HEALIX on your machine:" -ForegroundColor Green
Write-Host @'
  $tok = -join ((48..57)+(97..122) | Get-Random -Count 24 | % {[char]$_})
  $env:HEALIX_BACKEND = "kubernetes"; $env:HEALIX_REMEDIATION_NAMESPACES = "healix-demo"
  $env:HEALIX_UNHEALTHY_GRACE_S = "30"; $env:HEALIX_API_TOKENS = "alice=${tok}:approver"
  python -m healix check ; python -m healix serve      # dashboard: http://127.0.0.1:8000/dashboard  (token: $tok)
'@
