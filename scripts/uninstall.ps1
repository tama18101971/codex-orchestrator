[CmdletBinding()]
param([string]$Project = '.', [switch]$DryRun)
& (Join-Path $PSScriptRoot 'install.ps1') -Project $Project -DryRun:$DryRun -Uninstall
