#!/usr/bin/env python3
"""WebSSH 应用模式（Windows）：无黑窗、独立应用窗口（Edge WebView2）、托盘常驻。

入口：WebSSH.vbs → runtime\\pythonw.exe src\\app.py（pythonw 无控制台窗口）。
结构：uvicorn 服务（daemon 线程，监听 0.0.0.0 供局域网访问）+ pywebview 主窗口
（主线程，WebView2 即系统自带 Chromium）+ pystray 托盘（关闭窗口=最小化到托盘，
托盘菜单可退出）。与 run.bat 服务模式并存：本模式不带 TLS（窗口走本机 http），
需要 https 局域网时请用 run.bat 启动。
端口：默认 8089（WEBSSH_PORT 可改）；已被其他程序占用时自动顺延到空闲口。
单实例：重复启动时通过 /api/app-show 通知已运行实例恢复窗口后自行退出——
同一时刻只有一个应用窗口、一份服务（run.bat 的 --no-tls 服务在跑时则开窗口连它；
https 服务对 http 探测不响应，会顺延端口另起，托盘气泡提示）。
注意：本窗口不可被外部进程 ShowWindow（实测会触发销毁），一切窗口操作走进程内 API。
"""
import ctypes
import logging
import os
import socket
import sys
import threading
import time
import urllib.request

import uvicorn

from core import setup_logging
setup_logging()                     # 复用与 run.bat 相同的日志设施（幂等）——pythonw 无控制台，
log = logging.getLogger("webssh.app")   # 关键事件必须落 logs/app.log，否则出错全靠猜

DEFAULT_PORT = 8089


def _alert(msg: str):
    """无控制台场景的报错出口：原生消息框（pythonw 下 print 没人看得见）"""
    ctypes.windll.user32.MessageBoxW(0, msg, "WebSSH", 0x10)


def _http_ok(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1.5) as r:
            return r.status == 200 and b"WebSSH" in r.read(64 * 1024)
    except Exception:
        return False


def _port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _pick_port():
    """返回 (port, reuse, shifted)。优先复用已在运行的 WebSSH；端口被其他程序占用
    （如 run.bat 的 https 服务，对 http 探测不响应）则顺延找空口"""
    want = int(os.environ.get("WEBSSH_PORT") or DEFAULT_PORT)   # 非数字/空回退默认（对齐 main.py）
    if _http_ok(want):
        return want, True, False               # 已有 WebSSH：不再起服务
    for p in range(want, want + 10):
        if not _port_busy(p):
            return p, False, p != want         # shifted：提醒用户端口变了（手机收藏的是旧端口）
    _alert(f"端口 {want}-{want + 9} 均被占用，无法启动 WebSSH。\n"
           f"（若 {want} 上是 run.bat 的 https 服务，请用浏览器访问它，或先停止后再开应用。）")
    raise SystemExit(1)


