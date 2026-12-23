[CmdletBinding()]
param(
    [string]$Project = '.',
    [switch]$DryRun,
    [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2

$item = Get-Item -LiteralPath $Project -Force
if ($item -isnot [IO.DirectoryInfo]) { throw "Expected a project directory: $Project" }
for ($parent = $item; $null -ne $parent; $parent = $parent.Parent) {
    if ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Project path contains a junction or symbolic link: $parent"
    }
}
$root = $item.FullName
$package = (Get-Item -LiteralPath (Join-Path $PSScriptRoot '..')).FullName
if ($root -eq $package -or $null -eq $item.Parent) { throw 'Select a separate project directory.' }

$skill = '.agents/skills/orchestrator'
$balance = '.agents/skills/openrouter-key-balance'
$planner = '.agents/skills/project-planner'
$state = '.codex-orchestrator'
$lock = Join-Path $root '.codex-orchestrator.lock'
$manifest = "$state/manifest"
$files = @("$skill/SKILL.md", "$skill/agents/openai.yaml", "$skill/references/models.md")
$files += @("$skill/scripts/orchestrator.py", "$skill/scripts/provider.py", "$skill/scripts/workspace.py")
$files += @("$balance/SKILL.md", "$balance/agents/openai.yaml", "$balance/scripts/check_balance.py")
$files += "$skill/scripts/planbundle.py"
$files += @("$planner/SKILL.md", "$planner/agents/openai.yaml", "$planner/scripts/planner.py")
$files += @("$skill/references/openrouter.md", "$skill/references/host-checks.md", "$skill/references/recovery.md", "$skill/references/planbundle.md")
$begin = '<!-- codex-orchestrator:begin -->'
$end = '<!-- codex-orchestrator:end -->'
# Latin-1 maps each byte to a character, allowing byte-preserving splices.
$bytes = [Text.Encoding]::GetEncoding(28591)
$bom = $bytes.GetString([byte[]](239, 187, 191))

function Assert-PathKind([string]$Relative, [bool]$File) {
    $parts = $Relative.Split('/')
    $current = $root
    for ($i = 0; $i -lt $parts.Count; $i++) {
        $current = Join-Path $current $parts[$i]
        $entry = Get-Item -LiteralPath $current -Force -ErrorAction SilentlyContinue
        if ($null -eq $entry) { continue }
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "Junction or symbolic link at $current"
        }
        $expectDirectory = -not ($File -and ($i -eq $parts.Count - 1))
        if ($expectDirectory -ne ($entry -is [IO.DirectoryInfo])) {
            throw "Unexpected file type at $current"
        }
    }
}

function Read-BytesAsText([string]$Path) {
    $value = $bytes.GetString([IO.File]::ReadAllBytes($Path))
    if ($value.Contains([string][char]0)) { throw "Unsupported encoding in $Path" }
    return $value
}

function Get-Digest([byte[]]$Data) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($Data)).Replace('-', '').ToLowerInvariant() }
    finally { $sha.Dispose() }
}

function Get-FileDigest([string]$Path) {
    $stream = [IO.File]::OpenRead($Path)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '').ToLowerInvariant() }
    finally { $sha.Dispose(); $stream.Dispose() }
}

function Write-Atomic([string]$Relative, [byte[]]$Data) {
    $target = Join-Path $root $Relative
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
    $scratch = "$target.$([guid]::NewGuid().ToString('N'))"
    try {
        [IO.File]::WriteAllBytes($scratch, $Data)
        if ([IO.File]::Exists($target)) {
            [IO.File]::Replace($scratch, $target, [NullString]::Value)
        } else {
            [IO.File]::Move($scratch, $target)
        }
    } finally {
        if ([IO.File]::Exists($scratch)) { [IO.File]::Delete($scratch) }
    }
}

Assert-PathKind "$state/backups" $false
Assert-PathKind '.codex-orchestrator.lock' $false
foreach ($file in @('AGENTS.md', $manifest)) { Assert-PathKind $file $true }

