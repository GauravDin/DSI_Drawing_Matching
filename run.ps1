[CmdletBinding()]
param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8760,
    [switch]$RunTests,
    [switch]$Verify
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

function Write-Step {
    param([string]$Message)
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Write-Ok {
    param([string]$Message)
    Write-Host "    [OK] $Message" -ForegroundColor Green
}

function Write-Warn {
    param([string]$Message)
    Write-Host "    [WARN] $Message" -ForegroundColor Yellow
}

function Refresh-SessionPath {
    $machinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    $combined = @($machinePath, $userPath) | Where-Object { $_ }
    if ($combined.Count -gt 0) {
        $env:PATH = ($combined -join ';')
    }
}

function Resolve-UvPath {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    $candidates = @(
        (Join-Path $env:USERPROFILE '.local\bin\uv.exe'),
        (Join-Path $env:USERPROFILE '.cargo\bin\uv.exe'),
        (Join-Path $env:LOCALAPPDATA 'uv\uv.exe')
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) {
            $dir = Split-Path -Parent $candidate
            if ($env:PATH -notlike "*$dir*") {
                $env:PATH = "$dir;$env:PATH"
            }
            return $candidate
        }
    }
    return $null
}

function Ensure-UvInstalled {
    Write-Step 'Checking uv installation'
    $uvExe = Resolve-UvPath
    if (-not $uvExe) {
        Write-Warn 'uv is not installed. Attempting automatic installation...'
        $installed = $false

        try {
            $installerScript = Invoke-RestMethod -Uri 'https://astral.sh/uv/install.ps1'
            Invoke-Expression $installerScript
            Refresh-SessionPath
            $uvExe = Resolve-UvPath
            if ($uvExe) { $installed = $true }
        } catch {
            Write-Warn "Official uv install script failed: $($_.Exception.Message)"
        }

        if (-not $installed) {
            $winget = Get-Command winget -ErrorAction SilentlyContinue
            if ($winget) {
                & $winget.Source install --id astral-sh.uv -e --accept-package-agreements --accept-source-agreements
                if ($LASTEXITCODE -eq 0) {
                    Refresh-SessionPath
                    $uvExe = Resolve-UvPath
                    if ($uvExe) { $installed = $true }
                }
            }
        }

        if (-not $installed) {
            $py = Get-Command python -ErrorAction SilentlyContinue
            if ($py) {
                & $py.Source -m pip install --user uv
                if ($LASTEXITCODE -eq 0) {
                    $uvExe = Resolve-UvPath
                    if ($uvExe) { $installed = $true }
                }
            }
        }

        if (-not $installed -or -not $uvExe) {
            throw 'Failed to install uv automatically. Install uv manually (https://docs.astral.sh/uv/) and re-run.'
        }
    }

    $uvVersion = & $uvExe --version
    if ($LASTEXITCODE -ne 0) {
        throw 'uv was found but failed to execute.'
    }
    Write-Ok "$uvVersion ($uvExe)"
    return $uvExe
}

