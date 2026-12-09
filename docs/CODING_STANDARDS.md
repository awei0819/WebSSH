# WebSSH 编码规范（供 AI 协作 / 代码审查使用）

> 本文档从 WebSSH 现有代码中提取全部安全与工程质量实践，转为可执行的编码规则。
> 规则分为两类：**MUST**（违反即缺陷，含安全风险或破坏既有行为）与 **SHOULD**（质量建议）。
> 每条规则标注了项目内的实现证据（`file:line`），改代码前请对照现有实现保持一致。
> 版本基线：v2.2.3。

---

## 0. 技术栈与运行时约束（先读，避免方向性错误）

| 项 | 值 | 说明 |
|---|---|---|
| 后端 | FastAPI + uvicorn（异步 ASGI） | `docs_url=None` 关闭生产文档路由（`src/main.py:53`） |
| SSH | asyncssh（纯异步，零线程） | 会话回调与 pump 同跑一个事件循环（`src/ssh.py:255-259`） |
| SSH 传输参数 | `compression_algs=[]`、`keepalive_interval=30`、`connect_timeout=15` | `src/ssh.py:135-139` |
| 前端 | 单页嵌在 `src/page.py` 的 `HTML` 字符串（xterm.js） | 无构建步骤；**改前端必须重启进程才生效** |
| 存储 | 三份 JSON（`data/hosts.json`、`data/auth.json`）+ `data/secret.key` + `data/known_hosts` | 全部在 `DATA_DIR`（`core.py:48`，可用 `WEBSSH_DATA_DIR` 重定向） |
| 登录会话 | 签名 Cookie（`webssh_session`）无服务端会话存储 | 重启不掉线，密码版本号驱逐（`core.py:156-190`） |
| 运行基线 | Python 3.14（打包运行时 3.12）、Windows 开发机 / Linux 部署 / WSL 验证 | |

---

## 1. 安全编码规范（MUST）

### 1.1 传输层与响应头

1. **默认必须启用 TLS，`--no-tls` 只作显式回退**（`src/main.py:73-79`）。自签证书用 `ensure_selfsigned_cert()`（`src/ssh.py:381`），私钥落盘 `chmod 0600`（`src/ssh.py:422`）。
2. **每个响应通过中间件设置安全头**（`src/core.py:21-40`），任何新增路由不得绕过：
   - `X-Content-Type-Options: nosniff`
   - `X-Frame-Options: DENY`（禁 iframe 嵌入）
   - `Referrer-Policy: no-referrer`
   - `Cache-Control: no-store`（含登录态页面禁缓存）
   - `Content-Security-Policy`：`object-src 'none'; frame-ancestors 'none'; base-uri 'self'`；脚本/样式白名单 `'self'` + `cdn.jsdelivr.net`。**新增外部资源必须同步更新 CSP**。
   - HTTPS 请求附加 `Strict-Transport-Security: max-age=31536000`（仅 HTTPS 时）。
3. **禁止显式返回用户可控的 CSP 豁免**；前端用户数据一律走 `textContent`/`value` 注入，绝不用 `innerHTML` 拼用户输入（现有实现 `src/page.py:975` 等；`innerHTML` 仅用于无用户输入的静态 SVG）。

### 1.2 认证与登录

4. **密码存储**：PBKDF2-HMAC-SHA256，200,000 轮，逐用户随机盐（`secrets.token_hex(16)`）（`src/core.py:94,100-107`）。禁止改用弱哈希或明文。
5. **恒时比较**：一切密码哈希/签名比较用 `hmac.compare_digest`（`src/core.py:185,263,301`）。禁止 `==` 比较哈希。
6. **防用户枚举**：用户不存在时也执行一次同代价 PBKDF2（`_DUMMY_SALT`，`src/core.py:145,258-259`），错误消息统一"账号或密码错误"（不区分账号不存在）。
7. **登录限速**：连续失败 5 次锁定 5 分钟，**同时按用户名和来源 IP 分别记账**（防换用户名绕过），字典有上限（1 万条）并定期清理（`src/core.py:217-247`）。
8. **登录 Cookie**：`httponly=True; samesite=strict`；HTTPS 时 `secure=True`，HTTP 时 `secure=False`（`src/core.py:269-271`）。签名用 HMAC-SHA256（密钥复用本机 `secret.key`）。有效期 12 小时（`SESSION_HOURS`）。
9. **会话作废**：所有修改密码/重置密码的操作必须 `pwver + 1`，使该用户全部存量 Cookie 立即失效（`src/core.py:313,402`）；校验端逐请求比对版本号（`src/core.py:188`）。
10. **改密竞态防护**：取引用 + 锁内较版本号，哈希在锁外计算；检测"账号已删/密码已被并发修改"时返回 409，绝不覆盖管理员应急重置（`src/core.py:294-314`）。
11. **管理员操作二次鉴权**：`_need_admin`（403 仅管理员可操作，`src/core.py:205-209`）；涉及删除/重建的接口（如删除用户、分组）在锁内复查对象引用，防止已删除对象被并发复用产生 500（`src/core.py:369-371,396-399`）。
12. **认证依赖统一**：需要登录的 HTTP 路由挂 `Depends(require_auth)`（`src/core.py:212-214`）；WebSocket 用 `_cur_user(ws.cookies)`。