$locked = $false
$backup = $null
$changed = New-Object 'System.Collections.Generic.List[string]'
try {
    if (-not $DryRun) {
        try {
            New-Item -ItemType Directory -Path $lock -ErrorAction Stop | Out-Null
            $locked = $true
        } catch { throw "Cannot create operation lock $lock. Check for an active or interrupted operation. $_" }
    }

    $manifestPath = Join-Path $root $manifest
    $owned = [IO.File]::Exists($manifestPath)
    if ($owned) {
        $raw = Read-BytesAsText $manifestPath
        # Hash order and file count are fixed for each generation.
        $count = switch ($raw.Split([char]10)[0]) {
            'codex-orchestrator/1' { 3 }
            'codex-orchestrator/2' { 6 }
            'codex-orchestrator/3' { 9 }
            'codex-orchestrator/4' { 10 }
            'codex-orchestrator/5' { 13 }
            'codex-orchestrator/6' { 17 }
            default { throw 'Invalid installation manifest.' }
        }
        $record = [regex]::Match($raw, '\Acodex-orchestrator/[123456]\nversion ([0-9]+\.[0-9]+\.[0-9]+)\nagents (created|existing)\nblock ([0-9a-f]{64})\n' +
            ('([0-9a-f]{64})\n' * $count) + '\z')
        if (-not $record.Success) { throw 'Invalid installation manifest.' }
        $installedVersion = $record.Groups[1].Value
        $origin = $record.Groups[2].Value
    } elseif ($Uninstall) {
        Write-Output 'No managed installation found.'
        return
    }

    # Do not inspect unrelated skills when removing an older installation.
    $countToCheck = if ($Uninstall) { $count } else { $files.Count }
    foreach ($file in $files[0..($countToCheck-1)]) { Assert-PathKind $file $true }
    if (-not $Uninstall -and (-not $owned -or $count -lt 9) -and
            [IO.Directory]::Exists((Join-Path $root $balance))) {
        throw "Unmanaged skill directory already exists: $balance"
    }
    if (-not $Uninstall -and (-not $owned -or $count -lt 13) -and
            [IO.Directory]::Exists((Join-Path $root $planner))) {
        throw "Unmanaged skill directory already exists: $planner"
    }

    $agentsPath = Join-Path $root 'AGENTS.md'
    $agentsExists = [IO.File]::Exists($agentsPath)
    $prefix = $body = $managed = $after = ''
    if ($agentsExists) {
        $body = Read-BytesAsText $agentsPath
        if ($body.StartsWith($bom, [StringComparison]::Ordinal)) {
            $prefix = $bom
            $body = $body.Substring($bom.Length)
        }
        $marks = [regex]::Matches($body, [regex]::Escape($begin) + '|' + [regex]::Escape($end))
        if ($marks.Count -ne 0) {
            $section = [regex]::Match($body, '(?ms)^' + [regex]::Escape($begin) +
                '\r?\n.*?^' + [regex]::Escape($end) + '(?:\r?\n|\z)')
            if ($marks.Count -ne 2 -or -not $section.Success) { throw 'Conflicting markers in AGENTS.md.' }
            $managed = $section.Value
            $after = $body.Substring($section.Index + $section.Length)
            $body = $body.Substring(0, $section.Index)
        }
    }

    if ($owned) {
        if (-not $managed -or (Get-Digest ($bytes.GetBytes($managed))) -cne $record.Groups[3].Value) {
            throw 'The AGENTS.md managed section is missing or edited. Resolve it before proceeding.'
        }
        for ($i = 0; $i -lt $countToCheck; $i++) {
            $path = Join-Path $root $files[$i]
            if ($i -ge $count) {
                if (-not $Uninstall -and [IO.File]::Exists($path)) { throw "Unmanaged file: $path" }
                continue
            }
            if ([IO.File]::Exists($path) -and (Get-FileDigest $path) -cne $record.Groups[$i+4].Value) {
                throw "Installed file was edited: $($files[$i]). Preserve a copy and resolve the conflict first."
            }
        }
    } else {
        if ($managed) { throw 'AGENTS.md already contains an unowned managed section.' }
        if ([IO.Directory]::Exists((Join-Path $root $skill))) { throw "Unmanaged skill directory already exists: $skill" }
        $origin = if ($agentsExists) { 'existing' } else { 'created' }
    }

    $writes = [ordered]@{}
    if ($Uninstall) {
        Write-Output "Uninstall $installedVersion from $root"
        foreach ($file in $files[0..($count-1)]) {
            if ([IO.File]::Exists((Join-Path $root $file))) { $writes[$file] = $null }
        }
        $remaining = $prefix + $body + $after
        if ($origin -eq 'created' -and -not $remaining) { $writes['AGENTS.md'] = $null }
        else { $writes['AGENTS.md'] = $bytes.GetBytes($remaining) }
        $writes[$manifest] = $null
    } else {
        foreach ($file in @('VERSION', 'scripts/agents-block.md') + $files) {
            $source = Get-Item -LiteralPath (Join-Path $package $file) -Force
            if ($source -isnot [IO.FileInfo] -or $source.Length -eq 0) { throw "Invalid package file: $file" }
        }
        $version = [IO.File]::ReadAllText((Join-Path $package 'VERSION')).TrimEnd([char]13, [char]10)
        if ($version -cnotmatch '\A[0-9]+\.[0-9]+\.[0-9]+\z') { throw 'Invalid package version.' }
        $blockBody = (Read-BytesAsText (Join-Path $package 'scripts/agents-block.md')).Replace([string][char]13, '').TrimEnd([char]10)
        $lf = [string][char]10
        $newBlock = $begin + $lf + $blockBody + $lf + $end + $lf
        $blockHash = Get-Digest ($bytes.GetBytes($newBlock))
        $manifestLines = @('codex-orchestrator/6', "version $version", "agents $origin", "block $blockHash")
        if ($owned) {
            $newAgents = $prefix + $body + $newBlock + $after
            Write-Output "Update $installedVersion to $version in $root"
        } else {
            $newAgents = $prefix + $newBlock + $body
            Write-Output "Install $version in $root"
        }
        foreach ($file in $files) {
            $data = [IO.File]::ReadAllBytes((Join-Path $package $file))
            $hash = Get-Digest $data
            $manifestLines += $hash
            $path = Join-Path $root $file
            if (-not [IO.File]::Exists($path) -or (Get-FileDigest $path) -cne $hash) { $writes[$file] = $data }
        }
        $data = $bytes.GetBytes($newAgents)
        if (-not $agentsExists -or (Get-FileDigest $agentsPath) -cne (Get-Digest $data)) { $writes['AGENTS.md'] = $data }
        $data = $bytes.GetBytes(($manifestLines -join $lf) + $lf)
        if (-not $owned -or (Get-FileDigest $manifestPath) -cne (Get-Digest $data)) { $writes[$manifest] = $data }
    }

    if ($writes.Count -eq 0) { Write-Output 'Already up to date.'; return }
    foreach ($file in $writes.Keys) { Write-Output "  $file" }
    if ($DryRun) { Write-Output 'Dry run. No files written.'; return }

    $backup = Join-Path $root "$state/backups/operation.$([guid]::NewGuid().ToString('N'))"
    [void][IO.Directory]::CreateDirectory($backup)
    foreach ($file in $writes.Keys) {
        $path = Join-Path $root $file
        if ([IO.File]::Exists($path)) {
            $copy = Join-Path $backup $file
            [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($copy))
            [IO.File]::Copy($path, $copy)
        }
    }
    foreach ($file in $writes.Keys) {
        $changed.Add($file)
        if ($null -eq $writes[$file]) { [IO.File]::Delete((Join-Path $root $file)) }
        else { Write-Atomic $file $writes[$file] }
    }
    if ($Uninstall) {
        $dirs = @("$skill/agents", "$skill/references", "$skill/scripts", $skill)
        if ($count -ge 9) { $dirs += @("$balance/agents", "$balance/scripts", $balance) }
        if ($count -ge 13) { $dirs += @("$planner/agents", "$planner/scripts", $planner) }
        foreach ($directory in $dirs) {
            try { [IO.Directory]::Delete((Join-Path $root $directory)) }
            catch [IO.IOException] { }
            catch [UnauthorizedAccessException] { }
        }
    }
    Write-Output "Done. Backups: $backup"
} catch {
    if ($changed.Count -gt 0) {
        Write-Warning "Operation failed. Restoring changed files from $backup"
        for ($i = $changed.Count - 1; $i -ge 0; $i--) {
            $file = $changed[$i]
            $copy = Join-Path $backup $file
            try {
                if ([IO.File]::Exists($copy)) { Write-Atomic $file ([IO.File]::ReadAllBytes($copy)) }
                else { [IO.File]::Delete((Join-Path $root $file)) }
            } catch { Write-Warning "Inspect or restore manually: $file" }
        }
    }
    throw
} finally {
    if ($locked) { [IO.Directory]::Delete($lock) }
}
