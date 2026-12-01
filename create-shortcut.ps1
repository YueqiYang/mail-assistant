param([Parameter(Mandatory=$true)][string]$Pythonw)
$ErrorActionPreference = 'Stop'
$assistantShell = New-Object -ComObject WScript.Shell
$assistantShortcut = $assistantShell.CreateShortcut((Join-Path $PSScriptRoot '邮件助手.lnk'))
$assistantShortcut.TargetPath = $Pythonw
$assistantShortcut.Arguments = '"' + (Join-Path $PSScriptRoot 'main.py') + '" --ui'
$assistantShortcut.WorkingDirectory = $PSScriptRoot
$assistantShortcut.IconLocation = (Join-Path $PSScriptRoot 'assets/mail-assistant-296.ico') + ',0'
$assistantShortcut.Save()
