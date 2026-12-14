[CmdletBinding()]
param(
    [ValidateRange(1, 65535)][int]$Port = 8765,
    [switch]$NoBrowser,
    [switch]$SkipBuild
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$venvDir = Join-Path $PSScriptRoot '.venv'
$venvPython = Join-Path $venvDir 'Scripts\python.exe'
$frontend = Join-Path $PSScriptRoot 'frontend'
$dist = Join-Path $frontend 'dist'
$entry = Join-Path $dist 'index.html'
$legacyDbPath = Join-Path $PSScriptRoot 'workspace_data\workbench.db'
$dbPath = if (-not [string]::IsNullOrWhiteSpace($env:WORKBENCH_DATA_DIR)) {
    Join-Path $env:WORKBENCH_DATA_DIR.Trim() 'workbench.db'
} elseif (Test-Path -LiteralPath $legacyDbPath -PathType Leaf) {
    $legacyDbPath
} else {
    $localAppData = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { Join-Path $env:USERPROFILE 'AppData\Local' }
    Join-Path $localAppData 'CourseHub\workbench.db'
}
$url = "http://127.0.0.1:$Port"

# 探测本机 Python 3.11+ 并确保仓内独立 .venv 与依赖清单同步就绪。
function Sync-VenvEnvironment {
    $reqFile = Join-Path $PSScriptRoot 'backend\requirements.txt'
    $pyprojectFile = Join-Path $PSScriptRoot 'pyproject.toml'
    $stampFile = Join-Path $venvDir '.coursehub-deps.sha256'
    $createdNow = $false

    if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
        $bootstrapCmd = $null
        if (Get-Command 'py' -ErrorAction SilentlyContinue) {
            try {
                & py -3 -c "import sys; assert sys.version_info >= (3, 11)" *>$null
                if ($LASTEXITCODE -eq 0) { $bootstrapCmd = @('py', '-3') }
            } catch { }
        }
        if ($null -eq $bootstrapCmd -and (Get-Command 'python' -ErrorAction SilentlyContinue)) {
            try {
                & python -c "import sys; assert sys.version_info >= (3, 11)" *>$null
                if ($LASTEXITCODE -eq 0) { $bootstrapCmd = @('python') }
            } catch { }
        }
        if ($null -eq $bootstrapCmd) {
            throw '未检测到 Python 3.11+，请先前往 python.org 安装 Python 3.11 或更高版本后重试。'
        }

        Write-Host '[CourseHub] 首次运行：正在创建独立虚拟环境 .venv 并安装依赖（不修改系统全局 Python）...'
        if ($bootstrapCmd.Count -eq 2) {
            & $bootstrapCmd[0] $bootstrapCmd[1] -m venv $venvDir | Out-Host
        } else {
            & $bootstrapCmd[0] -m venv $venvDir | Out-Host
        }
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
            throw '创建 .venv 失败，请检查本机 Python venv 模块。'
        }
        $createdNow = $true
    }

    $reqHash = (Get-FileHash -LiteralPath $reqFile -Algorithm SHA256).Hash
    $pyHash = (Get-FileHash -LiteralPath $pyprojectFile -Algorithm SHA256).Hash
    $expectedStamp = "$reqHash`:$pyHash"
    $currentStamp = if (Test-Path -LiteralPath $stampFile -PathType Leaf) {
        (Get-Content -LiteralPath $stampFile -Raw).Trim()
    } else { '' }

    if ($createdNow -or $currentStamp -ne $expectedStamp) {
        if (-not $createdNow) {
            Write-Host '[CourseHub] 检测到依赖清单更新，正在增量同步独立虚拟环境 .venv...'
        } else {
            & $venvPython -X utf8 -m pip install --upgrade pip | Out-Host
        }
        & $venvPython -X utf8 -m pip install -r $reqFile | Out-Host
        if ($LASTEXITCODE -ne 0) { throw '安装 backend/requirements.txt 依赖失败。' }
        & $venvPython -X utf8 -m pip install --no-deps --no-build-isolation -e $PSScriptRoot | Out-Host
        if ($LASTEXITCODE -ne 0) { throw '注册 coursehub CLI 与 doc_composer 包失败。' }
        Set-Content -LiteralPath $stampFile -Value $expectedStamp -Encoding UTF8
    }
}

# 核对入口实际引用的资源，避免把只有 index.html 的目录当成可运行构建。
function Test-FrontendBuild {
    if (-not (Test-Path -LiteralPath $entry -PathType Leaf)) { return $false }
    $html = [IO.File]::ReadAllText($entry)
    $assets = [regex]::Matches($html, '(?:src|href)="/(assets/[^"]+)"')
    if ($assets.Count -eq 0) { return $false }
    foreach ($asset in $assets) {
        $file = Join-Path $dist $asset.Groups[1].Value
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { return $false }
    }
    return $true
}

