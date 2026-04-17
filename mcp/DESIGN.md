# rpc-mcp 设计文档

把 rpc-project 的 Python 客户端能力封装成 MCP 服务，供 Coding Agent 自主闭环使用。本文档是启动新一轮对话时的对齐材料，记录已做决策、已验证事实、待实现范围。

---

## 一、背景

本文件属于 [self-working](../../..) 项目 Phase 3.3 的产出之一。self-working 的目标是让 Coding Agent 在完成编码后，能自主走完 Build → 部署 → 操作验证 → 判定 → 迭代的循环。三件工具分工如下：

| 工具 | 视角 | 交付形态 |
| --- | --- | --- |
| vphone-mcp | VM 控制 + 屏幕/HID 交互 | MCP |
| LookInside CLI | UIView/CALayer 层级诊断 | CLI（命令行 JSON 输出） |
| **rpc-project** | **iOS 系统状态（文件、钥匙串、进程、崩溃、无障碍）** | **MCP（本仓库 `mcp/` 目录，待实现）** |

rpc-project 的角色是**"最后一道验证"**——当截图和 UI 树都解释不了问题时，通过系统状态定位根因。详细调研见 [`self-working/investigations/tool-investigation-rpc-project.md`](../../../investigations/tool-investigation-rpc-project.md)。

---

## 二、已验证的事实（2026-04-17）

### 2.1 构建与部署

- **rpcserver_ios 无需自行编译**：`iosbinpack` 已在 `/iosbinpack64/usr/local/bin/rpcserver_ios` 预装，DEV/JB 变体首次启动即在 `*.5910` 监听，PID 会在系统日志里。
- 若需要修改 rpcserver 源码再部署，命令链（在 host 上）：
  ```bash
  brew install cmake protobuf protobuf-c
  cd src/protos && make c_protos
  cd ../rpcserver && cmake -S . -B build-ios -DTARGET=IOS && cmake --build build-ios
  # 产物：build-ios/rpcserver_ios（ad-hoc 签名，已嵌入 ents.plist）
  ```
  推送：`ssh root@127.0.0.1 -p 2222 '/iosbinpack64/bin/cat > /tmp/rpcserver_ios' < build-ios/rpcserver_ios`
  （iOS dropbear 没有 sftp-server，scp 走不通；iosbinpack 的 shell 工具需要显式 PATH 或绝对路径）
- 交叉编译 entitlements 文件位于 `src/rpcserver/ents.plist`，CMake 构建流程会用 `codesign -s - --entitlements ents.plist` 做 ad-hoc 签名。

### 2.2 客户端安装

- **Python protos 不在 git 里**，`.gitignore` 排除了生成物。新机器部署必须先生成：
  ```bash
  protoc --python_out=src/rpcclient/rpcclient/protos --proto_path=src/protos src/protos/*.proto
  touch src/rpcclient/rpcclient/protos/__init__.py
  ```
- `pip install -e src/rpcclient` 拉的依赖包含 IPython/lief/capstone/zyncio 等，整包重，冷启动 1.5–3s。
- 连接示例：
  ```python
  from rpcclient.client_manager import ClientManager
  c = ClientManager().create(mode="tcp", hostname="127.0.0.1", port=5910)
  ```
  已验证能拿到 `c.uname`、`c.fs.listdir(...)`、`c.processes.list()`（397 个进程），连接稳定。

### 2.3 端口转发

host 侧必须常驻：
```bash
python3 -m pymobiledevice3 usbmux forward 2222 22222   # SSH (dropbear)
python3 -m pymobiledevice3 usbmux forward 5910 5910    # rpcserver
```

---

## 三、为什么选 MCP

### 3.1 背景讨论

备选过四种形态：

| 形态 | 放弃原因 |
| --- | --- |
| 每次 `python -c "..."` 跑脚本 | 冷启动 2–4s × 次数，交互式探索痛 |
| CLI（`rpcutil crashes list ...`） | 参数结构复杂（嵌套 dict、字节流）CLI 不好表达；需要流程控制时变成在 shell 里写逻辑 |
| Unix socket REPL | 能保持连接和状态，但需手动维护守护进程；Claude Code 没有原生支持 |
| **MCP** | **选定** |

