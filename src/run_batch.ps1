param(
  [Parameter(Mandatory=$true)][string]$BatchId,
  [ValidateSet("balanced","pro")][string]$RouteMode = "balanced",
  [ValidateSet("0","1")][string]$FullTrace = "1",
  [int]$Concurrency = 2,
  [string]$EnvFile = "C:\prc\VNPT\kit\.env.team",
  [string]$Tasks = "",
  [string]$JobsDir = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = "C:\prc\VNPT"
$KitDir = Join-Path $RepoRoot "kit"
$LogDir = Join-Path $KitDir "jobs_logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

if ($JobsDir -eq "") {
  $JobsDir = if ($Tasks -ne "") { Join-Path $KitDir "jobs_ref" } else { Join-Path $KitDir "jobs" }
}
$TargetJob = Join-Path $JobsDir $BatchId
if (Test-Path $TargetJob) {
  throw "Job dir already exists: $TargetJob (remove it or pick a new BatchId)."
}
if (-not (Test-Path $EnvFile)) {
  throw "EnvFile not found: $EnvFile"
}

# Sync BOTH host process env (read by VNPTBuilderAgent) AND container --ae flags.
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONPATH = $KitDir
$env:VNPT_ROUTE_MODE = $RouteMode
$env:VNPT_SWIFT_THINKING = "1"
$env:VNPT_FULL_TRACE = $FullTrace
$env:VNPT_WHEELHOUSE_DIR = Join-Path $KitDir ".wheelcache\py312-linux"

docker network prune -f | Out-Null

$LogFile = Join-Path $LogDir "$BatchId.log"
$Head = git -C $RepoRoot rev-parse --short HEAD
$ModeLabel = if ($Tasks -ne "") { "harbor-smoke" } else { "track2-batch" }
$Header = "=== $BatchId ($ModeLabel) starting $(Get-Date -Format o) | HEAD=$Head | ROUTE=$env:VNPT_ROUTE_MODE | FULL_TRACE=$env:VNPT_FULL_TRACE | N=$Concurrency | TASKS=$Tasks ==="
Write-Output $Header | Tee-Object -FilePath $LogFile -Append

Set-Location $KitDir
if ($Tasks -ne "") {
  # Parse .env file into process env for harbor (keys never printed)
  foreach ($ln in Get-Content $EnvFile) {
    if ($ln -match "^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$") {
      $k = $Matches[1]; $v = $Matches[2].Trim("'`"")
      [Environment]::SetEnvironmentVariable($k, $v, "Process")
    }
  }
  if ($env:VNPTAI_API_KEY -and -not $env:OPENAI_API_KEY) {
    [Environment]::SetEnvironmentVariable("OPENAI_API_KEY", $env:VNPTAI_API_KEY, "Process")
  }
  if ($env:VNPTAI_BASE_URL -and -not $env:OPENAI_BASE_URL) {
    [Environment]::SetEnvironmentVariable("OPENAI_BASE_URL", $env:VNPTAI_BASE_URL, "Process")
  }
  $ArgsList = @(
    "run",
    "-p", (Join-Path $KitDir "tasks\public"),
    "--job-name", $BatchId,
    "-o", $JobsDir,
    "--agent", "vnpt_agent.agent:VNPTBuilderAgent",
    "-m", "openai/vnptai-hackathon-2026/v-swift",
    "--base-url", $env:VNPTAI_BASE_URL,
    "--api-key-name", "VNPTAI_API_KEY",
    "-n", "$Concurrency",
    "--env-file", $EnvFile,
    "--ae", "VNPT_ROUTE_MODE=$RouteMode",
    "--ae", "VNPT_SWIFT_THINKING=1",
    "--ae", "VNPT_FULL_TRACE=$FullTrace",
    "--disable-verification"
  )
  foreach ($t in ($Tasks -split ",")) {
    $tt = $t.Trim()
    if ($tt -ne "") { $ArgsList += @("-i", $tt) }
  }
  $ErrorActionPreference = "Continue"
  & (Join-Path $KitDir ".venv\Scripts\harbor.exe") @ArgsList 2>&1 | Tee-Object -FilePath $LogFile -Append
  $ErrorActionPreference = "Stop"
} else {
  $ArgsList = @(
    "batch", "run",
    "--batch-id", $BatchId,
    "--agent-import-path", "vnpt_agent.agent:VNPTBuilderAgent",
    "-n", "$Concurrency",
    "--env-file", $EnvFile,
    "-o", $JobsDir,
    "--ae", "VNPT_ROUTE_MODE=$RouteMode",
    "--ae", "VNPT_SWIFT_THINKING=1",
    "--ae", "VNPT_FULL_TRACE=$FullTrace"
  )
  $ErrorActionPreference = "Continue"
  & (Join-Path $KitDir ".venv\Scripts\track2.exe") @ArgsList 2>&1 | Tee-Object -FilePath $LogFile -Append
  $ErrorActionPreference = "Stop"
}
Write-Output "=== $BatchId exited code=$LASTEXITCODE at $(Get-Date -Format o) ===" | Tee-Object -FilePath $LogFile -Append
