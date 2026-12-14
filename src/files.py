"""SFTP 文件接口：列表 / 预检 / 下载 / 断点续传上传 / 删除"""
import asyncio
import logging
import posixpath
import stat as stat_mod

import asyncssh
from asyncssh.sftp import FX_PERMISSION_DENIED
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.requests import ClientDisconnect
from urllib.parse import quote

from ssh import _get_session, _sanitize_name
from core import require_auth, _need_user

router = APIRouter()

# 连接级失败（SSH 通道已关，如网络中断/keepalive 超时后）：一律 409"会话已断开"。
# 不做区分的话会被下面的 SFTPError 分支误映射成 404"路径不存在"——文件面板
# 因此把断连显示成红色"无效路径"，且刷新（静默失败）也看不出真实原因
log = logging.getLogger("webssh.files")


def _conn_down():
    return HTTPException(409, "会话已断开（SSH 连接已丢失），请重新连接后再试")


# 连接级异常：通道已关后再发请求（NoConnection）与在途请求因对端关闭而失败
#（ConnectionLost，实测远端 SFTP 崩溃时在途 write 抛的就是它）——都不是路径/权限问题
_CONN_EXCS = (asyncssh.SFTPNoConnection, asyncssh.sftp.SFTPConnectionLost)


@router.get("/api/files")
async def list_files(request: Request, token: str, path: str = ".", _: None = Depends(require_auth)):
    sess = _get_session(token, user=_need_user(request))
    try:
        sftp = await sess.get_sftp()
        p = await sftp.realpath(path or ".")
        attrs = await sftp.readdir(p)
    except _CONN_EXCS:
        raise _conn_down()
    except asyncssh.SFTPError as e:
        if e.code == FX_PERMISSION_DENIED:            # 与"路径不存在"区分开
            raise HTTPException(403, "权限不足")
        raise HTTPException(404, "路径不存在")
    entries = []
    for a in attrs:
        if a.filename in (".", ".."):
            continue
        entries.append({
            "name": a.filename,
            "is_dir": stat_mod.S_ISDIR(a.attrs.permissions or 0),
            "size": int(a.attrs.size or 0),
            "mtime": int(a.attrs.mtime or 0),
        })
    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    # 当前路径所在文件系统的空间状态（statvfs 扩展，服务器不支持则为 null）
    vfs = None
    try:
        v = await sftp.statvfs(p)
        unit = v.f_frsize or v.f_bsize or 1
        total = v.f_blocks * unit
        free = v.f_bfree * unit
        vfs = {"total": total, "free": free, "used": total - free,
               "percent": round((total - free) / total * 100, 1) if total else 0.0}
    except Exception:
        pass
    return {"path": p, "entries": entries, "vfs": vfs}


@router.get("/api/stat")
async def stat_path(request: Request, token: str, path: str, _: None = Depends(require_auth)):
    """下载前预检：文件是否还存在（服务器上可能已被删除）"""
    sess = _get_session(token, user=_need_user(request))
    try:
        sftp = await sess.get_sftp()
        st = await sftp.stat(path)
    except _CONN_EXCS:
        raise _conn_down()
    except asyncssh.SFTPError:
        return {"exists": False}
    return {"exists": True, "is_dir": stat_mod.S_ISDIR(st.permissions or 0),
            "size": int(st.size or 0)}


# ---------- 大文件传输调优参数（asyncssh 原生流水线） ----------
# 局域网/低延迟：大块 + 中并发（1MB×32 = 32MB 在途窗口）
# 广域网/高延迟可调小 DL_BLOCK 至 ~256KB 并调大 DL_AHEAD 至 64
DL_BLOCK = 1 << 20        # 读块 1MB
DL_AHEAD = 16             # 预取深度（未决读请求窗口）
UP_BUF = 1 << 20          # 上传聚合写缓冲 1MB（HTTP 请求体的攒批粒度）
UP_AHEAD = 8              # 写流水线未决窗口
# SFTP 单条写报文的负载上限：OpenSSH sftp-server 有 SFTP_MAX_MSG_LENGTH=256KB 硬限制，
# 超限即 fatal "bad message" 退出（实测 1MB 块必死、paramiko 假服务器不设限所以 e2e 测不出）。
# block_size 是 asyncssh 每条 WRITE 报文的负载大小，128KB 留足余量；吞吐靠 UP_AHEAD 流水线补
UP_BLK = 128 * 1024


