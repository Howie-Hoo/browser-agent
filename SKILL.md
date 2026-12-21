---
name: browser-agent
description: Python Playwright 浏览器操作代理：AI 驱动、语义感知、持久微服务架构，支持附着用户日常浏览器（登录态免费）与站点经验积累。涉及浏览器自动化、UI E2E、Playwright 驱动页面、认证会话 profile、操作外部网站时必须读。
---

# 浏览器代理技能 (Browser Agent Skill)

> **核心设计原则**：工具负责感知，AI 负责决策。本 skill 讲清 tradeoff 与技术事实，
> 怎么选由 AI 自己判断——不替你推理。
>
> **降级层级**（高层失败时逐级降级）：
>
> ```text
> 语义层（首选）：get_a11y_tree / find_and_act / form_analyze / detect_captcha
>      ↓ 失败 → ai_hint 告知降级方式
> 结构层（备用）：get_interactive_elements / get_page_summary / extract
>      ↓ 失败 → ai_hint 告知降级方式
> 底层精准（兜底）：click / fill / eval_js / screenshot（始终可用）
> ```

---

## 前置检查

启动或确认服务后，`GET /status`（或 `browser-agent-client status`）会输出：

- `browser_mode`：`managed`（自拉隔离 Chromium）/ `attach`（附着日常浏览器）
- `site_patterns`：**已积累的站点经验列表（域名 + 别名）**——用户提到某站点时
  **先 `read_site` 取先验**（平台特征 / 有效模式 / 已知陷阱）再选入口；入参可以
  是域名/URL，也可以是**用户原话**（「去小红书搜xx」能直接对上 `xiaohongshu.com`
  的经验——「URL 必须带 token、得从搜索进」这类先验恰恰决定入口怎么选）
- `browser_starting`：浏览器连接中（attach 时≈等待用户在浏览器点「允许」）
- `browser_error`：最近一次浏览器启动失败的**原因**（`null` = 没有失败在身）——浏览器
  起不来时先看它：没装浏览器 / 资源不足 / attach 目标不可用都在这里，不必翻日志
- `sandbox`：Chromium 沙箱状态（managed 模式）：`on` 开启 / `off` 用户或 root 关闭 /
  `degraded` 环境不支持、已降级为无沙箱运行（`reason` 带原因）
- `config_file`：生效的配置文件路径（空 = 全部默认值）
- `log_file`：服务全生命周期日志路径（排障先看这里）
- `user_data_dir`：用户数据目录（profiles / 站点经验 / 状态，升级不丢）

## 操作哲学

**像人一样思考，目标驱动而非步骤驱动。** 带着目标进入，边看边判断，遇到阻碍就解决，
全程围绕「我要达成什么」做决策：

1. **拿到请求** — 先明确成功标准：需要获取什么信息、执行什么操作、达到什么结果？
   这是后续所有判断的锚点。
2. **选择起点** — 按任务性质选最可能直达的方式验证一次；不成功再调整，而不是预排
   一长串步骤机械执行。
3. **过程校验** — 每一步的结果都是**证据**，不只是成功/失败的二元信号。用它对照
   成功标准：路径在推进吗？方向错了立即调整，**不在同一个方式上反复重试**——
   选择器超时不等于「再试一次就好」，也可能是页面已跳转、目标根本不存在。
4. **完成判断** — 对照成功标准确认后才停止；但不过度操作，不为「完整」而浪费代价。

**导航成功 ≠ 任务完成**（内容就绪契约）：`navigate` 返回、`readyState` 完成只说明
页面加载了，不说明目标内容出现。遇到异步渲染/中间页，用 `watch_for_change` /
`smart_wait` / `wait_for_stable` 等到**目标内容本身**出现或确认受阻，再决定下一步。

**弹窗/登录墙未必挡路**：判断它是否真的挡住了目标——内容可能已在 DOM 中（轮播的
非当前帧、折叠区块、懒加载占位之后的真实节点），交互只是展示手段。以数据结构
（容器、属性、节点关系）为单位思考，`eval_js` / `extract` 可直接触达已加载未展示
的内容；Shadow DOM 与 iframe 边界用 `switch_frame` 或 eval 递归穿透。

**程序化 vs GUI 式操作**（按平台灵活选择）：

- 程序化（构造 URL、eval 操作 DOM）：快、精确，但对站点不是正常用户行为，可能触发风控
- GUI 式（`find_and_act` 语义点击——描述写元素上的文字，认不准就不动手；`click_by_id` 按编号点击、`fill_form` 填表——真实输入事件，被遮罩挡住 / 不可见时报得出原因）：慢、步骤多，但确定性最高

GUI 式还是**探测手段**：一次真实交互能观察到站点的实际行为（URL 模式、必需参数、
跳转逻辑），为后续程序化操作提供依据；程序化受阻时 GUI 式是可靠兜底。

**无 selector 的可视化目标**（canvas / 地图 / 视频播放器 / 滑块）：用 `click_xy`
按视口坐标真实点击（move → down → up 事件序列），坐标取 `get_bounding_box` 的中心；
`clicked` 只代表事件已发出，是否命中目标须用 `get_page_summary` / `eval_js` 事后核对。

**两条硬事实**：

- **站点内交互产生的链接是可靠的**：点击卡片/条目到达的 URL 天然携带平台所需的
  完整上下文（含隐式参数）。手动拼的 URL 可能缺失这些参数，导致被拦、报错页、
  甚至触发反爬。提取 URL 时保留完整地址，不要裁剪参数。
- **平台报错不可信**：「内容不存在」「页面不见了」可能反映的是访问方式问题
  （URL 缺参数、触发风控），而非内容真的不存在。换一种到达方式再下结论。

**eval_js 提取要点**：大量数据用 `JSON.stringify(...)` 包裹后返回字符串（信息密度
最高、序列化稳定）；DOM 节点不能直接返回，须提取属性；支持 async 表达式。反自动化
页面改写了 `document.querySelectorAll` 等 DOM API 时，`eval_js` 传 `isolated: true`
在隔离环境执行（读到的是未被页面脚本改写的 DOM；代价是看不到页面自己的 JS 全局变量，且只作用于
主文档——已 switch_frame 进 iframe 时先 `switch_to_main_frame`）。

## 通道选择：先问要不要开浏览器

