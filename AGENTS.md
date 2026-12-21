# browser-agent

面向 AI 编程代理的本地浏览器微服务（Playwright）：感知优先、selector 兜底、多会话
隔离、认证 profile 复用，支持附着用户日常浏览器（attach 模式）与站点经验积累。
Python ≥ 3.10；Windows / macOS / Linux 三平台同一套代码，
由 CI 三平台矩阵真实执行保证（见「回归验证」）。

## 模块地图

**一条主链：配置 → 启动 → 运行态 → HTTP 入口 → 执行 → 关停 / 清理。**

- 使用契约（操作哲学 / 降级层级 / 站点经验 / 并行分治 / attach 用法 / 进程清理）→ `SKILL.md`
- 命令与 HTTP API 速查 → `docs/command-reference.md`
- **配置解析**（唯一入口：默认值、配置文件严格校验、优先级、模式推导、无显示自动
  无头、服务端命令行解析、命令行取值 `flag_value` / `flag_int`、问用法判断 `wants_help`）→
  `browser_agent/config.py`
- **实例身份**（实例 id / 启动时间 / 核心源码指纹——参与指纹的是全部决定服务运行期
  行为的模块，清单在 `running_revision`；无项目内依赖，谁都可在最早期取用）→
  `browser_agent/instance.py`
- **实例记录**（每个端口一份 `~/.browser-agent/run/<端口>.json`：pid / 端口 / 实例 id /
  浏览器树登记；本进程浏览器树的登记 / 接管 / 刷新；旧版单例记录文件退场）→ `browser_agent/records.py`
- **进程树身份**（存活探测 / 命令行 / 进程表：Linux 读 /proc、macOS 走 /bin/ps、
  Windows 走 PowerShell CIM，都带进程启动时间；登记的形状校验 `sanitize_tree`；
  本服务浏览器树的辨认与按登记回收）→ `browser_agent/proc_tree.py`
- **HTTP 服务**
  - 进程入口（配置解析 → 绑定端口 → 实例记录 / 前任残留回收 → 监听 → 后台拉浏览器；
    启动收尾 / 心跳 / 信号收尾三个钩子是模块级的 `_on_startup` / `_heartbeat` /
    `_on_cleanup`，`main` 只管顺序；`build_app()` 独立构建，供测试挂载）→ `browser_agent/server.py`
  - 运行态 `AppState`（浏览器拉起 / 关闭、会话模型、会话级并行调度、忙时拒绝、
    空闲回收、首次拉起 `initial_launch`、浏览器树登记；服务进程里唯一的一份
    `app_state.STATE`）→ `browser_agent/app_state.py`
  - 会话的页面（`Session` / `DEFAULT_SESSION` / `SessionPages`：会话 ↔ 页面键 ↔ context
    的归属；惰性建页的唯一入口 `ensure_page`——登记会话不建页，第一条用到页面的命令才
    在会话自己的 context 里开；`session_context` 注入 BrowserProxy，批内没有活跃页时
    `new_tab` 经它落到会话自己的 context）→ `browser_agent/session_pages.py`
    （`AppState` 的 mixin；`app_state.Session` / `app_state.DEFAULT_SESSION` 从这里再导出）
  - HTTP 处理函数与维护态中间件（全部端点；只做「取请求体 → 调用 → 包报文」）→
    `browser_agent/routes.py`
  - 命令批执行（主循环按命令分派：惰性建页闸 `_PageGate`、普通命令、`if_error_then`
    降级链、每一步的时限 `_step_limit_ms`、超时后的自愈、失败提示 `_timeout_hint`（提示里的
    截图最多等 `FAILURE_SHOT_TIMEOUT_MS`）、
    失败记账、报告；另有 token 预算、事件广播、崩溃日志 `crash_report`）
    → `browser_agent/executor.py`
  - 批级宏指令 `loop` / `multi_page_batch`（在分发器之外执行：模板替换、没有页面时的报文、
    子命令或单个 URL 失败算这一步失败；子命令的时限与主循环同一规则；`result_ok` /
    `first_line` 是各处共用的成败判定）→ `browser_agent/batch_macros.py`
  - 报告落盘（命令批的执行报告与检验报告，Markdown；目录里只留最新的一份定数，命令行落下的
    失败截图跟着报告走；错误原因转义后写入，内嵌截图按后缀选 MIME）→ `browser_agent/reports.py`
  - 关停流程（实例门 → 排水 → 收尾 → SIGTERM；`exit_cleanup` 幂等）→ `browser_agent/shutdown.py`
  - 入口校验（来源校验 + 按路由的请求体字段 schema；判定都是纯函数）→ `browser_agent/http_guard.py`
- 浏览器操作内核（构造参数、标签页路由——并发模型：操作目标页由任务级 router 决定、
  基础的页面命令：导航（`timeout` 转给 Playwright，与交互命令同一个 `playwright_timeout_kw`）/
  等待 / DOM 读取 / 求值；其余命令族都是 mixin，经多继承组合）
  → `browser_agent/proxy.py`
- 浏览器生命周期（mixin：两种模式的 start/stop、Chromium 沙箱与降级、页注册的咽喉
  `_register_existing_page`、attach 调试端口防护；`start()` 只备好浏览器与 default
  context，不建页）→ `browser_agent/proxy_lifecycle.py`
- 命令分发（mixin：`_dispatch`——一切执行路径的咽喉点。标签页键按会话命名空间化、
  未知命令（附相近的命令名）与「无可用页面」的兜底、结果补 success 且命令内部的异常不外抛
  ——原因经 `timeouts.playwright_error` 取 Playwright 报错里最关键的一条线索、改变页面状态
  的操作后清元素缓存；命令表按命令族分成几张小表）→ `browser_agent/proxy_dispatch.py`
- 页面结构的文本化读取（mixin：标注 DOM / a11y 树 / 可交互元素 / 页面摘要 / DOM 快照与
  差异 / 页面健康）；可交互元素的取法 `INTERACTIVE_SEL`——清单、标注、按编号点击共用这一份
  → `browser_agent/proxy_dom.py`
- 等待与观察（mixin：wait_for_stable / smart_wait / watch_for_change / scroll_until_found）
  → `browser_agent/proxy_wait.py`
- 抽取与识别（mixin：extract / form_analyze / fill_form / detect_captcha）
  → `browser_agent/proxy_extract.py`
- 按编号与语义动作（mixin：click_by_id / find_and_act——按清单里的位置取到元素、核对它还是
  清单里的那一项、用真实输入操作它：页面出帧时交给 Playwright 的可操作性检查，不出帧时按坐标
  自己发；语义匹配在整页里找、认不准不动手；hover_submenu / drag_drop）→ `browser_agent/proxy_act.py`
- 截图（mixin：screenshot / clip_screenshot；落盘路径一律绝对路径，格式按 `path` 后缀推断、
  与后缀对不上才改写）→ `browser_agent/proxy_capture.py`
- 点击/输入/表单/滚动命令族（mixin；`timeout` 经 `timeouts.playwright_timeout_kw` 转给
  Playwright，写坏了报一句失败原因）→ `browser_agent/proxy_input.py`
- 多标签页（含收养用户标签页 `list_user_tabs` / `adopt_tab`、空闲回收 `close_idle_tabs`）/
  iframe / 持久化 / 断言 / 下载落点 → `browser_agent/proxy_tabs.py`（mixin）
- 网络记录（配了 `record_har_path` 之后，服务登记过的页的接口调用实时记录 + `analyze_network`；
  HAR 文件只由服务自己建的 default context 原生录制）→ `browser_agent/proxy_network.py`（mixin）
- 认证 profile（storage_state + 判定规则三型；`list_profiles` 是纯文件读；`ensure_auth` 的登录命令
  逐条记成败、一条没做成就停）→ `browser_agent/proxy_auth.py`（mixin）
- 站点经验（读写/匹配，纯文件操作 + 命令 mixin；解析缓存）→ `browser_agent/site_patterns.py`
- 本地浏览器资源检索（书签/历史，纯文件操作 + 命令 mixin）→ `browser_agent/local_search.py`
- attach 模式（浏览器发现 / DevToolsActivePort 四分类 / 偏好 / 端点解析 /
  进程级 pin / 分类 remedy 与代开命令提示）→ `browser_agent/browser_attach.py`
- 清单外浏览器的受控探测（`attach --probe` 与 `/attach/discover`；探测范围严格限定在
  应用数据根目录内）→ `browser_agent/browser_probe.py`（依赖 browser_attach 的发现与
  目录校验；browser_attach 不反过来依赖它）
- 全生命周期日志（滚动文件，单写者=服务进程，每个实例一份 `server-<端口>.log`；`service` 一行日志、`tail` 读末尾）→ `browser_agent/logs.py`
- 用户数据目录（~/.browser-agent/，一次性迁移）→ `browser_agent/user_data.py`
- 基础工具（系统资源预检：三平台原生取可用内存 / 报告产物目录 `report_dir` /
  下载文件名清洗 / 路径穿越谓词 / 命令批形状谓词 `command_shape_problem`（client 校验
  `run` 入参与服务端 400 报文共用）/ 哪些命令需要页面 `command_needs_page`
  （`PAGE_ACTIONS` / `PAGELESS_ACTIONS` 两张名单）与「无可用页面」报文 `no_page_result` /
  异常的单行原因 `failure_reason` / 关停时限常量 / 监听套接字 `bind_listener`）→
  `browser_agent/utils.py`
- 超时（纯函数与常量，不依赖项目内其他模块。每一步的时限 `step_timeout_ms`：哪些命令自己有
  超时（`PLAYWRIGHT_TIMEOUT_ACTIONS` / `WAIT_ACTIONS`）、步骤时限 = 命令自己的超时 + 缓冲、
  降级链与宏指令子命令的时限 `sub_step_timeout_s`、`navigate` 与交互命令转交 Playwright 的
  `playwright_timeout_kw`；Playwright 报错的读法 `playwright_error`
  与线索表 `PLAYWRIGHT_CLUES`——挑出最关键的一行，并给出给调用方的原因与对策；目标没打开时
  读 Chromium 的错误码 `net_failure`——原因、目标地址与对策）
  → `browser_agent/timeouts.py`
- 客户端 Python API（`BrowserAgentClient`：`started_by_me` 谁拉起谁清理的事实源；只下发
  显式给出的配置；两种模式都以浏览器就绪为 `start` 成功标准；同时冷启动时复用先到的那台；
  `run` 的入参先校验，形状不对不连接、不启动服务；`report_for_output` 是命令行打印用的
  那一份——失败截图换成落盘路径）→ `browser_agent/client.py`
