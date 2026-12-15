<#
.SYNOPSIS
Install ptpython-lens into ptpython's config folder on Windows.

.DESCRIPTION
Copies the files in ptpython_config\ into the folder ptpython uses on
Windows (%LOCALAPPDATA%\prompt_toolkit\ptpython, or PTPYTHON_CONFIG_HOME).
An existing file with the same name is first renamed to <name>.bak-<timestamp>.
Use -Link to create symbolic links instead of copies (needs Developer Mode
or an elevated shell); otherwise copies are used.

.EXAMPLE
.\install.ps1
.\install.ps1 -Dest C:\Users\me\my-ptpython
.\install.ps1 -Link
#>
param(
    [string]$Dest = "",
    [switch]$Link
)
$ErrorActionPreference = "Stop"
$src = Join-Path $PSScriptRoot "ptpython_config"
if (-not $Dest) {
    if ($env:PTPYTHON_CONFIG_HOME) {
        $Dest = $env:PTPYTHON_CONFIG_HOME
    } elseif ($env:LOCALAPPDATA) {
        $Dest = Join-Path $env:LOCALAPPDATA "prompt_toolkit\ptpython"
    } else {
        $Dest = Join-Path $HOME "AppData\Local\prompt_toolkit\ptpython"
    }
}
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
foreach ($file in Get-ChildItem -Path $src -Filter "*.py") {
    $target = Join-Path $Dest $file.Name
    if (Test-Path -LiteralPath $target) {
        $resolved = (Resolve-Path -LiteralPath $target).Path
        if ($Link -and (Get-Item -LiteralPath $target).LinkType) {
            $existing = (Get-Item -LiteralPath $target).Target
            if ($existing -and ((Resolve-Path $existing).Path -eq $file.FullName)) {
                Write-Host "ok      $($file.Name) (already linked)"
                continue
            }
        }
        Rename-Item -LiteralPath $target -NewName "$($file.Name).bak-$stamp"
        Write-Host "backup  $($file.Name) -> $($file.Name).bak-$stamp"
    }
    if ($Link) {
        try {
            New-Item -ItemType SymbolicLink -Path $target -Target $file.FullName | Out-Null
            Write-Host "link    $($file.Name)"
        } catch {
            Write-Host "link failed ($($_.Exception.Message)); copying $($file.Name)"
            Copy-Item -LiteralPath $file.FullName -Destination $target
        }
    } else {
        Copy-Item -LiteralPath $file.FullName -Destination $target
        Write-Host "copy    $($file.Name)"
    }
}
Write-Host "Installed into $Dest. Restart ptpython to load it."
