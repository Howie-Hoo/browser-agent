# 命令与 HTTP API 参考

> 查询型速查：browser_agent 微服务的全部命令、参数与 HTTP 端点，按需 Ctrl+F。操作约束（降级层级 / AI 标准流程 / 资源预检 / 会话模型 / 认证会话机制 / 进程清理）见 [`SKILL.md`](../SKILL.md)。

## 命令参考

### 导航与页面

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `navigate` | `url`, `wait_until` | 导航到 URL，自动附加 page_summary |
| `reload` | `wait_until` | 刷新页面 |
| `go_back` | `wait_until?="load"` | 后退一页；无历史时 `went_back: false` 如实回报（不报错） |
| `get_title` | — | 页面 title |
| `get_url` | — | 当前 URL |
| `get_page_summary` | — | AI 友好页面摘要（title/url/h1/body/forms/alerts） |

### 点击（从精确到语义）

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `click` | `selector`, `button`, `click_count` | CSS 选择器精确点击（底层，永远可用） |
| `click_xy` | `x`, `y`, `button`, `click_count`, `delay` | 按视口坐标真实鼠标点击（move → down → up）；canvas/地图/视频/滑块等无 selector 目标，坐标取 `get_bounding_box` 中心，命中与否需事后核对 |
| `click_text` | `text`, `exact` | 按文字内容点击 |
| `click_by_id` | `id`(数字) | 按 get_annotated_dom 序号点击 |
| `find_and_act` | `description`, `act`, `value` | 语义匹配（无需 selector） |

### 输入与表单

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `fill` | `selector`, `value` | 直接填入（底层） |
| `type` | `selector`, `text`, `delay` | 逐字输入 |
| `fill_form` | `fields`({selector: value}) | 批量填表 |
| `form_analyze` | `form_selector` | 分析表单结构，返回 fill_guide |
| `select` | `selector`, `value/label/index` | 下拉选择 |
| `check` / `uncheck` | `selector` | 复选框操作 |

### 等待

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `wait_for` | `selector`, `state`, `timeout` | 等待元素出现/消失 |
| `wait_for_stable` | `timeout` | 智能等待（网络静默+DOM稳定） |
| `smart_wait` | `condition`, `value`, `timeout` | 精细单条件等待 |
| `watch_for_change` | `conditions`, `timeout` | 多条件监听（消除轮询） |
| `wait_ms` | `ms` | 固定延迟 |

### DOM 读取

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `get_text` / `get_all_text` | `selector` | 获取元素文本 |
| `get_attr` | `selector`, `attr` | 获取属性值 |
| `get_count` | `selector` | 元素数量 |
| `get_html` | `selector`, `outer` | innerHTML/outerHTML |
| `get_value` | `selector` | 输入框当前值 |
| `is_visible` / `is_enabled` / `is_checked` | `selector` | 状态检查 |

### 高级感知（AI 友好）

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `get_a11y_tree` | `root_selector`, `interesting_only` | 无障碍语义树（SPA 首选） |
| `get_interactive_elements` | `limit` | 可交互元素清单 |
| `get_annotated_dom` | — | 可交互元素标注截图 |
| `extract` | `schema`, `wait_timeout` | 多框架结构化提取 |
| `snapshot_dom` / `get_dom_diff` | — | DOM 快照与变化对比 |

### 截图

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `screenshot` | `path`, `full_page`, `selector`, `clip`, `image_type?="png"`, `quality?=80`, `scale?="css"\|"device"` | 全页/区域/元素截图（传入的相对 `path` 按服务进程 cwd 写入，返回绝对路径）；`image_type: "jpeg"` + `quality` 省 token（内容型页面比 PNG 小 3~5 倍）；`scale: "css"` 高分屏上出图更小 |
| `clip_screenshot` | `selector`, `path`, `padding` | 元素截图（节省 Token）；`path` 缺省落报告目录（与执行报告同目录，返回绝对路径，认 `BROWSER_AGENT_REPORT_DIR`） |

### 多标签页与会话

