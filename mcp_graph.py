"""动态编排的纯逻辑：节点索引、图校验、诊断包。

刻意**不依赖 mcp / httpx**，只吃 dict、吐 dict —— 这样能直接单测，
也能在别的工具里复用（比如离线检查一张导出的图）。

设计前提（都在真机上量过）：

* ``/object_info`` 有 1.9 MB / 1192 个节点 → 只能当**字典**查，不能通读；
* 图用 **API 格式**（``{node_id: {class_type, inputs}}``）。连线就是
  ``inputs.foo = ["3", 0]``，于是"端点都连上了吗"退化成引用完整性检查，
  不需要再维护一套 ``links`` 数组。
"""

from __future__ import annotations

import difflib
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

# 这些类型的输入可以直接在 widget 里填值；其余类型必须连线
WIDGET_TYPES = frozenset({"INT", "FLOAT", "STRING", "BOOLEAN", "COMBO"})

# ComfyUI 0.3x 的 V3 节点用了几种"活"类型，静态检查必须放过它们，
# 否则真实工作流会被误判成一片错误：
#   COMFY_MATCHTYPE_V3      —— 动态匹配类型，接什么就是什么（switch 节点）
#   COMFY_AUTOGROW_V3       —— 可增长输入组，图里写成 values.a / ref_images.ref_image_0
#   COMFY_DYNAMICCOMBO_V3   —— 带子字段的组合（SaveVideo 的 format.codec）
WILDCARD_TYPES = frozenset({"*", "COMFY_MATCHTYPE_V3"})
DYNAMIC_TYPE_PREFIXES = ("COMFY_MATCHTYPE", "COMFY_AUTOGROW", "COMFY_DYNAMICCOMBO")

_LINK_RE = re.compile(r"^[A-Za-z0-9_\-:.]+$")

_MAX_ERRORS_SHOWN = 20
_DESC_LIMIT = 120
_OPTIONS_LIMIT = 40


# ------------------------------------------------------------------ 类型工具


def spec_type(spec: Any) -> Tuple[str, Dict[str, Any]]:
    """把 object_info 里的 ``[type, opts]`` 拆成 ``(类型名, opts)``。"""
    if not isinstance(spec, (list, tuple)) or not spec:
        return "?", {}
    head = spec[0]
    opts = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    if isinstance(head, (list, tuple)):
        return "COMBO", {**opts, "options": list(head)}
    return str(head), opts


def is_widget_input(spec: Any) -> bool:
    """这个输入能不能直接填值（而不必连线）。"""
    type_name, opts = spec_type(spec)
    if opts.get("forceInput"):
        return False
    return type_name in WIDGET_TYPES


def is_link(value: Any) -> bool:
    """API 格式里 ``["3", 0]`` 表示"连到节点 3 的第 0 个输出"。"""
    return (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and isinstance(value[0], (str, int))
        and isinstance(value[1], int)
        and not isinstance(value[0], bool)
    )


def is_wildcard_type(type_name: str) -> bool:
    """``*`` 和 V3 的动态类型都能接任意东西。"""
    return type_name in WILDCARD_TYPES or type_name.startswith(DYNAMIC_TYPE_PREFIXES)


def types_compatible(source: str, target: str) -> bool:
    """连线类型是否兼容。``*`` 和各种 ``COMFY_*_V3`` 是 ComfyUI 的通配。"""
    if source == target:
        return True
    if is_wildcard_type(source) or is_wildcard_type(target):
        return True
    return False


# ------------------------------------------------------------------ 节点索引


