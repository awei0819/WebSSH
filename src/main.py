#!/usr/bin/env python3
"""
WebSSH —— 好用且安全的网页版 Shell 连接工具

入口：装配应用（路由/中间件/页面），业务实现见 src/ 下各模块。
    src/core.py   配置、凭据加密、认证/用户体系、主机资产存储
    src/ssh.py    asyncssh 连接、会话管理、WebSocket 终端
    src/files.py  SFTP 文件接口
    src/page.py   前端页面

依赖：
    pip install -r requirements.txt
运行：
    python src/main.py            # 默认 https://0.0.0.0:8089
    python src/main.py --no-tls   # 回退 http
    绑定地址/端口：环境变量 WEBSSH_HOST / WEBSSH_PORT（run.bat / run.sh 已内置可改）
"""
import asyncio
import os
import sys
import threading
import webbrowser
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response

from core import VERSION, install_security_headers, setup_logging
from core import router as core_router
from ssh import router as ssh_router
from files import router as files_router
from page import HTML
import core    # 启动横幅打印 core.DATA_DIR

setup_logging()   # 运行时日志（logs/app.log 按天滚动保留 7 天；uvicorn 日志一并路由）

# 前端第三方库（xterm）随包离线提供。曾走 jsdelivr CDN：国内网络常不可达，
# 库加载失败时登录/连接一切正常（标签还是绿的）但终端区域一片黑——故全部本地化，
# 不再有任何外链依赖
_VENDOR_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
_VENDOR_ROUTES = {
    "xterm.css": "text/css; charset=utf-8",
    "xterm.js": "application/javascript; charset=utf-8",
    "xterm-fit.js": "application/javascript; charset=utf-8",
}
_VENDOR_CACHE = {}
for _name, _mime in _VENDOR_ROUTES.items():
    with open(os.path.join(_VENDOR_DIR, _name), "rb") as _f:
        _VENDOR_CACHE[_name] = (_mime, _f.read())


def _loop_exc_filter(loop, context):
    """Windows Proactor 事件循环的已知噪音过滤：连接被对端 RST（典型：浏览器刷新
    中止在途请求/保活连接）时，_ProactorBasePipeTransport._call_connection_lost
    内部对已重置 socket 做 shutdown 会抛 ConnectionResetError——功能无影响的
    CPython 老问题，但日志很吵。此处仅静默该类回调异常，其余走默认处理照常上报。"""
    if isinstance(context.get("exception"), ConnectionResetError):
        return
    loop.default_exception_handler(context)


@asynccontextmanager
async def _lifespan(app):
    asyncio.get_running_loop().set_exception_handler(_loop_exc_filter)
    yield


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)
install_security_headers(app)
app.include_router(core_router)
app.include_router(ssh_router)
app.include_router(files_router)


@app.get("/vendor/{name}")
async def vendor_asset(name: str):
    """离线静态库（白名单 + 启动时读入内存；与页面 HTML 同级的公开资产，无鉴权）"""
    item = _VENDOR_CACHE.get(name)
    if item is None:
        raise HTTPException(404)
    mime, data = item
    return Response(data, media_type=mime)


@app.get("/")
async def index():
    return HTMLResponse(HTML)


if __name__ == "__main__":
    # 地址与端口由启动脚本（run.bat / run.sh）经环境变量下发，便于按机调整；
    # 直接 python src/main.py 运行时取默认 0.0.0.0:8089
    HOST = os.environ.get("WEBSSH_HOST", "0.0.0.0")
    try:
        PORT = int(os.environ.get("WEBSSH_PORT", "8089"))
    except ValueError:
        PORT = 8089
    USE_TLS = "--no-tls" not in sys.argv   # 默认 HTTPS，加 --no-tls 回退 HTTP
    ssl_kw = {}
    if USE_TLS:
        from ssh import ensure_selfsigned_cert
        cert_p, key_p = ensure_selfsigned_cert()
        ssl_kw = {"ssl_certfile": cert_p, "ssl_keyfile": key_p}
        print(f"HTTPS 证书： {cert_p}（自签，浏览器首次访问需手动信任）")
    scheme = "https" if USE_TLS else "http"
    threading.Timer(1.2, lambda: webbrowser.open(f"{scheme}://127.0.0.1:{PORT}/")).start()
    print(f"WebSSH {VERSION} 启动中： {scheme}://127.0.0.1:{PORT}/（已监听 {HOST}，局域网可通过 {scheme}://<本机IP>:{PORT} 访问）")
    print(f"默认管理员： admin / Admin#1234（加盐哈希存于 data/auth.json，用户管理在设置里）")
    print(f"数据目录： {core.DATA_DIR}   启动参数： --no-tls 可回退 HTTP")
    print("若浏览器未自动打开，请手动访问上面的地址。按 Ctrl+C 退出。")
    uvicorn.run(app, host=HOST, port=PORT, log_level="info", server_header=False,
                log_config=None,   # 交由 core.setup_logging 统一接管：访问/错误日志入文件，
                **ssl_kw)          # 控制台仍只显示 WARNING 以上（handler 分级）