标签页到用的时候才开：连接 / 启动浏览器、登记会话都不开标签页；命令批里第一条用到
页面的命令执行之前，服务才在会话自己的 context 里开一页（isolated 会话 = 它独占的
context；`user` 会话与 default 会话 = 共享的 default context）。只用得到文件的命令和
下表里自己建页的命令不开页。刚开出来的是空白页而本批没有 `navigate` 时，服务先导航到
`base_url`（在报告里记为一步）；批里自带 `navigate`、或用的是收养的页时不导航。

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `new_tab` | `name` | 同 context 新标签（共享 cookie）；多会话下名称自动按会话隔离；会话还没有页时落在会话自己的 context |
| `new_isolated_session` | `name`, `profile?` | 隔离 context（独立 cookie；传 `profile` 同时注入登录态） |
| `new_shared_session` | `name` | 共享 default context 建会话页（attach 模式=用户真实 profile；关闭只关自建标签页） |
| `list_user_tabs` | — | 列出 default context 全部标签页（含用户已打开的；attach 模式定位用户 tab）：每项 `index` / `title` / `url` / `managed`（是否已在服务注册）/ `key` |
| `adopt_tab` | `index?`, `url?`, `title?`, `active?`, `name?`, `activate?=true` | 用用户已打开的标签页——**仅限用户明确要求时**。指认方式给一种：`index`（`list_user_tabs` 的序号）、`url` / `title`（子串，不分大小写，可同时给）、`active: true`（正在看的那个）。匹配到多个时失败并带 `candidates`，没匹配到时带 `tabs`。收养页原样使用（不替它导航）；不再有会话用它时只取消注册，绝不关闭。`activate` 缺省把这一页切到前台——后台标签页的定时器与渲染会被浏览器节流，操作结果不可靠；不想动用户正在看的页时传 `activate: false` |
| `switch_tab` / `close_tab` | `name` | 切换/关闭标签（attach 模式自建页切换不抢焦点；收养页激活、close 仅注销） |

`adopt_tab` 的 `active: true`：每个浏览器窗口各有一个正在显示的页，其中恰好一个拿到焦点、
或者只有一个在显示时才算指认成功；其余情况失败并列出候选（`candidates`），换 `index`
或关键词重新指认。`adopt_tab` 没成功时，同一批里后面用到页面的命令不执行（以
「无可用页面」失败），也不另开标签页——不会落到别的标签页上；`if_error_then` 的降级
命令照常执行。

### iframe

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `list_frames` | — | 只读列出主文档**直系** iframe（文档顺序 `index` + `name/url/id/src`，便于指认）；嵌套 iframe 先进入外层再列；标记当前是否已在 frame 上下文 |
| `switch_frame` | `selector/name/url_contains` | 切换 iframe 上下文（失败时回显全部 frame 供选择） |
| `switch_to_main_frame` | — | 退出 iframe |

### 状态持久化

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `save_storage` | `path` | 保存完整会话状态（单一 state.json） |
| `clear_storage` | — | 清除当前页所在 context 的 cookie 与页面 localStorage + 磁盘上的 cookies.json / state.json（不影响 profiles/）；会话还没有页时清它名下 context 的 cookie，`scope` 说明清在哪里（`page` / `context` / `none`） |
| `save_cookies` / `load_cookies` | `path` | Cookie 持久化 |

### 认证会话（命名 profile）

profile 机制与项目接入写法见 [`SKILL.md`](../SKILL.md)「认证会话管理」。

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `save_profile` | `name`, `include_auth?` | 把当前活跃 context 的 storage_state 落盘为命名 profile（保留旧 auth 规则） |
| `load_profile` | `name`, `into?="new"`, `navigate?=true` | 加载登录态；`into="new"`（推荐，原子注入）建隔离 context，`into="current"` 注入当前页 |
| `has_profile` | `name` | 查询 profile 是否存在 |
| `list_profiles` | — | 列出所有 profile 元数据（**绝不返回 token 内容**） |
| `delete_profile` | `name` | 删除 profile |
| `check_auth` | `name?` | 按 `auth.check` 判定登录态是否有效（不给 name 则查当前活跃 profile） |
| `ensure_auth` | `name?`, `login_commands?`, `into?` | profile 有效则复用；否则执行 `login_commands`（任意命令序列）→ 再 check → 落盘 |
| `new_isolated_session` | `name`, `profile?` | 建隔离 context；传 `profile` 则同时注入其登录态 |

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
| `search_local` | `keywords`, `only?`, `browser?`, `limit?`, `since?`, `sort?` | 多词 AND 匹配标题+URL；`only=bookmarks\|history`；`browser` 限定浏览器名；`since=1d\|7h\|30m\|YYYY-MM-DD`（仅历史）；`sort=recent\|visits`；`limit` 0=不限。书签无关键词时不检索 |