# 只在尚无构建、资源缺失或前端输入更新时运行 Vite。
function Build-Frontend {
    $ready = Test-FrontendBuild
    if ($SkipBuild) {
        if (-not $ready) { throw '前端构建缺失或不完整，请去掉 -SkipBuild 重新启动。' }
        return
    }
    if ($ready) {
        $builtAt = (Get-Item -LiteralPath $entry).LastWriteTimeUtc
        $inputs = @(Get-ChildItem -LiteralPath (Join-Path $frontend 'src') -Recurse -File)
        $inputs += Get-Item -LiteralPath ('index.html', 'vite.config.ts', 'tsconfig.json', 'package.json', 'package-lock.json' |
            ForEach-Object { Join-Path $frontend $_ })
        if (-not ($inputs | Where-Object { $_.LastWriteTimeUtc -gt $builtAt } | Select-Object -First 1)) { return }
    }
    if (-not (Get-Command 'npm.cmd' -ErrorAction SilentlyContinue)) {
        if ($ready) {
            Write-Warning '未检测到 Node.js / npm，将直接复用现有 frontend/dist 构建产物。'
            return
        }
        throw '前端构建缺失且未检测到 Node.js，请安装 Node.js 18+ 或获取预构建版本。'
    }
    Push-Location -LiteralPath $frontend
    try {
        if (-not (Test-Path -LiteralPath 'node_modules/.bin/vite.cmd' -PathType Leaf)) {
            & npm.cmd ci | Out-Host
            if ($LASTEXITCODE -ne 0) { throw '前端依赖安装失败。' }
        }
        & npm.cmd run build | Out-Host
        if ($LASTEXITCODE -ne 0 -or -not (Test-FrontendBuild)) { throw '前端构建失败。' }
    } finally { Pop-Location }
}

Push-Location -LiteralPath $PSScriptRoot
$browserProbe = $null
try {
    Sync-VenvEnvironment
    Build-Frontend

    # 只读探测空库状态，温和提示体验 10 秒 Demo 示范课（已有真实课程时绝不打扰）。
    $isEmptyDb = $true
    if (Test-Path -LiteralPath $dbPath -PathType Leaf) {
        try {
            $cnt = (& $venvPython -X utf8 -c "import sqlite3, sys; from pathlib import Path; c=sqlite3.connect(Path(sys.argv[1]).resolve().as_uri()+'?mode=ro', uri=True); print(c.execute('SELECT COUNT(*) FROM courses').fetchone()[0]); c.close()" $dbPath 2>$null | Out-String).Trim()
            $parsedCount = 0
            if ($LASTEXITCODE -eq 0 -and [int]::TryParse($cnt, [ref]$parsedCount) -and $parsedCount -gt 0) {
                $isEmptyDb = $false
            }
        } catch { }
    }

    Write-Host "CourseHub 考前指挥舱已启动：$url"
    if ($isEmptyDb) {
        Write-Host '[提示] 检测到当前为空库：打开网页后点击「10 秒体验示范课」即可零配置体验全部功能。'
    }

    if (-not $NoBrowser) {
        $browserProbe = [PowerShell]::Create()
        [void]$browserProbe.AddScript({
            param($baseUrl, $terminal)
            $limitMs = 30000
            $timer = [Diagnostics.Stopwatch]::StartNew()
            while ($timer.ElapsedMilliseconds -lt $limitMs) {
                $remainingSeconds = [Math]::Floor(($limitMs - $timer.ElapsedMilliseconds) / 1000)
                if ($remainingSeconds -ge 1) {
                    $health = $null
                    try {
                        $health = Invoke-RestMethod -Uri "$baseUrl/api/health" -TimeoutSec ([Math]::Min(2, $remainingSeconds)) -ErrorAction Stop
                    } catch { }
                    if ($health.status -eq 'ok') {
                        try { Start-Process $baseUrl -ErrorAction Stop }
                        catch { $terminal.WriteWarningLine("服务已就绪，请在浏览器打开 $baseUrl") }
                        return
                    }
                }
                $pauseMs = [Math]::Min(500, $limitMs - $timer.ElapsedMilliseconds)
                if ($pauseMs -gt 0) { Start-Sleep -Milliseconds $pauseMs }
            }
            $terminal.WriteWarningLine('服务未能在 30 秒内响应 /api/health，请查看上方 Uvicorn 报错。')
        }).AddArgument($url).AddArgument($Host.UI)
        [void]$browserProbe.BeginInvoke()
    }
    & $venvPython -X utf8 -m uvicorn backend.app.main:app --host 127.0.0.1 --port $Port
    $serverExitCode = $LASTEXITCODE
} finally {
    if ($null -ne $browserProbe) { $browserProbe.Stop(); $browserProbe.Dispose() }
    Pop-Location
}
exit $serverExitCode