### 3.2 选 MCP 的理由

1. **Claude Code 原生托管**——子进程生命周期由 harness 管理，用户不操心。
2. **连接常驻**——MCP server 进程内持有 `ClientManager`，每次工具调用仅毫秒级 RPC hop，避免 Python 冷启动。
3. **状态可在 server 内存中维护**——例如 log tail 的 offset、accessibility 会话，都可以放在 server 的模块级字典里，跨工具调用持久化。不需要 REPL socket 的额外复杂性。
4. **与 vphone-mcp 同构**——Agent 不用在 `mcp__vphone__*` 和 `Bash(python ...)` 两种调用模式间切换。
5. **工具 schema 更利于 LLM 发现**——每个 tool 的 docstring 和参数类型就是给 LLM 的说明书。

### 3.3 MCP 的妥协点

- **不暴露 Symbol 动态调用**：rpcserver 对错误的 `dlsym` 调用没有段错误防护，一次错误参数就断连。MCP 工具集限定在"已验证安全的子系统"（reports/fs/processes/accessibility/keychain/preferences），不开放通用 `symbols.xxx()` 逃生口。
- **不保留进程内句柄**：`c.fs.open(path)` 返回的文件对象不跨 MCP 调用保存——会话性状态（如 log tail offset）在 server 内存里用 `{path: offset}` 字典维护，每次调用用 `read_file` 按 offset 读新增。这避免了"文件句柄在 RPC 侧被垃圾回收"的坑。
- **对 accessibility 会话**：`client.accessibility.enabled = True` 是全局开关，第一次调用 ax_* 工具时自动打开；不关闭。

---

## 四、初版工具集

### 4.1 目标：覆盖三大高频场景

| 场景 | 对应工具 |
| --- | --- |
| 崩溃检测 | `crashes_clear`、`crashes_list`、`crashes_read` |
| 日志查看 | `system_log_read`、`log_tail` |
| 进程存活 / 卡死诊断 | `process_alive`、`process_list`、`process_backtraces` |
| 无障碍交互 | `ax_press`、`ax_insert_text`、`ax_press_sequence` |
| 文件验证 | `fs_read`、`fs_exists`、`fs_listdir` |
| 偏好验证 | `prefs_get_dict` |
| 钥匙串验证 | `keychain_query_generic` |

### 4.2 工具详细签名

```
crashes_clear(prefix: str) -> int
  清除指定前缀的崩溃报告，返回清除条数。

crashes_list(prefix: str) -> list[str]
  返回匹配前缀的 .ips 文件路径列表。

crashes_read(path: str) -> str
  读取单份 .ips 崩溃报告全文。

system_log_read() -> str
  一次性读取 /var/log/system.log（可能很大，调用端注意裁剪）。

log_tail(path: str = "/var/log/system.log", key: str = "default") -> str
  增量读取日志。server 内部维护 {key: offset}，首次调用返回当前末尾
  位置的空串并记录偏移；后续调用返回自上次调用以来的新增内容。

process_alive(basename: str) -> bool
  判定指定 basename 的进程是否存在。

process_list(grep: str | None = None) -> list[dict]
  返回 [{pid, basename, path}]，可选 grep 子串过滤。

process_backtraces(basename: str) -> dict
  返回 {pid, threads: [{tid, frames: [str, ...]}, ...]}。
  对应 rpcclient Process.backtraces()，拿到目标进程所有线程的调用栈。
  闭环中用途：应用进程仍存活但无响应（hang）时，据此判定是死锁、
  主线程被阻塞还是等某个 I/O。与 process_alive 互补——alive=True 但
  UI 操作没反应时，立刻调用这个工具 dump 堆栈供 Agent 分析。

ax_press(label: str, timeout: float = 10.0) -> bool
  按可见 label 精确匹配查找元素并 press。返回是否成功。
  首次调用时自动置 c.accessibility.enabled = True。

ax_insert_text(label: str, text: str, timeout: float = 5.0) -> bool
  先按 label 找到元素、press 获焦，再 insert_text。

ax_press_sequence(labels: list[str]) -> list[bool]
  按顺序点击一系列 label，返回每个的成功标志。

ax_find_by_label_contains(substring: str) -> dict | None
  精确匹配绕不开动态文本时的逃生口。遍历 primary_app 元素树，
  找首个 label 包含 substring 的元素，返回其 {label, identifier, frame}。
  不执行任何操作——调用端拿到元素信息后自行决定点击坐标或继续用 ax_press。

fs_read(path: str, max_bytes: int = 10_485_760) -> bytes
  读取文件（base64 返回给 MCP 客户端）。默认上限 10 MB。

fs_exists(path: str) -> bool
fs_listdir(path: str) -> list[str]

prefs_get_dict(bundle_id: str) -> dict
  读取指定 bundle 的 UserDefaults plist（等价于
  c.preferences.cf.get_dict(application_id=bundle_id)）。

keychain_query_generic() -> list[dict]
  返回通用密码条目列表（敏感，慎用）。
```

