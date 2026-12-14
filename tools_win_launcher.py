"""WebSSH 应用模式启动器（打包成 WebSSH.exe）。

只做一件事：在 exe 旁边找到随包的 runtime，用 pythonw 无窗启动 src\app.py。
真正的窗口/托盘/服务都在 app.py 里（改壳无需重打 exe）。
"""
import os
import subprocess
import sys

base = os.path.dirname(os.path.abspath(sys.executable))   # PyInstaller onefile：exe 自身路径
pyw = os.path.join(base, "runtime", "pythonw.exe")
if not os.path.exists(pyw):
    import ctypes
    ctypes.windll.user32.MessageBoxW(
        0, f"未找到 {pyw}\n请把 WebSSH.exe 放在完整的 WebSSH 目录里运行。", "WebSSH", 0x10)
    sys.exit(1)

# 显式 SW_SHOWNORMAL：noconsole 启动器进程的隐藏窗口上下文会被 GUI 子进程继承
# （症状同 vbs 的 SW_HIDE / CREATE_NO_WINDOW：服务正常、页面加载，窗口却不可见，
# 且是否复现取决于系统给的默认值）。STARTF_USESHOWWINDOW 强制正常显示，斩断继承。
si = subprocess.STARTUPINFO()
si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
si.wShowWindow = 1                                    # SW_SHOWNORMAL
subprocess.Popen([pyw, os.path.join("src", "app.py")], cwd=base, startupinfo=si)
