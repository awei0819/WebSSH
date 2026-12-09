#!/usr/bin/env python3
"""
端到端测试：内置一个临时 paramiko SSH/SFTP 服务器（回显 shell + 临时目录 SFTP），
验证：手动连接终端、主机资产快捷连接、SFTP 列目录/上传/下载/删除、会话隔离。

运行： python test_e2e.py
"""
import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import time
from urllib.parse import quote

import httpx
import paramiko
import uvicorn
import websockets.sync.client as wsclient
from websockets.exceptions import ConnectionClosed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sys as _sys
_sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
# 数据目录隔离必须在 import main/core 之前：core 在导入时就读取 secret.key/auth.json。
# e2e 绝不触碰真实 data/（历史上测试后 rm -rf 清理曾误删用户真实主机数据）
os.environ["WEBSSH_DATA_DIR"] = tempfile.mkdtemp(prefix="webssh_e2e_data_")
os.environ["WEBSSH_LOG_DIR"] = tempfile.mkdtemp(prefix="webssh_e2e_log_")
import main as WebSSH      # 入口模块（src/main.py）
import core

PORT = 2222
DUMMY_KEY = paramiko.RSAKey.generate(2048)
import io as _io
_kio = _io.StringIO()
DUMMY_KEY.write_private_key(_kio)
DUMMY_KEY_PEM = _kio.getvalue()
USER, PASS = "tester", "secret"


# ---------------- SFTP 后端：映射到本地临时目录 ----------------
class DummySFTP(paramiko.SFTPServerInterface):
    root = None
    _open_lock = threading.Lock()   # 串行化 os.open（Windows 句柄竞争）

    def _real(self, path):
        root = os.path.realpath(self.root)
        real = os.path.realpath(os.path.join(root, path.lstrip("/")))
        if not (real == root or real.startswith(root + os.sep)):
            raise OSError(13, "permission denied")
        return real

    def _deny_check(self, path):
        """模拟 root 专属目录：路径中含 secret 段则返回权限不足（普通用户视角）"""
        if "secret" in path.replace("\\", "/").split("/"):
            raise OSError(13, "permission denied")

    def realpath(self, path):
        root = os.path.realpath(self.root)
        rel = os.path.relpath(self._real(path), root).replace(os.sep, "/")
        return "/" if rel == "." else "/" + rel

    def list_folder(self, path):
        try:
            self._deny_check(path)
            names = os.listdir(self._real(path))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        out = []
        for n in names:
            attr = paramiko.SFTPAttributes.from_stat(os.stat(os.path.join(self._real(path), n)))
            attr.filename = n
            out.append(attr)
        return out

    def stat(self, path):
        try:
            self._deny_check(path)
            return paramiko.SFTPAttributes.from_stat(os.stat(self._real(path)))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def lstat(self, path):
        return self.stat(path)

    def open(self, path, flags, attr):
        try:
            self._deny_check(path)
            flags |= getattr(os, "O_BINARY", 0)
            mode = getattr(attr, "st_mode", None) or 0o666
            with DummySFTP._open_lock:
                fd = os.open(self._real(path), flags, mode)
        except OSError as e:
            # 注意：paramiko 5.x 已移除 SFTPServer.from_oserror，这里用 convert_errno
            return paramiko.SFTPServer.convert_errno(e.errno)
        if flags & os.O_WRONLY:
            s = "ab" if flags & os.O_APPEND else "wb"
        elif flags & os.O_RDWR:
            s = "a+b" if flags & os.O_APPEND else "r+b"
        else:
            s = "rb"
        try:
            f = os.fdopen(fd, s)
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        h = paramiko.SFTPHandle(flags)
        h.readfile = f
        h.writefile = f
        return h

    def remove(self, path):
        try:
            os.remove(self._real(path))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        return paramiko.SFTP_OK

    def rmdir(self, path):
        try:
            os.rmdir(self._real(path))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        return paramiko.SFTP_OK

    def rename(self, oldpath, newpath):
        try:
            os.rename(self._real(oldpath), self._real(newpath))   # Windows 上目标存在会抛错，
        except OSError as e:                                      # 与"不许覆盖"的 SFTPv3 语义一致
            return paramiko.SFTPServer.convert_errno(e.errno)
        return paramiko.SFTP_OK

    def posix_rename(self, oldpath, newpath):
        # posix-rename@openssh.com 扩展：替换语义（本地 os.rename 在 POSIX 上即替换；
        # Windows 测试机上先删再改名模拟之）
        src, dst = self._real(oldpath), self._real(newpath)
        try:
            if os.name == "nt" and os.path.exists(dst):
                os.remove(dst)
            os.rename(src, dst)
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        return paramiko.SFTP_OK


def _send_all(channel, data: bytes):
    sent = 0
    while sent < len(data):
        n = channel.send(data[sent:])
        if not n:
            raise RuntimeError("channel closed")
        sent += n