class NodeIndex:
    """把 ``/object_info`` 包成可查询的索引。"""

    def __init__(self, object_info: Dict[str, Any]):
        self.raw: Dict[str, Any] = object_info if isinstance(object_info, dict) else {}
        self._inputs_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._outputs_cache: Dict[str, List[Dict[str, Any]]] = {}

    # ---------------------------------------------------------- 基础访问
    def __len__(self) -> int:
        return len(self.raw)

    @property
    def classes(self) -> List[str]:
        return sorted(self.raw)

    def has(self, class_name: str) -> bool:
        return isinstance(self.raw.get(class_name), dict)

    def close_names(self, class_name: str, limit: int = 8) -> List[str]:
        """拼错节点名时给点提示：先看子串，再看编辑相似度。"""
        needle = (class_name or "").strip().lower()
        if not needle:
            return []
        scored: List[Tuple[int, float, str]] = []
        for name in self.raw:
            low = name.lower()
            if needle in low or low in needle:
                # 子串命中优先，长度越接近越可能是同一个人
                scored.append((0, float(abs(len(low) - len(needle))), name))
                continue
            # 纯拼错（KSamplr → KSampler）靠编辑相似度捞回来
            ratio = difflib.SequenceMatcher(None, needle, low).ratio()
            if ratio >= 0.72:
                scored.append((1, -ratio, name))
        scored.sort()
        return [name for _tier, _score, name in scored[:limit]]

    def outputs(self, class_name: str) -> List[Dict[str, Any]]:
        """``[{index, type, name, is_list}]``"""
        if class_name in self._outputs_cache:
            return self._outputs_cache[class_name]
        info = self.raw.get(class_name) or {}
        types = info.get("output") or []
        if not isinstance(types, list):
            types = [types]
        names = info.get("output_name") or types
        if not isinstance(names, list):
            names = [names]
        is_list = info.get("output_is_list") or []
        if not isinstance(is_list, list):
            is_list = []
        result = []
        for index, out_type in enumerate(types):
            result.append(
                {
                    "index": index,
                    "type": str(out_type),
                    "name": str(names[index]) if index < len(names) else str(out_type),
                    "is_list": bool(is_list[index]) if index < len(is_list) else False,
                }
            )
        self._outputs_cache[class_name] = result
        return result

    def inputs(self, class_name: str) -> Dict[str, Dict[str, Any]]:
        """``{输入名: {type, required, widget, default, options, ...}}``"""
        if class_name in self._inputs_cache:
            return self._inputs_cache[class_name]
        info = self.raw.get(class_name) or {}
        sections = info.get("input") or {}
        result: Dict[str, Dict[str, Any]] = {}
        for section in ("required", "optional"):
            block = sections.get(section) or {}
            if not isinstance(block, dict):
                continue
            for name, spec in block.items():
                type_name, opts = spec_type(spec)
                widget = is_widget_input(spec)
                item: Dict[str, Any] = {
                    "type": type_name,
                    "required": section == "required",
                    "widget": widget,
                }
                if "options" in opts:
                    raw = opts["options"]
                    if isinstance(raw, list):
                        # 动态组合（SaveVideo 的 format）的 options 是 {key, inputs} 结构，
                        # 塞给模型只是噪音，只保留能直接填的标量选项。
                        scalar = [o for o in raw if isinstance(o, (str, int, float))]
                        if scalar:
                            item["options"] = scalar
                        if len(scalar) != len(raw):
                            item["options_dynamic"] = True
                    else:
                        item["options"] = raw
                for key in ("default", "min", "max", "step"):
                    if key in opts:
                        item[key] = opts[key]
                if opts.get("multiline"):
                    item["multiline"] = True
                tip = opts.get("tooltip")
                if isinstance(tip, str) and tip:
                    item["tip"] = tip[:160]
                result[name] = item
        self._inputs_cache[class_name] = result
        return result

    def is_output_node(self, class_name: str) -> bool:
        info = self.raw.get(class_name) or {}
        return bool(info.get("output_node"))

    def display_name(self, class_name: str) -> str:
        info = self.raw.get(class_name) or {}
        return str(info.get("display_name") or class_name)

    # ------------------------------------------------------------ 目录查询
    def catalog(
        self,
        query: str = "",
        accepts: str = "",
        produces: str = "",
        category: str = "",
        limit: int = 50,
        offset: int = 0,
        include_deprecated: bool = False,
    ) -> Dict[str, Any]:
        """按名字 / 我要的输出类型 / 我要喂的输入类型 过滤。"""
        needle = (query or "").strip().lower()
        want_in = (accepts or "").strip().upper()
        want_out = (produces or "").strip().upper()
        cat = (category or "").strip().lower()

        matched: List[Dict[str, Any]] = []
        for class_name in self.classes:
            info = self.raw.get(class_name) or {}
            if info.get("deprecated") and not include_deprecated:
                continue

            if want_out and want_out not in [item["type"].upper() for item in self.outputs(class_name)]:
                continue
            if want_in:
                input_types = {item["type"].upper() for item in self.inputs(class_name).values()}
                if want_in not in input_types:
                    continue
            if cat and not str(info.get("category") or "").lower().startswith(cat):
                continue
            if needle:
                haystack = " ".join(
                    [
                        class_name,
                        str(info.get("display_name") or ""),
                        str(info.get("category") or ""),
                        str(info.get("description") or ""),
                    ]
                ).lower()
                if needle not in haystack:
                    continue
            matched.append(self._card(class_name))

        total = len(matched)
        offset = max(0, int(offset or 0))
        limit = max(1, min(int(limit or 50), 200))
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "nodes": matched[offset : offset + limit],
        }

    def _card(self, class_name: str) -> Dict[str, Any]:
        info = self.raw.get(class_name) or {}
        idefs = self.inputs(class_name)
        card: Dict[str, Any] = {
            "class": class_name,
            "name": self.display_name(class_name),
            "category": str(info.get("category") or ""),
            "outputs": [item["type"] for item in self.outputs(class_name)],
        }
        requires = [name for name, item in idefs.items() if item["required"] and not item["widget"]]
        if requires:
            card["requires"] = requires
        widgets = [name for name, item in idefs.items() if item["widget"]]
        if widgets:
            card["widgets"] = widgets[:8]
            if len(widgets) > 8:
                card["widgets_total"] = len(widgets)
        if self.is_output_node(class_name):
            card["is_output"] = True
        desc = str(info.get("description") or "").strip().replace("\n", " ")
        if desc:
            card["desc"] = desc[:_DESC_LIMIT] + ("…" if len(desc) > _DESC_LIMIT else "")
        if info.get("deprecated"):
            card["deprecated"] = True
        return card

    # ------------------------------------------------------------ 节点详情
    def schema(self, class_name: str) -> Dict[str, Any]:
        info = self.raw.get(class_name)
        if not isinstance(info, dict):
            close = self.close_names(class_name)
            raise KeyError(
                f"没有叫 '{class_name}' 的节点。"
                + (f"你是不是想找: {close}" if close else "用 comfy_node_catalog 搜一下名字。")
            )

        inputs = []
        for name, item in self.inputs(class_name).items():
            entry: Dict[str, Any] = {
                "name": name,
                "type": item["type"],
                "required": item["required"],
                "link_only": not item["widget"],
            }
            if "options" in item:
                options = item["options"]
                entry["options"] = options[:_OPTIONS_LIMIT]
                if len(options) > _OPTIONS_LIMIT:
                    entry["options_total"] = len(options)
            for key in ("default", "min", "max", "step", "multiline", "tip", "options_dynamic"):
                if key in item:
                    entry[key] = item[key]
            inputs.append(entry)

        return {
            "class": class_name,
            "name": self.display_name(class_name),
            "category": str(info.get("category") or ""),
            "outputs": self.outputs(class_name),
            "inputs": inputs,
            "must_connect": [
                item["name"] for item in inputs if item["required"] and item["link_only"]
            ],
            "is_output_node": self.is_output_node(class_name),
            "description": str(info.get("description") or "")[:800],
            "deprecated": bool(info.get("deprecated")),
            "experimental": bool(info.get("experimental")),
        }


