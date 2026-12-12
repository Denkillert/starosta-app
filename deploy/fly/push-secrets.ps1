<#
.SYNOPSIS
    Заливает секреты из локального .env в приложение Fly.io.

.DESCRIPTION
    Читает .env, отбирает нужные ключи (BOT_TOKEN, SESSION_SECRET и настройки
    приложения) и передаёт их в `flyctl secrets import` через stdin с
    LF-переводами строк. В консоль значения не выводятся — только имена.

    Если SESSION_SECRET пуст, генерируется случайный.

.EXAMPLE
    .\deploy\fly\push-secrets.ps1 -App starosta-ejournaly
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$App,

    # Публичный адрес приложения. По умолчанию https://<app>.fly.dev
    [string]$WebBaseUrl,

    # Путь к .env. По умолчанию — .env в корне проекта.
    [string]$EnvFile,

    # Путь к flyctl.exe, если его нет в PATH.
    [string]$Flyctl
)

$ErrorActionPreference = 'Stop'

function Find-Flyctl {
    foreach ($name in @('flyctl', 'fly')) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) { return $cmd.Source }
    }
    $fallback = Join-Path $env:USERPROFILE '.fly\bin\flyctl.exe'
    if (Test-Path -LiteralPath $fallback) { return $fallback }
    throw 'flyctl не найден. Установите его и повторите.'
}

if (-not $Flyctl) { $Flyctl = Find-Flyctl }
if (-not (Test-Path -LiteralPath $Flyctl)) { throw "Не найден flyctl: $Flyctl" }

if (-not $EnvFile) {
    $projectRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
    $EnvFile = Join-Path $projectRoot '.env'
}
if (-not (Test-Path -LiteralPath $EnvFile)) { throw "Не найден .env: $EnvFile" }

if (-not $WebBaseUrl) { $WebBaseUrl = "https://$App.fly.dev" }

# --- читаем .env ---------------------------------------------------------
$values = @{}
foreach ($raw in Get-Content -LiteralPath $EnvFile -Encoding UTF8) {
    $line = $raw.Trim()
    if (-not $line -or $line.StartsWith('#') -or -not $line.Contains('=')) { continue }
    $index = $line.IndexOf('=')
    $key = $line.Substring(0, $index).Trim()
    $value = $line.Substring($index + 1).Trim().Trim('"').Trim("'")
    $values[$key] = $value
}

$token = $values['BOT_TOKEN']
if ([string]::IsNullOrWhiteSpace($token)) {
    throw 'В .env пуст BOT_TOKEN — бот на сервере не запустится.'
}

if ([string]::IsNullOrWhiteSpace($values['SESSION_SECRET'])) {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $rng.GetBytes($bytes)
    $values['SESSION_SECRET'] = -join ($bytes | ForEach-Object { $_.ToString('x2') })
}

$values['WEB_BASE_URL'] = $WebBaseUrl
$values['DEV_MODE'] = 'false'
$values['DEV_MODE_PUBLIC'] = 'false'
$values['SCHEDULER_ENABLED'] = 'true'

# Порядок не важен, но фиксированный список проще читать.
$keys = @(
    'BOT_TOKEN'
    'BOT_USERNAME'
    'WEB_BASE_URL'
    'ADMIN_TELEGRAM_IDS'
    'SESSION_SECRET'
    'DEV_MODE'
    'DEV_MODE_PUBLIC'
    'ACADEMIC_HOURS_PER_LESSON'
    'PAID_LESSON_RATE'
    'MAX_UPLOAD_MB'
    'SCHEDULE_SYNC_HOURS'
    'SCHEDULER_ENABLED'
    'SCHEDULER_STARTUP_DELAY_SECONDS'
    'POLESSU_CRAWL_DELAY_SECONDS'
    'NOTIFY_STAFF_ON_JOIN'
)

$lines = New-Object System.Collections.Generic.List[string]
foreach ($key in $keys) {
    if (-not $values.ContainsKey($key)) { continue }
    $value = $values[$key]
    if ([string]::IsNullOrWhiteSpace($value)) { continue }
    # Значение с # или пробелами оборачиваем в кавычки: fly считает # началом
    # комментария в неквотированной строке.
    if ($value -match '[\s#"'']') {
        $escaped = $value.Replace('"', '""')
        $line = '{0}="{1}"' -f $key, $escaped
    }
    else {
        $line = '{0}={1}' -f $key, $value
    }
    $lines.Add($line)
}

Write-Host "Приложение: $App"
Write-Host "Адрес:      $WebBaseUrl"
Write-Host ("Ключи:     " + (($lines | ForEach-Object { $_.Split('=')[0] }) -join ', '))

# --- передаём в flyctl через stdin с LF --------------------------------
$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $Flyctl
$psi.Arguments = 'secrets import --app ' + $App
$psi.UseShellExecute = $false
$psi.RedirectStandardInput = $true
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true
$psi.CreateNoWindow = $true

$process = [System.Diagnostics.Process]::Start($psi)
$stdoutTask = $process.StandardOutput.ReadToEndAsync()
$stderrTask = $process.StandardError.ReadToEndAsync()

$writer = $process.StandardInput
$writer.NewLine = "`n"
foreach ($line in $lines) { $writer.WriteLine($line) }
$writer.Close()

$process.WaitForExit()
$stdout = $stdoutTask.Result
$stderr = $stderrTask.Result

if ($stdout.Trim()) { Write-Host $stdout.Trim() }
if ($process.ExitCode -ne 0) {
    if ($stderr.Trim()) { Write-Host $stderr.Trim() }
    throw "flyctl secrets import завершился с кодом $($process.ExitCode)"
}

Write-Host 'Готово: секреты загружены.'
