# Changelog

All notable changes to **WinControl_MCP** are documented in this file.

---

## [v0.6.14] - 2026-12-31

### 人工审批 / 验证 / 登录门控自动置顶浏览器 (`worker_executor.py`, `test_v0613_req_wc_001.py`)
- **白话**：默认后台静默运行时，遇到需要人工点击的弹窗（如新绑定账号首次调用弹出的 `Allow / 始终允许` 审批卡片、人机验证或重新登录），以前浏览器可能留在最小化状态容易被漏看直到 `180s` 超时。现在一旦触发这类人工门控，程序会自动把对应账号的浏览器窗口恢复并弹出到屏幕最上层，并优先切到当前会话标签页，平时无人工操作时仍保持静默不抢焦点。
- **技术细节**：
  - **`worker_executor.py`**：在 `_make_worker_callbacks()` 的 `_on_human()` 回调中直接调用 `cdp_protocol.restore_chrome_window(ctx.port, preferred_url_substrings=...)`，按 `conversation_id` / `page_url` -> `/sorry/` -> `accounts.google.com` -> `gemini.google.com` 优先级恢复并置顶目标标签页窗口，异常仅记告警不中断任务上报；
  - **`test_v0613_req_wc_001.py`**：新增 `test_12_on_human_pops_browser_window_to_front` 覆盖 `approval` 门控自动置顶与会话 ID 优先级契约。

---

## [v0.6.13] - 2026-12-31

### 中英文未登录/验证码精准识别、触发词防交错损坏与零调用假阳性守卫 (`cdp_driver.py`, `worker_executor.py`, `test_v0613_req_wc_001.py`)
- **白话**：以前账号掉登录跳转到中文未登录 `/app` 页面时，程序会误报通用“无法定位输入框”（`rc=1`）导致外层脚本盲目重试；此外连续重试注入 `@WinControl` 时偶发文字交错损坏（变成 `@Win@WinControl ... Control`），并且当账号未挂载扩展、全程零工具调用时仍可能误返回 `ok: true`。本次修复后，掉登录和验证码会准确返回 `needs_human`（`exit_code=4`）与对应 `error_code`（`needs_login`/`captcha`），触发词注入前会可靠清空编辑器并折叠光标到末尾，零 MCP 调用的失败回复也会如实返回 `mcp_tool_unavailable` 失败态。
- **技术细节**：
  - **`cdp_driver.py`**：升级 `_build_probe_js()` 中英文 `needsLogin`（`登录`/`登入`/`立即登录`/`ServiceLogin`/`Sign in`）与 `hasCaptcha`（`/sorry/`、`异常流量`、`unusual traffic`、`人机身份验证`）；`_wait_for_editor_ready()`、`_submit_turn_prompt()`、`_handle_turn_human_gate()`、`harvest_gemini_conversation()` 统一回传 `error_code`（`needs_login` / `captcha` / `approval_timeout`），并在 `insert_failed` 分支补做登录/验证码复核；
  - **`cdp_driver.py`**：新增 `_get_editor_text()`、`_collapse_caret_to_end()`、`_clear_editor_reliably()`（DOM 清空 + `Ctrl+A`/`Backspace`/`Delete` 回退），在 `_insert_mention_and_prompt()` 第 2 轮重试前若编辑器仍非空则禁止重复插入 `@mention`，并统一在正文插入前折叠光标至末尾；新增 `require_mention_chip` 参数在未检测到扩展 chip 时零发送中止并返回 `mcp_extension_not_mounted`；
  - **`worker_executor.py`**：新增 `_snapshot_account_mcp_calls()` 计算单任务 `mcp_calls` 增量（隔离历史累计调用计数，不再阻断重试与故障转移）；新增 `_detect_mcp_tool_unavailable()` 与 `_apply_mcp_zero_call_guard()`，在 `mcp_duplex` 零调用且出现工具不可用/未挂载特征或未确认 chip / Task 零调用时强制转为 `failed` + `error_code="mcp_tool_unavailable"`。

### `delegate` 双号自动故障转移、`harvest` 槽位路径对齐与 12s 快速提交探针 (`delegate_cli.py`, `worker_executor.py`, `cdp_protocol.py`, `cdp_driver.py`, `test_v0613_req_wc_001.py`)
- **白话**：`delegate --account auto` 现在不仅在限流时会自动切到备用账号，在主账号遇到人机验证、掉登录或 MCP 扩展不可用（且确认零副作用）时也会自动尝试备用账号接力；如果备用账号没挂扩展会直接跳过并说明原因，绝不误发浪费额度。同时修复了 `harvest` 零额度拾取与续聊时可能拼错 `/u/0` 与 `/u/1`/`/u/2` 槽位路径的问题，并将“提示词填进输入框但没发出去”的检测时间从 240s 缩短到约 17s（12s 补点一次 + 5s 未发送即快退自愈）。
- **技术细节**：
  - **`delegate_cli.py` & `worker_executor.py`**：保留 `can_failover_after_rate_limit()` 兼容契约，新增 `can_failover_after_turn_failure()`（放行零副作用 `rate_limited`、`needs_human`/`captcha`/`needs_login`、`mcp_tool_unavailable`、`mcp_extension_not_mounted`，严禁对 `approval_timeout` 故障转移）；扩展 `select_failover_account()` 支持 `exclude_account_ids` 与 `skip_reasons`；`_maybe_failover_worker_account()` 支持多跳接力并在备用账号开启 `require_mention_chip=True`，所有备用账号均被跳过时保留主账号 `needs_human`（`exit_code=4`）并附带清晰跳过原因；
  - **`cdp_protocol.py` & `cdp_driver.py` & `delegate_cli.py`**：新增 `normalize_gemini_conversation_url()` 对齐 `managed_profile` 真实槽位（存在 `/u/0/app` 且无配置槽位时归一到 `/u/0/app/<id>`）；`open_or_attach_conversation_tab()`、`cmd_harvest` 与续聊 `_open_tab` 统一透传 `authuser` 与 `browser_mode`；
  - **`cdp_driver.py`**：新增 `_retry_submit_once()`，将 `early_check_sec` 默认值从 `25.0` 调优至 `12.0`，补点发送后 `5s` 仍滞留输入框且零进展时立刻返回 `error_code="send_not_submitted"` 触发上层冷开新标签页自愈。

---

## [v0.6.12] - 2026-12-31

### 防风控降频节流、空闲热标签页 SPA 内复用与冗余重定向消除 (`cdp_protocol.py`, `cdp_driver.py`, `task_bus.py`, `server_internal_api.py`, `worker_executor.py`, `delegate_cli.py`, `qt_tab_settings.py`, `config.example.json`, `test_v0612_captcha_hygiene.py`)
- **白话**：批量连续委派任务时，以前相邻任务间隔只有几秒，而且每次都要冷开新标签页并可能撞上冗余的 `/u/1/app -> /u/0/app` 重定向，容易触发 Google 人机验证。现在默认开启「连续任务最小间隔（默认 25 秒 + 随机抖动）」与「复用空闲 Gemini 标签页（在已打开的页面里直接点新对话，不再整页重刷）」，独立托管浏览器也自动走 `/app` 避开无效重定向；两项功能都在「系统设置 → 让 Gemini 帮忙」里提供开关，随时可调或设为 0 关闭秒级回滚。
- **技术细节**：
  - **`cdp_protocol.py`**：`gemini_app_url(..., browser_mode="")` 在 `managed_profile` 且 `authuser` 为 `None`/`0` 时直出 `https://gemini.google.com/app`；`open_or_reuse_gemini_tab()` 在托管浏览器存在 `/u/0/app` 且无配置槽位时自动规范化路径；新增 `find_reusable_gemini_tab()` 过滤 `/sorry/`、登录页与已租用页，优先复用空白首页，其次最旧健康会话页；
  - **`cdp_driver.py`**：新增 `_reset_tab_to_new_chat()` 静默点击 `new_chat_button` 并确认 URL 回到空白首页，失败返回结构化 `warm_tab_reset_failed`；`run_gemini_web_turn()` / `_prepare_turn_session()` 新增可选参数 `reset_to_new_chat`；
  - **`task_bus.py` & `server_internal_api.py` & `delegate_cli.py`**：新增 `DEFAULT_MIN_TASK_INTERVAL_SEC = 25.0`、单账号末次完成时间戳跟踪与 `get_account_pacing_wait()`，`/_internal/delegate/slot` 返回 `pace_wait_sec`/`min_task_interval_sec`；新增 `clear_cooldown()` / `clear_account_cooldowns()` 与 `/_internal/delegate/cooldown` `action="clear"`；`_run_turn_with_self_heal()` 支持 `warm_tab_reset_failed` 单次无损回退冷开新标签页；
  - **`worker_executor.py`**：保留 `_acquire_isolated_tab(..., allow_warm_reuse=False)` 并发隔离默认契约，按 `delegate.reuse_idle_tab` 开启热复用；非续聊非媒体任务自动执行带随机抖动的节流等待；命中 `needs_human` 时写入 `human_captcha_cooldown_sec`（默认 `300s`）账号冷却防后续任务继续撞墙；
  - **`qt_tab_settings.py` & `config.example.json`**：在「让 Gemini 帮忙」同步接入 `min_task_interval_sec` 与 `reuse_idle_tab` 配置读写。

### 控制台人工处理提醒条修复、最小化浏览器精准唤起与托盘 Toast (`cdp_protocol.py`, `cdp_driver.py`, `tray_app.py`, `qt_tab_accounts.py`, `test_v062_silent_chrome.py`)
- **白话**：修复了触发人机验证或登录提示时控制台顶部不显示黄色提醒条、以及在「账号与接入」点「打开网页」唤不出已最小化浏览器的问题。现在需要人工介入时会弹出系统托盘通知并显示顶部提醒条，点「一键置顶浏览器窗口」会优先把人机验证/登录页切到前台，处理完点「已完成验证（恢复账号）」即可立刻清除冷却。
- **技术细节**：
  - **`cdp_protocol.py`**：新增 `restore_chrome_window()`（按 `/sorry/` -> `accounts.google.com` -> `gemini.google.com` 优先级选中标签页，执行 `Browser.setWindowBounds(normal)` + `Page.bringToFront` + Win32 置顶）；`launch_account_chrome(..., visible=True)` 在复用已运行实例时自动唤起窗口，`visible=False` 后台路径严格保持静默；
  - **`tray_app.py` & `qt_tab_accounts.py`**：修复顶部提醒条误判 `"waiting_human"` 拼写错误及任务账号字段名，改为 `_extract_human_needed_tasks()` 识别 `awaiting_human` 与单账号最新 `needs_human`（兼容 `account_id`/`resolved_account`）；新增按 `task_id` 去重的 `QSystemTrayIcon.showMessage` 托盘 Toast 与 `_mark_human_resolved()` 一键清除冷却；`_focus_gemini_browser()` 优先按受阻账号端口调用 `restore_chrome_window()`。

### 公网隧道健康探针直连优先 + 系统代理回退 (`tunnel_manager.py`, `tunnel_watchdog.py`, `test_v054_tunnel_ux.py`)
- **白话**：修复了在开启本机系统代理且直连 Cloudflare 边缘 TLS 握手超时时，`wincontrol doctor` 与看门狗把正常在线的公网隧道误报成离线（`tunnel_offline`）的问题。现在探针仍优先直连，仅在直连连接/TLS 握手超时且本机启用了系统代理时自动通过代理复验，真实 HTTP `530`/`502` 状态码绝不掩盖。
- **技术细节**：
  - **`tunnel_manager.py`**：抽出 `_probe_health_once()`；`check_public_health()` 有系统代理时直连限时 `min(timeout, 2.5s)`，仅当 `status_code == 0` 且检测到系统代理时回退系统代理验证并标记 `via_proxy: True`；
  - **`test_v054_tunnel_ux.py`**：新增 `TestPublicHealthProxyFallback` 4 条用例覆盖直连超时回退代理 `200`、直连 `530` 不回退、无代理不回退、经代理 `530` 透传。

### WMI 脱钩控制台重启脚本与崩溃可观测性加固 (`restart-tray.ps1`, `tray_app.py`)
- **白话**：新增 `restart-tray.ps1` 专用脚本通过 Windows WMI 脱离终端进程树重启控制台，避免从 IDE/终端重启后进程随终端会话结束被静默回收；同时补齐后台线程未捕获异常与原生崩溃堆栈落盘，排障有据可查。
- **技术细节**：
  - 新增 `restart-tray.ps1`（支持 `-Minimized` / `-KeepExisting`），严格仅匹配 `tray_app.py` 的 Python 进程并经 `Win32_Process.Create` 脱钩启动；
  - **`tray_app.py`**：`_heal()` 补齐异常处理；`main()` 挂载 `threading.excepthook` 写 `.logs/tray.log` 与 `faulthandler.enable()` 写 `.logs/tray_crash.log`。

### 回归测试与兼容性
- 历史 tag 与 GitHub Releases 核对一致（`64/64`，无遗漏）；
- `py_compile` 退出码 `0`；
- `unittest`（8 个回归套件：`test_v0612_captcha_hygiene`, `test_v061_multitask`, `test_v062_silent_chrome`, `test_v067_multi_account_dedup`, `test_v051_settings_ux`, `test_v038_ui_fixes`, `test_v054_tunnel_ux`, `test_v044_tunnel_watchdog`）全绿通过；
- `SKILL_VERSION` 保持 `0.6.3`（无 Skill 契约或 CLI 参数变更，已接入宿主端无需重装）。

---

## [v0.6.11] - 2026-12-30

### 根治 Windows 静默启动托管 Chrome 仍以 `normal` 窗口打开 (`cdp_protocol.py`, `test_v062_silent_chrome.py`)
- **白话**：修复了 Windows 上后台新拉起托管 Chrome 时，即便传了最小化启动参数，仍可能因为恢复上次会话或窗口尺寸而以普通窗口弹出的问题。现在每次后台新拉起 Chrome 就绪后，都会自动通过 CDP 静默补做一次最小化确认，全程不抢焦点；用户主动点击打开的可见窗口不受影响。
- **技术细节**：
  - **`cdp_protocol.py`**：
    - 新增 `minimize_chrome_window(port, wait_page_sec=1.5, timeout=2.5, ...)`：轮询首个可用 `page` 标签页，通过 `Browser.getWindowForTarget` 检查 `windowState`，仅在非 `"minimized"` 时调用 `Browser.setWindowBounds({"windowId": wid, "bounds": {"windowState": "minimized"}})`；异常静默返回 `False`，绝不阻断启动；
    - `launch_account_chrome(..., visible=False)` 在新启动进程 CDP 就绪后自动调用 `minimize_chrome_window(port, wait_page_sec=1.5, timeout=2.0)`，不改动已运行实例复用路径及 `visible=True` 分支。
  - **`test_v062_silent_chrome.py`**：新增 `test_minimize_chrome_window_sets_minimized_when_normal` 与 `test_launch_account_chrome_hidden_calls_minimize_after_ready`。

### 回归测试与实机验收
- `py_compile` 退出码 `0`；
- `unittest`（5 个回归套件：`test_v062_silent_chrome`, `test_v062_flow_opt`, `test_v057_flow_and_video`, `test_v061_multitask`, `test_v067_multi_account_dedup`）**`96/96 OK`**（`13.209s`）；
- 实机无中断验证：`minimize_chrome_window(9223)` 返回 `True`，窗口状态从 `normal` 静默切回 `minimized`，活跃标签页 `3 -> 3` 不受影响。
- `SKILL_VERSION` 保持 `0.6.3`（无 Skill 契约或 CLI 参数变更，已接入宿主端无需重装）。

---

## [v0.6.10] - 2026-12-30

### 根治静默后台 Chrome 渲染器挂起超时与 Send 兜底误判 (`cdp_driver.py`, `delegate_cli.py`, `worker_executor.py`, `test_v062_silent_chrome.py`)
- **白话**：彻底修复了在默认不弹浏览器（后台最小化）连续委派任务时，偶发“提示词填好了但发送误判失败（`send_not_submitted`）”或“后台新标签页卡死报 `timed out`”的问题。现在即使某个后台新标签页的渲染器偶发无响应，程序也会自动识别、静默关闭这个坏标签页并重开新页自愈重试，全程保持浏览器最小化不抢焦点。
- **技术细节**：
  - **`cdp_driver.py`**：
    - `_select_model_on_page()` 与 `_select_thinking_level_on_page()` 补齐 `_enable_silent_background_focus(cdp)`、安全 DOM 点击兜底（`_safe_dom_click_point`）与 `_safe_escape_key`（吞掉 `Escape` 超时避免裸 `TimeoutError`）；
    - `_submit_with_verification()` 入口确保焦点模拟，原子 DOM 点击兜底派发完整 `PointerEvent`/`MouseEvent` 序列并由单次 `0.95s` 校验升级为最多 `8 × 0.5s` 轮询，消除后台慢清空导致的误判；
    - `run_gemini_web_turn()` 对 `_prepare_turn_session()` 和 `_submit_turn_prompt()` 捕获 `TimeoutError` 并转为结构化 `error_code: "cdp_renderer_timeout"`，不再裸穿透绕过自愈逻辑。
  - **`delegate_cli.py` & `worker_executor.py`**：
    - `_run_turn_with_self_heal()` 新增可选 `close_tab_fn` 参数，将 `# 0` 冷启动重试扩展为支持 `("send_not_submitted", "cdp_renderer_timeout")`、最多 `2` 次的闭环自愈（重试前先静默关闭异常旧标签页，不占用 5 页上限）；
    - `worker_executor.py` 主调用与 failover 调用均接入 `cdp_protocol._default_close_tab_http(...)`。
  - **`test_v062_silent_chrome.py`**：新增 4 条回归单测覆盖模型选择器 DOM 兜底与 `Escape` 超时容错、慢提交轮询校验、`cdp_renderer_timeout` 结构化转换及自动关页自愈重试。

### 回归测试与实机验收
- `py_compile` 退出码 `0`；
- `unittest`（9 个回归套件，含 `test_v061_multitask`）**`115/115 OK`**（`11.492s`）；
- 重启托管 Chrome 确认已加载 4 个防后台节流启动参数，并连续执行 2 次无 `--show-browser` 的 `--mode auto` 静默委派闭环验收：**`2/2` 全绿通过**（均为 `exit_code: 0`, `status: "completed"`, `ui_mode: "task"`, `model: "Deeper analysis Neon"`，耗时 `98s`/`129s`），结束后 `windowState="minimized"`、`page_tabs: 3 <= 5`。
- `SKILL_VERSION` 保持 `0.6.3`（无 Skill 契约或 CLI 参数变更，已接入宿主端无需重装）。

---

## [v0.6.9] - 2026-12-30

### 根治 Gemini Web 静默最小化后台委派与视频通道点击失效 (`cdp_driver.py`, `cdp_media.py`, `test_v062_silent_chrome.py`)
- **白话**：修复了不弹浏览器（默认后台最小化）执行 Gemini Web 委派任务时，容易出现“切换不到 Task 任务模式”和“文字填好了但发送按钮点不动”的问题。现在 Gemini Web `delegate` 通道和视频通道都与 Flow 通道一样，在窗口保持最小化、绝不抢前台焦点的情况下稳定切换模式、提交任务并拿回结果。
- **技术细节**：
  - **`cdp_driver.py`**：
    - 新增 `_enable_silent_background_focus(cdp)`（优先调用幂等 `cdp.ensure_focus_emulation()`，兜底直发 `Emulation.setFocusEmulationEnabled(enabled=True)`）；
    - `_prepare_turn_session()` 在启用 `Page`/`Runtime` 域后无条件开启焦点模拟（`allow_foreground=False` 时绝不调用 `Page.bringToFront` 或 `ensure_window_visible`）；
    - `_select_ui_mode_on_page()` 点击 `Chat`/`Task` 前确保开启焦点模拟；当 `want == "task"` 且 `mouse_click` 抛 `TimeoutError` 时，新增安全 DOM `click()` 兜底再轮询 `aria-pressed` 确认；
    - `_insert_mention_and_prompt()` 与 `_submit_with_verification()` 在 `allow_foreground=False` 且输入超时时调用 `_enable_silent_background_focus(cdp)` 保底，绝不弹出窗口。
  - **`cdp_media.py`**：`run_gemini_video_turn()` 在 `allow_foreground=False` 分支开启 `ensure_focus_emulation()`（同样绝不调用 `Page.bringToFront`）。
  - **`test_v062_silent_chrome.py`**：新增 `test_prepare_turn_session_silent_enables_focus_emulation_without_bring_to_front`、`test_run_gemini_video_turn_silent_enables_focus_emulation` 与 `test_select_ui_mode_task_falls_back_to_dom_click_on_timeout`。

### 回归测试与实机验收
- `py_compile`（`runtime_common.py`, `cdp_driver.py`, `cdp_media.py`, `test_v062_silent_chrome.py`）退出码 `0`；
- `unittest`（8 个回归套件：`test_v062_silent_chrome`, `test_v033_cdp_resilience`, `test_v034_modes_thinking`, `test_v040_image_mode`, `test_v057_flow_and_video`, `test_v060_long_prompt_txt`, `test_v061_canvas`, `test_v067_multi_account_dedup`）**`103/103 OK`**；
- 真实最小化后台闭环测试（无 `--show-browser`）：`delegate --ui-mode task` 一次通过（`exit_code: 0`, `status: "completed"`, `ui_mode: "task"`, `mcp_calls: 42`, `101s`），全程保持 `windowState="minimized"` 且标签页 `4 <= 5`。
- `SKILL_VERSION` 保持 `0.6.3`（无 Skill 契约或 CLI 参数变更，已接入宿主端无需重装）。

---

## [v0.6.8] - 2026-12-30

### 新增单端口默认 5 标签页上限与静默自动回收 (`cdp_protocol.py`, `worker_executor.py`, `test_v062_silent_chrome.py`)
- **白话**：防止长时间使用后托管 Chrome 堆积大量无用的历史会话页或空白页，占用内存并影响后台调度。现在单端口默认上限 **5 个标签页**：每次新建标签页前与任务结束后都会在后台静默检查，超出时自动从旧到新回收确认无用的空白页、重复首页和历史会话页；绝不弹出浏览器窗口，也绝不误关活跃任务页、热 Flow 项目页或用户登录页。
- **技术细节**：
  - **`cdp_protocol.py`**：
    - 新增常量 `DEFAULT_MAX_TABS_PER_PORT = 5` 与 `prune_unused_tabs(...)`（纯 HTTP `no_proxy_urlopen`，绝不调用 `Page.bringToFront` / `Browser.setWindowBounds`）；
    - 自动保护传入的 `protect_ids`/`protect_urls`、1 个热 `flow.google.com/project/` 页、1 个 Gemini 首页，以及非可丢弃用户页面（如登录页）；
    - 按 `about:blank`/新标签页 → 多余 Gemini 首页 → 历史 Gemini 会话页 → 多余 Flow 页的优先级从旧到新回收，且永不关闭最后一个标签页；
    - `create_tab_in_background(...)` 新建标签页前自动调用 `prune_unused_tabs(..., max_tabs=max_tabs - 1)` 预留空位。
  - **`worker_executor.py`**：`run_worker()` 的 `finally:` 释放租约与槽位后自动执行一次 `cdp_protocol.prune_unused_tabs(ctx.port, max_tabs=5)`。
  - **`test_v062_silent_chrome.py`**：新增 `test_prune_unused_tabs_respects_priority_and_protections` 与 `test_create_tab_in_background_prunes_to_leave_headroom`。

### 回归测试与实机验收
- `py_compile`（`runtime_common.py`, `cdp_protocol.py`, `worker_executor.py`, `test_v062_silent_chrome.py`）退出码 `0`；
- `unittest`（`test_v054_scheme_a`, `test_v062_silent_chrome`, `test_v062_flow_opt`, `test_v063_omni_studio`, `test_v067_multi_account_dedup`）全部通过；
- 实机静默清理验证：托管 Chrome 标签页从 `13` 页自动回收至 `5` 页，全程保持 `windowState="minimized"` 零弹窗。
- `SKILL_VERSION` 保持 `0.6.3`（无 Skill 契约或 CLI 参数变更，已接入宿主端无需重装）。

---

## [v0.6.7] - 2026-12-30

### 新增默认账号切换、Flow 限额自动切号、批量 SHA-256 去重与定期刷新标签页 (`delegate_cli.py`, `qt_tab_accounts.py`, `cdp_flow.py`, `studio_runner.py`, `test_v067_multi_account_dedup.py`)
- **白话**：
  - **一键「设为默认」**：在控制台「账号与接入」里，现在每个非默认账号都会显示 **「设为默认」** 按钮（当前默认账号显示 **`★ 默认`** 绿标）。点一下立刻生效，所有 `--account auto` 调用都会优先使用该账号；
  - **触达 `usage limit` 自动切号**：批量生图（`--account auto`）遇到 Google Flow 限额、登录失效或地区限制时，自动切换到列表中的下一个可用账号继续跑完剩余批次，不再中途停机；
  - **批量生图防重复与防卡死**：每张图落盘前计算 SHA-256，若与本批已有图片完全重复（疑似长列表 DOM 漂移错抓旧图），自动删除脏图、刷新标签页并重试（仍重复则明确报 `duplicate_media_detected` 失败）；同时每成功出图 `6` 张自动静默刷新一次 Flow 标签页，缓解连续出图后的虚拟列表漂移与 `hard_timeout`。