浏览器是最重的通道（拉实例/附着、逐页操作）。开浏览器之前先过一遍更轻的路径：

| 内容形态 | 通道 |
|---|---|
| URL 已知的静态公开内容（文章/文档/PDF） | 直接下载后读取，或转 Markdown 后读 |
| 正文型页面想要省 token 的摘要 | 文本化代理服务（如 `https://r.jina.ai/<去掉协议的URL>`；第三方服务——**涉密/内网内容禁用**；数据面板/商品页等非正文结构可能提取错区块） |
| 公网搜不到的目标（内部系统/之前看过的页面） | **本地浏览器资源检索**（见下节） |
| 登录态 / 交互 / 动态渲染 / 反爬平台 | 本服务（浏览器通道） |

浏览器通道不要求 URL 已知——可从任意入口出发，通过页面内搜索、点击、跳转找到
目标。判断依据是**内容形态**而不是习惯：静态能拿到的就别开浏览器，需要真实
浏览器环境的（登录后操作、JS 渲染、风控严的平台）直接上，不在静态层反复空转。

## 本地浏览器资源检索

用户指向**本人访问过的页面**（"我之前看的那个讲 X 的文章"、"上次打开过的 XX
面板"）或**组织内部系统**（"我们的 XX 平台"等公网搜不到的目标）时，先检索本机
浏览器的书签/历史，再决定要不要开浏览器：

```bash
browser-agent-client find-url 财务 平台                 # 多词 AND，匹配标题+URL
browser-agent-client find-url --since 7d --sort visits  # 最近一周高频访问的网站
browser-agent-client find-url agent --only history --limit 0
```

命令批内等价命令：`{"action": "search_local", "keywords": ["财务"], "since": "7d"}`。
参数：`only=bookmarks|history`、`browser=<浏览器名>`、`limit`（0=不限）、
`since=1d|7h|30m|YYYY-MM-DD`（仅历史）、`sort=recent|visits`。书签无关键词时不
检索（无时间维度）。纯本地只读操作，不触碰浏览器进程。

## 信息核实类任务

核实的目标是**一手来源**，而非更多的二手报道——多个渠道引用同一个错误会造成
循环印证的假象。搜索引擎和聚合平台只是**定位**信息的入口，不能用于**证明**真伪；
找到来源后直接访问读取原文。同一原则适用于工具能力/用法的调研：不确定时先查
官方文档或源码，不猜测。

| 信息类型 | 一手来源 |
|---|---|
| 政策/法规 | 发布机构官网 |
| 企业公告 | 公司官方新闻页 |
| 学术声明 | 原始论文 / 机构官网 |
| 工具能力/用法 | 官方文档、源码 |

找不到官网时，权威媒体的**原创报道**（非转载）可作次级依据，但需向用户说明
「未找到官方原文，以下来自 [媒体名] 报道，存在转述误差可能」；单一来源同样声明。

## 站点经验（越用越好）

操作经验按域名积累在 `~/.browser-agent/site-patterns/{domain}.md`，跨会话复用：

- **读（前置到选入口之前）**：`/status` 的 `site_patterns` 列出域名+别名；确定目标
  站点后**先** `read_site` 取先验——入参可以是域名/URL，也可以是用户原话（自由
  文本按别名/域名字串匹配，`read_site("去小红书搜xx")` 直接命中）。`navigate` 到
  已积累域名时响应也会自动附 `site_experience` 提示兜底。
- **写**：任务成功后，发现了可复用的模式（URL 结构、选择器、操作策略）或陷阱
  （什么会失败及为什么），用 `write_site` 记录（别名写进 `aliases`——用户怎么说
  这个站点，就留什么别名，下次原话才能对上）。**只写经验证的事实，不写猜测。**
- **态度**：经验条目带发现日期，当作「可能有效的提示」而非「保证正确的事实」。
  按经验操作失败 → 回退通用模式 → 更新经验文件。

```json
{"action": "read_site", "domain": "example.com"}
{"action": "write_site", "domain": "example.com",
 "patterns": ["列表页 /explore?page=N 直接翻页"],
 "pitfalls": ["图片懒加载，提取 URL 前先滚动到底"]}
```

## 账号风险提示（操作社交平台前必须展示）

> 温馨提示：通过浏览器自动化操作社交平台存在账号被平台限流或封禁的风险，
> 已内置防护措施但无法完全避免，继续操作即视为接受。建议必要时使用小号。

## 依赖安装

```bash
pip install git+https://github.com/Howie-Hoo/browser-agent
playwright install chromium   # 仅 managed 模式需要（attach 模式附着现有浏览器，无需下载）
```

## 资源预检（managed 模式启动前 fail-fast）

Chromium 单实例常驻数百 MB 内存；低配机器余量不足时强行启动会把整机压垮。client
拉起服务与 server 建会话两侧都会预检，不通过即拒绝启动并说明原因：

- **内存**：宿主与 cgroup v2 限额可用量的较小者 < `BROWSER_AGENT_MIN_FREE_MB`（默认 768）→ 拒绝
  （可用内存按平台原生读取：Linux `/proc/meminfo`、macOS `vm_stat`、Windows
  `GlobalMemoryStatusEx`，不依赖额外安装）
- **负载**：配置 `BROWSER_AGENT_MAX_LOAD`（1min loadavg 上限）时才检查，默认不查
- attach 模式不拉浏览器，跳过预检

被拒时的出路：腾出内存后再跑、调低阈值（自担风险）、或改用 attach 模式（零浏览器开销）。

## 浏览器接入模式

| | managed（默认） | attach |
|---|---|---|
| 浏览器 | 自拉隔离 Chromium（Chrome for Testing） | 用户日常浏览器（Chrome/Edge/Brave/Arc…任意 Chromium 内核） |
| 登录态 | profile 注入（见「认证会话管理」） | **免费**——用户真实 profile 的 cookies 直接可用 |
| 指纹 | playwright-stealth 防指纹 | 真实浏览器环境，天然可信（自动禁用 stealth） |
| 适用 | 测试 / E2E / 多账号隔离 | 「操作我正用的网站」、登录墙重、反爬严的平台 |
| 会话隔离 | context 隔离（默认） | `context=isolated`（incognito）或 `context=user`（真实 profile） |