### 1.3 数据与凭据安全

13. **凭据落盘一律 Fernet 加密**（`enc`/`dec`，`src/core.py:58-86`），密钥为本机随机 `secret.key`，落盘 `chmod 0600`。**新增任何涉及密码/私钥/口令的字段，必须走 `enc()`，绝不明文存储**。
14. **API 响应绝不返回凭据**：`_host_public()` 只输出白名单字段，凭据只返回"是否已设置"的布尔（`src/core.py:450-469`）。新增主机字段时同步更新白名单。
15. **服务端取值优先于使用者本地明文**：`_resolve_connect_cfg` 在服务端解密（`src/ssh.py:153-169`），不要在 WS 消息/URL 里传输明文密码。
16. **原子写**：所有 JSON 持久化走 `tmp 文件 + os.replace`（`src/core.py:148-153,441-447`），防崩溃写坏文件。新增存储文件同样必须原子写。
17. **损坏文件 fail-fast**：`auth.json` 缺失/损坏拒绝启动（而非静默重置默认口令），并提示手动恢复（`src/core.py:110-140`）。
18. **存量数据清洗防线**：读取 hosts/groups 时迁移旧字段、剔除保留字组名 `*`/`fav`（`src/core.py:419-438`），防止脏数据污染树节点；`_norm_groups` 在归一化层拦截保留字（`src/core.py:523-542`）。**只在前端拦截是不够的，后端归一化层必须兜底**。

### 1.4 输入校验

19. **主机地址校验**：`_valid_host`（`src/core.py:472-489`）——纯数字点分形态严格按 IPv4 拒绝（`999.1.1.1` 非法）、支持合法 IPv4/IPv6/域名（RFC 标签规则、长度 ≤253）；前端在用 `validHostAddr` 须与后端保持同构（曾因前后端校验不一致产生误放行）。手动连接（`src/ssh.py:175`）与主机编辑共用同一校验。
20. **领域字段校验集中于 `_validate_host_body`**（`src/core.py:492-513`）：
    - 名称 1-64 字符合法化（strip）；
    - 用户名 1-64 且不得含空白字符（防恶意换行注入 shell）；
    - 端口必须为 1-65535 整数；
    - 新建主机必须至少提供密码或私钥之一。
