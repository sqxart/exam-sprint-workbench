[CmdletBinding()]
param([switch]$SkipFrontendBuild, [switch]$SkipPytest, [switch]$RequireClean)

$ErrorActionPreference = 'Stop'
$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $project '.venv/Scripts/python.exe'
$frontend = Join-Path $project 'frontend'
$build = Join-Path $project 'build'
$dist = Join-Path $project 'dist'
$work = Join-Path $build 'coursehub'
$bundle = Join-Path $dist 'CourseHub'

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program exited with code $LASTEXITCODE" }
}

function Assert-File([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { throw "Missing required file: $Path" }
}

function Remove-OldBuildDirectory([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $resolved = (Resolve-Path -LiteralPath $Path).ProviderPath
    $parent = Split-Path -Parent $resolved
    if ($resolved -ne $Path -or $parent -notin @($build, $dist) -or
        ((Get-Item -LiteralPath $resolved -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Refusing to clean unexpected path: $resolved"
    }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}

function Assert-PackageContents {
    # Check the collected files before creating the distributable archive.
    foreach ($asset in @('CourseHub.exe', 'LICENSE', 'OFL.txt', 'THIRD_PARTY_NOTICES.md', 'SOURCE.md', 'start_coursehub.bat',
        '_internal/frontend/dist/index.html', '_internal/skills/course-hub/SKILL.md',
        '_internal/licenses/PYTHON_COMPONENTS.md', '_internal/licenses/Python/LICENSE.txt',
        '_internal/licenses/frontend/katex/OFL.txt', '_internal/contracts/contracts.lock.json')) {
        Assert-File (Join-Path $bundle $asset)
    }
    foreach ($schema in @('course-inbox-manifest', 'assignment-packet', 'cli-envelope', 'prompt-envelope')) {
        Assert-File (Join-Path $bundle "_internal/contracts/schemas/$schema.schema.json")
    }
    $requiredAssets = @(
        @{ Directory = '_internal/frontend/dist/assets'; Pattern = 'KaTeX*.woff2' }
        @{ Directory = '_internal/rapidocr_onnxruntime'; Pattern = '*.onnx' }
        @{ Directory = '_internal/rapidocr_onnxruntime'; Pattern = '*.yaml' }
        @{ Directory = '_internal/magika/models'; Pattern = '*.onnx' }
        @{ Directory = '_internal/magika/models'; Pattern = '*.json' }
    )
    foreach ($asset in $requiredAssets) {
        $directory = Join-Path $bundle $asset.Directory
        if (-not (Test-Path -LiteralPath $directory -PathType Container) -or
            -not (Get-ChildItem -LiteralPath $directory -Recurse -File -Filter $asset.Pattern | Select-Object -First 1)) {
            throw "Missing bundled $($asset.Pattern) in $directory"
        }
    }
    $unexpected = Get-ChildItem -LiteralPath $bundle -Recurse -Force | Where-Object {
        ($_.PSIsContainer -and $_.Name -in @('workspace_data', 'evidence', 'fixtures')) -or
        (-not $_.PSIsContainer -and $_.Name -match '(^settings\.json$|\.(db|sqlite3?)(-(wal|shm|journal))?$|^(7z|7za|7zz|soffice|libreoffice|typst|pandoc|bili|mineru)(\.(exe|com|bat|cmd|dll|ps1))?$)')
    } | Select-Object -First 1
    if ($unexpected) { throw "Unexpected bundled file or directory: $($unexpected.FullName)" }
}

if ($RequireClean -and (Invoke-Checked 'git' @('-C', $project, 'status', '--porcelain'))) {
    throw 'Release build requires a clean Git working tree.'
}
Assert-File $python
# Inspect wheel ownership as importing cv2 alone cannot distinguish overlapping installations.
$preflight = @'
from importlib.metadata import PackageNotFoundError, version
import sysconfig
from packaging.version import Version

def installed(name):
    try:
        return version(name)
    except PackageNotFoundError:
        return None

if sysconfig.get_platform() != 'win-amd64':
    raise SystemExit('CourseHub-windows-x64.zip requires an x64 Windows Python interpreter.')
if not installed('opencv-python-headless') or any(installed(name) for name in (
    'opencv-python', 'opencv-contrib-python', 'opencv-contrib-python-headless'
)):
    raise SystemExit('Keep only opencv-python-headless in .venv. See packaging/README.md.')
pyinstaller = installed('pyinstaller')
if not pyinstaller or not Version('6.10') <= Version(pyinstaller) < Version('7'):
    raise SystemExit('Install the desktop extra with PyInstaller >=6.10,<7. See packaging/README.md.')

import cv2, magika, PyInstaller, rapidocr_onnxruntime, webview
'@
$preflight | & $python -X utf8 -
if ($LASTEXITCODE -ne 0) { throw 'Build environment validation failed.' }

Push-Location -LiteralPath $project
$previousBytecode = $env:PYTHONDONTWRITEBYTECODE
$previousPyiCache = $env:PYINSTALLER_CONFIG_DIR
try {
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $build 'pyinstaller-cache'

    Push-Location -LiteralPath $frontend
    try {
        if (-not $SkipFrontendBuild) {
            if (-not (Test-Path -LiteralPath 'node_modules' -PathType Container)) {
                Invoke-Checked 'npm.cmd' @('ci')
            }
            Invoke-Checked 'npm.cmd' @('run', 'build')
        }
        Assert-File (Join-Path $frontend 'dist/index.html')
        Invoke-Checked 'npm.cmd' @('run', 'check:bundle')
    } finally { Pop-Location }

    if (-not $SkipPytest) {
        $testEnv = @{
            WORKBENCH_DATA_DIR = Join-Path $build 'package-tests/data'
            COURSEHUB_REPLAY_ROOT = Join-Path $build 'package-tests/replay'
            COURSEHUB_QUIZ_ROOT = Join-Path $build 'package-tests/quiz'
        }
        $previousTestEnv = @{}
        try {
            foreach ($name in $testEnv.Keys) {
                $previousTestEnv[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
                [Environment]::SetEnvironmentVariable($name, $testEnv[$name], 'Process')
            }
            Invoke-Checked $python @('-X', 'utf8', '-m', 'pytest',
                'backend/tests/test_desktop_shell_c1.py', 'backend/tests/test_b3_cli_and_packets.py',
                'backend/tests/test_b3_mcp_and_capabilities.py', '-v', "--basetemp=$(Join-Path $project '.pytest_cache\tmp')")
        } finally {
            foreach ($name in $previousTestEnv.Keys) {
                [Environment]::SetEnvironmentVariable($name, $previousTestEnv[$name], 'Process')
            }
        }
    }

    $gitCommit = (Invoke-Checked 'git' @('rev-parse', 'HEAD')).Trim()
    $gitBranch = (Invoke-Checked 'git' @('rev-parse', '--abbrev-ref', 'HEAD')).Trim()
    $gitTags = @(Invoke-Checked 'git' @('tag', '--points-at', 'HEAD'))
    $tagText = if ($gitTags.Count) { $gitTags -join ', ' } else { '(none)' }
    $sourceState = if (Invoke-Checked 'git' @('status', '--porcelain')) { 'modified' } else { 'clean' }
    if ($RequireClean -and $sourceState -ne 'clean') { throw 'Release build requires a clean Git working tree.' }
    $pyprojectText = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $project 'pyproject.toml')
    $versionMatch = [regex]::Match($pyprojectText, '(?m)^version\s*=\s*"([^"]+)"')
    if (-not $versionMatch.Success) { throw 'Failed to parse project version from pyproject.toml.' }
    $appVersion = $versionMatch.Groups[1].Value

    foreach ($directory in @($build, $dist)) {
        if ((Test-Path -LiteralPath $directory) -and
            ((Get-Item -LiteralPath $directory -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Build output directory must be local: $directory"
        }
    }
    Remove-OldBuildDirectory $work
    Remove-OldBuildDirectory $bundle
    # PyInstaller appends the spec name to --workpath and creates build/coursehub.
    Invoke-Checked $python @('-X', 'utf8', '-m', 'PyInstaller', '--noconfirm', '--clean',
        '--workpath', $build, '--distpath', $dist, 'packaging/coursehub.spec')

    $releaseFiles = @('LICENSE', 'OFL.txt', 'THIRD_PARTY_NOTICES.md', 'packaging/start_coursehub.bat')
    Copy-Item -LiteralPath $releaseFiles -Destination $bundle -Force
    $builtAt = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
    $sourceMd = @"
# CourseHub corresponding source

CourseHub is distributed under the GNU Affero General Public License v3.0 (AGPL-3.0-only). See [LICENSE](LICENSE), [third-party notices](THIRD_PARTY_NOTICES.md), and [_internal/licenses/PYTHON_COMPONENTS.md](_internal/licenses/PYTHON_COMPONENTS.md).

- Version $appVersion
- Source repository https://github.com/sqxart/exam-sprint-workbench
- Git commit $gitCommit
- Git branch $gitBranch
- Git tags at the commit $tagText
- Working tree at build time $sourceState
- Build time (UTC) $builtAt

Obtain the CourseHub source from https://github.com/sqxart/exam-sprint-workbench or the distributor of this ZIP, then run ``git checkout --detach $gitCommit`` in the source repository. For a modified build, also obtain the matching working-tree changes and any added source files from the distributor. The commit identifies the baseline for those changes.

Follow ``packaging/README.md`` in the matching source tree. Run ``powershell -NoProfile -ExecutionPolicy Bypass -File packaging/build_windows_exe.ps1`` to build the Windows x64 distribution. The third-party notices and component inventory identify the upstream sources and versions used in this build.
"@
    [IO.File]::WriteAllText((Join-Path $bundle 'SOURCE.md'), $sourceMd, [Text.UTF8Encoding]::new($false))
    Assert-PackageContents

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zipName = 'CourseHub-windows-x64.zip'
    $archive = Join-Path $dist $zipName
    $temporaryArchive = Join-Path $work $zipName
    [IO.Compression.ZipFile]::CreateFromDirectory($bundle, $temporaryArchive, 'Optimal', $true)
    Move-Item -LiteralPath $temporaryArchive -Destination $archive -Force
    $sha256 = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
    [IO.File]::WriteAllText("$archive.sha256", "$sha256  $zipName`n", [Text.UTF8Encoding]::new($false))
    Write-Output "ZIP $archive"
    Write-Output "Size $((Get-Item -LiteralPath $archive).Length) bytes"
    Write-Output "SHA-256 $sha256"
} finally {
    $env:PYTHONDONTWRITEBYTECODE = $previousBytecode
    $env:PYINSTALLER_CONFIG_DIR = $previousPyiCache
    Pop-Location
}