- 客户端命令行界面（严格参数解析、输出格式化、退出码；`run` / `check` 把应答的 JSON
  放到 stdout、过程信息走 stderr）→ `browser_agent/cli.py`
- 进程清理（只认实例记录：身份三重核对 + 优雅关停优先 + 按登记回收浏览器树 +
  多实例下只动目标实例 + `--orphans-only` 兜底模式；绝不按进程名全局查杀）→
  `browser_agent/cleanup.py`（命令行入口 `browser-agent-cleanup`）
- 预设检验套件（`check full|panels|dom|perf|a11y|interact|all`：经运行态与 BrowserProxy
  做截图 / DOM / 性能 / 可访问性 / 交互检验，`interact` 会点击首个可见输入框并滚动
  页面；`CHECK_TYPES` 同时约束 `/check` 的入参）→ `browser_agent/run_check.py`

依赖方向是单向的：`instance` / `session_pages` ← `app_state` ← `executor` ← `routes` ←
`shutdown` ← `server`；`records` / `proc_tree` / `config` / `http_guard` / `logs` / `utils`
/ `timeouts` / `reports` / `proxy_network` / `batch_macros` 各自只被下游引用；`browser_probe` → `browser_attach`、各个
`proxy_*` mixin → `proxy` 是单向的，先导入谁都不该循环。
跨模块共用的名字不带下划线（`app_state.STATE`、`executor.execute_commands`、
`shutdown.exit_cleanup`、`routes.json_response` / `read_body`），下划线留给模块内部。

## 回归验证

```bash
pytest tests/ -q                            # 1241 单测（macOS 上 1237 通过，4 支 Windows 专属用例跳过）。
                                           #  台架：fake_browser（假浏览器栈）+ browser_harness / server_harness /
                                           #  session_harness（各自领域共用的运行态与替身）；用例按关注点分文件：
                                           #  会话模型/锁语义/dispatch 命名空间/路由 ContextVar/标签页键归属/
                                           #  共享上下文守卫/不带 session_id 的旧客户端（test_session_model）；
                                           #  空闲回收——会话级与页级（test_session_recycling）；
                                           #  关停维护态/崩溃报文/实例级配置只在冷启动生效/配置→启动参数
                                           #  （test_maintenance_and_launch_config）；用户数据迁移；
                                           #  惰性建页（test_lazy_pages：启动 / 连接不开页、第一条用到页面的命令才开
                                           #  且只开一页、批里自己选定的页、开不了页时报「无可用页面」、/check 与 /status）；
                                           #  收养用户标签页（test_adopt_tab：index / url / title / active 四种指认、
                                           #  多个匹配不猜、入参类型把关、卡住的页不耽误指认、并发收养只登记一次、
                                           #  只取消注册绝不关闭）与其生命周期（test_adopted_tab_lifecycle：收养只管
                                           #  这一批、没指认到之后批内不执行、降级链与收养的边界（回到这一批最近
                                           #  停过的自建页）、批结束放开收养页——锁 / 挪回哪一页 / 拦截 /
                                           #  登记途中被打断）；
                                           #  命令批的失败处理（test_fallback_chain：宏指令成败、if_error_then、
                                           #  stop_on_error、降级链记账、空白页自动导航；test_step_failures：步骤
                                           #  时限比命令自己的超时长、超时后的自愈（步骤到点 / Playwright 自己
                                           #  报的）与失败提示、navigate 的 timeout 经主循环 / 降级链 / 宏指令的
                                           #  子命令送到调用方、fill_form 逐个字段转 timeout 与有字段没填上时的报文）；失败报文说得出
                                           #  原因（test_timeouts：时限规则、转交 Playwright 的 timeout、Playwright
                                           #  报错的读法、目标没打开时读错误码 net_failure；
                                           #  test_proxy_dispatch_diagnostics：线索送到调用方、未知命令的相近命令、
                                           #  navigate 与交互命令的 timeout 转给 Playwright、
                                           #  截图按 path 后缀定格式与元素截图的参数）；按编号 / 语义操作
                                           #  （test_element_ids：清单 / 标注 / 按编号取元素是同一条规则、动作落在
                                           #  匹配到的元素上、失败原因在顶层、编号只对此刻的清单有效
                                           #  （click_by_id 带 text 时先核对）、页面不出帧或自报 hidden 时按坐标发真实输入、
                                           #  语义匹配：元素自己的文字出现在描述里就算对上（中文按最长公共子串、拉丁按整词）、
                                           #  整页里找、同分与单个词对上的不动手、清单缓存按 limit 截）；
                                           #  报告落盘（test_reports：
                                           #  错误原因转义、内嵌截图的 MIME、清理时失败截图跟着报告走）；
                                           #  登录确保的开工前否决与登录链路的失败报文（test_auth_ensure：
                                           #  哪条登录命令没做成、到时限被截断、origin 打不开判不了、手写 profile 的
                                           #  错误原因）；
                                           #  命令名单对着分发器的命令表核对（test_command_lists）；等锁期间会话被关
                                           #  与没有页时的存储清除（test_session_storage）；网络记录（test_network_log：
                                           #  没配置不监听、页面开着就能读到、监听器随页注销撤掉、同名再次收养不叠加）；
                                           #  站点经验（含自由文本匹配）/本地资源检索/attach 解析+pin+四分类+受控探测
                                           #  （单测里看不到本机真实的浏览器目录）/命令行/
                                           #  click_xy/scroll direction/端口防护/HTTP 来源校验+请求体字段 schema/
                                           #  配置解析（定位/严格校验/优先级/模式推导/命令行/示例即默认值）/
                                           #  客户端 API（启动契约/就绪等待/身份核对/失败原因可见性）与 CLI（严格解析/退出码）/
                                           #  三个入口 -h / --help 同一约定（任意位置/只打印用法/碰不到后续步骤）+ 用法不漂移/
                                           #  run 入参先校验（多包一层/第几条不合格/空批次/坏 JSON/文件不存在，均不启动服务）/
                                           #   服务端 400 报文指明第几条、不回显请求内容/
                                           #   枚举 / 取值范围 / 地址格式：类型对、取值不对时说明具体哪里不对/
                                           #  run 入参的报错不回显写坏的命令批内容（可能有口令）/ 带 BOM 的 JSON（UTF-8 / UTF-16）/
                                           #  配置校验的报错不回显口令类字段（类型照说）、YAML 语法错只说问题与行列、
                                           #   配置文件按 BOM 判断编码（UTF-8 / UTF-16），解不了码是 ConfigError 而不是 traceback/
                                           #  Chromium 沙箱与降级/代理认证/下载落点安全/
                                           #  项目指令文件（CLAUDE.md 保持为指针 + 硬规则，点名的细节都在本文件里）/
                                           #  文档与代码不漂移（每条命令都进了命令参考、README 的命令数、相对链接、本文件的用例数、
                                           #   examples/ 的示例命令批）、CI 的形状（只占一台 macOS runner、tag 与 PR 事件
                                           #   不触发、每一步 E2E 都列全文件、E2E 文件不共用端口）（test_project_docs）；
                                           #  发版闸的 CI 那一半——哪些作业算证据、什么时候等、macOS 真失败照样拦
                                           #  （test_release_gate）；E2E 公共助手里有分支的几个——兜底清理
                                           #  只动登记在案、身份对得上的进程，等进程树登记、测试页服务的监听队列、
                                           #  冷连接的等待预算、E2E 子进程只读测试 HOME 里的配置（test_harness_e2e）；
                                           #  结构守卫——文件 ≤ 800 行、函数 ≤ 50 行，测试里两条分步走查的 E2E 写明豁免理由、
                                           #  源码指纹盖住服务进程的每个模块
                                           #  （test_structure）；实例记录的生命周期（test_instance_records）；
                                           #  服务启动——端口占用 / 前任残留 / 记录写入 / 首次后台拉起 / 启动钩子与心跳
                                           #  （test_server_startup）；关闭与退出——拉起失败收尾 / 关闭浏览器 / 退出收尾 /
                                           #  /shutdown 排水 / 关浏览器与建会话的交错（test_server_shutdown）；
                                           #  不该拉浏览器的端点 / 当前生效配置 / 崩溃日志 / 断连标志 / 日志出口
                                           #  （test_server_lifecycle）；进程树辨认与回收（身份形状校验 / 启动时间 /
                                           #  纯函数 + 真进程链路 / 存活探测把僵尸算已退出 / 回收时进程表列两遍）；精确清理决策
                                           #  （没收干净时记录留着）/ 崩溃日志
                                           #  （另有 115 个 E2E 用例默认跳过）
RUN_E2E=1 pytest tests/test_e2e_*.py -q --dist loadfile -n 4   # 全部 E2E 一起跑：按文件分给 4 个 worker 并行
RUN_E2E=1 pytest tests/test_e2e_managed.py -v        # E2E 标的：managed 全命令面 + 并行证明（真并行/同会话保序/跨会话隔离）
                                                   #        + clip_screenshot 缺省落报告目录 + profile 默认加载路径的导航
                                                   #        + 惰性建页（启动不开标签页 / 第一条页面命令只开一页 / new_tab 排头不另开）
                                                   #        + 网络记录（接口调用实时可读 / default context 关闭时 HAR 落盘）
                                                   #        + 命令报失败后的 if_error_then 降级链
RUN_E2E=1 pytest tests/test_e2e_diagnostics.py -v    # E2E 失败报文：点击超时的 error 带 Playwright 的原因（被谁挡住 /
                                                   #        不可见 / 还在等哪个元素）、未知命令的相近命令、
                                                   #        navigate 的 timeout（到点的报文 / 配置的缺省超时 / 超时后
                                                   #        页面里那次导航继续：紧挨着重试被中止、隔一个批的重试从头加载 /
                                                   #        失败不等提示里的截图）、navigate 打不开目标（连接被拒 / 被页面
                                                   #        自己的跳转顶替 / 目标是个文件）的提示、profile 与登录链路
                                                   #        （哪条登录命令没做成 / 站点打不开不是未登录 / 手写 profile 的
                                                   #        错误原因）、截图按 path 后缀定格式与元素截图的参数
RUN_E2E=1 pytest tests/test_e2e_element_ids.py -v    # E2E 编号与语义操作：清单 / 标注 / 按编号点击在真页面上是同一个编号
                                                   #        （页面上有禁用的控件、不带 href 的链接、role=tab）、
                                                   #        find_and_act 落在匹配到的元素上（没有 selector 也填得进去）、
                                                   #        被遮罩挡住时报得出被谁挡住、页面不出帧时按坐标发真实输入
                                                   #        （主页面与 iframe 里都点得到，被挡住的照样报）、
                                                   #        click_by_id 带上清单里的 text 时编号挪位不动、
                                                   #        页面自报 hidden 时不等动画帧
                                                   #        、语义匹配（中文描述找得到元素、第 60 个之后的元素也找、同分不动手并列出候选）、
                                                   #        命令行 run 的 stdout 是与 HTTP 同一份应答的 JSON（失败截图落成文件）
RUN_E2E=1 pytest tests/test_e2e_absorbed.py -v       # E2E：click_xy 真命中/scroll 方向/实例身份/maintenance 排水/页级回收
RUN_E2E=1 pytest tests/test_e2e_attach.py -v         # E2E：attach 真机（CDP 附着 + 守卫 + 断开不杀浏览器 + 错误路径四分类 +
                                                   #        页面不出帧时语义点击照样点得到 +
                                                   #        CLI attach 成功路径 + 挂死端点连接超时 + 连接不开标签页 +
                                                   #        按关键词 / 序号 / active 收养已打开的页、多个匹配不猜且不另开页、
                                                   #        配置网络记录后同名再次收养同一个标签页，接口调用不叠加、
                                                   #        收养只管这一批——下一个批不指认就另开自己的一页）
RUN_E2E=1 pytest tests/test_e2e_absorbed_attach.py -v  # E2E：调试端口防护真拦截 + 运行中 pin 拒切 + probe 真机
RUN_E2E=1 pytest tests/test_e2e_lifecycle.py -v      # E2E 生命周期：CLI 从启动到关停（启动 + 关停日志链 + /status 字段）/
                                                   #   配置里的地址与端口经 client 启动生效、显式参数优先/
                                                   #   attach 就绪窗口走完后退出码 2/经验前置闭环/go_back/JPEG/
                                                   #   多文件上传/list_frames/隔离求值
RUN_E2E=1 pytest tests/test_e2e_cleanup.py -v       # E2E 进程清理真机：优雅关停整树退出 + 挂死强杀 +
                                                   #   冻结 driver 后硬杀 → 按登记回收/--orphans-only 不动在跑的服务/
                                                   #   新实例回收前任孤儿/多实例下清理只动点名的那台
RUN_E2E=1 pytest tests/test_e2e_shutdown.py -v      # E2E 关停与端口：driver 挂死时 /shutdown 不断链/
                                                   #   端口被占不启动且不动在跑实例/CLI 对早退的服务即时报原因/
                                                   #   两个会话同时冷启动复用同一台/旧实例排水时重启等它退出
```