@router.get("/api/download")
async def download_file(request: Request, token: str, path: str, _: None = Depends(require_auth)):
    sess = _get_session(token, user=_need_user(request))
    try:
        sftp = await sess.get_sftp()
        st = await sftp.stat(path)
        if stat_mod.S_ISDIR(st.permissions or 0):
            raise HTTPException(400, "目录不能下载，请进入目录后下载文件")
        size = int(st.size or 0)
    except _CONN_EXCS:
        raise _conn_down()
    except asyncssh.SFTPError:
        raise HTTPException(404, "文件不存在或无法访问")
    log.info("download start user=%s path=%s size=%d", _need_user(request), path, size)
    # block_size + max_requests：asyncssh 顺序读原生预取流水线
    # （不带 offset 的顺序读才启用预取；显式 offset 在高延迟链路会退化为单在途请求，
    #   广域网下载速度掉一个数量级。本机基准：两种读法吞吐相同，故一律用顺序读）
    f = await sftp.open(path, "rb", block_size=DL_BLOCK, max_requests=DL_AHEAD)

    async def pump():
        pos = 0
        try:
            while pos < size:
                chunk = await f.read(min(DL_BLOCK, size - pos))
                if not chunk:
                    break
                data = bytes(chunk)
                pos += len(data)
                yield data
        finally:
            try:
                await f.close()
            except Exception:
                pass

    name = posixpath.basename(posixpath.normpath(path)) or "file"
    ascii_name = name if name.isascii() else "file"
    return StreamingResponse(
        pump(),
        media_type="application/octet-stream",
        headers={
            "Content-Length": str(size),
            "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}",
        },
    )


# ---------- 上传协议（参考 JumpServer koko v4 的 transfer 模型） ----------
# 顺序提交 + 隐藏临时文件 + 原子改名，四个端点：
#   prepare  在目标目录建临时残片 .<名>.webssh-<tid>.part；残片已存在则返回已提交字节数（断点续传，
#            断点状态存在远端文件系统里，跨网络中断/服务端重启依然有效）
#   part     单片从"已提交"位置顺序追加写（乱序/越界拒绝；重复片读回比对一致则幂等放行）
#   commit   大小核对后 rename 残片 -> 目标（PosixRename 原子替换）
#   cancel   删除/保留残片
# 一并解决三类老问题：同名短文件尾部残留（旧文件只在确认完整后被原子替换）、传一半失败毁掉
# 旧文件（全程不碰目标）、断点续传。与 koko 的差异：koko 允许 2 片在途乱序 + 每片 sha256 链
# 兜底；这里取严格顺序单在途——乱序分片部分落盘会让"文件大小 > 真实已提交量"，断点只能靠
# 校验和兜底；严格追加则 stat 即断点，无需校验和与内存状态（分片部分落盘也是合法前缀）。


def _stage_name(name: str, tid: str) -> str:
    return f".{name}.webssh-{tid}.part"


def _tid_ok(tid: str) -> bool:
    return bool(tid) and len(tid) <= 64 and all(c.isalnum() or c in "-_" for c in tid)


async def _stat_or_none(sftp, path: str):
    try:
        return await sftp.stat(path)
    except _CONN_EXCS:
        raise _conn_down()
    except asyncssh.SFTPError:
        return None


