param(
    [string]$CrmRoot = (Join-Path $PSScriptRoot '..\shinecoreX_Products\shinecoreX_CRM')
)

$ErrorActionPreference = 'Stop'
$resolvedCrmRoot = (Resolve-Path -LiteralPath $CrmRoot).Path
$crmBackend = Join-Path $resolvedCrmRoot 'backend'
$crmFrontendPackage = Join-Path $resolvedCrmRoot 'package.json'
$crmBackendPackage = Join-Path $crmBackend 'package.json'
$aiFrontend = Join-Path $PSScriptRoot 'frontend'
$crmBackendEnv = Join-Path $crmBackend '.env'
$crmFrontendEnvExample = Join-Path $resolvedCrmRoot '.env.example'

foreach ($requiredPath in @($crmFrontendPackage, $crmBackendPackage, $aiFrontend, $crmFrontendEnvExample)) {
    if (-not (Test-Path -LiteralPath $requiredPath)) {
        throw "Required project path was not found: $requiredPath"
    }
}

$requiredEnvFiles = @(
    (Join-Path $PSScriptRoot '.env'),
    (Join-Path $crmBackend '.env'),
    (Join-Path $PSScriptRoot 'frontend\.env.development.local')
)
foreach ($envFile in $requiredEnvFiles) {
    if (-not (Test-Path -LiteralPath $envFile)) {
        throw "Backend environment file is missing: $envFile"
    }
}

foreach ($port in @(4000, 5173, 5174, 8000)) {
    if (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) {
        throw "Port $port is already in use. Stop that specific service before using this launcher."
    }
}

function Start-DevWindow {
    param(
        [string]$Title,
        [string]$WorkingDirectory,
        [string]$Command
    )

    $safeDirectory = $WorkingDirectory.Replace("'", "''")
    $windowCommand = "`$Host.UI.RawUI.WindowTitle = '$Title'; Set-Location -LiteralPath '$safeDirectory'; $Command"
    $encodedCommand = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($windowCommand))
    Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoExit', '-EncodedCommand', $encodedCommand)
}

Start-DevWindow 'ShinecoreX CRM API :4000' $crmBackend 'npm run dev'
Start-DevWindow 'ShinecoreX CRM UI :5173' $resolvedCrmRoot 'npm run dev -- --port 5173 --strictPort'
Start-DevWindow 'Real Estate AI API :8000' $PSScriptRoot 'py -m uvicorn backend.app.main:app --reload --port 8000'
Start-DevWindow 'Real Estate AI UI :5174' $aiFrontend 'npm run dev -- --port 5174 --strictPort'

Write-Output 'Started the latest ShinecoreX CRM API/UI and Real Estate AI API/UI in separate PowerShell windows.'