**三平台真实执行（CI）**：`.github/workflows/ci.yml` 在分支推送与手动触发时跑。tag 推送
不触发（tag 指向的提交已经跑过）；也不监听 PR 事件（PR 分支的推送已经跑过同一个提交）：

- `gate`：同一个提交不跑第二遍。分支上跑绿之后快进合并进 main，main 上那一轮只补这个
  提交还没在别的分支上成功过的作业组（单测 6 腿 / E2E 2 腿 / macOS；一组里少一腿，整组
  照跑），三组都成功过就整轮跳过（约半分钟）；拿不到证据一律照跑
- `unit`：Linux × Python 3.10/3.12/3.13/3.14，Windows × 3.10/3.13
- `e2e`：Linux 与 Windows，各跑全部 8 套 E2E
- `macos`：一台 macOS runner 依次跑单测（3.10、3.13）与 E2E——GitHub 的 macOS arm64
  runner 容量紧张，一轮里要的 macOS runner 越少越好

E2E 的端口一律取 18000–18999，各文件互不重叠，`pytest-xdist --dist loadfile` 按文件分给
几个 worker 并行（CI 里 `-n auto`，worker 数取 runner 的核数——macOS runner 只有 3 核），
耗时长的文件排在前面先开工。`tests/test_project_docs.py` 守着：每一步
E2E 都列全 `test_e2e_*.py`、各文件的端口两两不相交。并行时机器负载大，用例里「睡一小会儿
再断言对方已经做完」的写法会偶发失败：先后关系靠观测（`wait_active_batches`、轮询状态），
不靠 `sleep`；墙钟断言的两侧都要留出秒级的余量。等待上限按「重负载的 runner」给
（macOS runner 只有 3 核，跑 E2E 时负载均值到两位数）：浏览器起新进程——冷启动、并发开页时
后开的那一页要等新渲染进程——与页面里的求值都以十秒计，等不到才是失败，慢不算。测试自己起的
服务，客户端的超时要盖过服务端这一步的上限（冷连接最长 120 秒）；要等比缺省 30 秒更久的
导航时，给那条 `navigate` 带 `timeout`（`tests/test_e2e_attach.py` 的并发用例）。
managed 用 Playwright Chromium，attach 用 runner 自带的 Chrome；进程清理各条路径在每个平台真跑；Linux runner 无显示——验证「无显示
自动无头」，macOS / Windows runner 有桌面——验证默认有头。

macOS runner 容量不足时作业排满 15 分钟被取消（0 个步骤、没有分到 runner，这一轮 CI 以
failure 结束）：`.github/workflows/ci-rerun.yml` 在每轮 CI 结束后检查，没成功的作业只有
这一种时才重跑它们，最多到第 4 次尝试；另有真没过的作业时不自动重跑（偶发的失败不该被
顺手洗绿，留给下一次推送）；整轮被取消的（concurrency 抢占、人为取消）不算。

依赖「本机真有人用过浏览器」的用例（历史库检索、probe 真实数据目录）必须先判
跳过条件再断言：CI 上装了 Chrome 二进制但没人建过 profile。

本机只有 macOS 时，Windows / Linux 行为以 CI 为准：`gh run list --limit 3` /
`gh run watch`。按平台分流的测试必须让**每个平台**都有自己的真机用例（命令行
读取、进程表、内存取数各有一支），不能只在 macOS 上验证就宣称兼容。

手工验证清单（弹框/真人交互无法自动化，改动 attach 连接链路后按此复验）。**只在用户
要求时做，并且用临时的 `BROWSER_AGENT_HOME` 加测试端口**：`attach` 会把附着偏好写进
HOME，并对该端口上的服务先关停、再以 attach 模式重启——对着真实的 HOME 与 7788 做，
等于替用户改了配置、重启了他在用的服务。隔离之后，落到真实的日常浏览器上的只有授权
弹框、服务自建的标签页，以及按清单收养的用户标签页（只取消注册，不关闭）：

