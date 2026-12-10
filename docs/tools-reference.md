# 05. MCP 工具参考手册

> [← 上一章：多客户端连接监控指南](multi-client-monitor.md) · [返回总目录](README.md) · [下一章：日常运维、日志与排障 FAQ →](operations-and-troubleshooting.md)

---

`WinControl_MCP` 共暴露 **18 个精心设计的 MCP 工具**，围绕 **低 Token 消耗**、**安全可控** 与 **高信噪比输出** 优化。以下按功能域逐一列出完整签名、权限门槛与推荐用法。

---

## 一、工作区浏览、搜索与读取（只读类 · L0 起可用）

### 1. `win_list`
列出目录结构（支持自动折叠超过 25 个文件的叶子目录，防止撑爆模型上下文）。
- **参数**：`path="."`, `depth=1` (1–4), `dirs_only=False`, `pattern=""`, `sort_by="mtime"` (`"mtime"` | `"name"`), `limit=60` (1–150)
- **推荐用法**：新任务启动时先调 `win_list(depth=1)` 快速摸清目录结构。

### 2. `win_search`
在工作区内搜索关键字或正则表达式（优先调用内置 `bin/rg.exe`，缺失时回退 Python；自动跳过二进制文件与忽略目录，每文件最多 3 条，结果自动脱敏）。
- **参数**：`query`, `path="."`, `glob=""`, `case_sensitive=True`, `regex=False`, `max_results=25` (1–50)

### 3. `win_outline`
提取文件体积、行数/页数与结构大纲，支持 `.py` (AST 类/函数行号)、`.md` (标题)、`.ps1/.js/.ts/.jsx/.tsx` (函数/类)、`.json` (顶层键)、`.pdf` (每页首行)、`.docx` (标题段落)、`.xlsx` (工作表行列数)。
- **参数**：`path`
- **推荐用法**：阅读超过 100 行的代码或长文档前，先调 `win_outline` 定位精确行号，再按需切片读取。

### 4. `win_read`
分页/切片读取文本、Office 文档、PDF 或 `.zip` 诊断包（单次输出受 `max_output_chars` 上限保护）。
- **参数**：`path`, `start_line=1`, `end_line=100` (单次最多 250 行), `page_start=1`, `page_end=3` (PDF 最多 10 页), `archive_entry=""`
- **`.zip` 专属能力**：
  - 不传 `archive_entry`：列出压缩包内最多 200 个文件清单及体积；
  - 传入 `archive_entry="logs/app.log"`：流式解压读取包内文本日志（带 10 MB 压缩炸弹防线），支持 `start_line`/`end_line`。

### 5. `win_read_batch`
一次调用批量读取最多 **8 个文件片段**，大幅减少往返 RTT（总输出预算 12,000 字符）。
- **参数**：`items=[{"path": "a.py", "start_line": 1, "end_line": 60}, ...]`

### 6. `win_read_image`
读取工作区本地图片（`.png/.jpg/.jpeg/.webp/.bmp/.gif`），支持像素区域裁剪与高质量缩放压缩，返回多模态 `ImageContent` 并按配置附带 **Windows 原生离线 OCR** 或可选 **Vision API** 文字描述。
- **参数**：`path`, `max_width=1280` (200–1920), `quality=75` (40–92), `fmt="jpeg"` (`"jpeg"` | `"png"`), `crop=""` (`"x1,y1,x2,y2"`), `ocr=None` (`True`/`False`/`None`), `vision_question=""`
- **推荐用法**：先低分辨率看全图，需要辨认局部小字时再用 `crop="x1,y1,x2,y2"` 放大局部细节。

### 7. `win_create_transfer_url`
为工作区文件生成带有效期的 **HMAC-SHA256 签名下载 URL**（供下载 PDF、大图、压缩包等二进制文件）。
- **参数**：`path`, `ttl_sec=300` (30–3600)
- **返回**：`url=<public_url>/transfer?token=...`、`expires_in`、`size`

---

## 二、工作区写入与局部编辑（写入类 · L1 起直通，L0 需审批）

### 8. `win_edit`
精确文本替换，支持**单处替换**或**原子多段替换（`edits`）**：局部适配 CRLF/LF 并保留原文件 UTF-8 BOM、修改前自动留存快照、失配时附带 `difflib` 最相近行号提示；支持单轮 **内联验证（`verify`）+ 失败自动回滚（`rollback_on_fail`）+ 日志智能压缩**（修改前先做权限预检与合并单次审批）。
- **参数**：`path`, `target=""`, `replacement=""`, `replace_all=False`, `edits=[{"target": "...", "replacement": "..."}]`, `verify=""`, `verify_cwd=""`, `verify_timeout_sec=25`, `rollback_on_fail=False`, `compact=True`

### 9. `win_write`
创建、覆盖或追加 UTF-8 文件（自动留存修改前快照，覆盖时保留原有 CRLF/BOM；已存在文件默认拒绝覆盖，需显式传 `overwrite=True` 或 `append=True`）。
- **参数**：`path`, `content`, `overwrite=False`, `append=False`

### 10. `win_checkpoints` *(v0.2.15 新增)*
查询、对比 Diff 或回滚 `win_edit` / `win_write` 生成的自动文件快照（还原受 `writes_paused`、当前白名单路径复检及 SHA-256 并发修改守卫保护）。
- **参数**：`action="list"` (`"list"` | `"diff"` | `"restore"`), `checkpoint_id=""`, `path=""`, `limit=20`, `force=False`

---

## 三、命令、脚本与系统观测