### 4.3 不做的事（显式排除）

- Symbol / ObjC 动态调用入口
- HID 触控注入（vphone-mcp 已覆盖，职责不重叠）
- 截图（vphone-mcp 有且更轻量）
- WiFi / Bluetooth / Power 开关（非验证闭环路径）
- 内存读写（peek/poke）

### 4.4 HAR 网络抓包（2026-04-17 实测通过，纳入 v1）

**结论**：机制在 vphone DEV 变体上端到端走通。对走 CFNetwork/NSURLSession
的业务 App，能抓到 HTTPS 请求与响应的**明文正文**（URL、headers、body），
无需 MITM、无需证书注入。落地方式和最初的设想不同——HAR 条目**不落盘为
文件**，而是作为 os_log 消息发射，需通过 `pymobiledevice3 syslog collect` +
`log show` 谓词过滤读取。

#### 原理

rpcclient 的 `client.syslog` 子系统提供两个相关方法：

- `set_har_capture_global(enable: bool)` — 全局 HAR 日志捕获开关
- `set_harlogger_for_process(value: bool, pid: int)` — 为特定进程开启 HAR

底层是 Apple 在 CFNetwork 内部埋的诊断钩子 HARLogger。捕获位置在**应用 API
调用层**——HTTP 请求还没走到 TLS 加密之前就被记录，响应也是解密完之后才
记录。所以它看到的是应用真正发出去和收到的明文内容：URL、method、请求头、
请求体、响应头、响应体、时间戳，标准 HAR 1.2 JSON 格式。

`set_harlogger_for_process` 的实现机制（`clients/darwin/subsystems/syslog.py:330`）：
通过 ARM64 指令模式扫描在 CFNetwork.framework 定位一个未导出的全局 bool
变量，用 `process.poke()` 向**目标进程的同地址**写入 1 字节（iOS 系统框架
都在 dyld shared cache，所有进程同地址，因此跨进程 poke 有效）。同时调用
`set_har_capture_global(True)`，设 CFPreferences
`com.apple.CFNetwork.har-capture-global` = 远期日期、`har-body-size-limit` =
1 MB、将 HAR category 的 os_log level 置 DEFAULT，最后 post 通知
`com.apple.CFNetwork.har-capture-update`。

#### 与传统抓包对比

| | tcpdump / Wireshark | CFNetwork HAR logger |
| --- | --- | --- |
| 抓取位置 | 网卡层（TLS 密文） | CFNetwork 内部（TLS 之前/之后） |
| HTTPS 明文 | 需要私钥或 MITM | **直接可见** |
| 需要证书注入 | 是 | 否 |
| 作用范围 | 全流量 | 指定进程 |

#### 已知限制

