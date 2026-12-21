# 命令与 HTTP API 参考

> 查询型速查：browser_agent 微服务的全部命令、参数与 HTTP 端点，按需 Ctrl+F。操作约束（降级层级 / AI 标准流程 / 资源预检 / 会话模型 / 认证会话机制 / 进程清理）见 [`SKILL.md`](../SKILL.md)。

## 命令参考

### 导航与页面

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `navigate` | `url?`, `wait_until?=networkidle`, `timeout?` | 导航到 URL（不给 `url` 则去 `base_url`；相对路径按 `base_url` 拼接），自动附加 page_summary。`timeout`（毫秒）是最多等到 `wait_until` 指定的加载阶段多久，转给 Playwright；不带时是它的缺省超时（配置项 `timeout`，缺省 30 秒）。到点超时，`error` 注明在等哪个加载阶段。`networkidle` 要求 500ms 内没有网络请求：长轮询、请求一个接一个的页面等不到它——这类页面写 `domcontentloaded`，再用 `wait_for` / `smart_wait` 等具体内容；页面本身加载得慢就带上更大的 `timeout`。超时只是不再等，页面里那次导航还在继续：先 `wait_for` 等页面上的内容——文档还没回来时 3 秒内再 `navigate` 同一地址会被中止（`net::ERR_ABORTED`），更晚的重试则从头加载。目标打不开时（连接被拒、域名解析不了、证书有问题、被另一次导航顶替、目标是个文件）`error` 带浏览器的错误码，`hint` 按它说原因与对策，要检查的地址就是 `error` 里点名的那个 |
| `reload` | `wait_until?=networkidle` | 刷新页面 |
| `go_back` | `wait_until?="load"` | 后退一页；无历史时 `went_back: false` 如实回报（不报错） |
| `get_title` | — | 页面 title |
| `get_url` | — | 当前 URL |
| `get_page_summary` | — | AI 友好页面摘要（title/url/h1/body/forms/alerts） |

### 点击（从精确到语义）

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `click` | `selector`, `button?=left`, `click_count?=1`, `delay?=0`, `position?` | CSS 选择器精确点击（底层，永远可用） |
| `click_xy` | `x`, `y`, `button?=left`, `click_count?=1`, `delay?=0` | 按视口坐标真实鼠标点击（move → down → up）；canvas/地图/视频/滑块等无 selector 目标，坐标取 `get_bounding_box` 中心，命中与否需事后核对 |
| `click_text` | `text`, `exact` | 按文字内容点击 |
| `click_by_id` | `id`(数字), `timeout?`, `text?` | 按 `get_interactive_elements` 清单 / `get_annotated_dom` 截图上的序号点击：三处按同一条规则取元素，编号指的是同一个元素。`text` 给清单里那一项的文字（非空字符串；输入框自己的文字是空的，给它的占位文字 / label / aria-label / title 也算）时先核对是不是它——编号是清单里的位置，清单之后页面变了、编号挪了位，对不上就不动。真实鼠标点击（经 Playwright 的可操作性检查：被挡住、不可见、不可用时到点报原因；`timeout` 转给 Playwright）。页面不出帧时（少见）不等那套检查，按坐标发真实鼠标事件，结果里带 `note`，被挡住的照样报得出。`clicked` 是实际点中的元素。编号只对列出清单那一刻的页面有效，页面变了要重新取 |
| `click_nth` | `selector`, `index?=0` | 点击 selector 匹配到的第 index 个元素（从 0 数） |
| `find_and_act` | `description`, `act?=click`, `value?`, `timeout?` | 语义匹配（元素的文字 / label / aria-label / placeholder / title 多源评分，无需 selector）并执行 `act`：`click` / `fill`（带 `value`）/ `check` / `get_text`。在整个页面的可交互元素里找；描述写元素上能看到的文字就对得上——元素叫「登录」，写「登录」「登录按钮」「点击登录」都行；动作相反的不算：页面上只有「添加好友」时「删除好友」是没找到；元素文字是「退出登录」「取消收藏」这类反义动词加描述时，描述只写「登录」「收藏」也不算——要它就照原文写。认不准就不动手：同分匹配到多个、或只是单个词碰巧对上时 `ok: false`，`error` 说为什么，`candidates` 列出候选（带 `id`、`text`、`selector`；`text` 是对得上的那段名字），用 `click_by_id`（`id` 加候选的 `text`）或 `click`（带 `selector`）指认。动作落在匹配到的那个元素上——真实输入事件，元素有没有 selector 都行；`timeout` 转给 Playwright。页面不出帧时（少见）不等 Playwright 的可操作性检查，按坐标发真实输入，`action_result` 里带 `note`，被挡住的照样报得出。整页都对不上时 `all_elements` 列出清单的前 60 项；动作没做成时 `error` 是原因（被谁挡住、不可见……），`action_result` 是细节 |