function Ensure-FrontendReady {
    Write-Step 'Checking frontend readiness'
    $node = Get-Command node -ErrorAction SilentlyContinue
    $npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if (-not $node -or -not $npm) {
        Write-Warn 'Node.js / npm not found. Attempting installation via winget...'
        $winget = Get-Command winget -ErrorAction SilentlyContinue
        if ($winget) {
            & $winget.Source install --id OpenJS.NodeJS.LTS -e --accept-package-agreements --accept-source-agreements
            if ($LASTEXITCODE -eq 0) {
                Refresh-SessionPath
                $node = Get-Command node -ErrorAction SilentlyContinue
                $npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
            }
        }
        if (-not $node -or -not $npm) {
            throw 'Node.js 20.19+ or 22.12+ and npm are required for the frontend.'
        }
    }

    $nodeVersion = & $node.Source --version
    Write-Ok "Node.js $nodeVersion"

    $requiredPackages = @(
        'node_modules\react\package.json',
        'node_modules\react-dom\package.json',
        'node_modules\pdfjs-dist\package.json',
        'node_modules\lucide-react\package.json',
        'node_modules\vite\package.json',
        'node_modules\typescript\package.json'
    )
    $needsNpmInstall = $false
    foreach ($pkgPath in $requiredPackages) {
        if (-not (Test-Path -LiteralPath $pkgPath)) {
            $needsNpmInstall = $true
            break
        }
    }

    if ($needsNpmInstall) {
        Write-Warn 'Frontend dependencies missing. Installing npm packages...'
        if (Test-Path -LiteralPath 'package-lock.json') {
            & $npm.Source ci
        } else {
            & $npm.Source install
        }
        if ($LASTEXITCODE -ne 0) {
            throw 'npm install/ci failed.'
        }
        Write-Ok 'Frontend dependencies installed'
    } else {
        Write-Ok 'Frontend dependencies present'
    }

    $distIndex = Join-Path $PSScriptRoot 'dist\index.html'
    $needsBuild = -not (Test-Path -LiteralPath $distIndex)
    if (-not $needsBuild) {
        $distTime = (Get-Item -LiteralPath $distIndex).LastWriteTimeUtc
        $frontendSources = @()
        if (Test-Path -LiteralPath 'src') {
            $frontendSources += Get-ChildItem -LiteralPath 'src' -Recurse -File
        }
        foreach ($metaFile in @('index.html', 'package.json', 'package-lock.json', 'tsconfig.json', 'vite.config.ts')) {
            if (Test-Path -LiteralPath $metaFile) {
                $frontendSources += Get-Item -LiteralPath $metaFile
            }
        }
        foreach ($sourceFile in $frontendSources) {
            if ($sourceFile.LastWriteTimeUtc -gt $distTime) {
                $needsBuild = $true
                break
            }
        }
    }

    if ($needsBuild) {
        Write-Warn 'Frontend build missing or outdated. Running typecheck and Vite build...'
        & $npm.Source run build
        if ($LASTEXITCODE -ne 0) {
            throw 'Frontend build (npm run build) failed.'
        }
        Write-Ok 'Frontend built into dist/'
    } else {
        Write-Ok 'Frontend build (dist/index.html) is up to date'
    }
}

function Test-BackendImports {
    param(
        [string]$UvExe,
        [string]$VenvPython
    )

    $probeCode = @"
import importlib, sys
required = ['numpy', 'fastapi', 'httpx', 'cv2', 'pymupdf', 'multipart', 'uvicorn', 'api', 'recipe', 'pdf_evidence', 'vector_labels']
missing = []
for name in required:
    try:
        importlib.import_module(name)
    except Exception as exc:
        missing.append(f'{name}: {exc}')
if missing:
    print('\n'.join(missing), file=sys.stderr)
    sys.exit(1)
print('BACKEND_OK')
"@

    $prevErrorAction = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $UvExe run --no-project --python $VenvPython python -c $probeCode 2>$null
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevErrorAction
    }
    return ($code -eq 0 -and ($output -match 'BACKEND_OK'))
}

function Ensure-BackendReady {
    param([string]$UvExe)

    Write-Step 'Checking backend readiness with uv'
    $venvDir = Join-Path $PSScriptRoot '.venv'
    $venvPython = Join-Path $venvDir 'Scripts\python.exe'

    if (-not (Test-Path -LiteralPath $venvPython)) {
        Write-Warn '.venv not found. Creating Python >=3.11 virtual environment with uv...'
        & $UvExe venv $venvDir --python '>=3.11'
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {
            throw 'uv failed to create .venv.'
        }
        Write-Ok 'Created .venv via uv'
    } else {
        Write-Ok '.venv exists'
    }

    if (-not (Test-BackendImports -UvExe $UvExe -VenvPython $venvPython)) {
        Write-Warn 'Backend dependencies missing or incomplete. Installing from requirements.txt using uv...'
        & $UvExe pip install --python $venvPython -r (Join-Path $PSScriptRoot 'requirements.txt')
        if ($LASTEXITCODE -ne 0) {
            throw 'uv pip install -r requirements.txt failed.'
        }
        if (-not (Test-BackendImports -UvExe $UvExe -VenvPython $venvPython)) {
            throw 'Backend imports still failed after installing requirements.txt.'
        }
        Write-Ok 'Backend dependencies installed and verified via uv'
    } else {
        Write-Ok 'Backend dependencies and Python modules verified via uv'
    }

    $pyVersion = & $UvExe run --no-project --python $venvPython python --version
    Write-Ok "$pyVersion (via uv)"

    $tesseract = Get-Command tesseract -ErrorAction SilentlyContinue
    if ($tesseract) {
        Write-Ok "Tesseract OCR found ($($tesseract.Source))"
    } elseif ($env:TESSERACT_CMD -and (Test-Path -LiteralPath $env:TESSERACT_CMD)) {
        Write-Ok "Tesseract OCR found via TESSERACT_CMD ($env:TESSERACT_CMD)"
    } else {
        $standardTesseract = 'C:\Program Files\Tesseract-OCR\tesseract.exe'
        if (Test-Path -LiteralPath $standardTesseract) {
            Write-Ok "Tesseract OCR found ($standardTesseract)"
        } else {
            Write-Warn 'Tesseract OCR not found. App will still run, but OCR suggestions will be disabled.'
        }
    }

    return $venvPython
}

