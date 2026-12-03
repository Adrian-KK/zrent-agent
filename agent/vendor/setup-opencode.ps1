# Reproducible setup for pinned OpenCode 2.4.1 (59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9) + ZRent S1 overlay
$ErrorActionPreference = "Stop"
$VendorDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Target = Join-Path $VendorDir "opencode"
$Overlay = Join-Path $VendorDir "opencode-overlay"
$Commit = "59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9"

Get-Command git, bun -ErrorAction Stop | Out-Null

if (-not (Test-Path $Target)) {
  git init $Target
  if ($LASTEXITCODE -ne 0) { throw "Could not initialize the OpenCode checkout." }
  git -C $Target remote add origin https://github.com/anomalyco/opencode.git
  if ($LASTEXITCODE -ne 0) { throw "Could not configure the OpenCode remote." }
  git -C $Target fetch --depth 1 origin $Commit
  if ($LASTEXITCODE -ne 0) { throw "Could not fetch the pinned OpenCode revision." }
  git -C $Target checkout --detach FETCH_HEAD
  if ($LASTEXITCODE -ne 0) { throw "Could not check out the pinned OpenCode revision." }
}

$actual = git -C $Target rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $actual -ne $Commit) {
  throw "The existing OpenCode checkout does not match $Commit."
}

foreach ($name in @("internal.patch", "confirmation-stop.patch", "runtime-provider.patch", "facility-runtime.patch")) {
  $patch = Join-Path $Overlay $name
  git -C $Target apply --check $patch 2>$null
  if ($LASTEXITCODE -eq 0) {
    git -C $Target apply $patch
    if ($LASTEXITCODE -ne 0) { throw "Could not apply $name." }
  } else {
    git -C $Target apply --reverse --check $patch 2>$null
    if ($LASTEXITCODE -ne 0) { throw "OpenCode cannot apply $name to this checkout." }
  }
}

New-Item -ItemType Directory -Force (Join-Path $Target "packages\core\src\zrent") | Out-Null
Copy-Item -Force (Join-Path $Overlay "packages\core\src\zrent\plugin.ts") (Join-Path $Target "packages\core\src\zrent\plugin.ts")
Copy-Item -Force (Join-Path $Overlay "packages\core\test\zrent-mode.test.ts") (Join-Path $Target "packages\core\test\zrent-mode.test.ts")

Push-Location $Target
try {
  # The Windows runtime needs the CLI and core workspaces and their locked dependencies.
  bun install --frozen-lockfile --ignore-scripts --filter "@opencode/core" --filter "@opencode/cli"
  if ($LASTEXITCODE -ne 0) { throw "OpenCode dependency installation failed." }
  Set-Location (Join-Path $Target "packages\core")
  bun test test/zrent-mode.test.ts test/session-step.test.ts
  if ($LASTEXITCODE -ne 0) { throw "OpenCode runtime regression tests failed." }
} finally {
  Pop-Location
}