### 输入与表单

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `fill` | `selector`, `value` | 直接填入（底层） |
| `type` | `selector`, `text`, `delay?=0`, `clear_first?=true` | 逐字输入（`clear_first: false` 时接着已有的内容输入） |
| `clear` | `selector` | 清空输入框 |
| `press_key` | `key`, `selector?` | 按键（Playwright 键名，如 `Enter` / `Escape` / `Control+a`）；给 `selector` 时先聚焦该元素再按 |
| `fill_form` | `fields`({selector: value}), `timeout?` | 批量填表（下拉框选值，复选 / 单选按真值勾选）。`timeout`（毫秒）逐个转给 Playwright——每个字段等它出现、做动作各最多这么久（通常只用到其中一段），步骤时限是它乘字段数再加 8 秒。字段很多时步骤时限跟着变长：命令行客户端一次请求最多等 120 秒，Python API 给 `BrowserAgentClient(timeout=…)` 放宽。能填的都填；有字段没填上时 `ok: false`，`error` 列出是哪几个、为什么（带 Playwright 的线索），`results` 逐个记成败 |
| `form_analyze` | `form_selector?=form` | 分析表单结构，返回 fill_guide |
| `select` | `selector`, `value/label/index` | 下拉选择 |
| `check` / `uncheck` | `selector`（`check` 另有 `force?`） | 勾选 / 取消勾选复选框 |

### 等待

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `wait_for` | `selector`, `state?=visible`, `timeout?` | 等待元素出现/消失（`state`: visible / hidden / attached / detached） |
| `wait_for_text` | `text`, `timeout?` | 等待页面出现该文字 |
| `wait_for_stable` | `timeout?=10000` | 智能等待（网络静默+DOM稳定） |
| `smart_wait` | `condition`, `value?`, `timeout?=10000` | 精细单条件等待：`url_is` / `url_contains` / `url_changes` / `text_appears` / `text_disappears` / `selector_visible` / `selector_hidden` / `selector_count_gte`（`value` 写 `"5|.item"`）/ `network_idle` / `dom_stable` |
| `watch_for_change` | `conditions`, `timeout?=10000`, `poll_interval?=500` | 多条件监听，满足任一即返回（消除轮询）。条件：`text_appears` / `text_disappears`（带 `value`）、`url_contains`（带 `value`）、`url_changes`、`title_changes`、`element_visible` / `element_hidden`（带 `selector`） |
| `wait_ms` | `ms` | 固定延迟 |

### DOM 读取

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `get_text` / `get_all_text` | `selector` | 获取元素文本 |
| `get_attr` | `selector`, `attr` | 获取属性值 |
| `get_count` | `selector` | 元素数量 |
| `get_html` | `selector?`, `outer?=false` | 不给 `selector` 是整页的 HTML；给了是该元素的 innerHTML（`outer: true` 为 outerHTML） |
| `get_value` | `selector` | 输入框当前值 |
| `get_style` | `selector`, `prop` | 首个匹配元素的计算后 CSS 属性值（如 `color`） |
| `get_bounding_box` | `selector` | 首个匹配元素的位置与尺寸（视口 CSS 像素：x / y / width / height） |
| `is_visible` / `is_enabled` / `is_checked` | `selector` | 状态检查 |

### 高级感知（AI 友好）

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `get_a11y_tree` | `root_selector`, `interesting_only` | 无障碍语义树（SPA 首选） |
| `get_interactive_elements` | `limit?=50` | 可交互元素清单（当前渲染出来的链接、按钮、输入框、下拉框与 role=button / link / tab / menuitem）。每项的 `id` 是它的序号，与 `get_annotated_dom` 的标注号、`click_by_id` 的编号是同一个；`selector` 是最可靠的选择器推荐，没有就为 null（用 `find_and_act` 或 `click_by_id`）。编号只对列出清单那一刻的页面有效 |
| `get_annotated_dom` | — | 可交互元素标注截图；`elements` 里的 `id` 就是图上标的编号，与 `get_interactive_elements` 一致 |
| `extract` | `schema`, `wait_timeout` | 多框架结构化提取 |
| `snapshot_dom` / `get_dom_diff` | `get_dom_diff` 带 `snapshot` | DOM 快照；`get_dom_diff` 把 `snapshot_dom` 返回的快照与当前 DOM 对比，给出变化 |

### 截图

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `screenshot` | `path`, `full_page?=true`, `selector`, `clip`, `image_type?`, `quality?=80`, `scale?="css"\|"device"`, `return_base64?=false` | 全页/区域/元素截图（相对 `path` 按服务进程 cwd 写入，返回绝对路径）；`image_type` 缺省按 `path` 后缀推断（`.jpg` / `.jpeg` → jpeg，其余 png），显式指定的格式与后缀对不上时改写后缀（返回的 path 是最终路径）；`scale` 与 `return_base64` 对 `selector` 同样生效；含 fixed / sticky 且已滚动或弹窗打开时传 `full_page: false` 或 `clip` / `selector` |
| `clip_screenshot` | `selector`, `path?` | 元素截图（节省 Token）；`path` 缺省落报告目录（与执行报告同目录，返回绝对路径，认 `BROWSER_AGENT_REPORT_DIR`） |

### 多标签页与会话