21. **文件名清洗**：`_sanitize_name`（`src/ssh.py:205-208`）拒绝空名、`.`、`..`、含 `/`、`\`、空字节，长度 ≤255。所有 SFTP 路径参数进入文件操作前必须经它。
22. **数字参数**（offset/port/cols/rows/分页）强转逐层校验，畸形值拒绝而非硬解（`src/files.py:126`、`src/ssh.py:357-359`）。
23. **用户/组名白名单与长度上限**：用户名 2-32 `[A-Za-z0-9_.\-]`（`src/core.py:340`）、分组名 1-32、单主机 50 组、单用户 50 组（`src/core.py:523-541,635,644`）。
24. **递归/路径穿越防护**：路径经 `realpath` 规范化后再列目录（`src/files.py:22`），配合文件名校验防止 `..` 逃逸。
25. **校验规则必须前后端双份并保持同构**（后端是安全边界，前端只为体验）。后端遗漏任何校验都是缺陷。

### 1.5 资源限制与防滥用

26. **全局限额**：全局并发建连信号量 64（`_CONNECT_SEM`，`src/ssh.py:115`），每用户活跃会话上限 30（`src/ssh.py:116,227-232`）。新增任何"按用户可无限创建"的资源必须加限额。
27. **排队背压**：终端输出走有界队列（128 条），队列满时 `pause_reading()` 暂停远端 + `pending` 缓冲零丢失，恢复时先冲刷再 `resume_reading()`（`src/ssh.py:252-328`）。**禁止无界队列**；`data_received` 必须 `QueueFull` 兜底，禁止 `put_nowait` 裸抛。
28. **控制面内存上限**：登录失败表、会话表、上传锁字典等内存型结构都要设上限或随会话清理（`src/core.py:235-242`、`src/ssh.py:52`）。

### 1.6 WebSocket 安全（终端是攻击面最大的入口）

29. **必须先 `accept()` 再校验关闭**：握手前 `close()` 会被 uvicorn 转成 HTTP 403，浏览器只收到 1006，自定义关闭码送不到前端（`src/ssh.py:213-215`）。改这段时序属高危。
30. **Origin 校验（防 CSWSH）**：比对 `Origin` 与 `Host` 是否同源，允许 `WEBSSH_ALLOWED_ORIGINS` 环境变量放行反代场景，失败 `close(4403)`（`src/ssh.py:216-222`）。新增 WS 端点必须带等同校验。
31. **WS 关闭码约定**：4401 登录过期（前端引导重登）、4403 Origin 拒、4400 达会话上限（前端显示 error 消息）。新增关闭码须与前端 `ws.onclose` 分支同步（`src/page.py` 的 onclose 处理）。
32. **畸形消息不杀连接**：JSON 解析失败 `continue`，resize 字段异常 `pass`（`src/ssh.py:344-359`）；只有对侧已断（`chan.write` 抛错）才 break。
33. **错误消息回传格式**：`{"type":"error","message":...}`（`src/ssh.py:362-363`），前端把它写入终端/弹 toast，不泄漏堆栈。

### 1.7 主机密钥信任（TOFU）

34. **主机密钥**：known_hosts 文件与 OpenSSH 兼容；校验逻辑 `known_hosts 命中但指纹变更 → 拒绝`、`未知 → 按 trust 记录或拒绝`（`src/ssh.py:81-104`）；追加写用互斥锁（`_TOFU_LOCK`）。TOFU 状态所在文件必须可被测试重定向（`core.KNOWN_HOSTS` 动态引用）。
35. **SSH 连接不得默认信任任何主机**（`trust` 显式传入）；自动连接仅使用用户已保存的 `trust` 标志（`src/ssh.py:163-168`）。

### 1.8 错误消息信息安全

36. 对外错误消息不得包含：堆栈、内部路径、凭据明文、密钥片段。现有样式：认证失败"账号或密码错误"、SFTP 权限"权限不足"、路径不存在"路径不存在"（`src/files.py:25-27`）、解密失败提示密钥不匹配（`core.py:86` 属运维提示不泄密）。
37. 开发期可临时插桩调试，**发布代码不得残留 `print(秘钥)/日志打凭据`**。

---

## 2. 后端代码规范（MUST / SHOULD）

### 2.1 异步与事件循环（asyncssh 全异步，事件循环即单线程）

38. **阻塞调用禁止出现在 async 函数路径**：
    - PBKDF2 用 `run_in_executor`（`src/core.py:104-107`）；
    - 文件 JSON 读写走同步小文件+锁（本项目可接受，规模大时考虑 `anyio.to_thread`）；
    - 其余 CPU 密集/阻塞 I/O 一律线程池。
39. **asyncssh 会话回调必须无异常逃逸**：回调异常被视为致命（`src/ssh.py:266-303` 的 `data_received` 用 try/except QueueFull 包住）。回调内 `put_nowait` 必须 try。
40. **会话关闭统一走 `connection_lost`**（asyncssh 无 `session_closed` 钩子，那是 paramiko 残留——见 `src/ssh.py:294-303` 注释）。禁止再引入不存在的钩子。

### 2.2 锁与并发

41. **两类锁分工**：
    - `threading.Lock`：保护 JSON 文件读改写（`_AUTH_LOCK`、`_STORE_LOCK`、`_TOFU_LOCK`）；
    - `asyncio.Lock`：保护 async 资源（SFTP 惰性初始化、上传 per-target 锁）。
    **禁止在 async 跨 await 持有 threading.Lock**（e2e 静态守护 `assert_no_await_inside_sync_with` 会拦，`test_e2e.py:293-331`）。
42. **锁内只做轻量操作**：取值/赋值/落盘微秒级；哈希、网络、SFTP 必须在锁外（`src/core.py:294-314` 是范式）。
43. **枚举-修改竞态统一模式**：`取引用 → 锁内复查（is not / 版本号）→ 操作`（`src/core.py:296-306`）。锁外拿引用后必须复查，否则并发删除/重建会 500 或覆盖。
44. 上传并发建文件要 per-target 锁（`src/ssh.py:29-36`），锁条目随会话关闭清理（防泄漏）。

### 2.3 存储与数据模型

45. **数据目录可变**：一律经 `core.DATA_DIR`（或 `HOSTS_FILE` 等常量）取路径，禁止硬编码 `data/` 相对路径（测试必须能重定向，见 §5）。
46. **JSON 结构变更要做读时迁移**（`_load_hosts` 的 `owner`/`groups` 迁移）且迁移幂等；写回用全量 `_save_hosts`。
47. 新增持久化文件先想清楚：锁、原子写、权限（凭据相关 0600）、损坏策略四条齐不齐。

### 2.4 HTTP / API 约定

48. **状态码语义（前端据此分流，改动是高风险）**：
    - 401 未登录/登录过期（前端弹登录框，见 `src/page.py:774-780`）；
    - 409 会话不存在或已断开（**绝不用 401 表达**，否则网络闪断后文件操作误弹登录框，`src/ssh.py:194-201`）；
    - 403 越权/权限不足；404 资源不存在；429 登录限速；400 参数非法。
49. **路由注册顺序陷阱**：`/api/hosts/order` 必须注册在 `/api/hosts/{hid}` 之前，否则 `order` 被当 `hid`（`src/core.py:569-571` 注释）。**任何带静态段的动态前缀路由都如此**。
50. 路由/端点职责单一化：core（认证与存储）、ssh（连接与会话）、files（SFTP）三个模块划分清晰，新端点按此归位。

### 2.5 注释与命名

51. 注释用中文、解释**为什么**（约束/历史教训），不解释在做什么（现有代码是范式：`src/ssh.py:28-36` 锁生命周期注释）。
52. 命名语义化：`_need_user/_need_admin`（前缀 `_` 表示模块内私有）、`_get_session`、`_sanitize_name`。禁止魔法数字裸用（`_FAIL_LIMIT`、`_MAX_SESSIONS_PER_USER` 均具名常量）。

---

## 3. 前端代码规范（内嵌 HTML 字符串，无构建步骤）

53. **改动前端必须重启服务进程并在浏览器强刷**（页面以服务端字符串下发，`src/page.py:1` 起为 `HTML = r"""..."""`）。
54. **统一请求助手 `api()`**（`src/page.py:773-790`）：401 统一引导重新登录、非 2xx 取 `detail` 抛带 `status` 的 Error。新增接口一律走它，禁止裸 fetch 分散处理。
55. **XSS**：用户数据（主机名/IP/备注/分组名）一律 `textContent`/`value` 注入（`src/page.py:954,975,1016`）；`innerHTML` 仅静态 SVG。若必须拼 HTML，用转义助手。
56. **前端校验与后端同构**：`validHostAddr`、`groupNameValidator` 等活动校验镜像后端规则（`src/page.py:1091-1105`），修改校验必须两端同步。
57. **xterm 输入**：`term.onData` 一次数据一条 WS `input` 消息（`src/page.py:1522`）；WS 发送前检查 `readyState === WebSocket.OPEN`，未开时的 resize 会被静默丢弃——所以**会话建立后必须再触发一次 `fit()`**（重连修复 v2.2.2 的前车之鉴，`src/page.py` connected 分支）。
58. **新会话自动聚焦**：终端在 `activateSession` 之后才创建，创建处必须补 `term.focus()`（v2.2.3 修复）。
59. **上传分片**：XHR 并发分片（`UP_PART=16MB`、`UP_PAR=5`），进度用 `x.upload.onprogress` 累加，取消用 `x.abort()` + `cancelling` 状态防重复回调（`src/page.py:2038-2230`）。
60. **dnd/拖拽**：合成事件需带 `dataTransfer` 桩；DOM 驱动状态一律以事件为准（见 `src/page.py` 拖拽实现）。
61. **会话状态机**：每个会话对象持有 `status/pending/ws/term` 等；`pending` 缓冲用于连接建立前收到的输出；断线显示 `[连接已断开]` 且标签保留可重连（`src/page.py` connectSession）。

---

## 4. 工程化：分层架构与解耦（SHOULD，重点补充）

> 现状：本项目为单体轻量工具（约 5 千行），后端模块已按职责分区，但存在少量直接耦合（见下）。
> 以下为**目标架构**与**在项目内"不过度设计"的前提下的实践**。

### 4.1 目标分层（后端）

```
┌──────────────────────────────────────────────────────┐
│ Presentation 层：路由注册、请求/WS 协议、状态码/消息    │
│   main.py（装配） core.router / ssh.router / files.router │
├──────────────────────────────────────────────────────┤
│ Application / 用例层：登录、建主机、上传分片、删用户…   │
│   编排领域对象 + 事务边界（锁）+ 权限校验                │
├──────────────────────────────────────────────────────┤
│ Domain 层：主机资产、用户、分组、会话（纯逻辑与状态）    │
│   Session / _Term / 分组规则 / TOFU 策略                │
├──────────────────────────────────────────────────────┤
│ Infrastructure 层：JSON 存储、Fernet 加密、asyncssh、   │
│   SFTP、known_hosts 文件、PBKDF2、安全头/证书           │
└──────────────────────────────────────────────────────┘
```

依赖方向：Presentation → Application → Domain ← Infrastructure（领域不反向依赖基础设施；基础设施实现领域接口）。

### 4.2 本项目现状（诚实评估）

| 理想 | 现状 | 差距 |
|---|---|---|
| 路由只做协议转换，业务在用例层 | 路由函数内直接含业务（`core.py` 的增删改、`upload_file` 直接写 SFTP） | 业务逻辑与 HTTP 粘合，难单测/复用 |
| Domain 不依赖框架 | `_host_public`/`_valid_host` 与 FastAPI 同文件但**逻辑上纯净**（无框架依赖） | 部分达标 |
| 基础设施接口化 | `asyncssh`/`json` 被业务直接 import | 未接口化（小项目可接受） |
| 循环依赖消除 | `core → ssh` 通过 `register_session_cleanup` 回调注册**已解耦**（`core.py:318-324` + `ssh.py:59-70`） | 好范式，继续沿用 |

### 4.3 解耦手段（在项目内可落地）

62. **依赖方向规则**：允许 `files → ssh → core` 单向向下；**禁止 `core → ssh` 或反向环**。跨层调用用回调注册（`register_session_cleanup` 范式）或依赖注入。
63. **循环依赖治理范式**：`A` 需要 `B` 的能力但 `B` 又依赖 `A` → 在 `A` 声明注册入口（`register_*`），`B` 启动时自注册。新增跨模块回调一律如此，禁止在模块顶层互相 import。
64. **薄控制器 + 重服务**：新功能建议把"路由函数"变得更薄——校验入参后调用独立函数（`_validate_host_body`→`create_host` 已接近此模式），便于 e2e 之外的单元验证。
65. **领域常量集中**：`_GROUP_RESERVED` 等在 `core.py` 常量区集中（曾因散落导致前后端不一致）。
66. **配置外置**：可调参数（并发上限、锁定时长、分片大小、keepalive）具名常量集中定义，代码内禁止裸数字；未来可提升为环境变量（现有 `WEBSSH_DATA_DIR`、`WEBSSH_ALLOWED_ORIGINS` 为范式）。

### 4.4 演进建议（小步，不重构大爆炸）

67. 若需引入分层：优先把 `core.py` 拆为 `domain.py`（纯数据/规则）与 `store.py`（JSON/Fernet 基础设施），`core.py` 保留路由；`ssh.py` 拆出 `sftp.py`。
68. 前端同理：`page.py` 单文件已达 2600 行，拆分顺序建议 `page.py`（HTML/CSS/装配）→ `app.js`（会话/状态机）→ `ui.js`（渲染/交互），但**必须零构建直接可跑**（浏览器原生 ES module 或仍内嵌字符串）。
69. 解耦优先级：低（当前规模下过度抽象成本大于收益）。**改动以"不破坏既有 via_hint 与 e2e"为底线**。

---

## 5. 测试规范

70. **数据隔离是铁律**：e2e 启动时断言 `core.DATA_DIR` 必须在临时目录（`test_e2e.py:343-345`）。**严禁测试触碰真实 `data/`**；`WEBSSH_DATA_DIR` 是隔离唯一机制（历史上有两次 `rm -rf data` 误删用户数据的事故）。
71. **静态守护随测试跑**（`test_e2e.py` 第 0 节）：
    - `assert_no_await_inside_sync_with`：async 函数内同步 with 不得跨 await 持有（线程锁）——新增锁代码必须满足；
    - `assert_load_hosts_sanitizes`：`_load_hosts` 清洗循环体恰 4 条语句且关键片段俱在——**改动 `_load_hosts` 必须同步此守护的断言**（语句数、关键 ast 片段）。
72. **e2e 覆盖面**：登录态/限速锁定、多用户隔离与越权、TOFU 与私钥、分片乱序并发上传下载完整性、删除用户踢线、改密竞态、WS 关闭码、SFTP 错误码、洪峰背压逐字节对账（8MB）、静态守护。新安全功能参照补 e2e。
73. **平台门控**：Windows 上的 SSH 后半段（TCP 句柄限制）跳过，Linux 全跑——平台相关分支要区分"平台能力"与"产品行为"。
74. 新功能先写"判别器/守护"再写行为用例（先定不变量，再验行为）。

---

## 6. 打包与发布规范（MUST）

75. 版本号唯一来源 `src/core.py` 的 `VERSION`，`pack.py` 正则提取并写入产物（`pack.py`）。**改版本号而不改 `VERSION` 一处的发布属缺陷**。
76. 发布流程固定：改 `VERSION` → `python pack.py --arch all` → `gh release create` 建壳 → **逐包串行 `gh release upload`（并发上传 40-70MB 会 408）** → 核对远端/本地字节一致性。
77. `pack.py` 打包后 `verify_dist` 需通过（解压/启动/探测）；发布前须人工拆包核验关键代码与版本号都在产物内。
78. 包内布局 `WebSSH/src/*.py`；代码对"仓库布局与发布包摊平布局"双兼容（`core.py:43-45`）。新增模块要确保两种布局都能被导入（`test_e2e.py` 对 `(name, src/name)` 双路径探测是范式）。
79. **launcher（run.bat/run.sh）不得覆盖外部环境变量**：`if not defined` / `${VAR:=default}` 语义（已两次修此坑，`37ac28c`/`712cf18`）。
80. 版本发布间隔内的未提交修复：**用户明确指示才 commit/push/tag/release**；打包供体验可先行（本地产物）。

---

## 7. 提交信息与仓库文档（MUST）

81. **提交信息默认英文**；`README.md` 英文，中文仅保留 `README.zh-CN.md`；代码注释保持中文不强制翻译。
82. 提交信息格式：`Release vX.Y.Z: <概括>` 或 `<verb>: <summary>`，正文列点说明行为变化与原因。参考 `25af607`/`22d85b9`。
83. **代码中不混入开发辅助机制**（如 build id、git 信息）——用户明确拒绝（`user-no-dev-tooling` 教训）。
84. `ruff`（.ruff.toml 启用 F821/F401/RUF006）必须零告警。

---

## 8. 给大模型的改动前检查清单（逐条打勾）

- [ ] 新增路由是否挂 `require_auth` / `_need_admin`？响应头中间件是否覆盖？
- [ ] 新增字段是否经 `enc/dec`？是否泄漏进 `_host_public` / 任何 API 响应 / 日志？
- [ ] 新密码/新文件是否 PBKDF2/原子写/权限 0600？损坏时是否 fail-fast？
- [ ] async 函数内是否在 `threading.Lock` 持有的同时 `await`？是否在 with 块内跑 PBKDF2/网络？
- [ ] 新会话/新队列是否无界？是否有限额与会话清理？
- [ ] WS 端点是否有 accept→Origin 校验→鉴权→限额→关闭码约定的完整时序？
- [ ] 主机地址/文件名/用户名字段是否前后端同构校验？能否用现成 `_valid_host`/`_sanitize_name`？
- [ ] 路由静态段是否可能被 `{param}` 吞掉（`/order` vs `/{hid}`）？
- [ ] 新错误码是否符合 401/403/404/409/429/400 语义约定？
- [ ] 前端：`textContent` 注入？`api()` 助手？401 统一引导？WS OPEN 门禁后是否补了 resize/focus？
- [ ] 是否触发了 `assert_load_hosts_sanitizes` 所守的清洗循环结构（改了必须同步守护）？
- [ ] `ruff` 零告警？e2e 全绿（Windows + Linux 段）？数据目录隔离断言没跳过？
- [ ] 提交信息英文？`VERSION` 单一来源？打包产物核验过？

---

*文档维护：新增安全实践/教训后同步更新对应规则编号；避免规则重复与矛盾。*