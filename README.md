# Codex Persistent Agent2API 号池透传代理

> 给 Codex 客户端用的本地**账号池透传代理 + 实时看板 + 一键守护**。
> 从本机 Agent2API 的账号库里只读加载 `codex-subscription` 账号，自动轮换 / 粘性会话 / 固定账号 / 手动顺位 / 5h 预热 / 429 冻结探测，一个 `start-pool.bat` 同时拉起 Agent2API(3065) 和代理(3070)。

仓库地址：<https://github.com/huhan0112/codex_persistent_agent2api>

---

## 1. 它解决什么问题

```
 Codex 客户端 / 任意 OpenAI 兼容客户端
        │  base_url = http://127.0.0.1:3070/v1
        ▼
 ┌──────────────────────────────┐        出口代理 127.0.0.1:7890（可配）
 │  proxy.py  :3070  号池代理    │ ─────────────────────────────┐
 │  · 原样透传请求体（不破坏      │                               ▼
 │    reasoning.context=all_turns）│               chatgpt.com/backend-api/codex
 │  · 选号：固定 > 粘性 > 顺位/轮询│
 │  · 401/402/403/429/5xx 自动换号│
 │  · 429 冻结 + 后台探测额度     │
 │  · 5h 预热 / 账号冻结恢复      │
 │  · 内置网页看板（默认 http://127.0.0.1:3070/）
 └──────────────┬───────────────┘
                │ 只读（sqlite ro + 解密）
                ▼
 ~/.agent2api/agent2api.db  ◄────  Agent2API :3065（agent2api.exe，管理/刷新账号 token）
 ~/.agent2api/account.key           pool.py 同时守护这两个进程
```

- **不修改 Agent2API**：它是闭源单 exe，本代理独立运行在 3070，只读它的 SQLite 账号库；
- **不落盘任何凭据**：账号 token 每次从 `agent2api.db` 解密读取，仓库里没有密钥；
- **一个窗口跑整套**：`pool.py` 守护 3065（Agent2API）+ 3070（代理），2 秒探活，挂了自动拉起，关窗口两个一起停。

---

## 2. 目录

| 文件 | 作用 |
|---|---|
| `proxy.py` | 核心：3070 HTTP 代理 + 选号/粘性/固定/顺位/预热/冻结探测 + 内嵌看板（v1.4） |
| `pool.py` | 统一守护/启动器：自动找 Python、Node、Agent2API；`--open` / `--status` / `--check` |
| `desktop_app.py` | 桌面 App（原生 Win32 + GDI+）：一个窗口呈现整个看板，进程内嵌代理并守护 Agent2API |
| `apptest.py` / `cap.py` | 桌面 App 的自动化测试辅助（模拟点击/滚轮、窗口截图） |
| `dump_accounts.js` | 用 `~/.agent2api/account.key` 解密 DB 里的账号行（AES-256-GCM），输出 JSON 给 `proxy.py` |
| `start-pool.bat` | 双击入口：自动定位 Python 后运行 `pool.py --open` |
| `start-proxy.bat` | 只单独启动 3070 代理（调试用；需要 Agent2API 已在跑） |
| `config.example.json` | 可选配置示例（复制成 `config.json` 生效） |
| `.gitignore` | 忽略日志、运行态文件、`config.json` 等 |
| `README.md` | 本文档 |

运行后会生成（均已被 `.gitignore` 忽略）：
`pool.log`、`proxy.log`、`agent2api-watchdog.log`、`pinned_account.json`（固定账号）、`order.json`（自定义顺位）、`usage_stats.json`（**累计** Token 用量统计：总计 / 按天 / 按模型 / 按账号，本机持久化）。

---

## 3. 另一台机器的前置条件

Windows 10/11，并准备：

1. **Agent2API**：已安装（默认 `C:\Program Files\Agent2API\agent2api.exe`），并且至少登录/启用了一个 Codex 账号，生成了
   - `%USERPROFILE%\.agent2api\agent2api.db`
   - `%USERPROFILE%\.agent2api\account.key`
2. **Python 3.10+**：仅**源码方式**需要（`py -3` 或 `python` 在 PATH 中）；**exe 方式免装 Python**。用 WorkBuddy 时可直接用其内置 Python（`%USERPROFILE%\.workbuddy\binaries\python\versions\*\python.exe`）。
3. **Node.js 18+**：默认路径 `C:\Program Files\nodejs\node.exe`，或已加入 PATH；用于解密账号库。
4. **可用的 HTTP 出口代理**：默认 `http://127.0.0.1:7890`（Clash 等）；端口不同就写进 `config.json` 的 `outboundProxy`。
5. 端口 `3065`、`3070` 未被占用（可按第 5 节改端口）。