标签页到用的时候才开：连接 / 启动浏览器、登记会话都不开标签页；命令批里第一条用到
页面的命令执行之前，服务才在会话自己的 context 里开一页（isolated 会话 = 它独占的
context；`user` 会话与 default 会话 = 共享的 default context）。只用得到文件的命令和
下表里自己建页的命令不开页。刚开出来的是空白页而本批没有 `navigate` 时，服务先导航到
`base_url`（在报告里记为一步，带 `auto: true`）；批里自带 `navigate`、或用的是收养的页时
不导航。这一步是服务插的，不是调用方的命令：只等到页面的 load 事件，最多等 8 秒；`base_url`
打不开时页面停在空白页，步骤带 `auto: true`、记为失败但不计入批的 `errors`（命令行也不把它
当失败打印）。批里在收养的页上挂的 `mock_route` 拦截随批结束一并撤掉。

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `new_tab` | `name` | 同 context 新标签（共享 cookie）；多会话下名称自动按会话隔离；会话还没有页时落在会话自己的 context |
| `new_isolated_session` | `name`, `profile?` | 隔离 context（独立 cookie；传 `profile` 同时注入登录态） |
| `new_shared_session` | `name` | 共享 default context 建会话页（attach 模式=用户真实 profile；关闭只关自建标签页） |
| `list_user_tabs` | — | 列出 default context 全部标签页（含用户已打开的；attach 模式定位用户 tab）：每项 `index`（按出表那一刻的列表编号）/ `title` / `url` / `managed`（是否已在服务注册）/ `key` |
| `adopt_tab` | `index?`, `url?`, `title?`, `active?`, `name?`, `activate?=true` | 用用户已打开的标签页——**仅限用户明确要求时**。指认方式给一种：`index`（`list_user_tabs` 的序号）、`url` / `title`（子串，不分大小写，可同时给）、`active: true`（正在看的那个——只在浏览器里只有一个标签页时认得出，见下）。按 `url` / `title` 匹配到多个时失败并带 `candidates`，没匹配到时带 `tabs`。收养页原样使用（不替它导航）。**收养只管它所在的这一批**：批结束即取消注册，绝不关闭；后面还要用它的批自己再指认一次。`activate` 缺省把这一页切到前台；不想动用户正在看的页时传 `activate: false`——连接期间浏览器不节流后台标签页，留在后台操作同样可靠（见下） |
| `switch_tab` / `close_tab` | `name` | 切换/关闭标签（attach 模式自建页切换不抢焦点；收养页激活、close 仅注销） |
| `get_session_context` | — | 状态快照：当前页的地址与标题、操作目标 `active_tab`、所在 context 的 cookie 数量、视口与 `base_url`、是否配了代理；另有三项是整个服务的、不分会话：已注册的标签页 `open_tabs`、context 名 `contexts`、待处理的下载 `downloads_pending`（会话还没有页面时地址与标题为空串） |

`adopt_tab` 的 `active: true` 只在浏览器里只有一个标签页（读得了页面状态的）时认得出：服务
连着浏览器期间对每个标签页都开了焦点模拟（Playwright 经 CDP 连接时做的），页面自报的前台
状态分不出真假——个个都自报正在显示、有焦点。标签页多于一个时失败并带候选
（`candidates`），一个都读不了时带全部标签页（`tabs`）：换 `index` 或 `url` / `title`
关键词重新指认。

服务连着浏览器期间，浏览器不节流任何标签页：后台标签页照常出帧、定时器不降频，网页自报
可见、有焦点（站点不会把它当成后台页）。这是上面那个焦点模拟带来的，服务断开即恢复。

收养只管它所在的这一批：批一结束，那一页就不再属于会话（只取消注册，浏览器里的页原样
留着）。每个要用用户已打开标签页的命令批——CLI 的每次 `run`、HTTP 同一会话的每个请求
——都在批首先 `adopt_tab`；没有指认的批（含 `/check`）用的是会话自己开的一页，不落在
之前收养的页上。批结束时会话回到这一批最近停在的自建页。`adopt_tab` 指到一个已在
服务注册的页（别的会话的自建页）时同样只管这一批。

`adopt_tab` 没成功时，同一批里后面用到页面的命令不执行（以「无可用页面」失败），也不另开
标签页——不会落到别的标签页上。命令自带的 `if_error_then` 降级命令照常执行，用到页面时
只用会话自己开的一页；降级链里又有一次成功的 `adopt_tab`，或降级链全部成功并在会话自己
的一页上跑过用到页面的命令时，后面的命令在那一页上继续。

### 网络拦截与下载

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `mock_route` | `url_pattern`, `response_data?` | 拦截当前页上匹配 `url_pattern`（glob）的请求，直接返回给定的 JSON 响应（`response_data.status` 缺省 200、`response_data.body` 缺省 `{}`） |
| `clear_routes` | — | 撤销当前页上由 `mock_route` 设的全部拦截 |
| `analyze_network` | — | 当前操作目标页记到的接口调用（地址、方法、状态码、请求体与响应体各截 500 字符）——页面开着就能读，报文带 `source: "live"`。需配置 `record_har_path`：服务登记过的页都记（隔离 context、收养的用户标签页也在内），只记地址像 API / JSON 或响应类型是 JSON 的请求，每个页留最近 500 条。没有操作目标页时退回读 HAR 文件（`source: "har"`）——那是服务自己建的 default context 关闭时落盘的那一份 |
| `wait_for_download` | `filename` | 等待页面给出的文件名为 `filename` 的下载完成（最多 30 秒），返回落盘的绝对路径（`~/.browser-agent/downloads/`） |

