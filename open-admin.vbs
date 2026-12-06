Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = baseDir & "\.venv\Scripts\pythonw.exe"
admPy = baseDir & "\admin_server.py"
url = "http://127.0.0.1:8768"

Function IsAdminReady()
    On Error Resume Next
    Dim http
    Set http = CreateObject("WinHttp.WinHttpRequest.5.1")
    http.SetProxy 1
    http.Open "GET", url & "/api/status", False
    http.Send
    IsAdminReady = (Err.Number = 0 And http.Status = 200)
    On Error GoTo 0
End Function

If Not IsAdminReady() Then
    shell.Run """" & pyw & """ """ & admPy & """", 0, False
    Dim i
    For i = 1 To 16
        WScript.Sleep 300
        If IsAdminReady() Then Exit For
    Next
End If

edgePath = "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
If fso.FileExists(edgePath) Then
    shell.Run """" & edgePath & """ --app=" & url & " --window-size=1080,780", 1, False
Else
    shell.Run url, 1, False
End If
