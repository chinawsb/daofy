"""
structured_content — 结构化文档统一读写/搜索/修改工具。

支持的格式:
  - DFM / LFM / FMX (Delphi / Lazarus 表单)
  - XML
  - JSON
  - MessagePack
  - ProtoBuf (需预先编译 .proto)

核心操作:
  read        读取结构化文件 → JSON / Schema
  get_schema  生成 JSON Schema
  set         按路径修改已存在节点的值
  add         在父节点下新增子节点并赋值
  search      按 JSONPath 搜索节点
"""

from __future__ import annotations

import os
import json as _json
from typing import Any, Optional

from .schema import StructuredNode
from .parser import (
    read_file,
    write_file,
    detect_format,
    SUPPORTED_FORMATS,
)
from .path import (
    query,
    set_value,
    query_first,
    add_child,
    create_path,
    find_paths,
)
from .schema_gen import generate_schema

__all__ = ["handle_structured_content", "SUPPORTED_FORMATS"]

# DFM/LFM/FMX 的 StructuredNode 序列化仅覆盖简单属性，嵌套属性/集合/事件格式会丢失，
# 因此写操作统一引导到 manage_component（使用正式的 dfm_parser.serialize_component）。
_DFM_FORMATS = {"dfm", "lfm", "fmx"}


def _as_bool(value: Any) -> bool:
    """宽松解析布尔参数（兼容 "true"/"1"/"yes" 字符串）。"""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "y")
    return bool(value)


def _dfm_write_blocked(fmt: str) -> dict[str, Any]:
    """返回 DFM/LFM/FMX 写操作被拒绝的统一结果。"""
    return {
        "status": "failed",
        "error": (
            f"structured_content 不支持写入 {fmt.upper()} 文件（会丢失嵌套属性/集合/事件格式）。"
            "请改用 manage_component: action='add' 添加组件, "
            "action='modify' 修改属性, action='remove' 删除组件"
        ),
        "data": {"format": fmt, "file_modified": False},
    }


def _write_back(
    node: StructuredNode,
    file_path: str,
    fmt: str,
    payload: dict[str, Any],
    modified_count: int,
) -> dict[str, Any]:
    """序列化并写回文件，统一成功/失败返回结构。"""
    try:
        write_file(node, file_path, fmt)
    except (OSError, ValueError) as e:
        return {
            "status": "failed",
            "error": f"写入失败: {e}",
            "data": {
                **payload,
                "format": fmt,
                "modified_count": modified_count,
                "file_modified": False,
            },
        }
    return {
        "status": "success",
        "data": {
            **payload,
            "format": fmt,
            "file_modified": True,
        },
    }