CLI 等价：`browser-agent-client find-url [关键词…] [--only …] [--browser …] [--limit N] [--since …] [--sort …]`

### 其他

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `eval_js` | `script`, `selector`, `isolated?` | 执行 JS（底层万能工具）；`isolated: true` 在隔离环境执行——页面改写 DOM API（反自动化站点）不影响结果，代价是看不到页面 JS 全局变量、只作用于主文档 |
| `hover` / `hover_submenu` | `selector` | 鼠标悬停 |
| `scroll` / `scroll_to_element` / `scroll_until_found` | `scroll` 另有 `direction=top\|bottom` | 滚动操作；direction 直接滚到页面顶/底（scrollHeight，触发懒加载） |
| `upload_file` | `selector`, `files`（路径或路径数组） | 给 file input 设置本地文件（绕过文件对话框）；多文件上传传数组 |
| `drag_and_drop` / `drag_drop` | `source`, `target` | 拖拽操作 |
| `detect_captcha` | — | 探测验证码 |
| `get_page_health` | — | JS 错误/资源失败/性能指标 |
| `assert_text` / `assert_url` / `assert_visible` / `assert_value` | — | 断言 |

### 宏指令（批级）

| 命令 | 参数 | 说明 |
| --- | --- | --- |
| `loop` | `selector`, `commands`, `limit` | 对 selector 匹配的每个元素循环执行命令（支持 `{{index}}`/`{{count}}` 占位） |
| `multi_page_batch` | `urls`, `schema`, `limit`, `delay_ms` | 跨页批量提取 |

### 通用参数（任意命令可附加）

| 参数 | 说明 |
| --- | --- |
| `stop_on_error` | 步骤失败时中止后续命令 |
| `comment` | 步骤备注 |
| `max_response_chars` | 限制响应大小（防上下文爆炸） |
| `if_error_then` | 失败时执行的备用命令链 |
| `timeout` | 命令超时（ms） |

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
browser-agent-client run '[{"action":"get_title"}]' --port=7788       # 命令行等价写法（见下方 CLI 补充）
```

命令数组里某一条不是命令对象（缺非空字符串 `action`）时，400 报文指明是第几条、哪里
不对，且不回显请求内容——例如把请求体的形状照搬进了命令数组（`"commands":
[{"commands": […]}]`）会直接提示「不要再包一层」。

```text
GET  /status          健康检查（含 browser_mode / site_patterns（域名+别名）/
                      browser_starting / browser_error / sandbox / config_file /
                      log_file / user_data_dir / instance_id / pid / started_at /
                      revision / maintenance / tab_idle_sec）
POST /session/start   登记会话 / 重新拉起浏览器（context: "isolated" | "user"；可带实例级
                      配置 base_url / headless / slow_mo / viewport_w / viewport_h——只作用于它
                      触发的浏览器冷启动，不改服务级配置；浏览器已在运行则不生效、
                      以 ignored + warning 列出没被采用的键）。不开标签页
POST /session/reset   重置页面：在会话的 context 里新开一页替换当前操作目标
                      （当前是收养的用户标签页时只取消注册，不动它）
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
POST /auth/ensure     确保已登录：{profile, login_commands, into} — 失效则执行登录命令并落盘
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