class EchoSSHServer(paramiko.ServerInterface):
    """回显 shell：终端交互测试用"""

    def get_allowed_auths(self, username):
        return "password,publickey"

    def check_auth_publickey(self, username, key):
        return (paramiko.AUTH_SUCCESSFUL
                if username == USER and key.asbytes() == DUMMY_KEY.asbytes()
                else paramiko.AUTH_FAILED)

    def check_auth_password(self, username, password):
        return (paramiko.AUTH_SUCCESSFUL
                if (username == USER and password == PASS) else paramiko.AUTH_FAILED)

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_pty_request(self, *a):
        return True

    def check_channel_shell_request(self, channel):
        def run():
            channel.send("welcome to test\r\n$ ")
            while True:
                if channel.recv_ready():
                    d = channel.recv(4096)
                    if not d or b"exit" in d.lower():
                        break
                    if b"die" in d.lower():
                        channel.get_transport().close()   # 模拟远端异常掉线（直接断 TCP，无优雅关闭）
                        return
                    if b"burst" in d.lower():
                        for _ in range(128):
                            _send_all(channel, b"x" * 65536)
                        _send_all(channel, b"BURST_DONE")
                        continue
                    channel.send(d)
                else:
                    time.sleep(0.03)
            channel.close()
        threading.Thread(target=run, daemon=True).start()
        return True


def start_test_ssh_server(tmpdir, port=None):
    DummySFTP.root = tmpdir
    host_key = paramiko.RSAKey.generate(2048)
    ls = socket.socket()
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind(("127.0.0.1", port or PORT))
    ls.listen(5)

    def handle(conn):
        t = paramiko.Transport(conn)
        t.add_server_key(host_key)
        t.set_subsystem_handler("sftp", paramiko.SFTPServer, DummySFTP)
        try:
            t.start_server(server=EchoSSHServer())
        except Exception:
            t.close()
            return
        chan = t.accept(30)
        if chan is not None:
            while t.is_active():
                time.sleep(0.1)
        t.close()

    def loop():
        while True:
            conn, _ = ls.accept()
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    return host_key



# ---------------- 应用测试服务器（单事件循环，与生产一致） ----------------
APP_PORT = 8123
WS_BASE = f"ws://127.0.0.1:{APP_PORT}"


def start_app_server():
    config = uvicorn.Config(WebSSH.app, host="127.0.0.1", port=APP_PORT, log_level="error")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(60):
        if server.started:
            return
        time.sleep(0.1)
    raise RuntimeError("应用服务器启动失败")


def ws_open(cookie, origin=None):
    headers = {"Cookie": cookie} if cookie else {}
    if origin:
        headers["Origin"] = origin
    try:
        return wsclient.connect(WS_BASE + "/ws", additional_headers=headers)
    except TypeError:
        return wsclient.connect(WS_BASE + "/ws", extra_headers=headers)


def ws_close_code(cookie, origin=None):
    """连接后等服务器主动关闭，返回关闭码（连接未被关闭/异常断开则断言失败）"""
    w = ws_open(cookie, origin)
    try:
        try:
            m = w.recv(timeout=5)
            raise AssertionError(f"ws 应被关闭，却收到消息: {m}")
        except ConnectionClosed as e:
            assert e.rcvd is not None, f"异常断开（无关闭帧，浏览器视角 1006）: {e}"
            return e.rcvd.code
    finally:
        try:
            w.close()
        except Exception:
            pass


def recv_until(ws, typ, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        try:
            m = json.loads(ws.recv(timeout=max(0.1, end - time.time())))
        except TimeoutError:
            break
        if m.get("type") == typ:
            return m
        if m.get("type") == "error":
            raise AssertionError("ws error: " + m.get("message", ""))
    raise AssertionError("未等到消息类型 " + typ)


def collect_data(ws, needle, timeout=10):
    end = time.time() + timeout
    buf = ""
    while time.time() < end:
        try:
            m = json.loads(ws.recv(timeout=max(0.1, end - time.time())))
        except TimeoutError:
            break
        if m.get("type") == "data":
            buf += m.get("data", "")
            if needle in buf:
                return buf
        if m.get("type") in ("closed", "error"):
            break
    return buf


def login(base, user, password):
    with httpx.Client(base_url=base, verify=False, timeout=15) as cl:
        r = cl.post("/api/login", json={"user": user, "password": password})
        assert r.status_code == 200, (user, r.text)
        return "webssh_session=" + cl.cookies.get("webssh_session", "")


def assert_no_await_inside_sync_with():
    """静态守护：async 函数内，同步 with 块（threading.Lock 等）不得跨 await 持有。
    async with（asyncio.Lock/Semaphore）不受限；嵌套函数体内的 await 不属于本层执行流。
    与 ruff 互补：F821 抓未定义名称（stat_path 类事故），本条抓持锁跨 await（N1 类事故）。"""
    import ast
    here = os.path.dirname(os.path.abspath(__file__))
    mods = []
    for name in ("core.py", "ssh.py", "files.py", "main.py"):
        for rel in (name, os.path.join("src", name)):   # 兼容仓库布局与发布包平铺布局
            p = os.path.join(here, rel)
            if os.path.exists(p):
                mods.append((name, p))
                break

    def direct_awaits(with_node):          # 收集 with 块执行流上的 await（跳过嵌套函数）
        found, stack = [], list(ast.iter_child_nodes(with_node))
        while stack:
            n = stack.pop()
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(n, ast.Await):
                found.append(n.lineno)
            stack.extend(ast.iter_child_nodes(n))
        return found

    offenders = []
    for name, path in mods:
        tree = ast.parse(open(path, encoding="utf-8").read())
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.With):        # 只限同步 with；ast.AsyncWith 合法
                    lines = direct_awaits(node)
                    for ln in lines:
                        offenders.append(f"{name} {fn.name}() 行{ln}")
    assert not offenders, "同步 with 块内跨 await 持锁: " + "; ".join(offenders)


