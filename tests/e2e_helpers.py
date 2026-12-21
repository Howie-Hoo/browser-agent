"""E2E 公共设施 — 本地测试页 + 服务进程编排。

只在 RUN_E2E=1 时由 test_e2e_*.py 使用（需要真实浏览器环境）。
绝不触碰真实用户数据：BROWSER_AGENT_HOME 一律指向临时目录。
跨平台（Windows / macOS / Linux 同一套用例）：子进程输出严格按 UTF-8 解码
（CLI 的 stdout 与 stderr 都固定输出 UTF-8，Windows 控制台默认代码页不是），
进程表/挂起/存活探测按平台各走系统一手接口。
"""
from contextlib import contextmanager
import http.server
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

import httpx

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

MAIN_PAGE = """<!doctype html><html><head><title>E2E 标的页</title></head><body>
<h1 id="main-title">E2E 标的页</h1>
<button id="counter" onclick="document.getElementById('count').textContent=
  (parseInt(document.getElementById('count').textContent||'0')+1)">计数</button>
<span id="count">0</span>
<button id="semantic-target">语义目标按钮</button>
<a id="next" href="/second">去第二页</a>
<form id="signup" onsubmit="event.preventDefault()">
  <input id="phone" name="phone" placeholder="手机号">
  <input id="pwd" name="pwd" type="password">
  <select id="city"><option value="sh">上海</option><option value="bj">北京</option></select>
  <label><input type="checkbox" id="agree"> 同意条款</label>
  <button type="submit" id="submit-btn">提交</button>
</form>
<iframe id="embed" src="/iframe" title="内嵌页" width="300" height="120"></iframe>
<div id="lazy"></div>
<script>setTimeout(()=>{document.getElementById('lazy').textContent='异步内容出现'},400)</script>
<ul id="items"><li>条目一</li><li>条目二</li><li>条目三</li><li>条目四</li><li>条目五</li></ul>
</body></html>"""

SECOND_PAGE = """<!doctype html><html><head><title>第二页</title></head><body>
<h1 id="second-title">第二页内容</h1></body></html>"""

# /slow：正文晚这么久（秒）才到；?sec=<秒> 可以更长
SLOW_PAGE_SEC = 3.0

# 自跳页：落地 TIMER_REDIRECT_SEC 秒后自己跳到 /second。这期间若有一次导航还没完成，它会被顶替
# （navigate 报 net::ERR_ABORTED）。用例把下一条 navigate 紧跟在同一个批里发出：跳转离落地太远
# （经服务实测 5 秒开外）顶替不了进行中的导航，两条导航隔着一次请求也未必赶得上
TIMER_REDIRECT_SEC = 2.0
TIMER_PAGE = ("<html><head><title>定时跳转</title><script>setTimeout(function(){location.replace('/second')},"
              + str(int(TIMER_REDIRECT_SEC * 1000)) + ")</script></head><body>定时跳转</body></html>")

# 坐标点击标的页：目标区内点击计数并记录命中坐标（click_xy 实战验证用）
XY_PAGE = """<!doctype html><html><head><title>坐标页</title></head>
<body style="margin:0">
<div id="xy-target" style="position:absolute;left:100px;top:100px;width:200px;height:100px;
  background:#4a7">点击目标（命中会计数并记录坐标）</div>
<span id="hits" style="position:fixed;left:2px;top:2px;font-size:12px">0</span>
<script>
window.lastClick = null;
document.addEventListener('click', e => {
  if (e.target.closest('#xy-target')) {
    document.getElementById('hits').textContent =
      parseInt(document.getElementById('hits').textContent || '0') + 1;
    window.lastClick = {x: e.clientX, y: e.clientY};
  }
});
</script></body></html>"""

# 超长页：direction=top/bottom 滚动验证用
TALL_PAGE = """<!doctype html><html><head><title>长页</title></head>
<body style="margin:0;height:6000px"><div style="height:6000px">tall</div></body></html>"""

IFRAME_PAGE = """<!doctype html><html><head><title>iframe 内部</title></head><body>
<h1 id="iframe-title">iframe 内部标题</h1>
<button id="if-btn" onclick="this.textContent='iframe 已点'">iframe 按钮</button>
<input id="if-input" placeholder="框架里的输入框">
</body></html>"""