- **技术细节**：
  - **`delegate_cli.py`**：`get_accounts(cfg)` 读取 `delegate.default_account` 并将匹配账号提升至列表首位（保持其余账号相对顺序不变）；
  - **`qt_tab_accounts.py`**：新增 `_set_default_account()` 持久化 `delegate.default_account` 并即时刷新 UI；`_delete_account()` 在删除默认账号时自动清理该字段；`_render_accounts_section()` 将 `eff_default_id` 纳入渲染签名，按状态渲染 `★ 默认` 徽标与 `设为默认` 按钮；
  - **`cdp_flow.py`**：扩展 `_QUOTA_EXHAUSTED_RE` 覆盖 `usage limit` / `generation limit` / `limit reached` / `rate limit` 及中文「使用上限/使用限制/生成次数已用完」；`_detect_flow_page_blocker()` 改为同时采集正文头部（`2200` 字）、尾部（`2200` 字）及 `[role='alert']`/snackbar/toast/banner 文本（兼容旧版 `text` mock）；
  - **`studio_runner.py`**：
    - `_FlowTabSession` 新增 `_exhausted_accounts`、`_jobs_on_tab` 与 `rotate_tab()`（`FLOW_TAB_ROTATE_EVERY = 6`），在 `account="auto"` 且遇到 `flow_quota_exhausted`/`flow_auth_required`/`flow_geo_blocked` 时自动切至下一个未耗尽账号，并写入 `account_used`；
    - `_execute_plan()` 维护线程安全 `seen_sha256`（启动时预载输出目录已有图片，跳过项同步登记），对重复产物自动删除、调用 `rotate_tab()`、允许 `1` 次重试，仍重复则以 `error_code="duplicate_media_detected"` 明确失败。

### 回归测试验收
- 新增 `test_v067_multi_account_dedup.py` 覆盖默认账号排序、`usage limit` 尾/弹窗识别、自动切号与显式指定不切号、每 6 张轮换刷新、SHA-256 去重删除重试与 Qt 离屏 UI 控件验证；
- `py_compile`、`unittest` 7 套及 `test_v052_qt_gui.py`（离屏）全部通过。
- `SKILL_VERSION` 保持 `0.6.3`（无 Skill 契约或 CLI 参数变更，已接入宿主端无需重装）。

---

## [v0.6.6] - 2026-12-30

### 修复批量生图结果误判、后台热标签页复用与隐藏窗口焦点模拟 (`studio_runner.py`, `cdp_protocol.py`, `cdp_flow.py`, `test_v062_flow_opt.py`, `test_v062_silent_chrome.py`, `test_v063_omni_studio.py`)
- **白话**：彻底打通静默后台模式下 `wincontrol image --batch-file` / `wincontrol studio --manifest` 调用 Google Flow 批量生图的完整闭环。修复了 3 个隐藏根因：（1）出图已成功落盘却被误判为 `job_failed`；（2）最小化/被遮挡窗口下鼠标输入事件超时；（3）后台批量任务每次强开冷标签页导致卡在 `about:blank` 或重复导航超时。现在无需加 `--show-browser` 弹出浏览器即可稳定完成断点跳过、热标签页复用与 2K 原图下载。
- **技术细节**：
  - **`studio_runner.py`**：
    - `_normalize_flow_turn_result()` 按 `"images"` → `"videos"` → `"items"` 顺序提取产出列表，修复与 `cdp_flow._make_flow_result()` 返回键名不一致导致的成功误判（`job_failed`）；
    - `_FlowTabSession._ensure_open()` 在 `reuse_tab=True` 时改为 `force_new_tab=False` 优先复用已有热专属 Flow 标签页，并记录 `_created_tab`；`reset()` 仅关闭本次新建的标签页，避免误关已复用的热标签页。
  - **`cdp_protocol.py`**：
    - `CdpClient` 新增幂等 `ensure_focus_emulation()`（标准 CDP `Emulation.setFocusEmulationEnabled(enabled=True)`）；实测在最小化/被遮挡窗口下，开启后 `Input.dispatchMouseEvent` 从 `4.01s` 超时降至 `0.02s`，且不弹窗口；
    - `ensure_window_visible()` 在 `vis != "visible"` 时自动启用焦点模拟；
    - `launch_managed_chrome()` 对托管启动统一追加 `--disable-background-timer-throttling`、`--disable-renderer-backgrounding`、`--disable-backgrounding-occluded-windows`、`--disable-features=CalculateNativeWinOcclusion`（`--start-minimized` 仍仅在 `not visible` 时生效）。
  - **`cdp_flow.py`**：
    - `_enable_silent_background_focus(cdp)` 优先复用 `ensure_focus_emulation()`，并在 `_ensure_flow_window_visible`（静默分支）、`run_flow_image_turn` 与 `run_flow_video_turn` 中无条件启用（兼顾 `--show-browser` 仍被其它窗口遮挡的场景）；
    - `_ensure_flow_workspace()` 在新建标签页仍处 `about:blank` 时先短等初始导航提交（避免重复下发 `Page.navigate`），并将导航超时提高至 `20s` 且安全捕获 `TimeoutError`（总等待窗口调整为 `36s`、回退窗口调整为 `15s`）。
  - **测试补齐**：
    - `test_v063_omni_studio.py`：新增 `TestNormalizeFlowTurnResult.test_extracts_images_key_from_make_flow_result`，并扩展 `TestFlowTabSessionEnsureOpen` 覆盖热标签页复用与新建/复用关闭策略；
    - `test_v062_silent_chrome.py`：新增 `test_ensure_window_visible_enables_focus_emulation_when_still_hidden` 及启动参数断言；
    - `test_v062_flow_opt.py`：新增 `test_ensure_flow_workspace_waits_for_blank_and_handles_navigate_timeout`。

### 回归测试与实机闭环验收
- `py_compile`（`runtime_common.py`, `studio_runner.py`, `cdp_protocol.py`, `cdp_flow.py`, `test_v062_flow_opt.py`, `test_v062_silent_chrome.py`, `test_v063_omni_studio.py`）退出码 `0`；
- `unittest`（`test_v054_scheme_a`, `test_v057_flow_and_video`, `test_v062_flow_opt`, `test_v062_silent_chrome`, `test_v063_omni_studio`, `test_v063_studio_cli_skill`）全部通过；
- **无 `--show-browser` 实机闭环 E2E**：2 任务批次中既有 2K 图经 `--resume` `0.0s` 跳过，新任务第 1 次尝试即完成（`50.6s`，`2720×1530`，`flow_card_download_button`，`degraded_thumbnail: false`，`exit_code: 0`）；全程托管 Chrome 保持 `windowState="minimized"`，零弹窗、零标签页泄漏。
- `SKILL_VERSION` 保持 `0.6.3`（无 Skill 契约或 CLI 参数变更，已接入宿主端无需重装）。

---

## [v0.6.5] - 2026-12-30

### 修复静默后台 Chrome 下 Google Flow 加载遮罩卡死 (`cdp_flow.py`, `cdp_protocol.py`, `test_v062_flow_opt.py`)
- **白话**：修复在后台静默模式（不弹出浏览器窗口）使用 Google Flow 批量生图时，页面已经加载完、生成按钮也已可用，但被一层卡死的渐变加载遮罩（`FLOW-LOADING-PAGE.loading-page-fade-out`）一直挡住，反复重试并报错 `start_button_occluded` 的问题。现在无需加 `--show-browser` 弹出浏览器即可稳定完成后台点击与出图。
- **技术细节**：
  - **实机根因**：在最小化/隐藏窗口（`document.visibilityState === "hidden"`）下，Chrome 节流导致 Flow 的 Angular 加载页 `<flow-loading-page class="loading-page-fade-out">` 停留在 `opacity: 1`、`pointer-events: auto` 且 `getAnimations()` 为空（动画未推进完成），持续挡住下方已就绪的 `button[aria-label='Start generation']`；
  - `cdp_flow.py`：
    - 新增 `_enable_silent_background_focus(cdp)`，在 `run_flow_image_turn(..., allow_foreground=False)` 时调用标准 CDP `Emulation.setFocusEmulationEnabled(enabled=True)`，不弹出/不恢复系统窗口；
    - 新增 `_try_clear_stuck_fadeout_overlay(cdp)`，**严格限定仅针对** `flow-loading-page.loading-page-fade-out`（绝不触碰登录、同意栏、弹窗或业务遮罩）：在轮询确认 `Start generation` 可用但仍被该渐变遮罩持续遮挡（约 `2.4s` 后或轮询结束仍卡死）时，先派发 `AnimationEvent("animationend")` 让 Angular 自行收尾；若隐藏态下仍未放行指针事件，则仅对该已完成加载的淡出壳设置 `pointerEvents = "none"` / `opacity = "0"` 后重新执行 `document.elementFromPoint` 命中探测再做信任点击；
  - `cdp_protocol.py`：静默启动托管 Chrome（`visible=False`）时追加标准后台调度参数 `--disable-background-timer-throttling`、`--disable-renderer-backgrounding`、`--disable-backgrounding-occluded-windows`（下次重启托管 Chrome 生效）；
  - `test_v062_flow_opt.py`：新增 `test_stuck_fadeout_overlay_clears_and_clicks` 回归测试，覆盖卡死淡出遮罩的及时解除与信任点击流程。

### 回归测试验收
- `py_compile`（`cdp_flow.py`, `cdp_protocol.py`, `test_v062_flow_opt.py`）退出码 `0`；
- `unittest`（`test_v062_flow_opt`, `test_v062_silent_chrome`, `test_v063_omni_studio`, `test_v063_studio_cli_skill`）：**`33/33 OK`**。
- `SKILL_VERSION` 保持 `0.6.3`（无 Skill 契约或 CLI 参数变更，已接入宿主端无需重装）。

---

## [v0.6.4] - 2026-12-30

### 修复批量生图 / 全能多媒体模式启动异常 (`studio_runner.py`, `test_v063_omni_studio.py`)
- **白话**：修复使用 `wincontrol image --batch-file` 或 `wincontrol studio --manifest` 批量调用 Google Flow 出图时立即报错退出（`module 'worker_executor' has no attribute '_ensure_account_chrome'`）的问题；现在可正常唤起并复用后台托管 Chrome 标签页。
- **技术细节**：
  - `studio_runner.py`（`_FlowTabSession._ensure_open`）：将误写的 `worker_executor._ensure_account_chrome(acc, self.cfg, visible=...)` 修正为 `delegate_cli._ensure_account_chrome(gw, acc, chrome_path=chrome_path, visible=self.show_browser)`（构造 `delegate_cli.GatewayClient(self.cfg)`，缺失 `chrome_path` 时安全回退空串）；
  - 全量核对 `studio_runner.py` 中对 `delegate_cli`、`worker_executor`、`cdp_flow`、`cdp_protocol` 的其余外部符号引用，确认均存在且签名匹配；
  - `test_v063_omni_studio.py`：新增 `TestFlowTabSessionEnsureOpen` 回归测试，覆盖 `_ensure_open` 对 `delegate_cli._ensure_account_chrome` 的正确调用与参数传递。

### 回归测试验收
- `py_compile`（`studio_runner.py`, `runtime_common.py`, `test_v063_omni_studio.py`）退出码 `0`；
- `unittest`（`test_v063_omni_studio`, `test_v063_studio_cli_skill`, `test_v054_scheme_a`）全部通过。
- `SKILL_VERSION` 保持 `0.6.3`（无 Skill 契约或 CLI 参数变更，已接入宿主端无需重装）。

---

## [v0.6.3] - 2026-12-30

### 新增「全能多媒体模式」（`omni_media` / `wincontrol studio`） (`settings_presets.py`, `qt_tab_settings.py`, `studio_runner.py`, `cdp_flow.py`, `delegate_cli.py`, `host_skills_installer.py`)
- **白话**：针对“长文/排版文档 + 批量高清配图 + 可选深度调研/分镜”这类复合内容生产场景，新增独立预设 **「全能多媒体模式（长文 + 批量原图）」** 与 CLI 声明式编排入口 `wincontrol studio --manifest` / `wincontrol image --batch-file`。以后不再需要手写临时循环脚本逐张冷启出图：批量图片会自动复用同一个后台 Flow 标签页提速，遇到 `<1024px` 模糊缩略图自动重试拦截，中断可断点续跑，并统一输出结构化 `studio_summary.json` 与严格退出码。
- **技术细节**：
  - **控制台预设与白话开关**（`settings_presets.py`, `qt_tab_settings.py`）：`SCENE_PRESETS` 新增 `"omni_media"`（严守 `FORBIDDEN_SCENE_KEYS`，不触碰网址、密钥、允许目录与付费视频配置）；新增 3 个可逆行为键：`image_min_px`（`omni_media=1024`，其余 `0`）、`image_degraded_retry`（`omni_media=1`，其余 `0`）、`flow_batch_reuse_tab`（默认 `True`）；设置页「画图、视频与看图」分类新增 1 行紧凑开关并完整接入预设联动、脏状态检测与保存持久化；
  - **Flow 同 Tab 复用**（`cdp_flow.py`）：`run_flow_image_turn` 新增向后兼容可选参数 `cdp`、`skip_workspace_ensure`、`skip_close`，支持在单个已打开的后台专属项目 Tab 内连续提交多张图（仍每次拍摄 `baseline_imgs` 防串图）；
  - **声明式编排内核**（新增纯 stdlib `studio_runner.py`）：
    - 实现 `run_studio_manifest(...)` 与 `run_image_batch_file(...)`，支持 `manifest`（`image` / `canvas` / `deep_research` / `delegate` / `video`）与轻量 `batch-file`（list 或 `{"jobs": [...]}`）；
    - 内置 `_FlowTabSession` 单后台 Flow Tab 复用（断连自动重连、结束统一关闭临时 Tab）、Kahn 依赖环检测、`--dry-run` 零浏览器预检及视频无 `confirm_credits` 直接 `rc=2`（`credit_guard_blocked`）硬拦截；
    - 异构 DAG 并行调度：严格满足 Flow 串行队列（1 槽）+ Gemini Web 并行（最多 2 槽）≤ 单账号 3 并发上限；
    - 支持 `style_groups` 与 `"@job:<id>"` 动态风格参考图链式依赖、纯 stdlib 图片宽高探测（PNG/JPEG/WebP/GIF）、`min_px` + `degraded_thumbnail` 门禁重试、`NotSent`/遮罩/超时退避重试（绝不重试 `Indeterminate` 与 `rc=2/4/15`）、`--resume` 幂等断点续跑，以及每步原子写出 `studio_summary.json` 并严格按失败项返回非零退出码；
  - **CLI 入口与全端 Skill `0.6.3`**（`delegate_cli.py`, `host_skills_installer.py`）：新增 `wincontrol studio --manifest <jobs.json>` 与 `wincontrol image --batch-file <jobs.json>`（含 `--resume`/`--no-resume`、`--dry-run`、`--min-px`、`--degraded-retry`、`--show-browser`）；`SKILL_VERSION` 升至 `"0.6.3"`，写入复合图文/批量出图三档标准路由铁律（严禁宿主 AI 手写临时 `for` 循环冷启脚本）。

### 回归测试验收
- 新增 `test_v063_omni_presets.py`、`test_v063_omni_studio.py`、`test_v063_studio_cli_skill.py`（兼容调整 `test_v062_flow_cli.py` 版本断言）；
- `py_compile`（18 文件）退出码 `0`；`unittest` 11 套 **`138/138 OK`**、`test_v051_settings_ux.py` **`45/45 PASSED`**、`test_v052_qt_gui.py` **`51/51 PASSED`**，总计 **`234/234` 全部通过**。

---

## [v0.6.2] - 2026-12-30

### 全仓 Chrome 后台静默根治（消除概率性弹窗抢焦点） (`cdp_protocol.py`, `cdp_flow.py`, `cdp_media.py`, `gemini_skills.py`, `test_v062_silent_chrome.py`)
- **白话**：彻底解决此前后台调用 Chrome 仍有概率突然弹出窗口抢焦点的问题（根因是新建标签页走 `/json/new`、Flow 强行恢复最小化窗口、冷启动缺少后台启动标志以及视频模式无条件置顶）。默认全程静默在后台运行，仅在显式传 `--show-browser` 或开启控制台显示选项时才弹出。
- **技术细节**：
  - `cdp_protocol.py`：新增 `create_tab_in_background(port, url, *, background=True, ...)`，优先通过浏览器级 WS 发 `Target.createTarget({"url": ..., "background": True})` 并按 `targetId` 取回目标（WS 不可用时再 WARN 回退 `/json/new`）；将 `open_or_reuse_gemini_tab`、`open_or_attach_conversation_tab`、`launch_account_chrome`、`cdp_flow.open_or_reuse_flow_tab`、`cdp_media._probe_shadow_tab_for_images` 与 `gemini_skills._open_skills_tab` 统一切换；
  - `cdp_protocol.py`：`launch_account_chrome(visible=False)` 在 Windows 下补齐 `STARTUPINFO`（`dwFlags |= STARTF_USESHOWWINDOW`, `wShowWindow = 7` 即 `SW_SHOWMINNOACTIVE`），避免冷启动闪窗或抢焦点；
  - `cdp_flow.py`：`_ensure_flow_window_visible(cdp, allow_foreground=False)` 在 `allow_foreground=False` 时不再调用 `Browser.setWindowBounds({"windowState": "normal"})` 或 `Page.bringToFront`，避免把最小化 Chrome 弹回桌面；
  - `cdp_media.py`：`run_gemini_video_turn` 新增 `allow_foreground: bool = False` 门控 `Page.bringToFront`（默认不置顶）。

### Google Flow 生图稳定性、原图护栏与批量提速优化 (`cdp_flow.py`, `cdp_protocol.py`, `worker_executor.py`, `delegate_cli.py`, `task_bus.py`, `server_internal_api.py`, `test_v062_flow_opt.py`, `test_v062_flow_cli.py`)
- **白话**：针对批量封面/分镜出图场景实测暴露的 4 类痛点逐一根治——加载遮罩淡出期不再误杀失败、页面繁忙时点击超时放宽并允许未提交态自动重试、原图下载失败先滚动悬停重试且绝不把 `512×512` 缩略图静默伪装成 2K 原图、解除 Flow 被 Gemini 5 小时限流冷却拖慢的瓶颈并自动清理临时标签页。
- **技术细节**：
  - `cdp_flow.py`：`_click_flow_start_generation` 对 `FLOW-LOADING-PAGE` / `loading-page` / `fade-out` / `spinner` / `backdrop` 等瞬态层轮询等待消失（上限 `10.0s`，步长 `0.4s`）后再探测点击；
  - `cdp_protocol.py` & `cdp_flow.py`：`trusted_click` 默认 `event_timeout` 提至 `6.0s`（保留 `mouse_move` `2.5s` 与 `move_deadline`）；0 积分图片在 `NotSent` 阶段遇超时退避 `1.5s` 自动重试 1 次（付费视频保持零重试）；
  - `cdp_flow.py`：`_download_flow_media_bytes` 首轮失败先 `scrollIntoView({block:"center"}) + hover` 重试 1 次卡片下载；若最终仍回退 `flow_page_fetch` 且宽或高 `< 1024px`，显式标注 `degraded_thumbnail: true`、`download_source: "flow_page_fetch"` 与 WARN，并经 `worker_executor._finalize_image_gen_turn` 与 `TaskBus.build_compact_report` 端到端透传；
  - `task_bus.py` & `server_internal_api.py`：将 Flow 冷却与 Gemini 解耦（`/_internal/delegate/media_guard` 支持可选 `engine`，Flow 默认单账号 `4.0s` / 全局 `2.0s`，Gemini 维持 `25.0s` / `12.0s`）；
  - `cdp_flow.py`：`run_flow_image_turn` 0 积分图片跳过余额弹窗、参考图上传改为轮询附件 chip（上限 `4.0s`）、支持 `count > 1` 等齐批量下载与 `exclude_claimed_keys` 并发防串图；`harvest_flow_media` 新增 `max_items` 支持批量拾取；
  - `worker_executor.py`：任务结束 `finally` 中释放 `tab_lease` 前 best-effort 关闭本次新建的临时 Flow Tab（`Target.closeTarget`），防止批量出图 Tab 堆积；走 Flow 原生比例控件时不再向 Prompt 注入冗余中文比例后缀；
  - `delegate_cli.py`：`image` 与 `_worker` 补齐 `--count`（1~4）、`--resolution`（`1k`/`2k`）、`--show-browser`，修复 `--detach` 下丢失 `--engine` / `--model` 的问题。

### Skill 同步升级至 `0.6.2` (`host_skills_installer.py`)
- `SKILL_VERSION` 升至 `"0.6.2"`，统一双引擎说明口径，补全 `wincontrol image` 真实参数清单、stdout JSON 字段（`images[0].path`、`width`、`height`、`download_source`、`degraded_thumbnail`）及无人值守批量脚本注意事项。

### 回归测试验收
- 新增 `test_v062_flow_opt.py`、`test_v062_flow_cli.py`、`test_v062_silent_chrome.py`；
- 联合既有回归套件 `py_compile` + `unittest test_v062_flow_opt test_v062_flow_cli test_v062_silent_chrome test_v057_flow_and_video test_v040_image_mode test_v061_multitask test_v061_canvas test_v060_long_prompt_txt test_v0311_temp_pass_and_guards` **`118/118 OK`**。

---

## [v0.6.1] - 2026-12-29

### 多任务并发隔离（默认上限 3 条，互不打架） (`task_bus.py`, `server_internal_api.py`, `worker_executor.py`, `delegate_cli.py`, `test_v061_multitask.py`)
- **白话**：以前多个任务同时派发时可能抢同一个浏览器标签页、互相覆盖草稿，或者一个任务结束时顺手把另一个任务的临时目录通行证收走。现在默认支持单账号最多 **3 条任务并发执行**，每条任务独占自己的独立标签页，第 4 条会明确排队或提示已达上限；临时工作区权限改为引用计数管理，互不干扰。
- **技术细节**：
  - `task_bus.py`：新增 `DEFAULT_MAX_CONCURRENT_PER_ACCOUNT = 3` 与 `AccountConcurrencyLimitError`（`error_code="account_concurrency_limit"`）；新增线程安全且可重启重建的每账号并发槽位（`acquire_account_slot` / `release_account_slot` / `get_account_concurrency_state`，支持 `wait_timeout_sec`）及独占标签页租约（`claim_tab_lease` / `release_tab_lease` / `get_leased_tab_ids`）；将 `temp_pass` 升级为按 `(host_agent, norm_cwd)` 的引用计数表（Windows 路径大小写与斜杠归一化），仅归零时收回；终态/取消/孤儿回收统一经 `_release_task_leases_locked` 幂等释放；
  - `server_internal_api.py`：`/_internal/delegate/create` 接入 `delegate.max_concurrent_per_account`（默认 `3`）与 `concurrency_wait_timeout_sec`（超限返回 HTTP `429` + `account_concurrency_limit`）；新增 `/_internal/delegate/slot` 与 `/_internal/delegate/tab_lease` 接口；
  - `worker_executor.py` & `delegate_cli.py`：新增 `_acquire_isolated_tab`，非 `resume` 任务恒传 `force_new=True` 并原子申请 tab 租约（撞车重试最多 3 次），`resume` 保持复用原会话；占槽超限返回明确 `exit_code=16`；failover 切备用账号前先校验并占用备用槽位；补齐 `tool_requested` / `tool_used` / `tool_fallback_reason` / `artifacts` / `sources` 5 字段在网关上报、脱敏持久化、`build_compact_report` 与 `_normalize_cli_report` 中的端到端透传。

