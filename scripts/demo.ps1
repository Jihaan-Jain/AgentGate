# AgentGate demo for Windows PowerShell 5.1: build, start, wait for health, send one request.
# Usage (from the repo root):  powershell -ExecutionPolicy Bypass -File scripts\demo.ps1
$ErrorActionPreference = "Stop"
$port = if ($env:AGENTGATE_PORT) { $env:AGENTGATE_PORT } else { "8080" }
$base = "http://127.0.0.1:$port"

docker compose up -d --build
if ($LASTEXITCODE -ne 0) { throw "docker compose up failed" }

Write-Host "Waiting for $base/healthz ..."
$healthy = $false
for ($i = 0; $i -lt 60; $i++) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri "$base/healthz" -TimeoutSec 2
        if ($r.StatusCode -eq 200) { $healthy = $true; break }
    } catch { Start-Sleep -Seconds 2 }
}
if (-not $healthy) {
    docker compose logs --tail 50 gateway
    throw "gateway did not become healthy"
}

$body = @{
    model    = "agentgate/auto"
    messages = @(@{ role = "user"; content = "Email jane.doe@example.com about refactor plans" })
} | ConvertTo-Json -Depth 5
$headers = @{ Authorization = "Bearer ag-demo-key-change-me"; "X-AgentGate-Run" = "demo-from-script" }
$reply = Invoke-RestMethod -Method Post -Uri "$base/v1/chat/completions" -Headers $headers `
    -ContentType "application/json" -Body $body
Write-Host ("Reply: " + $reply.choices[0].message.content)

Write-Host ""
Write-Host "Open $base/ui and enter the admin key: ag-admin-demo-change-me"
Write-Host "Demo keys are public. Replace them before exposing AgentGate (docs/DEPLOYING_AT_A_CUSTOMER.md)."
Write-Host "Stop with: docker compose down"