@router.post("/api/upload/prepare")
async def upload_prepare(request: Request, token: str, path: str, name: str, tid: str,
                         total: int, conflict: str = "ask", _: None = Depends(require_auth)):
    """注册一次上传：接管/新建残片并返回断点位置。目标已存在时按 conflict 裁决——
    ask 返回 conflict 状态（前端弹窗选 覆盖/保留两者/跳过 后带策略重调）。"""
    sess = _get_session(token, user=_need_user(request))
    name = _sanitize_name(name)
    if not _tid_ok(tid):
        raise HTTPException(400, "传输 id 不合法")
    if total < 0:
        raise HTTPException(400, "文件大小不合法")
    if conflict not in ("ask", "overwrite", "skip", "keep_both"):
        raise HTTPException(400, "冲突策略不合法")
    target = posixpath.join(path, name)
    stage = posixpath.join(path, _stage_name(name, tid))
    try:
        sftp = await sess.get_sftp()
        # 记录已注册（同 tid 二次 prepare，如手动重试）：复用既有记录——重新注册会换掉
        # 锁对象，正在写的分片与新分片各持旧/新锁，互斥失效
        rec = sess.transfers.get(tid)
        if rec is not None:
            if rec["total"] != total:
                raise HTTPException(400, "文件大小与已注册的上传任务不一致，请重新上传")
            return {"state": "ready", "committed": rec["committed"]}
        st = await _stat_or_none(sftp, stage)
        if st is not None:
            committed = int(st.size or 0)
            if committed > total:
                raise HTTPException(400, f"远端断点残片（{committed}B）大于本次文件（{total}B），"
                                         "文件可能已变化，请删除该隐藏残片后重试")
            sess.transfers[tid] = {"target": target, "stage": stage, "total": total,
                                   "committed": committed, "lock": asyncio.Lock()}
            log.info("upload prepare resume tid=%s target=%s committed=%d/%d",
                     tid, target, committed, total)
            return {"state": "ready", "committed": committed}
        if await _stat_or_none(sftp, target) is not None:
            if conflict == "skip":
                return {"state": "skipped"}
            if conflict == "ask":
                return {"state": "conflict"}
        f = await sftp.open(stage, "wb")       # 建空残片（含空文件场景：0 片直接 commit）
        await f.close()
        sess.transfers[tid] = {"target": target, "stage": stage, "total": total,
                               "committed": 0, "lock": asyncio.Lock()}
        log.info("upload prepare tid=%s target=%s size=%d conflict=%s", tid, target, total, conflict)
        return {"state": "ready", "committed": 0}
    except _CONN_EXCS:
        raise _conn_down()
    except HTTPException:
        raise
    except asyncssh.SFTPError as e:
        if e.code == FX_PERMISSION_DENIED:          # 目录不可写：明确 403，与列表/删除一致
            raise HTTPException(403, "权限不足，无法写入该目录")
        raise HTTPException(400, f"无法创建上传临时文件：{e.reason or e}")


