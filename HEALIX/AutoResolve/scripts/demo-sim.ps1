# One-command demo, no cluster needed. Run from the AutoResolve folder:  .\scripts\demo-sim.ps1
# Optional: put GROQ_API_KEY in .env and add  $env:HEALIX_LLM_IN_SIMULATION = "1"  below to show the LLM path.
$env:HEALIX_BACKEND = "mock"
$env:HEALIX_DEV_INSECURE = "1"          # anonymous admin, allowed ONLY for the simulator backend
$env:HEALIX_UNHEALTHY_GRACE_S = "0"     # open incidents immediately (default is 60 s)
$env:HEALIX_REMEDIATION_NAMESPACES = "shop,payments,search,ledger"
$env:HEALIX_RAG = "1"                   # local retrieval over data/kb (first run downloads a ~130 MB embedding model)
Write-Host "Open http://127.0.0.1:8000/dashboard  ->  Actions & scan  ->  pick a scenario  ->  Inject fault" -ForegroundColor Cyan
python -m healix serve