### Gemini Web Canvas 与 Deep Research 模式支持 (`cdp_canvas.py`, `cdp_driver.py`, `worker_executor.py`, `delegate_cli.py`, `test_v061_canvas.py`)
- **白话**：新增显式 `--tool canvas` / `--tool deep_research` 模式（默认 `none`，不影响既有对话、打包、生图与生视频流程）。Canvas 模式下会自动打开工具菜单切换到 Canvas、在后台等待右侧面板生成完毕，并直接读取底层编辑器的**完整无损源码**（即使长网页或带内联 SVG 也不会因为虚拟滚动被截断），按 `v1 -> v2` 版本号原子保存到本地目录，不把大段 HTML 塞回对话上下文；Deep Research 支持提取参考信源链接。
- **技术细节**：
  - 新增纯 stdlib 模块 `cdp_canvas.py`：工具开关 `normalize_tool_name` / `activate_tool_on_page`（白名单 + 排除词防误点 + 二次 DOM 确认 + 菜单项最长 `1.6s` 轮询）；`_click_point_safely` 遇 `TimeoutError` 自动降级为 `document.elementFromPoint(x, y).click()`；
  - 无损工件提取 `extract_canvas_artifact_on_page` 优先读取 Gemini Canvas 底层 Monaco 完整模型 **`window.monaco.editor.getModels()`**（`method: "editor_model"`，彻底解决 `.view-line` 虚拟滚动截断），其次回退 `textarea` / `.cm-content` / `.view-line` / `pre code`；基于 stdlib `HTMLParser` 的 `compute_close_checks` 校验 `doctype`、`</html>`、`wx-article-content` 闭合与 `<svg>` 平衡；`save_canvas_artifact` 支持 `v1 -> v2` 版本化原子落盘；`summarize_for_stdout` 剥离大工件正文仅回传元数据与文件路径；
  - `cdp_driver.py` / `worker_executor.py` / `delegate_cli.py`：`delegate` / `resume` / `harvest` 新增 `--tool {none,canvas,deep_research}`、`--allow-tool-fallback`、`--artifact-name`（`harvest` 同步支持 `--output-dir`）；`--tool canvas|deep_research` 在 `--mode auto` 下自动路由至 `bundle`；`_poll_turn_until_done` 将 Canvas 面板变化纳入 `dom_sig` 防 `idle_timeout` 误杀；修复 `_run_one_turn` 作用域误引 `args` 的问题（统一收敛至 `_WorkerRuntime`）。

### 默认后台静默执行与隐藏页点击超时根治 (`cdp_protocol.py`, `cdp_driver.py`, `worker_executor.py`, `delegate_cli.py`, `test_v057_flow_and_video.py`)
- **白话**：以前浏览器窗口在后台或被遮挡时，鼠标点击指令会反复卡超时长达 3~5 分钟；而且每次调用都会强行把浏览器弹到前台抢焦点。现在 Gemini Web 调用**默认在后台静默完成、不再弹出抢焦点**；遇到后台渲染暂停导致的点击超时会秒级自动切换为网页原生 DOM focus/click 继续执行；想实时看进度时随时加 `--show-browser` 或在控制台点「打开网页」即可。
- **技术细节**：
  - `cdp_protocol.py`：`mouse_move` / `human_move_and_click` / `trusted_click` 单步 `Input.dispatchMouseEvent` 默认超时从 `10.0s` 降至 `2.5s`（点击 `3.0s`），增加 `move_deadline` 总超时保护与 `mousePressed`/`mouseReleased` 成对释放保护；`ensure_window_visible()` 补充二次 `document.visibilityState` 校验告警；
  - `cdp_driver.py`：全链路（`_prepare_turn_session` / `_select_ui_mode_on_page` / `_select_model_on_page` / `_select_thinking_level_on_page` / `_insert_mention_and_prompt` / `_submit_with_verification`）捕获 `TimeoutError` 并快速降级（DOM focus / `elementFromPoint().click()` / 单次 `Enter` 后直跳原子 DOM `b.click()`）；新增 `allow_foreground: bool = False` 控制是否允许置顶/恢复窗口；
  - `worker_executor.py` & `delegate_cli.py`：新增 `--show-browser` 与配置项 `delegate.show_browser_window`（默认 `false`），默认静默启动/运行后台 Chrome（Google Flow `cdp_flow.py` 保持原有可见性保障逻辑不变）。

### 回归测试与实机验收
- 新增 `test_v061_multitask.py` 与 `test_v061_canvas.py`，并在 `test_v057_flow_and_video.py` 补充后台隐藏页超时降级与 `allow_foreground` 默认静默断言；
- 针对性回归：`py_compile` + `unittest test_v061_multitask test_v061_canvas test_v057_flow_and_video test_v060_long_prompt_txt test_v0311_temp_pass_and_guards` **`84/84 OK`**，另 `test_v033_cdp_resilience.py` **15/15 PASS**、`test_v034_modes_thinking.py` **23/23 PASS**；
- 实机验收（后台 `vis=hidden` Chrome + 网关重启）：并发槽位 `1/3`~`3/3` 成功且第 4 条 HTTP `429` (`account_concurrency_limit`) 拦截、`tab_lease` 同端口互斥生效；真实 Canvas 端到端生成 `53s` 完成并经 `window.monaco.editor.getModels()` 无损提取完整 HTML5 + 内联 `<svg>`（`has_doctype=True`、`has_html_close=True`、`svg_balanced=True`）。

---

## [v0.6.0] - 2026-12-29

### 无 MCP 回退模式下超长 Prompt 自动转 `.txt` 附件上传 (`bundle_fallback.py`, `cdp_media.py`, `cdp_driver.py`, `worker_executor.py`, `test_v060_long_prompt_txt.py`)
- **白话**：在无 MCP 打包回退模式下，如果主任务指令特别长或换行很多，系统会自动脱敏存成 `.txt` 附件上传，输入框只留一小段引导头和前 200 字预览——不再卡顿、不再丢字，也不额外消耗本地 Agent Token 或增加网页端请求频率；一旦附件上传没确认成功，会自动告警并退回原样直输，绝不发出空指令。
- **技术细节**：
  - `bundle_fallback.py`：新增 `LONG_PROMPT_TXT_CHARS_DEFAULT = 6000`、`LONG_PROMPT_TXT_LINES_DEFAULT = 120`、`should_offload_prompt_to_txt(...)` 与 `write_sanitized_prompt_attachment(...)`（经 `SecretRedactor.redact_text` 脱敏后原子写入 `.runtime/bundles/prompt_<task_id>.txt`）；严格排除 `image_gen`、`video_gen` 与 `mcp_duplex`，并支持配置项 `delegate.long_prompt_txt_chars` / `delegate.long_prompt_txt_lines`（设 `0` 可关闭）；
  - `cdp_media.py`：`_attach_files_to_page` 新增 `strict_non_image: bool = False`，开启严格模式时移除原非图片上传 `chips.length > 0 || true` 假阳性兜底，必须确认 `attached == True` 且输入区挂载芯片，并增加有界轮询上限；
  - `worker_executor.py`：`_WorkerRuntime` 新增 `strict_non_image_attach` 与仅内存持有的 `prompt_txt_fallback_body`；命中阈值时将 `prompt_<task_id>.txt` 置于 `ctx.all_attaches` 首位（先于 `bundle_<task_id>.md`）；
  - `cdp_driver.py`：`_prepare_turn_session` / `run_gemini_web_turn` 新增 `strict_non_image_attach` 与 `fallback_prompt_body`，严格非图片附件上传失败时告警并回退直接注入原完整正文，无回退正文时 fail-closed 返回 `attachment_upload_failed`。

### `wincontrol ping` 休眠浏览器语义优化与 Beta 闭环技能同步 (`host_skills_installer.py`)
- **白话**：修复了“托管浏览器只是没启动（休眠中），AI 却误以为账号不可用而停下来让用户去控制台手动点开浏览器”的体验痛点。现在 `ping` 会明确告诉本地 AI 当前账号已初始化且支持自动拉起，直接发起 `loop start --step` 即可自动唤醒浏览器。
- **技术细节**：
  - `cmd_ping` 新增顶层 `configured_accounts`、`initialized_accounts`、`auto_launch_supported`，并在每个账号条目中补充 `profile_initialized` 与 `auto_launch_supported`；当 `ready_accounts == 0` 且 `initialized_accounts > 0` 时返回明确说明文案；
  - `BETA_LOOP_SKILL_VERSION` 由 `0.5.3` 升至 `0.5.4`，`_render_beta_loop_skill` 明确写入「`ready_accounts: 0` 但 `auto_launch_supported: true` / `profile_initialized: true` 不是阻塞，直接推进 `loop start --step`」规则，并通过 `install-rule --all-connected` 同步至本机全部已接入客户端。

### 回归测试验收 (`test_v060_long_prompt_txt.py`, `test_v057_flow_and_video.py`)
- 新增 `test_v060_long_prompt_txt.py` **7/7 OK**（覆盖字符/换行双阈值、模式隔离、密钥脱敏落盘、非图片芯片严格校验、上传失败安全回退直输、worker 引导头组装）；
- 联合既有回归套件 `test_v057_flow_and_video.py` **43/43 OK** + `test_v040_image_mode.py` **10/10 OK** + `test_v033_cdp_resilience.py` **15/15 PASS** 全部通过。

---

## [v0.5.9] - 2026-12-25

### Google Flow 专属项目隔离（不污染个人项目） (`cdp_flow.py`, `worker_executor.py`, `delegate_cli.py`)
- **白话**：自动在 Flow 中新建并长期复用专属项目（默认 `WinControl MCP`），不再把自动生成的图片/视频放进用户已有的个人项目；如果专属项目被删除会自动重建，拾取时也会精准切回对应项目。
- **技术细节**：
  - 按账号在 `.runtime/flow_workspace.json` 持久化专属项目 URL（仅元数据、零凭据）：新增 `extract_flow_project_id`、`load_dedicated_flow_project_url`、`save_dedicated_flow_project_url`、`clear_dedicated_flow_project_url`；
  - `_ensure_flow_workspace(..., create_dedicated=True, dedicated_title="WinControl MCP")` 遇个人项目自动退回 Flow 首页，优先复用标题含 `WinControl MCP` 的已有卡片，否则点击 `New project` / `新建项目` / `创建项目` 新建并尽力自动重命名（失败不阻塞出图）；
  - `run_flow_image_turn` / `run_flow_video_turn` 默认开启 `create_dedicated=True`；`worker_executor.py` 在 `_on_conv` 回调中自动持久化新建项目 URL；
  - `harvest_flow_media` 新增 `expected_project_url`，拾取前自动校验并切回对应项目。

### Flow 提交可靠性根治：窗口自愈、按钮就绪等待与被动网络观测 (`cdp_protocol.py`, `cdp_flow.py`)
- **白话**：即使后台浏览器被系统最小化或隐藏，也能自动恢复可见再操作；输完提示词或传完参考图会等按钮真正可点再提交；用只读方式观测浏览器自己发出的生成请求，既避免慢响应误判重发，也让付费视频在首击真被吞时几秒内快败而不用干等 6 分钟（付费视频仍严守绝不二次点击底线）；中文等多语言未登录落地页也能立刻识别提示登录。
- **技术细节**：
  - `cdp_protocol.py`：`mouseReleased` 补齐 `buttons: 0`；新增 `CdpClient.trusted_click(...)` 与 `CdpClient.ensure_window_visible(...)`（标准 CDP `Browser.getWindowForTarget` + `Browser.setWindowBounds(windowState="normal")`）；
  - 移除废弃参数 `force_dom_click`；新增 `_wait_flow_start_button_ready`、`_insert_flow_prompt` 空写单次静默重试、`_submit_flow_prompt_via_enter` 按钮可用性校验与文末光标定位；
  - 新增被动只读 `_arm_flow_network_monitor` / `_inspect_flow_network_submit_signal`（观测 `Network.requestWillBeSent` 生成 POST 与 `recaptcha/enterprise` 信号，无任何私有 RPC 重放或篡改），接入 `_check_flow_submit_accepted`（加 `max_polls` 上界）；
  - 付费视频点击后在 `try:` 内增加 8s 被动只读观测（**零重试**），仅在监听就绪、零 POST、编辑器未清空且按钮仍空闲时快败返回 `NOT_SENT` / `flow_submit_not_accepted`；
  - `_detect_flow_page_blocker` 补充检测非 `/project/` 页面上的 `a[href*='accounts.google.com/ServiceLogin']`；抽出 `_make_flow_result` 统一结果工厂收敛重复返回字典。

### 防串图护栏闭环与跨任务隔离、视频回执对齐 (`cdp_flow.py`, `media_store.py`, `task_bus.py`, `worker_executor.py`, `delegate_cli.py`)
- **白话**：彻底封堵 4 类串图与漏拾取死角——链接签名刷新照样能识别旧图、缺历史基线直接拒绝盲抓（且不再乱拉起浏览器）、同项目里其他任务已认领的成图绝不会被误抓、已完成任务重复点拾取直接复用本地结果；付费视频超时也能在 `--list-pending` 待取回列表中查到。
- **技术细节**：
  - 新增 `canonical_flow_media_key` 剥离易变签名 query 与 Google `=s512`/`=w2048-...` 尺寸后缀，保留稳定身份参数；基线快照上限提升至 200 并引入 `baseline_captured` 哨兵；
  - `MediaReceiptStore` 补齐 `media_kind`、`baseline_captured`、`submit_state`、`claimed_asset_keys` 及 `get_claimed_asset_keys(conversation_url=..., exclude_task_id=...)`；`list_pending` 过滤 `NotSent`/`RefusedNotBilled`；
  - `worker_executor.py` 抽出共享 `_make_flow_callbacks` 统一图片/视频双轨回执生命周期、提交态同步与外层异常状态保留；
  - `delegate_cli.py` 新增 `harvest --force`、已完成且产物完好任务幂等短路（`already_completed: true`），并将 `harvest_baseline_missing` 拦截前移至 `_ensure_account_chrome` 之前；拾取排除集合合并 `baseline ∪ 其他任务已认领资产键`。

### 跨层单一元数据契约与白名单可拾取状态机 (`task_bus.py`, `server_internal_api.py`, `worker_executor.py`, `delegate_cli.py`)
- **白话**：把原先分散在 6 个文件里手工同步的引擎/扣费/状态字段收口到同一份契约定义，补齐视频干跑 `dry_run` 透传与 `videos` 脱敏，并把可拾取判断从黑名单反转为白名单防止以后漏网。
- **技术细节**：
  - `task_bus.py` 新增白名单 `HARVESTABLE_SUBMIT_STATES = {"Accepted", "Indeterminate"}` 与 `is_task_harvestable(task)`，`NON_HARVESTABLE_ERROR_CODES` 补入 `flow_ui_unavailable`、`gemini_5h_rate_limited`；
  - 定义单一契约常量表及 `extract_media_meta` / `merge_media_meta`，`TaskBus.report_task_done`、`build_compact_report`、`server_internal_api.py` 与 `_normalize_cli_report` 全部共用同一份定义；
  - `TaskBus.report_task_done` 支持 `dry_run`、`baseline_captured`、`baseline_media_urls`，并对 `videos` 执行 `SecretRedactor.redact_json`。

### 回归测试验收 (`test_v057_flow_and_video.py`)
- 离线回归全绿：`py_compile`（`-W error::DeprecationWarning`）零警告通过；`test_v057_flow_and_video.py` 扩至 **43/43 OK**，联合既有套件（`test_v040_image_mode` / `test_v042_craft_flow_bridge` / `test_v043_agent_image_routing` / `test_v054_scheme_a`）共 **70/70 OK**；`test_v033_cdp_resilience.py` **15/15 PASS**；`test_v052_qt_gui.py` **51/51 PASS**；合规扫描通过。

---

## [v0.5.8] - 2026-12-25

### Google Flow 信任提交可靠性根治 (`cdp_protocol.py`, `cdp_flow.py`)
- **白话**：彻底解决 Flow 提示词填进去了但“点不动生成按钮”的问题；0 积分生图点击未生效时会自动补救提交，付费视频继续严守“绝不自动重发”底线。
- **技术细节**：
  - 移除所有会被 Flow `flow-base-prompt-box.submit(a)`（`a.isTrusted` 校验）静默丢弃的非信任 DOM `b.click()`；
  - `cdp_protocol.py` 中 `human_move_and_click` 的 `mousePressed` 补齐 `buttons: 1`；
  - `_insert_flow_prompt` 与 `_click_flow_start_generation` 在探测按钮坐标前统一先执行 `Page.bringToFront` 激活标签页；
  - 0 积分生图未进入生成态时按「信任 `Enter` 键提交（`_submit_flow_prompt_via_enter`）→ 信任中心点点击（`direct_center_click=True`）」两级补救，均失败时快失败返回 `flow_submit_not_accepted` 并保持 `SubmitState.NOT_SENT`（付费视频仍为严格单次点击，绝不重试）。

### 零额度拾取防串图护栏与结构化失败元数据透传 (`cdp_flow.py`, `media_store.py`, `task_bus.py`, `server_internal_api.py`, `worker_executor.py`, `delegate_cli.py`)
- **白话**：修复“生图未提交却提示拾取，结果把同项目里的上一张旧图抓回来当新图”的串图问题；仅用 Flow 模式下报错文案不再误导提示“自动回退”。
- **技术细节**：
  - Flow 任务启动前记录页面已有产物 URL 基线（`baseline_media_urls`）至任务记录与 `MediaReceiptStore`（新增 `get_receipt()`）；
  - `task_bus.py` 与 `server_internal_api.py` 完整透传并输出 `engine_used`、`submit_state`、`charged`、`next_action`、`quoted_credits`、`credit_balance`、`fallback_reason`、`videos`，且对 `NotSent`/`RefusedNotBilled` 及不可拾取错误码**不再生成 `harvest_cmd`**；
  - `worker_executor.py` 失败时直接上报结构化字段，不再通过 `raise RuntimeError` 丢失状态信息；
  - `delegate_cli.py` 新增 `_normalize_cli_report` 兼容旧内存服务，并在 `cmd_harvest` 直接拦截未提交任务（`exit_code=2`, `harvest_not_submitted`），同时把 `baseline_media_urls` 传给 `harvest_flow_media(..., exclude_urls=...)` 过滤旧图（页面仅剩旧图时返回 `no_new_media_found`）；
  - `flow_only` 模式下报错明确说明未自动回退 Gemini 网页版及切换路径。

### 全 Agent 客户端程序内一键升级 Skill 与防旧进程降级覆写 (`host_skills_installer.py`, `delegate_cli.py`, `ui_state.py`, `qt_tab_accounts.py`)
- **白话**：控制台不再只能逐个客户端点升级，现在支持**一键把本机全部已接入的 AI 工具**（Antigravity / Codex CLI / Claude Code / TRAE CN / WorkBuddy 及 Cursor 等单项目规则）同步升到最新版，并顺带更新已开启的 Beta 闭环技能；同时彻底杜绝托盘旧进程把新版 Skill 覆写降级回老版本。
- **技术细节**：
  - 新增 `_version_tuple` / `_is_version_older` 语义版本 `<` 比较，取代原有 `!=` 字符串比对；
  - `_inspect_rule_file` 联动检测已安装的独立 Beta 技能 `wincontrol-loop` 版本（未安装时绝不擅自安装）；
  - 抽出 `install_single_host_rule` 与 `upgrade_all_connected_hosts`，CLI `install-rule` 新增 `--all-connected`（或 `--agent all`）与 `--force`；
  - `ui_state.summarize_local_agents` 汇总全局与单项目返回 `upgradeable_count`；
  - `qt_tab_accounts.py` 在「账号与接入 → ② 本地 AI 工具接入」标题栏新增 **`一键升级全部 (N)` / `同步全部 Skill`** 按钮及单项目规则 **`升级`** 按钮，所有控制台安装/升级操作统一经 `_run_install_rule_subprocess` 在独立子进程调用磁盘最新 `delegate_cli.py`。

### 回归验收与真机 0 积分实测 (`test_v057_flow_and_video.py`)
- 离线防回归测试全绿：`test_v057_flow_and_video.py` 扩至 **29/29 OK**，联合既有套件（`test_v040_image_mode` / `test_v042_craft_flow_bridge` / `test_v043_agent_image_routing` / `test_v054_scheme_a`）+ `test_v033_cdp_resilience.py` **15/15 PASS** + `test_v052_qt_gui.py` **51/51 PASS** 全部通过。
- 0 积分真机闭环验证通过：Flow 信任提交稳定产出全新 **2048×2048** 作品（耗时 **61s**，账户积分余额零变化，标签页保持 1 个无泄漏）；本机全部已接入多端客户端通过 `--all-connected` 一键同步升级完成。

---

## [v0.5.7] - 2026-12-25

### Google Flow + Gemini Web 双引擎生图/生视频与合规积分护栏 (`cdp_flow.py`, `cdp_media.py`, `worker_executor.py`, `delegate_cli.py`, `media_store.py`, `host_skills_installer.py`, `settings_presets.py`, `qt_tab_settings.py`)
- **画图默认走 Google Flow（0 积分，不占 Gemini 5h 对话额度）**：
  - `wincontrol image` 新增 `--engine auto|flow|gemini`，默认策略 `flow_first`：优先复用托管 Chromium 登录态走 `flow.google.com`（实测 `Nano Banana 3` 生图显示 `0 credits`），遇到地区/配额/登录/UI 不可用或提交未生效时透明回退 Gemini 网页版；`wincontrol resume` 续聊改图自动走 Gemini 网页版保留原会话上下文。
  - 新增 `wincontrol video` 子命令，支持 Gemini 网页版 0 积分通道（`Create video`，受 5h 算力窗口限制，约 3–5 条/窗）与 Google Flow 通道（实测 `Veo 3.1 - Lite` / `Omni 1.2 Flash`，支持首尾帧与参考图）；命中 Gemini 5h 限流时绝不静默切换付费 Flow。
- **100% 合规纯标准库 CDP 驱动 + 4 项积分防误烧硬护栏**：
  - 新建独立模块 `cdp_flow.py`（零 Playwright/Patchright、零 Cookie 解密、零 reCAPTCHA 刷取、零私有 RPC 重放），直接基于现有 `cdp_protocol` 驱动真实 Angular Material 页面。
  - 内建 4 项工程级积分护栏：`NotSent` / `Accepted` / `RefusedNotBilled` / `Indeterminate` 4 态防重发状态机（扣分任务点击即进入 `Indeterminate`，绝不自动重试）；提交前实时读取 `Generating will use N credits` 报价并对比 `max_credits` 与 `--confirm-credits`（未确认或超预算 fail-closed 拦截）；支持 `--no-spend` 零扣费报价演练；输出数量默认强制 `x1` 防误双倍扣分。
- **控制台设置页升级为「画图、视频与看图」**：
  - `settings_presets.py` 新增 `IMAGE_ENGINE_PRESETS`、`VIDEO_ENGINE_PRESETS`、`FLOW_VIDEO_MODEL_PRESETS`（白话 + 官方参考积分锚点）；将 `video_engine`、`flow_video_model`、`flow_video_max_credits`、`flow_video_confirm_before_spend` 加入 `FORBIDDEN_SCENE_KEYS`，确保切换顶部「一键选个使用习惯」绝不会意外开启扣分视频。
  - `qt_tab_settings.py` 新增引擎下拉框与动态展开的 Google Flow 视频子面板（默认模型、单次积分上限默认 30、显式确认勾选与实时扣分警示）；修复 `_flow_video_frame` 纵向边框重叠问题。
  - `media_store.py` 向后兼容扩展 `storyboard_manifest.json`，可选记录 `media_type` / `engine` / `estimated_credits` / `duration_sec`。
- **真机实测根治 5 项 Flow 线上问题 + 程序内 Skill 一键升级**：
  - 升级 `dismiss_flow_overlays()` 自动关闭底部 Cookie 横幅 `.glue-cookie-notification-bar`，解决遮挡 `Start generation` 按钮导致的 180s 空等。
  - 新增点击前 `elementFromPoint` hit-test 遮挡检查与点击后提交生效校验（0 积分生图未生效快失败返回 `flow_submit_not_accepted` 自动回退 Gemini Web）。
  - 修复 `_download_flow_media_bytes()` 盲点全局第一个 `Download` 按钮的问题，改为按精确 `media_url` 定位单产物卡片（`mediaCount === 1`）并自动选择最高清免费选项（排除含 `credit`/`积分` 付费项）。
  - 新增 `cdp_flow.harvest_flow_media()`，升级 `delegate_cli.py` `cmd_harvest` 识别 `flow.google.com` URL 复用已有标签页零额度拾取，彻底解决误报 `needs_human` 与重复标签页泄漏。
  - 补齐 `worker_executor.py` Flow 路径的 `MediaReceiptStore.record_pending`（`NotSent` 自动清理、`INDETERMINATE` 保留）与 30s 节流 `stderr` 心跳进度。
  - `runtime_common.APP_VERSION` 与 `host_skills_installer.SKILL_VERSION` 同步升至 **`0.5.7`**；控制台「账号与接入 → ② 本地 AI 工具接入」会自动标出旧版 Skill 并将右侧按钮切为一键 **`升级迁移`**。
- **验收与真机 0 积分实测**：
  - 离线测试合计 **146/146 PASS**（新增 `test_v057_flow_and_video.py` **19/19 OK**，含 AST 合规扫描与 6 项根因防回归用例；`test_v051_settings_ux.py` 43/43；`test_v052_qt_gui.py` 51/51）。
  - 3 项 0 积分真机全闭环实测通过（CDP `9223`）：Flow 0 积分出图 **2048×2048（3.19 MB，耗时 79s）**、`--no-spend` 查价 `Veo 3.1 - Lite` 预计 **10 积分**（账户余额实测前后均精确为 **1,050**，净消耗 **0**）、`harvest` **0.90s** 零额度精准拾取且标签页保持 1 个无泄漏。

