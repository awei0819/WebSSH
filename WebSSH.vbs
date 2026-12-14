' WebSSH desktop app launcher (no console window).
' Runs the bundled runtime's pythonw.exe (no console) with src\app.py.
' NOTE: window style MUST be 1 (SW_SHOWNORMAL). Using 0 (SW_HIDE) here hides
' the FIRST window the process creates -- which is the pywebview app window
' itself (the server still runs and loads the page, but invisibly).
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = fso.GetParentFolderName(WScript.ScriptFullName)
sh.Run "runtime\pythonw.exe src\app.py", 1, False
