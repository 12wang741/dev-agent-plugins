"""用 tree-sitter 从单个文件提取符号（函数 / 类 / 方法）、导入和调用点。

支持 Python（.py）、JavaScript（.js .jsx .mjs .cjs）、TypeScript（.ts .mts .cts）、TSX（.tsx）。
调用点只记录被调用的名字（``foo()``、``obj.foo()`` 都记 ``foo``），不做类型解析。
"""

from __future__ import annotations

from functools import cache
from typing import Any

import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

EXTENSIONS = {
    ".py": "python",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".tsx": "tsx",
}

# 只改提取逻辑时把版本号加一，旧缓存会整体失效。
EXTRACTOR_VERSION = 1


@cache
def _parser(lang: str) -> Parser:
    capsule = {
        "python": tree_sitter_python.language,
        "javascript": tree_sitter_javascript.language,
        "typescript": tree_sitter_typescript.language_typescript,
        "tsx": tree_sitter_typescript.language_tsx,
    }[lang]()
    return Parser(Language(capsule))


def language_for(path: str) -> str | None:
    dot = path.rfind(".")
    return EXTENSIONS.get(path[dot:].lower()) if dot >= 0 else None


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text is not None else ""


def _signature(node: Node) -> str:
    first = _text(node).split("\n", 1)[0].strip()
    return first[:160]


def extract(source: bytes, lang: str) -> dict[str, Any]:
    """返回 ``{"symbols": [...], "imports": [...], "calls": [...], "errors": int}``，行号从 1 开始。"""
    tree = _parser(lang).parse(source)
    out: dict[str, Any] = {"symbols": [], "imports": [], "calls": [], "errors": 0}
    if lang == "python":
        _walk_python(tree.root_node, [], out)
    else:
        _walk_js(tree.root_node, [], out)
    out["errors"] = _count_errors(tree.root_node)
    return out


def _count_errors(root: Node) -> int:
    if not root.has_error:
        return 0
    count, stack = 0, [root]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            count += 1
        stack.extend(child for child in node.children if child.has_error or child.is_missing)
    return count


def _symbol(out: dict[str, Any], node: Node, name: str, kind: str, scope: list[tuple[str, str]]) -> list[tuple[str, str]]:
    qual = ".".join([s[0] for s in scope] + [name])
    out["symbols"].append({"name": name, "qualname": qual, "kind": kind, "line": node.start_point[0] + 1,
                           "end_line": node.end_point[0] + 1, "signature": _signature(node),
                           "top_level": not scope})
    return [*scope, (name, kind)]


def _enclosing(scope: list[tuple[str, str]]) -> str:
    return ".".join(s[0] for s in scope) or "<module>"


def _call(out: dict[str, Any], node: Node, func: Node | None, scope: list[tuple[str, str]], name_field: str) -> None:
    if func is None:
        return
    target = func
    if func.type in {"attribute", "member_expression"}:
        target = func.child_by_field_name(name_field)
    if target is None or target.type not in {"identifier", "property_identifier", "private_property_identifier"}:
        return
    out["calls"].append({"name": _text(target).lstrip("#"), "callee": _text(func)[:80], "line": node.start_point[0] + 1,
                         "in": _enclosing(scope)})


def _walk_python(node: Node, scope: list[tuple[str, str]], out: dict[str, Any]) -> None:
    for child in node.children:
        kind = child.type
        inner = scope
        if kind == "function_definition":
            name = _text(child.child_by_field_name("name"))
            in_class = bool(scope) and scope[-1][1] == "class"
            inner = _symbol(out, child, name, "method" if in_class else "function", scope)
        elif kind == "class_definition":
            inner = _symbol(out, child, _text(child.child_by_field_name("name")), "class", scope)
        elif kind == "import_statement":
            for item in child.named_children:
                module = item.child_by_field_name("name") if item.type == "aliased_import" else item
                out["imports"].append({"module": _text(module), "names": [], "level": 0, "line": child.start_point[0] + 1})
        elif kind == "import_from_statement":
            module_node = child.child_by_field_name("module_name")
            raw = _text(module_node)
            level = len(raw) - len(raw.lstrip("."))
            names = []
            for item in child.children_by_field_name("name"):
                target = item.child_by_field_name("name") if item.type == "aliased_import" else item
                names.append(_text(target))
            out["imports"].append({"module": raw.lstrip("."), "names": names, "level": level, "line": child.start_point[0] + 1})
        elif kind == "call":
            _call(out, child, child.child_by_field_name("function"), scope, "attribute")
        _walk_python(child, inner, out)


_JS_FUNCS = {"function_declaration", "generator_function_declaration"}
_JS_CLASSES = {"class_declaration", "abstract_class_declaration", "class"}
_JS_TYPES = {"interface_declaration": "interface", "type_alias_declaration": "type", "enum_declaration": "enum"}


def _walk_js(node: Node, scope: list[tuple[str, str]], out: dict[str, Any]) -> None:
    for child in node.children:
        kind = child.type
        inner = scope
        if kind in _JS_FUNCS:
            inner = _symbol(out, child, _text(child.child_by_field_name("name")), "function", scope)
        elif kind in _JS_CLASSES and child.child_by_field_name("name") is not None:
            inner = _symbol(out, child, _text(child.child_by_field_name("name")), "class", scope)
        elif kind in _JS_TYPES:
            _symbol(out, child, _text(child.child_by_field_name("name")), _JS_TYPES[kind], scope)
        elif kind == "method_definition":
            inner = _symbol(out, child, _text(child.child_by_field_name("name")).lstrip("#"), "method", scope)
        elif kind == "variable_declarator":
            value = child.child_by_field_name("value")
            name_node = child.child_by_field_name("name")
            if value is not None and name_node is not None and name_node.type == "identifier" and value.type in {
                    "arrow_function", "function_expression", "function", "generator_function"}:
                inner = _symbol(out, child, _text(name_node), "function", scope)
            elif value is not None and value.type == "call_expression" and _text(value.child_by_field_name("function")) == "require":
                args = value.child_by_field_name("arguments")
                source = next((c for c in (args.named_children if args else []) if c.type == "string"), None)
                if source is not None:
                    out["imports"].append({"module": _text(source).strip("'\"`"), "names": [_text(name_node)],
                                           "level": 0, "line": child.start_point[0] + 1})
        elif kind in {"import_statement", "export_statement"} and child.child_by_field_name("source") is not None:
            names = [_text(n) for n in _descendants(child, {"identifier"}) if n.parent is not None
                     and n.parent.type in {"import_clause", "import_specifier", "namespace_import", "export_specifier"}]
            out["imports"].append({"module": _text(child.child_by_field_name("source")).strip("'\"`"), "names": names,
                                   "level": 0, "line": child.start_point[0] + 1})
        elif kind == "call_expression":
            _call(out, child, child.child_by_field_name("function"), scope, "property")
        elif kind == "new_expression":
            _call(out, child, child.child_by_field_name("constructor"), scope, "property")
        _walk_js(child, inner, out)


def _descendants(node: Node, types: set[str]) -> list[Node]:
    found, stack = [], list(node.children)
    while stack:
        item = stack.pop()
        if item.type in types:
            found.append(item)
        stack.extend(item.children)
    return found