---

## [v0.5.6] - 2026-12-25

### 设置页「大白话 + 真实参数锚点」与防截断优化 (`settings_presets.py`, `qt_tab_settings.py`, `runtime_common.py`)
- **告别“过于抽象的纯白话”，直接看见真实模式、模型顺序与秒数**：
  - **字段名去重**：「让 Gemini 帮忙」子页第 1 行由 `平时怎么让 Gemini 帮忙` 改为 **`默认执行方式`**，不再与左侧页标题重复。
  - **执行方式明示网页端模式**：下拉选项改为 **`自动切换 Chat / Task（推荐）`**、**`仅用深度聊天 · Chat（省 Task 额度）`**、**`优先多步任务 · Task（满额退回 Chat）`**、**`快速问答 · Chat Fast（轻量任务）`**（底层 `config.json` 仍存英文键 `balanced` / `chat_high` / `task_neon` / `chat_fast`，100% 向后兼容）。
  - **模型回退顺序一目了然**：预设直接展示核心顺序（如 **`强模型优先 · Neon → Helium → Carbon（推荐）`**、**`速度优先 · Carbon → Hydrogen → Neon`**、**`仅用强模型 · 不回退 Auto`**、**`自动挑选 · Auto 优先`**）；全局自定义项 `CUSTOM_LABEL` 从生硬的 `自己填` 统一改为 **`自定义`**。
  - **超时与画图节奏直接标注秒数**：
    - `DELEGATE_TIMEOUT_PRESETS` 改为 **`标准 · 聊 90s / Task 150s（推荐）`**、**`宽松 · 聊 150s / Task 240s（大项目）`**、**`快速止损 · 聊 60s / Task 90s`**，并在下方补充说明：`页面长时间无新输出时判卡住；人工登录/验证宽限分别为 120s / 240s / 60s。`
    - `IMAGE_PACING_PRESETS` 改为 **`稳妥 · 超时 180s / 间隔 12–25s（推荐）`**、**`大批量 · 超时 240s / 间隔 18–40s`**、**`快速试画 · 超时 120s / 间隔 6–12s`**。
  - **防截断布局调整**：放宽 `opt_settings_session_preset` / `opt_delegate_timeout_preset` / `opt_img_pacing_preset` 最小宽度至 `360px`，`opt_model_preset` 至 `380px`，避免带参数锚点的选项文字出现省略号截断。
  - **版本号同步**：`runtime_common.APP_VERSION` 升至 `0.5.6`。

---

## [v0.5.5] - 2026-12-25

### 单项目去冗余与设置冲突修复 + 流畅度深度优化 + 核心架构模块化减重 (`runtime_common.py`, `tray_app.py`, `qt_tab_*.py`, `qt_dialogs.py`, `qt_tunnel_wizards.py`, `delegate_cli.py`, `worker_executor.py`, `loop_runner.py`, `host_skills_installer.py`, `server.py`, `server_security.py`, `tools_git_fs.py`, `server_internal_api.py`, `cdp_driver.py`, `cdp_protocol.py`, `cdp_media.py`, `tunnel_manager.py`, `tunnel_watchdog.py`, `qt_core.py`, `gemini_skills.py`, `task_bus.py`)
- **账号接入单项目去冗余与设置冲突修复（方案 A）**：
  - 某本地 AI 工具已开启「全局开关」后，对应 `+ 单项目` 按钮自动置灰并提示原因；已存在的冗余单项目规则行以琥珀色标注 **`[与全局重复 · 可安全移除]`** 并附说明 tooltip。
  - 在「账号与接入」与「系统设置 → 文件夹与安全」两页补齐分工边界说明，修正 `redaction_allow_paths` 文案（仅豁免文件名拦截，不豁免内容脱敏）。
  - 两个标注「立刻生效」的开关（`tunnel_watchdog_enabled` / `auto_temp_pass`）改为真实热写盘生效；`换新口令` 不再吞掉其他子页未保存草稿。
  - 消除硬编码端口 `8767`；补全「老配置 / 手动填写」页保存时的 `tunnel_mode` 切换；全局版本号统一收口引用 `runtime_common.APP_VERSION` (`0.5.5`)。
- **交互统一与细节收口（方案 B）**：
  - `AccountEditorDialog`（`qt_dialogs.py`）策略下拉改用白话映射 `settings_presets.SESSION_PRESET_PLAIN`，`chk_dev` 文案中性化；移除全库零调用的 `BindAccountDialog`（67L）。
  - `custom_external` 模式下隐藏重复的「测试连通性」按钮；Tailscale 设置页按钮统一为「检查 Funnel」。
  - 修复「一键选个使用习惯」场景预设从原值切到别档再切回时误报「需要重启」的 Bug（改为对比磁盘 `disk_cfg` 并在完全一致时自动 `_clear_dirty()`），描述中注明「只调整习惯项，绝不改动网址、密钥或文件夹」。
  - Beta 自动多轮配合开关关闭时，新增 `_sync_beta_controls_enabled(enabled)` 联动禁用全部 5 个子控件与安装按钮；Developer Mode 指引动态读取账号 `app_mention`。
  - 抽取 `_TunnelWizardMixin` 收敛三向导重复的复制/探活样板；删除零调用的 `_open_account_url_dialog` / `_open_bind_account_dialog`；统一托盘菜单「停止全部」及「打开工作区」tooltip；修复过期单测 `test_v048_optimizations.py` (`test_03`/`test_13`)、`test_v049_reliability.py` (`test_05`) 及 `scripts/generate_icons.py` UTF-8 BOM。
- **流畅度与响应性深度优化**：
  - 权限档位 / 桌面遥控 / L3 与遥控租约 4 处按钮的 `internal_post` 改为后台线程异步执行（`_post_internal_async`），消除主线程最长 2s 假死。
  - `tunnel_manager.find_cloudflared_pids_by_kind` 增加按 `(base_dir, kind)` 的 20s 正 / 5s 负 PID 缓存（实测 **1509.4 ms → 0.289 ms，提速 ~5200×**），并统一由 `qt_core.find_cloudflared_pids` 委托复用。
  - `build_unified_accounts` 与 `summarize_local_agents` 下沉至后台线程预计算；补齐 `load_host_verifications()` `(mtime_ns, size)` 缓存、`detect_host_installed()` 60s TTL 缓存、`inspect_cloudflared_log()` `(size, mtime_ns)` 缓存及 `load_skills_cache(readonly=True)` 免 `deepcopy` 快路径。
  - 恢复「账号与接入」Tab 周期轮询 10s CDP/Host 探测节流；切入「实时日志」Tab 改用后台线程异步读尾（offscreen 耗时 **9.9 ms → 1.0 ms**）；`_check_approvals` 增加 `(name, mtime_ns)` 缓存；窗口不可见时跳过不可见渲染。
  - 启用 `self._ui_cache`（`_set_text_cached` / `_set_qss_cached` / `_set_enabled_cached` / `_set_btn_variant_cached`）+ `_render_local_agents_section` 签名短路，消除 `_render_lease_widgets` / 顶栏状态灯 / 本地 AI 行的无变化重复样式重排。
  - `TaskBus._save_tasks_locked()` 改用紧凑 `separators=(",", ":")` 原子写盘，降低写放大。
- **核心架构模块化减重（100% 向后兼容）**：
  - 新建纯标准库 `runtime_common.py`（统一 `APP_VERSION` / `CREATE_NO_WINDOW` / `NO_PROXY_OPENER`），彻底切断 `tunnel_manager → delegate_cli` 反向依赖（`import tunnel_manager` 不再拉入 `qt_core`/`tray_app`/`PySide6`）；`delegate_cli.check_tunnel_online` 与 `tunnel_watchdog.probe_public_health` 统一复用 `tunnel_manager.check_public_health`。
  - **`tray_app.py`**：**3,964L → 1,227L (-69.0%)**，拆出 `qt_tab_control.py` (426L)、`qt_tab_accounts.py` (790L)、`qt_tab_settings.py` (1,751L)。
  - **`delegate_cli.py`**：**4,799L → 2,043L (-57.4%)**，拆出 `worker_executor.py` (832L)、`loop_runner.py` (756L)、`host_skills_installer.py` (1,355L)。
  - **`server.py`**：**6,194L → 3,280L (-47.0%)**，拆出 `server_security.py` (977L)、`tools_git_fs.py` (1,674L)、`server_internal_api.py` (786L)（保留 27 个 `@mcp.tool` 注册与字节级一致 schema）。
  - **`cdp_driver.py`**：**3,894L → 2,650L (-31.9%)**，拆出 `cdp_protocol.py` (757L)、`cdp_media.py` (948L)，`run_gemini_web_turn` 由 **489L → 81L** 分阶段子函数。
  - **验收与实测**：全部 **39/39** 个生产 `.py` `py_compile` 通过；**27/27** 离线单测/集成套件 100% PASS（含新增 `test_v055_perf_and_b.py` 与适配拆分模块路径后的静态扫描单测）；1120×740 Qt 6 原生界面抽检零裁切/重叠。

---

## [v0.5.4] - 2026-12-25

### 「连接与密码」新手零门槛重设计 + 三条内置一键向导 + 统一隧道后端引擎（保留老配置入口） (`tunnel_manager.py`, `qt_tunnel_wizards.py`, `tray_app.py`, `qt_core.py`, `settings_presets.py`, `server.py`, `start-all.ps1`, `stop-all.ps1`, `status.ps1`, `docs/manual/02-tunnel-cloudflare-tailscale.md`)
- **告别“不知道该填什么、误改本地地址”的新手劝退体验（大白话）**：
  - 重做了纯 Qt 6 原生 **「连接与密码」** 页面，用页内切换代替层层弹窗：
    - **未配置态**：隐藏会误导人的 `http://127.0.0.1:8767/mcp`，直接展示清爽的三选一卡片（**Tailscale 免费永久地址** / **Cloudflare 10 秒临时体验** / **Cloudflare 域名全自动配置**），并在底部保留清晰的 **「老配置 / 手动填写 ▸」** 入口。
    - **已配置态**：置顶高亮 **只读**「给 Gemini 填的连接地址」卡片（`复制地址` + `测试连通性`），配合当前连接方式状态卡（`更换连接方式` / 模式自适应重连或检查 / `断开连接` / 条件启用的断网自动重连开关）以及安全口令卡；点击「老配置 / 手动填写 ▸」随时进入完整手动配置视图。
- **三条内置向导，把原本复杂的命令行和后台操作全自动化（大白话）**：
  1. **Tailscale 免费永久地址（无域名首选）**：自动检测安装 → 登录态 → MagicDNS & HTTPS → 一键开启 Funnel，若首次未开 ACL 自动抓取官方确认链接并弹出浏览器按钮。
  2. **Cloudflare 10 秒临时体验（免注册）**：一键生成临时 `trycloudflare.com` 公网地址，明确提示“重启后会变”并提供升级入口；实测遇到共享 IP 的 `HTTP 429` 限流时自动快速失败并引导切到 Tailscale。
  3. **Cloudflare 域名全自动配置（零 Zero Trust 后台点击）**：采用本地托管 `--config .runtime\cf\config.yml` 模式，依次完成浏览器授权 → 输入域名 → 自动创建/复用隧道 → 绑定 DNS（遇冲突先弹窗确认再覆盖）→ 生成并校验 YAML → 后台拉起隧道并测通 `/health`。
- **老用户零回归 & 完整隔离防护**：
  - 旧版 `config.json` 无需迁移，运行时自动推断 `tunnel_mode`（有 `cloudflare_tunnel_token` → `cf_token`，仅有 `public_url` → `custom_external`，否则 `unconfigured`）。
  - 保留「老配置 / 手动填写 ▸」子视图与全部原有字段，并新增智能粘贴清洗（支持从 `cloudflared service install eyJ...` 自动提取 Token、`public_url` 自动补齐/去尾斜杠）和 `← 返回连接概览`。
- **技术细节**：
  - **`tunnel_manager.py`（新增）**：统一抽象 6 种模式（`unconfigured` / `cf_named_local` / `cf_token` / `cf_quick` / `tailscale_funnel` / `custom_external`），提供 Tailscale 状态/Funnel 解析与 12s TTL 线程安全缓存、Cloudflare 本地 YAML 渲染与 `ingress validate`、Quick Tunnel URL/429 解析、公网 `/health` 诊断、Named/Quick PID 精准隔离（`classify_cloudflared_cmdline` / `find_cloudflared_pids_by_kind` / `kill_cloudflared_by_kind`）、模式切换清理与统一 `probe_tunnel_status()`。
  - **`qt_tunnel_wizards.py`（新增）**：纯 `PySide6` Qt 6 原生向导（`QuickTunnelDialog`、`TailscaleWizardDialog`、`CloudflareAutoWizardDialog`），后台线程 + `UiDispatcher` 安全刷新，全程支持取消并回收子进程。
  - **`tray_app.py`**：重写 `_build_cat_conn`（页内 `QStackedWidget` 三视图）；`ent_endpoint` 设为严格 `setReadOnly(True)`；顶部状态灯与按钮文案按模式自适应；`TunnelWatchdog` 仅在 `cf_token` / `cf_named_local` 下自动重启（`cf_quick` 禁用自动重启防域名漂移，`tailscale_funnel` / `custom_external` 跳过进程重启）；托盘菜单改走 `_current_endpoint_url()`，账号探活改读统一 `st["tunnel"]["online"]`；窗口标题与副标题同步为 `v0.5.4`。
  - **`qt_core.py`**：`probe_runtime()` 接入 `tunnel_manager.probe_tunnel_status()` 输出 `st["tunnel"]` 并保留 `cf_ok` / `cf_pids` 兼容字段；`find_cloudflared_pids(kind=...)` / `kill_cloudflared_processes(kind=...)` 委托隔离实现。
  - **`settings_presets.py` & `server.py`**：`FORBIDDEN_SCENE_KEYS` 增补 `tunnel_mode` / `tunnel_meta`（切换习惯预设绝不改动隧道配置）；`SENSITIVE_DIRS` 增补 `.runtime` 阻断 `.runtime/cf/`。
  - **`start-all.ps1` / `stop-all.ps1` / `status.ps1`**：按 `tunnel_mode`（含旧配置推断）分发启动与状态展示，支持 `cf_token`、`cf_named_local`（兼容读取 `cf_config_path`/`cf_tunnel_id` 与 `config_path`/`tunnel_id`）、`tailscale_funnel`（常规停服不关闭系统级 Funnel）、`cf_quick`（开机不自启以免域名旋转）；`docs/manual/02-tunnel-cloudflare-tailscale.md` 新增置顶内置向导指引。
  - **版本同步**：`delegate_cli.py` `APP_VERSION` 与 `tray_app.py` 标题/副标题同步至 `0.5.4`（`SKILL_VERSION` 保持 `0.4.10`，`BETA_LOOP_SKILL_VERSION` 保持 `0.5.3`）。
  - **实测验证**：
    - 离线回归 **129 项全绿**：`py_compile` 全过；`test_v054_tunnel_ux` **20/20 OK**（含实调 `cloudflared.exe ingress validate` 与 headless Qt 6 三视图校验）、`test_v050_beta_loop` **9/9 OK**、`test_v044_tunnel_watchdog` **6/6 OK**、`test_v051_settings_ux` **43/43 PASS**、`QT_QPA_PLATFORM=offscreen test_v052_qt_gui` **51/51 PASS**。
    - 真机闭环 **5/5 全绿（零配置/进程冲突，测后完整还原）**：① 存量 `cf_token` 公网 `/health` HTTP 200 OK；② 1120×740 原生 Qt 6 三视图截图目检无裁切/重叠/溢出；③ Quick Tunnel HTTP 429 快速失败且不波及存量 Named Tunnel PID；④ Tailscale 探针与 12s 缓存命中（`168.1 ms → 0.006 ms`）；⑤ Tailscale Funnel 临时启用 → 公网 HTTPS `/health` HTTP 200 OK（与存量 CF 隧道共存无冲突）→ 自动 `disable_tailscale_funnel(443)` 完整还原。

---

## [v0.5.3] - 2026-12-25

### 闭环状态机根治防绕过 + 反草率收敛（告别“两轮草草收口”）+ 桌面与浏览器输入焦点安全加固 (`loop_bus.py`, `delegate_cli.py`, `desktop_remote.py`, `cdp_driver.py`, `tray_app.py`)
- **修复了双脑闭环“挂着不收口 + 补证据不计次绕过上限”两个状态机硬伤（大白话）**：
  - 之前用 `loop step --evidence-file` 省轮回传证据时，补证据计数器会一直卡在 `0/4`（相当于绕过了补证据轮上限）；而且只读排查明明聊完了，状态却永久停在 `waiting_local`，下次查看容易误以为没做完。
  - 现在补证据会自动计入 `evidence_index`（满额即停，不再多发请求烧额度）；纯只读排查在没有验收命令、无 P0 且网页端合法给出 `converged` 时会自动正式收口为 `converged (consensus_only)`。
- **不再默认“两轮就催收口”，真正跑起多轮核对与复审（大白话）**：
  - 查出此前闭环经常 2 轮结束的两个根源：一是 Skill 示例里硬编码了 `"已回传完整证据，请定案"`，每次都在催网页端赶紧结束；二是状态机门禁太松，哪怕没开 `--auto-accept-on-pass`、网页端上一轮还说 `continue` 没复审过本地改动，只要测试过一次也会直接停机。
  - 现在已移除所有催收口文案，改成要求网页端逐项核对缺口、反证与风险；默认模式下必须等网页端二次复核给出 `converged` 且无 P0 才算收敛（显式开启 `--auto-accept-on-pass` 仍保留测试通过即停的快路径）；同时在回执和 Prompt 里显式标出总 `Web 第 N 轮` / `web_round_count`，不再被开发轮 `0/3` 误导。
- **桌面遥控与浏览器驱动的按键/焦点/安全边界全面加固（大白话）**：
  - 切窗口不再上来就模拟裸 `Alt` 键（减少对中文输入法和菜单栏的干扰），改为优先 `AttachThreadInput`，实在不行才退回严格配对的 `Alt` 按下/抬起，并且加上兜底释放保护——就算中途报错也不容易卡键。
  - 修掉 `PrintWindow` 截图的 GDI 位图句柄泄漏、补齐 `SendInput` 失败告警、锁紧鼠标坐标边界防越界误点隔壁窗口，并给后台 `WindowFromPoint` 补上敏感进程校验。
- **技术细节**：
  - **`loop_bus.py`**：
    - `attach_web_step()` 仅在 `role_mode == "web_readonly"`、`not has_verify`、`norm_v == "converged"`、`not has_p0` 且 `not parse_fallback` 时自动将 `pending` 置为 `round`、推进 `round_index` 并收口为 `converged (consensus_only)`（写入 `finished_at`）；`web_lead`、有 `verify_cmd`、`has_p0=True` 或 `parse_fallback=True` 时严守 `waiting_local` 门禁。
    - `record_local_outcome()` 移除宽松分支 `or (not has_p0 and local_passed)`，改为 `if exit_ok and (auto_acc or (last_verdict == "converged" and not has_p0))`。
    - `build_compact_loop_view()` 新增 `web_round_count`，并将 `next_action` 细分支持 `resolve_blocked` 与 `confirm_p0_and_close`（在 `converged` + `has_p0=True` 拦截场景下直观提示）。
  - **`delegate_cli.py`**：
    - `cmd_loop("step")` 在 `waiting_local` 或存在 `pending` 轮次时先自动调用 `gw.loop_record()` 前置记账（按 `--evidence-file` / `last_web_verdict == "need_evidence"` 判为 `evidence`，否则 `round`），一旦触发终态立即阻断下发；`active` 状态非收口轮且 `round_index >= max_rounds` 时硬拦截（`max_rounds_reached`）；`cmd_delegate` 非 0 失败但带 `task_id` 时补写 `waiting_web` + `task_id` 便于 `harvest` + `loop sync last`。
    - `_build_loop_web_prompt()` 标题显式增加 `Web 第 {web_turn_no} 轮`，非收口轮追加「反草率收口规则」。
    - `_render_beta_loop_skill()` 删除 `"已回传完整证据，请定案"`，新增「自动收口与防绕过」和「反草率收口与批判复核」规范；`APP_VERSION` 与 `BETA_LOOP_SKILL_VERSION` 升至 `0.5.3`（`SKILL_VERSION` 保持 `0.4.10`）。
  - **`desktop_remote.py`**：
    - `_focus_hwnd()` 改为 `SetForegroundWindow` → `AttachThreadInput`（`try...finally` 必解绑）→ `keybd_event(0x12)`（`try...finally` 必发 `KEYEVENTF_KEYUP` 并输出异常日志）三级降级。
    - `_capture_window_printwindow()` 保存 `old_bmp = save_dc.SelectObject(bmp)` 并在 `finally` 中先还原再 `DeleteObject`，消除 GDI 句柄泄漏。
    - `_send_inputs()` 返回实际发送事件数并在 `sent != len(items)` 时向 stderr 输出含 `GetLastError()` 的警告。
    - `_PID_NAME_CACHE` 加 `_PID_NAME_CACHE_LOCK` 与 `time.monotonic()`，`psutil.AccessDenied` 区分标记为 `<access_denied>`；`SELF_PROTECTED_TITLES` 补全 `"wincontrol mcp 原生控制台"`，`_check_window_allowed()` 增加 `pid == os.getpid()` 防护；`_resolve_coordinates()` 对 `image` 与 `norm1000` 均 clamp 至 `[sl, sr-1]` / `[st, sb-1]`；`perform_ui_action(mode="background")` 对 `WindowFromPoint` 返回的 `eff_hwnd` 补调 `_check_window_allowed(eff_hwnd)`。
  - **`cdp_driver.py`**：补齐 `import sys`，`CdpClient.press_key()` 使用 `try...finally` 包裹 `keyDown` → `keyUp`（`keyUp` 异常记录 stderr 警告不掩盖主异常）。
  - **真机实测与验证**：
    - 会话 `df94b9b9-80e9-4db9-83bb-d18b756b409c`（`lp_20261224_190827_677aa0`）实测验证：`step --evidence-file` 自动记入 `rounds[0].kind="evidence"`、`evidence_index=1/4`；第 2 轮收到 `converged` + `has_p0=true`（实锤 Commit Charge `96.0%`、3 个 `explorer.exe /factory` 子进程泄漏 `3.05 GB PM`）时精准拦住未误收口；
    - 离线回归：新增 `test_08_root_cause_fixes_loop_and_input_safety` 与 `test_09_anti_premature_convergence_and_round_visibility`，核心单测 **25/25 OK**（`py_compile` 全过，三端 `wincontrol-loop` Skill 已同步 `0.5.3`）。
  - **备注**：既有 `test_v048_optimizations` 中 `test_03` / `test_13` 仍引用 Qt 6 迁移前已移除的 `tray_app._CFG_CACHE` / `_CF_PROC_CACHE`（与本版改动无关，留待后续清理）。

---

## [v0.5.2] - 2026-12-24

### 双模式闭环升级（新增「省额主力 `web_lead`」）+ 闭环证据断链根治 + 轮数上限放宽 (`loop_bus.py`, `delegate_cli.py`, `server.py`, `settings_presets.py`, `tray_app.py`)
- **修复了之前多轮配合“证据传丢 + 刚写完就停机”两个硬伤（大白话）**：
  - 以前第 1 轮查完记录下的证据，第 2 轮不会自动发给网页端，而且补证据满额时程序不等网页端看完就先停机了。
  - 现在记录下来的摘要、改动文件和报错会自动带到下一轮，补满证据后也会留出最后 1 次收口轮让网页端给出最终结论；续聊日志也不再误显示成 `model=default`（改成更准确的 `session_inherited`）。
- **不用多记新命令，一个 `/wincontrol-loop` 同时支持两种分工（大白话）**：
  - 控制台 **「系统设置 → 自动多轮配合 → 协作分工」** 新增下拉选项（热生效）：
    - **稳妥审查（默认，`web_readonly`）**：网页端只出主意，本地 AI 改代码——适合高风险安全审计、架构对抗审查；
    - **省额主力（新增，`web_lead`）**：让 Gemini 网页端在隔离副本里主导读代码、改代码、自测和返修，本地 AI 只发 1 次命令并验收结果，**真正省掉大量本地 AI 额度**！
  - 不用担心“省额度变差或改歪”：我们加了 4 道硬锁——**必须开独立副本（不碰主目录）**、**自动锁住测试文件不准改作弊**、**完成后由电脑本地独立重跑测试（不信网页口头汇报）**、**一旦改了不该改的文件立刻停机**。
- **轮数上限放宽（两种模式通用）**：
  - 开发轮上限从 `8` 放宽至 **`20`** 轮、补证据轮上限从 `4` 放宽至 **`10`** 轮；预设下拉新增 **`深度打磨（最多 10 轮）`** 和 **`长程攻坚（最多 20 轮）`**。提前测通仍会立刻收工、连续同错仍会自动刹车。
