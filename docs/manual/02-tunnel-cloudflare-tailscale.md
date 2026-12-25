# 二、打通公网连接（Cloudflare / Tailscale Funnel 保姆级教程）

> **v0.5.4 提示（新手首选内置向导）**：打开 **WinControl MCP 控制台 → 「系统设置」→「连接与密码」**，现在可以直接点选三选一内置向导（**Tailscale 免费永久地址** / **Cloudflare 10 秒临时体验** / **Cloudflare 域名全自动配置**），无需手工敲命令或去后台填表。若你是老用户或需要自行填写 `public_url` / `CF Tunnel Token`，点击页面中的 **「老配置 / 手动填写 ▸」** 即可保留原有方式。下方文档作为原理说明与手动兜底教程保留。

因为 Gemini Web 运行在 Google 的云端服务器上，而你的电脑在家里或公司的路由器后面，必须通过一条**加密公网通道**把本地 `8767` 端口安全地映射出去，Gemini 才能连上你。

**完全不需要公网 IP，也不用改路由器设置！** 下面两条完全免费的路线任选其一即可：

---

## 路线怎么选？一张表看明白

| 对比项 | 路线 A：Cloudflare Tunnel *(最推荐)* | 路线 B：Tailscale Funnel *(零域名首选)* |
| :--- | :--- | :--- |
| **是否需要自己买域名** | 需要 1 个域名（几元~几十元/年，托管到 Cloudflare） | **不需要任何域名**，官方免费送固定 HTTPS 网址 |
| **费用** | 免费套餐（0 元，不限流量） | 个人免费套餐（0 元） |
| **与 WinControl 集成度** | **深度内置**，填入 Token 后一键随程序自启与断线自愈 | 独立运行 Tailscale 客户端，1 条命令后台常驻 |
| **公网访问速度与稳定性** | 极佳（Cloudflare 全球边缘节点） | 良好（自动签发 HTTPS 证书） |
| **推荐人群** | 已经有域名，追求最省心开机全自动管理 | **没有域名**、想 5 分钟免费跑通体验 |

---

## 路线 A：Cloudflare Tunnel 手把手配置（推荐）