### 11. `win_exec`
执行受控命令（强制 UTF-8 编码、清洗 ANSI/进度条、密钥脱敏、自动拦截无意义的纯 `sleep` 空等命令；支持 `compact=True` 框架感知日志压缩；超时自动转后台）。
- **参数**：`command`, `cwd="."`, `timeout_sec=20` (1–`max_sync_timeout_sec`), `compact=False`
- **权限**：受 `writes_paused` 熔断；L1 自动放行纯只读白名单命令；L2 放行 `l2_allowlist` 安全命令；其余触发 30s 桌面审批；L3 直通（毁灭性命令始终拦截）。

### 12. `win_run_python`
执行多行 Python 3 脚本（自动写入 `.logs/_py_*.py` 执行并在结束后清理；支持 `compact=True`；超时自动转后台）。
- **参数**：`code`, `cwd="."`, `timeout_sec=20`, `compact=False`
- **权限**：受 `writes_paused` 熔断；L3 直通；L0/L1/L2 触发 30s 桌面审批。

### 13. `win_task_status`
管理后台异步任务，支持 **事件驱动长等待（`wait_sec` 0–20s，退出或新输出瞬间唤醒）** 与 **严格单调字节游标（`offset >= 0`，含 UTF-8 尾字节保护）**。
- **参数**：`task_id=""`, `action="list"` (`"list"` | `"status"` | `"kill"`), `tail_lines=50` (5–200), `wait_sec=0` (0–20), `offset=-1`, `compact=False`
- **权限**：`list`/`status` 只读；`kill` 受 `writes_paused` 熔断且需 L2 及以上档位（调用 `taskkill /PID <pid> /T /F` 终止整棵进程树）。

### 14. `win_sysinfo`
快速获取主机 CPU、内存、各磁盘剩余空间、按内存排序的 Top 进程（支持名称过滤）以及可选的监听 TCP 端口列表，同时回报当前权限档位、`rg` 与 `adb` 可用状态。
- **参数**：`include_ports=False`, `process_filter=""`

---

## 四、双轨桌面遥控（独立受 `ui_remote_mode` 控制）

### 15. `win_ui_inspect`
低 Token 首选桌面探测工具：枚举可见窗口列表，或抓取指定窗口的 UIAutomation (UIA) 控件树并分配短期元素 ID（`e1`, `e2`, ...）及支持的后台 Pattern（`invoke`/`toggle`/`value` 等）。
- **参数**：`mode="windows"` (`"windows"` | `"tree"`), `hwnd=0`, `title_contains=""`, `max_depth=3`, `limit=60`
- **权限**：需 `Observe` 或 `Control`。

### 16. `win_ui_screen`
按需截取桌面或指定窗口图像（`auto` 模式下优先后台 `PrintWindow`），返回坐标元信息 + `capture_id` + **Word 间隙切分的坐标级 OCR（`image` 坐标系）** + `ImageContent`。
- **参数**：`hwnd=0`, `title_contains=""`, `max_width=1280`, `quality=75`, `fmt="jpeg"`, `save_path=""`, `capture_mode="auto"`, `ocr=None`, `vision_question=""`
- **权限**：需 `Observe` 或 `Control`。

### 17. `win_ui_act`
执行桌面 UI 动作。在 `mode="auto"` 或 `"background"` 下优先通过 UIA Pattern 或 `PostMessageW` 静默操作目标窗口，**不抢占用户鼠标与焦点**；仅在必要时回退前台 `SendInput`。
- **参数**：
  - `action`：`focus` | `click` | `double_click` | `right_click` | `move` | `scroll` | `type` | `set_value` | `uia_invoke` | `hotkey`
  - 定位：`hwnd`, `title_contains`, `element_id` (推荐), `uia_name`, 或坐标 `x`, `y` + `coord_space` (`"screen"` | `"image"` | `"norm1000"`) + `capture_id`
  - 行为：`mode="auto"` (`"auto"` | `"background"` | `"foreground"`), `intent=""` (审计意图说明), `text=""`, `keys=""`, `delta=0`
- **权限**：`Observe` 每次触发 30s 审批弹窗；`Control` 租约期间直通；L0 强制禁止。

---

## 五、Android ADB 桥接

### 18. `win_adb`
安全封装的 Android 设备调试桥，分为**只读动作**与**受控动作**：
- **只读动作（L0 起直通）**：
  - `devices`：列出已连接设备（`-l`）
  - `logcat`：导出最近日志（自动强制 `-d`，禁止 `-c` 清空日志）
  - `dumpsys` / `getprop`：读取系统服务状态与属性
  - `ui_tree`：通过 `uiautomator dump` 提取精简 XML 控件树与中心坐标
  - `screen`：截取手机屏幕并压缩返回 `ImageContent`，并自动附带换算回手机真实像素坐标的坐标级 OCR 文本
- **受控动作（受 `writes_paused` 熔断；L0 禁止；L1 需审批；L2 需 `adb` 在白名单且拦截 `su`；L3 直通）**：
  - `tap`、`swipe`、`keyevent`、`text`：模拟触控与输入
  - `pull` / `push` / `install`：在受控 `allowed_roots` 与设备间传输文件或安装 APK
  - `shell`：执行受控设备命令（硬拦截 `rm -rf /`、`dd` 写分区、`reboot bootloader` 等毁灭命令）
- **参数**：`action`, `serial=""`, `args=""`, `local_path=""`, `remote_path=""`, `max_width=1080`, `quality=75`, `timeout_sec=20`, `ocr=None`, `vision_question=""`

---

> [← 上一章：多客户端连接监控指南](multi-client-monitor.md) · [返回总目录](README.md) · [下一章：日常运维、日志与排障 FAQ →](operations-and-troubleshooting.md)