1. **只捕获走 CFNetwork / NSURLSession 的流量**。iOS 上绝大多数应用走这条
   链路（URLSession 直用、AFNetworking、Alamofire 等）。以下会绕过：
    - 自带 TLS 栈的代码（直接调用 OpenSSL / BoringSSL 的 C 代码）
    - 原生 socket（raw TCP/UDP）
    - 某些不走 CFNetwork bridge 的 gRPC-Core 实现
    - WKWebView 请求走独立的 `com.apple.WebKit.Networking` 进程，需要
      额外为该 pid 开启 HAR 才能捕获
2. **HAR 条目只在请求完整生命周期结束时产出**——TLS 握手或 DNS 失败的
   连接（例如业务所依赖的内网隧道中断时），CFNetwork 根本没走到 HAR
   记录点，会抓到 0 条；这不是机制本身的问题。
3. **HAR JSON 正文不走 os_log redaction**：request/response headers 的
   Cookie、Authorization 等字段直接以明文进入 HAR JSON，无需先调
   `set_unredacted_logs(True)`。`set_unredacted_logs` 在这里是可选项，
   只影响 HAR 之外的诊断日志。

#### HAR 条目的输出与读取路径

HAR 条目作为 **os_log 消息** 发射：
- subsystem = `com.apple.CFNetwork`
- category = `HAR`
- 消息正文（`eventMessage`）是一整段 HAR 1.2 JSON 字符串

自然持久化由系统 tracev3 环形缓冲管理（`/var/db/diagnostics/`），容量有限、
会被冲刷，因此**不能**用"打开 HAR → 读本地文件"的方式拿数据，必须在捕获
窗口内把 os_log 导出来。

读取方式有两条：

1. **Collect + log show（推荐，支持按 subsystem/category 精确过滤）**：
   ```bash
   pymobiledevice3 syslog collect <out_dir>   # 产出 tracev3 + dsc + Info.plist
   # 将 out_dir 内容移进 *.logarchive 目录
   /usr/bin/log show --archive <dir>.logarchive \
     --predicate 'subsystem == "com.apple.CFNetwork" AND category == "HAR"' \
     --info --debug --style ndjson
   ```
   `log show` 是 macOS 自带工具，在 MCP server 所在 host 上运行。

2. **Live 流（文本 grep，不支持谓词）**：
   ```bash
   pymobiledevice3 syslog live --match CFNetwork
   ```
   只能字符串匹配粗筛，HAR JSON 会散落在其他 CFNetwork 日志里，精度远低
   于 `log show --predicate`。

#### MCP 工具形态

`pymobiledevice3 syslog collect --start-time <unix_ts>` 实测是**一次性**命令
（约 4-5 秒拖回指定时间段的 tracev3 快照后退出），不需要常驻子进程；同时
`set_harlogger_for_process` 是一次性 RPC 调用，开启后 CFNetwork 就持续把
HAR 条目写进系统 os_log。两者结合使得工具可以做成"mark / fetch-since"
的紧凑形态：

```
har_enable(bundle_id: str) -> float
  查 bundle_id 对应的 pid → 调 c.syslog.set_harlogger_for_process(True, pid)
  → 记录 {bundle_id: (pid, enabled_at)} 到 server 内存 _har_active 里
  → 返回当前 unix 时间戳（调用方保留作为后续 fetch_since 的 mark）。

har_fetch_since(bundle_id: str, since: float) -> list[dict]
  运行 pymobiledevice3 syslog collect --start-time <since> → 整理成
  .logarchive → log show --archive <dir> --predicate 'subsystem ==
  "com.apple.CFNetwork" AND category == "HAR"' --info --debug --style
  ndjson → 逐行解析 JSON 的 eventMessage 字段（内嵌 HAR JSON），按
  processImagePath 的可执行文件名过滤到目标 bundle → 返回 HAR 条目列表。
  可反复调用，每次传入的 since 可以是上一次 fetch 的时间戳（增量拉）。

har_disable(bundle_id: str) -> None
  c.syslog.set_harlogger_for_process(False, pid) → 从 _har_active 移除；
  若 _har_active 已空则 c.syslog.set_har_capture_global(False) 一并关掉
  全局 pref。
```