### iframe

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `list_frames` | — | 只读列出主文档**直系** iframe（文档顺序 `index` + `name/url/id/src`，便于指认）；嵌套 iframe 先进入外层再列；标记当前是否已在 frame 上下文 |
| `switch_frame` | `selector/name/url_contains` | 切换 iframe 上下文（失败时回显全部 frame 供选择） |
| `switch_to_main_frame` | — | 退出 iframe |

### 状态持久化

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `save_storage` | `path?` | 保存当前页所在 context 的完整状态（Playwright storageState）；`path` 缺省是 `~/.browser-agent/state.json` |
| `clear_storage` | — | 清除当前页所在 context 的 cookie 与页面 localStorage + 磁盘上的 cookies.json / state.json（不影响 profiles/）；会话还没有页时清它名下 context 的 cookie，`scope` 说明清在哪里（`page` / `context` / `none`） |
| `save_cookies` / `load_cookies` | `path?` | 当前页所在 context 的 Cookie 持久化；`path` 缺省是 `~/.browser-agent/cookies.json` |

### 认证会话（命名 profile）

profile 机制与项目接入写法见 [`SKILL.md`](../SKILL.md)「认证会话管理」。

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `save_profile` | `name`, `include_auth?` | 把当前活跃 context 的 storage_state 落盘为命名 profile（保留旧 auth 规则） |
| `load_profile` | `name`, `into?="new"`, `navigate?=true` | 加载登录态；`into="new"`（推荐，原子注入）建隔离 context 并把操作目标切到它的新页上（`navigate: false` 则停在空白页），`into="current"` 注入当前页。`into="new"` 建的 context 以 profile 名为键（`profile::<名字>`），不随会话关闭；它那一页在没有会话把它当操作目标之后由页级空闲回收关闭。要导航且 profile 有 `auth.origin` 时结果带 `navigated`：`false` 是登录态注入了、但 origin 没打开，`navigation_error` 是原因 |
| `has_profile` | `name` | 查询 profile 是否存在 |
| `list_profiles` | — | 列出所有 profile 元数据（**绝不返回 token 内容**） |
| `delete_profile` | `name` | 删除 profile |
| `check_auth` | `name?` | 按 `auth.check` 判定登录态是否有效（不给 name 则查当前活跃 profile）。规则要读页面（`js` / `url_pattern`）而 profile 的 `origin` 打不开时判不了：`ok: false`、`authenticated: null`、`error` 说打不开的原因（不是登录态失效）；`cookie_exists` 不读页面，照常判定 |
| `ensure_auth` | `name?`, `login_commands?` | `name` 是已有的 profile 时：按它的 `auth.check` 判定，有效就复用并把操作目标切到它的页上；失效就在 profile 自己的隔离 context 里执行 `login_commands`（任意命令序列）→ 再判定 → 通过则落盘。profile 不存在、文件读不出来、或没有 `auth.check` 时直接失败、什么都不执行（判不了登录态）：新登录态在登录后用 `save_profile` 存，判定规则写进 profile 文件的 `auth.check`。不给 `name` 时只在当前页上执行 `login_commands`。登录命令一条没做成就停：`result` 是 `login_failed`，`error` 说是第几条、为什么，`steps` 是每条登录命令的成败（每条的时限与命令批里的同一条规则）；登录命令都成功了但没通过判定是 `unauthenticated`，`origin` 打不开判不了是 `check_failed`，登录了但 profile 没存上是 `save_failed`。作为命令放进命令批时整条受步骤时限约束（缺省 38 秒），流程长就走 `POST /auth/ensure` 或给它带 `timeout` |

### 站点经验（site-patterns）

机制与读写契约见 [`SKILL.md`](../SKILL.md)「站点经验」。存于 `~/.browser-agent/site-patterns/`，纯文件操作，无需浏览器。

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `list_sites` | — | 列出全部站点经验元数据（域名/别名/更新日期/条目数） |
| `read_site` | `domain` / `url` / **自由文本** | 匹配（精确 > 子域名 > 别名 > 自由文本子串）并返回经验全文；未命中返回已知域名清单。自由文本让用户原话（「去小红书搜xx」）直接对上经验域名——先验在选入口之前就该可用 |
| `write_site` | `domain`, `aliases?`, `platform?`, `patterns?`, `pitfalls?` | 追加带日期条目（只追加不覆盖；域名做路径穿越校验） |
| `delete_site` | `domain` | 删除该域名的经验文件 |

`navigate` 到已积累的域名时，响应自动附 `site_experience` 提示（domain/match_type/updated）。

### 本地浏览器资源检索