def _activate_existing_app(port: int) -> bool:
    """单实例：POST /api/app-show 让已运行的应用实例自己恢复窗口（进程内 window.show()，
    pywebview 正规 API）。曾试过跨进程 ShowWindow/SetForegroundWindow 直操 WinForms
    窗口——会触发句柄重建/销毁，不可靠。run.bat 服务模式没注册此端点（404）→
    返回 False 走"开新窗口连它"的既有行为。"""
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/app-show",
                                     data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def main():
    port, reuse, shifted = _pick_port()
    log.info("app start port=%d reuse=%s shifted=%s", port, reuse, shifted)
    if reuse and _activate_existing_app(port):
        log.info("app exit: activated existing instance")
        sys.exit(0)                            # 应用已在运行：让它自己恢复窗口，本进程退出
        # reuse 但无 /api/app-show（run.bat 服务模式在跑）：保留原行为，开窗口连它

    server = None
    app_obj = None
    if not reuse:
        import main as webssh_main             # 复用服务模式的应用装配（路由/日志/vendor）
        app_obj = webssh_main.app
        config = uvicorn.Config(app_obj, host="0.0.0.0", port=port,
                                log_level="info", server_header=False, log_config=None)
        server = uvicorn.Server(config)
        threading.Thread(target=server.run, daemon=True, name="uvicorn").start()
        for _ in range(100):                   # 等服务就绪（本地启动 <1s，留足余量）
            if _http_ok(port):
                break
            time.sleep(0.1)
        else:
            _alert("服务启动失败，详见 logs\\app.log")
            raise SystemExit(1)

    # ---------- 托盘（pystray）：关闭窗口后服务仍在，从这里彻底退出 ----------
    from PIL import Image, ImageDraw
    import pystray
    from pystray import Menu, MenuItem

    def _icon_image():
        img = Image.new("RGBA", (64, 64), (24, 28, 34, 255))
        d = ImageDraw.Draw(img)
        d.rectangle([3, 3, 60, 60], outline=(80, 200, 160, 255), width=5)
        d.line([(14, 22), (25, 32), (14, 42)], fill=(90, 220, 170, 255), width=6)  # 终端 >_
        d.line([(31, 44), (48, 44)], fill=(90, 220, 170, 255), width=6)
        return img

    icon = pystray.Icon("WebSSH", _icon_image(), "WebSSH",
                        Menu(MenuItem("打开主窗口", lambda: _show_window(), default=True),
                             MenuItem("退出", lambda: _quit_app())))

    # ---------- 主窗口（pywebview / Edge WebView2）----------
    import webview

    _base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))     # 包根
    _ico = os.path.join(_base, "assets", "webssh.ico")

    window = webview.create_window(
        "WebSSH",                              # 标题固定：单实例按它识别既有窗口
        f"http://127.0.0.1:{port}/", width=1280, height=820, min_size=(900, 600))

    notified = {"done": False}
    quitting = {"flag": False}

    def _set_window_icon():
        """窗口/任务栏图标：Win32 WM_SETICON（pywebview 5.4 对 start(icon=) 支持不全）"""
        try:
            if not os.path.exists(_ico):
                return
            u32 = ctypes.windll.user32
            hwnd = u32.FindWindowW(None, window.title)
            if not hwnd:
                return
            hicon = u32.LoadImageW(0, _ico, 1, 0, 0, 0x10)   # IMAGE_ICON / LR_LOADFROMFILE
            if hicon:
                u32.SendMessageW(hwnd, 0x80, 0, hicon)       # WM_SETICON ICON_SMALL
                u32.SendMessageW(hwnd, 0x80, 1, hicon)       # WM_SETICON ICON_BIG
        except Exception:
            pass

    def _hook_native_closing():
        """点 X = 最小化到托盘。不用 pywebview 的 events.closing：5.4 把 handler 扔到
        新线程异步执行，返回值永远来不及参与判定（veto 失效，点 X 直接把窗口关死）。
        直接在 WinForms FormClosing 上挂同步 handler——UI 线程内 args.Cancel 立即生效。"""
        try:
            def _on_form_closing(sender, args):
                if quitting["flag"]:
                    return                      # 托盘退出：放行销毁
                args.Cancel = True
                window.hide()                   # FormClosing 即 UI 线程，hide 直接执行
                log.info("native FormClosing -> veto + hide to tray")
                if not notified["done"]:
                    try:
                        icon.notify("WebSSH 已最小化到托盘，局域网访问不受影响；从托盘菜单退出。")
                        notified["done"] = True
                    except Exception:
                        pass

            from webview.platforms.winforms import BrowserView
            for inst in list(BrowserView.instances.values()):
                inst.FormClosing += _on_form_closing
            log.info("native FormClosing hooked")
        except Exception:
            log.exception("hook FormClosing failed（点 X 将直接退出）")

    def _show_window():
        log.info("tray: show window")
        window.show()

    def _quit_app():
        log.info("tray: quit")
        quitting["flag"] = True                  # 先放行 FormClosing，destroy 才能走通
        icon.stop()
        if server is not None:
            server.should_exit = True             # 让 uvicorn 优雅收尾（断开前发关闭帧）
        window.destroy()                          # start() 随之返回，主线程退出

    window.events.loaded += _set_window_icon
    window.events.loaded += _hook_native_closing

    if app_obj is not None:                    # 单实例激活端点：进程内恢复窗口（仅本机）
        from fastapi import HTTPException
        from fastapi import Request as _Req

        @app_obj.post("/api/app-show")
        async def _app_show(request: _Req):
            if request.client.host not in ("127.0.0.1", "::1"):
                raise HTTPException(403)
            origin = request.headers.get("origin")   # 本机网页外的来源（恶意页面弹窗骚扰）拒绝
            host = request.headers.get("host", "")
            if origin and origin not in (f"http://{host}", f"https://{host}"):
                raise HTTPException(403)
            log.info("app-show via api -> window.show()")
            window.show()
            return {"ok": True}

    icon.run_detached()
    if shifted:                                # 端口被占顺延：局域网收藏的旧端口已不是本服务
        try:
            icon.notify(f"端口 {DEFAULT_PORT} 被其他程序占用（可能是 run.bat 的 https 服务），"
                        f"本实例已改用 {port}。")
        except Exception:
            pass
    log.info("webview starting (window will show)")
    # private_mode=False + 包内 storage：登录 Cookie 持久化（否则每次开应用都要重新登录）。
    # 注意：退出后立刻重启需等 WebView2 释放 profile 锁（约 2-3 秒），期间窗口可能
    # 创建失败——单实例 + 托盘退出场景的间隔通常足够
    webview.start(private_mode=False,
                  storage_path=os.path.join(_base, "data", "webview"))
    log.info("webview start() returned -- exiting")
    if server is not None:
        time.sleep(0.3)                           # 给 uvicorn 留出优雅关闭的间隙
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:                        # pythonw 无控制台：兜底弹窗，别静默死掉
        import traceback
        _alert("WebSSH 应用模式启动失败：" + traceback.format_exc()[-800:])