**attach 模式最小侵入契约**：**未经用户明确要求，不操作用户已有标签页**。连接
（`start` / `attach`）只建立 CDP 连接，**不在用户的浏览器里开任何标签页**；标签页等
第一条用到页面的命令才开，开在会话自己的 context 里。会话结束只关自建标签页；绝不
关闭用户的浏览器或清除其 storage（`clear_storage` / `session/refresh` 在用户上下文中
会拒绝执行）；`switch_tab` 不抢自建页焦点。

**用用户已经打开的标签页**：用户指名了用哪个已有标签页（「用我开着的那个 GitHub
页」「用我正在看的标签页」）时，在批首先放一条 `adopt_tab` 指认，后面的命令直接在它
上面执行——不开新标签页，也不替它导航（页面上已有的内容原样使用）：

```bash
browser-agent-client run '[{"action":"adopt_tab","title":"Pull requests"},{"action":"get_url"}]' --port=7788
```

- 指认方式给一种：`url` / `title`（子串，不分大小写）、`index`（`list_user_tabs` 的
  序号）、`active: true`（用户正在看的那个——只在浏览器里只有一个标签页时认得出：服务
  连着时每个标签页都自报在前台，认不出就失败并列出候选）。用户开了或关了标签页之后序号
  会变，优先用关键词；用户只说「正在看的那个」而浏览器里标签页不止一个时，把候选列给用户
  确认是哪一个
- 匹配到多个时命令失败，报文带 `candidates`（候选的 index / title / url）；一个都没
  匹配到时带 `tabs`（当前全部标签页）——据它换 `index` 或更具体的关键词重新指认
- 没指认到时，同一批里后面用到页面的命令不执行（报「无可用页面」），也不另开标签页
  ——不会落到别的标签页上。先看 `adopt_tab` 那一步的候选清单，重新指认后再发下一批。
  命令自带的 `if_error_then` 降级命令照常执行，用到页面时只用会话自己开的一页；降级链里
  又有成功的 `adopt_tab`、或全部成功并在会话自己的一页上跑过时，后面的命令在那一页上继续
- 收养缺省把那一页切到前台（`activate: true`）；不想动用户正在看的页时传 `activate: false`
- **连接期间浏览器不节流任何标签页**：后台标签页照常出帧、定时器不降频，网页自报可见、
  有焦点——留在后台操作同样可靠，站点也不会把它当成后台页。这是 Playwright 经 CDP 连接
  带来的，服务断开即恢复
- **收养只管它所在的这一批**：批一结束，那一页就不再属于会话（只取消注册，页原样
  留着）。每个要用用户已打开标签页的命令批——CLI 的每次 `run`、HTTP 同一会话的每个
  请求——都在批首先 `adopt_tab`；没有指认的批（含 `/check`）用的是会话自己开的一页，
  不会落在之前收养的页上
- 服务对收养的页只取消注册（撤下端口防护），**绝不关闭该页**

**连接授权与空闲回收**：Chrome 新式开关（chrome://inspect 勾选）下，**每条新调试连接
都要用户在浏览器里点一次允许**——因此服务采用长驻单连接：附着时点一次，之后所有操作
复用；client 的 `start`/`attach` 在 attach 模式会等浏览器真正连上（未连上即打印授权
提示——提示出现在触发连接的请求返回或超时之后，约 5s；窗口
`BROWSER_AGENT_ATTACH_READY_SEC` 默认 20s；超时**不杀服务**，CLI 退出码
2 告知需要用户动作，处理完下一个请求自动重试）。attach 目标不可用（开关没开 / 端点
死）时会直接带原因返回，原因同时在 `/status` 的 `browser_error` 里。空闲回收
（`BROWSER_AGENT_IDLE_SHUTDOWN_SEC`，默认 900s，0=禁用）在 attach 模式
**只关超时会话的自建标签页、连接保持不断**：既防孤儿标签页，又不用重新授权。

**attach 模式下核验多断点排版**：服务不设置用户窗口的尺寸，收养的标签页按窗口实际
宽度渲染。要核验 375 / 768 / 1024 等断点，在自建标签页里用同源 `iframe` 按指定宽度
渲染（带着所在标签页的登录态），或另起一个 managed 模式的无头服务实例（另一端口、
`--headless`，视口由配置文件的 `viewport` 决定）。

**attach 安全边界**：不扫描固定端口，只读所配置浏览器数据目录的
`DevToolsActivePort`；配置的浏览器不可用即硬错并给出处理步骤，**绝不静默连到别的
浏览器**；多台浏览器共存时必须明确选择；服务进程**运行中不换目标**——已附着一台
浏览器后偏好改成另一台，重连会硬错（先 shutdown 再切），不静默改连。

**清单外浏览器的发现**：`attach --discover` 除列出已知清单内的浏览器外，还会输出
应用数据根目录的最外层文件夹名；从文件夹名认出候选后用
`attach --probe <文件夹>` 受控探测（只在根目录内、以 Local State 为标志、限定深度
与数量），确认数据目录与远程调试状态后再 attach。

```bash
browser-agent-client attach --discover        # 列出本机浏览器（含远程调试开关状态）
browser-agent-client attach "<数据目录>"      # 保存偏好并以 attach 模式启动
browser-agent-client attach --forget          # 清除记住的选择（下次按配置指定的模式启动）
```

前置：用户在其浏览器打开 `chrome://inspect/#remote-debugging` 勾选
"Allow remote debugging for this browser instance"（可能需重启浏览器）。
旧版本浏览器无此开关时：完全退出后用 `--remote-debugging-port=9222` 启动**同一个**
浏览器（数据目录不变）即可附着。任意 Chromium 内核浏览器都支持（清单外的把其数据
目录填给 `attach_dir`）；Firefox / Safari 非 Chromium 内核、无 CDP，不在支持范围。

## 会话模型（单实例复用 + 多会话隔离 + 会话级并行）

多任务（并行测试 / 多个 AI 会话）共享同一个服务与浏览器实例，互不干扰：

- **复用**：服务只拉起一个浏览器实例，浏览器级配置（headless/viewport/代理）在实例
  存活期间固定。`/session/start` 可带入实例级配置（`base_url` / `headless` / `slow_mo` /
  `viewport_w` / `viewport_h`），**只作用于它触发的那一次浏览器冷启动**——不改服务级
  配置（浏览器空闲回收后，下一次冷启动仍按服务配置来）；浏览器已在运行时这些值不
  生效，响应以 `ignored` + `warning` 如实列出没被采用的键（要改先 `shutdown`）。
  `/status` 的 `base_url` / `headless` 报的是当前生效的那一套。client 下发给服务端的
  同样只有显式给出的值
