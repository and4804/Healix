# Shared helpers: pick the container engine (Docker or Podman) and run native commands safely.
# Dot-source this file:  . "$PSScriptRoot\_engine.ps1"

function Test-Tool([string]$Name) { [bool](Get-Command $Name -ErrorAction SilentlyContinue) }

function Run {
    # Run a native command and stop on a non-zero exit code. Usage: Run kind create cluster --name healix
    & $args[0] $args[1..($args.Length - 1)]
    if ($LASTEXITCODE -ne 0) { throw "'$($args -join ' ')' failed with exit code $LASTEXITCODE" }
}

function Resolve-Engine([string]$Requested) {
    if ($Requested -ne "auto") { return $Requested }
    if (Test-Tool "docker") {
        docker info 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { return "docker" }
    }
    if (Test-Tool "podman") { return "podman" }
    throw "No container engine found. Install Podman Desktop (or Docker Desktop) and make sure it is running."
}

function Initialize-Engine([string]$Engine) {
    # Configures this PowerShell session so that `kind` uses the chosen engine.
    if (-not (Test-Tool $Engine)) { throw "'$Engine' is not on PATH." }
    if ($Engine -eq "podman") {
        $env:KIND_EXPERIMENTAL_PROVIDER = "podman"
        $rootless = podman info --format "{{.Host.Security.Rootless}}" 2>$null
        if ($LASTEXITCODE -ne 0) {
            throw ("Cannot reach Podman. Check what exists with:  podman machine list`n" +
                   "  No machine yet ('VM does not exist')?  podman machine init --rootful --cpus 4 --memory 4096 ; podman machine start`n" +
                   "  Machine exists but stopped?            podman machine start`n" +
                   "  Machine made in Podman Desktop with another name (e.g. podman-machine-default-2)?`n" +
                   "      podman system connection list`n" +
                   "      podman system connection default podman-machine-default-2-root   (use the exact -root name shown)`n" +
                   "(Needs WSL2: run 'wsl --install' in an admin PowerShell and reboot if 'podman machine init' complains about WSL.)")
        }
        if ("$rootless".Trim() -eq "true") {
            throw ("The Podman machine is rootless. Kind needs a rootful machine. Run:`n" +
                   "  podman machine stop`n  podman machine set --rootful`n  podman machine start`n" +
                   "(Podman Desktop: Settings > Resources > your machine > enable rootful, if shown.)")
        }
    } else {
        Remove-Item Env:KIND_EXPERIMENTAL_PROVIDER -ErrorAction SilentlyContinue
        docker info 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "Docker is not running." }
    }
}