function Invoke-SmokeVerification {
    param(
        [string]$UvExe,
        [string]$VenvPython,
        [int]$RequestedPort
    )

    Write-Step "Starting application via uv for end-to-end verification (preferred port $RequestedPort)"
    $stdoutLog = Join-Path $env:TEMP ("harness-recipe-stdout-{0}.log" -f [guid]::NewGuid().ToString('N'))
    $stderrLog = Join-Path $env:TEMP ("harness-recipe-stderr-{0}.log" -f [guid]::NewGuid().ToString('N'))
    $tempStateDir = Join-Path $env:TEMP ("harness-recipe-state-{0}" -f [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tempStateDir -Force | Out-Null

    $prevRecipeState = $env:RECIPE_STATE
    $env:RECIPE_STATE = $tempStateDir

    $launcherScript = Join-Path $env:TEMP ("harness-recipe-launch-{0}.py" -f [guid]::NewGuid().ToString('N'))
    Set-Content -LiteralPath $launcherScript -Encoding UTF8 -Value @"
import os, runpy, sys
sys.path.insert(0, os.getcwd())
print(f"SERVER_PID={os.getpid()}", flush=True)
sys.argv = ["run_recipe.py", "--port", sys.argv[1]]
runpy.run_path("run_recipe.py", run_name="__main__")
"@

    $proc = Start-Process -FilePath $UvExe `
        -ArgumentList @('run', '--no-project', '--python', $VenvPython, 'python', $launcherScript, $RequestedPort) `
        -WorkingDirectory $PSScriptRoot `
        -RedirectStandardOutput $stdoutLog `
        -RedirectStandardError $stderrLog `
        -PassThru `
        -NoNewWindow

    $serverPid = $null
    try {
        $baseUrl = $null
        $deadline = (Get-Date).AddSeconds(30)
        while ((Get-Date) -lt $deadline) {
            if ($proc.HasExited) {
                $errText = if (Test-Path -LiteralPath $stderrLog) { Get-Content -LiteralPath $stderrLog -Raw } else { '' }
                $outText = if (Test-Path -LiteralPath $stdoutLog) { Get-Content -LiteralPath $stdoutLog -Raw } else { '' }
                throw "Server exited prematurely (code $($proc.ExitCode)).`nSTDOUT: $outText`nSTDERR: $errText"
            }
            if (Test-Path -LiteralPath $stdoutLog) {
                $content = Get-Content -LiteralPath $stdoutLog -Raw -ErrorAction SilentlyContinue
                if ($content -match 'SERVER_PID=(\d+)') {
                    $serverPid = [int]$Matches[1]
                }
                if ($content -match 'Open\s+(http://127\.0\.0\.1:\d+)') {
                    $baseUrl = $Matches[1]
                    break
                }
            }
            Start-Sleep -Milliseconds 250
        }

        if (-not $baseUrl) {
            throw 'Timed out waiting for run_recipe.py to report its listening URL.'
        }
        Write-Ok "Server listening at $baseUrl"

        $prevProgress = $ProgressPreference
        $ProgressPreference = 'SilentlyContinue'
        try {
            $health = Invoke-RestMethod -Uri "$baseUrl/api/health" -Method Get -TimeoutSec 5
            if ($health.service -ne 'Harness Recipe') {
                throw "Unexpected /api/health response: $($health | ConvertTo-Json -Compress)"
            }
            Write-Ok "Backend /api/health responded (service=$($health.service))"

            $frontendResp = Invoke-WebRequest -Uri "$baseUrl/" -Method Get -UseBasicParsing -TimeoutSec 5
            if ($frontendResp.StatusCode -ne 200 -or $frontendResp.Content -notmatch '<div id="root">') {
                throw 'Frontend root page did not return expected HTML.'
            }
            Write-Ok "Frontend / returned HTTP $($frontendResp.StatusCode)"

            if ($frontendResp.Content -match 'src="(/assets/[^"]+)"') {
                $assetPath = $Matches[1]
                $assetResp = Invoke-WebRequest -Uri "$baseUrl$assetPath" -Method Get -UseBasicParsing -TimeoutSec 5
                if ($assetResp.StatusCode -ne 200) {
                    throw "Frontend asset $assetPath returned HTTP $($assetResp.StatusCode)"
                }
                Write-Ok "Frontend asset $assetPath returned HTTP $($assetResp.StatusCode)"
            }

            $probeFile = Join-Path $env:TEMP ("harness-recipe-e2e-{0}.py" -f [guid]::NewGuid().ToString('N'))
            $e2eProbe = @"
import sys, time, httpx, pymupdf
base_url = sys.argv[1]
dsi = b'''! Harness name information
CUSTOMER:::::PART42:03:
% Harness branch configuration
J 10_M::x0y0z0:P 42 F::x120y0z0:555::
% Harness main node components
J 10_M::::CONNECTOR:
P 42 F::::CONNECTOR:
'''
with pymupdf.open() as doc:
    page = doc.new_page(width=240, height=180)
    page.insert_text((15, 24), 'PART42/03')
    page.insert_text((15, 40), 'ALL DIMENSIONS IN MM', fontsize=7)
    for name, x in (('J 10_M', 30), ('P 42 F', 150)):
        page.insert_text((x - 10, 72), name, fontsize=7)
        page.draw_line((x, 76), (x, 100))
        page.draw_rect((x - 4, 96, x + 4, 104))
        page.draw_line((x, 100), (x, 125))
    page.draw_line((30, 100), (150, 100))
    page.draw_line((30, 125), (150, 125))
    page.insert_text((81, 123), '120 mm', fontsize=8)
    pdf_bytes = doc.tobytes()

with httpx.Client(base_url=base_url, timeout=15.0) as client:
    r = client.post('/api/recipes', files={'dsi': ('harness.dsi', dsi), 'drawing': ('drawing.pdf', pdf_bytes)})
    assert r.status_code == 202, r.text
    data = r.json()
    deadline = time.monotonic() + 30
    while data['state'] == 'processing' and time.monotonic() < deadline:
        time.sleep(0.1)
        data = client.get(f"/api/recipes/{data['id']}").json()
    assert data['state'] == 'ready', data
    assert data['pairs'][0]['length'] == '120', data['pairs']
print(f"E2E_OK connectors={len(data['connectors'])} length={data['pairs'][0]['length']}")
"@
            Set-Content -LiteralPath $probeFile -Value $e2eProbe -Encoding UTF8
            try {
                $e2eOut = & $UvExe run --no-project --python $VenvPython python $probeFile $baseUrl
                if ($LASTEXITCODE -ne 0) {
                    throw "End-to-end API recipe upload probe failed."
                }
            } finally {
                Remove-Item -LiteralPath $probeFile -Force -ErrorAction SilentlyContinue
            }
            Write-Ok "End-to-end recipe upload & length calculation verified ($e2eOut)"
        } finally {
            $ProgressPreference = $prevProgress
        }
    } finally {
        if ($null -ne $prevRecipeState) {
            $env:RECIPE_STATE = $prevRecipeState
        } else {
            Remove-Item Env:RECIPE_STATE -ErrorAction SilentlyContinue
        }
        if ($serverPid) {
            Stop-Process -Id $serverPid -Force -ErrorAction SilentlyContinue
        }
        if ($proc -and -not $proc.HasExited) {
            Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
            $proc.WaitForExit(5000) | Out-Null
        }
        Remove-Item -LiteralPath $launcherScript, $stdoutLog, $stderrLog -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $tempStateDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

$uvExe = Ensure-UvInstalled
Ensure-FrontendReady
$venvPython = Ensure-BackendReady -UvExe $uvExe

if ($RunTests) {
    Write-Step 'Running backend unit tests via uv'
    & $UvExe run --no-project --python $venvPython python -m unittest -v
    if ($LASTEXITCODE -ne 0) {
        throw 'Unit tests failed.'
    }
    Write-Ok 'Unit tests passed'
}

if ($Verify) {
    Invoke-SmokeVerification -UvExe $uvExe -VenvPython $venvPython -RequestedPort $Port
    Write-Step 'All end-to-end checks passed'
    exit 0
}

Write-Step "Starting Harness Recipe via uv (preferred port $Port)"
& $uvExe run --no-project --python $venvPython run_recipe.py --port $Port
exit $LASTEXITCODE
