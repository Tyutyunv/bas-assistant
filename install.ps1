<#
  BAS Асистент: встановлення однією командою.

  З інтернету (запускає AI-агент або людина в PowerShell):
    & ([scriptblock]::Create((irm https://raw.githubusercontent.com/Tyutyunv/bas-assistant/main/install.ps1).TrimStart([char]0xFEFF))) -DataDir 'D:\BAS-Assistant'

  З локальної копії репозиторію:
    powershell -ExecutionPolicy Bypass -File install.ps1 -DataDir 'D:\BAS-Assistant'

  Параметри:
    -InstallDir     куди поставити програму (за замовчуванням %LOCALAPPDATA%\BAS-Assistant\app)
    -DataDir        де зберігати налаштування, журнал, проєкти (за замовчуванням %APPDATA%\BAS-Assistant)
    -Connect        auto | none | claude-desktop,cursor,opencode,vscode,windsurf,gemini,codex
    -Project        папка проєкту Claude Code, куди прописати Міст (.mcp.json)
    -InstallPython  якщо Python 3.10+ немає, встановити Python 3.12 через winget
    -NoPanel        не відкривати Пульт після встановлення
    -NoShortcut     не створювати ярлики
  Підсумок виводиться в останньому рядку: «BAS_SETUP_RESULT {json}».
#>
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'BAS-Assistant\app'),
    [string]$DataDir = (Join-Path $env:APPDATA 'BAS-Assistant'),
    [string]$Connect = 'auto',
    [string]$Project = '',
    [string]$Repo = 'https://github.com/Tyutyunv/bas-assistant',
    [string]$Branch = 'main',
    [switch]$InstallPython,
    [switch]$NoPanel,
    [switch]$NoShortcut
)
[Console]::OutputEncoding = [Text.Encoding]::UTF8
function Step($t) { Write-Host "==> $t" -ForegroundColor Cyan }
function Fail($t) { throw "BAS_FAIL:$t" }
# Скрипт можна запустити як файл (-File) або з памʼяті (irm | scriptblock) у сесії агента.
# Тому: без 'exit' посеред скрипта (закрив би PowerShell агента) і без Stop для зовнішніх програм
# (git/pip пишуть звичайні повідомлення в stderr, а PowerShell 5.1 вважає їх помилками).
$ErrorActionPreference = 'Continue'
$code = 1
try {

# ── 1. Python 3.10+ (64-bit) ──
Step 'Перевіряю Python'
function Find-Python {
    $cands = @()
    if (Get-Command py -ErrorAction SilentlyContinue) { try { $cands += (& py -3 -c "import sys;print(sys.executable)" 2>$null) } catch {} }
    if (Get-Command python -ErrorAction SilentlyContinue) { try { $cands += (& python -c "import sys;print(sys.executable)" 2>$null) } catch {} }
    $cands += Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe", "C:\Program Files\Python3*\python.exe" -ErrorAction SilentlyContinue | ForEach-Object FullName
    foreach ($p in ($cands | Where-Object { $_ -and (Test-Path $_) -and ($_ -notmatch 'WindowsApps') } | Select-Object -Unique)) {
        $ok = & $p -c "import sys,struct;print(sys.version_info>=(3,10) and struct.calcsize('P')==8)" 2>$null
        if ($ok -eq 'True') { return $p }
    }
    return $null
}
$py = Find-Python
if (-not $py) {
    if (-not $InstallPython) { Fail 'Python 3.10+ (64-bit) не знайдено. Запустіть з -InstallPython, щоб встановити Python 3.12 через winget, або встановіть його з python.org.' }
    Step 'Встановлюю Python 3.12 (winget)'
    winget install --id Python.Python.3.12 -e --scope user --accept-package-agreements --accept-source-agreements | Out-Host
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $py = Find-Python
    if (-not $py) { Fail 'Python встановлено, але не знайдено. Відкрийте новий термінал і повторіть.' }
}
Write-Host "    $py"

# ── 2. Програма: з локальної копії, git або zip ──
function Update-App {
    git -C $InstallDir fetch -q origin $Branch 2>&1 | ForEach-Object { "    $_" } | Out-Host
    if ($LASTEXITCODE) { Fail 'git не зміг завантажити оновлення (перевірте інтернет)' }
    git -C $InstallDir merge -q --ff-only FETCH_HEAD 2>$null | Out-Null
    if (-not $LASTEXITCODE) { return }
    # Історію на GitHub могли переписати. Переходимо на неї, лише якщо файлів програми ніхто не змінював.
    $changes = @(git -C $InstallDir status --porcelain 2>$null)
    if ($LASTEXITCODE -or $changes.Count) { Fail "у папці програми $InstallDir є ваші зміни, тому оновлення зупинено. Збережіть їх в іншому місці, приберіть із папки й повторіть" }
    $keep = 'before-update-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
    git -C $InstallDir branch $keep 2>&1 | Out-Null
    if ($LASTEXITCODE) { Fail 'git не зміг зберегти попередню версію, тому оновлення зупинено' }
    git -C $InstallDir reset -q --hard FETCH_HEAD 2>&1 | Out-Null
    if ($LASTEXITCODE) { Fail 'git не зміг перейти на нову версію' }
    Write-Host "    Історію на GitHub змінено. Попередню версію збережено в гілці $keep"
    $global:LASTEXITCODE = 0
}
$here = if ($PSCommandPath) { Split-Path -Parent $PSCommandPath } else { $null }
$isLocal = $here -and (Test-Path (Join-Path $here 'bridge\bas_bridge.py'))
if ($isLocal -and ((Resolve-Path $here).Path -eq (Resolve-Path -LiteralPath $InstallDir -ErrorAction SilentlyContinue).Path)) {
    Step "Програма вже тут: $InstallDir"
} elseif ($isLocal) {
    Step "Копіюю програму в $InstallDir"
    New-Item -ItemType Directory -Force $InstallDir | Out-Null
    robocopy $here $InstallDir /MIR /XD .git .venv __pycache__ /XF *.pyc /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { Fail "не вдалося скопіювати файли (robocopy $LASTEXITCODE)" }
} elseif (Get-Command git -ErrorAction SilentlyContinue) {
    if (Test-Path (Join-Path $InstallDir '.git')) { Step 'Оновлюю програму (git)'; Update-App }
    else { Step "Завантажую програму (git clone) в $InstallDir"; git clone -q --depth 1 -b $Branch $Repo $InstallDir 2>&1 | ForEach-Object { "    $_" } | Out-Host }
    if ($LASTEXITCODE) { Fail 'git не зміг завантажити репозиторій' }
} else {
    Step 'Завантажую програму (zip)'
    $zip = Join-Path $env:TEMP 'bas-assistant.zip'; $tmp = Join-Path $env:TEMP ('bas-assistant-' + [guid]::NewGuid())
    Invoke-WebRequest "$Repo/archive/refs/heads/$Branch.zip" -OutFile $zip -UseBasicParsing -ErrorAction Stop
    Expand-Archive $zip $tmp -Force -ErrorAction Stop
    $src = Get-ChildItem $tmp -Directory | Select-Object -First 1
    New-Item -ItemType Directory -Force $InstallDir | Out-Null
    robocopy $src.FullName $InstallDir /MIR /XD .venv /NFL /NDL /NJH /NJS /NP | Out-Null
    Remove-Item $zip, $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

# ── 3. Власне середовище Python і бібліотеки ──
$venv = Join-Path $InstallDir '.venv'
if (-not (Test-Path "$venv\Scripts\python.exe")) { Step 'Створюю середовище Python'; & $py -m venv $venv; if ($LASTEXITCODE) { Fail 'не вдалося створити venv' } }
$vpy = "$venv\Scripts\python.exe"
Step 'Встановлюю бібліотеки (mcp, pywin32, comtypes, pywebview)'
& $vpy -m pip install --disable-pip-version-check -q --upgrade pip 2>&1 | Out-Null
& $vpy -m pip install --disable-pip-version-check -q -r (Join-Path $InstallDir 'requirements.txt') 2>&1 | ForEach-Object { "    $_" } | Out-Host
if ($LASTEXITCODE) { Fail 'pip не зміг встановити бібліотеки (перевірте інтернет)' }

# ── 4. Налаштування, агенти, ярлики, Пульт ──
Step 'Налаштовую BAS Асистент'
$args2 = @((Join-Path $InstallDir 'setup\bas_setup.py'), 'init', '--data-dir', $DataDir, '--connect', $Connect)
if ($Project) { $args2 += @('--project', $Project) }
if ($NoPanel) { $args2 += '--no-panel' }
if ($NoShortcut) { $args2 += '--no-shortcut' }
$env:PYTHONIOENCODING = 'utf-8'
& $vpy @args2
$code = $LASTEXITCODE

} catch {
    $msg = "$($_.Exception.Message)"
    $err = if ($msg.StartsWith('BAS_FAIL:')) { $msg.Substring(9) } else { "неочікувана помилка: $msg" }
    Write-Host "BAS_SETUP_RESULT $(@{ok=$false; error=$err} | ConvertTo-Json -Compress)"
    $code = 1
}
if ($PSCommandPath) { exit $code } else { $global:LASTEXITCODE = $code }