`/status` 的服务实例字段：`instance_id`（进程内 UUID）+ `pid` + `started_at` 用于确认
连的是同一个实例；`revision` 是核心源码指纹——升级代码后旧服务仍在跑可被识别
（升级需重启服务生效）；`browser_starting: true` 表示浏览器连接中（attach 时≈等待
用户在浏览器点「允许」）；`browser_error` 是最近一次浏览器启动失败的原因（`null` =
没有失败在身）；`sandbox` 是 Chromium 沙箱状态（`on` / `off` / `degraded`，attach
模式为 `null`）；`log_file` 是全生命周期日志路径（排障先看）。`base_url` / `headless`
报的是**当前生效**的值：浏览器在跑就是它启动时采用的那一套（请求带入的实例级配置只
作用于那一次冷启动），否则是服务级配置。`current_url` 是当前页地址：浏览器没连、或
连着但还没有会话开过页时为 `null`。

命令失败时，步骤记录除 `error` 外还带命令自己给出的细节（`data`：如 `adopt_tab` 的
候选清单 `candidates` / `tabs`），`hint.suggestion` 用命令自己给的建议（有的话）。

**CLI 退出码**：`0` 成功（浏览器真正可用）；`1` 硬失败（服务起不来——含端口被占 /
资源预检未通过 / 浏览器启动失败）或命令行用法有误（不认识的参数 / 子命令、整数位不是
整数，指明是哪一个）；`2` 需要用户动作（attach 等待授权弹窗、目标浏览器未开/未开调试
开关）或配置有误（配置文件 / 环境变量 / 命令行参数的**取值**有错，指明哪一项）——
处理完重试即可，agent 脚本可据此分支。服务进程启动即退出时，client 立刻带出退出码与
服务日志末尾，不空等启动窗口。带 `-h` / `--help` 的命令行不算用法有误——三个入口都
只打印用法并退出 0，什么都不做。

CLI 补充：

```text
browser-agent-client find-url [关键词…] [--only bookmarks|history] [--browser <名>]
                               [--limit N] [--since 1d|7h|YYYY-MM-DD] [--sort recent|visits]
browser-agent-client attach --probe <应用数据根目录下的文件夹>   # 清单外浏览器受控探测
browser-agent-client run '<命令数组的JSON | JSON文件路径>' --port 7788
                       # 执行命令批：入参直接是 [{"action": …}, …]，或单条 {"action": …}
                       # 不要包一层 {"commands": …}（那是 HTTP 请求体的形状）；带 BOM 的 JSON 文件也认（UTF-8 / UTF-16）
                       # 入参不对（多包一层 / 某条不合格 / 空批次 / 坏 JSON / 文件不存在）
                       # 直接退出 1 并指明原因，不启动服务
browser-agent-server [--port 7788] [--url http://…] [--headless] [--slow-mo N]
                      [--http-proxy http://…] [--no-storage] [--no-stealth] [--no-sandbox]
                      [--attach [--attach-dir <浏览器数据目录> | --cdp-endpoint <端点>]]
                       # 裸地址 http://… 等同 --url；--no-storage 不加载登录态、--no-stealth 关 stealth、
                       # --no-sandbox 关 Chromium 沙箱。完整参数与端点清单：browser-agent-server --help
browser-agent-cleanup [--port 端口] [--orphans-only]
                       # 目标实例 = --port 指定的那台（没给则是配置端口上的那台，默认 7788）
                       # 已死实例的残留一律回收；--orphans-only 绝不关停任何活服务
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
  同端口的新实例启动时，都按登记回收残留；确认没有残留才删实例记录。关浏览器限时
  （8 秒），driver 挂死也不会把服务卡在维护态。
- **登记先过形状校验再采信**：浏览器按 `--user-data-dir=` 的取值整串相等核对，目录必须像
  Playwright 的一次性 profile；driver 按 pid + 启动时间 + 命令行特征核对——被手改的记录、
  被别的进程复用的 pid 都认不出来，也就不会误杀。
- **清理工具**只认这些记录：在运行的实例只动明确指定的那一台（别的会话可能在用其他
  端口上的实例），已死实例的残留一律回收；对目标实例做身份三重核对（实例记录 →
  HTTP /status 的 pid 与实例 id → 进程命令行）后再优雅关停 → 进程树终止 → 强杀。
  没有记录就不回收（宁可放过），绝不按进程名全局查杀。