# -------------------------------------------------------------------- 校验


def normalize_api_graph(graph: Any) -> Dict[str, Dict[str, Any]]:
    if not isinstance(graph, dict):
        raise ValueError("graph 必须是 {节点ID: {class_type, inputs}} 形式的 JSON 对象")
    # 兼容 {"prompt": {...}} 包裹
    inner = graph.get("prompt")
    if isinstance(inner, dict) and not graph.get("class_type"):
        graph = inner
    normalized: Dict[str, Dict[str, Any]] = {}
    for node_id, node in graph.items():
        normalized[str(node_id)] = node if isinstance(node, dict) else {}
    return normalized


def _reachable_from_outputs(
    graph: Dict[str, Dict[str, Any]], index: NodeIndex
) -> set:
    """从输出节点倒推，算出"真的会被执行"的节点集合。"""
    roots = []
    for node_id, node in graph.items():
        if index.is_output_node(str(node.get("class_type") or "")):
            roots.append(node_id)
    # 有些图没有 output_node 标记但有终端节点，退化为用出度为 0 的节点
    if not roots:
        referenced = set()
        for node in graph.values():
            for value in (node.get("inputs") or {}).values():
                if is_link(value):
                    referenced.add(str(value[0]))
        roots = [node_id for node_id in graph if node_id not in referenced]

    seen = set()
    stack = list(roots)
    while stack:
        node_id = stack.pop()
        if node_id in seen:
            continue
        seen.add(node_id)
        for value in (graph.get(node_id, {}).get("inputs") or {}).values():
            if is_link(value):
                source = str(value[0])
                if source in graph and source not in seen:
                    stack.append(source)
    return seen


