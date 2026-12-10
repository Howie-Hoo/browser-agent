"""共享测试设施：用户数据目录隔离 + 真实服务流量封锁。

所有需要触碰 ~/.browser-agent 语义的用例统一从这里拿隔离 HOME，
绝不在测试里读写真实用户数据。"""
import urllib.parse
import urllib.request

import httpx
import pytest

# 用户真实服务的默认端口。机器上常驻着用户正在用的服务（多半是 attach 模式、
# 连着日常浏览器）——任何测试都不得与它通信。
REAL_SERVICE_PORT = 7788


def _touches_real_service(url) -> bool:
    url = getattr(url, "full_url", None) or getattr(url, "url", None) or str(url)
    try:
        return urllib.parse.urlsplit(str(url)).port == REAL_SERVICE_PORT
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """隔离的 BROWSER_AGENT_HOME 根目录（返回路径；环境变量已指向它）。

    autouse：client 的配置解析、附着偏好读取、清理工具的 pid 文件都走这个目录。
    哪怕用例自以为不碰用户数据，隔离也在——漏隔离的代价是读到真实附着偏好后
    走错分支，甚至去关停用户正在用的服务。
    """
    home = tmp_path / "home"
    monkeypatch.setenv("BROWSER_AGENT_HOME", str(home))
    return home


@pytest.fixture(autouse=True)
def never_touch_real_service(monkeypatch):
    """测试纪律的代码保障：进程内任何发往真实服务端口的请求直接报错。

    替身没盖住某条网络路径时，请求会真的打到用户的服务上（client 的就绪等待
    曾因此踩到）。不靠每个用例自觉：httpx 与 urllib 两个出口都在这里拦。
    E2E 用的是 18xxx 测试端口，不受影响。
    """
    real_send = httpx.Client.send
    real_open = urllib.request.OpenerDirector.open

    def _refuse(what):
        raise AssertionError(
            f"测试试图访问真实服务端口 {REAL_SERVICE_PORT}（{what}）——用户可能正在用；"
            "请打桩网络调用，或改用测试端口")

    def guarded_send(self, request, *args, **kwargs):
        if _touches_real_service(request.url):
            _refuse(f"{request.method} {request.url}")
        return real_send(self, request, *args, **kwargs)

    def guarded_open(self, fullurl, *args, **kwargs):
        if _touches_real_service(fullurl):
            _refuse(str(getattr(fullurl, "full_url", fullurl)))
        return real_open(self, fullurl, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", guarded_send)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", guarded_open)
    yield