从本机 Chromium 系浏览器的**书签 / 历史**检索 URL（公网搜不到的内部系统、之前看过的页面）。
纯本地只读操作（历史库复制到临时文件后只读查询），不触碰浏览器进程、无需服务在运行。

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `search_local` | `keywords`（别名 `keyword`）, `only?`, `browser?`, `limit?`, `since?`, `sort?` | 多词 AND 匹配标题+URL；`only=bookmarks\|history`；`browser` 限定浏览器名；`since=1d\|7h\|30m\|YYYY-MM-DD`（仅历史）；`sort=recent\|visits`；`limit` 0=不限。书签无关键词时不检索 |

CLI 等价：`browser-agent-client find-url [关键词…] [--only …] [--browser …] [--limit N] [--since …] [--sort …]`

### 其他

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `eval_js` | `script`, `selector`, `isolated?` | 执行 JS（底层万能工具）；`isolated: true` 在隔离环境执行——页面改写 DOM API（反自动化站点）不影响结果，代价是看不到页面 JS 全局变量、只作用于主文档 |
| `hover` | `selector` | 鼠标悬停 |
| `hover_submenu` | `hover_selector`, `click_selector?`, `wait_after_hover?=600` | 悬停以触发下拉菜单，再可选点击其中的子菜单项；子菜单项不可见时返回已出现的菜单文本清单 |
| `scroll` | `selector?`, `x?=0`, `y?=500`, `direction?` | 滚动页面或某个元素；`direction=top\|bottom` 直接滚到页面顶/底（scrollHeight，触发懒加载），与 `selector` / `x` / `y` 互斥 |
| `scroll_to_element` | `selector` | 把元素滚进视口 |
| `scroll_until_found` | `selector`, `max_scrolls?=10`, `scroll_step?=800`, `timeout_per_scroll?=1000` | 向下逐屏滚动，直到元素出现 |
| `upload_file` | `selector`, `files`（路径或路径数组） | 给 file input 设置本地文件（绕过文件对话框）；多文件上传传数组。单个文件也可以用 `file_path` 给 |
| `drag_and_drop` | `source`, `target` | 把源元素拖到目标元素（两个都是选择器） |
| `drag_drop` | `source_selector`, `target_selector` 或 `target_x` / `target_y`, `steps?=15` | 模拟人工拖拽（按下 → 分步移动 → 松开），目标可以是元素或坐标；源元素或目标元素不存在 / 不可见时返回错误与 `ai_hint` |
| `detect_captcha` | — | 探测验证码 |
| `get_page_health` | — | JS 错误/资源失败/性能指标 |
| `assert_text` / `assert_value` | `selector`, `expected` | 断言元素文本包含期望值 / 输入框的值等于期望值 |
| `assert_url` / `assert_visible` | `expected` / `selector` | 断言当前地址包含期望值 / 元素可见 |

### 宏指令（批级）

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `loop` | `selector`, `commands`, `limit?=20`（至多 100） | 对 selector 匹配的每个元素循环执行一组命令；命令里的 `{{index}}`（从 0 数）/ `{{index_1based}}` / `{{count}}` 会换成本次迭代的值，每次迭代的子命令结果在 `data.results` 里 |
| `multi_page_batch` | `urls`, `schema?`, `limit?=10`, `delay_ms?=800` | 依次导航到一批 URL，给了 `schema` 就每页提取一次；每个 URL 的结果在 `data.results` 里 |

两个宏指令的子命令 / 某个 URL 失败时，这一步算失败（批的 `ok` 为 false，`stop_on_error` 与
`if_error_then` 照常生效）。`/macro/save` 存的宏只在服务进程的内存里，服务重启即丢。

### 通用参数（任意命令可附加）

| 参数 | 说明 |
| --- | --- |
| `stop_on_error` | 这一步失败时中止后续命令（带 `if_error_then` 且降级命令全部成功时不中止） |
| `comment` | 步骤备注 |
| `max_response_chars` | 限制响应大小（防上下文爆炸） |
| `if_error_then` | 步骤失败后执行的备用命令链（命令报失败、步骤超时都算），每个降级命令至少限 30 秒（时限同主循环那一步的规则，见 `timeout`）；全部成功时原步骤的失败不计入批的 `errors`，批仍可 `ok`；没有全部成功时这一步算失败 |
| `timeout` | 命令超时（毫秒），须为正数。不带它：步骤时限只做兜底，缺省配置下是 38 秒（`wait_for` 68 秒）——Playwright 的缺省超时（配置项 `timeout`，缺省 30 秒）先到点，由它报失败，`error` 带原因（被哪个元素遮挡、不可见、未启用、还在等哪个元素、导航在等哪个加载阶段）。带了它：`navigate` / `wait_for` / `wait_for_text` / `smart_wait` / `watch_for_change` / `wait_for_stable` 与交互命令（`click` / `click_text` / `click_nth` / `click_by_id` / `find_and_act` / `type` / `fill` / `clear` / `select` / `check` / `uncheck` / `hover`）的步骤时限是其值加 8 秒，其余命令的步骤时限就是它。`navigate` 与交互命令的 `timeout` 转给 Playwright，到点同样带原因；`fill_form` 的 `timeout` 逐个字段转给 Playwright，步骤时限是它乘字段数再加 8 秒。写坏了的（不是正数）命令不执行，报「timeout 需为正数（毫秒）」 |

