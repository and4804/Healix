<# Delete the 'healix' Kind cluster (Docker or Podman). Usage: .\scripts\kind-down.ps1 [-Engine podman] #>
param([ValidateSet("auto", "docker", "podman")][string]$Engine = "auto")
. "$PSScriptRoot\_engine.ps1"
if (-not (Test-Tool "kind")) { throw "'kind' is not on PATH." }
$Engine = Resolve-Engine $Engine
Initialize-Engine $Engine
Run kind delete cluster --name healix