#### 崩溃恢复与启动清理

HAR 的开启状态分布在两处：**全局 CFPref**（持久化，跨设备重启）与**每进程
内存字节**（进程死了就没）。CFNetwork 发请求前会先查全局 pref——全局关
掉后，所有残留的 per-pid 字节自动失活。因此清理只需要认准"全局 pref"
这一条。

MCP server 启动时（首次 rpcclient 连接建立后）**必须**执行一次启动清理，
覆盖上一次 server 被 SIGKILL / 崩溃导致 `har_disable` 没跑完的场景：

```python
def on_mcp_server_start(client):
    # 纪律性复位：清掉上一轮遗留的全局 HAR 开关。
    # 若本轮有 har_enable 调用，会再由 set_harlogger_for_process 内部重新
    # 置上——这个操作幂等、无副作用。
    client.syslog.set_har_capture_global(False)
```

正常关闭路径走 atexit：

```python
def on_mcp_server_exit(client):
    if _har_active:
        client.syslog.set_har_capture_global(False)
```

最坏情况（SIGKILL、物理断电）两条路径都不跑——此时全局 pref 仍是打开
状态，设备会继续往 os_log 写 HAR 条目。唯一影响是"tracev3 缓冲被冲得
稍快 + 轻微性能开销"，功能正确性不受影响，下次 MCP 启动时启动清理
会兜住。

#### 其他实现约束

- **必须**在 MCP server 所在 host（macOS）上运行 `log show`。iosbinpack
  里的 iOS `log` CLI 不负责读 logarchive。
- `pymobiledevice3 syslog collect` 输出的目录结构需要重命名/移入
  `*.logarchive` 目录才能被 `log show --archive` 识别。
- `_enable_har_global()` 首次调用要扫描 CFNetwork 文本段反汇编，耗时
  数百毫秒，地址应在 MCP server 进程内**缓存**，之后每次 `har_enable`
  只是 poke 一字节，ms 级。
- bundle_id → pid 的解析不能只看进程 basename（例如小云雀 App 的可执行
  文件名是 `Pippit`，亲邻开门是 `Runner`，都和 bundle_id 无关）。需要
  扫 `/private/var/containers/Bundle/Application/*/*.app/Info.plist`，
  按 `CFBundleIdentifier` 反查 `CFBundleExecutable`，再用
  `processes.get_by_basename` 拿 pid。封装成 `bundle_id_to_pid(bundle_id)`。
- 若要抓 WKWebView 流量，`har_enable` 实现里要同时给
  `com.apple.WebKit.Networking` 进程开启。

#### 端到端验证记录

**MobileSafari 导航 neverssl.com**（2026-04-17）：10 秒捕获窗口内产出
22 条 HAR，其中 15 条来自 MobileSafari，其余散落在 itunescloudd、
WeatherWidget、rtcreportingd 等系统进程。单条 HAR JSON 含 `response.content.text`
字段，直接给出 HTTPS 响应体明文（如 `https://bag.itunes.apple.com/bag.xml`
的 JSON 响应）。

**业务 App 验证（com.bytedance.commercepro / Pippit）**：在内网隧道可用
的前提下，10 秒窗口内产出 9 条 HAR，覆盖业务真实端点，例如：

```
POST https://internal-api.feishu.cn/collect/log/v1/   → 200 application/json (387 bytes)
GET  https://vas.snssdk.com/vod/settings/v1?...       → 200 application/json (314 bytes)
```

以及多条 `data:image/...;base64,...` 内联图片请求。POST 请求体、响应体、
headers 均以明文出现在 HAR JSON 中。

---

## 五、实现要点

### 5.1 代码结构（对标 vphone-mcp）

```
mcp/
├── DESIGN.md              (本文件)
├── pyproject.toml
├── README.md
└── rpc_mcp/
    ├── __init__.py
    ├── server.py          # FastMCP 入口 + @mcp.tool() 定义
    ├── connection.py      # 连接管理（懒连接 + 自动重连）
    └── state.py           # log_tail offset 等会话级状态
```