def assert_load_hosts_sanitizes():
    """静态守护：_load_hosts 的存量清洗循环（毒主机防线）不得在重构中丢失。
    判别器：函数体内唯一的 for 循环、loop.body 恰 4 条语句（owner 兜底 /
    旧单分组迁移 / 摘除旧字段 / 保留字组名摘除），且关键调用片段俱在。"""
    import ast
    here = os.path.dirname(os.path.abspath(__file__))
    path = None
    for rel in ("core.py", os.path.join("src", "core.py")):   # 兼容仓库与发布包布局
        p = os.path.join(here, rel)
        if os.path.exists(p):
            path = p
            break
    assert path, "找不到 core.py"
    tree = ast.parse(open(path, encoding="utf-8").read())
    fn = next((n for n in tree.body
               if isinstance(n, ast.FunctionDef) and n.name == "_load_hosts"), None)
    assert fn, "_load_hosts 函数不见了"
    loops = [n for n in ast.walk(fn) if isinstance(n, ast.For)]
    assert len(loops) == 1, f"_load_hosts 应恰有 1 个清洗循环，实际 {len(loops)}"
    body = loops[0].body
    assert len(body) == 4, f"清洗循环体应恰 4 条语句，实际 {len(body)}（防线疑被改动）"
    dump = ast.dump(loops[0])
    for frag in ("attr='setdefault'", "value='owner'", "value='groups'",
                 "attr='pop'", "value='group'", "id='_GROUP_RESERVED'"):
        assert frag in dump, f"清洗循环缺少关键片段：{frag}"