> 另一台机器只要已有 Agent2API 且号池里有号，就**不需要再手工配置账号**：clone 下来双击 `start-pool.bat` 即可。

---

## 4. 快速开始

**方式 A · 零安装（推荐，换机部署用这条）**：到 [Releases · v1.5](https://github.com/huhan0112/codex_persistent_agent2api/releases/tag/v1.5)
下载 `CodexPool.exe` 和 `node.exe` 放到**同一个目录**（目标机已装 Node.js 就不用下 node.exe），双击 `CodexPool.exe` 即可——
进程内启动 3070 号池代理 + 自动拉起守护 Agent2API，不用装 Python，也不用 clone 仓库。
需要改端口/出口代理时才建 `config.json`（第 5 节）；运行日志、`pinned_account.json`、`order.json`、`usage_stats.json` 都生成在 exe 同目录。

**方式 B · 源码**：

```text
git clone https://github.com/huhan0112/codex_persistent_agent2api.git
cd codex_persistent_agent2api
```

- 直接双击 `start-pool.bat`；或命令行：

```powershell
py -3 pool.py --check      # 先自检：Python/Node/Agent2API/DB/key/端口
py -3 pool.py --open       # 启动并守护两者，自动打开看板
py -3 pool.py --status     # 仅查看两端口状态
```

打开看板 **<http://127.0.0.1:3070/>**，把客户端的 `base_url` 设为 **`http://127.0.0.1:3070/v1`**（API Key 随便填，代理不使用它），模型照旧（如 `gpt-6.3-astra`）。

客户端请求形如：

```
POST http://127.0.0.1:3070/v1/responses
Authorization: Bearer <任意>
Content-Type: application/json
```

> Codex CLI / 桌面端的 provider 配置把 base_url 指向 3070 即可；请求体字节原样透传，`reasoning.context=all_turns`、`prompt_cache_key` 等不会丢。

### 4.1 桌面 App（推荐）：CodexPool.exe

不想开浏览器的话，直接用桌面 App——它是纯原生 Win32 + GDI+ 窗口（非网页壳），把看板、告警、顺位编辑、固定/预热/刷新全部搬进了同一个窗口：

- **双击 `CodexPool.exe`** 即可：进程内启动 3070 号池代理 + 自动拉起并守护 Agent2API（3065）。
- 关闭窗口只停掉**自己启动**的服务：若 3070/3065 已有实例在跑，App 会直接复用、退出时不杀它们。
- 窗口内可直接操作：切换排序（按周额度/按顺位）、点 `#n` 编辑消耗顺位、▲▼ 微调、固定/取消固定、预热、刷新号池、关闭告警、请求日志筛选。
- 端口/路径等仍读同目录 `config.json`（见第 5 节）；`pinned_account.json` / `order.json` 也写在 exe 同目录。
- 运行日志在 exe 同目录 `proxy.log`。

自行重新打包（本机装有 Python + PyInstaller）：

```powershell
pip install pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --noconsole --name CodexPool --add-data "dump_accounts.js;." desktop_app.py
# 产物：dist\CodexPool.exe
```

源码方式直接跑：`python desktop_app.py`（可用 `PROXY_PORT` 环境变量换端口测试）。

---

## 5. 配置（环境变量 > `config.json` > 默认值）

复制 `config.example.json` 为 `config.json` 按需修改：

| `config.json` 键 | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| `proxyPort` | `PROXY_PORT` | `3070` | 号池代理监听端口 |
| `gatewayPort` | `GATEWAY_PORT` | `3065` | Agent2API 网关端口（守护探活用） |
| `outboundProxy` | `OUTBOUND_PROXY` | `http://127.0.0.1:7890` | 访问 chatgpt.com 的出口代理 |
| `agent2apiExe` | `AGENT2API_EXE` | 自动搜索 | `agent2api.exe` 路径；找不到时只监控 3065、不代拉起（可自行先启动 Agent2API） |
| `agent2apiKey` | `AGENT2API_KEY` | 空 | 仅用于探活 `/v1/models` 的 Bearer；留空也能正常判活 |
| `nodeDir` | `NODE_DIR` | 自动搜索 | Node 所在目录（供 `dump_accounts.js` 使用） |

`proxy.py` 还支持以下环境变量（同样可由 `pool.py` 透传）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `OUTBOUND_PROXY` | `http://127.0.0.1:7890` | 同上 |
| `PROXY_PORT` | `3070` | 同上 |
| `PIN_PROBE_INTERVAL` | `60` | 固定账号冻结时后台探测间隔（秒） |
| `WARMUP_MODEL` | `gpt-6-luna` | 5h 预热使用的模型（预热请求很小，luna 计费/耗额度更低） |

---

## 6. 用 WorkBuddy 在另一台机器上无痛部署

前提：那台机器已安装并登录 **Agent2API**（号池里有可用号），且装有 WorkBuddy。在 WorkBuddy 中新建会话，把下面这段直接发给它即可（它会读本 README 并完成剩余步骤）：

```text
请把 https://github.com/huhan0112/codex_persistent_agent2api.git 部署到本机并启动：
1. 克隆仓库到当前工作区（目录 codex_persistent_agent2api）。
2. 按 README 第 3/4 节先跑 `python pool.py --check`，检查 Python、Node、agent2api.exe、~/.agent2api/agent2api.db、~/.agent2api/account.key 是否存在；
3. 本机已安装 Agent2API，请优先使用 README 的自动探测；如路径或出口代理端口不是默认值（7890），帮我写 config.json；
4. 用 workbuddy 自带 Python（或 py -3）运行 pool.py --open（后台常驻），确认 http://127.0.0.1:3070/health 与 /api/state 返回正常、账号数 > 0；
5. 最后把看板地址 http://127.0.0.1:3070/ 和账号列表（打码邮箱前缀）发给我。
```

WorkBuddy 里也可以直接让它在终端跑：

```powershell
git clone https://github.com/huhan0112/codex_persistent_agent2api.git
cd codex_persistent_agent2api
python pool.py --check
python pool.py --open
```

自动探测顺序（`pool.py`）：
- Python：WorkBuddy 内置 Python → `py -3` → PATH 里的 `python`（`start-pool.bat` 逻辑相同）；
- Node：PATH → `config.nodeDir` → `C:\Program Files\nodejs`；
- Agent2API：`AGENT2API_EXE` → `config.agent2apiExe` → `%ProgramFiles%\Agent2API\agent2api.exe` → `%ProgramFiles(x86)%` → `%LOCALAPPDATA%\Agent2API` / `%LOCALAPPDATA%\Programs\Agent2API` → PATH 里的 `agent2api`。

> 如果另一台机器没有 WorkBuddy 内置 Python，安装任意 Python 3.10+ 并勾选 “Add to PATH” 即可。

---

## 7. 核心逻辑说明

### 7.1 账号加载（只读）

- `load_accounts()` 从 `~/.agent2api/agent2api.db` 读 `provider='codex-subscription' AND enabled=1` 的加密行，调用 `node dump_accounts.js` 用 `~/.agent2api/account.key` 解密（AES-256-GCM）。
- 同邮箱多行保留 `expiresAt` 最新的一条；过滤 `needsRelogin`（授权失效）和已过期 token，记录到 `reloginAccounts` / `expiredAccounts` 供看板告警。
- 内存缓存 300 秒；`/api/refresh` 或 401 时会强制重读 DB。
- 代理**不写 DB、不刷新 refresh token**；token 由 Agent2API 维护，代理只在 401 时重读 DB 拿新 token 原地重试一次。

### 7.2 选号顺序（`pick_order`）

优先级从高到低：

1. **固定账号（pin）**：存在且未冻结时永远排第一、只消耗它；若它冻结/耗尽，本次沿队列用其他可用账号兜底，后台每 `PIN_PROBE_INTERVAL`（默认 60s）探测，恢复后自动切回固定账号。
2. **粘性会话（sticky）**：同一会话（`prompt_cache_key` / session 头）优先回到上次成功的账号，保护 prompt cache。
3. **其余账号**：按"消耗顺位"（`/api/order`，看板可编辑）排列，两种模式：
   - `rr`（默认）：每次请求顺位起点后移一位，在未冻结账号间**轮流消耗**；
   - `fill`：始终从第 1 顺位开始，**冻结/失败才顺延**到下一顺位。
4. 请求失败处理：401（token 过期→重读 DB 重试一次，无新 token 则换号）、402/403/429/5xx → 自动换下一个账号；429 会把账号冻结（普通号 300s 后探测解冻，固定号 60s）。
5. 全部账号都冻结时进入 `ALL_FROZEN_FALLBACK` 兜底尝试。

### 7.3 5h 额度窗口与预热

- 账号的 5h 窗口是**窗口内首次请求开始固定 5 小时倒计时**，窗口已开启时再次请求不会重置倒计时（只会消耗少量额度）。
- 看板上的「预热」= 用该账号发一条极小请求（`effort=disabled, context=all_turns, 回复 OK`）激活 5h 窗口并重新探测额度，返回 `startedNow`（本次真正开启窗口）/ `windowState` / 前后余量对比。

### 7.4 额度口径

- 看板所有额度显示为**剩余百分比**（`100 - used`）：满额 100%，耗尽 0%；全局 `≤10%` 红、`≤40%` 黄。
- 剩余为 0 时显示灰色「额度耗尽」。
- 状态列：预热中 / 授权过期 / 授权失效 / 额度耗尽（灰）/ 周额度耗尽（灰）/ 限流冷却 / 探测失败 / 探测中 / 即将过期 / 可用。

### 7.5 看板（`http://127.0.0.1:3070/`）

- 2 秒轮询 `/api/state`；白底浅色主题，含 KPI、固定账号横幅、告警条、号池账号卡片、请求日志（筛选 chips / 账号 / 搜索）。
- 号池账号面板：
  - `周余量 / 消耗顺位` 切换列表排序（默认周余量降序）；
  - `消耗：轮询 / 消耗：顺位` 切换真实消耗模式（`/api/order`）；
  - 每行最左 ▲▼ 调整顺位；点击蓝色 `#n` 徽标可直接输入 1~N 改顺位；**编辑顺位不会改变列表当前排列**，只改变消耗优先级；
  - 每行可「预热」「固定 / 取消固定」。
- 告警条（账号冻结 / 账号被剔除 / 双向登录冲突 / 账号库读取失败）右上角可关闭；关闭仅内存生效，刷新页面后恢复。

---

## 8. API 速查

| 方法 & 路径 | 说明 |
|---|---|
| `GET /` | 网页看板 |
| `GET /health` | `{ok, accounts, version}` |
| `GET /v1/models` | 透传 Agent2API 的模型列表 |
| `POST /v1/responses` / `POST /v1/chat/completions` | 透传请求到上游并自动选号 |
| `GET /api/state` | 完整状态：账号、额度、冻结、粘性、固定、顺位、事件日志等 |
| `GET/POST /api/refresh[?probe=0][&unfreeze=1]` | 强制重读 DB（可选探测额度 / 解除冻结） |
| `POST /api/warmup` | `{"account": "email|前缀|pN|all"}` 发预热请求并探测额度 |
| `POST /api/pin` | `{"account": "email|前缀"}` 固定消耗；`{"account": ""}` 取消固定 |
| `GET /api/order` | 当前消耗模式、已保存顺位、实际生效顺序（含每个账号剩余额度） |
| `POST /api/order` | `{"order": ["邮箱或前缀", ...], "mode": "rr"|"fill", "reset": true}` |

示例：

```powershell
# 查看状态
curl http://127.0.0.1:3070/api/state

# 固定消耗到某个账号 / 取消
curl -X POST http://127.0.0.1:3070/api/pin -H "Content-Type: application/json" -d "{\"account\":\"marmot\"}"
curl -X POST http://127.0.0.1:3070/api/pin -H "Content-Type: application/json" -d "{\"account\":\"\"}"

# 调整消耗顺位 + 严格顺位模式；reset:true 恢复默认轮询
curl -X POST http://127.0.0.1:3070/api/order -H "Content-Type: application/json" -d "{\"order\":[\"damask\",\"marmot\"],\"mode\":\"fill\"}"
curl -X POST http://127.0.0.1:3070/api/order -H "Content-Type: application/json" -d "{\"reset\":true}"

# 预热某个账号
curl -X POST http://127.0.0.1:3070/api/warmup -H "Content-Type: application/json" -d "{\"account\":\"damask\"}"

# 重读 Agent2API 数据库并探测额度
curl -X POST http://127.0.0.1:3070/api/refresh
```

`/api/state` 关键字段：`accounts[].{email,priority,orderRank,usage,used5h/usedWeek,reset5hSec/resetWeekSec,frozen,frozenReason,nextProbeSec,sticky,warmup,pinned}`、`pinned`、`order`、`orderMode`、`events[]`、`reloginAccounts[]`、`expiredAccounts[]`、`dualHold[]`。

---

## 9. 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| 固定账号 / 顺位改了，但某个会话仍一直消耗旧账号 | 该会话被「粘性会话」绑定到旧账号（同一 `prompt_cache_key` 优先回到上次成功账号）。固定账号会覆盖粘性；或等该账号冻结/换新会话；也可以在代码里清除 `_sticky`（重启代理即清空）。 |
| 看板提示「授权失效，需重新登录」 | Agent2API 判定该号 refresh token 已被顶掉/失效，去 Agent2API 重新登录该号后点「刷新号池」。 |
| 「双向登录冲突」告警 | 本机 `~/.codex/auth.json`（桌面端/CLI）登录的邮箱同时也在号池里，两边各自刷新会互相顶掉 refresh token，导致一方失效。在桌面端退出该号（或换一个不在号池的账号登录），或在 Agent2API 禁用它，然后「刷新号池」。注意不要用网页端“登出所有设备”，会吊销服务端 token。 |
| 请求失败 / 429 | 检查 `outboundProxy` 是否为本机可用代理端口（默认 7890）以及是否在运行；查看看板请求日志的备注列。 |
| 401/5xx 后没有切换账号 | 看 `logs` 中 `rotate account ...` 日志；确认还有未冻结账号。 |
| `pool.py --check` 报 agent2api.exe 找不到 | 在 `config.json` 写 `agent2apiExe` 实际路径；若 Agent2API 已手动启动，`pool.py` 只监控 3065 也能正常工作。 |
| 端口被占用 | 改 `config.json` 的 `proxyPort` / `gatewayPort`，同时更新客户端 `base_url`。 |
| 预热后 5h 倒计时没变成 5h00m | 该账号的 5h 窗口之前已开启并在计时，预热不会重置（设计如此）；看板预热提示会显示「原窗口计时中」。 |

---

## 10. 安全说明

- 仓库不包含任何账号 token、refresh token、API Key、账号邮箱或本地路径；`config.json`、`pinned_account.json`、`order.json`、`*.log` 均在 `.gitignore` 中。
- 凭据只存在本机 `%USERPROFILE%\.agent2api\`，由 Agent2API 管理；`proxy.py` 以只读方式打开 SQLite，并仅在内存中解密使用。
- 代理只监听 `127.0.0.1`，不对外暴露；看板没有登录鉴权，请勿将端口映射到公网。

---

## 11. 版本

- **v1.6**：Token 计数改为**累计口径**并本地化保存。`usage_stats.json` 的每个按天/总计/按模型/按账号桶新增 `tokensTotal`（= 输入 + 输出，缓存读取已含在输入内）；`/api/state` 的 `usageStats` 增加 `accountTotals` / `modelTotals`，账号条目增加 `tokensUsed`；新增 `GET /api/stats`（累计视图，含文件路径与保留天数）与 `POST /api/stats/flush`（立即落盘）。看板 KPI 的「Token 用量」改为读持久化累计值（原来读最近 250 条内存事件、重启即归零），统计卡增加累计输入/输出与按模型累计，号池行增加「累计」标签，桌面 App 的指标列「成功」改为「累计」。落盘改为 5s 节拍并在退出/监听失败时同步 flush；`proxy.py` 单独运行时补上此前遗漏的 `stats_load()`（桌面 App 一直有调，源码直跑则每次从零开始）。
- **v1.5**：新增桌面 App `desktop_app.py`（原生 Win32 + GDI+ 抗锯齿，单窗口看板 + 进程内代理 + Agent2API 守护，单实例互斥，可 PyInstaller 打包成 `CodexPool.exe`）；新增 **历史 Token 用量统计**（按天持久化 `usage_stats.json`，保留 180 天，`/api/state` 返回 `usageStats`，网页版与桌面 App 都有统计卡）；`proxy.py` 修复 frozen exe 下 node 输出 GBK 解码崩溃。
- **v1.4**：`/api/order` 消耗顺位接口与看板顺位编辑（▲▼ / 点击 `#n` 输入 / 轮询-顺位模式切换）；`/api/pin` 固定账号 + 冻结兜底 + 60s 恢复切回；`/api/warmup` 5h 预热；`/api/refresh` 刷新号池；白底看板；`pool.py` 统一守护支持跨机自动探测与 `config.json`。
- **v1.3**：固定账号、5h 预热、剩余额度口径、刷新接口。