# 多文件上传页：upload_file 数组实战验证用
UPLOAD_PAGE = """<!doctype html><html><head><title>上传页</title></head><body>
<input id="files" type="file" multiple>
<input id="single" type="file">
<div id="report"></div>
</body></html>"""

# 遮罩页：点击超时的报文要说出被谁挡住、元素为什么点不了（Playwright 诊断线索的真实链路）
OVERLAY_PAGE = """<!doctype html><html><head><title>遮罩页</title></head><body>
<button id="under">被遮住的按钮</button>
<button id="hidden" style="display:none">看不见的按钮</button>
<div id="mask" style="position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:9"></div>
</body></html>"""

# 编号页：列清单、标注、按编号点击必须给出同一个编号。页面上故意放着会让「各写一套选择器」错位
# 的元素（禁用的按钮、不带 href 的链接、role=tab）。缺省铺一层遮罩，?mask=0 不铺；带 onclick 的
# 元素被点到时把自己的名字记进 #log
OFFSET_PAGE = """<!doctype html><html><head><title>编号页</title></head><body>
<button id="draft" disabled>保存草稿</button>
<a id="home" onclick="hit('home')">首页</a>
<div role="tab" id="tab" onclick="hit('tab')">详情</div>
<button id="edit" onclick="hit('edit')">编辑</button>
<button id="del" onclick="hit('delete')">删除</button>
<input id="phone" placeholder="手机号">
<label><input type="checkbox" id="agree" onclick="hit('agree')"> 同意</label>
<button id="under" onclick="hit('under')">被遮住的按钮</button>__MASK__
<button id="ghost" style="display:none">看不见的按钮</button>
<button id="zero" style="width:0;height:0;padding:0;border:0">没有尺寸的按钮</button>
<button id="veiled" style="visibility:hidden">藏起来的按钮</button>
<div id="log"></div>
<script>function hit(x){document.getElementById('log').textContent += x + ' '}</script>
</body></html>"""
OFFSET_MASK = '<div id="mask" style="position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:9"></div>'

# DOM 篡改页：主世界改写 querySelectorAll（反自动化常见手法）。
# 隔离环境（isolated world）有自己的一套 DOM 原型——eval_js isolated 应读到真实 DOM
TAMPER_PAGE = """<!doctype html><html><head><title>篡改页</title></head><body>
<ul id="list"><li>真实条目 A</li><li>真实条目 B</li></ul>
<script>
Document.prototype.querySelectorAll = function () {
  return [{ textContent: "假条目" }];
};
</script></body></html>"""

# 语义匹配页：?n=<页首放多少个链接>&rows=<几行「编辑 / 删除」>。链接把后面的元素挤到清单第 60 个之外
SEMANTIC_PAGE = """<!doctype html><html><head><title>语义页</title></head><body>
<div id="log"></div><nav id="nav"></nav>
<button id="login" onclick="log('login')">登录</button>
<input id="phone" placeholder="请输入手机号" oninput="log('phone:' + this.value)">
<button id="target" onclick="log('target')">目标按钮</button>
<div id="rows"></div>
<script>
function log(x) { document.getElementById('log').textContent += ' ' + x; }
const q = new URLSearchParams(location.search);
const nav = document.getElementById('nav');
for (let i = 0; i < Number(q.get('n') || 0); i++) {
  const a = document.createElement('a'); a.href = '#n' + i; a.textContent = '导航链接' + i; nav.appendChild(a);
}
const rows = document.getElementById('rows');
for (let i = 1; i <= Number(q.get('rows') || 0); i++) {
  const div = document.createElement('div');
  div.innerHTML = '<span>订单' + i + '</span> <button onclick="log(\\'edit' + i + '\\')">编辑</button>' +
                  ' <button onclick="log(\\'del' + i + '\\')">删除</button>';
  rows.appendChild(div);
}
</script></body></html>"""

