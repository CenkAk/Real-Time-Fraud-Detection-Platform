param(
    [int]$WarmupSeconds = 120,
    [int]$MeasureSeconds = 300,
    [int]$Repeats = 3,
    [Parameter(Mandatory = $true)][string]$ExpectedModel,
    [ValidateSet("both", "api", "stream")][string]$Workload = "both",
    [ValidateSet(10, 50, 100)][int]$Level
)

$ErrorActionPreference = "Stop"
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    $options = @("--expect-model", $ExpectedModel, "--workload", $Workload,
                 "--warmup", $WarmupSeconds, "--measure", $MeasureSeconds, "--repeats", $Repeats)
    if ($Level) { $options += @("--level", $Level) }
    python -m benchmarks.run @options
    if ($LASTEXITCODE -ne 0) { throw "Benchmark failed with exit code $LASTEXITCODE" }
}
finally {
    Pop-Location
}