- **技术细节与真实 AB 实测基准**：
  - **公平白名单 3 组实测（`D:\Google\Gemini_Web\ab_loop_bench`，4 个跨模块 Bug，冻结 `tests/test_suite.py`，同一干净 commit）**：
    | 组别 | 验收结果 | 规划轮数 | 非缓存输入 | 缓存读取 | **总输入 Token** | **输出 Token** | 墙钟(s) |
    |---|---|---:|---:|---:|---:|---:|---:|
    | **A（纯本地对照）** | 4/4 (`+12/-10`) | 6 | 37,431 | 127,135 | 164,566 | 3,095 | 26.0 |
    | **B1（模式 1 `web_readonly`）** | 4/4 (`+14/-9`) | 8 | 42,129 | 192,645 | 234,774 | 5,753 | 125.0 |
    | **B2（模式 2 `web_lead`）** | 4/4 (`+13/-9`) | **4 (-33%)** | **32,766 (-12.5%)** | **69,002 (-45.7%)** | **101,768 (-38.2%)** | **2,468 (-20.3%)** | 101.0 |
  - **另实测 T3（1,066 行 `desktop_remote.py` 安全审查）**：模式 1 `web_readonly` 比纯本地多挖出 **6 项深层安全盲区**（`WindowFromPoint` 纯坐标误击、`element_id + hwnd` 错配、`PID` 复用缺创建时间校验、标题自保护漏校 `pid`、`background` 跳过虚拟屏校验、`finally` 内层防异常逃逸），并实测验证了 `halted_needs_human` → `harvest` → `loop sync` 断点续跑。
  - **核心实现**：
    - **`loop_bus.py`**：新增 `pending_final_evidence_turn` 最终收口标志、保存脱敏 `error_tail`（≤600 字符）、放开 `VALID_ROLE_MODES = {"web_readonly", "web_lead"}`、持久化 `worktree_path`/`isolation_branch`/`patch_path`/`allow_write`/`forbid_write`/`last_diff_stat`/`scope_violation`、新增 `set_workspace_artifacts()`、统一常量 `MAX_ROUNDS_LIMIT = 20` / `MAX_EVIDENCE_ROUNDS_LIMIT = 10`；
    - **`delegate_cli.py`**：`_build_loop_web_prompt()` 自动倒序回带上一轮记录并去重（`evidence_text` 上限放宽至 6,000 字符）；`_format_live_model_label()` 续聊空模型显示 `session_inherited`；新增 `_infer_test_forbid_patterns()`、`_run_local_verify_and_diff()`（含 `__pycache__`/`.pyc`/`.pytest_cache` 误报过滤，真实测试文件硬锁定）与减轮参数 `--step` / `--auto-verify` / `--run-verify`；`web_lead` 强制要求 `--verify` 并跨轮复用同一隔离 worktree；`ping.capabilities` 热读 `beta_loop_role_mode` 与上限；`APP_VERSION` 与 `BETA_LOOP_SKILL_VERSION` 同步至 `0.5.2`（`SKILL_VERSION` 保持 `0.4.10`）；
    - **`server.py`**：`/_internal/loop/create` 放行 `role_mode` 与读写围栏，`/update` 新增 `set_artifacts`，`/record` 透传 `scope_violation`；
    - **`settings_presets.py` & `tray_app.py`**：新增 `BETA_LOOP_ROLE_MODES` 与 2 档高轮数预设，Qt 控制台接入「协作分工」下拉与 `(1-20)`/`(0-10)` 输入提示；
    - **技能模板**：更新 `wincontrol-loop` (`0.5.2`) 模板写入单入口双模式、口头临时切换、无 `--verify` 自动退回稳妥审查及适用边界，已同步 Antigravity / Codex（含 `agents/openai.yaml`）/ TRAE CN 3 端。

---

## [v0.5.1] - 2026-12-24

### 纯 Python 原生 Qt 6 引擎重构（根治全程序拖影）+ 系统设置 V2 白话分类与一键预设 + 顶栏防裁切 (`qt_core.py`, `qt_dialogs.py`, `skills_dialog.py`, `tray_app.py`, `settings_presets.py`, `requirements.txt`)
- **彻底告别全程序拖影，坚持纯 Python 原生桌面 GUI（不用 WebView2 / 不用浏览器套壳）（大白话）**：
  - 以前整套控制台跑在老旧的 CustomTkinter / Tk 8.6 上，一个窗口里硬塞了 **724 个 Win32 子窗口**，在 3072×1920 @ 120Hz 高分屏上拖一下窗口、切个页签都要 0.1~0.4 秒，肉眼就是全程序拖影和残影。
  - 这次直接把桌面前端换成 **纯 Python + C++/Qt 6 原生引擎（`PySide6-Essentials`）**，**不含任何 WebView2 / QtWebEngine / Chromium**，也不动任何后台服务和启动脚本（双击/开机自启照旧）。现在整窗是真正的双缓冲原生绘制，缩放提速 **11–13 倍**、切页秒开、文字清晰不重叠；右下角托盘也换成 Qt 原生托盘，告别双线程掉托盘的老坑。
- **「系统设置」彻底重做成普通人 3 秒看懂的样子（大白话）**：
  - 不再把将近 30 个选项堆在一条超长滚动墙上，拆成 **左侧 6 大分类按钮 + 右侧零滚动分页**（`连接与密码` / `文件夹与安全` / `让 Gemini 帮忙` / `画图与看图` / `自动多轮配合` / `辅助工具`）；
  - 顶部新增 **「一键选个使用习惯」**（日常省心 / 更谨慎更安全 / 适合画图 / 适合大项目），绝不会动你的域名、口令、密钥和文件夹白名单；各模块也配齐预设下拉，选 **「自己填」** 才展开具体秒数/顺序输入框，选离线看图自动收起用不到的 API 栏；
  - 补齐之前藏在配置文件里的 4 个设置项（`ripgrep` 路径、普通/复杂任务卡住超时、脱敏例外文件夹、默认帮忙方式），并把「账号与接入」页里重复的下拉框瘦身成一行状态 + **「去修改 →」** 一键直达；
  - 顺手修好顶部状态栏 `MCP (8767): ● 在线` 被右侧隧道状态压住一半字的老问题。
- **技术细节（实测性能对比、模块化与回归覆盖）**：
  - **实测基准（同机 `3072×1920 @ 120Hz`，`dpi=192` / 200% 缩放）**：
    - Win32 子窗口数：`724`（`TkChild: 551, Static: 173`） → **`0`**（Qt 6 单 HWND 原生双缓冲绘制）；
    - 窗口缩放重绘（`resize`）：`405.8 ~ 421.7 ms` → **`32.7 ~ 37.4 ms`**（~11–13x 提速）；
    - 切换设置分类（含 `repaint`）：`121.8 ~ 290.1 ms` → **`23.4 ~ 51.6 ms`**（~5–6x 提速）；
    - 冷切「账号与接入」：`3249.2 ms` → **`4.0 ms`**（`processEvents` 后 **`23.3 ms`**）。
  - **模块化拆分（消除 `tray_app.py` 4,902 行巨石文件）**：
    - **`qt_core.py`（新增）**：暗黑 QSS 主题、Win32 深色标题栏（`DWMWA_USE_IMMERSIVE_DARK_MODE`）、线程安全信号桥 `UiDispatcher`（根除此前后台线程直调 `root.after` 引发的 `RuntimeError`）、配置缓存/运行态探测/`cloudflared` 缓存/轮转日志与动态状态徽点托盘图标生成器；
    - **`qt_dialogs.py`（新增）**：6 个原生 `QDialog`（30s 倒计时置顶安全审批、文件快照/Diff/一键恢复、账号新增编辑、专属 MCP URL 生成复制、客户端归入绑定、Cursor/通用单项目工具选择）；
    - **`skills_dialog.py`（重写）**：Gemini Web Skills 管理器原生 Qt 6 等价重做（同步、查看/导出/存预设/克隆/删除、官方推荐库、预设库批量/跨号安装、手动新建、导入/移除用户预设）；
    - **`settings_presets.py`（新增）**：纯 Python 零 GUI 依赖的 6 分类定义、白话文案、场景预设与 `FORBIDDEN_SCENE_KEYS` 安全红线（严禁触碰域名/凭据/白名单目录/本机路径）、7 组模块预设与双向反向匹配函数；
    - **`tray_app.py`（重写）**：4 页 `QStackedWidget` + 顶部原生 `QHBoxLayout` 弹性留白防裁切 + 集成原生 `QSystemTrayIcon`（同主线程，完整保留全部右键菜单）；`delegate_cli.py` `APP_VERSION` 同步至 `0.5.1`（`SKILL_VERSION` 保持 `0.4.10`、`BETA_LOOP_SKILL_VERSION` 保持 `0.5.0`，既有五端技能无需重装）；
    - **`requirements.txt`**：新增 `PySide6-Essentials>=6.7.0`（暂保留 `customtkinter`/`pystray` 以便必要时回滚）。
  - **验证结果**：
    - 新增 `test_v052_qt_gui.py`（**51/51**，含 AST 校验 4 个 GUI 模块零 `QtWebEngine`/`webview`/`customtkinter`/`pystray` 导入、跨线程信号、4 大页 + 6 分类切换、预设安全红线与 4 个补全字段读写往返、弹窗实例化）；
    - 更新 `test_v051_settings_ux.py`（**41/41**）、`test_v036_smooth_tabs.py`（**6/6**）、`test_v038_ui_fixes.py`（**15/15**）；
    - `test_v034_modes_thinking.py`（**23/23**，含 AST 未定义变量防线）、`unittest` 关联套件（**21/21**）全部通过；
    - 无窗口热重启后 `127.0.0.1:8767/health = 200`，`server.py` 与 `cloudflared.exe` 零中断，无 `tray_ui_errors.log`。
  - *注：本次为纯客户端桌面 UI 层重构，所有后端模块（`server.py`/`delegate_cli.py`/`cdp_driver.py`/`loop_bus.py`/`task_bus.py`/`ui_state.py` 等）与启动脚本均未改变行为；新安装环境执行 `pip install -r requirements.txt` 即可自动装入 `PySide6-Essentials`。*

---

## [v0.5.0] - 2026-12-24

### [Beta] 双脑闭环协作模式：本地 Agent 与 Gemini Web 多轮协作、可存续续跑与只读保护 (`loop_bus.py`, `task_bus.py`, `server.py`, `delegate_cli.py`, `ui_state.py`, `tray_app.py`, `config.example.json`)
- **现在可以让本地 AI 和 Gemini 网页端像“师徒配合”一样多轮闭环干活，达标就提前交卷（大白话）**：
  - 以前每次委派都是“问一次答一次”，遇到复杂 Bug 或需要反复推敲验证的任务得靠你手动来回传话。这次新增了一个 **默认关闭的 `[Beta]` 实验开关**：打开后，本地 AI（如 Antigravity / Codex / Claude / TRAE / WorkBuddy）可以把同一个问题交给 Gemini 网页端反复分析、自己在本地改代码并真跑测试，**测试通过且没剩严重问题时哪怕只跑了 1~2 轮也会自动提前结束**；如果连续两轮报同一个错或者来回绕圈，系统会自动刹车停机并告诉你已排除了哪些方向，避免白烧额度。
  - **不怕中途断掉或上下文太长**：每一步进度都会自动写进本地档案，哪怕聊天窗口压缩了（`/compact`）、换了个新窗口、或者网络超时网页其实已经答完，都可以直接从断点接着跑，不从头再来。
  - **不改你原本的使用习惯，也不用刷新 Gemini 网页端**：原本的 `/wincontrol`、`/wincontrol-resume`、出图模式和 Gemini Developer Mode 工具列表**一个字都没动**；关掉开关立刻秒停（无需重启客户端）。
