# Create "Agent Audit Ledger" shortcuts on the Desktop and in the Start menu.
# They start app_gui.py with the venv's pythonw.exe, so no console window opens.
#
#   pwsh -File scripts\install_shortcuts.ps1            # create or update both
#   pwsh -File scripts\install_shortcuts.ps1 -Remove    # delete both

param([switch]$Remove)
$ErrorActionPreference = 'Stop'

$root    = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $root '.venv\Scripts\pythonw.exe'
$app     = Join-Path $root 'app_gui.py'
$icon    = Join-Path $root 'assets\agent-audit-ledger.ico'
$name    = 'Agent Audit Ledger.lnk'
$targets = @(
    (Join-Path ([Environment]::GetFolderPath('Desktop')) $name),
    (Join-Path ([Environment]::GetFolderPath('Programs')) $name)
)

if ($Remove) {
    foreach ($t in $targets) { if (Test-Path $t) { Remove-Item $t; "Removed $t" } }
    return
}

foreach ($f in $pythonw, $app) {
    if (-not (Test-Path $f)) { throw "Missing $f. Create the venv first (see README Quickstart)." }
}

$shell = New-Object -ComObject WScript.Shell
foreach ($t in $targets) {
    $lnk = $shell.CreateShortcut($t)
    $lnk.TargetPath       = $pythonw
    $lnk.Arguments        = '"' + $app + '"'
    $lnk.WorkingDirectory = $root
    $lnk.Description      = 'Verify the agent audit ledger, push anchors, make reports and sign off'
    if (Test-Path $icon) { $lnk.IconLocation = "$icon,0" }
    $lnk.Save()
    "Created $t"
}
