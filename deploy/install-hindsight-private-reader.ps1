# Install the exact main-published reader as its own Windows scheduled task.
[CmdletBinding()]
param(
    [ValidateSet('Install', 'Remove')][string]$Action = 'Install',
    [string]$ReaderPath,
    [string]$ReaderSha256,
    [string]$WinPrivateAddress,
    [string]$VpsPrivateAddress,
    [string]$VpnInterfaceAlias,
    [ValidateRange(1024, 65535)][int]$Port = 18888,
    [string]$RequestTokenSha256,
    [string[]]$AllowedBanks,
    [string]$TlsCertFile,
    [string]$TlsKeyFile,
    [string]$RuntimeSourceDirectory,
    [string]$RuntimeSha256
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$Name = 'DecisionService-HindsightPrivateReader'
$Root = 'D:\Hindsight\decision-service-reader'
$Marker = Join-Path $Root '.decision-service-owner'
$Python = 'D:\Hindsight\app\.venv\Scripts\python.exe'
$NativeEnv = 'D:\Hindsight\config\shared.env'

function Set-ReaderAcl([string]$Path) {
    & icacls.exe $Path /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-19:(OI)(CI)RX' | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Reader ACL setup failed.' }
}

function Get-ReaderRuntimeFiles([string]$Path) {
    $entry = Get-Item -LiteralPath $Path -Force
    if ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw 'Reader runtime cannot contain reparse points.'
    }
    if ($entry.PSIsContainer) {
        foreach ($child in Get-ChildItem -LiteralPath $Path -Force) {
            Get-ReaderRuntimeFiles $child.FullName
        }
    } else {
        $entry
    }
}