- **技术细节（架构选型、状态机与安全门卫）**：
  - **Host-Driven Ping-Pong 架构**：鉴于现有本地宿主（Antigravity `ConversationService` 等）与 Tunnel MCP 均为 Request-Response，闭环由本地宿主通过 `wincontrol loop` 编排；第 1 轮走 `delegate`，第 2 轮起强制走 `resume` 锁定同一 `account_id` 与 `conversation_url`（若会话 ID 不匹配立即置为 `halted_session_lost`，绝不静默新开对话）。
  - **`loop_bus.py`（新增）**：纯标准库 + `fs_atomic` + `redaction` 持久化状态机（`.runtime/loops.json`，上限保留 50 条终态档案），内置：
    - 硬上限控制：默认 `max_rounds = 3`（可配 `1~8`）+ `max_evidence_rounds = 2`（可配 `0~4`），总交互封顶 `max_rounds + max_evidence_rounds`；`need_evidence` 补证据轮不消耗开发轮；
    - 客观退出门禁（Exit Gate）：配置 `verify_cmd` 且 `require_verify_exit_0=true` 时，必须本地实测 `verify_exit_code == 0` 才能标记 `converged`（`verification_mode="verified_exit_0"`），杜绝 AI 口头虚报完成；无 `verify_cmd` 时须双方共识收敛并标注 `"consensus_only"`；
    - 双因子防停滞熔断：规范化错误签名（剥离时间戳 / UUID / 十六进制地址 / PID / 行号）连续 2 轮相同且失败数未下降，或 `k-2` 轮错误签名与改动指纹重复，强制 `halted_stagnant`；
    - `parse_web_loop_envelope()`：解析末尾 ```` ```wincontrol-loop ```` JSON 块，缺失或损坏时安全回退 `continue`（绝不误判收敛）；
    - `build_compact_loop_view()`：严格裁剪单次返回 `<= 4 KB`，保护宿主上下文。
  - **`task_bus.py` & `server.py`（修复 `web_readonly` 写围栏盲区，零新增 Web MCP 工具）**：
    - `task_bus.py` 为 `create_task` 增加可选 `loop_id`、`loop_readonly`，并新增 `get_active_readonly_loop_roots()`；
    - `server.py` 新增热读开关 `_is_beta_loop_enabled()`（默认 `False`，未开启时 `/_internal/loop/create` 与 `resume` 返回 `403 beta_loop_disabled`）、8 个仅本机回环 Bearer 鉴权的 `/_internal/loop/*` 接口（`list`/`get`/`create`/`update`/`sync`/`record`/`resume`/`stop`），以及仅作用于活跃 `loop_readonly` 回合 `cwd` 的 `_check_readonly_loop_guard()`——补齐原先 `_check_task_write_fences` 仅拦 `win_edit`/`win_write` 的盲区，同步拦截 `win_fs`、`win_git` 写操作、`win_run_python` 与 `win_exec`（放行全部只读工具，不影响其他目录，回合结束自动解封）。
  - **`delegate_cli.py`（统一 CLI 与独立 Beta 技能）**：
    - 新增 `wincontrol loop {start,step,sync,record,status,resume,stop}`（支持 `harvest -> sync` 零额度补录与 `halted_needs_human -> resume` 续跑）；
    - `ping --format json` 的 `capabilities` 新增 `beta_loop_enabled`、`beta_loop_max_rounds`、`beta_loop_role_mode: "web_readonly"`、`beta_loop_command: "wincontrol loop"`；
    - 新增独立 `wincontrol-loop` 技能模板与 `loop_trigger_syntax_for_agent()`（Codex `$wincontrol-loop`，其余四端 `/wincontrol-loop`）；`install-rule` / `uninstall-rule` 新增 `--beta-loop` 仅操作 `wincontrol-loop/` 目录，保持既有 `SKILL_VERSION = "0.4.10"` 不变。
  - **`tray_app.py` / `ui_state.py` / `config.example.json`**：
    - `config.example.json` 增加默认关闭的 `delegate.beta_loop_*` 配置项；
    - 控制台「系统设置 → 省额委派」新增 `[Beta] 双脑闭环协作模式（热生效 · 默认关）` 卡片（总开关、轮数、补证据轮数、测试通过门禁、一键「安装/更新 Beta 技能」与「卸载 Beta 技能」）；
    - 实时活动流支持 `[Beta 闭环 · R2/3]` 徽章与条件显示的「中止闭环」按钮。
- **验证与说明**：
  - 新增 `test_v050_beta_loop.py`（5 组测试：提前收敛/Exit Gate、双因子与 `k-2` 熔断、会话锁与异常 JSON 回退、`403` 硬开关与 6 类写工具 `web_readonly` 拦截、五端触发语法隔离与 UI 徽章，并做好 `_PROFILE_CACHE` 还原防止跨测试污染）；
  - 全量 **`22 / 22` 离线回归测试套件全部通过**（`py_compile` 全过）；组合连跑 `test_v050_beta_loop` + `test_v0410_refactor_p2` 实测 `10/10 OK`。
  - *注：本次 `SKILL_VERSION` 保持 `0.4.10`，原有全局 `wincontrol` / `wincontrol-resume` 无需重装；Beta 技能需用户在开启 Beta 开关后按需点击安装。发布时本机 Chrome CDP `:9223` 离线，真机端到端 3 轮闭环演练待浏览器登录后补验；另有顶栏 `MCP (8767)` 与 `隧道` 间距微调留待下版小修。*

---

## [v0.4.10] - 2026-12-24

### 巨型函数模块拆分、静默异常收敛与 Web Skills 智能轮询试点 (`server.py`, `tray_app.py`, `delegate_cli.py`, `cdp_driver.py`, `gemini_skills.py`, `bundle_fallback.py`, `task_bus.py`, `desktop_remote.py`, `media_store.py`)
- **把 4 个动辄六七百行的“大杂烩”函数拆清楚，顺手堵住一个切换备用账号的暗坑（大白话）**：
  - 以前网关入口、托盘渲染、委派执行和浏览器交互这 4 处核心逻辑都挤在一个几百行的大函数里，改一个小地方容易牵一发动全身；而且委派任务限流切换备用账号时，内部回调有可能还惦记着旧账号的参数。这次按职责拆成了清爽的小模块，并把跨账号切换的状态收进统一“随身记事本”，既好维护，又保证切换备用账号时百分百用新账号干活。对外操作习惯、接口和界面完全不变。
- **技术细节（Top 4 函数拆分）**：
  - `server.py:app`（`609` → **`24` 行**）：拆出 `_INTERNAL_PATHS`、`_read_json_body`、`_handle_transfer_request`、`_handle_internal_clients_or_cp`、`_handle_internal_delegate_ensure_chrome`、`_handle_internal_delegate`、`_build_clients_etag_response`、`_handle_internal_request`、`_authenticate_public_request`、`_handle_mcp_tracked_request`；保持 `server.app` ASGI 入口与鉴权行为不变。
  - `tray_app.py:_render_unified_views`（`393` → **`35` 行**）：按 UI 区块拆出 `_update_human_banner`、`_update_status_pills`、`_render_activity_stream`、`_render_accounts_section`、`_render_unclaimed_banner`、`_render_local_agents_section`、`_render_project_hosts_section`，完整保留 `_cfg_if_changed` 与签名防重绘机制。
  - `delegate_cli.py:_execute_worker_task`（`688` → **`222` 行**）：引入可变状态 dataclass `_WorkerRuntime`（修复跨账号 failover 闭包可能读取陈旧 `acc`/`port`/`mention_app` 的结构性隐患），拆出 `_prepare_worker_worktree`、`_build_worker_prompt_and_attaches`、`_make_worker_callbacks`、`_maybe_failover_worker_account`、`_handle_rate_limited_turn`、`_finalize_image_gen_turn`、`_finalize_non_image_turn`。
  - `cdp_driver.py:run_gemini_web_turn`（`778` → **`489` 行**）：新增 `_make_turn_result` 收敛重复返回字典，并拆出 `_wait_for_editor_ready`、`_verify_resume_guards`、`_configure_turn_mode_and_image_tool`、`_wait_external_web_enrichment`、`_try_complete_media_turn`；保持函数签名与全部 Watchdog 语义不变。
- **不再“闷声吃报错”：关键失败现在都有明确日志和提示（大白话）**：
  - 以前有些关键步骤（比如弹窗审批读写、写文件失败自动回滚、保存配置或工作区快照失败）出错后会悄悄吞掉，出问题只能靠猜。现在清理了 **33 处**这种有排查价值的静默吞错点，出错会往现有轮转日志或 stderr 打一条清楚的告警；同时如果打包模式中途写盘回滚失败，会明确告诉你哪份备份没恢复成功，不再误报“已回滚”。其余合理的收尾清理逻辑保持安静不刷屏。
- **技术细节（`except ...: pass` 分类收敛）**：
  - 根级非测试 `*.py` 的 `except ...: pass` 总数由 **`134` → `101`**（-33）。
  - `server.py`（13 处）：`_request_desktop_approval`、`win_edit` 回滚、`win_fs`/`win_git` 快照创建、租约清理等补 `logger.warning` / `logger.debug`。
  - `tray_app.py`：新增 `_log_warn(tag, exc)` 复用轮转中的 `.logs/tray.log`（不新增日志文件），收敛审批决策、`writes_paused` 回退与 `delegate` 快照刷新异常；健康探针收窄为 `(OSError, ValueError)`。
  - `bundle_fallback.py`：回滚 `restore_checkpoint` 失败时显式返回 `rolled_back: False` 与失败检查点 ID/原因。
  - `task_bus.py`、`delegate_cli.py`、`cdp_driver.py`、`media_store.py`、`desktop_remote.py`：关键异常补单行 `stderr` 告警或窄化异常元组。
- **Web Skills 自动化告别“傻等”，顺手修了个重载后点偏按钮的小毛病（大白话 + 技术细节）**：
  - `gemini_skills.py`：新增统一 `_poll_until(predicate, timeout, interval, max_interval, sleep_fn, ignore_exceptions)`（指数退避），迁移 9 处确定性 DOM/下载轮询（重载卸载哨兵、上传 file input、Save 按钮启用、手动编辑器加载/保存、详情页就绪、`.zip` 下载完成且无 `.crdownload`、上传完成状态与删除卡片消失）；保留云端 blob 传播与后端同步等待窗口。
  - 顺手修复 `manual_fallback` 在 `_reload_and_wait_skills_list()` 重载页面后复用旧 `c_pt` 坐标的问题，改为重载后重新查询 `Create` 按钮坐标；`meta.json` 解析异常补 `stderr` 警告。
  - *注：发布时本机 Chrome CDP `:9223` 未在线，真机 Web Skills 全链路（刷新/导出/新建/删除）待浏览器启动登录后补验。*
- **版本与验证**：
  - 升级 `APP_VERSION`、`SKILL_VERSION` 与托盘控制台标题/副标题至 `0.4.10`，同步刷新全局 Skills（`antigravity` / `codex` / `trae`）。
  - 新增 `test_v0410_refactor_p2.py`（5 项测试：Top 4 函数行数上限守卫、`server.app` 鉴权契约、`delegate_cli` 跨账号 failover 回调实测、Tier 1 异常可见性与 `_poll_until` 语义）；**`21 / 21` 离线回归测试套件全部通过**（`py_compile` 全过）。

---

## [v0.4.9] - 2026-12-24

### 稳定性根治、任务库瘦身、日志全面轮转与公共原子写去重 (`fs_atomic.py`, `task_bus.py`, `ui_state.py`, `server.py`, `tray_app.py`, `delegate_cli.py`, `gemini_skills.py`, `checkpoints.py`, `media_store.py`, `cdp_driver.py`, `log_compactor.py`, `local_mcp_bridge.py`)
- **任务记录瘦身 67.7%，后台心跳不再频繁猛写硬盘（大白话）**：
  - 以前每次委派任务结束后，长长一整段提示词（`prompt`）都会永远留在 `tasks.json` 里，44 条历史记录就撑到了 453 KB（提示词占了 70%），而且任务运行中每来一次心跳都要整份重新写盘。现在任务一旦结束，只留一段 140 字的摘要预览用于活动流展示，同时把心跳落盘改成“内存实时更新、硬盘每 25 秒才存一次”，既省硬盘又不会丢活动流标题。
- **技术细节（任务总线与 UI 兼容）**：
  - `task_bus.py`：新增 `_compact_terminal_task()`，在任务进入 `TERMINAL_STATES`（`update_task` / `report_task_done` / `reap_orphaned_tasks`）及启动 `_load()` 加载存量终态任务时，先保留 `prompt_preview`（`<=140` 字符 + `...`）再剥离完整 `prompt`；实测 `.runtime/tasks.json` 由 `464,053 B`（453.2 KB）降至 **`149,834 B`（146.3 KB，降幅 67.7%，44/44 保留 `prompt_preview`）**。
  - `task_bus.py`：`heartbeat()` 新增 `heartbeat_persist_interval_sec = 25.0` 节流，内存中 `heartbeat_at` / `updated_at` 每次仍实时更新，状态切换/终态仍立即落盘。
  - `ui_state.py`：`build_unified_activity_feed()` 标题读取改为 `t.get("prompt") or t.get("prompt_preview")`，杜绝终态任务剥离 `prompt` 后活动流卡片变空。
- **日志各写各的、自动滚动，不再无限变大或互相锁文件（大白话）**：
  - 以前托盘里的隧道自愈提示会直接往后端服务的 `server.log` 里追加写入，Windows 下容易撞上文件锁导致轮转失败；`audit.log` 和 `tray.log` 运行起来也会越攒越大，过期日志只在重启时清理一次。现在自愈日志独立分家到 `watchdog.log`（日志面板新增「自愈日志」按钮），三类日志全部支持运行期自动滚动覆盖，并加了每小时一次的自动大扫除。
- **技术细节（日志轮转与并发锁）**：
  - `tray_app.py`：`_append_tunnel_heal_log()` 改写独立 `.logs/watchdog.log`（`1 MB` 单备份轮转 + `_WATCHDOG_LOG_LOCK`），并在 `_build_logs_tab()` / `_refresh_logs()` 新增 `"watchdog"` 视图；`tray.log` 改用线程安全 `_RotatingTextStream`（`2 MB` 单备份轮转）。
  - `server.py`：`_audit()` 改用惰性 `RotatingFileHandler`（`5 MB` 单备份轮转，消除每次 `open/close`）；`_prune_old_logs()` 移除对 `audit.log` 的手工 `replace` 并通过守护线程 `_start_periodic_log_pruner()` 每 `3600s` 运行一次。
  - `server.py` / `tray_app.py`：补齐 `_PROFILE_CACHE_LOCK`（保护 `_PROFILE_CACHE` 全部 33 处读写与租约清零）和 `_CF_CACHE_LOCK` + `_CF_CACHE_GEN` 代次号（系统扫描在锁外进行，写回前校验代次，杜绝过期扫描结果覆盖失效缓存）。
- **统一原子写工具箱、审批弹窗更可靠、清理废弃高风险文件（大白话 + 技术细节）**：
  - `fs_atomic.py`（新增）：纯标准库集中封装 `atomic_write_bytes` / `atomic_write_text`（支持 LF 换行规范化）/ `atomic_write_json`（`pid+tid` 临时文件 + `PermissionError` / WinError 32 退避重试 + `finally` 清理）及带动态 `path_getter` 和 `deepcopy` 隔离的 `CachedJsonFile`。
  - 收口去重：`server.py`、`tray_app.py`、`delegate_cli.py`、`task_bus.py`、`checkpoints.py`、`media_store.py`、`gemini_skills.py`、`cdp_driver.py`（图片落盘顺手补齐 `tid` 与重试）统一复用 `fs_atomic`，消除 **7 处重复原子写** 与 **3 处 `config.json` 重复热缓存**；`server.py` 与 `tray_app.py` 对 `apr_*.json` 的裸 `write_text` 改为原子写 + 重试；`gemini_skills.py` 补齐缺失的 `PermissionError` 重试。
  - 安全与卫生清理：删除已废弃且存在明文 Token 返回隐患的 `admin_server.py`（516 行，历史代码保留在 Git），同步更新 `docs/architecture.md` 并重建 `docs/manual.html` / `docs/wiki.html`；将零代码引用的 `generate_icons.py` 移入 `scripts/generate_icons.py`；清理 5 处未用导入（`admin_server.py:os`、`cdp_driver.py:hashlib`、`local_mcp_bridge.py:Any`、`task_bus.py:fnmatch`、`tray_app.py:task_bus`）；预编译 `cdp_driver.py`、`gemini_skills.py`、`log_compactor.py`、`server.py` 循环内静态正则。
- **版本与验证**：
  - 升级 `APP_VERSION`、`SKILL_VERSION` 与托盘控制台标题/副标题至 `0.4.9`；新增 `test_v049_reliability.py`（9 项测试），同步更新 `test_v048_optimizations.py` 使用 `_CFG_CACHE.invalidate()`；**20 / 20 回归测试套件全部通过**（`py_compile` 全过）。
  - *注：阶段 C（P2）巨型函数拆分、`except ...: pass` 分类治理与 `gemini_skills.py` 33 处 `time.sleep` 真机 CDP 条件轮询试点按计划暂缓，留待后续分 PR 推进。*

---

## [v0.4.8] - 2026-12-23

### 全面性能调优、原子写与并发加固、架构去重及路由补漏 (`server.py`, `tray_app.py`, `delegate_cli.py`, `cdp_driver.py`, `task_bus.py`, `redaction.py`, `checkpoints.py`, `gemini_skills.py`, `media_store.py`)
- **更快、更省 CPU 与内存（大白话）**：
  - 以前长对话收发大模型数据和图的时候，WebSocket 逐字节加密算得慢、后台事件列表只进不出；配置/技能/检查点索引每次查询都要反复读盘；托盘还每隔几秒扫一遍全系统进程。这次全部加上了智能缓存、队列上限和高速运算，日常使用更流畅、内存和磁盘读写明显下降。
- **技术细节（性能）**：
  - `cdp_driver.py`：将 RFC 6455 逐字节生成器 XOR 掩码替换为基于大整数的 `_xor_ws_mask()`（实测 `512KB: 3.02ms`、`4096KB: 16.85ms`）；为 `CdpClient.events` 增设 `_MAX_CDP_EVENTS = 2000` 有界裁剪，防止长会话内存持续增长。
  - `server.py` / `tray_app.py` / `delegate_cli.py` / `checkpoints.py` / `gemini_skills.py`：统一为热缓存引入 `(st_mtime_ns, st_size)` 双签名键（规避 Windows 粗粒度文件系统时钟 `~15.6ms` 同 tick 覆写不失效问题），并以 `copy.deepcopy` / 内层 dict 副本彻底隔离外部修改；`/clients` 快照计数改用 `CHECKPOINT_STORE.count_checkpoints()`，跳过冗余列表构造。
  - `task_bus.py`：改为在任务创建与 `report_task_done()` 入口一次性脱敏（覆盖 `files_changed`、`commands_run`、`images`），移除每次心跳保存时的 `O(N)` 全表正则重扫。
  - `tray_app.py`：为 `cloudflared.exe` 增加 5s 负缓存（并在杀进程、手动重连和看门狗自愈完成后通过 `_invalidate_cloudflared_cache()` 立即失效）；`explorer.exe` 巡检改为先校验缓存 PID 存活，异常时才回退全表扫描。
- **更稳、不怕并发写坏配置或留下垃圾文件（大白话）**：
  - 以前托盘、服务和 CLI 偶尔同时写 `config.json` 或报告文件时，个别地方直接覆盖原文件，可能碰上文件锁或半截写入，还会把内存缓存和磁盘状态搞不一致；任务不存在时也可能提前写出孤儿报告文件。这次把所有主链路写盘都收口成了“先写独立临时文件 → 带重试原子替换 → 自动清理”。
- **技术细节（并发安全与原子写）**：
  - `server.py`：新增 `_update_config_atomic()` 并收口 `_set_delegate_enabled()` 与 `_save_client_alias()` 等全部 `CONFIG_PATH` 写入口；移除死键 `_PROFILE_CACHE["mtime"]` 写入与 `_request_desktop_approval()` 中的冗余失效代码；`_set_writes_paused()` 仅在原子落盘成功后更新内存缓存；`_load_client_aliases()` 升级为带锁 `(CONFIG_PATH, st_mtime_ns, st_size)` 缓存。
  - `tray_app.py` / `delegate_cli.py` / `media_store.py` / `gemini_skills.py` / `task_bus.py`：统一引入 `_CFG_WRITE_LOCK` / `_CFG_CACHE_LOCK` 串行化读写，临时文件名包含 `os.getpid()` + `threading.get_ident()`，配合 `PermissionError` 退避重试与 `finally` 清理。
  - `task_bus.py`：抽取 `_atomic_write_text()`，在 `report_task_done()` 中改为先加锁校验 `task_id in self._tasks` 再原子写入报告文件，杜绝生成孤儿 `.md`。
- **架构去重与隐藏 Bug 修复（大白话 + 技术细节）**：
  - `redaction.py`：抽取 `is_safe_temp_delegate_root()` 与 `is_safe_output_dir()` 作为唯一真源，消除 `server.py` 与 `delegate_cli.py` 中近 150 行重复的安全目录校验逻辑。
  - `server.py`：补齐 `/_internal/delegate/media_guard` 鉴权路由白名单（保持本机直连 Bearer 鉴权 + 反代 `403` 拒绝）；清理 `app()` 内重复不可达的 `await resp(...)` 分支。
  - `cdp_driver.py`：`_probe_shadow_tab_for_images()` 访问 `127.0.0.1` CDP 接口改用 `_NO_PROXY_OPENER`，避免系统代理干扰本地影子标签页收图。
  - `delegate_cli.py`：精简 Codex `agents/openai.yaml` 的 `short_description`，同步升级 `APP_VERSION` 与 `SKILL_VERSION` 至 `0.4.8`。
- **新增回归测试与验证**：
  - 新增 `test_v048_optimizations.py`（15 项测试），覆盖媒体守卫路由鉴权、配置缓存隔离与原子更新、`_set_delegate_enabled` / `_save_client_alias`、并发写与负缓存失效、孤儿报告防护等边界；全量 `19/19` 测试套件通过。

---

## [v0.4.7] - 2026-12-23

### 修复 `wincontrol-resume` 续聊技能 `{cli_str}` 占位符未替换 Bug（跨五端同步生效） (`delegate_cli.py`, `tray_app.py`)
- **修复了什么（大白话）**：
  - 之前版本在安装「原会话续聊 / 零额度拾取」技能（`wincontrol-resume/SKILL.md`）时，底部那条“严禁直读 `config.json`，改用 `wincontrol.bat config list` 查看配置”的指引命令少写了一个 Python 格式化前缀，导致写进 Antigravity / Codex / TRAE / Claude / WorkBuddy 的技能文件里原样印出了 `{cli_str}` 占位符，而不是实际的 `wincontrol.bat` 路径。AI 在续聊场景下如果想查只读配置，照着抄命令会直接报错找不到 `{cli_str}`。
- **技术细节**：
  - 修复 `delegate_cli.py` 中 `_render_resume_skill()` 第 2622 行字符串漏写 `f` 前缀的问题，确保 `cli_str`（真实 `wincontrol.bat` 绝对路径）正确插值渲染；
  - 同步将 `APP_VERSION` 与 `SKILL_VERSION` 升级至 `0.4.7`，让已接入的各 AI 宿主在控制台自动识别并提示一键刷新受管 `SKILL.md`；
  - 在 `test_v046_models_and_failover.py` 新增覆盖全五端（`antigravity` / `codex` / `claude` / `trae` / `workbuddy`）的 `test_render_resume_skill_has_no_uninterpolated_cli_str` 回归测试，防止模板占位符未展开问题复发。

---

## [v0.4.6] - 2026-12-22

### Helium/Carbon 全链路模型适配 + 防降智诊断 + 受控多账号单次 Failover (`cdp_driver.py`, `delegate_cli.py`, `tray_app.py`)
- **补齐最新 `Helium` / `Carbon` 模型全链路支持**：
  - 扩展 `cdp_driver.py` 的 `_MODEL_ALIAS_TOKENS` 与 `_match_model_candidate()` 防 Thinking-level 误过滤白名单，新增 `Helium`（`4 Helium`）与 `Carbon`（`4 Carbon`）精准匹配；
  - 解除 `delegate_cli.py` 自愈升级路径对 `["Neon", "Hydrogen"]` 的硬编码，新增 `_strong_model_candidates()` 自动继承用户配置的强模型优先顺序；
  - 新装/空配置默认模型回退顺序更新为 `Neon, Helium, Carbon, Hydrogen, Auto`（**绝不覆盖用户现有 `config.json` 自定义顺序**）。
- **防降智只读诊断 & 防记忆串味提示（不破坏 `/wincontrol-resume`）**：
  - 针对 Google 近期“关闭 Gemini History 会强制降智回 Auto”的策略变动，新增 `detect_model_downgrade_to_auto()`：当请求显式强模型（如 `Helium`/`Neon`/`Carbon`）却实际落回 `Auto` 时，自动向 CLI 与任务元数据透传非阻断诊断提示，提醒核查账号 Gemini Activity 历史记录开关；
  - 在控制台「账号与接入」卡片新增精简防降智与关闭跨对话记忆（Personal Intelligence）提示；刻意保留网页会话不做自动删除，确保 `/wincontrol-resume` 续聊与连续参考图改图 100% 稳定。
- **受控多账号单次 Failover（严守“零副作用”防双扣门禁）**：
  - 新增 `can_failover_after_rate_limit()` 与 `select_failover_account()`：仅在自动选号（`account=auto`）、非续聊、当前账号中途命中 `rate_limited` **且确认零副作用（零网关工具调用、无已出图文件、未外部结案）** 时，自动最多切换 1 次健康备选账号接力完成任务；已提交写盘或已出图任务严格禁止 Failover，彻底杜绝双倍扣额或重复写入。
- 本次仅升级桌面引擎版本至 `v0.4.6`（`SKILL_VERSION` 保持 `0.4.3`），各端已安装的全局 Skill 无需重装。

---

## [v0.4.5] - 2026-12-22

### 根治「未认领公网连接」反复弹出 + 一键「重连隧道」按钮 + 顶部状态栏提示修复 (`server.py`, `tray_app.py`, `delegate_cli.py`)
- **点「归入账号」不再反复弹出（大白话 + 技术细节）**：
  - **为什么以前点很多次还会再弹**：当 Gemini Web 绑定的是默认入口 URL（不带 `/mcp/<账号>` 后缀）时，每次新开会话或 Google 出口 IP 池轮换，`server.py` 都会生成新的临时 `client_id`（`sess:xxxx` / `net:x.x.x.*`）。旧版点「归入」只把当次那几个临时 ID 写进 `config.json` 的 `client_aliases`，没把默认入口桶 `default:gemini` 本身记住，所以一换会话或 IP 就又被打回“未认领”。
  - **彻底根治**：
    - `tray_app.py` 的 `_claim_unclaimed_client()` 在提交归入时自动附带 `default:*` 桶级键（如 `default:gemini`）一并持久化；
    - `server.py` 的 `_effective_account_for()` 在精确 `client_id` 未命中时，自动回退匹配 `aliases.get(default_group_key)`（严格限定非本机连接，避免误套 `localhost`）；
    - `_save_client_alias()` 写入 `default:*` 桶映射时，同步将内存中同桶未认领连接即时归入目标账号，后续无论如何换会话、换出口 IP 或重启服务都不再反复弹窗。
- **顶部状态栏新增独立「重连隧道」快捷按钮**：
  - 紧邻状态栏 `隧道: ● 已连接 (PID ...)` 右侧新增 **`重连隧道`** 按钮；正常时低调深灰显示，隧道断连或假死降级时自动高亮为橙色提醒；
  - 点击触发 `_reconnect_tunnel_manual()`：防重入保护下仅结束本仓库的 `cloudflared.exe`、调用 `TunnelWatchdog.reset_backoff()` 清零退避冷却并重新拉起隧道，**全程不影响本地 `8767` 服务**。
- **修复顶部副标题永久卡黄 & 暴露英文脚本日志的 UI Bug**：
  - 修复 v0.4.4 隧道看门狗触发自愈后将 `lbl_sub` 改为告警黄 `#fbbf24` 却未还原、导致后续点「启动全部」把 `start-all.ps1` 原始英文行 `[OK] cloudflared tunnel already running` 顶着黄色一直挂在顶部的问题；
  - 统一 `_set_subtitle_flash(msg, color, auto_restore_sec=6.0)`：每次提示均显式设置文字颜色并在 **6 秒后自动回退**为默认灰蓝 `#94a3b8` 与默认副标题；`_bg_action()` 与 `_heal_tunnel()` 全部转为中文友好提示。
- 本次仅升级桌面引擎版本至 `v0.4.5`（`SKILL_VERSION` 保持 `0.4.3`），各端已安装的全局 Skill 无需重装。

---

## [v0.4.4] - 2026-12-21

### 专治「隧道进程活着、外面却报 530」的假死自愈 (`tunnel_watchdog.py`, `tray_app.py`)
- **为什么会有这个问题（大白话）**：以前电脑开着代理软件（TUN / Fake-IP 模式）启动隧道时，`cloudflared.exe` 会把 Cloudflare 边缘节点记成代理分配的虚拟 IP（`198.18.0.0/15`）。等你关掉代理或切换网络后，这两个旧 IP 已经失效，但 `cloudflared` 进程自己并不会退出，而是一直死磕旧 IP 反复握手失败，导致外部 Gemini Web 请求持续报 `530`。旧版托盘只看“进程在不在”，所以界面还亮绿灯「已连接」，不会自动救它。
- **双保险识别假死（技术细节）**：新增纯 Python 状态机模块 `tunnel_watchdog.py`，不靠单一信号盲猜，而是双信号交叉验证：
  - **信号 A（日志特征扫描）**：低开销只读 `.logs/cloudflared.log` 尾部 24 KB，并且**只统计最近一次 `Registered tunnel connection` 之后**的报错（历史旧日志自动忽略）；精准捕获 `there are no free edge addresses left to resolve to`（`>= 2` 次）与 `TLS handshake with edge error: EOF` / `Unable to establish connection with Cloudflare edge`（`>= 4` 次），同时标注是否命中 `198.18.0.0/15` Fake-IP 段；
  - **信号 B（公网 `/health` 实测探针）**：默认每 90 秒探测一次 `public_url/health`（一旦日志疑似异常，15 秒内立即提前复核），精准识别 Cloudflare 隧道侧 `530 / 502 / 503 / 504` 错误；
  - **零误杀触发策略**：日志异常 + 公网 `530` 双信号命中时立即触发自愈；若日志被轮转/静默，则需连续 2 次公网 `530` 才触发，避免网络瞬间抖动误杀。
- **只重启隧道、不折腾本地服务 + 指数退避防风暴**：
  - 触发自愈时通过 `_kill_cloudflared_processes()` 仅结束 `WinControl_MCP` 自身的 `cloudflared.exe` 进程，再由 `start-all.ps1` 重新拉起（强制重新解析真实 DNS），**全程不碰本地 `server.py`（8767 端口）或其他进程**；
  - 连续自愈冷却按 `90s → 180s → 360s → 600s` 指数退避，防止断网时疯狂重启；一旦公网恢复 `200 OK` 或日志出现新连接注册，退避立刻清零；用户手动点击「停止全部」时严格静默。
- **界面说真话 + 一键热生效开关**：
  - 隧道假死或自愈中时，顶部状态栏和托盘图标/提示词实时变为橙色提示（如 `隧道: ● 异常(530·Fake-IP)` / `隧道: ● 假死自愈中...`），不再误报绿灯「已连接」；
  - 「系统设置 → CF Tunnel Token」下方新增 **「隧道假死自动自愈」** 复选框（`tunnel_watchdog_enabled`，默认开启，热生效，无需重启服务）。
  - 本次仅升级桌面引擎版本至 `v0.4.4`（`SKILL_VERSION` 保持 `0.4.3`），各端已安装的全局 Skill 无需重复重装。

---

## [v0.4.3] - 2026-12-16

### 全端 Agent 生图与 Craft Flow 纯本地协同路由优化 (`delegate_cli.py`, `tray_app.py`)
- **自然语言自动唤醒（Skill Frontmatter / Metadata 升级）**：
  - 为 Codex / TRAE / Claude Code / WorkBuddy 的全局 `SKILL.md`（及 Codex `agents/openai.yaml`、WorkBuddy 双语 frontmatter）补齐生图、海报、封面、分镜、参考图改图与 Craft Flow 分镜素材触发词，用户无需显式敲 `/wincontrol` 或 `$wincontrol` 即可自动激活 `wincontrol image`（绝不回复“无法生图”，绝不误触 Codex Computer Use）；
  - 为 Antigravity 全局 `SKILL.md` 与单项目规则补齐精准三方分流触发条件。
- **分宿主「生图与 Craft Flow 协同决策矩阵」（何时调用 / 何时不调用）**：
  - **Antigravity**：清晰划分 `wincontrol image`（连续参考图分镜 / 原会话改图 / 2K+ 无损原图直落盘 / 省额度批量出图 / 自动维护 `storyboard_manifest.json`） vs Craft Flow 纯本地零费工具（画布排版 / SVG 改字 / 时间线粗剪 MP4，严禁未签名 `flow-ui.exe` 或付费 API） vs 原生 `image-generator`（单张独立快图） vs Mermaid/SVG 代码图；
  - **Codex / TRAE / Claude Code / WorkBuddy / Cursor**：无原生生图宿主默认主动走 `wincontrol image` + `--output-dir` + `--no-text`（后续加字底图）并自动维护 `storyboard_manifest.json`，完成后提示在 Antigravity 侧边栏用 Craft Flow 纯本地画布接力，同时明确 Mermaid/SVG 与总开关关闭时的不调用边界。
- **`wincontrol ping` 实时能力探针 (`capabilities`)**：`ping --format json` 新增 `capabilities` 摘要（`image_gen`、`auto_storyboard_manifest`、`craft_flow_installed`、`craft_flow_mode: "local_only_zero_cost"`、`craft_flow_local_tools`），各端一次自检即可准确获知本机出图与 Craft Flow 协同状态。

---

## [v0.4.2] - 2026-12-16

### Craft Flow 纯本地画布/SVG/时间线资产协同 & 7 天待取回收据 (`media_store.py`, `delegate_cli.py`, `task_bus.py`, `server.py`, `tray_app.py`)
- **工程侧分镜资产清单 (`storyboard_manifest.json`)**：`wincontrol image` / `resume` / `harvest` 成功落盘图片后默认自动原子更新 `<output_dir>/storyboard_manifest.json`（支持 `--no-manifest` 关闭，坏 JSON 自动备份 `.corrupted`，保留用户自定义的 `label`/`durationSec`/`motion` 字段，可直接对接 Craft Flow `build_scene_timeline` 与 `add_layer(autoCutout=false)`）；紧凑报告同步透传 `manifest_path`。
- **7 天待取回收据（Receipt）防重复扣额**：新建 `media_store.MediaReceiptStore`（`.runtime/media_receipts.json`，无 Cookie/Token/完整提示词，7 天自动滚动清理），新增 `wincontrol harvest --list-pending` 与 `--clear-receipt <task_id|all>`，超时或中断后零额度一键补抓，杜绝重复出图。
- **Craft Flow 只读探测与 Antigravity 纯本地协同护栏**：`wincontrol doctor` 新增纯只读 `craft_flow` 插件探测（不代装、不运行未签名 `.exe`）；Antigravity `SKILL.md` (`v0.4.2`) 明确限定仅衔接纯本地零费工具，硬禁止静默调用付费 API（`autoCutout=true` / `extract_layers` / `polish_project` / `transcribe`）或 `studio_*` 内部工具。
- **临时通行证收紧为「仅已开全局的客户端生效」**：`server.py` 与 `delegate_cli.py` 校验调用端已开启「全局」开关且 `delegate.auto_temp_pass` 开启时才发放临时通行证。

---

## [v0.4.1] - 2026-12-16

### 反向委派「自动临时放行当前项目目录」热生效开关 (`server.py`, `delegate_cli.py`, `tray_app.py`, `config.example.json`)
- **小白友好型独立开关**：在控制台「系统设置 → 白名单工作区目录」正下方新增热生效勾选框 **「自动临时放行当前项目目录（推荐 · 热生效）」**（对应配置 `delegate.auto_temp_pass`，默认 `true`），并附通俗说明：开启时在任意具体工程目录发起 `/wincontrol` / `$wincontrol` 自动临时放行且任务结束即收回（系统盘与敏感目录永远拦截）；关闭后立刻退回严格只认静态 `allowed_roots` 白名单，无需重启服务。
- **后端与 CLI 联动**：`server.py` 的 `_effective_allowed_roots()` 与 `delegate_cli.py` 的预检提示/附件白名单均实时尊重 `delegate.auto_temp_pass` 开关状态。

---

## [v0.4.0] - 2026-12-16

### 端到端「出图优化模式」、拟人防风控防线、Shadow Tab 影子页收割与五端 Agent 适配 (`cdp_driver.py`, `task_bus.py`, `server.py`, `delegate_cli.py`, `local_mcp_bridge.py`, `tray_app.py`, `ui_state.py`)
- **出图优化模式 (`wincontrol image` / `--mode image`)**：
  - 独立于 Cloudflare 隧道与 DevMode，强制锁定 `Chat` 模式并自动通过 `Upload & tools` 白名单激活原生「Create image / 生成图片」工具（硬排除 `Personalize` / `Create video` 等副作用项），绝不被 `--attach` 劫持至 `Task` 模式，且不向生图提示词注入 `task_id` / Nonce 污染画面；
  - 修复既有参考图上传链路（兼容 `Upload & tools -> Upload files` 两步展开，并将上传就绪探测严格限定在输入区预览容器，根治页面头像导致 0ms 误判上传完成的 Bug）；
  - 纯 CDP 三轨无损原图提取（① `Browser.setDownloadBehavior` + 悬停点击 `Download full size` → ② 页内 `fetch` → ③ `Network.getResponseBody` 免疫 CORS），经 `Pillow` 校验魔数/宽高/画幅后原子落盘至工程 `--output-dir`（`is_safe_output_dir` 允许未建子目录且拦截系统/敏感路径）；
  - Watchdog 与 `harvest` 全面支持纯图零文本完成与 Fail-Closed（无有效图片返回 `error_code: "no_image_generated"`）；`resume` 自动继承原任务的 `image_gen` 模式与 `output_dir`；`build_compact_report` 在 3 KiB 裁剪中优先保护 `images[]` 完整。
- **合规拟人交互节奏与重媒体防风控熔断**：
  - `CdpClient` 升级为 `human_move_and_click`（多步缓动轨迹 + 盒内微偏移 + 微停顿）与 `human_type_text`（`<=600` 字逐字真实键入 + `Shift+Enter` 换行，超长分块停顿），消除 0ms 瞬移点击与一次性粘贴触发的软拒答；
  - `task_bus.py` 新增 `MediaPacingGuard`（默认全局 12s / 单账号 25s 串行退避 + 连续 2 次软拒答自动 5 分钟熔断 + `wincontrol guard-reset` 手动复位）及独立 `account:<id>:image` 冷却通道；
  - 修复 `_build_probe_js` 限流检测被侧边栏历史标题 `"Usage Limit Reached"` 误报的 Bug；新增主标签页 SPA 停滞超 60s 时的 **Shadow Tab 影子页跨页收割**，防止假超时丢图。
- **五端 Agent 客户端差异化 Skill (`v0.4.0`) 与控制台对齐**：
  - 同步升级 Antigravity（TTFT 保护）、Codex（严禁 `computer-use` 抓窗口/点下载 + 工程相对路径直落盘）、Claude Code、TRAE CN（禁 `--isolate` + 工程直落盘）与 WorkBuddy 的受管 `SKILL.md`；
  - `tray_app.py` 系统设置面板同步补齐出图与媒体间隔热生效配置（Settings Parity），`ui_state.py` 活动流新增 `反向 · 🎨 出图优化` 徽标与张数展示。

---

## [v0.3.11] - 2026-12-16

### 反向委派「临时通行证」、防并行串台守卫与 Codex 防误触 Computer Use 加固 (`task_bus.py`, `server.py`, `cdp_driver.py`, `delegate_cli.py`, `tray_app.py`)
- **反向委派任务期「临时通行证」**：
  - `task_bus.py` 新增纯内存 `get_active_delegate_cwds()`，`server.py` 的 `_effective_allowed_roots()` 在委派任务运行期间自动临时放行当前工程目录（`effective_cwd`），任务结束立刻自动收回；
  - 内置 `_is_safe_temp_delegate_root()` 安全黑名单：严禁对磁盘根目录（`C:\`/`D:\`）、`Windows`/`Program Files`/`ProgramData`、用户主目录根目录及 `.ssh`/`.aws`/`.gemini`/`.codex`/`.trae-cn` 等敏感目录发放临时通行证；
  - 彻底解决开启「全局开关」后每换一个工程目录就被静态 `allowed_roots` 拦截或刷屏警告的割裂，同时保持正向远程控本机严格守住静态白名单底线。
- **防同账号并行任务串台收错窗口 (`cdp_driver.py`)**：
  - `probe_js` 同步抓取 `lastUserQuery`；当 `mcp_duplex` 任务的 `prompt` 携带 `task_id` 但当前页最后一条用户提问气泡不含该 `task_id`（且回复不含本次 `nonce`）时，判定为同账号并行异会话（`is_foreign_session`），拒绝提前误收割别家任务的回复。
- **Codex Skill 防误触 Computer Use 加固 (`delegate_cli.py`, `tray_app.py`)**：
  - Codex 专用 `SKILL.md` 升级至 `v0.3.11`：明令禁止调用 Codex 内置 `computer-use` / `@oai/sky` 去抓 WinControl 窗口，同时兼容 `$wincontrol` 与 `/wincontrol` 触发词，并提示 Codex 需在「新聊天」中加载新安装的技能。

---

## [v0.3.10] - 2026-12-14

### 根治 TRAE / IDE 沙箱终端拉不起托管 Chrome 导致 CDP 超时 (`server.py`, `delegate_cli.py`, `cdp_driver.py`, `tray_app.py`)
- **新增网关桌面上下文代启托管 Chrome (`POST /_internal/delegate/ensure_chrome`)**：
  - 在运行于正常 Windows 桌面上下文的 `server.py` 新增严格本机环回 + Bearer Token 鉴权的 `/_internal/delegate/ensure_chrome` 端点；仅依据本地 `config.json` 解析目标账号与浏览器路径（严禁信任请求体中的外部路径/参数），并通过 `asyncio.to_thread()` 非阻塞调用 `launch_account_chrome()`；
  - `delegate_cli.py`（`_execute_worker_task` 与 `cmd_harvest`）统一改走 `_ensure_account_chrome()`：当目标 CDP 端口未监听时，优先请本机网关代为拉起托管 Chrome，彻底解决 TRAE CN / WorkBuddy 等受限沙箱终端直接 `Popen(chrome.exe)` 被拦截导致 `CDP:9223 超时` 的问题；网关离线时自动优雅回退本地直启。
- **`launch_account_chrome()` 进程脱钩与早退精准诊断 (`cdp_driver.py`)**：
  - Windows 下默认携带 `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB`（受限 Job 拒绝时自动无感降级重试）；
  - 轮询期间实时监测 `proc.poll()`：若 Chrome 启动即退出（非 0 或无 CDP 监听的 exit=0），在短宽限窗后快速失败并明确区分「IDE/沙箱拦截 / Profile 不可写」与「端口超时」，不再误报“端口被占用”。

---

## [v0.3.9] - 2026-12-14

### CDP 提交可靠性加固、原会话续聊 (`/wincontrol-resume`)、只读脱敏配置查询 (`config list/get`) 与 WorkBuddy 原生接入 (`cdp_driver.py`, `worktree_iso.py`, `delegate_cli.py`, `ui_state.py`, `tray_app.py`)
- **4 项底层稳定性与自愈加固**：
  - **CDP 提示词提交与现场诊断加固**（`cdp_driver.py`）：`press_key("Enter")` 补齐 `text="\r"` / `unmodifiedText="\r"`；发送按钮仍禁用时派发无内容 `new Event("input", {bubbles: true})` 唤醒前端状态；过滤 Stop 按钮并新增原子 DOM `click()` 最终兜底；`capture_dom_diagnostics` 精准记录 `send_button_info` / `stop_button_info` / `mention_overlay_open` / `editor_has_focus`，避免侧边栏按钮占满诊断列表；
  - **`send_not_submitted` 零重复执行冷重试自愈**（`delegate_cli.py`）：在确认零网关调用、未外部结单且非续聊时，对偶发 `send_not_submitted` 触发最多 1 次冷开新页重试；
  - **Worktree 隔离创建与失败清理加固**（`worktree_iso.py`、`delegate_cli.py`）：创建前自动 `git worktree prune` 并清理异常残留分支，失败时自动清除孤儿目录与分支并给出沙箱权限提示；`finalize_worktree` 提交追加 `-c commit.gpgsign=false --no-verify` 防挂死；`abort_and_preserve_patch` 补齐 `base_ref..HEAD` 已提交 diff 导出；`rate_limited` 清理干净 worktree、`needs_human`（exit 4）严禁删除 worktree；
  - **Harvest 与白名单预检补强**：`cmd_harvest` 透传任务 `nonce` 精准解包并支持 `last`；非 `--isolate` 任务若 `--cwd` 不在 `allowed_roots` 内向 `stderr` 输出明确警告（绝不擅自改配置）。
- **新增 `/wincontrol-resume` 配套技能与原会话续聊 (`wincontrol resume` / `delegate --resume`)**：
  - 支持 `wincontrol resume <task_id|last> [--task-file <f>]` 与 `wincontrol delegate --resume <task_id|last>`：不带追问时自动降级为零额度 `harvest` 拾取；带追问时校验目标 `conversationId`（绝不静默新开会话）、锁定原账号与模式、跳过历史基线回复只等新回复；
  - 全局 5 端与 TRAE 单项目同步受管安装、巡检、无痕卸载 `wincontrol` + `wincontrol-resume` 双技能。
- **新增严格只读脱敏 `wincontrol config list/get`**：
  - 支持点号路径、数组索引/账号 ID 与常用别名查询，不存在的键返回 `exit_code=2` 并给 `did_you_mean` 建议；强制屏蔽 `bearer_token`、`cloudflare_tunnel_token`、`vision_api_key`、`client_aliases` 等所有敏感字段为 `***REDACTED***`，不提供 `set` 或 `--reveal`。
- **WorkBuddy 官方原生接入（第 5 行全局开关）与 TRAE 4 项强化**：
  - 自动探测 `~/.workbuddy`（支持 `WORKBUDDY_HOME` 覆写），仅写入受管 `skills/wincontrol*/SKILL.md`（不生成 `workbuddy.json`，绝不触碰 `buddy-skill-store` / sqlite / `credentials` / 迁移标记），控制台 Tab 2 新增第 5 行「WorkBuddy」全局开关；
  - TRAE 版 `SKILL.md` 补强沙箱 worktree 协作指引、cmd/bash 终端写法、禁止只读审查加 `--isolate` 与双技能管理。

---

## [v0.3.8] - 2026-12-13

### 根治滚动拖影、跨页穿透、日志显示异常、活动流筛选失效并升级「系统设置」板块 (`tray_app.py`)
- **彻底移除与 Tk 8.6 冲突的 `WS_EX_COMPOSITED` 并重构 `SmoothTabContainer`**：
  - 查明在 Windows Tk/Tcl 8.6 中，`WS_EX_COMPOSITED` 与 GDI `ScrollWindowEx` / `tk.Text` 绘制严重冲突，叠加 `place(x=-10000)` 导致滚动拖影以及切到「实时日志」时 `CTkTextbox` 不重绘、被「账号与接入」旧像素穿透盖住；
  - 彻底停用 `WS_EX_COMPOSITED`，改为「顶层 `GA_ROOT` `WM_SETREDRAW(0/1)` + 真正 `grid_remove()`/`grid()` 隐藏非激活页 HWND + 冻结内同步 `update_idletasks()` + 单帧 `RedrawWindow`」，物理杜绝任何跨页残影与穿透。
- **「实时活动流」升级为单控件高性能彩色只读流 + 显式筛选按钮组**：
  - 以单个彩色 `CTkTextbox`（`activity_box`）替代 150+ 个嵌套 `CTkFrame`/`CTkLabel` Canvas，滚轮 60fps 零拖影且支持自由选中复制；
  - 「全部 / 正向控本机 / 反向委派」筛选栏改为 3 个显式状态按钮，点击即刻切换高亮并强制重绘，解决筛选器切换失效问题，并在筛选为空时给出清晰引导文案。
- **「实时日志」显示彻底修复**：
  - 切换进入「实时日志」页时强制清除缓存签名重绘并刷新 `update_idletasks()`；采用只读态写入（防误编辑、可复制）、`wrap="char"` 与 500 字符单行防卡顿截断。
- **「系统设置」板块追平 v0.3.x 全功能进度**：
  - 新增 **「省额委派治理 (热生效)」**：支持界面直接配置出网密钥自动脱敏（`delegate.redaction_enabled`）、人工宽限秒数（`delegate.human_grace_sec`）、工具输出字符上限（`max_output_chars`）、模型回退顺序（`delegate.default_model_candidates`）与专用浏览器路径（`delegate.chrome_path` 含文件浏览）；
  - 新增 **「数据与维护快捷入口」**：一键直达自定义 Skill 预设目录、工作区外置笔记目录与专用浏览器配置目录。

---

## [v0.3.7] - 2026-12-13

### 国产 TRAE CN / 国际版 TRAE 官方原生合规 Skill 接入 (`delegate_cli.py`, `ui_state.py`, `tray_app.py`, `docs/`)
- **实机双形态自动探测与零侵入合规设计**：
  - 自动识别本机国产 **TRAE CN**（`~/.trae-cn`）与国际版 **TRAE**（`~/.trae`），支持 `TRAE_HOME` 环境变量覆写；
  - 仅由 WinControl 程序通过标准文件系统原子写入官方原生按需 `SKILL.md`（全局 `~/.trae-cn/skills/wincontrol/SKILL.md`、单项目 `<项目>/.trae/skills/wincontrol/SKILL.md`），**绝不修改** TRAE 二进制、扩展、`state.vscdb`、`skill-config.json`、`trae-jwt-token` 或用户私有的 `user_profile.md` / `user_rules.md`。
- **与 Antigravity / Codex / Claude Code 统一的一键接入与回滚体验**：
  - 控制台 **「账号与接入 → ② 本地 AI 工具接入」** 新增 **TRAE CN / TRAE** 独立行，提供一键「全局」开关、「验证」（复制 `/wincontrol 自检` 并含 TRAE 手动审批模式引导）、「看 Skill」与「+ 单项目」隔离；
  - 支持免重启秒停（关掉「省额委派模式」总开关即返回 `403`）、版本升级检测与无痕卸载回滚；
  - CLI `wincontrol install-rule` / `uninstall-rule` / `ping` / `delegate` 全面支持 `--agent trae` / `--host-agent trae`。
- **测试与手册同步**：新增 24 项 TRAE 专项自动化测试（`test_trae_integration.py`），并同步更新操作手册（`docs/manual.html` / `docs/wiki.html`）。

---

## [v0.3.6] - 2026-12-12

### 根治四页面切换画面撕裂与残影 (`tray_app.py`)
- **以自研 `SmoothTabContainer` 替换 `CTkTabview`**：彻底消除 CustomTkinter `CTkTabview` 内置 `after(100, _grid_forget_all_tabs)` 导致的 100ms 新旧页面 Win32 子窗口（尤其是 `CTkScrollableFrame`）重叠穿透与残影撕裂。
- **Win32 `WM_SETREDRAW` 原子冻结 + 单帧 `RedrawWindow` 合成**：切页期间通过 `_win32_freeze_redraw` 冻结内容区 HWND 重绘，同步完成旧页 `grid_remove()` + 新页 `grid()` + `update_idletasks()` 布局计算后一次性解冻并触发 `RDW_ALLCHILDREN | RDW_UPDATENOW` 原子刷新，杜绝逐控件刷屏与白块闪烁。
- **切页视觉帧与数据刷新解耦**：`SmoothTabContainer` 通过 `after_idle` 延后触发 `_on_tab_changed`，并在切换后增量更新活动流/账号卡片时同样包裹 `_win32_freeze_redraw`，保证 4 个页面间秒切零撕裂。

---

## [v0.3.5] - 2026-12-12

### Gemini Web 原生 Skills 全生命周期管理、双核心零污染预设套件与 3 项网关硬增量 (`gemini_skills.py`, `skills_dialog.py`, `presets/gemini_skills/`, `server.py`, `checkpoints.py`, `task_bus.py`, `cdp_driver.py`, `delegate_cli.py`, `tray_app.py`, `ui_state.py`)
- **Gemini Web 原生 Skills 自动化引擎 (`gemini_skills.py`)**：
  - 完整实现 4 条实机验证的 Gemini Web `/customize/skills` 状态机：`Create → Upload` 两步弹窗 + `Zipping/Saving` 等待 + `<skill-editor-container>` 保存、`More options → Replace skill` 原位替换（保留 `card_id`）+ 5–15s 读后写传播退避轮询、`Edit manually → Save` 原位保存 + 显式 `Back to Skills`、`Download` 官方 `.zip` 导出；并引入 `__wc_reload_sentinel` + `customize-card` 优先水合等待消除 SPA 重载竞态。
  - 纯离线校验器严格校验 kebab-case 命名、防 Zip Slip 路径穿越、平铺多文件包（`[SKILL.md, wincontrol.md]`）与交叉引用重命名；支持双层预设库（内置只读预设 + `%LOCALAPPDATA%\WinControl_MCP\user_skill_presets\` 本机自定义预设）及账号缓存（`.runtime/account_skills_cache.json`）。
- **10 套经过 Gemini Web `4 Neon (High)` 3 轮对抗签收与 Task/Chat 双模式实机验证的内置预设 (`presets/gemini_skills/`)**：
  - 兜底基座正式命名为 **`win-ops`**（不含 `wincontrol` 子串），同步加固 `cdp_driver.py:_find_mention_option` 仅优先匹配 `Connectors` 分组，双保险根治 `at-mentions-v2` 中 `Skills` 劫持 `@WinControl` 的 P0 缺陷。
  - 9 个工作流（`plan`、`goal`、`swarm`、`boost`、`review`、`grill-me`、`learn`、`handoff`、`watch`）采用 **纯净化 `SKILL.md`（零 WinControl 术语）+ 平铺伴随文件 `wincontrol.md`（RO/RW 双核心分离）**：未挂载 `@WinControl` 时零术语泄露、不偷读伴随文件；挂载 `@WinControl` 后自动加载并精准路由 27 个真实工具。
- **独立桌面 Skill 管理器 (`skills_dialog.py`) 与 CLI (`wincontrol skills`)**：
  - 控制台 Tab 2 新增「`Web Skills`」总入口与每账号「`Skills (N)`」快捷按钮，支持同步列表、只读查看内容、导出 ZIP、存为本机预设、跨账号克隆、删除/卸载、本地 `.md`/文件夹/`.zip` 安装、手动新建及多选批量分发（默认开启「跳过同名」保护现有 Skill，可选「覆盖替换」或「加 `win-` 前缀另存共存」）。
  - 新增 `wincontrol skills list|inspect|export|presets|install|delete|save-preset|clone` 命令组与 `wincontrol delegate --skill <name>` 触发联动。
- **3 项高杠杆 WinControl 网关硬增量（MCP 工具总数 24 → 27）**：
  - **`win_session_mode`（物理只读锁 — Hard Plan Lock）**：按 `mcp-session-id` 隔离并自动滑动续期，统一封堵全部 11 类写/执行/UI/ADB/Git/FS/剪贴板/任务强杀入口；`request_unlock` 即使在 L3 下也强制走桌面 30s 交互审批（fail-closed）。
  - **`win_report_task_done` 升级**：补齐 `full_markdown`（256 KB 上限 + 脱敏）落盘，并新增同步 `verify_cmd` Stop-Hook 证据门禁（45s 超时、失败返回 `REJECTED_BY_VERIFY_GATE` 且不关闭 pending 任务、连拒 5 次自动熔断允许 `failed` 结单）。
  - **`win_context_snapshot` + `win_workspace_note` + `batch_checkpoint_id`**：单 RTT 返回 ≤7 KB 分字段冷启动快照；工作区笔记隔离落盘于 `%LOCALAPPDATA%\WinControl_MCP\workspaces\`（0 业务仓库 Git 污染）；多文件 `win_edit(files=[...])` 生成 `batch_checkpoint_id` 支持 `win_checkpoints(action="restore_batch")` 一键整批原子回滚。

---

## [v0.3.4] - 2026-12-11

### 4 档无歧义委派策略预设、Chat 4 Neon High / Task 原生双工与运行时自愈 (`cdp_driver.py`, `delegate_cli.py`, `task_bus.py`, `ui_state.py`, `tray_app.py`)
- **修复 Gemini 真实 DOM 模型选择并新增 `Thinking level (Low/Medium/High)` 精准切换**：适配线上 `gem-menu-item[role='menuitemradio']` 模型菜单与 `aria-checked` 幂等校验（跳过已选中项与 `aria-disabled` 锁定项）；新增 `CdpClient.mouse_move()` 悬停展开 `Thinking level` 二级子菜单（悬停失败自动点击兜底），默认不再停留在 `Neon Low`；新增水合等待 `_wait_for_mode_controls()` 消除 `/app` 冷启动控件未就绪竞态。
- **Gemini `Task` 模式原生 `@WinControl` 双工支持与两拍 `@` 注入加固**：实机验证 `Task` 模式完整支持 `Connectors -> WinControl`，严格按 `先切 Chat/Task → 再选模型 → 仅 Chat 选 Thinking level` 顺序执行；`_insert_mention_and_prompt()` 支持两拍 `@` + `WinControl` 自动兜底，并在 `Task` 模式下启用过渡态守卫（`Thinking it through` / 无 `Copy response` 按钮不提前截断）、三源步数保活（DOM 正文 + Task 步骤节点 + MCP 网关增量）与 `sanitize_gemini_dom_text()` 噪音清洗。
- **控制台 4 档无歧义默认策略 + 三层热生效优先级（Antigravity 默认沿用）**：推出 `balanced`（智能平衡·推荐）、`chat_high`（深度对话锁定）、`task_neon`（全量多步任务）、`chat_fast`（极速省额）4 档预设；CLI 默认参数改为 `inherit`，严格遵循 `CLI 单次覆写 > 单账号覆写 > 控制台全局默认`；在控制台 Tab 2 新增免重启热切换条与单账号覆写选项，在 Tab 1 活动流卡片实时展示 `Chat · Neon(High)` / `Task · Neon` 与自愈/回退标注。
- **吸收 `/gemini-web-tokensave` 实战自愈与分模式冷却**：新增单次上限自愈状态机（`Chat` 90s `<pending-response>` 假死或 `<600` 字短拒答时冷开全新 `/app` 标签页升级 `Task · 4 Neon` 或兜底 `Chat · Auto`）；冷却表拆分为 `account:<id>:task` / `account:<id>:chat` 独立隔离（Task 满额绝不误伤同账号 Chat）；紧凑报告新增 `report_lines` 与 `report_read_hint`（`short_report_read_full` / `read_by_section`）；统一 Skill 与单项目规则同步升级至 `v0.3.4`。
- **实机零焦虑可观测性与秒收尾打磨**：
  - `wincontrol delegate` / `wait` 在执行期间将轻量进度心跳（`dispatched` / `active` / 每 30s `running` + MCP 调用计数 / `completed`）实时写入 **`stderr`**（保持 `stdout` 100% 纯 JSON），并在 Skill 与单项目规则中推荐将后台通知超时设为 `300~480s`，避免宿主误判空日志反复轮询；
  - 选完模式与模型后立即通过 `on_mode_resolved` 回调回写 `resolved_model` / `resolved_ui_mode` / `resolved_thinking_level`，控制台实时活动流在任务**执行中**即可展示 `Task · Neon` / `Chat · Neon(High)` 标签；
  - `win_report_task_done` 已携带完整长报告（`>= 1200` 字）时直接秒收尾，跳过 25~45 秒网页尾延等待（短摘要 `< 600` 字仍完整保留网页补捞）；
  - 修复 `tray_app.py` 渲染作用域缺失 `dcfg` 导致的账号/单项目列表空白缺陷，挂载 `root.report_callback_exception` 落盘 `.logs/tray_ui_errors.log`，并在 `test_v034_modes_thinking.py`（23 项）加入 6 大核心模块全量 AST 未定义变量防线。

---

## [v0.3.3] - 2026-12-11

### 高稳态 CDP 双工浏览器引擎与零额度结果拾取 (`cdp_driver.py`, `task_bus.py`, `delegate_cli.py`)
- **两段式 `@App` Mention 芯片注入**：将 `mention_app` 从整段提示词拆离为独立阶段（先清空草稿 → 插入 `@WinControl` → 等待 Mention 候选菜单并精准点击选中芯片 → 再写入任务正文），彻底根治“发送动作被 Mention 自动补全弹窗吃掉导致消息滞留输入框”的问题。
- **4 重 `isSubmitted()` 发送确认 + 3 轮重试 + 快失败现场诊断**：发送前轮询最多 20s 等发送按钮脱离 `disabled` / `aria-disabled="true"`；最多 3 轮「点 Send 按钮 ↔ 回车」交替尝试并按 4 重条件校验送出（输入框清空 / Stop 按钮 / 回复数或用户消息数增长 / URL 跳至 `/app/<id>`）；3 轮未送出约 10 秒快失败（`send_not_submitted`）并自动保存脱敏 DOM 快照至 `.runtime/diag/`。
- **双源进展「双超时」Watchdog + 25s 早期自检**：合并网页 DOM（回复长度 / 思考步骤 / 生成态）与本机 MCP 网关（`started_at` / `tool_calls` 活跃度）作为统一进展信号，默认无进展空闲超时 `90s`（`--idle-timeout-sec` 可配），后台连续调用 MCP 工具时自动续期绝不误熔断；增强内嵌 `Allow` / `Always allow` 审批按钮识别。
- **`conversation_url` 持久化、终态完整报告自动补捞与零额度 `wincontrol harvest <task_id>`**：URL 一旦跳转 `/app/<conv_id>` 立即持久化到任务总线；当 Gemini 先调 `win_report_task_done` 仅传短摘要、后在网页继续输出长篇报告时，Watchdog 自动等待网页输出落定并将完整 Markdown 报告补捞升级到 `report_path`（同时保持返回 JSON 的 `summary` 精简省额）；超长任务若中断，可直接运行 `wincontrol harvest <task_id>` 零额度拾取结果。
- **智能复用空白 `/app` 标签页 + 纯标准 CSS 选择器表**：修复独立专用浏览器 `/u/1/app` 被 Google 重定向到 `/u/0/app` 导致每次派单多开空白页的堆积缺陷；抽离可热覆盖的纯标准 CSS `DEFAULT_SELECTORS`；新增 `test_v033_cdp_resilience.py` 15 项专项单测（全库 80/80 PASS）。

---

## [v0.3.2] - 2026-12-11

### 跨客户端统一原生 Skill 体系与引导式实机验证 (`delegate_cli.py`, `ui_state.py`, `tray_app.py`)
- **三端全局接入全面升级为官方原生 `SKILL.md`（短名 `wincontrol`）**：
  - **Antigravity**：`~/.gemini/config/skills/wincontrol/SKILL.md`（支持 `/wincontrol` 与按需自动发现，绝不触碰全局 `GEMINI.md`）。
  - **Codex CLI / Desktop**：尊重 `CODEX_HOME` 环境变量，写入 `$CODEX_HOME/skills/wincontrol/SKILL.md` 与标准 `agents/openai.yaml`（`$wincontrol`，严格通过官方 `quick_validate.py` 5 键白名单与 LF 换行校验，附 Windows `unelevated` 沙箱提示）。
  - **Claude Code**：`~/.claude/skills/wincontrol/SKILL.md`（`/wincontrol`）。
- **反绕过红线与口语触发覆盖**：Skill 模板内置强制反绕过铁律（严禁 `import server`、读凭据或本地脚本冒充网关）、全量口语别名（`WinControl` / `winmcp` / `winworkmcp` / 省额委派）及显式点名无条件走网关规则。
- **旧版规则一键无痕迁移与 3 处迁移缺陷修复**：重构规则形态抽象（`skill_dir` / `standalone_file` / `marker_block`），安装时自动剥离旧 `AGENTS.md` / `CLAUDE.md` 标记块与旧 `wincontrol-delegate` 目录，按 `(agent, global)` 去重彻底消除幽灵条目，且防误删用户自建非托管 `SKILL.md`。
- **新增 `wincontrol ping --host-agent <agent>` 与控制台四态验证闭环**：新增轻量连通自检命令并原子写入 `.runtime/host_verify.json`（真实 `delegate` 成功派单亦同步刷新）；控制台「本地 AI 工具接入」升级为 4 态显示（`○ 未接入` → `◐ 已安装 · 待验证` → `● 已验证 · 刚刚` / `⚠ 升级迁移`），提供「验证」一键复制自检口令弹窗与「升级迁移」一键治理按钮；新增 `test_v032_skills.py` 21 项专项单测。

---

## [v0.3.1] - 2026-12-11

### 4-Tab 统一驾驶舱重构与单一事实来源 (`ui_state.py`, `tray_app.py`, `server.py`)
- **消除顶栏与正文账号状态分裂**：新增零 GUI 依赖的纯状态归并模块 `ui_state.py`，按账号 ID 与备注名双向索引吸附正向 MCP 会话与反向浏览器/DevMode 状态；顶栏账号胶囊统一口径为 **`账号：X 就绪 · Y 执行中`**（点击直达 `账号与接入`）。
- **5 Tab 收敛为 4 Tab 驾驶舱**（`总览与控制` / `账号与接入` / `实时日志` / `系统设置`）：
  - **`总览与控制`**：上控下流紧凑布局，整合权限档位、桌面遥控、**唯一**「省额委派模式」总开关与统一实时活动流（支持 `全部` / `正向控本机` / `反向委派` 实时筛选）。
  - **`账号与接入`**：彻底合并“两种账号”，每个 Google 账号仅 1 张卡片同时展示 `正向 MCP` 与 `反向委派` 双能力状态，匿名公网连入降级为底部「未认领连接」一键归入提示条；本地 AI 工具精简为 `Antigravity` / `Codex` / `Claude` **3 行固定全局开关**（开即全局生效，关即无痕回滚，附 `+ 单项目` 精准隔离）。
- **防撕裂渲染与代码瘦身**：删除 411 行旧版「活跃连接」重复渲染代码，所有滚动区采用实色底 + 分区独立签名 + `_refresh_pending` 尾随合并防丢刷新 + 固定按钮回调（终结每秒无效重绘）。
- **原子配置写加固 (`server.py`)**：`_save_client_alias()` 升级为 `tmp + os.replace` 原子落盘，消除多进程写 `config.json` 竞争；新增 `test_v031_ui_state.py` 10 项纯逻辑单元测试。

---

## [v0.3.0] - 2026-12-11

### 「省额委派」模式开关、3 步向导式体验与全链路审计加固
- **运行模式总开关与服务端硬门禁 (`server.py`, `tray_app.py`)**：顶部状态栏 + 控制台首页一键热切换 `delegate.enabled`（默认关闭）；关闭时 `/_internal/delegate/create` 与 `win_get_pending_task` 服务端直接返回 `403` 拦截。
- **3 盏真实状态灯 + 已接入实时清单 (`tray_app.py`, `delegate_cli.py`)**：顶部实时展示「委派模式灯」「Gemini 浏览器通道灯」「本地工具接入灯 + `✓ 已跑通 HH:MM`」，并实时校验硬盘规则文件有效性，支持一键接入/打开/移除 Antigravity、Codex、Claude、Cursor，以及「▶ 发一条测试任务」一键自测。
- **6 项深度审计加固**：本机回环全量免系统代理（免疫 Clash）；CDP 端口 `0.2s` 快速预检 + 10s 轮询节流；任务级写围栏作用域严格隔离不误杀手动会话；`_effective_allowed_roots` 纯内存快速路径消除热路径 `psutil` 扫描；`uninstall-rule` 精准移除标记区块保留原有 `AGENTS.md`。

### 统一双工引擎核心底座 (工具总数 22 → 24)
- **双工任务总线与安全底座 (`redaction.py`, `task_bus.py`, `worktree_iso.py`, `server.py`)**：
  - **协议安全出网/落盘脱敏 (`redaction.py`)**：默认拦截 `.env*`/`id_rsa*`/`*.pem`/`*.key` 等敏感文件，在文本切片与 JSON 序列化前擦除 API Key、Bearer Token 与网关配置密钥并保持行号准确；`win_edit`/`win_write` 与打包回写强制阻断 `[REDACTED` 占位符写回（`REDACTED_PLACEHOLDER_WRITEBACK`）。
  - **CAS 乐观并发控制与任务级写围栏**：`win_read` 输出头新增 `sha256:<16hex>`，`win_edit`/`win_write` 支持 `expected_sha256` 并发防覆盖校验，并叠加当前活跃委派任务的 `--allow-write` / `--forbid-write` 写围栏。
  - **仓库外 Git Worktree 隔离 (`worktree_iso.py`)**：代码委派任务支持 `--isolate`，在 `%LOCALAPPDATA%\WinControl_MCP\worktrees\` 创建隔离分支 `wincontrol/<task_id>`，成功返回 `commit_sha` 与 `git cherry-pick` 命令，失败自动保存 `.patch` 且不污染主工作区。
  - **双工协议工具与回环接口 (`server.py`)**：新增 `win_get_pending_task` 与 `win_report_task_done`（总工具数 24），新增严格回环 `/_internal/delegate/*` 管理路由、孤立租约回收与跨工作区全局模型/账号冷却表。
- **纯 Python CDP 多账号引擎与显式降级打包器 (`cdp_driver.py`, `bundle_fallback.py`)**：
  - **零 Playwright 依赖**：内置纯标准库 RFC6455 WebSocket + Chrome CDP 客户端，同时支持「托管多账号独立 Profile 池」与「主浏览器指定槽位（如 `https://gemini.google.com/u/7/devmode`）」，绝不触碰用户其他标签页。
  - **双模自适应 + 显式降级告知（No Silent Fallback）**：具备隧道与 DevMode 时走 **Mode 2A（MCP 实时双工）**；不满足时自动降级为 **Mode 2B（本地脱敏打包上传 + 审计快照落盘 + 验证失败自动回滚）**，并在 CLI JSON、`stderr` 与托盘卡片三端强制标明 `downgraded: true`、`downgrade_reason` 与 `fix_hint`；显式传 `--mode mcp` 时拒绝降级。
  - **Gemini Web 交互加固**：纯文本安全定界符 `[[[WC_RESULT_<nonce>]]]`、内层 `message-content` 优先提取、禁用/升级模型过滤与多候选回退、原生 `--attach` 附件上传校验（`img.complete && naturalWidth > 0`）、`<remy-confirmation-card-v2>` 审批卡片检测。
- **通用 CLI、规则生成器与本机轻量 MCP 桥 (`delegate_cli.py`, `wincontrol.bat`, `local_mcp_bridge.py`)**：
  - 提供 `wincontrol delegate` / `wait` / `status` / `doctor` / `install-rule`（退出码 `0`=成功、`4`=`needs_human`、`15`=`rate_limited`），优先针对 **Antigravity**（后台唤醒 + 5 分钟 Prompt Cache 保护 + `≤ 3 KiB` JSON 报告）与 **Codex**（幂等 `AGENTS.md` 注入）深度优化，同时兼容 Claude Code / Cursor / 通用规则。
  - 可选 `local_mcp_bridge.py` 提供 3 工具轻量 Stdio MCP 桥，供纯 GUI 客户端无超时风险接入。
- **托盘控制台 v0.3.0 联动升级 (`tray_app.py`)**：
  - 新增 **「委派与账号池」** 页签：支持一键添加主浏览器 `/u/7` 槽位与托管账号、一键打开 DevMode 配置窗口并复制专属 MCP URL、一键为项目安装 Antigravity / Codex 规则、实时查看委派队列与显式降级原因徽章。
  - **人工介入联动**：检测到 `Allow/Deny` 审批或登录失效时弹出 Windows 托盘通知并在控制台顶部亮起 **「一键置顶浏览器窗口」** 横幅，CLI 在宽限期内无缝续跑。

---

## [v0.2.19] - 2026-12-11

### 项目规则自动感知 (`GEMINI.md` / `AGENTS.md`)
- **`win_list` 自动探测项目规范 (`server.py`)**：浏览目录时若检测到当前目录存在 `GEMINI.md`、`AGENTS.md`、`CLAUDE.md` 或 `.cursorrules`（非符号链接），自动在返回顶部注入 `[Project Rules Detected]` 提示；无规则文件时零额外输出。
- **`INSTRUCTIONS` 引导对齐**：首条规则明确提示 Gemini Task 优先通过 `win_read` 读取并遵守工作区规范后再执行编辑。

---

## [v0.2.18] - 2026-12-10

### 完整 Antigravity 级 Git 工作流 (`win_git`, 工具总数 21 → 22)
- **三层安全门禁 Git 工具 (`win_git`, `server.py`)**：
  - **只读洞察（L0–L3 免弹窗直通）**：`status`、`diff`（支持 `staged`/`commit`/`path`）、`log`、`show`、`branch_list`、`tag_list`、`stash_list`、`remote_list`、`blame`（全部脱敏并紧凑截断）。
  - **本地版本操作（L1+ 直通，受 `writes_paused` 与 `_safe_path` 保护）**：`stage`（自动跳过 `.env*`/`*.pem`/`*.key` 等敏感文件防误提交）、`unstage`、`commit`（通过标准输入 `-F -` 传入提交信息，完美兼容多行中文与双引号）、`switch`/`branch_create`、`stash`、`restore`（丢弃修改前自动生成 `.checkpoints/` 快照可反悔）、`tag`、`fetch`。
  - **远程与高危操作（L1/L2 强制 30s 桌面审批）**：`pull`、`push`（支持 `set_upstream`/`tags`/`--force-with-lease`）、`merge`、`reset`（`soft`/`mixed`/`hard`），防止 AI 误清未提交代码或擅自推送。
- **中文监控与引导更新 (`server.py`, `tray_app.py`)**：新增 `Git 版本控制` 中文服务模块与 22 项动作汉化标签，更新 `INSTRUCTIONS` 引导优先使用 `win_git`。

---

## [v0.2.17] - 2026-12-10

### Antigravity 体验对齐版（单轮并发高效流水线 + 桌面协同原语）
- **4 大现有工具批量并发强化 (`server.py`, 0 新增工具)**：
  - `win_search`：新增 `queries` 并发多查询（`text` / `regex` / `glob` / 只读 `git` 白名单 `status`/`diff`/`log`/`show`/`branch`/`rev-parse`）、`mode="content"|"files"|"count"` 与 `sort_by="path"|"mtime"`。
  - `win_outline`：新增 `paths` 支持一次批量输出最多 20 个文件结构大纲。
  - `win_edit`：新增 `files` 原子多文件批量编辑、`dry_run=True` 预演、`diff=True` 紧凑 `+-2` 行 diff 与 `verify` 失败时整批文件自动回滚。
  - `win_exec`：新增 `commands` 并发多命令检查（每条独立走 `_prepare_exec_plan` 安全门禁），配合 `compact=True` 输出聚合摘要。
- **3 个高频协同新工具 (`server.py`, 工具总数 18 → 21)**：
  - `win_fs`：受 `_safe_path` 与 `writes_paused` 保护的 `mkdir` / `move` / `copy` / `delete`（默认 `SHFileOperationW` 移入 Windows 回收站）。
  - `win_clipboard`：Windows 剪贴板读写（只读 L0 免审批，写入受 `writes_paused` 与 L0 门禁）。
  - `win_fetch`：只读 `GET`/`HEAD` 本机端口探活（绕过代理直连 `127.0.0.1`/`localhost`）与网页转干净 Markdown（拦截 `169.254.0.0/16` 元数据地址及重定向 SSRF）。
- **系统观测与气泡提醒 (`server.py`, `desktop_remote.py`)**：
  - `win_sysinfo` 新增 `service_filter`（Windows 服务状态）与 `event_log_minutes`（近期系统 Error 事件）；`win_ui_act` 新增 `action="notify"` 发送桌面 Toast 气泡提醒。

---

## [v0.2.16] - 2026-12-10

### 性能、零闪烁刷新与默认连接归并
- **本地 1 秒单调时钟倒计时 (`tray_app.py`)**：L3 临时租约、桌面遥控租约及卡片「最近活动 / 执行中耗时」统一锚定至 `time.monotonic()`，窗口可见时每秒本地平滑刷新，消除 4 秒跳变与系统校时负值风险。
- **活跃连接零闪烁原地复用 (`tray_app.py`)**：移除 `ago_sec // 5` 全量销毁重建触发器，按 `group_key` 复用卡片容器与顺序重排；每张卡预分配 6 个服务药丸槽位与 6 个最近命令 `CTkLabel` 槽位，统一通过 `grid()` / `grid_remove()` 与脏检查原地更新，并新增「复制记录」按钮。
- **轮询降载与 `ETag 304` 增量同步 (`server.py` + `tray_app.py`)**：`/_internal/clients` 基于 `(_CLIENTS_VERSION, status_sig, writes_paused, checkpoint_count)` 生成弱 `ETag`，无变化直接返回 `304 Not Modified`；合并 `/health` 探测、`config.json` 按 `st_mtime_ns` 缓存、`cloudflared` 缓存 `psutil.Process`（校验进程名与 `create_time` 防 PID 复用）。
- **默认连接 UA 大类归并 (`server.py`)**：`_build_clients_snapshot()` 视图层将未带 `/a/<account>` 的 `Google` / `Gemini*` / 空 UA 无状态连接（含 `initialize`、`tools/call` 与 0 调用探测）归并至单一 `default:gemini` 卡片，并在流水行透传短会话标签 `[#<sid>]`；绑定账号后引导改用 `/a/<账号>/mcp` 实现多账号隔离。

---

## [v0.2.15] - 2026-12-10

### 坐标级识图兜底、自动快照回滚与红队安全加固
- **坐标级 WinRT 离线 OCR & 视觉代看 (`vision_helper.py`, `server.py`, `tray_app.py`)**：为 `win_read_image`、`win_ui_screen` 与 `win_adb(action="screen")` 增加默认离线 WinRT OCR（按词水平间隙切分并排按钮坐标并脱敏密钥），支持一键预设切换 Ollama / LM Studio 或 Gemini 视觉模型兜底。
- **自动文件快照与内联验证回滚 (`checkpoints.py`, `server.py`, `tray_app.py`)**：`win_edit` / `win_write` 修改前自动保存 `.checkpoints/` 快照（保留 UTF-8 BOM 与局部 CRLF/LF，含 SHA-256 并发冲突保护），新增 `win_checkpoints` 工具与控制台「文件撤回 / 快照」弹窗；`win_edit` 支持单轮 `verify` 预检与失败自动回滚。
- **全局写入冻结开关 (`writes_paused`)**：控制台状态条与托盘菜单新增「暂停写入 / 已冻结写入」原子切换开关与橙红托盘指示点。
- **日志压缩、纯 `sleep` 拦截与事件驱动等待 (`log_compactor.py`, `server.py`)**：`win_exec` / `win_run_python` 支持 `compact=True` 多框架日志压缩，拦截纯空等 `sleep` 命令；`win_task_status` 支持 `wait_sec` 条件变量即时唤醒与单调字节游标 `offset`。
- **红队安全与托盘细节修复**：`_safe_path` 拦截 NTFS ADS、尾随点空格、`.ssh`/`.env*`/`*.pem` 等敏感路径（放行安全模板）及 `ALLOWED_ROOT` 内符号链接逃逸；修复 `pystray` 初始化圆点竞态与 `CTkEntry` 空框 `placeholder_text` 丢失。

---

## [v0.2.14] - 2026-12-08

### 品牌 Logo 与用户操作手册
- **Windows 任务栏/标题栏/状态栏 Logo**：完善 `Win32 WM_SETICON` 与主窗体图标绑定，强化状态栏与托盘品牌识别度。
- **保姆级中文交互操作手册 (`docs/manual/`)**：新增并编译离线零外链 `docs/manual.html`（含认识界面、Cloudflare Tunnel / Tailscale Funnel 注册接入、单/多 Gemini 账号配置、安全开关、高频场景与排障），顶部与托盘「操作手册」按钮直达。

---

## [v0.2.13] - 2026-12-08

### 按 Gemini 账号分组监控与中文动作流水
- **账号级连接聚合 (`server.py`, `tray_app.py`)**：支持 `/s/<token>/a/<account>/t/<task>/mcp` 专属 URL，按 Gemini 账号聚合在线状态、已用中文服务模块（文件读写 / 命令脚本 / 手机调试 / 桌面遥控）、实时执行动作与最近命令流水。
- **老连接别名绑定与错误检测**：支持在面板对已有连接一键「绑定账号」并持久化至 `config.json`；识别 MCP JSON-RPC 工具返回内容中的真实业务错误状态（`ok=False`）。

---

## [v0.2.12] - 2026-12-08

### 多客户端归因加固与完整在线/离线 Wiki
- **多客户端归因与错误处理加固**：完善多客户端并发请求下的 `contextvars` 归因与只读安全查询。
- **完整技术 Wiki (`docs/` + `scripts/build_wiki_html.py`)**：补全架构、安全模型、桌面遥控、工具参考与故障排查文档，并生成自包含离线 `docs/wiki.html`。

---

## [v0.2.11] - 2026-12-08

### 多客户端实时连接追踪与「活跃连接」页签
- **MCP 连接与在途调用追踪 (`server.py`)**：ASGI 中间件实时追踪活跃/空闲/离线会话、在途工具调用与后台任务，新增 `/_internal/clients` 严格本机回环端点（遇代理头返回 `403`）。
- **四页签控制台 (`tray_app.py`)**：新增「活跃连接」实时监控页签与顶部在线账号胶囊按钮。

---

## [v0.2.10] - 2026-12-08

### 无窗口日志崩溃修复、5MB 轮转与 O(1) 尾部读取
- **修复 `pythonw.exe` 无控制台 `NoneType` 日志崩溃 (`server.py`)**：在导入 `mcp`/`uvicorn` 前将 `None` 的 `stdout`/`stderr` 重定向至 `os.devnull`，确保 `RotatingFileHandler` 正常写入与 5MB 自动轮转。
- **日志脱敏与 O(1) 尾部读取 (`tray_app.py`)**：恢复脱敏后的 `INFO` 服务日志并过滤 `/health` 噪音；实时日志页采用尾部 64KB `seek` 读取，避免大日志卡顿界面。

---

## [v0.2.9] - 2026-12-07

### L2 ADB/su 安全门禁与 ZIP 流式限额加固
- **L2 `adb` 与 `su` 防护**：收紧 L2 白名单下 `win_adb` 参数与敏感子命令门禁。
- **流式 ZIP 读取上限 & Observe 目标解析**：限制大体积压缩包读取内存占用，完善桌面遥控 `Observe` 窗口定位与托盘 UI 细节。

---

## [v0.2.8] - 2026-12-07

### Android ADB 桥接、工作区图像读取与 ZIP 诊断
- **Android ADB 桥接 (`adb_bridge.py`, `win_adb`)**：支持设备列表、状态查看、`logcat`、`dumpsys`、UI 树抓取、截屏及受安全档位约束的交互控制。
- **工作区图像读取与 ZIP 诊断 (`win_read_image`, `win_list`/`win_read`)**：支持任意工作区图片裁剪压缩读取，以及 `.zip`/`.apk`/归档包目录与文件直读。

---

## [v0.2.7] - 2026-12-07

### Cua 风格 UIA 后台原语与双轨桌面遥控增强
- **UIA 后台控制原语 (`desktop_remote.py`)**：增强 Windows UI Automation `Invoke`/`ValuePattern`/`SelectionItem` 等后台直达模式，补充 `PrintWindow` 后台窗口截图与 `PostMessage` 回退路径。
- **意图审计记录**：为桌面遥控操作增加结构化审计字段。

---

## [v0.2.6] - 2026-12-07

### 隧道启动 DNS 就绪探测与托盘断线自愈
- **启动 DNS 就绪探测与退避重试 (`start-all.ps1`)**：启动 `cloudflared` 后主动校验本地端口与公网域名 DNS/HTTPS 连通性。
- **托盘限频自愈 (`tray_app.py`)**：MCP 在线但 `cloudflared` 意外掉线时，以 60 秒冷却窗口自动后台拉起恢复。

---

## [v0.2.5] - 2026-12-06

### 性能调优、品牌图标与三页签 UI 重构
- **托盘空载 CPU 降耗**：移除周期性 `schtasks.exe` 轮询，缓存图标与进程探测，窗口隐藏时降频至 12 秒，日志按 `(size, mtime_ns)` 增量刷新。
- **品牌图标 (`generate_icons.py`)**：生成多分辨率 `assets/wincontrol.ico` / `.png` 并绑定至窗体与托盘状态徽标。
- **三页签界面重构**：分离「控制台与权限 / 连接与安全设置 / 实时日志」，支持目录浏览器、`L2` 勾选与冷/热配置保存提示。

---

## [v0.2.4] - 2026-12-06

### L1 只读探测白名单扩展与安全链校验
- 扩展 L1 沙箱模式下免弹窗自动放行的只读诊断命令（如 `git status/log/diff`、`rg`、版本探测），并支持经严格语法校验的分号只读命令链。

---

## [v0.2.3] - 2026-12-06

### 双轨混合桌面遥控 (Remote)
- 新增 `win_ui_inspect`、`win_ui_screen`、`win_ui_act` 工具及三态开关（`Off` / `Observe` / `Control`）、15 分钟遥控租约与桌面急停开关。

---

## [v0.2.2] - 2026-12-06

### 安全门禁加固与隐藏根窗体审批修复
- 收紧 L1/L2 命令参数拦截与 `BASE_DIR` 目录隔离，修复托盘主窗体隐藏时 30 秒审批弹窗无法置顶显示的问题。

---

## [v0.2.1] - 2026-12-06

### PDF/Office 解析、HMAC 安全传档与 L1 只读自动放行
- 支持 `.pdf`/`.docx`/`.xlsx` 结构化大纲与分页读取，新增 `win_create_transfer_url` HMAC 签名临时下载通道及 L1 安全只读命令免审批直通。

---

## [v0.2.0] - 2026-12-06

### L0–L3 安全档位、定时租约、桌面审批弹窗与原生托盘
- 引入 L0–L3 四级安全权限体系、L3 15/30 分钟定时租约自动回落、30 秒桌面交互审批弹窗与 `tray_app.py` 原生控制台。

---

## [v0.1.0] - 2026-12-06

### 安全基线加固与核心性能工具链
- 新增只读模式、输出密钥脱敏、认证失败速率封禁、CSRF/Host 校验；集成内置 `ripgrep` 搜索（`win_search`）、原子多处编辑（`win_edit`）、`win_run_python` 与 ANSI 清洗。

---

## [v0.0.2] - 2026-12-06

### WMI 脱钩静默启动与路径 Token 鉴权
- 实现无黑框 WMI 脱钩后台启动、非阻塞管理面板、绕过系统代理与 `/s/<token>/mcp` URL 路径鉴权。

---

## [v0.0.1] - 2026-12-06

### Initial Release
- 初始版本：基于 Streamable HTTP + Cloudflare Tunnel 的 Windows MCP 基础服务。