- **新式授权链路**（chrome://inspect 开关，弹框只能人点）：`browser-agent-client
  attach <日常浏览器目录> --port=18870` → 浏览器弹授权框 → 点「允许」→ CLI 退出码 0 +
  “浏览器已附着 ✓”；**不点** → 触发连接的请求返回或超时后（约 5s）出现授权提示，
  窗口 `BROWSER_AGENT_ATTACH_READY_SEC`（默认 20s）超时 → 退出码 2 且服务
  存活（`browser_active: false`）；重跑 attach → 再弹框 → 点允许 → 0。连接这一步不碰
  用户的任何标签页，也不开标签页：`/status` 的 `browser_active` 为 true 时
  `current_url` 仍是 null，`list_user_tabs` 里只有用户自己的页；之后第一条用到页面的
  命令（不带 `navigate` 的 `get_title` 之类）才开一页并导航到 `base_url`（注意传
  `--url` 或知悉此行为）。
- **授权点得慢**：CLI 在 20s 窗口放弃后（退出码 2），服务端仍会等到连接超时
  （`BROWSER_AGENT_CONNECT_TIMEOUT_MS`，默认 120s）——这段时间里点「允许」，连接
  自动完成（`/status` 的 `browser_active` 变为 true，不需要新请求），随后的命令照常执行。
- **收养正在看的标签页**（`adopt_tab` 的 `active: true`）：只在浏览器里只有一个标签页时
  认得出（有头、无头一样）。浏览器里只留一页时执行下面这条：stdout 的 JSON 里 `get_url`
  一步回那一页的地址，浏览器里没有多出标签页；开着两个以上标签页时报「认不出正在看的是
  哪一个」并列出候选。
- **连接期间浏览器不节流任何标签页**（要有头浏览器；页面自己用 `navigator.sendBeacon` 向测试页
  服务汇报，不依赖调试连接）：开两个标签页让一个留在后台，页面里数每 2 秒 `setTimeout(0)` 链
  触发了多少次——服务连上之前（后台页被节流）只有两三次，连上之后几百次，服务断开后回到
  两三次；`visibilityState` 同步从 hidden 变 visible 再变回 hidden。

  ```bash
  browser-agent-client run '[{"action":"adopt_tab","active":true},{"action":"get_url"}]' --port=18870
  ```
- **用完即关**：attach 成功（退出 0）与等授权超时（退出 2，服务存活）两种结局都会把
  服务留在那个测试端口上——在同一个临时 HOME 下 `browser-agent-client shutdown
  --port=18870`。端口别用 18899：那是单测真实子进程的固定端口，上面留着一台服务会让
  `pytest tests/ -q` 变红。

测试纪律：**绝不触碰真实用户数据、真实浏览器与真实服务**——用 `BROWSER_AGENT_HOME`
指向临时目录（conftest 里 autouse，不靠用例自觉）、FakeProxy 替身、伪造浏览器数据
目录（Local State + DevToolsActivePort 假文件）；attach E2E 用临时 profile 的独立
Chrome 实例（`--remote-debugging-port=0` 自管端口），不碰用户日常 profile。

- **在用户本人的机器上**：7788 是用户默认服务的端口，`~/.browser-agent` 是真实数据目录。测试、
  探针、真实 CLI 子进程一律不碰 7788；手工确认用户的服务是否在跑，只做只读的 `GET /status`，
  其余请求不发；用户没说停用之前，不替他重启或关停服务。清理进程只走 `browser-agent-cleanup`
  （按实例记录核对身份），绝不 `pkill -f` 这类按进程名查杀——会杀掉用户的日常浏览器和别的
  会话的服务。清理工具没有只读模式：不带参数会关停配置端口上的实例，`--orphans-only` 也会
  回收已死实例的残留。
- **不得访问真实服务端口**：conftest 把发往 7788 的 httpx / urllib 请求一律拦下
  （就绪等待之类的代码路径在替身没盖住时会打到用户正在用的服务）。E2E 助手 `run_cli` /
  `run_cli_streams`  的端口是必填关键字；**真实 CLI / 清理工具子进程一律显式指定测试端口**——哪怕是
  只读的 `status` 或 attach 失败后的退出码判定，不指定就会落到默认端口（那是用户
  真实服务的端口），用例结果还会随那台服务的状态漂移。
- **进程树的登记与回收在单测里默认是替身**（conftest 全局 autouse）：`snapshot_tree`
  固定空树、`reap_tree` 返回空、`tree_leftovers` 自己列进程表时视为没有残留、
  `list_processes` / `terminate_tree` 直接判失败。要验证回收链本身的用例标
  `real_reaper` 才拿回真函数，且只动测试自己起的进程。
- **单测不起真的 Playwright driver / 浏览器**（conftest 全局禁止 `async_playwright()`）：
  不走替身的用例在这道闸上直接判失败——没有这道闸，它会真的拉起浏览器，
  在桌面上弹出有头浏览器窗口。需要它的用例自己打桩替身（盖在闸上）。
- **单测不做真实的浏览器发现**（conftest 全局 autouse）：`browser_attach.default_roots` 与
  `browser_probe.app_data_roots` 默认返回空清单。attach 模式下的 `start()`、
  `attach --discover`、`/attach/discover`、本地检索找 profile 走到发现路径时得到「没找到
  浏览器」的确定结果，不会去读用户真实的浏览器数据目录、探测它们的调试端口，开发机与
  CI 的结果一致。需要伪造目录的用例自己 monkeypatch 盖在闸上（`tests/fakes.py`；
  attach 模式下起浏览器用台架的 `stub_attach_endpoint`）。
- E2E 里实例记录的路径要按**用例自己的临时 HOME** 拼：`records.path_for` 解析的是
  pytest 进程的 `BROWSER_AGENT_HOME`（没设就是用户的真实目录）。
- E2E 起的服务一律显式清理；用例中途失败留下的监听要按实例身份（临时 HOME + 测试
  端口段）优雅关掉，不按名查杀。
- **测试产物不落仓库**：E2E 起的服务进程与 CLI 子进程都带 `BROWSER_AGENT_REPORT_DIR`
  （指向用例的临时 HOME，见 `e2e_helpers.Service` / `run_cli`）；单测里会写报告的入口
  （`/check`）把 `routes.report_dir` 打桩到 `tmp_path`。不设的话，执行报告与截图会攒在
  仓库的 `temp/` 里。
- **跨任务协作的用例用事件等对方真正到位**（`asyncio.Event`，或等任务进入要测的那个
  状态之后再动它），不用几毫秒的 `asyncio.sleep` 猜时序：Windows 上 Python ≤ 3.12 的
  单调时钟分辨率约 15.6 毫秒，短 sleep 一轮事件循环就醒，取消之类的动作会落在没料到的
  一步上。单个用例跑过 `faulthandler_timeout`（`tests/pytest.ini`，300 秒）时 pytest 把
  各线程的栈打到 stderr——用例卡住时据此看卡在哪。
- **文件 ≤ 800 行、函数 ≤ 50 行**（`tests/test_structure.py` 守着，源码没有豁免）：超了
  就按关注点拆——先把共用的台架 / 辅助抽出去，再把一段有名字的子步骤抽成小函数；搬代码
  时整段原样搬，改了结构的函数单独说明。是不是纯搬家用 `scripts/ast_equivalence.py` 核对
  （把基准版本 `git archive` 到临时目录再与工作区比，分「原样 / 搬家 / 改动 / 缺失 / 新增」，
  忽略文档字符串与注释；「改动」的函数逐个对着原文读，抽出来的函数要过一遍名字检查）。
  源码指纹的清单同样守着：新增一个模块就得进 `instance.running_revision` 的清单。
  测试里只有「一条真实链路的
  分步走查」这类必须连着读的 E2E 可以豁免，豁免连同理由写在 `LONG_TEST_SCENARIOS` 里，
  用例拆短、改名或删掉之后豁免要跟着撤。
- **测试台架是共享模块**：`tests/fake_browser.py`（假浏览器栈）与 `browser_harness.py` /
  `server_harness.py` / `session_harness.py`（真实运行态跑在假栈上的装配）。同一领域的
  用例写在该领域的测试文件里，新文件顶部的文档字符串写清它管什么。
- **手工探针 / 临时验证脚本与用例同一纪律**：pytest 之外起的服务同样要隔离——临时
  `BROWSER_AGENT_HOME` + 显式的非默认端口 + **无头** + 用完即关。会自动拉起服务的子命令
  （`start` / `run` / `check` …）同样要带 `--headless`：漏了它，自动拉起的服务会在桌面
  上开一个有头浏览器窗口。不要在 `python -c` 里进程内调用入口函数：
  `server.main` 的空参数就是「按默认值启动」，会占住 7788 并拉起有头浏览器；
  `cleanup.main` 的空参数是对配置端口上的实例做一次完整清理。把排查 / 评审委派给
  子代理时，这条纪律要写进它的任务简报——子代理不受 conftest 的闸保护。

## 发版流程

```bash
scripts/release.sh          # 预检 → 版本一致性 → 发版闸 → tag → 推送 → GitHub Release
```

- **提交与发版的前置**：提交前 `pytest tests/ -q` 全绿并做过一次独立评审（只读子代理）；
  `release.sh` 会打 tag、推送并发布 GitHub Release，只在用户要求时跑，发版闸由它执行
- 版本号三处必须一致才能发：`browser_agent/__init__.py`、`.claude-plugin/plugin.json`
  （插件市场靠它识别更新）、版本提交（惯例 `feat: vX — 主题`，**正文会被原样用作
  release notes**）；脚本会逐一校验，不一致即中止
- **发版闸**（`release.sh` 执行，不靠记性；`--skip-tests` 跳过，不建议）：
  - 本机全量：在 macOS 上跑单测 + 全部 E2E——这就是三平台里 macOS 的那一半，所以发版在
    macOS 上跑
  - CI：要发的那个提交上 gate 成功、Linux 与 Windows 的作业（单测、E2E）不是成功就是被闸
    跳过，没跑完就等，最多 15 分钟（`scripts/release_gate.py`）。闸看的是提交，不是分支：
    分支上跑绿后快进合并，不必等 main 上那一轮
  - macOS 的 CI 作业不在关键路径上——被取消的不拦（排不到 runner、超时、人为取消），跑出
    真失败（failure / timed_out）照样拦
- tag 为 annotated `vX`，指向发布时 HEAD；release 自动标 latest
- 补历史版本的 release 用 `gh release create vX --verify-tag --notes-file …`，
  且先补旧版再发新版，避免抢走 latest

## 不变式（改动时必须保持）

- **配置只有一个解析入口**（`config.resolve_config`）：client 与 server 共用同一份
  默认值与规则，优先级为显式给出 > 环境变量 > 配置文件 > 已保存的 attach 偏好 >
  默认值。默认值不得在别处再抄一份（`AppState.config` 取自 `Config().as_dict()`）。
  配置文件只认嵌套格式，键与类型严格校验——写错了启动即报错并指出哪一项，
  不许静默退回默认值；`base_url` 必须是带协议头的完整地址——启动时就校验并指出要以
  什么开头。`config.example.yaml` 里不许
  有代码不读的键，取值必须等于代码默认值，`Config` 里不许有哪个来源都设不到的字段
  （三条守卫测试）。运行时旋钮只走环境变量。命令行取值只有一份实现
  （`config.flag_value` / `flag_int`）：`--flag=值` 与 `--flag 值` 都认，`--url --headless`
  是「缺少取值」而不是「地址是 --headless」。问用法的判断同样只有一份
  （`config.wants_help`，见「三个入口的 -h / --help 同一约定」）。
- **client 只下发显式给出的配置**：client 的默认值不是用户的意图，默认下发会把
  服务端配置整个盖掉；端口、地址、模式没显式给就按配置解析。附着模式与目标由
  服务端解析，client 不自己拼附着参数（`attach <目标>` 命令是显式下发，例外）。
  CLI 参数解析是严格的：不认识的参数 / 子命令、非整数的 `--port` / `--slow-mo` 一律
  退出码 1 并指出是哪一个——悄悄忽略一个拼错的参数比报错糟得多（唯一的例外是问
  用法，见「三个入口的 -h / --help 同一约定」）。`--headless` 只管
  无头，不碰 `slow_mo`；`sites` / `find-url` / `attach` 的位置参数是自由文本，长得像
  http 地址也不能被当成 `--url`。
- **`run` 的入参先校验**：命令数组、单条命令对象、JSON 文本或文件路径都认；形状不对
  在客户端就抛 `CommandInputError`（CLI 退出码 1 + 一句原因）——既不连接也不启动
  服务，不等服务端回 400。入参就是命令数组本身，不替人拆 `{"commands": […]}`（那是
  HTTP 请求体的形状；静默拆包等于悄悄忽略同一层别的键）。命令对象的形状判定只有
  一份实现（`utils.command_shape_problem`）：服务端 `/run`、`/macro/save`、
  `/auth/ensure` 的 400 与客户端的报文说的是同一句话——第几条、哪里不对；报文只说
  位置与形状，不回显请求内容。「类型对、内容不对」的字段都按这个口径说完整（字段规格
  上可选的 `detail`）：枚举说取值不在可选项里，配置项说超出了范围 / 地址哪里不对（没带
  协议头、缺主机名、前后留空白；那句提示取自 `config.FIELDS`，与判定同一份规格）；类型
  本身不对的仍是「应为 X，收到 Y」。配置文件这一侧同理不泄露：口令类字段（名字含
  password / secret / token）校验失败只说哪一项不对、不回显取值（类型照说——多半是
  口令没加引号），YAML 语法错只说问题与行列、不带出错那一行的内容——报错会进 stderr
  与日志文件。配置文件按 BOM 判断编码（记事本的 UTF-8 带 BOM、PowerShell 5.1 写出的
  是 UTF-16），解不了码报 ConfigError 而不是一页 traceback。
- **`start` 成功 = 浏览器真正可用**（两种模式一个口径）：managed 下 Chromium 起不来
  不许假成功；失败原因留在 `AppState.browser_error` 并经 `/status` 暴露，client 即时
  带原因返回。退出码：0 可用 / 1 硬失败或命令行用法有误 / 2 需要用户动作或配置有误。
  服务进程启动即退出（端口被占、配置有误）时 client 必须当场带出退出码与服务日志末尾，
  不许空等启动窗口再报一句「超时」。端口上是别的服务：不复用、不关停、不启动，
  如实报错；排水中的本服务实例不能当成「已在运行」复用（`start` 如实拒绝，
  `restart_service` 则等它真正退出再起新的）。我们拉起的服务进程因端口被占退出时，
  先等一等端口上那台（同时冷启动的另一个会话拉起的）服务：它一开始应答就直接
  复用，`started_by_me` 置回 False。
- **启动顺序是一条不能换的链**：配置 → 绑定端口（`utils.bind_listener`，拿到的是真的
  在听的套接字，直接交给 `aiohttp`）→ 实例记录 / 前任残留 → 监听 → 后台拉浏览器。
  没拿到端口的进程在产生任何副作用之前退出——「探测一下端口再交给 aiohttp 去绑」留有
  窗口：两个会话同时冷启动时，后到的实例正是在窗口里盖掉先到实例的记录、回收掉它刚
  拉起的浏览器。HTTP 先开始应答，浏览器在后台拉起（`AppState.initial_launch`：计入
  inflight、与建会话同一把登记锁）——冷启动慢不该拖住 `/status` 与维护端点。
- **三个入口的 `-h` / `--help` 同一约定**（client / server / cleanup）：判断先于一切
  参数校验、只有一份实现（`config.wants_help`）——所以 `--port -h`、`--port abc --help`、
  `--bogus --help` 在三个入口都是同一个结果：只打印用法、退出 0，不解析参数、不绑端口、
  不构造客户端、不执行清理。打印的是各入口的模块说明，而 `--help`
  既然是正式的用法来源，说明就必须列全：服务的全部路由与全部参数、client 的全部
  子命令与参数——守卫测试对着路由表 / 参数表核对，加路由或参数不更新说明会直接红。
- **实例级配置只作用于它触发的那一次冷启动**：`/session/start` 请求体里的
  `INSTANCE_KEYS` 交给 `ensure_proxy(launch)`，只影响这次拉起的浏览器，不写服务级
  配置（`AppState.config` 启动后保持不变）；当前浏览器实际采用的记在
  `AppState.browser_config`，`effective_config()` 是「现在生效的是哪一套」的唯一口径
  （`/status`、自动导航、`ignored` 判定都走它）。浏览器已在运行时请求带的值不生效，
  响应以 `ignored` + `warning` 如实说明；值与运行中的浏览器本来就一致就不算被忽略。
  是否生效在拉起浏览器的锁内判定，不看调用前的快照。
- **关浏览器与建会话互斥**（锁顺序恒为「登记锁 → 浏览器锁」）：`shutdown_browser`
  整段在两把锁内，`when_idle=True` 时在锁内复核「确实没有会话了」才关；建会话的慢路径
  整段在登记锁内，**拉起浏览器也在锁内**。否则「已确认浏览器在跑」到「真正用它」之间
  浏览器可能被别的请求关掉，拿到的就是已被丢弃的实例。已有会话的快路径不进登记锁。
  代价是卡在这些临界区里的协程会一直占着锁——所以关停一侧拿锁必须限时（见下）。
  会话在不在、有没有页面统一问 `AppState.has_session` / `has_live_page`，不对着可能
  已为 None 的 proxy 取属性。
- **并发模型**：操作目标页由 `proxy._current_tab`（contextvars 存**可变 router 字典**
  `{"tab","sid"}`——wait_for 子任务写全版本回传）决定。批入口唯一合法写入点是
  `_begin_batch(sid, tab)`（会话还没有页时 tab 为 None：会话归属照钉，`_tab()` 返回
  None，**不回落到别的会话的页**——否则不用页的命令会读错页、`new_tab` 会把页开进别人
  的 context）；任何切换页的代码必须走 `_set_current_tab`；标签页命令的
  sid 命名空间化只在 `_dispatch` 咽喉点做（`_TAB_KEY_ACTIONS`，注意 load_profile 的
  name 是 profile 名**不在**其中）；按页隔离的运行态（frames/routes/健康缓冲/元素
  缓存/active profile/网络记录）必须以 `_tab()` 为键存取。新增共享可变状态时先问：它按页隔离了吗？
- **网络记录**（`proxy_network`）：只有配置了 `record_har_path` 才在页注册的咽喉
  （`_register_existing_page` → `_watch_network`）挂监听，不配置零开销；记下的接口调用按页键
  隔离、页注销即清。监听器记在 `_network_listeners`（页键 → 页与监听器），页注销时
  （`_purge_tab_state` → `_forget_network`）从页上撤掉，同一个页键再登记之前先撤上一次的
  ——Playwright 的事件监听是追加的：不撤的话用户的标签页每收养一批就多一个摘不掉的
  监听，同名再次收养时同一个响应记多份。假浏览器的事件表也是追加式的（单测才拦得住这类问题）。`analyze_network` 读当前操作目标页的实时记录，
  没有操作目标页才退回读 HAR 文件。HAR 文件只由服务自己建的 default context 用 Playwright
  原生录制（`_har_context_args`）：Playwright 的原生录制只在 `context.close()` 时落盘
  （`browser.close()` 不会替我们保存），所以关浏览器前先显式关掉服务自己建的 default context
  （`_close_all`）；attach 模式下也没法给用户已有的 context 加录制；别的 context 不写文件
  （多个 context 写同一个文件会互相覆盖）
- **会话登记不建页**：`BrowserProxy.start()`、`AppState.initial_launch`、`ensure_session`
  都不开标签页（连接 / 启动不在用户的浏览器里留下空白页）。服务自动开页只有两条路
  （批里的 `new_tab` / `new_isolated_session` / `load_profile` 这类命令是自己建页）：
  `SessionPages.ensure_page`——命令批经 `executor._PageGate` 在本批第一条用到页面的命令
  之前调用，`/check` 与 `/auth/ensure` 也调它（这两个入口先校验请求再开页：请求被拒
  不多开一页）；`/session/reset` 自己建替换页。回落到名下别的存留页时要把本批的路由
  切过去。
  - 哪条命令需要页面只有一份判定 `utils.command_needs_page`：分发器认识的每个命令都在
    `PAGE_ACTIONS` / `PAGELESS_ACTIONS` 两张名单之一（守卫测试对着分发器的命令表核对，
    新增命令不归类会直接红）；`load_profile` 的 `into="current"` 与两个批级宏指令也算。
    名单之外的名字（拼错的命令）不开页，由 `BrowserProxy._dispatch` 报「未知命令」；
    `ensure_auth` 带 `name` 时不需要页面（判定与登录命令都在 profile 自己的隔离
    context 里，被否决的请求什么都不做）
  - 需要页面而没有页面时一律回「无可用页面」（`utils.no_page_result`），不许对着 None
    取属性。分发器的兜底盖不到两个宏指令（它们绕过分发器直接读 `proxy._page`），
    宏指令自己判
  - 空白页的自动导航（到 `base_url`，记为一步，步骤带 `auto: true`）只在会话自己那一页
    刚开出来、本批没有 `navigate`、且当前操作目标不是本批里某条命令自己选定的页
    （`new_tab` / `adopt_tab` / `load_profile` / `check_auth` / `switch_tab`…；选完又被
    关掉就不算）时做；收养的页原样使用。这一步是服务插的，不是调用方的命令：只等到
    页面的 load 事件（不等 networkidle——持续轮询的页面永远等不到），导航超时
    `utils.AUTO_NAV_TIMEOUT_MS`（8 秒——base_url 是个不通的主机时，不让每个新会话白等一个
    完整的导航超时；它作为 `timeout` 转给 Playwright、到点由 Playwright 报，步骤时限在其上
    加缓冲，降级链里的同一步同一个时限），打不开 `base_url` 时页面停在空白页，
    步骤带 `auto: true`、照记失败但不计入批的 `errors`，命令行也不把它当失败打印
    （`/check` 之前也先导航到 `base_url`、只等 load 事件，打不开就在空白页上检验；那一次
    不走步骤时限这一套，由调用处的 8 秒时限兜住）
  - **收养只管它所在的这一批**：命令批结束（含中途出错，`session_batch` 的收尾）由
    `SessionPages.release_adopted_tabs` 把本会话这一批用过的收养页取消注册（别的会话的批
    还在用的留着；浏览器里的页原样不动，挂在它上面的 `mock_route` 拦截一并撤掉），会话的
    操作目标挪回这一批最近停过的自建页（`_batch_own_tab`：批入口那一页，或批里自己
    new_tab / switch_tab 切过去的那一页，每条命令之后由 `SessionPages.note_own_tab` 更新；
    还活着且还是自己的才回去，其次是名下自建页）。不做这一步，同一会话后面的批没有指认
    也会落在用户的那一页上。
    `switch_tab` 切到收养页同样算用；`adopt_tab` 指到别的会话的自建页（已在服务注册）
    同样只管这一批（`_foreign_tab`：收养页与别的会话名下的页都算别人的，`profile::` 页不算）。
    收尾有三条硬要求：先同步挪回会话的操作目标再做任何 await；有时限
    （`ADOPTED_RELEASE_TIMEOUT_SEC`）；出错不外抛——`finally` 里被取消或卡住，会话锁
    也必须照常放开。使用登记（`_adopted_users`）排在收养流程里第一个 await 之前
  - 批里的 `adopt_tab` 没成功：后面用到页面的命令一律不执行（这个批是冲着那一页来的，
    落到别的页上都不是用户要的），也不开页，失败提示不去读任何页；后来又有一次成功的
    收养才解除。`if_error_then` 降级链里的命令是唯一的例外，而且要落在会话自己的一页
    上（`SessionPages.ensure_own_page`：回到这一批最近停过的自建页或名下已有的自建页——
    批里自己 new_tab 开的工作页优先于批入口的 home 页，否则降级命令读到的是另一页的
    数据而且不报错；开新页时
    同一个键上已登记着页就不再开——再登记会把原来那一页顶出登记表，从此没人关得了
    它）；开不出会话自己的页时照样不执行。链跑完拦阻恢复，除非链里又有成功的收养、
    或降级链全部成功并且确实在会话自己的一页上跑过用到页面的命令
    （`_PageGate.ran_on_own_page`）——只用页的链（`list_user_tabs`）不算；每一条
    `adopt_tab`（成败不论）都把这个标志清掉，上一次降级链的足迹不能替后来的失败解围
  - `list_user_tabs` 的 `index` 按出表那一刻的标签页列表编号：采标题期间用户开关了
    标签页，关掉的不进表、新开的也列出，序号不留空洞
  - 会话还没有页的批照常钉会话归属（`_begin_batch(sid, None)`），`_tab()` 返回 None、
    不回落到别的会话的页；进程级回退值 `_active_tab` 只在有页时才改写
- 命令批**按会话**加锁（跨会话并行、同会话串行）；`session_batch` 让出来的
  `BatchPermit` 是假值时带着一句原因——等锁期间被 `/session/stop` 关掉的会话，它的批
  不执行（没有会话归属的命令会经全局回退值落到别的会话的页上）；控制操作不受此限
  （stop / reset 自己回「会话不存在」）。控制操作短超时拒绝忙会话；
  关停先排水（等在途批 ≤10s；inflight 计数在 `AppState.ensure_session` 与
  `execute_commands` 两层——CDP 授权等待对排水可见，批后扫页在减计数**之前**完成）；
  `/shutdown` 触发即置 **maintenance**——由 aiohttp 中间件按白名单统一拒绝
  （白名单：`/` `/status` `/stream` `/sites` `/macro/list` `/attach/discover`
  `/attach/select`；新端点默认受保护，不靠逐处粘贴守卫）
- 用户数据（profiles / site-patterns / state.json / downloads / attach.env 等运行态）
  只落在 `~/.browser-agent/`，**永不写包目录**——pip 升级不能丢数据。安装后的全局
  配置 `browser_agent.yaml` 也在这里（`config.config_file_path`：环境变量 → 仓库根 →
  用户数据目录）。运行态的实例记录在 `~/.browser-agent/run/<端口>.json`（见下）。
- **落盘产物路径一律绝对路径**：执行报告 / 截图 / 元素截图统一经
  `utils.report_dir()` 取目录（认 `BROWSER_AGENT_REPORT_DIR`）。服务进程与
  客户端 / agent 可能不在同一目录，不得再写相对 cwd 的路径。
- **下载文件名不可信**：来自网页（Content-Disposition / URL），落盘前必须经
  `utils.safe_download_name` 清洗并经 `utils.unique_download_path` 落在
  `~/.browser-agent/downloads/` 内（不覆盖已有文件）。
- **Chromium 沙箱默认开启**：本服务访问任意网站，关沙箱等于把用户权限交给被攻破的
  渲染进程。只有显式 `no_sandbox`、以 root 运行、或启动失败且
  `proxy.is_sandbox_failure` 判定为沙箱问题时才无沙箱运行，并记入
  `proxy.sandbox_info()` → `/status` 的 `sandbox`。其他启动失败必须原样抛出。
- **有头 / 无头的平台事实**：有头 Chromium 在无显示的 Linux（SSH / CI / 容器）
  起不来——managed 模式自动改无头，判定是纯函数 `config.displayless_reason`，
  决策落在拉起浏览器的地方（`AppState.ensure_proxy`），谁也盖不掉。
- **CLI / 服务的标准流统一 UTF-8**：入口模块（client / server / cleanup）调
  `utils.use_utf8_stdio()`，stdout 与 stderr 都要改。失败原因必须进输出，不许只留
  一个非零退出码。
- **意外崩溃必须留全 traceback**：命令批 / 检验 / 宏的兜底 `except` 走
  `executor.crash_report`——完整 traceback 以 ERROR 级落服务日志，调用方拿到一行
  可读原因（业务失败仍 200）。
- **站点经验解析缓存失效有两条路**：`write_pattern` / `delete_pattern` 成功后
  主动清缓存，进程外的手改靠目录 mtime 键兜底。
- **关停不断链**（谁拉起谁清理，落在服务内部的三处）：
  - `BrowserProxy.stop()` **限时**并返回布尔：driver 挂死时 Playwright 的 close 永不
    返回——不限时的话，关停会卡在关浏览器这一步、永久停在维护态。等待上限
    `utils.BROWSER_STOP_SEC`；放弃后返回 False，不抛。
  - SIGTERM 在 `do_shutdown` 的 `finally` 里：收尾途中抛出任何异常也必须走到它——
    否则进程僵死在维护态，而收尾的幂等闩已经落下，信号路径再进来也不会重做。
    `logs.service` 因此不因 stdout 坏掉而抛异常（stdout 只是给人看的副本）。
  - 浏览器一拉起（含半途失败）就把进程树登记进实例记录：`ensure_proxy` 失败路径
    **先登记再关**——关不掉的残留才有据可查。登记为空树不算登记了任何人。
  - 服务退出 `shutdown.exit_cleanup`（幂等）：关浏览器 → 核对 / 回收登记在案的
    进程树 → **确认没有残留**才删实例记录（记录一删，残留就无人认领）。确认不了
    （回收出错、进程表拿不到）或还有残留，记录留着——它还指得出该收谁，交给清理
    工具或下一个同端口实例。Windows 上进程随后被直接终止、`on_cleanup` 不会运行，
    收尾日志在 `exit_cleanup` 里落定，三平台一致。
    同理，新实例启动时若确认不了前任的残留已回收（`list_processes()` 返回 None），
    把那份登记**接管**过来（`records.adopt_tree`），不被本实例的记录覆盖掉；
    关干净了则清空登记（`records.clear_tree`）——过期的 driver pid 迟早被别的进程占用。
  - 关停不等卡死的建会话 / 拉起：`shutdown_browser` 拿登记锁与浏览器锁都只等
    `SHUTDOWN_LOCK_WAIT_SEC`。拿不到说明有建会话 / 拉起浏览器正卡在一个不再应答的
    driver 上（driver 可以在启动导航途中被冻结），无限等锁会让整个进程陪它一起
    卡死，而排水阶段已经等过它。这时照样往下关，并先把卡住的那一半按进程表补登记
    （`register_stray_tree`）再按登记回收，否则进程一退出它就是没人认领的孤儿。
  - 关停时限三处同源（`utils`）：排水 `SERVER_DRAIN_SEC` + 等锁 `SHUTDOWN_LOCK_WAIT_SEC`
    + 关浏览器 `BROWSER_STOP_SEC` + 回收余量 `REAP_WORST_SEC` = `SERVICE_EXIT_SEC`；
    上面那条兜底路径要多一轮回收 = `SERVICE_EXIT_STUCK_SEC`。cleanup 的优雅等待窗与
    client 的重启等待窗按后者推导，不许各写一个魔法数。
- **资源预检三平台原生生效**：可用内存不依赖非依赖项——Linux `/proc/meminfo`、
  macOS `vm_stat`（free + inactive）、Windows `GlobalMemoryStatusEx`；读取器读不到
  或抛错一律归为 None → 预检**跳过**（可用性优先），绝不抛给调用方。改预检必须
  同步 `tests/test_resources.py`，并在 CI 三平台矩阵上看结果。
- attach 模式最小侵入：未经用户明确要求不操作用户已有标签页（明确要求时经
  `list_user_tabs` / `adopt_tab` 按 index / url / title / active 指认；匹配到多个不猜，
  失败报文带候选清单）；收养页原样使用——不替它导航，只注销绝不关闭：会话关闭、会话
  换到别的页之后都不动它；只关自建标签页；绝不 close 用户 default context、不清用户
  storage、不抢自建页焦点、不把用户登录态悄悄落盘；空闲回收只清标签页、**连接永不断**
  （Chrome 每次重连都要用户授权）。
- attach 安全边界：不扫描固定端口；只读所配置数据目录的 DevToolsActivePort；
  目标不可用即硬错（带 candidates + 分类 remedy），**绝不静默连到别的浏览器**；
  失败四分类：文件层三类（not-enabled / unreadable / invalid）在
  `read_devtools_info` 单点判定（含非 ASCII 损坏字节），offline 由
  `_describe_browser_dir` / `_resolve_dir` 的 TCP 探测补充并带 reason——
  auto 解析据此分诊，崩溃残留的 stale 端口文件不得误报为可附着；
  remedy 按类给（agent 先代开浏览器再升级找用户；unreadable 指向显式端点配置）；
  `error_response` 的 klass 是必填关键字（漏传=TypeError，不许静默误分类）；
  `resolve_endpoint` 含同步文件 IO + TCP 探测，事件循环上调用必须 `to_thread`；
  进程级身份 pin——身份令牌含**端点直连**（目录 ↔ 端点、端点 ↔ 端点' 都算换目标），
  目录身份比较经 realpath + 大小写归一（macOS/Windows 大小写不敏感卷），
  本进程已附着后偏好改成另一目标，重连硬错不静默换；pin 只在 attach**完整启动成功**
  后落（半启动失败不留幽灵 pin）；`POST /attach/select` 的 message 必须如实说明
  重启后会不会按该偏好连接（显式配置优先于偏好）。
- **HTTP 入口校验**（http_guard，两条中间件：来源校验最外层、请求体校验最内层）：
  回环 Host 白名单、拒绝一切带 Origin 的请求、带 body 必须 application/json——
  绑 127.0.0.1 的「仅本机」语义由它真正执行（防任意网页 CSRF 驱动本机服务 /
  DNS rebinding 读响应）；请求体按 `ROUTE_SCHEMAS` 校验——顶层必须是对象，
  不认识的字段、类型不对、缺必填字段一律 400。判定都是纯函数（`guard_rejection` /
  `body_rejection`），拒绝必须落日志，报文不回显请求体内容。**新增 POST 端点必须
  同时登记 schema**（有守卫测试）；与配置项同名的字段用 `Configured(字段名)`——
  取值范围取自 `config.FIELDS`，不要另抄一份。处理函数经 `routes.read_body` 取到的
  就是已校验、已归一（丢掉 null 可选字段）的请求体；没经过中间件时它自己
  `request.read()`——不能先看 `can_read_body`（中间件读过之后流已到末尾，那个属性
  恒为 False）。协议级拒绝用真实状态码（400/403/415/409），**业务端点恒返 200** 的
  契约不变。未写进文档的旧别名（/run 的 `steps`、命令里的 `type`）不在契约里，不要重新引入。
- **端点不越职**：`GET /auth/profiles` 是纯文件读，不许为了列清单去拉浏览器（attach
  模式下等于凭空触发一次授权请求）；业务逻辑在 `app_state` / `executor`，处理函数
  只做取请求体、调用、包报文。
- **关停实例门**：`/shutdown` 必须携带当前 `instance_id`（GET /status 取得），
  失配 409 回显当前 id——防维护竞态误杀已被替换的新实例；排水语义不变。
- **一个实例一份日志**：日志文件按端口分（`logs.log_path(port)` → `server-<端口>.log`）。同机
  多实例共用一份时，滚动会互相截断、排障时分不清哪一行是谁写的；client 报「服务日志
  末尾」时读的也必须是它自己端口那一份。
- **实例记录与进程清理**（records.py + proc_tree.py + cleanup.py + server.py）：
  - **端口是实例的身份**。每个实例只写自己的 `~/.browser-agent/run/<端口>.json`
    （原子写），而且只在拿到端口之后才写（见「启动顺序」）。同机多实例各写各的，
    互不覆盖。删记录带实例 id：只删自己的。
  - PID 被复用的两道交叉核对（清理工具）：别的端口的记录也写着这个 pid = 它现在
    属于那一台实例，本记录已过期，不动；命令行里声明了 `--port=N` 且不是本记录的端口
    = 是别的端口上的实例，不动（按配置文件取端口的实例命令行里没有 `--port`，
    认不出来，所以前一道必须有）。
  - 服务进程身份三重核对：实例记录 → HTTP /status（pid 与实例 id）→ 命令行
    （`proc_tree.command_line`：系统程序一律按绝对路径调用，PowerShell 输出按
    utf-8-sig 解码——不剥 BOM 进程表 JSON 解析会静默失败）。**拿不到命令行就放过**，
    不退化成「pid 活着就杀」（PID 被复用会错杀无辜进程）；「读不到命令行」与「PID 被
    复用」要分开说；端口上的 /status 报文形状不可信（可能是任何程序在应答），坏报文
    只许导致「放过」，清理入口恒退出 0（只有命令行本身写错才退出 2，且**不执行任何
    清理**——把 `--orphans-only` 拼错时悄悄忽略它，等于对正在用的服务做了一次完整清理）。
  - 浏览器树残留**只回收记录里登记在案的**，而登记本身先过形状校验
    （`proc_tree.sanitize_tree`）：浏览器及其子进程以「`--user-data-dir=` 的**取值**等于
    登记的目录」核对（不是子串），目录必须是绝对路径且像 Playwright 的一次性 profile
    （系统临时目录下，或带 `playwright_chromiumdev_profile-` 前缀）；driver 以
    pid + **进程启动时间** + 命令行特征核对——只凭 pid + 命令行特征，PID 被别的项目的
    Playwright driver 复用时就会连它的整棵树一起杀掉。登记文件是要拿去发终止信号的
    名单，可能被手改或损坏：一个 `"/"` 若被当成子串有效，下次启动就会杀掉命令行里
    含着它的所有进程。不合格的成员一律丢弃（不抛异常）。没有登记就回收不了任何人
    （空树不列进程表）。attach 模式只有 driver 是我们拉起的，登记里不该出现浏览器——
    用户浏览器永不在回收范围。**严禁重新引入全机启发式扫描**（「命令行带 playwright
    字样 + 父链已断」也是按名全局查杀），更严禁 `pkill -f`。
  - `proc_tree.list_processes()` 拿不到返回 **None**（≠ 空表），`tree_leftovers`
    随之返回 None：调用方必须区分「没有残留」与「无从确认」。进程启动时间是平台相关
    令牌，只要求同一进程两次读取相同；`ps` 一律以 C locale 运行（本地化日期令牌随
    语言环境变）。
  - 回收时机全覆盖：浏览器关闭没关干净 / 服务退出 / 同端口新实例启动（前任残留）/
    清理工具。回收把进程表列两遍：等过一轮之后再列一遍，第一遍之后才被浏览器拉起的
    子进程也收走（第二遍列到的直接强杀；第一遍成员的等待不变，列到新成员时各多等
    一轮）。回收只报真收走的：终止失败的、列表与终止之间自己退出的都不算。服务退出
    与清理工具同一个口径：确认登记在案的树已经收干净才删实例记录；仍有成员、或进程表
    读不到时记录留着（清理工具在回收之后还给还在的成员留三秒——它们多半跟着主进程
    自己退）。
  - 删记录带实例 id 比对（`records.remove(port, instance_id)`）：从判定「已死」到收尾
    之间端口上可能已经起了新实例，它的记录不能被顺手删掉。
  - 清理范围（按实例记录）：不带 `--port` 看全部记录，目标 = 配置端口上的实例——同机
    别的会话可能正在用其他端口上的实例，在运行的原样不动，已死实例的残留一并回收；
    带 `--port N` 只看那一条记录（在运行就关停、已死就回收），别的端口都不碰。
    `--orphans-only` 绝不关停在运行的服务：服务在跑就什么都不动，服务已死才回收（收干净
    才清记录）。没有记录不扫全机。
  - 存活探测统一走 `proc_tree.is_alive`：存在但无权探测（EPERM / ACCESS_DENIED）
    算「活着」；已经退出、只等父进程收尸的僵尸算「已退出」——`os.kill(pid, 0)` 对僵尸
    同样成功，只凭它会把一台已经优雅退出的服务当成没退，清理工具干等满优雅窗口再误报
    「升级为强杀」。状态从 Linux 的 `/proc/<pid>/stat`、其余类 Unix 的 `ps` stat 列读，
    读不到时按「活着」算；Windows 的 `os.kill(pid,0)` 实为 CTRL_C_EVENT，禁止直接用。
  - client 拉起服务必须 `start_new_session`（POSIX）/ `DETACHED_PROCESS`（Windows），
    这是进程树清理与终端解耦的前提。本机 HTTP 探测绕过代理环境变量（ProxyHandler({})）。
- attach 端口防护：自建页/收养页**页级** + 服务自建 context（isolated 会话）
  **context 级**（覆盖弹窗与后续页）拦截页面脚本对本机 CDP 调试端口
  （127.0.0.1/localhost:{port}）的 http 探测；WebSocket 握手不经 route，不在
  拦截范围；用户 default context 只做页级（不改用户环境网络行为）；收养结束
  `unroute` 撤防护不留残余；只拦本连接端口、挂载失败不阻断建页；
  managed 模式（pipe 传输）不涉及。
- 页级空闲回收（`BROWSER_AGENT_TAB_IDLE_SEC`）只关**自建**页；各会话
  active_tab、**在途批会话（锁被持有）名下的页**永不回收（批中途 switch_tab 的
  目标页等批结束才回写 active_tab，期间靠 `_set_current_tab` 触碰保活 + 锁守卫
  双保险）；收养页永不关闭——没有会话再把它当操作目标时到点只取消注册
  （`close_idle_tabs` 的 `releasable`）；扫描为批完成后事件驱动（`executor.sweep_idle_tabs`
  节流）+ 心跳兜底；
  `--probe` 探测范围严格限定在应用数据根目录内
  （Local State 标志、深度/数量上限、软链接不越界）。
- **批的成败口径**（`executor`）：批的 `ok` 只看 `errors`——任何一步失败都计入，批级
  宏指令（`loop` / `multi_page_batch`）的子命令或单个 URL 失败也算这一步失败。
  `if_error_then` 对命令报失败与步骤超时同样生效（降级链全部成功时抹掉原失败，
  `executor._run_fallbacks`）；`stop_on_error` 在没有降级链、或降级链没有全部成功时生效。分发器把命令内部
  的异常都包成结果字典返回、不抛——只在异常路径上做某件事，等于对普通的命令失败不做。
  降级链里的命令与普通命令同一套记账：过 `_PageGate.note`（链里成功的 `adopt_tab` 解除
  对后面命令的拦阻）、换了操作目标页同步回会话（`executor._sync_session_tab`，宏指令的
  子命令同样算）、截图记进批的 `screenshots`。服务插入的空白页自动导航不计入 `errors`
  （主循环认 `auto` 步，降级链里不计入成败）。宏指令只在批的主循环里执行：降级链里的
  宏指令由分发器报「未知命令」，不为它开页。
  主循环只管取命令与分派（`_BatchRun` 是一个批的执行现场）；一步的执行与记账各是一个
  小函数。自愈（`_try_self_heal`）接在两条路上：步骤到点，以及命令自己报的超时（Playwright
  到点抛出，被分发器包成带原因的失败结果）——两条收尾都先问它。适用范围是选择器写成了
  `text=` / `has-text=` 的点击 / 输入类命令——页面上找得到那个文字，就把选择器换成 `text=`
  重试一次（就地改写命令）。
- **步骤时限必须比命令自己的超时长**（`timeouts.step_timeout_ms`）：它是兜住「底层抛不出
  错误」的熔断。两个计时器同时到期时先到的是步骤超时，命令到点自己报的失败（带原因）
  就被取消了，调用方只剩一句「操作超时」。不带 `timeout` 的命令，步骤时限是 Playwright 的
  缺省超时（配置项 `timeout`，缺省 30 秒；`wait_for` 不低于 60 秒）加缓冲；
  `PLAYWRIGHT_TIMEOUT_ACTIONS` 里的 `navigate` 与交互命令、`WAIT_ACTIONS` 里的等待类命令带
  `timeout` 时是其值加缓冲——`navigate` 与交互命令的 `timeout` 经 `timeouts.playwright_timeout_kw`
  转给 Playwright；`fill_form` 的 `timeout` 逐个字段转给 Playwright（等字段出现、做动作各一段），
  步骤时限按字段数累加；其余命令的 `timeout` 就是步骤时限。`timeout` 写坏了（不是正数，`timeouts.timeout_problem`）的
  命令一律不执行：主循环、降级链、宏指令的子命令都报同一句「timeout 需为正数（毫秒）」。降级链
  与宏指令的子命令时限不低于 30 秒（`extract` 不低于 15 秒；服务插入的空白页自动导航不套这个
  下限，与它在主循环里同一个时限），同一条命令在主循环里的时限更长
  时跟着放长；子命令到时限被截断时报一句带时长的超时。失败原因经 `timeouts.playwright_error`
  取 Playwright 报错里最关键的一条线索（`PLAYWRIGHT_CLUES`，越靠前越接近根因；标记锚定行首，
  遮挡锚定行尾，选择器与元素预览里的同形文字撞不上），去掉终端转义序列；首行只是个以冒号
  结尾的开头时接上下一行（原因在那里）；失败提示
  `executor._timeout_hint` 的原因与对策按同一条线索给。导航超时只是不再等，页面里那次导航
  还在继续：紧挨着再 `navigate` 同一地址会被浏览器立刻中止（`net::ERR_ABORTED`——不是
  超时报错，对不上线索表，由下面那条 `net_failure` 解释；实测隔 2 秒仍然如此，隔 3 秒就是一次
  从头加载的新导航），所以导航超时的对策先让人 `wait_for` 等页面上的内容。主循环里记失败
  一步要等提示里的截图（`executor.FAILURE_SHOT_TIMEOUT_MS`，5 秒：截图等页面稳定，页面卡在
  导航里时不设上限会一路等到 Playwright 的缺省超时），重试落不进那个窗口；宏指令的子命令
  之间是紧挨着的。
  `test_e2e_diagnostics.py` 在真浏览器上守着这几件事，`test_step_failures.py` 守截图的上限。
- **目标没打开的报文按浏览器的错误码读**（`timeouts.net_failure`）：导航类报错不带 Call log，
  线索表对不上——原因在错误码里（Chromium 的 `net::ERR_…`，目标是个文件时是 Playwright 的
  「Download is starting」），每类错误码有各自的原因与对策（连接被拒、域名解析不了、证书、
  TLS、重定向循环、保留端口、被另一次导航顶替、文件下载……；没单独列出的先按族、再带错误码
  说通用那一句）。对策里要检查的地址取自报文首行的「at <地址>」——`hint.current_url` 是页面
  当前停着的地址，导航失败时它是上一页或浏览器的错误页，不是打不开的那个目标。标记都是
  报错原文，新增一类先在真实 Chromium 上采到原文再写进表
- **可交互元素的编号只有一条规则**（`proxy_dom.INTERACTIVE_SEL`）：清单
  （`get_interactive_elements`）、标注（`get_annotated_dom`）、按编号取元素
  （`ELEMENT_AT_JS`，`click_by_id`）嵌的是同一段取元素的脚本——哪一处另写一套选择器，编号就
  指到别的元素上（目标前面多一个禁用的控件、一个不带 href 的链接就错位）。编号是清单里的
  位置，只对列出清单那一刻的页面有效：`find_and_act` 自己重列、不读两秒内的元素缓存；取到
  元素之后先核对它还是清单里的那一项（标签、类型与文字；三样都相同的元素之间不区分），换了就
  报错不动它；`description` 为空的 `find_and_act` 不执行。`click_by_id` 只拿得到调用方给的编号：
  调用方把清单里那一项的 `text` 一起带上时同样先核对，对不上不动：`text` 得是那个元素的名字之一
  （自己的文字、占位文字、aria-label、title、关联的 label——输入框自己的文字是空的；
  `find_and_act` 的候选给的 `text` 原样能用）。对元素的动作走
  真实输入，不用页面脚本合成事件——被遮罩挡住时才报得出被谁挡住。出帧时交给 Playwright
  （句柄的 click / fill / check，经可操作性检查）；页面不出帧时（少见：
  Playwright 等「稳定」靠动画帧，帧不来就等到超时；后台标签页不在其列，见下面「焦点模拟」一条）
  先探一下 `requestAnimationFrame` 300 毫秒内触不触发，不触发就不等它——
  `proxy_act._ELEMENT_POINT_JS` 自己看有尺寸、没隐藏、没禁用，再从元素所在的文档一路往外看
  那个点上点得到的是不是它，过得去按主视口坐标发鼠标事件 / 键盘输入，到点还做不了按同样的措辞
  报原因，结果里带 `note`；页面自己报 hidden 时直接走这条路。这条路的已知边界（有意的取舍）：
  命中检查与发鼠标事件是两次调用、不是原子的，中间页面变了会点到旧坐标，点完不复核；iframe 带
  CSS transform 时坐标换算会偏；scroll-behavior: smooth 的滚动容器不出帧时滚不到位。
  页面上任何按位置 / 编号寻址的新命令都遵守这一条
- **语义匹配认不准就不动手**（`proxy_act.find_and_act`）：在整页的可交互元素里找
  （`_FIND_LIMIT`，5000；`get_interactive_elements` 缺省只列前 50 个），匹配源是元素的文字 / label /
  aria-label / placeholder / title（评分放到线程里算，不占服务的事件循环）。一个源对得上的程度
  从高到低：与描述相同（100）；描述是它的一部分（占得越多越高，在文字开头的再加一点——
  「登录/注册」压过「微信登录」）；它与描述有一段不小的公共文字（封顶 99，比不过完全相同的）——
  带拉丁字母或数字的按整词，其余看最长公共子串占两边较短一方的比例（`_MIN_OVERLAP`：中文没有
  词边界，「登录」对得上「登录按钮」），只对上一部分时描述开头的两个字得在公共段里（「删除好友」
  不拿去点「添加好友」）；只有描述里的某个词出现在它里面。元素文字恰好是「反义动词 + 描述」
  （`_NEGATIONS`：退出 / 取消 / 删除 / 关闭 / cancel / remove / un …）时不算对上——「退出登录」不是
  「登录」，attach 模式下点掉的是用户真实的登录态；只认这一种形状，表外的照常（「加载更多」对
  「更多」仍算）。得分取到小数点后 6 位再比同分。最高的分不够（`_MIN_SCORE`）或同分的有好几个
  都回失败并列出 `candidates`——不点第一个碰运气；候选的 `text` 是对得上的那段名字，原样给
  `click_by_id` 的 `text`。对不上时 `all_elements` 只列前 `_SHOW_LIMIT` 项。清单缓存里那份可能比
  这次要的长，命中时按 `limit` 截
- **attach 连接期间浏览器不节流任何标签页**：Playwright 经 CDP 连上时给每个标签页开焦点模拟
  （`Emulation.setFocusEmulationEnabled`），后台标签页照常出帧、定时器不降频（页面里的
  `setTimeout(0)` 链与前台页一样快），
  `document.visibilityState` 是 visible、`document.hasFocus()` 为真；服务断开即恢复。所以页面
  自报的前台状态分不出真假：`adopt_tab` 的 `active: true` 只在浏览器里只有一个读得了的标签页
  时认得出，更多时列候选不猜。它的公开接口关不掉这个模拟（开在 Playwright 自己的 CDP 会话上；
  另起会话发 false 只改得了 `hasFocus`）——别在这上面做文章
- **命令行的 `run` / `check` 与 HTTP 回同一份应答**（`cli._emit_report`、`client.report_for_output`）：
  stdout 上只有一份 JSON（成功步骤的数据、失败步骤的 `error` / `hint` / 候选清单都在），过程
  信息走 stderr；失败步骤的截图落成文件（`hint.screenshot_path`），HTTP 应答与 Python API 的
  返回值里仍是 `hint.screenshot_base64`。落下的截图（`report_<名>_stepN.png`）跟着报告保留：
  报告不在了就删（`reports._cleanup_reports`），不自己攒
- **失败提示里的原因**（`executor._record_failed_step`）：命令自己报的失败（结果不是分发器包
  异常的形状 `{success, error}`）原因就是 `error` 那句——不按关键词猜，描述与页面文字会原样
  出现在 `error` 里；报文是浏览器报错的形状（「<api>: Timeout …」，前面可以套着「登录命令第 2 条
  （fill_form）失败: #user:」或「…判不了登录态：」这样的前缀）或带着网络错误码时才照线索表读（`timeouts.reported_cause`）；未知命令仍归「使用了不存在的命令
  名称」。抛出来的报错先按类型归类，认不出类型时原因也是报错
  那句，不写「未知错误」。被拦下不执行的命令（收养没成功之后的）只带它自己给的那句
- **命令返回 `ok: false` 时顶层必须带 `error`**：执行器把 `result["error"]` 当这一步的
  `error`，没有它调用方只能拿到一句「操作返回了失败状态但未提供详细信息」。复合命令
  （`find_and_act` / `fill_form` / `ensure_auth`）把没做成的那一步的原因放到顶层，细节留在
  `action_result` / `results` / `steps` 里
  自愈取文字选择器里的文字：引号内的
  整段（引号里的 `>>` 是文字），不带引号时到 `>>` 或闭合括号为止；`text=` 只认每一段选择器的
  开头，链式选择器里同时有 `has-text=` 时取 `text=` 那一段；改写后与原选择器相同就不重试。
- **`ensure_auth` 只复用或续登带判定规则的已有 profile**（`proxy_auth.ensure_auth_blocker`）：
  profile 不存在、文件读不出来、或没有 `auth.check` 时判不了登录态——复用不了，续登之后
  也落不了盘，开工前就否决，不执行任何登录命令；HTTP 的 `/auth/ensure` 先问它，被否决的
  请求不登记会话、不开页（带 profile 的请求都不为它开页：判定与登录命令在 profile 自己的
  隔离 context 里）。新登录态在
  登录后用 `save_profile` 存，判定规则写进 profile 文件。登录命令经 `_dispatch` 下发，每条的
  时限与命令批里的同一条规则（卡住的命令不会把请求永远占住），逐条记成败、一条没做成就停
  （`login_failed`，`steps` 是每条的成败）；登录命令里不能再写 `ensure_auth`。profile 落盘
  失败、profile 页开不出来都回失败结果（一句原因），HTTP 的 `/auth/ensure` 对意外崩溃兜底
  （`executor.crash_report`，恒返 200）。判定规则要读
  页面（`js` / `url_pattern`）而 profile 的 origin 打不开时给不出判定：`check_failed` /
  `authenticated: null`，不在空白页或错误页上判一个「未登录」，也不拿登录命令去动它；
  `cookie_exists` 不读页面，照常判定。
- 共享用户上下文中 `clear_storage` / `session/refresh` / `auto_save` 必须拒绝或跳过。
  守卫（`AppState.shared_context_refusal`）看的是**操作目标页实际所在的 context**，
  不只看会话声明的模式：isolated 会话收养或切到 default context 里的一页之后同样拒。
  `/session/refresh` 的守卫在会话锁内做，且先判会话还在不在（拿到锁之前操作目标可能
  已被换掉、会话可能已被 `/session/stop` 关掉而路由还钉在用户的一个标签页上）。会话还
  没有页时 `clear_storage` 清的是它名下 context 的 cookie（不凭空建 context）。
- **重启要等旧实例真正退出**（`client.restart_service`）：旧实例已在排水时不重复发
  一次关停，但必须等它退出再起新的——直接报「正在关停」失败会让 shutdown 之后紧跟的
  重启落空。
- **校验函数只说合格与否，不抛异常**：`config` 里的取值判定会被 cleanup、server、
  HTTP 入口三处调用，`urlsplit` 遇到非法 IPv6 地址会自己抛 ValueError——包住。
- `load_profile(into="new")` 默认要导航到 profile 的 origin：新建的页要接住
  `_register_page` 的返回值再导航——它是协程，不接返回值拿不到页。打不开 origin 如实报：
  登录态已经注入，结果里 `navigated: false`、`navigation_error` 是原因。
- 业务端点恒返 200，逻辑成败看 `ok` 字段；凭证只落文件，不进日志/响应/站点经验。
- 全生命周期日志（logs.py）**单写者**：只有服务进程 activate(port)；`log_path(port)`
  无副作用（不建目录不触发迁移）；新增事件打点走 `logs.service`（stdout + 文件），
  不要绕过直写文件。
- 所有文件操作入口做路径穿越校验（profile 名 / 域名 / 下载文件名）。