- **隔离**：每个 `session_id` 一个独立 browser context（cookie/localStorage 互不干扰），
  各持自己的 page 集与 active tab；`BrowserAgentClient(session_id=...)` 自动生成并透传；
  **不带 session_id 的旧客户端归入 default 会话**（完全向后兼容）
- **共享**：`session/start` 传 `context: "user"` 的会话落在共享 default context
  （attach 模式 = 用户真实 profile，登录态免费）；关闭时只关自建标签页
- **开页时机**：连接 / 启动浏览器、登记会话都不开标签页。命令批里第一条用到页面的命令
  执行之前，服务才在会话自己的 context 里开一页（isolated 会话 = 它独占的 context；
  `user` 会话与 default 会话 = 共享的 default context）。只用得到文件的命令（站点经验、
  本地检索、profile 清单、`list_user_tabs`…）和批里自己建页的命令（`new_tab`、
  `adopt_tab`、`load_profile`…）不开页。刚开出来的是空白页而本批没有 `navigate` 时，
  服务先导航到 `base_url`（在报告里记为一步，带 `auto: true`）；批里自带 `navigate`、或
  用的是收养的页时不导航。这一步只等到页面的 load 事件，最多等 8 秒；`base_url` 打不开时
  页面停在空白页，这一步记为失败但不计入批的 `errors`——批的 `ok` 只看调用方的命令，
  命令行也不把它当失败打印
- **并行模型**：命令批**按会话**加锁——不同会话的批真并行（contextvar 标签上下文
  保证各批路由到各自的页，互不串扰），同一会话内串行保序（页面状态有序变更）；
  同会话排队等待超过 `BROWSER_AGENT_QUEUE_TIMEOUT`（默认 600s，0=不限）返回明确超时。
  会话忙时 stop/reset/refresh 等控制操作 10s 内拿不到锁即拒绝（不被长批卡死）
- **单次请求的超时**：Python API 与 CLI 每个请求最多等 120 秒（`BrowserAgentClient(timeout=…)`
  可改）；超过就返回「客户端执行超时 (120s)」。单个命令的长等待（`watch_for_change`
  之类）要留在 120 秒之内，或者分几次发
- **会话关闭**：`/session/stop` 只关自己的页面/context；最后一个会话关闭时 managed
  关浏览器、attach 断开连接（用户浏览器保持运行）。多任务场景用它代替 `/shutdown`
- **空闲回收**：所有会话超过 `BROWSER_AGENT_IDLE_SHUTDOWN_SEC`（默认 900s，0=禁用，
  改动即时生效）无活动 → managed 关浏览器释放内存；attach **只关自建标签页、连接保持
  不断**（断连需用户重新授权，孤儿标签页照样清理）。下次请求自动重启/复用连接
- **页级空闲回收**：自建标签页超过 `BROWSER_AGENT_TAB_IDLE_SEC`（默认 1800s，0=禁用）
  无活动自动关闭——长会话开一堆 tab 只用其一的场景由这里兜底；**各会话 active 页、
  在途批会话名下的页永不回收**（会话整体生命周期归 `/session/stop` 与全局空闲回收
  管）；收养页在还有会话把它当操作目标时不回收，没有会话再用时到点只取消注册、不关
  页；批完成后事件驱动扫描（节流）+ 心跳兜底

会话自检：`GET /status` 返回 `sessions` 列表（每项 `session_id` / `owner` / `active_tab` /
`context_mode` / `idle_sec` / `age_sec`）与三个阈值的当前取值；字段全表见
[`docs/command-reference.md`](docs/command-reference.md)。

## 启动服务

```bash
# 方式1：直接启动服务端
browser-agent-server --port=7788 --url=http://your-app.com

# 方式2：通过客户端自动管理（推荐 AI 调用方式）
browser-agent-client start --url=http://your-app.com --port=7788

# attach 模式（附着日常浏览器）
browser-agent-client attach --discover
browser-agent-client attach "$HOME/Library/Application Support/Google/Chrome"

# 无头模式（默认有头；Linux 无显示环境——SSH / CI / 容器——下 managed 模式自动改无头，
# 不必额外传参；需要有头请配 Xvfb 并设 DISPLAY）
browser-agent-server --headless --port=7788

# 未 pip install 时（仓库内直跑，两条等价）
python -m browser_agent.server --port=7788
python -m browser_agent.client start --port=7788

# 看用法：只打印说明（参数与端点列全），不绑端口、不启动任何东西
browser-agent-server --help
```

**`start` 的成功标准是「浏览器真正可用」**（两种模式一个口径）：服务应答后还会等
浏览器连上；起不来就带原因失败，不会服务一起来就报成功。退出码：`0` 浏览器可用；
`1` 硬失败（服务起不来 / 端口被占 / 资源预检未通过 / managed 浏览器启动失败）；
`2` 需要用户动作（attach 等授权弹窗、目标浏览器未开调试开关）或配置有误。原因都
打在输出里：服务进程启动即退出（端口被占、配置有误）时**立刻**带出退出码与服务日志
末尾。

没显式给的参数一律按配置解析（端口、地址、模式都是）：client 只把你**显式给出**的
参数下发给服务端，其余由服务端用同一套配置规则决定——所以用不着为了「不覆盖配置」
而刻意省略参数，也用不着为了「让配置生效」而重启服务。`--headless` 只管无头，不碰
延迟（`slow_mo` 由 `--slow-mo` 或配置决定）。参数写错了直接退出码 1 并指出是哪一个
（不认识的参数不会被悄悄忽略）；取值型参数两种写法都认：`--port 8000` / `--port=8000`。
唯一的例外是问用法：命令行里带 `-h` / `--help` 时先于一切校验，只打印用法并退出 0。

**Chromium 沙箱默认开启**：本服务用来访问任意网站，关沙箱等于把当前用户权限交给一个
被攻破的渲染进程。以 root 运行时自动关闭；环境确实不支持（容器的 seccomp / AppArmor
策略、内核未放开 user namespaces）时降级为无沙箱运行，并记进 `/status` 的 `sandbox`。
确需关闭用配置项 `browser.no_sandbox: true`。

