# browser-agent

> **给 AI 代理装上真实浏览器的「手和眼」——感知优先、selector 兜底的本地 Playwright 微服务。**

[English](README.en.md)

[![CI](https://github.com/Howie-Hoo/browser-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/Howie-Hoo/browser-agent/actions/workflows/ci.yml)

Windows / macOS / Linux 同一套代码，由 CI 在三个平台真实执行单测与 E2E。

## 为什么用它

- **模型没有视觉 / 没有 computer-use 也能操作网页。** 感知层把页面翻译成结构化文本（无障碍语义树、页面摘要、表单结构分析），不需要截图视觉理解、不需要官方 computer-use 能力——任何能发 HTTP 请求或跑 shell 命令的模型，都能操作真实浏览器。
- **有 computer-use 也未必该用。** 截图 + 坐标点击的循环每步把整页截图塞进上下文，慢且贵；文本化感知信息密度高得多，页面改版也不影响语义定位——表单、导航、校验类任务用结构化操作更稳更省。
- **终端里的编码代理原生没有浏览器。** Claude Code / Cursor 这类 agent 改完前端代码后，只能靠测试断言间接确认。本服务让它们直接打开真实页面验证 SPA 渲染、cookie、登录态与 JS 报错。
- **selector 太脆。** 语义点击 `find_and_act`（用自然语言描述目标，无需 selector）+ 点击超时自动文字模糊匹配自愈，页面改版不至于全线失效。
- **每次测试冷启动浏览器太慢。** 服务常驻：单 Chromium 实例全程复用，多任务各占隔离 context，跨会话命令批**真并行**（同会话内串行保序），空闲自动回收内存。
- **登录态反复造。** 两条路：命名 profile 把登录态（cookies + localStorage + 判定规则）落盘复用，跨重启恢复、多账号互不污染；或 **attach 模式**直接附着你的日常浏览器（Chrome / Edge / Brave / Arc…任意 Chromium 内核），登录态免费、指纹真实。
- **每个站点都从零摸索。** 站点经验按域名积累（URL 模式、平台特征、已知陷阱；任务成功后用 `write_site` 记下，下次 `read_site` 取用），跨会话复用。

设计哲学：**工具负责感知，AI 负责决策。**（操作哲学 / tradeoff 见 [SKILL.md](SKILL.md)）

## 工作方式

```
AI 代理（Claude Code / Cursor / 任意程序）
   │  JSON 命令批（HTTP）
   ▼
BrowserAgentClient（CLI / Python API，自动拉起服务 + 健康检查）
   ▼
browser-agent 服务（aiohttp 常驻：资源预检 / 会话级并行调度 / 空闲回收）
   │
   ├─ managed 模式：单 Chromium 实例复用
   │    ├─ session A ─ context 隔离（cookie / localStorage 互不干扰）
   │    ├─ session B ─ context 隔离 + 认证 profile（登录态跨重启）
   │    └─ 底层永远可用：click / fill / eval_js / screenshot
   └─ attach 模式：CDP 附着用户日常浏览器
        ├─ context=user 会话 ─ 真实 profile，登录态免费
        ├─ context=isolated 会话 ─ incognito 隔离
        └─ 最小侵入：连接不开标签页；未经明确要求不碰用户标签页（明确要求可 adopt_tab 收养），只关自建标签页
```

**三层降级**——高层失败逐级回落，永远有路可走：

```
语义层（首选）：get_a11y_tree / find_and_act / form_analyze / detect_captcha
     ↓ 失败 → ai_hint 告知降级方式
结构层（备用）：get_interactive_elements / get_page_summary / extract
     ↓ 失败 → ai_hint 告知降级方式
底层精准（兜底）：click / fill / eval_js / screenshot（始终可用）
```

## 快速开始

```bash
pip install git+https://github.com/Howie-Hoo/browser-agent   # 或克隆仓库后 pip install .
playwright install chromium

# 启动服务（客户端自动管理，推荐）——返回成功 = 浏览器真正可用
browser-agent-client start --url=http://localhost:3000 --port=7788   # 默认有头；Linux 无显示环境自动无头
```

端口、地址、模式都可以只写在配置里（`~/.browser-agent/browser_agent.yaml`，见[配置](#配置)）：
没显式传的参数一律按配置解析。

**Python API：**

```python
from browser_agent.client import BrowserAgentClient

with BrowserAgentClient(base_url="http://localhost:3000") as client:
    report = client.run([
        {"action": "navigate", "url": "http://localhost:3000"},
        {"action": "detect_captcha"},                      # 登录/提交前探测验证码
        {"action": "form_analyze"},                        # 填表前分析表单结构
        {"action": "find_and_act", "description": "登录按钮", "act": "click"},   # 语义点击
        {"action": "watch_for_change", "timeout": 10000,   # 服务端条件监听，消除轮询
         "conditions": [{"type": "url_contains", "value": "/console"}]},
        {"action": "get_a11y_tree"},                       # 无障碍语义树（SPA 首选）
    ])
    print(report["summary"])
```

**CLI：** `status | start | run '<命令数组的JSON或文件路径>' | check <type> | reset | stop-session | sites [域名] | find-url [关键词…] | attach <目录|--discover|--probe 文件夹|--forget> | shutdown`；
另有 `browser-agent-cleanup [--port 端口] [--orphans-only]`（精确清理本服务登记在案的实例与进程树，绝不按进程名全局查杀）

```bash
browser-agent-client run '[{"action":"get_title"},{"action":"find_and_act","description":"登录按钮","act":"click"}]' --port=7788
# 标准输出 = POST /run 的应答（一份 JSON：每一步的 data / error / hint），与 Python API 的返回值同形
# （只是失败截图换成落盘路径 hint.screenshot_path）；
# 起服务、摘要、报告路径这些过程信息在标准错误上。check 同理
```

全部 92 条命令（另有 `loop` / `multi_page_batch` 两条批级宏指令）与 HTTP 端点清单见 [docs/command-reference.md](docs/command-reference.md)；更多安装方式（插件通道 / 一句话让 AI 代装）见[安装与接入](#安装与接入)。

**附着日常浏览器（attach 模式）：**

```bash
playwright install chromium   # 仅 managed 模式需要；attach 模式复用现有浏览器，无需下载
browser-agent-client attach --discover                 # 列出本机浏览器与远程调试开关状态
browser-agent-client attach "$HOME/Library/Application Support/Google/Chrome"
```

前置：在目标浏览器打开 `chrome://inspect/#remote-debugging` 勾选
"Allow remote debugging for this browser instance"（可能需重启浏览器）。

**检索本地浏览器资源**（书签/历史；内部系统、之前看过的页面——无需服务在运行）：

```bash
browser-agent-client find-url 财务 平台                  # 多词 AND，匹配标题+URL
browser-agent-client find-url --since 7d --sort visits   # 最近一周高频访问的网站
```

## 核心能力

| 能力 | 说明 |
| --- | --- |
| 三层感知降级 | 语义层 → 结构层 → 底层精准操作，失败自动建议降级路径 |
| 单实例多会话·真并行 | 一个浏览器、N 个隔离 context；**跨会话命令批真并行**（contextvar 标签上下文隔离操作目标页），同会话内串行保序（`BROWSER_AGENT_QUEUE_TIMEOUT` 防堆积）；全空闲超时自动回收 |
| attach 日常浏览器 | CDP 附着用户日常浏览器（任意 Chromium 内核）：登录态免费、指纹真实、自动禁用 stealth；最小侵入契约（连接不开标签页；未经明确要求不碰用户标签页，明确要求可 `adopt_tab` 收养 / 不清用户 storage / 不抢自建页焦点）；不扫固定端口、目标不可用硬错不静默换浏览器，运行中不换目标（进程级 pin，大小写不敏感卷归一）；失败四分类（未开启/端口不在监听/无权读/文件损坏）各配处理步骤，浏览器没开时 agent 先代开再重试；授权等待有可见提示；清单外浏览器经 `attach --probe` 受控探测 |
| 认证会话 profile | 命名登录态落盘（Playwright storageState + 判定规则三型：`url_pattern` / `js` / `cookie_exists`）；`ensure_auth` 有效即复用、失效即按登录命令序列重登；多账号隔离；凭证只落文件不进日志 |
| 站点经验积累 | 按域名存储操作经验（平台特征 / 有效模式 / 已知陷阱，带日期）；navigate 自动提示已有经验；`read_site` / `write_site` 命令内闭环；跨会话复用 |
| 本地浏览器资源检索 | `find-url` / `search_local`：从本机浏览器**书签+历史**检索 URL（公网搜不到的内部系统、之前看过的页面）；多浏览器多 profile、时间窗/频度排序；纯本地只读 |
| 用户数据外置 | profiles / 站点经验 / 状态 / 下载全在 `~/.browser-agent/`，pip 升级重装不丢；还留在旧位置的数据在服务第一次访问数据目录时自动搬过来（只复制、不覆盖） |
| 配置同源且严格 | client 与 server 共用同一份配置解析：优先级为显式给出 > 环境变量 > 配置文件 > 上次 attach 记住的选择 > 默认值；键名与类型严格校验，写错了启动即报错并指出哪一项（不悄悄退回默认值）；配置里的端口 / 地址 / 模式经 client 启动照样生效 |
| `start` 的成功标准 | `start` 在两种模式下都以「浏览器真正可用」为准：managed 下 Chromium 起不来即失败，原因即时带出（也在 `/status` 的 `browser_error` 里）；服务进程启动即退出（端口被占、配置有误）时立刻带出退出码与服务日志末尾，不空等启动窗口 |
| Chromium 沙箱 | managed 模式默认开启；以 root 运行时自动关闭，环境不支持时降级并记入 `/status` 的 `sandbox` |
| 资源预检 fail-fast | 启动前查内存（宿主与 cgroup v2 取较小者），低于 `BROWSER_AGENT_MIN_FREE_MB` 拒绝拉起，防低配机器被 Chromium 压垮（attach 模式跳过）；可用内存按平台原生读取——Linux `/proc/meminfo`、macOS `vm_stat`、Windows `GlobalMemoryStatusEx`，不依赖额外安装 |
| AI 友好细节 | 恒返 200 + `ok` 字段（协议级拒绝 400/403/415/409 除外）、失败自动截图 + possible_cause、导航自动附页面摘要 + 站点经验提示、裁剪/JPEG 截图省 token、stealth 防指纹、CLI 退出码 0/1/2（1=硬失败或命令行用法有误，2=需用户动作或配置有误）、stdout / stderr 统一 UTF-8 |
| HTTP 入口校验 | 绑 127.0.0.1 之外再加四道门：回环 Host 白名单、拒绝带浏览器 Origin 的请求、带 body 必须 application/json、请求体按端点校验字段（未知字段 / 类型不对 / 缺必填 → 400 并指明字段）——任意网页无法跨站驱动本机服务（防 CSRF / DNS rebinding），坏请求体到不了业务层 |
| 下载落点安全 | 页面给的文件名不可信：清洗后落在 `~/.browser-agent/downloads/` 内，同名不覆盖，路径不可能越出该目录 |
| 全生命周期日志 | `~/.browser-agent/logs/server-<端口>.log`（每个实例一份，2MB×7 滚动）：启动、浏览器连接、会话、命令批、空闲回收、关停、来源拦截都记在这里；`/status` 的 `log_file` 带路径 |
| 实例记录与进程清理 | 每个服务实例在 `~/.browser-agent/run/<端口>.json` 记下 pid、端口、实例 id 与它拉起的浏览器树身份（driver pid / 浏览器 pid / 本次启动独有的 user-data-dir）——同机多实例各写各的，互不覆盖；端口被占就不启动。**谁拉起谁清理**：浏览器一拉起就登记，关闭没关干净、服务退出、同端口新实例启动时都按登记回收残留；关浏览器限时，driver 挂死也不会把服务卡在维护态。`browser-agent-cleanup [--port 端口]` 只认这些记录：身份三重核对（实例记录 → HTTP 身份 → 命令行）后优雅关停 → 进程树终止 → 强杀兜底（Windows 为 `taskkill /T`）。不带 `--port` 时看全部记录：目标 = 配置端口上的实例，其余已死实例的残留一并回收；带 `--port N` 只看那一条记录，别的端口都不碰；`--orphans-only` 绝不关停在运行的服务。别的项目残留的 Playwright 再像也不碰——绝不按进程名全局查杀 |

profile 接入两步法与格式定义见 [SKILL.md](SKILL.md)「认证会话管理」。

## 安装与接入

适用于**任何**能执行命令或发 HTTP 请求的 AI 代理——Claude Code、Cursor、Codex、自研 agent 均可。三种方式任选其一：

### 方式一：一句话让 AI 自己装（推荐）

把下面这行原样复制给你的 agent，它会按本仓库文档自动完成依赖安装与 SKILL.md 接入：

```text
帮我安装这个 skill：https://github.com/Howie-Hoo/browser-agent
```

### 方式二：Claude Code 插件一键安装

偏好确定性命令的 Claude Code 用户，可用官方插件通道一行装上：

```text
/plugin install browser-agent --marketplace Howie-Hoo/browser-agent
```

### 方式三：手动安装（所有 agent 通用，无需克隆仓库）

```bash
pip install git+https://github.com/Howie-Hoo/browser-agent && playwright install chromium
```

手动安装后，把仓库根的 [SKILL.md](SKILL.md)——AI 操作手册（降级层级、标准流程、会话模型、约束）——接入 agent 的项目规则文件（CLAUDE.md / AGENTS.md / 系统提示词均可）。

任一方式完成后，用 `browser-agent-client status` 确认服务在位。

## 配置

从 `config.example.yaml` 复制一份改名 `browser_agent.yaml`，放到 `~/.browser-agent/`（安装后的全局位置：在任何目录启动服务都读得到；源码直跑也可放仓库根），或用 `BROWSER_AGENT_CONFIG` 指定路径。

- **优先级**（高 → 低）：命令行 / Python API 显式给出的值 > 环境变量（`BROWSER_AGENT_MODE` / `BROWSER_AGENT_ATTACH_DIR` / `BROWSER_AGENT_CDP_ENDPOINT`）> 配置文件 > 上次 `attach` 记住的选择 > 默认值。client 只把显式给出的参数下发给服务端，没给的按这套规则解析——端口、地址、模式都可以只写在配置里。
- **严格校验**：只认 `config.example.yaml` 里那些键；键名写错、类型不对、取值越界，server 与 client 启动即退出码 2 并指出哪一项，不会悄悄退回默认值。`base_url` 必须是带协议头的完整地址。
- **示例即默认值**：`config.example.yaml` 里每一项的取值就是代码默认值（有守卫测试保证两者一致）——照抄它与不配完全一样。
- **运行时旋钮只走环境变量**（下表）：排队与空闲超时、日志级别、报告目录、资源阈值随部署环境变，不进配置文件。

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `BROWSER_AGENT_MIN_FREE_MB` | 768 | 启动浏览器要求的最低可用内存（MB） |
| `BROWSER_AGENT_MAX_LOAD` | 不检查 | 1min loadavg 上限，超过拒绝启动 |
| `BROWSER_AGENT_QUEUE_TIMEOUT` | 600 | 同会话命令批排队等待上限（秒，0 = 不限；跨会话不排队，直接并行） |
| `BROWSER_AGENT_IDLE_SHUTDOWN_SEC` | 900 | 全会话空闲多久回收（秒，0 = 禁用，改动即时生效）：managed 关浏览器；attach 只关自建标签页、**连接保持**（断连需用户重新授权） |
| `BROWSER_AGENT_TAB_IDLE_SEC` | 1800 | 自建标签页空闲多久自动关闭（秒，0 = 禁用）；各会话 active 页、在途批会话名下的页除外；收养的用户标签页只取消注册、从不关页（它所在的批一结束就取消，这里的扫描是兜底）；批完成后事件驱动扫描 + 心跳兜底 |
| `BROWSER_AGENT_REPORT_DIR` | 仓库 temp/（安装后为当前目录 temp/） | 执行报告 / 截图 / 元素截图的输出目录（一律返回绝对路径） |
| `BROWSER_AGENT_LOG_LEVEL` | INFO | 服务全生命周期日志级别（DEBUG / INFO / WARNING / ERROR / CRITICAL；日志在 `~/.browser-agent/logs/server-<端口>.log`，每个实例一份） |
| `BROWSER_AGENT_CONFIG` | — | 配置文件路径覆盖 |
| `BROWSER_AGENT_HOME` | `~/.browser-agent` | 用户数据根目录（profiles / 站点经验 / 状态 / 下载） |
| `BROWSER_AGENT_MODE` | — | `attach` / `managed`；不设时：配置了（或上次 attach 记住了）附着目标就是 attach |
| `BROWSER_AGENT_ATTACH_READY_SEC` | 20 | attach 启动后等浏览器真正连上的窗口（秒）：期间打印授权弹窗提示；超时不杀服务，CLI 以退出码 2 告知需要用户动作 |
| `BROWSER_AGENT_CONNECT_TIMEOUT_MS` | 120000 | attach 连接 CDP 端点的超时（毫秒）——给足用户在浏览器里点「允许」的时间 |
| `BROWSER_AGENT_ATTACH_DIR` | — | attach：浏览器用户数据目录（优先于配置文件里的 `attach_dir` 与 attach.env 偏好） |
| `BROWSER_AGENT_CDP_ENDPOINT` | — | attach：显式 CDP 端点（高级） |

## 升级与数据迁移

用户数据（登录态 profile、站点经验、会话状态）全部落在
`~/.browser-agent/`，pip 升级 / 重装不丢。还留在旧位置（包目录的 `storage/`）的数据，
服务第一次访问数据目录时**自动搬过来**（只复制、不覆盖、不删除旧位置的文件）。
数据位置、核对迁移结果与手动搬运见 [docs/data-migration.md](docs/data-migration.md)。

## License

[MIT](LICENSE)