def _find_cycle(graph: Dict[str, Dict[str, Any]]) -> Optional[List[str]]:
    """返回一条环路径（用于报错），没有环就返回 None。"""
    WHITE, GREY, BLACK = 0, 1, 2
    color = {node_id: WHITE for node_id in graph}
    stack: List[str] = []

    def visit(node_id: str) -> Optional[List[str]]:
        color[node_id] = GREY
        stack.append(node_id)
        for value in (graph.get(node_id, {}).get("inputs") or {}).values():
            if not is_link(value):
                continue
            source = str(value[0])
            if source not in graph:
                continue
            if color[source] == GREY:
                start = stack.index(source)
                return stack[start:] + [source]
            if color[source] == WHITE:
                found = visit(source)
                if found:
                    return found
        stack.pop()
        color[node_id] = BLACK
        return None

    for node_id in list(graph):
        if color[node_id] == WHITE:
            found = visit(node_id)
            if found:
                return found
    return None


def _value_kind(value: Any) -> str:
    if isinstance(value, bool):
        return "BOOLEAN"
    if isinstance(value, int):
        return "INT"
    if isinstance(value, float):
        return "FLOAT"
    if isinstance(value, str):
        return "STRING"
    return type(value).__name__


def validate_graph(
    graph: Any,
    index: NodeIndex,
    intentional_empty: Iterable[str] = (),
) -> Dict[str, Any]:
    """静态校验一张 API 格式图。

    ``intentional_empty`` 收 ``"5.negative"`` 这种 ``节点.字段`` 写法，
    用来声明"这个输入是故意留空的"——只影响校验结论，不影响提交。
    """
    errors: List[str] = []
    warnings: List[str] = []
    infos: List[str] = []

    intentional = {str(item).strip() for item in (intentional_empty or ()) if str(item).strip()}

    try:
        nodes = normalize_api_graph(graph)
    except ValueError as exc:
        return {
            "ok": False,
            "errors": [str(exc)],
            "errors_total": 1,
            "warnings": [],
            "warnings_total": 0,
            "infos": [],
            "stats": {},
        }

    if not nodes:
        return {
            "ok": False,
            "errors": ["图是空的：至少要有一个节点"],
            "errors_total": 1,
            "warnings": [],
            "warnings_total": 0,
            "infos": [],
            "stats": {},
        }

    # --- 1. 节点本身合法吗
    for node_id, node in nodes.items():
        class_name = str(node.get("class_type") or "")
        if not class_name:
            errors.append(f"节点 {node_id}: 缺少 class_type")
            continue
        if not index.has(class_name):
            close = index.close_names(class_name)
            hint = f"（相似的: {close}）" if close else ""
            errors.append(f"节点 {node_id}: 没有 '{class_name}' 这个节点{hint}")
        inputs = node.get("inputs")
        if inputs is not None and not isinstance(inputs, dict):
            errors.append(f"节点 {node_id}: inputs 必须是对象")

    # --- 2. 连线引用、slot 范围、类型
    for node_id, node in nodes.items():
        class_name = str(node.get("class_type") or "")
        if not index.has(class_name):
            continue
        inputs = node.get("inputs") or {}
        idefs = index.inputs(class_name)
        for name, value in inputs.items():
            if not is_link(value):
                continue
            source_id, slot = str(value[0]), int(value[1])
            if source_id not in nodes:
                errors.append(
                    f"节点 {node_id}.{name} 连到了不存在的节点 '{source_id}'"
                )
                continue
            source_class = str(nodes[source_id].get("class_type") or "")
            if not index.has(source_class):
                continue  # 已在第 1 步报过
            source_outputs = index.outputs(source_class)
            if slot < 0 or slot >= len(source_outputs):
                errors.append(
                    f"节点 {node_id}.{name} 连的是 '{source_id}' 的第 {slot} 个输出，"
                    f"但 {source_class} 只有 {len(source_outputs)} 个输出"
                )
                continue
            target = idefs.get(name)
            if target and not types_compatible(source_outputs[slot]["type"], target["type"]):
                errors.append(
                    f"节点 {node_id}.{name} 需要 {target['type']}，"
                    f"但 '{source_id}' 第 {slot} 个输出是 {source_outputs[slot]['type']}"
                )

    # --- 3. 必填缺失 / 未知输入 / widget 类型
    used_intentional = set()
    for node_id, node in nodes.items():
        class_name = str(node.get("class_type") or "")
        if not index.has(class_name):
            continue
        inputs = node.get("inputs") or {}
        idefs = index.inputs(class_name)
        # 可增长输入组在图里写成 "values.a" / "ref_images.ref_image_0"，
        # 父字段（values / ref_images）本身并不会出现在 inputs 里
        heads = {name.split(".", 1)[0] for name in inputs if "." in name}

        for name, item in idefs.items():
            if not item["required"] or name in inputs or name in heads:
                continue
            key = f"{node_id}.{name}"
            if key in intentional:
                used_intentional.add(key)
                infos.append(f"节点 {node_id}.{name}: 按要求留空（{item['type']}）")
            elif item["widget"] and "default" in item:
                errors.append(
                    f"节点 {node_id}.{name}: 必填参数没给值（可直接填默认值 {item['default']!r}）"
                )
            else:
                errors.append(
                    f"节点 {node_id}.{name}: 必填输入没连也没给值（需要 {item['type']}）"
                )

        for name, value in inputs.items():
            # 点号子字段：父类型是动态组/动态组合，子字段的类型由节点自己在运行时定，
            # 静态检查既不该报"未知输入"，也不该按父类型去校验它的值。
            base = name.split(".", 1)[0]
            if name != base:
                if base not in idefs:
                    warnings.append(
                        f"节点 {node_id}: 输入 '{name}' 的父字段 '{base}' 不在 {class_name} 的定义里，会被忽略"
                    )
                continue
            item = idefs.get(name)
            if item is None:
                warnings.append(f"节点 {node_id}: 输入 '{name}' 不在 {class_name} 的定义里，会被忽略")
                continue
            if is_link(value) or not item["widget"]:
                continue
            actual = _value_kind(value)
            expected = item["type"]
            if expected == "COMBO" and "options" in item:
                options = [opt for opt in item["options"] if isinstance(opt, (str, int, float))]
                if options and value not in options:
                    sample = options[:6]
                    errors.append(
                        f"节点 {node_id}.{name}: {value!r} 不在可选项里（例如 {sample}）"
                    )
            elif expected in ("INT", "FLOAT") and actual not in ("INT", "FLOAT"):
                warnings.append(
                    f"节点 {node_id}.{name}: 期望 {expected}，实际是 {actual}"
                )

    # --- 3.5 声明了留空、但这条声明没起作用
    for key in sorted(intentional - used_intentional):
        node_id, _, name = key.partition(".")
        node = nodes.get(node_id)
        if not isinstance(node, dict):
            warnings.append(f"留空声明 '{key}': 图里没有节点 {node_id}，这条声明无效")
        elif name in (node.get("inputs") or {}):
            warnings.append(
                f"留空声明 '{key}': 该字段其实给了值，会按给的值执行（不用再声明）"
            )
        else:
            warnings.append(
                f"留空声明 '{key}': 这里本来就不缺必填输入，这条声明没作用"
            )

    # --- 4. 环
    cycle = _find_cycle(nodes)
    if cycle:
        errors.append("图里有环: " + " → ".join(cycle))

    # --- 5. 会不会被执行
    reachable = _reachable_from_outputs(nodes, index)
    dead = [node_id for node_id in nodes if node_id not in reachable]
    if dead:
        warnings.append(
            f"这些节点不会被求值（没连到任何输出节点）: {sorted(dead)}"
        )
    output_nodes = [
        node_id
        for node_id, node in nodes.items()
        if index.is_output_node(str(node.get("class_type") or ""))
    ]
    if not output_nodes:
        warnings.append(
            "整张图没有输出节点（SaveImage / PreviewImage / MCPProbe 之类），"
            "跑完不会有任何产物"
        )

    shown_errors = errors[:_MAX_ERRORS_SHOWN]
    return {
        "ok": not errors,
        "errors": shown_errors,
        "errors_total": len(errors),
        "warnings": warnings[:_MAX_ERRORS_SHOWN],
        "warnings_total": len(warnings),
        "infos": infos[:_MAX_ERRORS_SHOWN],
        "stats": {
            "nodes": len(nodes),
            "links": sum(
                1
                for node in nodes.values()
                for value in (node.get("inputs") or {}).values()
                if is_link(value)
            ),
            "classes": len({str(node.get("class_type") or "") for node in nodes.values()}),
            "output_nodes": output_nodes,
            "unreachable": dead,
            "intentional_empty": sorted(intentional),
        },
    }


