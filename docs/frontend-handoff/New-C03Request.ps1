param(
    [string]$ApiBase = 'http://127.0.0.1:8000',
    [string]$Renter = 'c03-ui-test'
)

$ErrorActionPreference = 'Stop'
$headers = @{
    'X-ZRent-User-Id' = $Renter
    'Idempotency-Key' = 'c03-handoff-' + [guid]::NewGuid().ToString('N')
}
$payload = @{action = 'income_precheck'; target = @{roomId = 'C03'}} | ConvertTo-Json -Depth 4 -Compress
$uri = $ApiBase.TrimEnd('/') + '/api/requests'
$draft = Invoke-RestMethod -Uri $uri -Method Post -Headers $headers -ContentType 'application/json' -Body $payload -TimeoutSec 8
[pscustomobject]@{
    renter = $Renter
    requestId = $draft.requestId
    version = $draft.version
    cardRef = $draft.cardRef
    businessStatus = $draft.businessStatus
}