# 噪点页：JPEG 与 PNG 的体积对比用。纯色 / 文字页上 PNG 可能比 JPEG 还小
# （无损压缩对大片相同颜色极有效），只有照片型内容（不可压缩的随机像素）才能
# 稳定体现 JPEG 的体积优势
NOISE_PAGE = """<!doctype html><html><head><title>噪点页</title>
<style>body{margin:0}</style></head><body>
<canvas id="noise" width="640" height="480"></canvas>
<script>
(function () {
  const ctx = document.getElementById('noise').getContext('2d');
  const img = ctx.createImageData(640, 480);
  for (let i = 0; i < img.data.length; i += 4) {
    img.data[i] = Math.random() * 256;
    img.data[i + 1] = Math.random() * 256;
    img.data[i + 2] = Math.random() * 256;
    img.data[i + 3] = 255;
  }
  ctx.putImageData(img, 0, 0);
})();
</script></body></html>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        extra = None                     # 除 Content-Type 之外还要带的响应头（/attach）
        if self.path.startswith("/slow"):
            # 正文迟迟不来：等到 load 的导航在它到之前一直悬着（导航超时的用例要一个加载得慢的页）
            longer = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("sec")
            time.sleep(float(longer[0]) if longer else SLOW_PAGE_SEC)
            body = SECOND_PAGE
        elif self.path.startswith("/iframe"):
            body = IFRAME_PAGE
        elif self.path.startswith("/second"):
            body = SECOND_PAGE
        elif self.path.startswith("/semantic"):
            body = SEMANTIC_PAGE
        elif self.path.startswith("/noise"):
            body = NOISE_PAGE
        elif self.path.startswith("/xy"):
            body = XY_PAGE
        elif self.path.startswith("/tall"):
            body = TALL_PAGE
        elif self.path.startswith("/upload"):
            body = UPLOAD_PAGE
        elif self.path.startswith("/overlay"):
            body = OVERLAY_PAGE
        elif self.path.startswith("/tamper"):
            body = TAMPER_PAGE
        elif self.path.startswith("/offset"):
            body = OFFSET_PAGE.replace("__MASK__", "" if "mask=0" in self.path else OFFSET_MASK)
        elif self.path.startswith("/timer"):
            body = TIMER_PAGE
        elif self.path.startswith("/attach"):
            body, extra = b"attachment-bytes", [("Content-Type", "application/octet-stream"),
                                                ("Content-Disposition", "attachment; filename=report.bin")]
        else:
            body = MAIN_PAGE
        # ?title=<文字> 改写页面标题：用例要一个标题独一无二的标签页时用它（按标题指认 /
        # 关键词匹配几个的断言才不依赖别的用例开过什么页）
        title = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("title", [None])[0]
        if title and isinstance(body, str):
            body = re.sub(r"<title>.*?</title>", f"<title>{title}</title>", body)
        extra = extra or [("Content-Type", "text/html; charset=utf-8")]
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(200)
        for name, value in extra:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class _PageServer(http.server.ThreadingHTTPServer):
    """本地测试页的服务。监听队列放大：一次导航 Chrome 会同时开好几个连接（预连接、文档、
    iframe），服务线程一时没被调度到（runner 忙）时它们都排在队列里——默认队列只有 5 个，
    排不队的连接在 Windows 上被直接重置（首屏导航落在错误页上）。"""
    request_queue_size = 128
    daemon_threads = True


def start_page_server(port: int) -> _PageServer:
    srv = _PageServer(("127.0.0.1", port), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def own_config(home: str) -> str:
    """测试自己 HOME 里的配置文件路径；没有就写一份空的（显式指定的配置文件必须存在）。"""
    config = os.path.join(home, "browser_agent.yaml")
    if not os.path.isfile(config):
        with open(config, "w", encoding="utf-8") as f:
            f.write("{}\n")
    return config


def isolated_env(home: str, **extra) -> dict:
    """E2E 子进程的环境——各套 E2E 起服务 / 跑 CLI / 跑清理工具共用这一份，不各抄一份：
    临时 HOME；产物目录跟着 HOME 走（不设的话报告 / 截图落进仓库的 temp/）；仓库在
    PYTHONPATH 上；配置只读测试自己 HOME 里的那一份（BROWSER_AGENT_CONFIG 钉过去）——
    开发机仓库根的 browser_agent.yaml、环境变量里的配置都不渗进 E2E，套件写进 HOME 的
    配置不会在别的机器上被静默盖掉。"""
    return dict(os.environ, BROWSER_AGENT_HOME=home,
                BROWSER_AGENT_REPORT_DIR=os.path.join(home, "reports"),
                BROWSER_AGENT_CONFIG=own_config(home), PYTHONPATH=REPO, **extra)


class Service:
    """browser-agent 服务进程包装（隔离 HOME，托管生命周期）。"""

    def __init__(self, port: int, home: str, extra_args: list = None):
        self.port = port
        self.home = home
        self.base = f"http://127.0.0.1:{port}"
        self.extra_args = extra_args or []
        self.proc = None
        self.http = httpx.Client(timeout=90, proxy=None)

    def start(self, timeout=90) -> None:
        # 等待上限，不是断言：CI 上几个 worker 同时冷启动时（macOS runner 只有 3 核）服务要
        # 三四十秒才应答，45 秒的余量太薄；起不来时多等一会儿无妨
        # 独立进程组：与生产 client 拉起语义一致（终端解耦 + 可整树终止），
        # 强杀类用例的 killpg 不会波及 pytest 自身进程组
        kwargs = {}
        if os.name != "nt":
            kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "browser_agent.server",
             f"--port={self.port}", "--headless"] + self.extra_args,
            cwd=REPO, env=isolated_env(self.home),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs,
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                r = self.http.get(f"{self.base}/status", timeout=2)
                if r.status_code == 200 and r.json().get("service") == "browser_agent":
                    return
            except Exception:
                pass
            time.sleep(0.3)
        raise RuntimeError(f"服务 {self.port} 启动超时")

    def get(self, path, **kw):
        return self.http.get(f"{self.base}{path}", **kw).json()

    def post(self, path, payload=None, timeout: float = None, **kw):
        """timeout：这一次请求的客户端超时。不给就用客户端默认的 90 秒——显式传 None 在 httpx
        里是「不限时」，所以只有给了才往下传。其余 kw 交给 httpx。"""
        if timeout is not None:
            kw["timeout"] = timeout
        return self.http.post(f"{self.base}{path}", json=payload or {}, **kw).json()

    def run(self, commands, sid="", timeout: float = None, **kw):
        """发一个命令批。timeout 是客户端这一下的超时（不进请求体）；kw 并进请求体
        （context、stop_on_error 这类 /run 的顶层字段）。"""
        body = {"commands": commands, **kw}
        if sid:
            body["session_id"] = sid
        return self.post("/run", body, timeout=timeout)

    def shutdown(self):
        # 有意不复用 client.shutdown（测试骨架与被测代码保持独立），
        # 手写同一关停协议：GET /status 取 instance_id → POST /shutdown
        try:
            status = self.http.get(f"{self.base}/status", timeout=3).json()
            self.http.post(f"{self.base}/shutdown",
                           json={"instance_id": status.get("instance_id", "")},
                           timeout=10)
        except Exception:
            pass
        if self.proc:
            try:
                self.proc.wait(timeout=10)
            except Exception:
                self.proc.kill()
        self.http.close()


def run_cli(home: str, *args, port: int, timeout: float = 90) -> tuple:
    """真实 CLI 子进程（agent 的实际用法）：隔离 HOME + PYTHONPATH + 仓库 cwd。返回 (退出码, stdout+stderr)。"""
    code, out, err = run_cli_streams(home, *args, port=port, timeout=timeout)
    return code, out + err


def run_cli_streams(home: str, *args, port: int, timeout: float = 90) -> tuple:
    """同 run_cli，但标准输出与标准错误分开回：(退出码, stdout, stderr)——命令行把报告的 JSON 放在
    stdout 上、过程信息放在 stderr 上，断言要分开看。

    CLI 启动契约（环境注入/解释器/cwd）的唯一实现——lifecycle 与 attach 两套 E2E 共用，不各抄一份。
    """
    # port 是必填关键字：不传就会落到默认端口——那上面跑着用户真实的服务
    cmd = [sys.executable, "-m", "browser_agent.client", *args, f"--port={port}"]
    r = subprocess.run(
        cmd, capture_output=True, encoding="utf-8", timeout=timeout,
        env=isolated_env(home), cwd=REPO, check=False)
    return r.returncode, r.stdout or "", r.stderr or ""


def ok_step(report, idx):
    """断言第 idx 步成功并返回其 data。"""
    assert report["steps"][idx]["ok"], report["steps"][idx]
    return report["steps"][idx]["data"]


def wait_active_batches(get_status, n=2, timeout=6.0, poll=0.05):
    """轮询 /status 直到 active_batches >= n（并行证明的结构性判据）。"""
    import time as _t
    deadline = _t.monotonic() + timeout
    best = 0
    while _t.monotonic() < deadline:
        try:
            best = max(best, get_status().get("active_batches", 0))
            if best >= n:
                return best
        except Exception:
            pass
        _t.sleep(poll)
    return best


def fresh_home(prefix="ba-e2e") -> str:
    d = tempfile.mkdtemp(prefix=prefix)
    return d


def cleanup_home(home: str) -> None:
    shutil.rmtree(home, ignore_errors=True)


# ── 真实 Chrome 编排（临时 profile，自管端口）────────────────

CHROME_CANDIDATES = [
    # macOS
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    # Linux
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/microsoft-edge",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    # Windows（%LOCALAPPDATA% 经 expandvars 展开）
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
# 发行版包名不一：固定路径都没有时再找 PATH
_CHROME_NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                 "microsoft-edge")


def find_chrome() -> str:
    for candidate in CHROME_CANDIDATES:
        path = os.path.expandvars(candidate)
        if os.path.isfile(path):
            return path
    for name in _CHROME_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return ""


# ── 进程观测与控制（三平台；只用于测试断言与场景构造）──────────

_PS_PROCS = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-CimInstance Win32_Process"
             " | Select-Object ProcessId,ParentProcessId | ConvertTo-Json -Compress")


def _process_edges() -> dict:
    """{父 pid: [子 pid…]}：POSIX 读 ps，Windows 读 PowerShell CIM（测试自己的观测
    手段，不复用被测代码的清理/探测实现）。"""
    if os.name == "nt":
        raw = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                              _PS_PROCS], capture_output=True, encoding="utf-8", timeout=60,
                              check=False).stdout
        rows = json.loads(raw) if raw.strip() else []
        if isinstance(rows, dict):
            rows = [rows]
        pairs = [(int(r["ProcessId"]), int(r["ParentProcessId"])) for r in rows]
    else:
        out = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True,
                             encoding="utf-8", timeout=10, check=False).stdout
        pairs = [tuple(int(x) for x in line.split()) for line in out.splitlines()
                 if len(line.split()) == 2]
    edges = {}
    for pid, ppid in pairs:
        edges.setdefault(ppid, []).append(pid)
    return edges


def descendant_pids(root_pid: int) -> list:
    """root_pid 的全部后代 pid（只读本机进程表）。"""
    edges = _process_edges()
    result, queue = [], [root_pid]
    while queue:
        for child in edges.get(queue.pop(), []):
            result.append(child)
            queue.append(child)
    return result


def pid_alive(pid: int) -> bool:
    """进程是否还活着（含未收尸的 zombie）。"""
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        wpid, _ = os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        return True   # 不是本进程的子进程且 kill 成功 → 活着
    return wpid != pid  # 是本进程子进程且已退出 → waitpid 收尸后算消失


def wait_pid_gone(pid: int, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.3)
    return not pid_alive(pid)


def _suspend_or_resume(pid: int, resume: bool) -> None:
    """挂死模拟：POSIX 用 SIGSTOP/SIGCONT，Windows 用 NtSuspend/NtResumeProcess
    （Windows 无 SIGSTOP；这组内核接口自 XP 起稳定，psutil 的 suspend 同样走它）。"""
    if os.name != "nt":
        os.kill(pid, signal.SIGCONT if resume else signal.SIGSTOP)
        return
    import ctypes
    kernel32, ntdll = ctypes.windll.kernel32, ctypes.windll.ntdll
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    fn = ntdll.NtResumeProcess if resume else ntdll.NtSuspendProcess
    fn.argtypes = [ctypes.c_void_p]
    fn.restype = ctypes.c_long
    handle = kernel32.OpenProcess(0x0800, False, pid)  # PROCESS_SUSPEND_RESUME
    if not handle:
        raise OSError(f"OpenProcess({pid}) 失败: {ctypes.GetLastError()}")
    try:
        status = fn(handle)
        if status != 0:
            raise OSError(f"{'NtResumeProcess' if resume else 'NtSuspendProcess'} 失败: {status:#x}")
    finally:
        kernel32.CloseHandle(handle)


def suspend_process(pid: int) -> None:
    _suspend_or_resume(pid, resume=False)


def resume_process(pid: int) -> None:
    _suspend_or_resume(pid, resume=True)


def wait_devtools_port(profile_dir: str, timeout=90) -> int:
    """轮询等待 Chrome 写出 DevToolsActivePort（解析复用 browser_attach）。等待上限放宽到
    与 Service.start 同一量级：CI 上几个 worker 同时冷启动、runner 又慢时，Chrome 要几十秒
    才写得出这个文件——慢无妨，起不来才失败。"""
    from browser_agent import browser_attach as ba
    deadline = time.time() + timeout
    while time.time() < deadline:
        port = ba.read_devtools_port(profile_dir)
        if port is not None:
            return port
        time.sleep(0.3)
    raise RuntimeError("Chrome 未在超时内写出 DevToolsActivePort")


def spawn_chrome(prefix: str = "ba-e2e-chrome-") -> dict:
    """启动一台临时 profile 的真实 Chrome（自管端口）；返回
    {proc, dir, port}。调用方负责 proc 终结与目录清理（stop_chrome）。"""
    import subprocess
    import tempfile
    binary = find_chrome()
    if not binary:
        raise RuntimeError("本机无可用 Chromium 系浏览器")
    profile = tempfile.mkdtemp(prefix=prefix)
    proc = subprocess.Popen([
        binary, "--headless=new", "--remote-debugging-port=0",
        f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
        "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"proc": proc, "dir": profile, "port": wait_devtools_port(profile)}


def stop_chrome(chrome: dict) -> None:
    chrome["proc"].terminate()
    try:
        chrome["proc"].wait(timeout=10)
    except Exception:
        chrome["proc"].kill()
    shutil.rmtree(chrome["dir"], ignore_errors=True)


@contextmanager
def launched_service(port: int, url: str, prefix: str = "ba-e2e-svc-", env: dict = None):
    """函数级服务编排：临时 HOME + 起服务 + 收尾（关停/兜底 kill + 清目录）。

    env 里的变量在服务进程启动期间临时注入（如 BROWSER_AGENT_TAB_IDLE_SEC）。
    """
    saved_env = {k: os.environ.get(k) for k in (env or {})}
    try:
        for k, v in (env or {}).items():
            os.environ[k] = str(v)
        home = fresh_home(prefix)
        s = Service(port, home, extra_args=[f"--url={url}"])
        s.start()
        try:
            yield s
        finally:
            s.shutdown()
            cleanup_home(home)
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ── 生命周期类 E2E 的公共助手（lifecycle / cleanup / shutdown 三套共用）────
# 这三套都直接起服务进程，读它落在临时 HOME 里的日志与实例记录，用 HTTP 与清理工具收尾。

def wait_port_closed(port: int, timeout: float = 25.0) -> None:
    """等服务真正退出（关停响应先于排水返回，期间 /status 仍应答）。"""
    import httpx
    c = httpx.Client(timeout=2, proxy=None)
    try:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                c.get(f"http://127.0.0.1:{port}/status")
            except Exception:
                return
            time.sleep(0.3)
        raise AssertionError(f"端口 {port} 的服务未在 {timeout}s 内退出")
    finally:
        c.close()


def log_file(home: str, port: int) -> str:
    """用例自己的临时 HOME 下、该端口实例的日志文件（每个实例一份：server-<端口>.log）。"""
    return os.path.join(home, "logs", f"server-{port}.log")


def log_tail(home: str, port: int, lines: int = 40) -> str:
    """实例日志的末尾几行：用例失败时带出来（临时 HOME 随用例收尾就删了）。"""
    try:
        with open(log_file(home, port), encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except OSError:
        return "(没有日志文件)"


def record_file(home: str, port: int) -> str:
    """用例自己的临时 HOME 下的实例记录路径（records.path_for 解析的是 pytest 进程的
    BROWSER_AGENT_HOME——那里可能是用户的真实目录，绝不能拿它去读写）。"""
    from browser_agent import records      # 实例记录目录名与被测代码取同一处
    return os.path.join(home, records.DIR_NAME, f"{port}.json")


def wait_browser_active(s: Service, timeout: float = 90.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:   # managed 启动即拉浏览器
        if s.get("/status").get("browser_active"):
            return
        time.sleep(0.3)
    raise AssertionError("浏览器未在期限内就绪")


def wait_tree_recorded(home: str, port: int, timeout: float = 40.0) -> dict:
    """等服务把浏览器树记进实例记录 run/<端口>.json（拉起浏览器之后在工作线程里记）。"""
    path = record_file(home, port)
    deadline = time.time() + timeout
    tree = {}
    while time.time() < deadline:
        try:
            with open(path, encoding="utf-8") as f:
                tree = (json.load(f) or {}).get("tree") or {}
        except (OSError, ValueError):
            tree = {}
        if tree.get("driver_pid") and tree.get("profile_dir"):
            return tree
        time.sleep(0.2)
    raise AssertionError(f"pid 文件里没有浏览器树记录: {tree}")


def wait_tree_gone(tree: dict, timeout: float = 30.0) -> list:
    """等登记在案的进程树整棵消失，返回到期限时还在的成员（一棵都不在 → []；进程表读不到
    → None）。主进程退了之后，它的子进程（渲染进程、GPU、crashpad）还要一会儿才跟着退。"""
    from browser_agent import proc_tree
    deadline = time.monotonic() + timeout
    while True:
        left = proc_tree.tree_leftovers(tree)
        if left == [] or time.monotonic() >= deadline:
            return left
        time.sleep(0.3)


def kill_tree_quietly(s: Service, tree: dict) -> None:
    """用例中途失败时的兜底：只结束本用例起的进程——服务进程本身（独立进程组，整组带走），
    以及实例记录里记在案的那一棵。

    记在案的那一棵走被测代码自己的 reap_tree：按 pid + 启动时间 + profile 目录核对身份之后
    才动手，登记过的 pid 已经被别的进程复用了也不碰；冻结的 driver 也杀得掉（SIGKILL /
    taskkill /F 不需要它配合）。不自己拿 pid 去杀：Windows 上没有 SIGKILL，裸 pid 也认不出
    进程是不是当初那一个。"""
    import shutil
    import signal
    from browser_agent import proc_tree
    if s.proc is not None and s.proc.poll() is None:
        try:
            if os.name != "nt":
                os.killpg(s.proc.pid, signal.SIGKILL)
            else:
                s.proc.kill()
        except OSError:
            pass
    # 用例通过时残留早已回收：先用便宜的探测筛一遍，不必每次收尾都去列进程表
    pids = [(tree or {}).get(key) for key in ("driver_pid", "browser_pid")]
    if tree and any(pid and pid_alive(pid) for pid in pids):
        proc_tree.reap_tree(tree)
    if os.path.isdir(s.home):
        shutil.rmtree(s.home, ignore_errors=True)


def shutdown_by_http(port: int) -> None:
    import httpx
    from browser_agent import utils as ba_utils
    c = httpx.Client(timeout=15, proxy=None)
    try:
        st = c.get(f"http://127.0.0.1:{port}/status").json()
        c.post(f"http://127.0.0.1:{port}/shutdown", json={"instance_id": st["instance_id"]})
        wait_port_closed(port, timeout=ba_utils.SERVICE_EXIT_STUCK_SEC + 10)
    except Exception:
        pass
    finally:
        c.close()