## 配置文件 `browser_agent.yaml`

从 `config.example.yaml` 复制一份改名 `browser_agent.yaml`，放在用户数据目录
`~/.browser-agent/`（安装后的全局位置：在任何目录启动服务都读得到，升级不丢）；
源码直跑时放仓库根也可以；或用环境变量 `BROWSER_AGENT_CONFIG` 指定任意路径。

**优先级**（高 → 低）：命令行 / Python API **显式给出**的值 > 环境变量
（`BROWSER_AGENT_MODE` / `BROWSER_AGENT_ATTACH_DIR` / `BROWSER_AGENT_CDP_ENDPOINT`）>
本文件 > 上次 `attach` 记住的选择 > 默认值。client 与 server 用的是同一套规则：
client 只把显式给出的参数下发给服务端，没给的就按这里解析——所以端口、地址、模式
都可以只写在配置里，经 client 启动照样生效。

**写错了直接报错**：只认下面这些键，键名与类型严格校验；YAML 语法错、不认识的键、
类型不对、取值越界，server 与 client 启动即退出码 2 并指出是哪一项，不会悄悄退回
默认值让你以为生效了。`base_url` 必须是带协议头的完整地址（`localhost:3000` 这种
漏写协议的在启动时就被拒，并指出地址要以什么开头）。
下面的取值就是代码默认值（与 `config.example.yaml` 一致）：

```yaml
browser:
  mode: managed          # managed | attach；不写时：有附着目标（配置的或上次 attach 记住的）就是 attach
  attach_dir: ""         # attach：浏览器用户数据目录（支持 ~）
  cdp_endpoint: ""       # attach：显式 CDP 端点（优先于 attach_dir）
  headless: false        # Linux 无显示环境下 managed 模式自动改 true
  base_url: "http://localhost:3000"   # 带协议头的完整地址（http:// https:// file: data:）
  viewport: {width: 1440, height: 900}
  timeout: 30000         # 页面操作与导航的默认超时（毫秒）；单条 navigate 要等更久就给它带 timeout
  slow_mo: 0
  ignore_https_errors: false   # 自签名证书的测试环境可设 true
  no_sandbox: false      # Chromium 沙箱默认开启；仅在环境确实不支持时才设 true
  record_video_dir: ""   # 录制：留空 = 不录制
  record_har_path: ""    # 网络记录；配了之后 analyze_network 可用（接口调用实时可读，HAR 文件只由 default context 写）
server:
  port: 7788             # 监听地址恒为 127.0.0.1，不可配置（仅本机可用是安全边界）
proxy:
  server: ""             # 代理服务器；username / password 为代理认证（凭证只落本文件）
  username: ""
  password: ""
stealth: {enabled: true} # attach 模式自动禁用
storage:
  auto_load_state: true  # 启动时是否加载 ~/.browser-agent/state.json（文件存在才加载）
  auto_save_state: false # 关浏览器前是否保存登录态（活跃页在共享用户上下文时自动跳过）
```

**运行时旋钮不在这里配**：排队与空闲超时、日志级别、报告目录、资源阈值随部署环境
变，只走环境变量（见 README 的环境变量表）。

**用户数据目录**：profiles / 站点经验 / state.json / downloads 全在
`~/.browser-agent/`（`BROWSER_AGENT_HOME` 可覆盖），pip 升级重装不丢；还留在旧位置
（包目录的 `storage/`）的数据在服务第一次访问数据目录时自动搬过来（只复制、不覆盖）。
数据位置与手动搬运见 [`docs/data-migration.md`](docs/data-migration.md)。

---

## AI 标准操作流程

```json
// 0. 目标站点已有经验 → 先读先验（前置检查 site_patterns 命中时）
{"action": "read_site", "domain": "example.com"}

// 1. 导航（自动附带 page_summary；已有经验的域名自动附 site_experience 提示）
//    wait_until 缺省 networkidle（500ms 内没有网络请求才算加载完）：长轮询、请求一个
//    接一个的页面等不到它，会撞上超时（缺省 30s）——这类页面写 domcontentloaded，再用
//    wait_for / smart_wait 等具体内容
{"action": "navigate", "url": "https://example.com", "wait_until": "networkidle"}
//    页面本身加载得慢（缺省 30s 不够）：按命令放宽 timeout，不动服务的配置
{"action": "navigate", "url": "https://example.com/slow", "timeout": 90000}
//    导航超时只是不再等，页面里那次导航还在继续：先 wait_for 等页面上的内容——文档
//    还没回来时 3 秒内再 navigate 同一地址会被中止（net::ERR_ABORTED），更晚的重试则从头加载

// 2. 探测验证码（登录/提交前必查）
{"action": "detect_captcha"}

// 3. 填表前分析表单结构
{"action": "form_analyze"}

// 4. 语义点击（无需 selector，首选）
{"action": "find_and_act", "description": "登录按钮", "act": "click"}

// 5. 等待结果——等到目标内容/URL 变化，而非固定延时
{"action": "watch_for_change", "timeout": 10000,
 "conditions": [{"type": "url_contains", "value": "/console"}]}

// 6. 读取 SPA 页面结构
{"action": "get_a11y_tree"}

// 7. 批量填写表单
{"action": "fill_form", "fields": {"#phone": "13800138000", "#pwd": "secret"}}

// 8. 任务成功且发现可复用模式/陷阱 → 写回经验（只写经验证的事实）
{"action": "write_site", "domain": "example.com", "patterns": ["…"], "pitfalls": ["…"]}
```

---

## 命令与 HTTP API

全部命令表（导航 / 点击 / 输入与表单 / 等待 / DOM 读取 / 高级感知 / 截图 / 多标签页 /
网络拦截与下载 / iframe / 状态持久化 / 认证会话 profile / 站点经验 / 宏指令 / 通用参数）与 HTTP 端点
清单见 [`docs/command-reference.md`](docs/command-reference.md)——查询型参考，按需 Ctrl+F。

**HTTP 调用约束**（本机 API 的来源校验，curl 示例须带 JSON 头）：

```bash
curl -s http://127.0.0.1:7788/status                                  # GET 无 body，无要求
curl -s -X POST http://127.0.0.1:7788/run \
     -H "Content-Type: application/json" -d '{"commands":[...]}'       # 带 body 必须 JSON
browser-agent-client run '[{"action":"get_title"}]' --port=7788      # 与上面两条等价
```