`stop_on_error`、`if_error_then`、`comment` 对两个批级宏指令同样生效；`timeout` 与
`max_response_chars` 不作用于宏指令本身。`if_error_then` 链里的降级命令只认 `comment`；
链里不能放宏指令。降级链与宏指令的子命令时限不低于 30 秒（`multi_page_batch` 的 `extract`
不低于 15 秒），命令自己的超时更长时按 `timeout` 的规则放长。

## HTTP API

**调用约束**：带 body 的请求必须 `Content-Type: application/json`（否则 415）；带浏览器
`Origin` 头一律 403（浏览器页面不是本服务的客户端——防任意网页跨站驱动本机服务）；
`Host` 必须为回环主机名（防 DNS rebinding）；请求体**按端点校验字段**：顶层必须是
JSON 对象，不认识的字段、类型不对、缺必填字段一律 400，报错写明是哪个字段、应为
哪种类型并列出可用字段（`rejected` 为 `json-not-object` / `json-invalid` /
`unknown-field` / `bad-field` / `missing-field`）；类型对、取值不对的（命令数组里某条
不合格、枚举、取值范围、地址格式）再说明具体是哪里不对，且不回显请求内容。业务端点恒返 200（成败看 `ok`
字段），协议级拒绝（400/403/415/409）用真实状态码。curl 示例：

```bash
curl -s http://127.0.0.1:7788/status
curl -s -X POST http://127.0.0.1:7788/run -H "Content-Type: application/json" \
     -d '{"commands":[{"action":"get_title"}]}'
browser-agent-client run '[{"action":"get_title"}]' --port=7788       # 与上面两条等价：标准输出是同一份应答的 JSON
```

命令数组里某一条不是命令对象（缺非空字符串 `action`）时，400 报文指明是第几条、哪里
不对，且不回显请求内容——例如把请求体的形状照搬进了命令数组（`"commands":
[{"commands": […]}]`）会直接提示「不要再包一层」。

```text
GET  /status          健康检查（`GET /` 与它相同）；含 browser_mode / site_patterns（域名+别名）/
                      browser_starting / browser_error / sandbox / config_file /
                      log_file / user_data_dir / instance_id / pid / started_at /
                      revision / maintenance / tab_idle_sec）
POST /session/start   登记会话 / 重新拉起浏览器（context: "isolated" | "user"；可带实例级
                      配置 base_url / headless / slow_mo / viewport_w / viewport_h——只作用于它
                      触发的浏览器冷启动，不改服务级配置；浏览器已在运行则不生效、
                      以 ignored + warning 列出没被采用的键）。不开标签页
POST /session/reset   重置页面：在会话的 context 里新开一页替换当前操作目标
POST /session/refresh 清除当前会话 cookies + storage（共享用户上下文中拒绝执行；会话还没有
                      页面时没有可清的内容，返回无活跃页面）
POST /session/stop    关闭单个会话（managed 最后一个会话关闭时关浏览器；attach 只断开连接）
POST /run             执行命令批次 {commands: [{action, ...}], compact?, report?}；第一条用到
                      页面的命令之前为会话开页（见「多标签页与会话」）
POST /check           预设检验套件 {type: full|panels|dom|perf|a11y|interact|all}；会话还没有
                      页时先开一页
GET  /sites           站点经验列表
GET  /site            读取站点经验（?domain= / ?url= / 用户原话，支持自由文本匹配）
POST /site            追加站点经验 {domain, aliases?, platform?, patterns?, pitfalls?}
GET  /attach/discover 列出可附着的本机浏览器（含远程调试 TCP 探测状态、应用数据根目录
                      文件夹名、Agent 下一步清单 next_steps）
POST /attach/select   保存附着偏好 {attach_dir | cdp_endpoint | forget}（重启服务后生效；
                      message 如实说明重启后会不会按它连接——显式配置优先于偏好）
POST /macro/save      保存宏 {name, commands}
POST /macro/run       运行宏 {name}
GET  /macro/list      列出宏
GET  /auth/profiles   列出所有 profile 元数据（不含 token 内容；纯文件读，不拉浏览器）
POST /auth/ensure     确保已登录：{profile, login_commands} — 有效则复用，失效则执行登录命令并落盘；profile 不存在、文件读不出来或没有判定规则时直接拒
                      （不登记会话、不开页）
GET  /stream          SSE 实时推送
POST /shutdown        维护端点，实例门控：body 须带当前 instance_id（先 GET /status 取得）；
                      不匹配 409 + 回显当前 instance_id；受理即进入 maintenance——排水期间
                      /run /session/start|reset|refresh|stop /check /auth/ensure
                      /auth/profiles /macro/run 拒绝新请求（ok=false + maintenance=true）；
                      /status /sites /macro/list /attach/* /shutdown 仍可用（排水中
                      同 instance_id 的关停重试得到 ok:true「正在关停」，过期 id 恒 409）。
                      driver 挂死时也不会卡死：关浏览器限时，超时按记录在案的进程树
                      回收残留后照常退出
```

