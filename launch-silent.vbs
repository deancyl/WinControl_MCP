Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
psScript = baseDir & "\start-all.ps1"
pyw = baseDir & "\.venv\Scripts\pythonw.exe"
trayPy = baseDir & "\tray_app.py"

cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & psScript & """"
shell.Run cmd, 0, False
shell.Run """" & pyw & """ """ & trayPy & """ --minimized", 0, False
