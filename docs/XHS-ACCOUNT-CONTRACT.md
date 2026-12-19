# 小红书账号四维事实契约（1212 减法重构，contract_version = 2）

本文件是读取组件（Go，`link-brain-reader`）、Python（`link_brain`）、插件（`main.src.js`）三层之间**唯一**的账号事实契约。
旧规则（歇 5 分钟自动解除、主页自查解除、问题面板反推登录、从日志中文反解析控制状态）全部作废，见文末「已删除」。

## 1. 四维事实，各有唯一生产者

| 维度 | 唯一写入者 | 存储 | 读取方 |
|---|---|---|---|
| 登录 `auth` | Go：真实页面登录态证据（`PageLoginState=="user"`、扫码/登录窗口成功、明确 `guest`/主动退出） | `<profile>/auth-state.json` | Python、插件只读 |
| 平台限制 `restrictions` | Go：页面风控探针 / 接口拒绝 | `<profile>/risk-hold.json`（v2：`{"version":2,"holds":[…]}`，兼容读旧的单对象格式） | Python、插件只读 |
| 任务执行 | 正在跑任务的 Python 进程；Go 提供 `active_operation` | `sync-status.json` / `comments-fill-status.json` | 不参与登录判断 |
| 归档完整性 | 入库 / 附件 / 媒体各写自己的结果 | `source.json` / `manifest.json` / `meta.json` | 聚合端只读 |

**超时、BUSY、风控滑块、服务离线、评论限制、收藏限制都不得把 `auth.state` 改成 `logged_out`。**
`ACCOUNT_RISK` 不是掉登录。服务重启从 `auth-state.json` 恢复最后一次已知事实。

## 2. `GET /api/v1/login/session`（不开浏览器，随便轮询）

```jsonc
{
  "contract_version": 2,
  "auth": {"state": "logged_in|logged_out|unknown", "observed_at": "RFC3339|''", "evidence": "page_user|page_guest|login_window|qrcode|logout|...",
           "account_id": "", "nickname": ""},
  "restrictions": [
    {"scope": "global|favorites|comments", "code": "CAPTCHA_REQUIRED|ACCOUNT_RISK|NOT_LOGGED_IN|XHS_RATE_LIMITED|SUB_COMMENTS_COOLDOWN|SUB_PAUSE_AFTER_RISK",
     "since": "RFC3339", "until": "RFC3339|省略", "detail": "…", "tab": "", "want_tab": "", "incident_page": false,
     "evidence": "本机证据目录（只在 session 里给）", "release": "login|verify_same_scope|owner|time"}
  ],
  "active_operation": null | {"operation_id", "kind", "trigger", "priority", "account", "started_at", "state": "queued|running|cancelling", "cancel_requested": false},
  "build_info": {"executable", "revision", "dirty", "contract_version", "go_version"},
  // ↓ 向后兼容派生字段（老 Python 还在读）
  "logged_in": true|false|省略,   // = auth.state；unknown 时省略。只有 favorites/comments 限制时仍是 true
  "checked_at": "…",
  "risk_hold": null | {…},        // 只投影 scope=global 的那条（favorites/comments 不进这里，免得老客户端一刀切）
  "sub_comments_until": "…",      // comments 冷却到点
  "verify_result": "cleared|no_captcha_seen|fav_tab_not_verified|still_risk|not_read|not_logged_in|no_hold|window_failed",
  "state", "seq", "verifying", "lock", …
}
```

### 2.1 作用范围与拦截

| 触发 | 记为 | 拦什么 | 不拦什么 |
|---|---|---|---|
| 读收藏 / 专辑页签（`want_tab=fav`、`tab=fav`、收藏接口）弹 `CAPTCHA_REQUIRED` | `scope=favorites` | `/api/v1/favorites`、`/api/v1/boards*`、MCP `get_my_profile` | 单篇 `get_feed_detail`、附件、楼中楼；**不写 `last-risk.json`** |
| 楼中楼（`sub_comments`）限频 / 拒绝 | `scope=comments`（`SUB_COMMENTS_COOLDOWN`，24h 冷却） | 只关「展开更多回复」点击 | 正文、首屏评论；不改 `auth` |
| `NOT_LOGGED_IN` | `auth.state=logged_out` + `scope=global` | 所有自动碰号请求 | 人工登录 / 验证窗口、本地只读查询 |
| `ACCOUNT_RISK`（如 300011）或范围不明的拦截 | `scope=global` | 所有自动碰号请求 | 人工登录 / 验证窗口；**不改 `auth`** |
| `XHS_RATE_LIMITED`（300013，非楼中楼） | `scope=global`，带 `until` | 冷却期内拦；到点后第一个正常请求即自探，成功才解除（沿用 1015 既有机制） | — |

Go 两道闸都按请求所属范围精确拦：进门（`riskGuard` / `mcpRiskMiddleware`）+ 拿到 profile 锁之后、启动浏览器之前（`holdGuard`）。

### 2.2 解除只认同域证据

- 扫码 / 登录窗口成功 → 只更新 `auth` 并解除 `NOT_LOGGED_IN`。**绝不顺带清除 `ACCOUNT_RISK` 或 `favorites` 滑块。**
- 验证窗口（`POST /api/v1/verify/window`）：
  - `global` 验证码类：窗口里**出现过**风控、关窗前已消失、且已登录 → 解除；从没出现 → 保持，`verify_result=no_captcha_seen`。
  - `favorites`：窗口期间**实际观察到同域证据**才解除——出现过滑块且关窗前已消失；或停在收藏页签（`activeTab=fav`）且收藏接口回过 200 成功、页面无风控、已登录。
    从头到尾没到收藏页签 → 保持，`verify_result=fav_tab_not_verified`；到过收藏页签但没有成功回包也没见过滑块 → `no_captcha_seen`。
