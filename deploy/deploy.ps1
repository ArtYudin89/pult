# Pult deploy from Windows: copy the code to the server over ssh and run deploy/install.sh there.
#   powershell -NoProfile -File deploy\deploy.ps1 [-Target root@server] [-PushConf]
# Target: -Target <ssh>, or .local\deploy.json {"ssh": "root@server", "key": "~/.ssh/id_ed25519"} ("key" is optional).
# Server settings: remote /etc/pult/pult.conf is preserved unless -PushConf is set or it does not exist yet.
# ASCII only on purpose: PowerShell 5.1 reads BOM-less UTF-8 scripts as cp1251.
param(
    [string]$Target = "",
    [switch]$PushConf
)
$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch {}
$root = Split-Path -Parent $PSScriptRoot
$sshArgs = @("-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=5")
if ($Target) {
    $targetHost = $Target
} else {
    $cfg = Get-Content (Join-Path $root ".local\deploy.json") -Raw -Encoding UTF8 | ConvertFrom-Json
    $targetHost = $cfg.ssh
    if ($cfg.key) { $sshArgs += @("-i", ($cfg.key -replace "^~", $env:USERPROFILE)) }
}
$stage = "/tmp/pult_deploy"
$archive = Join-Path ([System.IO.Path]::GetFullPath($env:TEMP)) ("pult_deploy_" + [guid]::NewGuid().ToString("N") + ".tar.gz")
$pushFlag = if ($PushConf) { "1" } else { "0" }

$files = @(
    "server/pult_server.py", "server/pult_chat.py",
    "pult_participants.py", "pult_usage.py", "pult_global_usage.py", "pult_handoff.py", "pult_duty.py",
    "server/static",
    "deploy/install.sh", "deploy/pult.service.in", "deploy/pult-digest.service.in",
    "deploy/pult-digest.timer.in", "deploy/pult.conf.example"
)
if (Test-Path (Join-Path $root ".local\keys_public.json")) { $files += ".local/keys_public.json" }
if (Test-Path (Join-Path $root ".local\pult.conf")) { $files += ".local/pult.conf" }

Push-Location $root
try {
    tar -czf $archive @files
    if (-not $?) { exit 1 }
    scp -q @sshArgs $archive "${targetHost}:/tmp/pult_deploy.tar.gz"
    if (-not $?) { exit 1 }
    $cmd = "rm -rf $stage && mkdir -p $stage && tar -xzf /tmp/pult_deploy.tar.gz -C $stage && " +
           "if [ -f $stage/.local/keys_public.json ]; then mv $stage/.local/keys_public.json $stage/keys_public.json; fi && " +
           "if [ -f $stage/.local/pult.conf ] && { [ `"$pushFlag`" = `"1`" ] || [ ! -f /etc/pult/pult.conf ]; }; then install -d -m 0755 /etc/pult && sed '1s/^\xef\xbb\xbf//;s/\r$//' $stage/.local/pult.conf > /etc/pult/pult.conf && chmod 0644 /etc/pult/pult.conf; fi && " +
           "sh $stage/deploy/install.sh; rc=`$?; rm -rf $stage /tmp/pult_deploy.tar.gz; exit `$rc"
    ssh @sshArgs $targetHost $cmd
    if (-not $?) { exit 1 }
} finally {
    Pop-Location
    if ([System.IO.File]::Exists($archive)) { [System.IO.File]::Delete($archive) }
}
