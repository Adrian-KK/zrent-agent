# Reproducible setup for pinned OpenCode 2.4.1 (59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9) + ZRent S1 overlay
$ErrorActionPreference = "Stop"
$VendorDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Target = Join-Path $VendorDir "opencode"
$Overlay = Join-Path $VendorDir "opencode-overlay"
$Commit = "59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9"

if (-not (Test-Path $Target)) {
  git init $Target
  git -C $Target remote add origin https://github.com/anomalyco/opencode.git
  git -C $Target fetch --depth 1 origin $Commit
  git -C $Target checkout FETCH_HEAD
}

git -C $Target apply --check (Join-Path $Overlay "internal.patch") 2>$null
if ($LASTEXITCODE -eq 0) {
  git -C $Target apply (Join-Path $Overlay "internal.patch")
}

New-Item -ItemType Directory -Force (Join-Path $Target "packages\core\src\zrent") | Out-Null
Copy-Item -Force (Join-Path $Overlay "packages\core\src\zrent\plugin.ts") (Join-Path $Target "packages\core\src\zrent\plugin.ts")
Copy-Item -Force (Join-Path $Overlay "packages\core\test\zrent-mode.test.ts") (Join-Path $Target "packages\core\test\zrent-mode.test.ts")

Push-Location $Target
bun install
Set-Location (Join-Path $Target "packages\core")
bun test test/zrent-mode.test.ts
Pop-Location