### 第 1 步：注册 Cloudflare 并托管域名
1. 打开 [dash.cloudflare.com](https://dash.cloudflare.com/) 注册并登录免费账号。
2. 如果还没有域名，可在阿里云 / 腾讯云 / Cloudflare Registrar / Spaceship 等平台买一个便宜后缀域名（如 `.xyz` / `.top` 等，首年通常几块钱）。
3. 在 Cloudflare 首页点击 **Add a site（添加站点）**，输入你的域名，选择 **Free（免费计划）**。
4. Cloudflare 会给出两个名称服务器地址（NS，例如 `xxx.ns.cloudflare.com`）；去你买域名的网站后台把 DNS 服务器改成这两个地址，等待几分钟生效（收到邮件提示 Active 即可）。

### 第 2 步：开通 Zero Trust 并创建隧道（免费）
1. 访问 Cloudflare Zero Trust 控制台：[one.dash.cloudflare.com](https://one.dash.cloudflare.com/)。
   - 首次进入可能会让你选套餐，选择 **Zero Trust Free（\$0/月）** 即可（有时需绑定 PayPal 或信用卡验证身份，但免费版不会扣费）。
2. 在左侧菜单依次点击：**Networks（网络） → Tunnels（隧道）**。
3. 点击 **Create a tunnel（创建隧道）** → 选择 **Cloudflared** → 点 **Next**。
4. 给隧道起个名字（例如 `my-win-pc`），点 **Save tunnel**。

### 第 3 步：复制 Tunnel Token 填进 WinControl
1. 进入「Install and run a connector」页面后，**不需要你手动下载安装**（WinControl 已经内置了 `cloudflared.exe`）。
2. 在页面展示的命令行中，找到 `--token` 后面那一长串字母数字（通常以 `eyJ...` 开头），把它完整复制下来。
3. 打开 **WinControl MCP 控制台** → 切换到 **「连接与安全设置」** → 粘贴到 **CF Tunnel Token** 输入框中。

### 第 4 步：绑定公网访问域名
1. 回到 Cloudflare 网页，点 **Next** 进入 **Public Hostname（公共主机名）** 设置（如果已保存，点隧道右侧 **Configure → Public Hostname → Add a public hostname**）：
   - **Subdomain（子域名）**：随便起一个，例如 `win`
   - **Domain（域名）**：下拉选中你刚才托管的域名（组合起来就是 `win.你的域名.com`）
   - **Service Type（类型）**：选择 **`HTTP`**（注意不是 HTTPS！）
   - **URL**：严格填写 **`127.0.0.1:8767`**
2. 点击 **Save hostname** 保存。

### 第 5 步：填入域名并启动验证
1. 回到 **WinControl MCP 控制台 → 「连接与安全设置」**。
2. 在 **公网域名根地址** 填入刚才绑定的完整地址（带 `https://`，末尾不要加 `/`），例如：
   ```text
   https://win.你的域名.com
   ```
3. 点击右下角 **「保存并重启」**。
4. 等待 5 秒左右，看到顶部状态栏显示：
   - **`MCP (8767): ● 在线`**（绿灯）
   - **`隧道: ● 已连接`**（绿灯）
5. 用手机或浏览器访问 `https://win.你的域名.com/health`，看到 `{"status":"ok","service":"WinControl_MCP"}` 就彻底打通了！

---

## 路线 B：Tailscale Funnel 零域名免费配置（无域名首选）

如果你不想买域名，也不想折腾 DNS，**Tailscale Funnel** 可以 5 分钟免费送你一个正式的 HTTPS 网址！

### 第 1 步：注册并安装 Tailscale
1. 访问 [tailscale.com](https://tailscale.com/)，点击 **Get started**，直接用 Google 或 GitHub 账号免费登录。
2. 下载安装 **Tailscale Windows 客户端**，安装完成后点击右下角 Tailscale 图标登录同一个账号。

### 第 2 步：在网页后台开启 HTTPS 与 Funnel
1. 打开 Tailscale 管理后台：[login.tailscale.com/admin/dns](https://login.tailscale.com/admin/dns)。
2. 确认开启 **MagicDNS**（默认已开）。
3. 往下滑到 **HTTPS Certificates**，点击 **Enable HTTPS** 开启自动证书。
4. 进入左侧 **Access Controls（访问控制）**，确认你的策略中包含 `funnel` 权限（新账号一般已默认支持；若执行命令时提示未开启 Funnel，直接点击命令输出里给你的确认链接一键启用即可）。

### 第 3 步：1 条命令开启公网映射
1. 在 Windows 开始菜单搜索 **PowerShell** 打开终端，运行下面这条命令：
   ```powershell
   tailscale funnel --bg 8767
   ```
   - `--bg` 表示后台常驻，关掉 PowerShell 窗口甚至重启电脑后都会自动保持开启！
2. 命令执行成功后，屏幕会输出一个类似下面的公网 HTTPS 地址（记下它）：
   ```text
   https://thinkbook.tail12345.ts.net/
   ```
3. 你随时可以用以下命令查看状态或关闭映射：
   ```powershell
   # 查看当前映射状态
   tailscale funnel status

   # 如需临时关闭公网映射
   tailscale funnel --bg off
   ```

### 第 4 步：填进 WinControl 控制台
1. 打开 **WinControl MCP 控制台 → 「连接与安全设置」**。
2. 在 **公网域名根地址** 填入刚才 Tailscale 给你的地址（去掉末尾的 `/`），例如：
   ```text
   https://thinkbook.tail12345.ts.net
   ```
3. **CF Tunnel Token** 保持空白即可，点击右下角 **「保存并重启」**。
4. 浏览器打开 `https://thinkbook.tail12345.ts.net/health`，看到 `{"status":"ok","service":"WinControl_MCP"}` 即代表大功告成！

> **使用 Tailscale Funnel 时的正常提示**：控制台顶部「隧道: ● 未连接」是专门检测 `cloudflared` 的状态指示，使用 Tailscale 时它显示黄色属于完全正常，只要左侧 **`MCP (8767): ● 在线`** 亮绿灯就能正常连接 Gemini！