@router.put("/api/upload/part")
async def upload_part(request: Request, token: str, tid: str, offset: int,
                      _: None = Depends(require_auth)):
    """顺序追加一片：offset 必须等于已提交位置；offset 落后=重复片（此前该片可能已
    完整落盘只是响应丢了），读回比对一致则幂等放行——单片自动重试因此是安全的。"""
    sess = _get_session(token, user=_need_user(request))
    rec = sess.transfers.get(tid)
    if rec is None:
        # 服务重启/会话重建后内存态丢失：404 让前端重新 prepare（远端残片还在，断点不丢）
        raise HTTPException(404, "上传任务不存在（服务可能已重启），请从断点恢复")
    if offset < 0:
        raise HTTPException(400, "offset 不合法")
    async with rec["lock"]:                   # 串行化：防同片双发把 committed 记重
        try:
            sftp = await sess.get_sftp()
            if offset < rec["committed"]:
                body = bytearray()
                async for chunk in request.stream():
                    body.extend(chunk)
                f = await sftp.open(rec["stage"], "rb")
                try:
                    existing = bytes(await f.read(len(body), offset))
                finally:
                    await f.close()
                if existing != bytes(body):
                    raise HTTPException(400, "分片与服务端已存数据不一致")
                log.info("upload part dup tid=%s offset=%d bytes=%d", tid, offset, len(body))
                return {"committed": rec["committed"], "dup": True}
            if offset != rec["committed"]:
                raise HTTPException(400, "分片乱序：请按顺序追加")
            cl = request.headers.get("content-length")    # 前置越界拦截（XHR 必带 CL）：避免边写边超
            if cl is not None and offset + int(cl) > rec["total"]:
                raise HTTPException(400, "分片越界（超出文件总长）")
            f = await sftp.open(rec["stage"], "r+b", block_size=UP_BLK, max_requests=UP_AHEAD)
            written = 0
            try:
                buf = bytearray()
                async for chunk in request.stream():
                    buf.extend(chunk)
                    if len(buf) >= UP_BUF:
                        if offset + written + len(buf) > rec["total"]:
                            raise HTTPException(400, "分片越界（超出文件总长）")
                        data = bytes(buf)
                        await f.write(data, offset + written)
                        written += len(data)
                        buf.clear()
                if buf:
                    if offset + written + len(buf) > rec["total"]:
                        raise HTTPException(400, "分片越界（超出文件总长）")
                    data = bytes(buf)
                    await f.write(data, offset + written)
                    written += len(data)
            finally:
                try:
                    await f.close()
                except Exception:
                    pass
            rec["committed"] = offset + written
            log.info("upload part tid=%s offset=%d bytes=%d committed=%d/%d",
                     tid, offset, written, rec["committed"], rec["total"])
            return {"committed": rec["committed"]}
        except _CONN_EXCS:
            raise _conn_down()                # 连接断开：内存态里 committed 未推进，残片留作续传
        except ClientDisconnect:
            # 客户端中止（取消上传/刷新页面/网络闪断）：上传场景的正常事件而非故障——
            # committed 未推进、残片保留，前端自动重试或手动"重试"即从断点续传。
            # 降为 info 一行，绝不按 ERROR+堆栈记录（会把正常操作吓成事故）
            log.info("upload part aborted by client tid=%s offset=%d", tid, offset)
            raise HTTPException(400, "客户端已中断上传")
        except HTTPException:
            raise
        except Exception as e:
            log.exception("upload part fail tid=%s offset=%d", tid, offset)
            raise HTTPException(500, f"上传中断（{type(e).__name__}）")


async def _next_free_name(sftp, target: str) -> str:
    """keep_both：挑 目标(n).ext 式的下一个可用名（n 从 1 起）"""
    d, base = posixpath.split(target)
    stem, dot, ext = base.rpartition(".")
    if dot and stem:
        ext = "." + ext                        # 常规带扩展名：abc.tar.gz -> abc(1).tar.gz
    else:
        stem, ext = base, ""                   # 无扩展名 / 点开头的隐藏名：整体当 stem
    for n in range(1, 10000):
        cand = posixpath.join(d, f"{stem}({n}){ext}")
        if await _stat_or_none(sftp, cand) is None:
            return cand
    raise HTTPException(500, "找不到可用的保留命名")


async def _rename_overwrite(sftp, stage: str, target: str, tid: str):
    """优先 PosixRename（原子替换，OpenSSH 扩展 / SFTPv5+）。老服务器退化为
    备份→改名→失败回滚（koko 同款兜底）：绝不让"旧文件已删、新文件未就位"的失败
    留在现场——改名失败可回滚，回滚也失败则两个文件都还在（残片可手工改名）"""
    try:
        await sftp.posix_rename(stage, target)
        return
    except asyncssh.SFTPOpUnsupported:
        pass
    if await _stat_or_none(sftp, target) is None:
        await sftp.rename(stage, target)          # 目标本就不存在：直接改名即可
        return
    backup = f"{target}.webssh-{tid}.bak"         # 目标存在：备份→改名→失败回滚
    await sftp.rename(target, backup)
    try:
        await sftp.rename(stage, target)
    except Exception:
        try:
            await sftp.rename(backup, target)     # 回滚：旧文件归位（残片仍在，可重试提交）
        except Exception:
            log.exception("提交回滚失败 backup=%s（残片 %s 仍在，可手工改名）", backup, stage)
        raise
    try:
        await sftp.remove(backup)
    except Exception:
        pass                                      # 备份清理失败无碍（下次上传会再覆盖）