`/status` 的字段：

| 字段 | 含义 |
| --- | --- |
| `service` / `version` / `status` | 服务名（`browser_agent`）、版本、`running` |
| `instance_id` / `pid` / `started_at` | 服务实例身份：进程内 UUID、进程号、启动时间——确认连的是同一个实例（关停要带 `instance_id`） |
| `revision` | 核心源码指纹：升级代码后旧服务仍在跑可被识别（升级需重启服务生效） |
| `port` | 这个实例监听的端口 |
| `maintenance` | 关停维护态：排水期间拒绝变更类请求 |
| `browser_active` / `browser_starting` / `browser_error` | 浏览器在不在跑；是否正在连接（attach 时≈等待用户在浏览器点「允许」）；最近一次浏览器启动失败的原因（`null` = 没有失败在身） |
| `browser_mode` / `attach` | `managed` 或 `attach`；attach 连上后 `attach` 给出目标目录 / 端点 / 调试端口 |
| `base_url` / `headless` / `headless_auto` | **当前生效**的实例级配置：浏览器在跑就是它启动时采用的那一套（请求带入的实例级配置只作用于那一次冷启动），否则是服务级配置；`headless_auto: true` 表示无头是无显示环境自动判定的，不是配置设的 |
| `session_id` / `sessions` | 当前会话的 id（由 `/session/start`、`/session/refresh` 切换；会话关闭后换成剩下的任一个）；每个会话的 `session_id` / `owner` / `active_tab`（会话还没有页面时是它自己那一页的键）/ `context_mode` / `idle_sec` / `age_sec` |
| `current_url` | 最近一个带页面的命令批所操作页面的地址；浏览器没连、或还没有任何会话开过页时为 `null` |
| `active_batches` | 正在执行的命令批数 |
| `queue_timeout_sec` / `idle_shutdown_sec` / `tab_idle_sec` | 三个运行时阈值的当前取值（秒；见 README 的环境变量表） |
| `sandbox` | Chromium 沙箱状态：`on` / `off`（带 `reason`）/ `degraded`（带 `reason`），attach 模式为 `null` |
| `site_patterns` | 已积累的站点经验（域名 + 前 5 个别名） |
| `config_file` | 生效的配置文件路径（空串 = 全部默认值） |
| `log_file` | 这个实例的全生命周期日志路径（排障先看） |
| `user_data_dir` | 用户数据目录 |

命令失败时，步骤记录除 `error` 外还带命令自己给出的细节（`data`：如 `adopt_tab` 的
候选清单 `candidates` / `tabs`；未知命令时有相近的命令就在 `ai_hint` 里列出来，完整的支持
名单在 `error` 里），`hint.possible_cause` / `hint.suggestion` 是给 AI 的原因与对策（超时类
失败跟着报文里的线索走；目标没打开时按 Chromium 的错误码说原因——连接被拒、域名解析不了、
证书有问题、被另一次导航顶替、目标是个文件——要检查的地址取自 `error`；其余按错误类型给；
命令自己报的失败（没找到、认不准、参数不对、无可用页面）`possible_cause` 就是 `error` 那句——
不按关键词猜，报文里带着浏览器透传的线索或网络错误码时才跟着那条走；认不出类型的报错也是
报错那句；命令自己给了建议时 `suggestion` 用它的）。命令抛出异常时 `error` 是报错的首行（首行只是个
以冒号结尾的开头时接上下一行）；带 Call log 的 Playwright 报错再附最关键的一条线索（被哪个
元素遮挡、不可见、未启用、还在等哪个元素、导航在等哪个加载阶段）。`hint.screenshot_base64`
是尽力附上的视口截图：截图要等页面稳定、字体加载完，最多等 5 秒，等不到就不附。

**退出码**（agent 脚本可据此分支，不必解析输出文本）：

- `browser-agent-client`：`0` 成功（浏览器真正可用）；`1` 硬失败（服务起不来——含端口
  被占 / 资源预检未通过 / 浏览器启动失败）或命令行用法有误（不认识的参数 / 子命令、
  整数位不是整数，指明是哪一个）；`2` 需要用户动作（attach 等待授权弹窗、目标浏览器
  未开 / 未开调试开关）或配置有误（配置文件 / 环境变量 / 命令行参数的**取值**有错，
  指明哪一项）——处理完重试即可。服务进程启动即退出时，client 立刻带出退出码与服务
  日志末尾。
- `browser-agent-server`：`0` 正常退出；`2` 配置有误、端口被占或不认识的参数（原因打到
  stderr 与日志文件）；`1` 缺少依赖（aiohttp）。
- `browser-agent-cleanup`：恒 `0`；只有命令行本身写错才是 `2`，且不执行任何清理。

带 `-h` / `--help` 的命令行不算用法有误——三个入口都只打印用法并退出 0，什么都不做。

CLI 补充：

