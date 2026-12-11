"""结构守卫 — 文件不超过 800 行、函数不超过 50 行；源码指纹盖住服务进程的每个模块。

源码（browser_agent/）没有豁免。测试文件（tests/）同样受文件行数约束；测试函数里只有
「一条真实链路的分步走查」这类必须连着读的 E2E 场景可以豁免，每一项豁免连同理由写在
LONG_TEST_SCENARIOS 里——用例拆短、改名或删掉之后豁免要跟着撤（最后一支用例盯着）。
运行：pytest tests/test_structure.py -q
"""
import ast
import inspect
import re
from pathlib import Path

from browser_agent import instance  # noqa: E402  核心源码指纹

ROOT = Path(__file__).resolve().parent.parent
MAX_FILE_LINES = 800
MAX_FUNC_LINES = 50

# 不进源码指纹的模块：instance 自己算指纹；cleanup 是独立的命令行工具，不在服务进程里跑
OUTSIDE_SOURCE_FINGERPRINT = {"__init__", "instance", "cleanup"}

LONG_TEST_SCENARIOS = {
    "test_cli_attach_success_full_chain":
        "attach 授权链路的分步走查：一台浏览器、一个服务、按先后顺序的六步（发现 → 等授权 → "
        "连接不开页 → 目标地址开一页 → 收养已打开的页 → 关停），状态在步骤之间传递，拆开读不出链路",
    "test_cli_full_lifecycle":
        "CLI 从启动到关停的完整生命周期走查：同一台服务、同一份配置，后面的步骤依赖前面的结果",
}


def _long_functions(path: Path) -> list:
    """这个文件里超过上限的函数 / 方法：[(名字, 行数)]。行数含文档字符串与注释。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return [(n.name, n.end_lineno - n.lineno + 1) for n in nodes
            if n.end_lineno - n.lineno + 1 > MAX_FUNC_LINES]


def _oversized(package: str, exempt: dict = None) -> list:
    problems = []
    for path in sorted((ROOT / package).glob("*.py")):
        lines = path.read_text(encoding="utf-8").count("\n") + 1
        if lines > MAX_FILE_LINES:
            problems.append(f"{path.name}: {lines} 行（上限 {MAX_FILE_LINES}）")
        for name, length in _long_functions(path):
            if name not in (exempt or {}):
                problems.append(f"{path.name}: {name} {length} 行（上限 {MAX_FUNC_LINES}）")
    return problems


def test_source_files_and_functions_stay_small():
    """源码没有豁免：超了就拆。"""
    assert _oversized("browser_agent") == []


def test_files_stay_small_except_the_documented_scenarios():
    assert _oversized("tests", LONG_TEST_SCENARIOS) == []


def test_every_exemption_matches_a_scenario_that_is_still_long():
    """豁免只留给确实还需要它的用例：拆短、改名或删掉之后，这一支会红，提醒把豁免撤掉。"""
    still_long = {name for path in (ROOT / "tests").glob("*.py") for name, _ in _long_functions(path)}
    assert sorted(LONG_TEST_SCENARIOS) == sorted(still_long)


def test_source_fingerprint_lists_every_module_of_the_running_service():
    """核心源码指纹（instance.running_revision）盖住服务进程会加载的每一个模块：新增模块
    忘了登记、或改清单时手滑删掉一个，运行中的旧服务与新代码不一致时 /status 的 revision
    就认不出来。"""
    listed = {name[:-3] for name in re.findall(r'"([a-z_]+\.py)"', inspect.getsource(instance.running_revision))}
    on_disk = {path.stem for path in (ROOT / "browser_agent").glob("*.py")}
    assert on_disk - listed == OUTSIDE_SOURCE_FINGERPRINT
    assert listed <= on_disk                      # 清单里没有已经不存在的模块