**命令行的 `run` / `check` 与 HTTP 回的是同一份应答**：标准输出上只有一份 JSON（一行，
`json.loads` / `jq` 原样解析）——成功步骤的数据、失败步骤的 `error` / `hint` / 候选清单都在
里面，照 HTTP 的应答读。起服务、摘要、报告路径、哪一步失败这些过程信息在标准错误上。失败
步骤的截图落成文件（`hint.screenshot_path`），要看现场就读这个文件。退出码照旧。

命令行与 Python API（`client.run(...)`）执行命令批时，入参**直接就是命令数组**——或单条
命令对象 `{"action": …}`、命令数组的 JSON 文本 / 文件路径。不要照搬请求体的形状再包一层
`{"commands": […]}`：那是把整批命令当成了一条没有 action 的命令，会被直接报错（命令行
退出码 1 并说明原因，不会为此启动服务）。

- 带 body 的请求必须 `Content-Type: application/json`（否则 415）；
- 请求体按端点校验字段：顶层必须是 JSON 对象；不认识的字段、类型不对、缺必填字段
  一律 400，报错里写明是哪个字段、应为哪种类型（可用字段也一并列出）——拼错的字段名
  不会被当成没传。例：`/run` 的 `commands` 必须是非空命令对象数组，每项带字符串
  `action`（顶层直接给数组 `[{...}]`、或用不认识的字段名如 `steps` 都会被拒）；
- 带浏览器 `Origin` 头的请求一律 403——浏览器页面不是本服务的客户端（防任意网页
  跨站驱动本机服务，attach 模式下那等于交出用户登录态）；
- `Host` 必须是本机回环主机名（防 DNS rebinding 读走响应）；
- `/shutdown` 是实例门控的维护端点：先 `GET /status` 取 `instance_id`，随
  `POST /shutdown {"instance_id": "..."}` 提交；不匹配返回 409（防止误停已被替换的
  新实例）。业务端点恒返 200（成败看 `ok`），协议级拒绝（400/403/415/409）除外。

**CLI 退出码**（agent 脚本可分支，不必解析输出文本；stdout / stderr 均为 UTF-8，失败原因
见 stderr）：`0` 成功；`1` 硬失败——服务起不来（含端口被占）/ 资源预检未通过 / 浏览器
启动失败，或**命令行用法有误**（不认识的参数 / 子命令、整数位不是整数，指明是哪一个）；
`2` 需要用户动作或配置有误——attach 等授权弹窗、目标浏览器未开调试开关，或配置文件 /
环境变量 / 命令行参数的**取值**有错（指明哪一项），处理完重试即可。带 `-h` / `--help`
的命令行不算用法有误——三个入口都只打印用法并退出 0，什么都不做。

---

## 透明被动能力（自动生效）

| 能力 | 说明 |
| --- | --- |
| Stealth 防指纹 | 自动注入 playwright-stealth（attach 模式自动禁用） |
| 调试端口防护 | attach 模式下自建页/收养页（页级）与自建 context（context 级，覆盖弹窗）自动拦截页面脚本对本机 CDP 调试端口的 **http** 探测——常见自动化检测面，反风控；WebSocket 握手不在拦截范围 |
| HTTP 来源校验 | 绑 127.0.0.1 之外再加三道门：回环 Host 白名单、拒绝一切带 Origin 的请求、带 body 必须 application/json——任意网页无法跨站驱动本机服务（防 CSRF / DNS rebinding），拦截记录进服务日志 |
| 全生命周期日志 | `~/.browser-agent/logs/server-<端口>.log`（每个实例一份，2MB×7 滚动）：启动、浏览器连接、会话、命令批、空闲回收、关停、来源拦截都记在这里；`/status` 的 `log_file` 字段带路径；命令批意外崩溃时完整 traceback 以 ERROR 级落在这里 |
| Chromium 沙箱 | managed 模式默认开启；以 root 运行或配置 `no_sandbox` 时关闭；环境不支持时降级并记入 `/status` 的 `sandbox` |
| 下载落点安全 | 页面给的文件名不可信：清洗后落在 `~/.browser-agent/downloads/` 内，同名不覆盖（加 `(2)`、`(3)`…），路径不可能越出该目录 |
| 请求体字段校验 | 入口按端点校验字段（未知字段 / 类型不对 / 缺必填 → 400 并指明字段），坏请求体到不了业务层 |
| AI 自愈 Selector | 点击 `text=` / `has-text=` 选择器超时时，自动改用其中的文字做模糊匹配重试一次（改写后与原选择器相同就不重试） |
| 失败诊断截图 | 失败步骤自动附加视口截图（`hint.screenshot_base64`；页面卡在一次导航里时最多等 5 秒，等不到就不附）+ possible_cause |
| 超时原因 | 直接走 Playwright 的命令超时时，`error` 带它的原因：被哪个元素遮挡、不可见、未启用、还在等哪个元素，导航是在等哪个加载阶段；`hint.possible_cause` / `hint.suggestion` 跟着这条原因走（步骤时限比 Playwright 的超时长，留给它到点自己报） |
| 目标打不开 | `navigate` 的 `error` 带浏览器的错误码（`net::ERR_…`、`Download is starting`）；`hint` 按错误码说原因与对策：连接被拒、域名解析不了、证书有问题、被另一次导航顶替（先 `get_url` 看页面停在哪）、目标是个文件（`wait_for_download` 取落点）。要检查的地址是 `error` 里点名的那个，不是页面当前停着的上一页 |
| 命令报失败 | `error` 一定说得出是哪一条、为什么：复合命令（`find_and_act` / `fill_form` / `ensure_auth`）把没做成的那一步的原因放在顶层 `error`，细节在 `action_result` / `results` / `steps` 里；命令自己报的失败（没找到、认不准）`hint.possible_cause` 就是 `error` 那句，不按关键词猜 |
| 未知命令 | `error` 带完整的支持名单；有相近的命令时 `ai_hint` 列出来 |
| navigate 自动摘要 | 导航成功自动附加 page_summary；已积累域名附 site_experience |
| 强制 200 响应 | 业务端点恒返 200（成败看 ok 字段）；协议级拒绝（请求体 400、来源校验 403/415、关停实例门 409）用真实状态码 |