```text
browser-agent-client find-url [关键词…] [--only bookmarks|history] [--browser <名>]
                               [--limit N] [--since 1d|7h|YYYY-MM-DD] [--sort recent|visits]
browser-agent-client attach --probe <应用数据根目录下的文件夹>   # 清单外浏览器受控探测
browser-agent-client run '<命令数组的JSON | JSON文件路径>' --port 7788
                       # 执行命令批：入参直接是 [{"action": …}, …]，或单条 {"action": …}
                       # 标准输出 = POST /run 的应答（一份 JSON，一行，原样可解析）；check 同理回 /check 的应答。
                       #   失败步骤的截图落成文件放在报告旁（跟着报告保留、报告清理时一并删），
                       #   应答里 hint.screenshot_path 是它的路径
                       #   （应答里原是 hint.screenshot_base64）。起服务、摘要、报告路径、哪一步失败这些
                       #   过程信息走标准错误；退出码不变
                       # 不要包一层 {"commands": …}（那是 HTTP 请求体的形状）；带 BOM 的 JSON 文件也认（UTF-8 / UTF-16）
                       # 入参不对（多包一层 / 某条不合格 / 空批次 / 坏 JSON / 文件不存在）
                       # 直接退出 1 并指明原因，不启动服务
browser-agent-server [--port 7788] [--url http://…] [--headless] [--slow-mo N]
                      [--http-proxy http://…] [--no-storage] [--no-stealth] [--no-sandbox]
                      [--attach [--attach-dir <浏览器数据目录> | --cdp-endpoint <端点>]]
                       # 裸地址 http://… 等同 --url；--no-storage 不加载登录态、--no-stealth 关 stealth、
                       # --no-sandbox 关 Chromium 沙箱。完整参数与端点清单：browser-agent-server --help
browser-agent-cleanup [--port 端口] [--orphans-only]
                       # 不带 --port：看全部实例记录，目标 = 配置端口上的那台（默认 7788）；
                       #   其余记录里已死实例的残留一并回收，在运行的原样不动
                       # 带 --port N：只看端口 N 的那一条记录——在运行就关停它，已死就回收它的
                       #   残留；别的端口的记录（在运行的、已死的）都不碰
                       # --orphans-only：绝不关停任何在运行的服务，只回收已死实例的残留
                       # 清理结果恒退出 0；只有命令行本身写错才退出 2，且不执行任何清理
```

**不带参数的清理不是只读检查**：它会关停配置端口上的那台实例。只想看看 / 回收已死
实例的残留，用 `--orphans-only`。

三个入口（client / server / cleanup）都支持 `-h` / `--help`：放在任意位置都只打印用法、
退出 0——先于参数校验，同一行里还有拼错的参数也算问用法；不启动、不清理任何东西。

参数解析是严格的：不认识的参数 / 子命令直接退出码 1 并指出是哪一个（不会被悄悄忽略；
唯一的例外就是上面说的问用法）；
取值型参数两种写法都认（`--port 8000` / `--port=8000`）。没显式给的参数按配置文件解析，
client 只把显式给出的参数下发给服务端；`--headless` 只管无头，不碰 `slow_mo`。
`sites` / `find-url` / `attach` 的位置参数是自由文本，哪怕长得像 http 地址也不会被当成
`--url`。

## 进程清理与实例记录

- **实例记录**：每个服务实例在 `~/.browser-agent/run/<端口>.json` 记下 pid、端口、
  实例 id，以及它拉起的浏览器树身份（driver pid + 进程启动时间 / 浏览器 pid / 本次
  启动独有的 user-data-dir）。同机多实例各写各的文件，互不覆盖。端口是实例的身份：
  服务启动第一步就是真的绑定并监听端口，拿不到就在产生任何副作用之前退出；HTTP 先
  开始应答，浏览器在后台拉起。
- **服务自己收尾**：浏览器一拉起（含半途失败）就登记进程树；关闭没关干净、服务退出、
  同端口的新实例启动时，都按登记回收残留（等过一轮再列一遍进程表，浏览器临死前才
  拉起的子进程也收走）；确认没有残留才删实例记录。关浏览器限时（8 秒），driver
  挂死也不会把服务卡在维护态。
- **登记先过形状校验再采信**：浏览器按 `--user-data-dir=` 的取值整串相等核对，目录必须像
  Playwright 的一次性 profile；driver 按 pid + 启动时间 + 命令行特征核对——被手改的记录、
  被别的进程复用的 pid 都认不出来，也就不会误杀。
- **清理工具**只认这些记录。不带 `--port`：看全部记录，只关停配置端口上的那台
  （别的会话可能在用其他端口上的实例，它们原样不动），已死实例的残留一并回收；带
  `--port N`：只看那一条记录。对要关停的实例做身份三重核对（实例记录 →
  HTTP /status 的 pid 与实例 id → 进程命令行）后再优雅关停 → 进程树终止 → 强杀。
  回收之后确认登记的树已经收干净才清记录：还有没收走的成员、或进程表读不到时，
  记录留着，下一次清理接着收。没有记录就不回收（宁可放过），绝不按进程名全局查杀。