- `POST /api/v1/risk/probe` **已废除**：不开浏览器、不解除任何限制，固定回 `{"result":"disabled"}`。
- `POST /api/v1/risk/clear`：只给人显式确认（插件「我确认没事」）；任何自动流程不得调用。
- 人工入口零阻断：`/login/window`、`/verify/window`、`/login/qrcode` 永远可进（只和另一个开着的登录/验证窗口互斥），并自动抢占后台操作（见 §4）。

## 3. 准入计数与用号账本（Go 是唯一记录者）

- 调用方传 `operation_id / trigger / priority / account`：HTTP 头 `X-LWA-Operation-Id`、`X-LWA-Trigger`、`X-LWA-Priority`（`background|foreground|manual`）、`X-LWA-Account`，或 JSON body / MCP 参数同名字段。
- Go 在**拿到 profile 锁之后、启动浏览器之前**：先持久更新 `<profile>/admission.json`（每类操作的最近时刻、当日次数），再原子追加一行 `{"phase":"attempt"}` 到用号账本；
  结束 / 取消 / 报错补一行 `{"phase":"outcome"}`。楼中楼每次点击**之前**先记 `sub-expand.json`。
- **写盘失败 → 本次自动操作中止（fail-closed，`ADMISSION_WRITE_FAILED`），绝不归零放行。**
- 账本路径：环境变量 `XHS_ACTION_LOG`（Python `reader_env()` 设成 `~/.link-brain/account-actions.jsonl`），否则 `<profile>/account-actions.jsonl`。
  跨进程互斥：同目录 `account-actions.jsonl.lock`（独占创建，30 秒陈旧接管）；行内剔除 `\x00`。
- 收藏 / 专辑最小间隔（10 分钟）的「上次时刻」落在 `admission.json`，重启不丢。
- 后台楼中楼默认每小时 ≤ `XHS_SUB_PER_HOUR=6`（`sub-per-hour.json` 仍可调）。

账本行（Go 写）：
```json
{"ts":"…","source":"reader","phase":"attempt|outcome","operation_id":"…","action":"favorites|boards|note|comments|attachments|related_file|search_token|login_check|profile|other",
 "kind":"…","trigger":"…","priority":"…","account":"…","ok":true,"code":"","secs":1.2,"detail":"…"}
```
Python 不再为经过读取组件的同一次操作重复写行（`actionlog.record` 只给 Python 自己的本地动作）。

## 4. 取消与让锁

- `POST /api/v1/operations/cancel`，body `{"operation_id": "…"}` 或 `{"preempt_background": true}`，可选 `"wait_ms": 15000`：
  取消目标操作的服务端 context；`wait_ms>0` 时等到浏览器完成 `persistSessionCookies → Close → unlockProfile` 才回 `released=true`。
- 被取消的详情抓取：首屏正文与首屏评论快照已取到就照常交回，`comment_load = {partial: true, stop_reason: "cancelled"}`。
- 浏览器收尾用独立的有界 context；**不得用强杀 Chrome 让锁**（强杀只留给既有看门狗的卡死兜底）。
- 人工登录 / 验证窗口打开前，Go 自动 `preempt_background`，后台秒级安全让路。
- Python 后台持锁期间看到 `lock_wanted()` / 停止请求 / 超时：先调 cancel（带 `wait_ms`），等 Go 回 `released`，才释放账号锁、写「已停止」。

## 5. Python 侧接口（`link_brain.sources.xiaohongshu.accounts`）

- `session_facts(session) -> {auth, restrictions, active_operation, build_info}`：新 Go 直接取；老 Go 由 `logged_in` / `risk_hold` 派生（`risk_hold` 当 `global`）。
- `blocking_restriction(scope, session=None)`：`scope ∈ general|favorites|comments`，返回生效中的那条或 `None`。
- `check_admission(scope='general')`：有拦截就抛 `ReaderError('RISK_HOLD', hold=…)`（限频冷却抛 `XHS_RATE_LIMITED`），一页不开。`check_risk_hold()` = `check_admission('general')`。
- `new_operation(kind, trigger='', priority='background') -> dict`；`cancel_operation(operation_id=None, *, preempt_background=False, wait_ms=15000) -> dict`。
- `runtime_info() -> {python_executable, link_brain_file, version}`。
- 账号状态行（`login --status --json` / `accounts` 状态）新增：`auth_state`（`logged_in|logged_out|unknown`）、`auth`、`restrictions`（公开视图，无本机路径）、`build_info`、`runtime_info`。
  **只有 `auth_state == "logged_out"` 或 `code == "NOT_LOGGED_IN"` 才允许出现「未登录 / 重新扫码」文案。**

## 6. 已删除（不得再加回）

- `accounts._pause_and_clear` 及 `api()` / `check_risk_hold()` 里「撞验证歇 5 分钟自动 `/risk/clear` 重发」。
- `risk_autoprobe.go` 自动开主页自查解除；`night_captcha.recover` 自动 probe 分支；夜跑 PS1 的 `Invoke-CaptchaRecover`。
- `comment_fill._deep_login_state` 后台 `/api/v1/login/status` 开页深查（及 `setup/pipeline.py` 对它的借用）。
- `problems.reconcile_account()` 读面板时调 `sync_state.account_ok()` 改账号结论的副作用。
- 后台批处理 / 补评论自动 `restricted.retry_with_fresh_token`（只保留用户显式单篇手动触发）。
- `actionlog` 的 `collect_pause / collect_quiet_left / repeat_pause / consecutive_fail_pause / note_collect_hold` 作为准入控制源；`problems._risk_incident` 中文反解析。
- `loginGuard()`「存在非掉登录熔断就 423 拒绝打开登录窗口」。
