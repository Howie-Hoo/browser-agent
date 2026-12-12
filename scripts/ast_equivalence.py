#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AST 等价比对 — 证明一次重构是「纯搬家」：两份源码树里每个函数 / 方法 / 模块级常量的
AST 逐个比对（忽略文档字符串、注释、行列号）。

用法（把基准版本导出到临时目录，再与工作区比）：

    D=$(mktemp -d) && git archive main browser_agent | tar -x -C "$D"
    python scripts/ast_equivalence.py "$D" .              # 源码
    python scripts/ast_equivalence.py "$D" . tests        # 测试
    rm -rf "$D"

全限定名 = 模块.类.方法 / 模块.函数 / 模块.类 / 模块.常量。按末级名字配对后分五类：

    原样  同一个全限定名，AST 相同
    搬家  末级名字相同、AST 相同，只是所在的模块或类变了
    改动  末级名字在两边都有，但 AST 不同（拆了函数体、改了实现）——需要人工逐个读
    缺失  基准里有、对照里找不到末级名字相同的（改名 / 并入别的函数 / 删了）
    新增  对照里新出现的名字（抽出来的辅助函数、常量，或新功能）

退出码：0 = 只有「原样」与「搬家」（纯搬家）；1 = 有「改动」「缺失」「新增」要解释。
类是整体比对的：类里面任何一个方法的函数体变了，这个类也会出现在「改动」里。
只读：不写任何文件。
"""
from __future__ import annotations

import ast
import pathlib
import sys
from collections import defaultdict


def _strip_docstring(node) -> None:
    """去掉节点开头的文档字符串（就地修改）。"""
    body = list(node.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        node.body = body[1:] or [ast.Pass()]


def _strip_docstrings(node) -> None:
    """去掉一个函数 / 类自己的文档字符串；类里面每个方法的也去掉——文档字符串不在
    「改动」的口径里，只动了措辞的函数不算改动。"""
    _strip_docstring(node)
    for sub in getattr(node, "body", []):
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _strip_docstring(sub)


def _qualified(name: str, node, out: dict) -> None:
    """登记一个函数 / 方法 / 类的 AST；类里面的方法各登记一项。"""
    out[name] = ast.dump(node)
    for sub in getattr(node, "body", []):
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[f"{name}.{sub.name}"] = ast.dump(sub)


def _collect(tree: ast.Module, prefix: str, out: dict) -> None:
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _strip_docstrings(node)
            _qualified(f"{prefix}{node.name}", node, out)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    out[f"{prefix}{target.id}"] = ast.dump(node.value) if node.value is not None else ""


def load(root: str, package: str) -> dict:
    """一个目录下某个包里全部模块的 {全限定名: AST}。"""
    out: dict = {}
    for path in sorted((pathlib.Path(root) / package).glob("*.py")):
        _collect(ast.parse(path.read_text(encoding="utf-8")), f"{path.stem}.", out)
    return out


def _leaf(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _classify(base: dict, other: dict) -> tuple:
    """把基准里的每个名字归到 原样 / 搬家 / 改动 / 缺失。"""
    same, moved, changed, missing = [], [], [], []
    by_leaf = defaultdict(list)
    for name, dump in other.items():
        by_leaf[_leaf(name)].append((name, dump))
    for name, dump in base.items():
        if other.get(name) == dump:
            same.append(name)
            continue
        same_leaf = by_leaf.get(_leaf(name), [])      # 对照里末级名字相同的全部条目（含同名的那一个）
        twin = next((n for n, d in same_leaf if n != name and d == dump), None)
        if twin:
            moved.append((name, twin))
        elif same_leaf:
            changed.append((name, [n for n, _ in same_leaf]))
        else:
            missing.append(name)
    return same, moved, changed, missing


def _added(base: dict, other: dict, moved: list) -> list:
    """对照里新出现的名字：不算搬过去的，也不算基准里有同末级名字的。"""
    paired = {n for n, _ in moved} | {twin for _, twin in moved}
    base_leaves = {_leaf(b) for b in base}
    return sorted(n for n in other if n not in base and n not in paired and _leaf(n) not in base_leaves)


def _print_report(same, moved, changed, missing, added) -> None:
    print(f"原样: {len(same)}   搬家: {len(moved)}   改动: {len(changed)}   "
          f"缺失: {len(missing)}   新增: {len(added)}")
    if moved:
        print("\n搬家（AST 相同）:")
        for name, twin in sorted(moved):
            print(f"  {name}  →  {twin}")
    for title, rows in (("改动（同名但 AST 不同）", changed), ("缺失", missing), ("新增", added)):
        if rows:
            print(f"\n{title}:")
            for row in rows:
                print(f"  {row}")


def main(argv: list) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    base_root, other_root = argv[1], argv[2]
    package = argv[3] if len(argv) > 3 else "browser_agent"
    base, other = load(base_root, package), load(other_root, package)
    same, moved, changed, missing = _classify(base, other)
    added = _added(base, other, moved)
    _print_report(same, moved, changed, missing, added)
    return 1 if (changed or missing or added) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