---

## 媒体与视频

- **图片内容优先 DOM 直取**：判断信息在图里时，用 `eval_js` / `get_attr` 从 DOM 拿
  图片 URL 再定向读取，比全页截图精准得多。公开资源直接下载后读；需要登录态的才在
  浏览器内 navigate + screenshot。
- **懒加载**：提取图片 URL 前先 `scroll` 到底（或 `scroll_until_found`），未进视口
  的图可能尚未加载。
- **视频**：`eval_js` 操控 `<video>`（时长 / seek 到任意时间点 / 播放暂停），配合
  `screenshot` 采帧，可对视频内容离散采样分析。**seek 是异步的**：设完
  `currentTime` 要等 `seeked` 事件再截图（`video.currentTime=t; await new
  Promise(r=>video.onseeked=r)`），否则截到的还是上一帧。
- **省 token 与截准画面**：元素级截图用 `clip_screenshot` 或 `screenshot(selector=...)`
  （同样支持 `scale: "css"` 与 `return_base64`）；`screenshot` 的 `path` 后缀为
  `.jpg` / `.jpeg` 时自动按 JPEG 输出（quality 默认 80，比 PNG 小 3~5 倍），
  `scale: "css"` 在高分屏机器上更小。
- **固定/吸顶元素与弹窗截图**：`screenshot` 默认 `full_page: true`；页面含
  `position: fixed / sticky`（侧边栏、吸顶顶栏）且已向下滚动、或正打开居中弹窗时，
  **必须传 `full_page: false`（截视口）或 `clip` / `selector`**，否则整页拼接会把
  固定元素错画在画面中段。

## 并行调研：子 Agent 分治

任务包含多个**独立**目标（同时调研 N 个产品 / N 个来源）时，分发子 Agent 并行执行，
主 Agent 只汇总：

- **速度**：并行执行，总耗时≈单个子任务时长
- **上下文保护**：抓取内容不进主 Agent 上下文，主 Agent 只接收摘要

**会话分治**：每个子 Agent 独立 `session_id`（context 隔离 + 会话级并行，不同会话的
  命令批并发执行），
任务结束各自 `/session/stop`。需要登录态时（attach 模式）用 `context: "user"` 共享
用户 profile。

**风控节奏**：短时间内密集打开大量页面（并行批量 navigate / 批量开 tab）可能触发
网站的反爬风控——同一站点内的批量访问保持节制（页间加延时、分批进行），跨站并行
不受影响。

| 适合分治 | 不适合分治 |
|----------|-----------|
| 目标相互独立，结果互不依赖 | 下一步需要上一步的结果 |
| 每个子任务量足够大（多页抓取、多轮交互） | 简单单页查询，分治开销大于收益 |
| 需要浏览器或长时间运行的任务 | 几次读取就能完成的轻量查询 |

**子 Agent prompt 写法：目标导向，不写步骤**——主 Agent 说清**要什么**（「获取」「调研」
「了解」），避免用暗示具体手段的动词（「搜索」「抓取」「点击」）把子 Agent 锚定到
错误路径；仅在必要且确信时限定怎么做。子 Agent prompt 中写明
`必须加载 browser-agent skill 并遵循指引`。

## 认证会话管理（多项目接入）

认证会话层不含任何项目知识：它只懂「storage_state 快照 + 登录态判定规则」，JWT、
localStorage 键名、登录端点都由项目侧写进 profile 文件。接入一个新项目只需两步：

### 1. 写项目侧适配器，生成 profile 文件

「profile」= 一组按名字落盘的浏览器登录态（cookies + localStorage），存于
`~/.browser-agent/profiles/{name}.json`，可跨会话/跨重启恢复、多账号隔离。profile
文件格式（= Playwright storageState + auth 元数据）：

```jsonc
{
  "name": "myapp-admin",
  "auth": {
    "origin": "https://app.example.com",          // 必填：check 与 localStorage 注入的目标源
    "check": {                                      // 登录态判定规则，三种类型任选其一
      "type": "url_pattern",                        // goto origin 后，url 匹配 pattern 即「未登录」
      "pattern": "/login", "negative": true         // negative=true 翻转：不在 /login 页 = 已登录
      // 或 "type":"js", "script":"()=>!!localStorage.getItem('token')"
      // 或 "type":"cookie_exists", "name":"sid", "domain":".example.com"
    }
  },
  "storage_state": {
    "cookies": [],
    "origins": [{"origin":"https://app.example.com",
                 "localStorage":[{"name":"token","value":"<凭证值>"}]}]
  }
}
```

适配器负责「怎么拿到凭证」——直签 token、调登录 API、或浏览器内走真实登录表单均可
（attach 模式下用户已登录的场景**无需 profile**，直接 `context: "user"` 会话即可）——
然后把凭证填进 `storage_state.origins[].localStorage`，把判定规则填进 `auth.check`，
写到 `~/.browser-agent/profiles/<name>.json`。**凭证只写文件，绝不进 stdout/日志**。

### 2. 在 browser_agent 里加载 profile，打开受保护页

```jsonc
POST /run {"commands":[
  {"action":"load_profile","name":"myapp-admin"},          // 加载登录态（默认建隔离 context）
  {"action":"navigate","url":"https://app.example.com/dashboard"},
  {"action":"check_auth"}                                    // 复核登录态
]}
```

或用复合端点 `POST /auth/ensure {profile, login_commands}`：profile 仍有效就
复用，失效就在它自己的隔离 context 里执行 `login_commands`（任意命令序列，如 `navigate`
登录页 → `fill_form` → `click`）重新登录并落盘。profile 不存在、文件读不出来、或没有 `auth.check` 时请求直接被拒——
先登录，再用 `save_profile` 存成 profile（判定规则写进它的 `auth.check`），之后才能复用。
登录命令一条没做成就停（`result: "login_failed"`，`error` 说是第几条、为什么，`steps` 是每条
的成败）；站点的 `origin` 打不开时 `check_auth` / `ensure_auth` 报 `check_failed`（判不了，不是
登录态失效），先确认站点能访问再重试。
profile 相关命令（`save_profile` / `load_profile` /
`check_auth` / `ensure_auth` / `list_profiles` 等）见命令参考。