async def handle_structured_content(arguments: dict) -> dict[str, Any]:
    """``structured_content`` — 结构化文档统一读写/查询/新增/修改。

    Action:
        read         读取文件，返回 JSON / Schema
        get_schema   生成 JSON Schema
        set          按路径修改已存在节点的值
        add          在父节点下新增子节点并赋值
        search       按 JSONPath 搜索

    Args:
        action: 操作类型。
        file_path: 文件路径。
        path: JSONPath 路径（默认 ``$`` 即根）。set=目标节点，add=父节点。
        value: set/add 的新值（dict/list 会递归生成子树）。
        key: add 时新子节点的键名（object 父节点必填）。
        create: set 时路径无匹配则自动创建缺失节点并赋值（默认 False）。
        all: set 时路径匹配多个节点则全部替换（默认 False = 匹配多个直接报错）。
        format: 强制格式（dfm/lfm/fmx/xml/json/msgpack/protobuf）。
                默认从文件扩展名检测。
        output: read action 的输出格式（"json" | "schema" | "both"）。
        proto_file: ProtoBuf 模式时传入 .proto 文件路径。
        message_name: ProtoBuf 模式时传入消息名。
    """
    action = arguments.get("action", "read")
    file_path = arguments.get("file_path", "")
    path_expr = arguments.get("path", "$")
    value = arguments.get("value")
    fmt_hint = arguments.get("format")
    output = arguments.get("output", "json")

    if not file_path and action in ("read", "set", "add", "search"):
        return {"error": "file_path is required"}

    # ── 格式检测 ──
    try:
        fmt = detect_format(file_path, hint=fmt_hint) if file_path else fmt_hint
    except Exception as e:
        return {"status": "failed", "error": f"格式检测失败: {e}"}

    # ── read ────────────────────────────────────────────────────
    if action == "read":
        proto_file = arguments.get("proto_file")
        message_name = arguments.get("message_name")

        if fmt == "protobuf":
            if not proto_file or not message_name:
                return {"error": "ProtoBuf 读取需要 proto_file 和 message_name 参数"}
            from .protobuf_adapter import compile_and_parse
            with open(file_path, "rb") as f:
                raw = f.read()
            node = compile_and_parse(proto_file, message_name, raw)
        else:
            try:
                node, fmt = read_file(file_path, fmt)
            except FileNotFoundError:
                return {"status": "failed", "error": f"文件不存在: {file_path}"}
            except ValueError as e:
                return {"status": "failed", "error": str(e)}

        # 按路径截取
        if path_expr and path_expr != "$":
            matched = query(node, path_expr)
            if not matched:
                return {
                    "format": fmt,
                    "path": path_expr,
                    "match_count": 0,
                    "error": f"路径 '{path_expr}' 无匹配",
                }
            result_nodes = matched
        else:
            result_nodes = [node]

        # 产出
        result: dict[str, Any] = {
            "format": fmt,
            "path": path_expr,
            "match_count": len(result_nodes),
        }

        if output in ("schema", "both"):
            result["schema"] = generate_schema(node, title=os.path.basename(file_path))

        if output in ("json", "both"):
            if len(result_nodes) == 1:
                result["value"] = result_nodes[0].to_json_compatible()
            else:
                result["value"] = [n.to_json_compatible() for n in result_nodes]

        return {"status": "success", "data": result}

    # ── get_schema ──────────────────────────────────────────────
    if action == "get_schema":
        try:
            node, fmt = read_file(file_path, fmt)
        except FileNotFoundError:
            return {"status": "failed", "error": f"文件不存在: {file_path}"}
        except ValueError as e:
            return {"status": "failed", "error": str(e)}
        schema = generate_schema(node, title=os.path.basename(file_path))
        return {
            "status": "success",
            "data": {
                "format": fmt,
                "schema": schema,
            }
        }

    # ── set ─────────────────────────────────────────────────────
    if action == "set":
        if value is None:
            return {"error": "set action requires 'value' parameter"}
        create = _as_bool(arguments.get("create", False))
        update_all = _as_bool(arguments.get("all", False))
        try:
            node, fmt = read_file(file_path, fmt)
        except FileNotFoundError:
            return {"status": "failed", "error": f"文件不存在: {file_path}"}
        except ValueError as e:
            return {"status": "failed", "error": str(e)}
        if fmt in _DFM_FORMATS:
            return _dfm_write_blocked(fmt)

        targets = query(node, path_expr)
        if len(targets) > 1 and not update_all:
            # 默认拒绝批量替换：AI 场景下通配符/递归路径可能误伤大量节点
            matched = find_paths(node, targets)
            preview = matched[:10]
            return {
                "status": "failed",
                "error": (
                    f"路径 '{path_expr}' 匹配到 {len(targets)} 个节点，已拒绝批量替换。"
                    "请使用更精确的路径，或传 all=True 显式全部替换"
                ),
                "data": {
                    "format": fmt,
                    "path": path_expr,
                    "match_count": len(targets),
                    "matches": preview,
                    "matches_truncated": len(matched) > len(preview),
                    "modified_count": 0,
                    "file_modified": False,
                },
            }

        created = 0
        if targets:
            count = set_value(node, path_expr, value)
        elif create:
            try:
                _, created = create_path(node, path_expr, value)
            except ValueError as e:
                return {
                    "status": "failed",
                    "error": f"自动创建失败: {e}",
                    "data": {
                        "format": fmt,
                        "path": path_expr,
                        "modified_count": 0,
                        "file_modified": False,
                    },
                }
            count = 1
        else:
            # 路径无匹配时绝不落盘：序列化会重排/丢失原文件内容
            # （JSON 重排缩进、XML 丢注释），因此不能用「成功但改 0 个节点」掩盖失败。
            return {
                "status": "failed",
                "error": (
                    f"路径 '{path_expr}' 无匹配节点，文件未修改: {file_path}。"
                    "如需自动创建缺失节点，请传 create=True"
                ),
                "data": {
                    "format": fmt,
                    "path": path_expr,
                    "modified_count": 0,
                    "file_modified": False,
                },
            }

        return _write_back(
            node, file_path, fmt,
            {
                "path": path_expr,
                "modified_count": count,
                "created_count": created,
                "message": (
                    f"已创建 {created} 个节点并赋值" if created
                    else f"已修改 {count} 个节点"
                ),
            },
            modified_count=count,
        )

    # ── add ─────────────────────────────────────────────────────
    if action == "add":
        key = arguments.get("key", "")
        try:
            node, fmt = read_file(file_path, fmt)
        except FileNotFoundError:
            return {"status": "failed", "error": f"文件不存在: {file_path}"}
        except ValueError as e:
            return {"status": "failed", "error": str(e)}
        if fmt in _DFM_FORMATS:
            return _dfm_write_blocked(fmt)

        targets = query(node, path_expr)
        if not targets:
            return {
                "status": "failed",
                "error": f"父节点路径 '{path_expr}' 无匹配，未新增节点: {file_path}",
                "data": {"format": fmt, "path": path_expr, "file_modified": False},
            }
        if len(targets) > 1:
            return {
                "status": "failed",
                "error": (
                    f"父节点路径 '{path_expr}' 匹配到 {len(targets)} 个节点，"
                    "请使用更精确的路径（数组索引或完整 key）"
                ),
                "data": {"format": fmt, "path": path_expr, "file_modified": False},
            }
        parent = targets[0]
        if parent.kind not in ("object", "array"):
            return {
                "status": "failed",
                "error": f"父节点 '{path_expr}' 是叶子节点（kind={parent.kind}），不能添加子节点",
                "data": {"format": fmt, "path": path_expr, "file_modified": False},
            }

        if parent.kind == "object":
            if not key:
                return {
                    "status": "failed",
                    "error": "父节点是 object，必须提供 key（新子节点键名）",
                    "data": {"format": fmt, "path": path_expr, "file_modified": False},
                }
            if parent.child_by_key(key) is not None:
                return {
                    "status": "failed",
                    "error": f"子节点 '{key}' 已存在，如需改值请用 action='set'",
                    "data": {"format": fmt, "path": path_expr, "file_modified": False},
                }
        elif fmt == "xml":
            # XML 适配器按 tag 分组，数组元素必须与父节点同 tag
            key = parent.key
        else:
            key = key or str(len(parent.children))

        new_node = add_child(parent, key, value)
        return _write_back(
            node, file_path, fmt,
            {
                "path": path_expr,
                "key": new_node.key,
                "kind": new_node.kind,
                "modified_count": 1,
                "message": f"已在 '{path_expr}' 下新增节点 '{new_node.key}'",
            },
            modified_count=1,
        )

    # ── search ──────────────────────────────────────────────────
    if action == "search":
        try:
            node, fmt = read_file(file_path, fmt)
        except FileNotFoundError:
            return {"status": "failed", "error": f"文件不存在: {file_path}"}
        except ValueError as e:
            return {"status": "failed", "error": str(e)}
        matched = query(node, path_expr)
        return {
            "status": "success",
            "data": {
                "format": fmt,
                "path": path_expr,
                "match_count": len(matched),
                "matches": [n.to_json_compatible() for n in matched],
            }
        }

    return {"error": f"未知 action: {action}, 支持: read, get_schema, set, add, search"}