# ------------------------------------------------------------------ 诊断包


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text or "")


def log_delta(before: Optional[Dict[str, Any]], raw_now: str) -> str:
    """只取"这次跑起来之后"新增的日志。

    ``before`` 是提交前探到的 ``{"bytes": N, "tail": "最后一行"}``。
    日志 ring buffer 可能被截断，所以长度变短时退化为按时间戳兜底。
    """
    raw_now = strip_ansi(raw_now or "")
    if not before:
        return raw_now
    mark_bytes = int(before.get("bytes") or 0)
    if mark_bytes and len(raw_now) >= mark_bytes:
        return raw_now[mark_bytes:]
    mark_line = str(before.get("tail") or "").strip()
    if mark_line:
        index = raw_now.rfind(mark_line)
        if index >= 0:
            return raw_now[index + len(mark_line) :]
    return raw_now  # 兜底：日志轮转了，只能给全量


def summarize_env(system_stats: Any) -> Dict[str, Any]:
    """从 ``/system_stats`` 抽 agent 需要的环境信息。"""
    if not isinstance(system_stats, dict):
        return {}
    system = system_stats.get("system") or {}
    devices = system_stats.get("devices") or []
    gpu = []
    for device in devices:
        if not isinstance(device, dict):
            continue
        total = device.get("vram_total")
        gpu.append(
            {
                "name": device.get("name"),
                "vram_total_gb": round(total / 1024**3, 1) if isinstance(total, (int, float)) else None,
                "vram_free_gb": round(device.get("vram_free", 0) / 1024**3, 1)
                if isinstance(device.get("vram_free"), (int, float))
                else None,
            }
        )
    return {
        "comfyui_version": system.get("comfyui_version"),
        "python": system.get("python_version", "").split(" (")[0] or None,
        "pytorch": system.get("pytorch_version"),
        "os": system.get("os"),
        "argv": system.get("argv"),
        "gpu": gpu,
        "ram_total_gb": round(system.get("ram_total", 0) / 1024**3, 1)
        if isinstance(system.get("ram_total"), (int, float))
        else None,
    }


def extract_error(status: Any) -> Optional[Dict[str, Any]]:
    """从 ``/history`` 的 status.messages 里挖出执行错误。"""
    if not isinstance(status, dict):
        return None
    for message in status.get("messages") or []:
        if not isinstance(message, (list, tuple)) or len(message) < 2:
            continue
        kind, payload = message[0], message[1]
        if kind not in ("execution_error", "execution_interrupted"):
            continue
        if not isinstance(payload, dict):
            return {"kind": kind, "message": str(payload)[:2000]}
        return {
            "kind": kind,
            "node_id": payload.get("node_id"),
            "node_type": payload.get("node_type"),
            "exception_type": payload.get("exception_type"),
            "exception_message": payload.get("exception_message"),
            "traceback": (payload.get("traceback") or [])[-12:],
        }
    return None