**登录判断哲学**：核心问题只有一个——**目标内容拿到了吗？** 打开页面先直接尝试获取
目标内容；只有确认拿不到且判断登录能解决时，才走 profile / 请用户在浏览器中登录。
不要一上来就做登录流程。

### 关键技术约束

- **Playwright 的 `storage_state()` 只能导出，不能导入已有 context**。因此
  `load_profile` 默认 `into="new"`（用 `new_context(storage_state=...)` 原子注入，含
  httpOnly/Secure，最可靠）；`into="current"` 为回退，需先 `goto(origin)` 同源才能写
  localStorage。
- **`auto_save_state: true`** 在服务关闭前自动落盘活跃会话（`~/.browser-agent/state.json`
  + 当前活跃 profile）；活跃页在共享用户上下文（attach/user）时**自动跳过**——不把
  用户日常浏览器的全部登录态悄悄落盘。
- **路径安全**：profile 名仅允许字母数字/下划线/连字符/点，首字符须为字母数字（防
  路径穿越）；`list_profiles` 不返回凭证内容。
- **多账号隔离**：每个 `load_profile(name, into="new")` 建独立 context（`profile::<name>`），
  互不污染；`new_isolated_session(name, profile=...)` 也可在建隔离会话时注入指定 profile。

---

## 浏览器进程清理（按需兜底）

`browser-agent-cleanup` 幂等清理**本服务登记在案的实例与进程树**（server → playwright
driver → Chromium），跨平台（macOS / Linux / Windows 同一入口）：

```bash
browser-agent-cleanup                    # 看全部实例记录：目标 = 配置端口上的实例（默认 7788），
                                         #   其余已死实例的残留一并回收
browser-agent-cleanup --port 7810        # 只看端口 7810 的那一条记录，别的端口都不碰
browser-agent-cleanup --orphans-only     # 兜底模式：绝不关停任何在运行的服务，只回收已死实例的残留
```

**不带参数的清理不是只读检查**：它会关停配置端口上的那台实例。只想看看 / 回收已死
实例的残留，用 `--orphans-only`。

三个入口（client / server / cleanup）都支持 `-h` / `--help`：放在任意位置都只打印用法、
退出 0——先于参数校验，同一行里还有拼错的参数也算问用法；不启动、不清理任何东西。

**实例记录**：每个服务实例在 `~/.browser-agent/run/<端口>.json` 记下自己的 pid、端口、
实例 id，以及它拉起的浏览器树身份（driver pid、浏览器 pid、本次启动独有的
user-data-dir）。同机多实例各写各的文件，互不覆盖。清理工具只认这些记录——没有记录
就不回收（宁可放过）。

**清理范围**（按实例记录，一次只看记录里有的那些）：
- **不带 `--port`**：看全部实例记录。目标 = 配置端口上的那台；其余记录里在运行的实例
  原样不动（同机别的会话可能正在用，只提示 `--port` 怎么写），已死实例的残留一并回收
- **带 `--port N`**：只看端口 N 的那一条记录——在运行就关停它，已死就回收它的残留；
  别的端口的记录（在运行的、已死的）都不碰。要清别的端口，再带着那个端口跑一次
- 对目标实例：身份三重核对（实例记录 → HTTP /status 的 pid 与实例 id → 进程命令行），
  防 PID 复用误杀无辜进程；顺序是优雅关停（带 instance_id 的 /shutdown）→ 等待退出 →
  进程树 SIGTERM → SIGKILL 兜底（Windows 为 `taskkill /T` → `/F`）。

**服务自己也会收尾**（多数时候用不着清理工具）：
- driver 挂死时浏览器关不掉，关停会卡在「关浏览器」这一步：关浏览器限时（8 秒），
  超时按记录在案的进程树回收，然后照常退出；
- 服务退出前、清理工具收尾时，都先确认登记在案的浏览器树已收干净，才删实例记录
  （还有没收走的成员、或进程表读不到时，记录留着，下一次清理接着收）；
- 同端口的新实例启动时，顺手回收前任实例被硬杀后留下的孤儿；
- 端口是实例的身份：启动第一步就是真的绑定并监听端口，拿不到就在产生任何副作用之前
  退出——不会盖掉在跑实例的记录，也不会碰它刚拉起的浏览器。HTTP 先开始应答，浏览器在
  后台拉起。两个会话同一时刻各自 `start` 时端口归先到的那台，后到的 client 直接复用它，
  两边都成功。

浏览器树残留**只回收记录在案的**，而登记本身先过形状校验再采信——实例记录是要拿去发
终止信号的名单：浏览器按 `--user-data-dir=` 的取值**整串相等**核对（不是子串），目录
必须像 Playwright 的一次性 profile；driver 按 pid + 进程启动时间 + 命令行特征核对。
别的项目残留的 Playwright 进程命令行再像也不碰，被手改的记录、被别的进程复用的 pid
也认不出来。服务被硬杀后 driver 与浏览器通常会自行退出，会留下孤儿的是 driver 被冻结 /
挂死的情况。attach 模式只有 driver 是本服务拉起的，用户自己的浏览器永不在回收范围内。

清理结果恒退出 0（它只是兜底，不该成为新的失败源）；只有命令行本身写错了才退出 2，
且**不执行任何清理**——把 `--orphans-only` 拼错时悄悄忽略它，等于对正在用的服务做了一次
完整清理。`browser-agent-cleanup --help` 看用法（同样不执行任何清理）。

**谁拉起谁清理**：服务是机器级多会话共享的单例，别的会话可能正在用它——只有自己拉起的
才在结束时负责收尾。`BrowserAgentClient.started_by_me` 就是这个事实：`start_service`
真正拉起了服务进程才为 True（服务已在运行的分支不置位）。

```python
with BrowserAgentClient() as client:
    client.ensure_service_running()
    ...  # 干活
    if client.started_by_me:      # 别人拉起的服务留给别人
        client.shutdown()
```

没这个事实时可退而用 `browser-agent-cleanup --orphans-only`（比如会话收尾 hook）：
服务在跑就什么都不动，服务已死才回收它记录在案的进程树残留并清实例记录。

**绝不按进程名全局查杀**：`pkill -f playwright` 这类命令会命中机器上其他项目的
Playwright、杀掉其他 agent 会话正在共享的本服务，attach 模式下误断连接还要用户
重新授权。