function Get-ReaderRuntimeSha256([string]$Path) {
    if (!(Test-Path -LiteralPath (Join-Path $Path 'python.exe') -PathType Leaf)) {
        throw 'Reader runtime does not contain Python.'
    }
    $hashes = [System.Collections.Generic.SortedDictionary[string,string]]::new([System.StringComparer]::Ordinal)
    foreach ($file in Get-ReaderRuntimeFiles $Path) {
        $relative = $file.FullName.Substring($Path.Length + 1).Replace('\', '/')
        $digest = (Get-FileHash -Algorithm SHA256 -LiteralPath $file.FullName).Hash.ToLowerInvariant()
        $hashes.Add($relative, $digest)
    }
    $rows = foreach ($entry in $hashes.GetEnumerator()) { "$($entry.Key) $($entry.Value)`n" }
    $hasher = [System.Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes(($rows -join ''))
        [System.BitConverter]::ToString($hasher.ComputeHash($bytes)).Replace('-', '').ToLowerInvariant()
    } finally {
        $hasher.Dispose()
    }
}

function Remove-Reader {
    if (!(Test-Path -LiteralPath $Marker -PathType Leaf) -or
        ((Get-Item -LiteralPath $Root -Force).Attributes -band [System.IO.FileAttributes]::ReparsePoint) -or
        ((Get-Item -LiteralPath $Marker -Force).Attributes -band [System.IO.FileAttributes]::ReparsePoint) -or
        (Get-Content -Raw -LiteralPath $Marker).Trim() -cne $Name) {
        throw 'Reader ownership marker unavailable.'
    }
    $files = @('.decision-service-owner', 'reader.py', 'config.json', 'upstream.key')
    $runtime = Join-Path $Root 'runtime'
    $unexpected = @(Get-ChildItem -LiteralPath $Root -Force | Where-Object {
        ($_.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -or
        ($_.PSIsContainer -and $_.Name -cne 'runtime') -or
        (!$_.PSIsContainer -and $_.Name -cnotin $files)
    })
    if ($unexpected.Count -gt 0) { throw 'Reader directory has unexpected content.' }
    if (Test-Path -LiteralPath $runtime) { Get-ReaderRuntimeFiles $runtime | Out-Null }
    $task = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
    if ($task) {
        if ($task.State -eq 'Running') { Stop-ScheduledTask -TaskName $Name }
        Unregister-ScheduledTask -TaskName $Name -Confirm:$false
    }
    Get-NetFirewallRule -Name $Name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    if (Test-Path -LiteralPath $runtime) { Remove-Item -LiteralPath $runtime -Recurse -Force }
    foreach ($file in $files) {
        $path = Join-Path $Root $file
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
    }
    Remove-Item -LiteralPath $Root
}

if ($Action -eq 'Remove') {
    Remove-Reader
    return
}

if ($RuntimeSourceDirectory -or $RuntimeSha256) {
    if ($RuntimeSourceDirectory -cnotmatch '^D:\\Hindsight\\tmp\\dsr-runtime-[0-9a-f]{8}\\runtime$' -or
        $RuntimeSha256 -cnotmatch '^[0-9a-f]{64}$') {
        throw 'Reader runtime requires a dedicated staging path and SHA-256.'
    }
    foreach ($parent in @('D:\Hindsight', 'D:\Hindsight\tmp', (Split-Path -Parent $RuntimeSourceDirectory))) {
        if ((Get-Item -LiteralPath $parent -Force).Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
            throw 'Reader runtime staging cannot use reparse points.'
        }
    }
    if ((Get-ReaderRuntimeSha256 $RuntimeSourceDirectory) -cne $RuntimeSha256) {
        throw 'Reader runtime does not match the staging manifest.'
    }
} elseif (!(Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw 'Win Python environment unavailable.'
}
if (!$ReaderPath -or $ReaderSha256 -cnotmatch '^[0-9a-f]{64}$' -or
    (Get-FileHash -Algorithm SHA256 -LiteralPath $ReaderPath).Hash.ToLowerInvariant() -cne $ReaderSha256) {
    throw 'Reader does not match the release manifest.'
}
if (!$AllowedBanks -or $RequestTokenSha256 -cnotmatch '^[0-9a-f]{64}$' -or
    (!$TlsCertFile -xor !$TlsKeyFile)) { throw 'Reader authorization configuration is incomplete.' }

function Assert-PrivatePeer([string]$Text) {
    $address = [System.Net.IPAddress]::Parse($Text)
    if ($address.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork) { throw 'IPv4 peer required.' }
    $bytes = $address.GetAddressBytes()
    if (!(($bytes[0] -eq 10) -or ($bytes[0] -eq 172 -and $bytes[1] -ge 16 -and $bytes[1] -le 31) -or
          ($bytes[0] -eq 192 -and $bytes[1] -eq 168)) -or $address.ToString() -cne $Text) {
        throw 'Canonical private peer address required.'
    }
}

Assert-PrivatePeer $WinPrivateAddress
Assert-PrivatePeer $VpsPrivateAddress
if ($WinPrivateAddress -ceq $VpsPrivateAddress) { throw 'Win and VPS peers must differ.' }
$interface = @(Get-NetIPAddress -IPAddress $WinPrivateAddress | Where-Object InterfaceAlias -CEQ $VpnInterfaceAlias)
if ($interface.Count -ne 1) { throw 'Requested listener is not on the specified VPN interface.' }
if ((Test-Path -LiteralPath $Root) -or
    (Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue) -or
    (Get-NetFirewallRule -Name $Name -ErrorAction SilentlyContinue) -or
    (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)) {
    throw 'Reader already exists or its port is in use.'
}

$tokenLines = @(Get-Content -LiteralPath $NativeEnv | Where-Object { $_ -match '^\s*HINDSIGHT_API_TENANT_API_KEY\s*=' })
if ($tokenLines.Count -ne 1) { throw 'Expected one Win loopback Hindsight credential.' }
$nativeKey = ($tokenLines[0] -split '=', 2)[1].Trim().Trim("'").Trim('"')
if ($nativeKey -notmatch '^[\x21-\x7e]+$') { throw 'Invalid Win loopback Hindsight credential.' }

$createdRoot = $false
try {
    New-Item -ItemType Directory -Path $Root | Out-Null
    $createdRoot = $true
    Set-ReaderAcl $Root
    Set-Content -LiteralPath $Marker -Value $Name -Encoding Ascii
    $destination = Join-Path $Root 'reader.py'
    Copy-Item -LiteralPath $ReaderPath -Destination $destination
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $destination).Hash.ToLowerInvariant() -cne $ReaderSha256) {
        throw 'Reader installation hash mismatch.'
    }
    if ($RuntimeSourceDirectory) {
        $runtime = Join-Path $Root 'runtime'
        Copy-Item -LiteralPath $RuntimeSourceDirectory -Destination $runtime -Recurse
        if ((Get-ReaderRuntimeSha256 $runtime) -cne $RuntimeSha256) {
            throw 'Reader runtime installation hash mismatch.'
        }
        $Python = Join-Path $runtime 'python.exe'
    }
    $upstream = Join-Path $Root 'upstream.key'
    [System.IO.File]::WriteAllText($upstream, $nativeKey, [System.Text.Encoding]::ASCII)
    $configPath = Join-Path $Root 'config.json'
    $config = [ordered]@{
        bind_ip = $WinPrivateAddress
        source_ip = $VpsPrivateAddress
        port = $Port
        token_sha256 = $RequestTokenSha256
        allowed_banks = $AllowedBanks
        upstream_key_file = $upstream
    }
    if ($TlsCertFile) {
        $config.tls_cert_file = $TlsCertFile
        $config.tls_key_file = $TlsKeyFile
    }
    [System.IO.File]::WriteAllText($configPath, ($config | ConvertTo-Json -Depth 4), [System.Text.UTF8Encoding]::new($false))

    New-NetFirewallRule -Name $Name -DisplayName $Name -Direction Inbound -Action Allow -Protocol TCP -Profile Any `
        -LocalAddress $WinPrivateAddress -RemoteAddress $VpsPrivateAddress -LocalPort $Port -InterfaceAlias $VpnInterfaceAlias | Out-Null
    $taskAction = New-ScheduledTaskAction -Execute $Python -Argument ('-I -B "{0}" --config "{1}"' -f $destination, $configPath) -WorkingDirectory $Root
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $trigger.Delay = 'PT30S'
    $principal = New-ScheduledTaskPrincipal -UserId 'NT AUTHORITY\LOCAL SERVICE' -LogonType ServiceAccount -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 5 `
        -RestartInterval ([TimeSpan]::FromMinutes(1)) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $Name -Action $taskAction -Trigger $trigger -Principal $principal -Settings $settings | Out-Null
    Start-ScheduledTask -TaskName $Name
    $deadline = (Get-Date).AddSeconds(20)
    do {
        Start-Sleep -Milliseconds 500
        $listener = Get-NetTCPConnection -LocalAddress $WinPrivateAddress -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    } until ($listener -or (Get-Date) -ge $deadline)
    if (!$listener) { throw 'Reader task did not bind the configured private address.' }
    [pscustomobject]@{status='listening';task=$Name;sha256=$ReaderSha256;bind=$WinPrivateAddress;source=$VpsPrivateAddress;port=$Port}
}
catch {
    if ($createdRoot) {
        if (Test-Path -LiteralPath $Marker -PathType Leaf) { Remove-Reader }
        elseif (@(Get-ChildItem -LiteralPath $Root -Force).Count -eq 0) { Remove-Item -LiteralPath $Root }
    }
    throw
}
finally {
    $nativeKey = $null
    $tokenLines = @()
}