@router.post("/api/upload/commit")
async def upload_commit(request: Request, token: str, tid: str, conflict: str = "overwrite",
                        _: None = Depends(require_auth)):
    """收尾：核对残片大小 == 文件总长后原子改名到目标。大小不符返回 incomplete+断点
    （前端续传）而不是报错终止。keep_both 自动挑 目标(1).ext 式可用名。"""
    sess = _get_session(token, user=_need_user(request))
    if conflict not in ("overwrite", "skip", "keep_both"):
        raise HTTPException(400, "冲突策略不合法")
    rec = sess.transfers.get(tid)
    if rec is None:
        raise HTTPException(404, "上传任务不存在，请重新上传")
    try:
        sftp = await sess.get_sftp()
        st = await _stat_or_none(sftp, rec["stage"])
        if st is None:
            raise HTTPException(404, "上传残片不存在，请重新上传")
        size = int(st.size or 0)
        if size > rec["total"]:
            # 残片异常超大（协议路径不可能，多为残片被外部改动）：明确报错终止——
            # 若当 incomplete 返回，前端 off==total 不再补片、commit 永远 incomplete 成死循环
            raise HTTPException(400, f"上传残片（{size}B）大于文件总长（{rec['total']}B），"
                                     "残片可能被外部修改，请删除该隐藏残片后重试")
        if size < rec["total"]:
            rec["committed"] = size               # 返回断点让前端续传，而非报错终止
            return {"state": "incomplete", "committed": size}
        if conflict == "skip":
            await sftp.remove(rec["stage"])
            sess.transfers.pop(tid, None)
            return {"state": "skipped"}
        final = await _next_free_name(sftp, rec["target"]) if conflict == "keep_both" else rec["target"]
        await _rename_overwrite(sftp, rec["stage"], final, tid)
        sess.transfers.pop(tid, None)
        log.info("upload commit tid=%s -> %s bytes=%d", tid, final, size)
        return {"state": "completed", "name": posixpath.basename(final)}
    except _CONN_EXCS:
        raise _conn_down()
    except HTTPException:
        raise
    except asyncssh.SFTPError as e:
        raise HTTPException(400, f"提交失败：{e.reason or e}")


@router.post("/api/upload/cancel")
async def upload_cancel(request: Request, token: str, tid: str, discard: bool = True,
                        _: None = Depends(require_auth)):
    """取消上传：discard=true 删远端残片；false 保留（下次同 tid 可继续断点续传）"""
    sess = _get_session(token, user=_need_user(request))
    rec = sess.transfers.pop(tid, None)
    if rec is None:
        return {"state": "cancelled"}
    if discard:
        try:
            sftp = await sess.get_sftp()
            await sftp.remove(rec["stage"])
        except _CONN_EXCS:
            raise _conn_down()
        except Exception:
            log.exception("upload cancel 清理残片失败 tid=%s stage=%s", tid, rec["stage"])
    log.info("upload cancel tid=%s discard=%s", tid, discard)
    return {"state": "cancelled"}


@router.delete("/api/files")
async def delete_file(request: Request, token: str, path: str, _: None = Depends(require_auth)):
    sess = _get_session(token, user=_need_user(request))
    try:
        sftp = await sess.get_sftp()
        st = await sftp.stat(path)
        if stat_mod.S_ISDIR(st.permissions or 0):
            await sftp.rmdir(path)
        else:
            await sftp.remove(path)
    except _CONN_EXCS:
        raise _conn_down()
    except asyncssh.SFTPError as e:
        if e.code == FX_PERMISSION_DENIED:
            raise HTTPException(403, "权限不足")
        raise HTTPException(404, "文件不存在")
    log.info("delete path=%s", path)
    return {"ok": True}