def main():
    def watchdog():
        time.sleep(120)
        print("TIMEOUT: 测试卡死")
        os._exit(1)
    threading.Thread(target=watchdog, daemon=True).start()

    assert_no_await_inside_sync_with()
    print("0) 静态守护：无跨 await 持锁     OK")
    assert_load_hosts_sanitizes()
    print("0) 静态守护：清洗循环完整       OK")
    # 隔离守护：数据目录必须落在临时区（防止未来改动让 e2e 又碰真实 data/）
    assert core.DATA_DIR == os.environ["WEBSSH_DATA_DIR"] and "webssh_e2e_data_" in core.DATA_DIR
    print("0) 数据目录隔离               OK")

    tmpdir = tempfile.mkdtemp(prefix="webssh_e2e_")
    os.makedirs(os.path.join(tmpdir, "子目录"))
    start_test_ssh_server(tmpdir)
    start_app_server()
    time.sleep(0.3)
    BASE = f"http://127.0.0.1:{APP_PORT}"
    admin_ck = login(BASE, "admin", "Admin#1234")
    hid = None
    c = httpx.Client(base_url=BASE, verify=False, timeout=60, headers={"Cookie": admin_ck})

    try:
        # ===== 0) 登录认证 =====
        with httpx.Client(base_url=BASE, verify=False) as c0:
            assert c0.get("/api/hosts").status_code == 401
            assert c0.get("/api/files?token=x").status_code == 401
            assert c0.post("/api/login", json={"user": "admin", "password": "wrong"}).status_code == 401
        assert c.get("/api/hosts").status_code == 200
        print("0) 登录认证 OK")

        # ===== 1) 手动连接 + 终端回显 =====
        with ws_open(admin_ck) as ws:
            ws.send(json.dumps({"type": "connect", "host": "127.0.0.1", "port": PORT,
                                "username": USER, "password": PASS, "trust_host_key": True}))
            m = recv_until(ws, "connected")
            tk1 = m["token"]
            assert f"{USER}@127.0.0.1" in m["label"]
            ws.send(json.dumps({"type": "input", "data": "hello-e2e"}))
            seen = collect_data(ws, "hello-e2e")
            assert "hello-e2e" in seen and "welcome" in seen, seen[:80]
            print("1) 手动连接 + 终端回显        OK")
        assert c.get(f"/api/files?token={tk1}&path=.").status_code == 409
        print("   断开后 token 失效(409)       OK")

        # ===== 2) 主机快捷连接 =====
        r = c.post("/api/hosts", json={"name": "e2e测试机", "host": "127.0.0.1", "port": PORT,
                                       "username": USER, "password": PASS, "trust": True})
        assert r.status_code == 201, r.text
        hid = r.json()["id"]

        # ===== 2.3) TOFU + 私钥（趁第一台服务器健康时测） =====
        _kh = core.KNOWN_HOSTS
        if os.path.exists(_kh):
            os.remove(_kh)
        with ws_open(admin_ck) as ws:
            ws.send(json.dumps({"type": "connect", "host": "127.0.0.1", "port": PORT,
                                "username": USER, "password": PASS, "trust_host_key": False}))
            m = recv_until(ws, "error")
            assert "主机密钥校验失败" in m.get("message", ""), m
        with ws_open(admin_ck) as ws:
            ws.send(json.dumps({"type": "connect", "host": "127.0.0.1", "port": PORT,
                                "username": USER, "key": DUMMY_KEY_PEM, "trust_host_key": True}))
            recv_until(ws, "connected")
        print("2.3) TOFU 拒绝/私钥认证        OK")

        # ===== 2.5) 主机拖拽排序持久化 =====
        hid2 = c.post("/api/hosts", json={"name": "e2e-B机", "host": "127.0.0.1", "port": PORT,
                                          "username": USER, "password": PASS}).json()["id"]
        ids0 = [h["id"] for h in c.get("/api/hosts").json()]
        assert set(ids0) == {hid, hid2}
        r = c.put("/api/hosts/order", json={"ids": list(reversed(ids0))})
        assert r.status_code == 200, r.text
        assert [h["id"] for h in c.get("/api/hosts").json()] == list(reversed(ids0))
        assert c.put("/api/hosts/order", json={"ids": ["nonexistent"]}).status_code == 404
        # 子集排序：子集置前 + 其余保持原相对顺序缀后（分组视图内拖拽的后端语义）
        ids = [h["id"] for h in c.get("/api/hosts").json()]
        assert c.put("/api/hosts/order", json={"ids": [ids[1]]}).status_code == 200
        assert [h["id"] for h in c.get("/api/hosts").json()] == [ids[1], ids[0]]
        c.put("/api/hosts/order", json={"ids": ids})           # 恢复
        print("2.5) 主机拖拽排序持久化      OK")

        # ===== 2.7) 主机分组（多归属）/收藏/重命名 =====
        assert c.post("/api/groups", json={"name": "g1"}).status_code == 201
        assert c.post("/api/groups", json={"name": "g1"}).status_code == 400      # 重名
        assert c.post("/api/groups", json={"name": "fav"}).status_code == 400     # 保留字
        assert c.post("/api/groups", json={"name": "*"}).status_code == 400
        assert c.get("/api/groups").json() == ["g1"]
        hid3 = c.post("/api/hosts", json={"name": "e2e-C机", "host": "127.0.0.1", "port": PORT,
                                          "username": USER, "password": PASS,
                                          "group": "g1"}).json()["id"]            # 旧单值字段兼容
        got = {h["id"]: h for h in c.get("/api/hosts").json()}
        assert got[hid3]["groups"] == ["g1"]
        assert c.post("/api/hosts", json={"name": "bad", "host": "127.0.0.1", "port": PORT,
                                          "username": USER, "password": PASS,
                                          "groups": ["无此组"]}).status_code == 400
        # 多归属：同主机入两个组
        assert c.post("/api/groups", json={"name": "g2"}).status_code == 201
        r = c.put(f"/api/hosts/{hid3}", json={"name": "e2e-C机", "host": "127.0.0.1", "port": PORT,
                                             "username": USER, "groups": ["g1", "g2"]})
        assert r.json()["groups"] == ["g1", "g2"], r.text
        # 删组 → 仅从归属列表移除该组
        assert c.delete("/api/groups/g1").status_code == 200
        got = {h["id"]: h for h in c.get("/api/hosts").json()}
        assert got[hid3]["groups"] == ["g2"]
        # 收藏：赋值/取消往返（groups 原样带回，凭据留空沿用）
        r = c.put(f"/api/hosts/{hid3}", json={"name": "e2e-C机", "host": "127.0.0.1", "port": PORT,
                                             "username": USER, "groups": ["g2"], "fav": True})
        assert r.status_code == 200 and r.json()["fav"] is True, r.text
        r = c.put(f"/api/hosts/{hid3}", json={"name": "e2e-C机", "host": "127.0.0.1", "port": PORT,
                                             "username": USER, "groups": ["g2"], "fav": False})
        assert r.json()["fav"] is False
        # 重命名：组名与成员归属同步更新（保留字拒绝）
        assert c.put("/api/groups/g2", json={"name": "*"}).status_code == 400
        assert c.put("/api/groups/g2", json={"name": "g3"}).status_code == 200
        assert c.get("/api/groups").json() == ["g3"]
        got = {h["id"]: h for h in c.get("/api/hosts").json()}
        assert got[hid3]["groups"] == ["g3"]
        assert c.put("/api/groups/g3", json={"name": "g3"}).status_code == 200    # 同名幂等
        assert c.put("/api/groups/no-such", json={"name": "gX"}).status_code == 404
        c.delete("/api/groups/g3")
        print("2.7) 主机分组(多归属)/收藏/重命名 OK")

        # ===== 2.8) 主机名唯一（用户内）/ IP 合法性 / 同 IP 多名 =====
        hb = {"host": "127.0.0.1", "port": PORT, "username": USER, "password": PASS}
        assert c.post("/api/hosts", json={**hb, "name": "e2e测试机"}).status_code == 400   # 重名
        r = c.post("/api/hosts", json={**hb, "name": "同IP机"})                             # 同 IP 不同名
        assert r.status_code == 201, r.text
        hid4 = r.json()["id"]
        assert c.post("/api/hosts", json={**hb, "host": "999.1.1.1", "name": "x1"}).status_code == 400
        assert c.post("/api/hosts", json={**hb, "host": "a..b", "name": "x2"}).status_code == 400
        assert c.post("/api/hosts", json={**hb, "host": "web.example.com", "name": "域名机"}).status_code == 201
        hid5 = c.post("/api/hosts", json={**hb, "host": "::1", "name": "v6机"}).json()["id"]
        assert c.put(f"/api/hosts/{hid4}", json={**hb, "name": "e2e测试机"}).status_code == 400  # 改名撞车
        for _hid in (hid4, hid5):
            c.delete(f"/api/hosts/{_hid}")
        hosts_left = [h["name"] for h in c.get("/api/hosts").json()]
        for nm in ("域名机", "同IP机", "v6机"):
            if nm in hosts_left:
                c.delete(f"/api/hosts/{[h['id'] for h in c.get('/api/hosts').json() if h['name'] == nm][0]}")
        print("2.8) 主机名唯一/IP 合法校验    OK")
        with ws_open(admin_ck) as ws:
            ws.send(json.dumps({"type": "connect", "host_id": hid}))
            m = recv_until(ws, "connected")
            tk = m["token"]
            assert "e2e测试机" in m["label"]
            print("2) 主机快捷连接(仅传 host_id) OK")

            # ===== 3) SFTP：列目录 / 上传 / 下载 / 删除 =====
            q = f"token={tk}"
            r = c.get(f"/api/files?{q}&path=.")
            assert r.status_code == 200, r.text
            base = r.json()["path"]
            names = [e["name"] for e in r.json()["entries"]]
            assert "子目录" in names
            assert any(e["is_dir"] and e["name"] == "子目录" for e in r.json()["entries"])

            # 上传协议助手：prepare → part* → commit（断点残片 + 顺序提交 + 原子改名）
            def up_prepare(tid, name, total, conflict="overwrite", expect=200, path=None):
                r = c.post(f"/api/upload/prepare?{q}&path={quote(path or base)}&name={quote(name)}"
                           f"&tid={tid}&total={total}&conflict={conflict}")
                assert r.status_code == expect, (name, r.status_code, r.text)
                return r.json()

            def up_part(tid, offset, chunk, expect=200):
                r = c.put(f"/api/upload/part?{q}&tid={tid}&offset={offset}", content=chunk)
                assert r.status_code == expect, (tid, offset, r.status_code, r.text)
                return r.json()

            def up_commit(tid, conflict="overwrite", expect=200):
                r = c.post(f"/api/upload/commit?{q}&tid={tid}&conflict={conflict}")
                assert r.status_code == expect, r.text
                return r.json()

            def remote_list():
                return {e["name"] for e in c.get(f"/api/files?{q}&path={quote(base)}").json()["entries"]}

            content = "你好 webssh，e2e 上传内容 12345".encode()
            assert up_prepare("e2e-demo", "demo.txt", len(content)) == {"state": "ready", "committed": 0}
            r = up_part("e2e-demo", 0, content)
            assert r["committed"] == len(content), r
            assert up_commit("e2e-demo") == {"state": "completed", "name": "demo.txt"}
            assert ".demo.txt.webssh-e2e-demo.part" not in remote_list()   # 残片已随提交消失

            r = c.get(f"/api/files?{q}&path={quote(base)}")
            entry = next(e for e in r.json()["entries"] if e["name"] == "demo.txt")
            assert entry["size"] == len(content)

            # 下载预检：存在（回大小）/ 不存在（不报错）
            r = c.get(f"/api/stat?{q}&path={quote(base + '/demo.txt')}")
            assert r.status_code == 200 and r.json()["exists"] is True, r.text
            assert r.json()["size"] == len(content)
            r = c.get(f"/api/stat?{q}&path={quote(base + '/no_such_file')}")
            assert r.status_code == 200 and r.json()["exists"] is False

            r = c.get(f"/api/download?{q}&path={quote(base + '/demo.txt')}")
            assert r.status_code == 200 and r.content == content
            assert "demo.txt" in r.headers["content-disposition"]

            r = c.delete(f"/api/files?{q}&path={quote(base + '/demo.txt')}")
            assert r.status_code == 200
            assert "demo.txt" not in remote_list()

            up_prepare("e2e-evil", "../evil", 1, expect=400)
            # 目录不可写（路径含 secret 段）：prepare 建残片即 403，目标文件不可能被碰
            up_prepare("e2e-secret", "x.txt", 1, path=base + "/secret", expect=403)
            print("3) SFTP 列表/上传/下载/删除   OK")

            # ===== 3.5) 断点续传协议：乱序拒绝 / 断点接管 / 幂等重发 / 冲突策略 / 覆盖回归 =====
            data = os.urandom(3 * 1024 * 1024)
            part = 1 << 20
            tid = "e2e-big"
            up_prepare(tid, "big.bin", len(data))
            up_part(tid, 2 * part, data[2 * part:], expect=400)          # 乱序：committed=0
            up_part(tid, 0, b"x" * (len(data) + 2048), expect=400)       # 越界：CL 前置拦截
            up_part(tid, 0, data[:part])
            up_part(tid, part, data[part:2 * part])
            r = up_commit(tid)                                           # 不完整提交：返回断点而非报错
            assert r["state"] == "incomplete" and r["committed"] == 2 * part, r
            r = up_part(tid, 0, data[:part])                             # 幂等重发：原样 → dup 放行
            assert r.get("dup") is True and r["committed"] == 2 * part, r
            up_part(tid, 0, b"W" * part, expect=400)                     # 重发但内容被篡改 → 拒绝
            r = up_prepare(tid, "big.bin", len(data))                    # 断点接管：同 tid 重 prepare
            assert r == {"state": "ready", "committed": 2 * part}, r
            up_part(tid, 2 * part, data[2 * part:])
            r = up_prepare(tid, "big.bin", len(data))                    # 二次 prepare：复用已注册
            assert r == {"state": "ready", "committed": len(data)}, r    # 记录而非重置（防锁被换）
            assert up_commit(tid)["state"] == "completed"
            r = c.get(f"/api/download?{q}&path={quote(base + '/big.bin')}")
            assert r.status_code == 200 and r.content == data

            # 空文件：0 片直接提交
            up_prepare("e2e-empty", "empty.txt", 0)
            assert up_commit("e2e-empty")["state"] == "completed"
            assert c.get(f"/api/download?{q}&path={quote(base + '/empty.txt')}").content == b""

            # 同名冲突策略：ask → conflict 态；skip → 跳过；keep_both → 自动改名 big.bin(1)
            assert up_prepare("e2e-ask", "big.bin", 5, conflict="ask")["state"] == "conflict"
            assert up_prepare("e2e-sk", "big.bin", 5, conflict="skip")["state"] == "skipped"
            up_prepare("e2e-kb", "big.bin", 5, conflict="keep_both")
            up_part("e2e-kb", 0, b"12345")
            r = up_commit("e2e-kb", conflict="keep_both")
            assert r == {"state": "completed", "name": "big(1).bin"}, r

            # 短文件覆盖（回归）：1MB 旧文件被 100KB 新文件覆盖，绝无尾巴残留
            big_old = os.urandom(1024 * 1024)
            up_prepare("e2e-tail", "tail.bin", len(big_old))
            up_part("e2e-tail", 0, big_old)
            assert up_commit("e2e-tail")["state"] == "completed"
            small_new = os.urandom(100 * 1024)
            up_prepare("e2e-tail2", "tail.bin", len(small_new))
            up_part("e2e-tail2", 0, small_new)
            assert up_commit("e2e-tail2")["state"] == "completed"
            assert c.get(f"/api/download?{q}&path={quote(base + '/tail.bin')}").content == small_new

            # 并发双发同片：服务端锁串行化，先写后 dup 校验，双双成功且内容正确
            small = os.urandom(256 * 1024)
            errs = []

            def up_thread(off, chunk):
                try:
                    rr = c.put(f"/api/upload/part?{q}&tid=e2e-conc&offset={off}", content=chunk)
                    if rr.status_code != 200 or rr.json()["committed"] != len(small):
                        errs.append((off, rr.status_code, rr.text))
                except Exception as e:
                    errs.append((off, repr(e)))

            up_prepare("e2e-conc", "conc.bin", len(small))
            ths = [threading.Thread(target=up_thread, args=(0, small)) for _ in range(2)]
            [t.start() for t in ths]
            [t.join() for t in ths]
            assert not errs, errs
            assert up_commit("e2e-conc")["state"] == "completed"
            assert c.get(f"/api/download?{q}&path={quote(base + '/conc.bin')}").content == small

            # 残片被外部改大（超出 total）→ commit 明确 400，绝不 incomplete（防前端死循环）
            up_prepare("e2e-over", "over.bin", 10)
            up_part("e2e-over", 0, b"0123456789")
            with open(os.path.join(tmpdir, ".over.bin.webssh-e2e-over.part"), "ab") as fh:
                fh.write(b"garbage")
            up_commit("e2e-over", expect=400)
            c.post(f"/api/upload/cancel?{q}&tid=e2e-over&discard=true")

            # 取消弃片；未知 tid → 404（前端据此重 prepare 恢复断点）
            up_prepare("e2e-cc", "cc.bin", 10)
            up_part("e2e-cc", 0, b"0123456789")
            assert c.post(f"/api/upload/cancel?{q}&tid=e2e-cc&discard=true").json()["state"] == "cancelled"
            assert ".cc.bin.webssh-e2e-cc.part" not in remote_list()
            up_part("e2e-nosuch", 0, b"x", expect=404)
            print("3.5) 断点续传/冲突策略/覆盖回归 OK")

        # ===== 4) 认证失败错误回传 =====
        with ws_open(admin_ck) as ws:
            ws.send(json.dumps({"type": "connect", "host": "127.0.0.1", "port": PORT,
                                "username": USER, "password": "wrong", "trust_host_key": True}))
            m = recv_until(ws, "error")
            assert "Auth" in m.get("message", ""), m
        # 手动连接非法地址：与创建主机同一套规则
        with ws_open(admin_ck) as ws:
            ws.send(json.dumps({"type": "connect", "host": "999.1.1.1", "port": PORT,
                                "username": USER, "password": PASS, "trust_host_key": True}))
            m = recv_until(ws, "error")
            assert "地址不合法" in m.get("message", ""), m
        print("4) 认证失败/非法地址错误回传 OK")

        # ===== 5) 多用户 =====
        assert c.post("/api/users", json={"user": "u1", "password": "User#12345"}).status_code == 201
        u1_ck = login(BASE, "u1", "User#12345")
        cu = httpx.Client(base_url=BASE, verify=False, timeout=60,
                          headers={"Cookie": u1_ck})
        assert cu.get("/api/me").json() == {"user": "u1", "admin": False}
        assert cu.get("/api/users").status_code == 403
        assert cu.get("/api/hosts").json() == []
        with ws_open(u1_ck) as ws:
            ws.send(json.dumps({"type": "connect", "host_id": hid}))
            m = recv_until(ws, "error")
            assert "不存在" in m.get("message", ""), m
        r = cu.post("/api/hosts",
                    json={"name": "u1机", "host": "127.0.0.1", "port": PORT,
                    "username": USER, "password": PASS})
        assert r.status_code == 201, r.text
        u1hid = r.json()["id"]
        assert "u1机" not in [h["name"] for h in c.get("/api/hosts").json()]
        with ws_open(u1_ck) as ws:
            ws.send(json.dumps({"type": "connect", "host_id": u1hid}))
            recv_until(ws, "connected")
            print("5) 多用户隔离/越权防护        OK")

            # ===== 5.5) 删除用户 → 其活跃终端被强制断开 + 登录态作废 =====
            # （回归：Session.close 曾是 async def 被同步调用，连接实际关不掉）
            assert c.delete("/api/users/u1").status_code == 200
            recv_until(ws, "closed")
            assert cu.get("/api/me").status_code == 401    # 该用户全部 Cookie 立即作废
            print("5.5) 删除用户踢线+登录态作废  OK")

        # ===== 5.7) 改密×应急重置竞态：管理员的重置不能被持旧密码者覆盖 =====
        # （回归：is not rec 身份检查对"原地改 dict"失明——用可控窗口把改密请求
        #   按在旧密码哈希阶段，期间管理员重置，断言改密 409 且重置密码生效）
        assert c.post("/api/users", json={"user": "u2", "password": "RaceOld#123"}).status_code == 201
        u2_ck = login(BASE, "u2", "RaceOld#123")
        _orig_hash, _entered, _release = core._hash_pw_async, threading.Event(), threading.Event()

        async def _slow_hash(password, salt):
            if password == "RaceOld#123":        # 只拦攻击者的旧密码校验哈希
                _entered.set()
                while not _release.is_set():
                    await asyncio.sleep(0.02)
            return await _orig_hash(password, salt)

        core._hash_pw_async = _slow_hash
        try:
            result = {}

            def _change():
                with httpx.Client(base_url=BASE, timeout=30, headers={"Cookie": u2_ck}) as cl:
                    result["r"] = cl.put("/api/me/password", json={
                        "old_password": "RaceOld#123", "new_password": "Evil#Attacker9"})

            th = threading.Thread(target=_change)
            th.start()
            assert _entered.wait(5), "改密请求未进入哈希阶段"
            assert c.put("/api/users/u2/password",
                         json={"new_password": "AdminReset#777"}).status_code == 200
            _release.set()
            th.join(20)
            assert result["r"].status_code == 409, result["r"].text
        finally:
            core._hash_pw_async = _orig_hash
            _release.set()
        login(BASE, "u2", "AdminReset#777")               # 重置的密码生效
        with httpx.Client(base_url=BASE, timeout=15) as cl:
            assert cl.post("/api/login", json={"user": "u2",
                            "password": "Evil#Attacker9"}).status_code == 401
        c.delete("/api/users/u2")
        print("5.7) 改密×应急重置竞态守卫     OK")

        # ===== 6) WS 关闭码：未登录 4401 / 跨站 Origin 4403 =====
        # （accept 后 close 才能把码送到浏览器；握手前 close 会被转成 HTTP 403 → 1006）
        assert ws_close_code(None) == 4401
        assert ws_close_code(admin_ck, origin="http://evil.example") == 4403
        print("6) 未登录/跨站 WS 关闭码 4401/4403 OK")

        # ===== 7) 远端断开通知：优雅退出 / TCP 直接断都应送达 closed =====
        # （回归：asyncssh 的会话关闭钩子是 connection_lost；此前误用 paramiko 时代的
        #   session_closed(status, msg)——asyncssh 从不调用该名字，断连后终端无提示冻结）
        for cmd, desc in (("exit", "优雅退出"), ("die", "异常掉线")):
            with ws_open(admin_ck) as ws:
                ws.send(json.dumps({"type": "connect", "host": "127.0.0.1", "port": PORT,
                                    "username": USER, "password": PASS, "trust_host_key": True}))
                recv_until(ws, "connected")
                ws.send(json.dumps({"type": "input", "data": cmd}))
                recv_until(ws, "closed")
            print(f"7) 远端{desc}送达 closed        OK")


        # ===== 后半段（Linux 全跑，Windows 跳过 SSH 节） =====
        if sys.platform == "win32":
            print("9-12/8) Windows TCP 限制，跳过 SSH 节（Linux 全绿）")
            # 11/12 无需 SSH，Windows 也跑
            from ssh import ensure_selfsigned_cert
            cert_p, key_p = ensure_selfsigned_cert()
            assert os.path.exists(cert_p) and os.path.exists(key_p)
            assert ensure_selfsigned_cert() == (cert_p, key_p)
            print("11) 自签证书生成与复用          OK")
            try:
                core.dec("Z2FyYmFnZQ==")
                raise AssertionError()
            except ValueError:
                pass
            print("12) 解密失败提示                OK")
        else:
            # section 7 die 杀了传输层，起第二台继续（Linux 无 TCP 限制，换端口避开旧监听）
            start_test_ssh_server(tempfile.mkdtemp(prefix="webssh_late_"), port=2226)
            time.sleep(0.5)
            kh = os.path.join(os.environ["WEBSSH_DATA_DIR"], "kh2")
            core.KNOWN_HOSTS = kh
            if os.path.exists(kh):
                os.remove(kh)

            # 11) 证书
            from ssh import ensure_selfsigned_cert
            cert_p, key_p = ensure_selfsigned_cert()
            assert os.path.exists(cert_p) and os.path.exists(key_p)
            from cryptography import x509 as _x509
            with open(cert_p, "rb") as f:
                _cert = _x509.load_pem_x509_certificate(f.read())
            _san = _cert.extensions.get_extension_for_class(_x509.SubjectAlternativeName).value
            assert any(g.value == "localhost" for g in _san)
            assert ensure_selfsigned_cert() == (cert_p, key_p)
            print("11) 自签证书生成与复用          OK")

            # 12) 锁定 + 解密
            with httpx.Client(base_url=BASE, verify=False, timeout=15) as bad:
                for _ in range(4):
                    assert bad.post("/api/login", json={"user": "nouser", "password": "x"}).status_code in (401, 429)
                r = bad.post("/api/login", json={"user": "admin", "password": "Admin#1234"})
                assert r.status_code == 429, r.text
            try:
                core.dec("Z2FyYmFnZQ==")
                raise AssertionError()
            except ValueError:
                pass
            print("12) 登录锁定/解密失败提示        OK")

            # 8) 洪峰
            with ws_open(admin_ck) as ws:
                ws.send(json.dumps({"type": "connect", "host": "127.0.0.1", "port": 2226,
                                    "username": USER, "password": PASS, "trust_host_key": True}))
                recv_until(ws, "connected")
                got = 0
                while got == 0:
                    m = json.loads(ws.recv(timeout=10))
                    got += len(m.get("data", ""))
                banner = got
                BURST = 128 * 65536
                tail = ""
                ws.send(json.dumps({"type": "input", "data": "burst"}))
                t0 = time.time()
                while not tail.endswith("BURST_DONE") and time.time() - t0 < 90:
                    m = json.loads(ws.recv(timeout=15))
                    if m["type"] == "closed":
                        raise AssertionError("洪峰中断连")
                    if m["type"] == "data":
                        got += len(m["data"])
                        tail = (tail + m["data"])[-32:]
                assert got == banner + BURST + len("BURST_DONE"), (got, banner + BURST)
            print("8) 洪峰(8MB)背压与零丢失      OK")

        print("")
        print("全部 E2E 测试通过 (all green)")   # 纯 ASCII：GBK 控制台打不出 emoji 会在此崩掉
    finally:
        for _hid in (hid, locals().get("hid2"), locals().get("hid3")):
            if _hid:
                try:
                    c.delete(f"/api/hosts/{_hid}")
                except Exception:
                    pass
        try:
            c.delete("/api/users/u1")
        except Exception:
            pass
        with core._STORE_LOCK:
            core._save_hosts([h for h in core._load_hosts() if h.get("owner") != "u1"])


if __name__ == "__main__":
    main()
