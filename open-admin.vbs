Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = baseDir & "\.venv\Scripts\pythonw.exe"
trayPy = baseDir & "\tray_app.py"
shell.Run """" & pyw & """ """ & trayPy & """", 0, False