### 5.2 连接管理

- **懒连接**：server 启动不连 rpcserver，首次工具调用触发。
- **单连接复用**：模块级 `_client` 变量，所有工具共享。
- **自动重连**：捕获 `rpcclient.exceptions.*` / `ConnectionError`，最多重试一次重建 ClientManager。
- **连接配置**：默认 `127.0.0.1:5910`，可通过环境变量 `RPC_MCP_HOST` / `RPC_MCP_PORT` 覆盖。

### 5.3 会话状态

在 server 进程内存里维护：
```python
_log_offsets: dict[str, int] = {}   # key -> byte offset
_ax_enabled: bool = False           # 是否已触发 accessibility.enabled = True
```

**不持久化**——MCP server 每次 Claude Code 重启都是新的，符合"每个 session 独立"的闭环语义。

### 5.4 错误处理

- 所有工具顶层 try/except：连接错误转 `RuntimeError("connection lost, will retry")`，可读的错误消息给 LLM。
- `ElementNotFoundError` 不抛，`ax_press` 返回 `False`（因为"找不到"是有效的业务反馈，Agent 会据此决定下一步）。
- 段错误（rpcserver 崩溃）无法预防，靠自动重连让 Agent 能恢复。

---

## 六、下一轮对话的起点

新会话开始时，可以走两条路径之一：

- **路径 A（推荐）**：**"继续 rpc-mcp 的实现，从 `pyproject.toml` 和 `server.py` 骨架开始"**。
  HAR 不确定性已在 2026-04-17 实测解除（见 §4.4），把 HAR 纳入 v1 或 v1.1 均可。
- ~~路径 B（如果需要先解决 HAR 不确定性）：调研 §4.4 HAR 抓包的可用性~~
  **已完成**，结论见 §4.4.5：HAR 机制在 vphone DEV 变体上可用，能抓到 HTTPS
  响应体明文；不能抓 TLS 握手就失败的 App（如开启 pinning 的小云雀）。

### 6.1 路径 A：实现顺序

1. `pyproject.toml` + 包骨架（参照 `../../vphone-mcp/`）
2. `connection.py`：懒连接 + 单次重连
3. `server.py` 工具骨架（先做 4 个最高价值的）：`crashes_list`、`crashes_read`、`process_alive`、`ax_press`
4. 端到端验证（vphone + 预装 rpcserver + 新 MCP）
5. 补齐剩余工具（含 `process_backtraces`）
6. 写 `README.md` + Claude Code 集成说明（`.mcp.json` 配置片段）
7. 回填 `self-working/PROGRESS.md` 的 Phase 3.3 状态

### 6.2 路径 B：HAR 调研清单

见 §4.4 的"待确认的事实"。主要步骤：

1. 阅读 `src/rpcclient/rpcclient/ios/syslog.py`，搞清 `set_harlogger_for_process` 的参数和底层实现。
2. 在 vphone DEV 变体上起一个已知走 URLSession 的应用。
3. 开 HAR、触发一次 HTTPS 请求、关 HAR。
4. 在 `/var/mobile/Library/Logs/`、`/var/log/`、`/tmp/` 等目录搜新出现的 .har 文件。
5. 用 HAR 查看器（浏览器 devtools / Paw）打开文件，确认是否包含请求体和响应体的明文。
6. 结论写回 §4.4，决定是否进 v1 MCP。

---

## 七、遗留问题（对话结束时未决）

- `log_tail` 的 key 语义是否需要自动按 path 归一化？（当前设计是显式传）
- `keychain_query_generic` 是否要默认脱敏（屏蔽 `v_Data` 字段）？敏感但 Agent 验证 token 写入时又需要。
- Phase 3.3 另外两项（Symbol 白名单、连接管理封装）是否在 MCP 层内解决，还是单独沉淀？当前文档倾向：连接管理在 MCP 内部吃掉、Symbol 白名单因不暴露 Symbol 而不再是问题。
