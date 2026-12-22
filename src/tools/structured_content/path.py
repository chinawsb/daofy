"""
JSONPath 查询引擎 — 在 StructuredNode 树上执行简化的 JSONPath 表达式。

支持的语法子集:
  $               根节点
  .key            按键名访问子节点
  ["key"]         方括号键名
  [N]             数组索引
  [*]             通配（所有子节点或数组元素）
  ..key           递归下降查找
  [?(expr)]       过滤表达式（简化: @.key op val）

不支持（后续按需）:
  切片 [start:end:step]
  多键 ["a","b"]
  脚本表达式
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .schema import StructuredNode


# ── Tokenise ─────────────────────────────────────────────────────────

_TOKEN_RE = re.compile(
    r"""
    \$                                           # root
    |\.\.(?P<descendant>[a-zA-Z_][\w]*)         # ..key (recursive descent)
    |\.(?P<dotkey>[a-zA-Z_][\w]*)               # .key (direct child)
    |\[\s*(?P<bracket>\*|[0-9]+)\s*\]            # [*] or [N]
    |\[\s*\?\s*\((?P<filter>[^)]*)\)\s*\]        # [?(expr)]
    |\["(?P<qkey>[^"]+)"\]                       # ["key"]
    """,
    re.VERBOSE,
)


def _tokenise(expression: str) -> list[tuple[str, str]]:
    """解析 JSONPath 表达式为 tokens 列表: (type, value)。"""
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(expression):
        # 跳过空白
        if expression[pos] in " \t\r\n":
            pos += 1
            continue

        m = _TOKEN_RE.match(expression, pos)
        if m is None:
            raise ValueError(f"无法解析 JSONPath 位置 {pos}: {expression[pos:]!r}")

        if m.group() == "$":
            tokens.append(("root", "$"))
        elif m.lastgroup == "descendant":
            tokens.append(("descendant", m.group("descendant")))
        elif m.lastgroup == "dotkey":
            tokens.append(("key", m.group("dotkey")))
        elif m.lastgroup == "qkey":
            tokens.append(("key", m.group("qkey")))
        elif m.lastgroup == "bracket":
            val = m.group("bracket")
            if val == "*":
                tokens.append(("wildcard", "*"))
            else:
                tokens.append(("index", int(val)))
        elif m.lastgroup == "filter":
            tokens.append(("filter", m.group("filter")))

        pos = m.end()
    return tokens


# ── Evaluator ────────────────────────────────────────────────────────


def _apply_filter(node: StructuredNode, expr: str) -> bool:
    """简化过滤表达式求值: @.key op val。"""
    # expr 形如 "@.name == 'Button1'" 或 "@.Left > 100"
    m = re.match(
        r"""@\.(?P<key>[a-zA-Z_][\w]*)
        \s*(?P<op>==|!=|>=|<=|>|<|=~)\s*
        ['"]?(?P<val>[^'"]+)['"]?
        """,
        expr.strip(),
    )
    if not m:
        return True  # 无法解析的过滤默认通过
    key, op, val_str = m.group("key"), m.group("op"), m.group("val")
    actual = node.child_by_key(key)
    if actual is None:
        return False
    actual_val = actual.value if actual.value is not None else (
        actual.to_json_compatible() if actual.kind in ("object", "array") else ""
    )
    # 类型转换
    try:
        if actual_val is not None and val_str.isdigit():
            actual_val = int(actual_val)
            val_str = int(val_str)
    except (ValueError, TypeError):
        pass

    if op == "==":
        return actual_val == val_str
    if op == "!=":
        return actual_val != val_str
    if op == ">":
        return isinstance(actual_val, (int, float)) and actual_val > val_str
    if op == "<":
        return isinstance(actual_val, (int, float)) and actual_val < val_str
    if op == ">=":
        return isinstance(actual_val, (int, float)) and actual_val >= val_str
    if op == "<=":
        return isinstance(actual_val, (int, float)) and actual_val <= val_str
    return True


def _query_single(node: StructuredNode, token: tuple[str, str]) -> list[StructuredNode]:
    """在单个节点上应用一个 token，返回匹配的子节点列表。"""
    typ, val = token

    if typ == "root":
        return [node]

    if typ == "key":
        if val == node.key:  # 用于递归后匹配 key
            return [node]
        c = node.child_by_key(val)
        return [c] if c else []

    if typ == "index":
        if node.kind == "array" and isinstance(val, int) and val < len(node.children):
            return [node.children[val]]
        return []

    if typ == "wildcard":
        return list(node.children)

    if typ == "descendant":
        return node.find_all(val)

    if typ == "filter":
        return [c for c in node.children if _apply_filter(c, val)]

    return []


def query(node: StructuredNode, expression: str) -> list[StructuredNode]:
    """在 StructuredNode 树上执行 JSONPath 查询。

    Args:
        node: 根节点。
        expression: JSONPath 表达式，如 ``$.components[0].name``。

    Returns:
        匹配的节点列表。
    """
    tokens = _tokenise(expression)
    if not tokens:
        return []

    candidates = [node]
    for token in tokens:
        next_candidates: list[StructuredNode] = []
        for c in candidates:
            next_candidates.extend(_query_single(c, token))
        candidates = next_candidates
        if not candidates:
            break
    return candidates


def query_first(node: StructuredNode, expression: str) -> Optional[StructuredNode]:
    """查询第一个匹配的节点。"""
    results = query(node, expression)
    return results[0] if results else None


def set_value(node: StructuredNode, expression: str, value: Any) -> int:
    """按 JSONPath 表达式设置节点值（匹配到多个节点时全部赋值）。

    Args:
        node: 根节点。
        expression: JSONPath 表达式。
        value: 新值（标量 / dict / list；dict/list 会替换为子树）。

    Returns:
        修改的节点数。
    """
    targets = query(node, expression)
    for t in targets:
        _assign_value(t, value)
    return len(targets)


def _assign_value(node: StructuredNode, value: Any) -> None:
    """把 value 赋给节点，dict/list 递归重建子树，标量同步 kind。"""
    if isinstance(value, (dict, list)):
        fresh = StructuredNode.from_json_compatible(value, key=node.key)
        node.kind = fresh.kind
        node.value = fresh.value
        node.children = fresh.children
        return
    node.value = value
    if isinstance(value, bool):
        node.kind = "boolean"
    elif isinstance(value, (int, float)):
        node.kind = "number"
    elif value is None:
        node.kind = "null"
    else:
        node.kind = "string"


# ── 路径展示 / 自动创建 ─────────────────────────────────────────────

_KEY_RE = re.compile(r"^[A-Za-z_]\w*$")


def _join_key(path: str, key: str) -> str:
    """拼接子节点路径；非标识符 key 用 ["..."] 形式避免点号歧义。"""
    if _KEY_RE.match(key):
        return f"{path}.{key}"
    return f'{path}["{key}"]'


def find_paths(root: StructuredNode, targets: list[StructuredNode]) -> list[str]:
    """返回匹配节点对应的 JSONPath 字符串（按树遍历顺序）。"""
    ids = {id(t) for t in targets}
    result: list[str] = []

    def walk(node: StructuredNode, path: str) -> None:
        if id(node) in ids:
            result.append(path)
        if node.kind == "array":
            for i, child in enumerate(node.children):
                walk(child, f"{path}[{i}]")
        else:
            for child in node.children:
                walk(child, _join_key(path, child.key))

    walk(root, f"$.{root.key}" if root.key else "$")
    return result


def create_path(
    root: StructuredNode,
    expression: str,
    value: Any,
) -> tuple[StructuredNode, int]:
    """按 JSONPath 创建缺失节点并赋值（仅支持明确的 key / 数组索引）。

    Args:
        root: 根节点。
        expression: JSONPath 表达式。
        value: 新值。

    Returns:
        (最终节点, 新建节点数)。

    Raises:
        ValueError: 路径含通配符/递归/过滤，或数组索引越界。
    """
    tokens = [t for t in _tokenise(expression) if t[0] != "root"]
    if not tokens:
        raise ValueError("不能通过 create 覆盖根节点，请改用 action='add' 或提供子路径")

    node = root
    created = 0
    for i, (typ, val) in enumerate(tokens):
        last = i == len(tokens) - 1

        if typ in ("descendant", "wildcard", "filter"):
            raise ValueError(
                f"create=True 不支持路径段 {typ}（{expression}），"
                "请使用明确的 key 或数组索引"
            )

        if typ == "key":
            child = node.child_by_key(val)
            if child is None and not created and val == node.key:
                # XML 根标签：$.root 指向根节点自身（与 query 行为一致）
                child = node
            if child is None:
                if node.kind != "object":
                    raise ValueError(
                        f"路径段 '{val}' 的父节点不是 object（kind={node.kind}），无法创建"
                    )
                if last:
                    node = add_child(node, val, value)
                    return node, created + 1
                child = StructuredNode(key=val, kind="object")
                node.children.append(child)
                created += 1
            elif last:
                _assign_value(child, value)
            node = child
            continue

        # typ == "index"
        if node.kind != "array":
            raise ValueError(
                f"索引 [{val}] 的父节点不是 array（kind={node.kind}），无法创建"
            )
        if val < len(node.children):
            child = node.children[val]
            if last:
                _assign_value(child, value)
            node = child
            continue
        if val > len(node.children):
            raise ValueError(
                f"数组索引 [{val}] 越界，当前长度 {len(node.children)}，"
                f"只能追加到 [{len(node.children)}]"
            )
        if last:
            node = add_child(node, str(val), value)
            return node, created + 1
        child = StructuredNode(key=str(val), kind="object")
        node.children.append(child)
        created += 1
        node = child

    return node, created


def add_child(parent: StructuredNode, key: str, value: Any) -> StructuredNode:
    """在父节点下新增子节点并赋值（同名节点已存在时由调用方负责校验）。

    Args:
        parent: 父节点（object / array）。
        key: 新节点键名；array 父节点下作为元素 key（JSON 可留空）。
        value: 新值，支持标量 / dict / list（dict/list 会递归生成子树）。

    Returns:
        新增的节点。
    """
    child = StructuredNode.from_json_compatible(value, key=key)
    parent.children.append(child)
    return child


def set_value_by_path_keys(root: StructuredNode, keys: list[str], value: Any) -> bool:
    """按 key 链设置值（用于 set action 的 path="a.b.c" 风格）。"""
    node = root
    for k in keys[:-1]:
        child = node.child_by_key(k)
        if child is None:
            child = StructuredNode(key=k, kind="object")
            node.children.append(child)
        node = child
    last_key = keys[-1]
    existing = node.child_by_key(last_key)
    if existing:
        existing.value = value
        existing.kind = type(value).__name__ if isinstance(value, (str, int, float, bool)) else "string"
    else:
        node.children.append(StructuredNode(
            key=last_key,
            kind=type(value).__name__ if isinstance(value, (str, int, float, bool)) else "string",
            value=value,
        ))
    return True
