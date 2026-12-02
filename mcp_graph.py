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

# ---------------------------------------------------------------- 模型文件
#
# 模型文件不是"某个节点特有"的：同一批 lora 会被 `lora_name`、`lora_1_name` …
# `lora_50_name` 几十个输入复用，光看节点定义根本分不清"这是 lora 还是 vae"。
# 所以两件事分开做：
#   1. 选项全是模型文件名 → 认出来（不看输入名就能认，最可靠）；
#   2. 归到哪个目录 → 先按输入名猜，再用 /models/<folder> 的真实文件表纠正。
MODEL_EXTENSIONS = (
    ".safetensors", ".sft", ".ckpt", ".pt", ".pth", ".bin",
    ".gguf", ".onnx", ".pkl", ".engine", ".pt2",
)

# 输入名 → ComfyUI 模型目录名。猜不到就留空，绝不硬塞。
MODEL_FOLDER_ALIASES = {
    "ckpt_name": "checkpoints",
    "checkpoint_name": "checkpoints",
    "lora_name": "loras",
    "vae_name": "vae",
    "unet_name": "diffusion_models",
    "diffusion_model_name": "diffusion_models",
    "clip_name": "text_encoders",
    "clip_name1": "text_encoders",
    "clip_name2": "text_encoders",
    "clip_name3": "text_encoders",
    "clip_name4": "text_encoders",
    "t5_name": "t5",
    "control_net_name": "controlnet",
    "controlnet_name": "controlnet",
    "upscale_model_name": "upscale_models",
    "style_model_name": "style_models",
    "gligen_name": "gligen",
    "hypernetwork_name": "hypernetworks",
    "photomaker_model_name": "photomaker",
    "clip_vision_name": "clip_vision",
    "bbox_detector": "ultralytics_bbox",
    "segm_detector": "ultralytics_segm",
    "pose_estimator": "ultralytics",
    "sam_model_name": "sams",
    "ipadapter_file": "ipadapter",
    "instantid_file": "instantid",
    "pulid_file": "pulid",
    "embedding_name": "embeddings",
}

# 输入名里带这些词根就往对应目录猜（别名表没命中时的兜底，顺序有意义）
_MODEL_STEM_HINTS = (
    ("clip_vision", "clip_vision"),
    ("control_net", "controlnet"),
    ("controlnet", "controlnet"),
    ("upscale", "upscale_models"),
    ("hypernetwork", "hypernetworks"),
    ("photomaker", "photomaker"),
    ("diffusion", "diffusion_models"),
    ("embedding", "embeddings"),
    ("checkpoint", "checkpoints"),
    ("unet", "diffusion_models"),
    ("lora", "loras"),
    ("ckpt", "checkpoints"),
    ("clip", "text_encoders"),
    ("vae", "vae"),
    ("style", "style_models"),
    ("gligen", "gligen"),
)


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


def autogrow_required_children(opts: Dict[str, Any]) -> List[str]:
    """可增长输入组（``COMFY_AUTOGROW_V3``）至少要有哪几个子字段。

    ``ComfyMathExpression`` 的 ``values`` 是 ``min: 1`` + ``names: [a,b,c…]``，
    只写 ``values.b`` 会被 ComfyUI 拒掉：``Required input is missing a``。
    因为子字段是**按位**对齐的 —— 想给第二个值，就得先有第一个。
    静态校验不查这个，就会等到入队才失败（真机上确实踩到了）。
    """
    template = opts.get("template")
    if not isinstance(template, dict):
        template = {}
    minimum = template.get("min", opts.get("min", 0))
    if not isinstance(minimum, int) or minimum <= 0:
        return []
    names = template.get("names") or opts.get("names")
    if isinstance(names, list) and names:
        return [str(name) for name in names[:minimum]]
    prefix = template.get("prefix") or opts.get("prefix")
    if isinstance(prefix, str) and prefix:
        return [f"{prefix}{index}" for index in range(minimum)]
    return []


def types_compatible(source: str, target: str) -> bool:
    """连线类型是否兼容。``*`` 和各种 ``COMFY_*_V3`` 是 ComfyUI 的通配。"""
    if source == target:
        return True
    if is_wildcard_type(source) or is_wildcard_type(target):
        return True
    return False


# ------------------------------------------------------------ 模型文件识别


def looks_like_model_file(value: Any) -> bool:
    return isinstance(value, str) and value.lower().endswith(MODEL_EXTENSIONS)


def model_files_in(options: Any) -> Optional[List[str]]:
    """从选项里挑出模型文件；一个都对不上就返回 None。

    比"看输入名猜"可靠得多：``stage_a``、``model``、``lora_7_name`` 这类怪名字
    靠文件名后缀照样认得出来。

    注意别要求"全是文件":  ``vae_name`` 的选项是
    ``["...audio_vae_fp32.safetensors", "...video_vae_fp16.safetensors", "pixel_space"]`` ——
    夹了一个非文件的哨兵值。只要里面真有模型文件，这个输入就该被认出来，
    否则整类 VAE 都会漏掉。
    """
    if not isinstance(options, (list, tuple)) or not options:
        return None
    files = [str(item) for item in options if looks_like_model_file(item)]
    return files or None


def model_folder_hint(input_name: str, class_name: str = "") -> str:
    """猜这个输入要的模型放在哪个目录（猜不到返回空串，别当真）。"""
    name = (input_name or "").strip().lower()
    if not name:
        return ""
    # lora_1_name → lora_name、vae_name_3 → vae_name
    squeezed = re.sub(r"_\d+", "", name)
    for candidate in (name, squeezed, re.sub(r"\d+$", "", name)):
        if candidate in MODEL_FOLDER_ALIASES:
            return MODEL_FOLDER_ALIASES[candidate]
    for stem, folder in _MODEL_STEM_HINTS:
        if stem in name:
            return folder
    return ""


# ------------------------------------------------------------------ 节点索引


class NodeIndex:
    """把 ``/object_info`` 包成可查询的索引。"""

    def __init__(self, object_info: Dict[str, Any]):
        self.raw: Dict[str, Any] = object_info if isinstance(object_info, dict) else {}
        self._inputs_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._outputs_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._model_cache: Optional[Dict[str, Dict[str, Any]]] = None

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
                    # 选项全是 .safetensors/.ckpt 这类 → 这就是"挑一个模型文件"的输入。
                    # 分开记 model_files（全量，不受 options 展示上限影响）+ model_kind（目录）。
                    files = model_files_in(item.get("options"))
                    if files:
                        item["model_files"] = files
                        item["model_kind"] = model_folder_hint(name, class_name)
                for key in ("default", "min", "max", "step"):
                    if key in opts:
                        item[key] = opts[key]
                if opts.get("multiline"):
                    item["multiline"] = True
                if type_name.startswith("COMFY_AUTOGROW"):
                    grow = autogrow_required_children(opts)
                    if grow:
                        item["grow_required"] = grow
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

    # ------------------------------------------------------------ 模型文件
    def model_inputs(self) -> Dict[str, Dict[str, Any]]:
        """反向索引：``{输入名: {kind, files, used_by}}``。

        为什么按**输入名**分组而不是按节点：同一批 lora 会被 ``lora_name`` 和
        ``lora_1_name`` … ``lora_50_name`` 几十个输入复用，按节点看会得到几十份
        重复答案；按输入名看，agent 一次就知道"这个位置能填哪些文件"。
        """
        if self._model_cache is not None:
            return self._model_cache

        buckets: Dict[str, Dict[str, Any]] = {}
        for class_name in self.classes:
            for name, item in self.inputs(class_name).items():
                files = item.get("model_files")
                if files is None:
                    continue
                bucket = buckets.get(name)
                if bucket is None:
                    bucket = {"kind": item.get("model_kind") or "", "files": [], "used_by": []}
                    buckets[name] = bucket
                if not bucket["kind"] and item.get("model_kind"):
                    bucket["kind"] = item["model_kind"]
                for path in files:
                    if path not in bucket["files"]:
                        bucket["files"].append(path)
                bucket["used_by"].append({"class": class_name, "input": name})

        for bucket in buckets.values():
            bucket["files_total"] = len(bucket["files"])
            bucket["used_by_total"] = len(bucket["used_by"])
        self._model_cache = buckets
        return buckets

    def model_kind_of(self, class_name: str, input_name: str) -> str:
        item = self.inputs(class_name).get(input_name.split(".", 1)[0]) or {}
        return item.get("model_kind") or ""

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
            # 模型文件输入：告诉 agent 这是哪一类模型、总共有几个可选，
            # 免得它以为 options 被截断了就是全部。
            if "model_files" in item:
                entry["model_files_total"] = len(item["model_files"])
                if item.get("model_kind"):
                    entry["model_kind"] = item["model_kind"]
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


# ------------------------------------------------------------ 模型清单汇总


def resolve_model_kinds(
    buckets: Dict[str, Dict[str, Any]], folders: Optional[Dict[str, List[str]]]
) -> Dict[str, str]:
    """用 ``/models/<folder>`` 的真实文件表纠正"这个输入属于哪类模型"。

    输入名猜出来的 kind 只是提示（``model_name`` 这种名字根本猜不出来）。
    但文件是被 ComfyUI 从某个目录列出来的，一个文件名同时出现在两个目录里的
    概率极低 —— 反查目录比猜名字可靠。覆盖不过半就不下结论。
    """
    if not folders:
        return {}
    owner: Dict[str, set] = {}
    for folder, files in (folders or {}).items():
        for path in files or []:
            owner.setdefault(str(path), set()).add(str(folder))

    kinds: Dict[str, str] = {}
    for name, bucket in (buckets or {}).items():
        files = [path for path in (bucket.get("files") or []) if path]
        if not files:
            continue
        tally: Dict[str, int] = {}
        for path in files:
            for folder in owner.get(path, ()):
                tally[folder] = tally.get(folder, 0) + 1
        if not tally:
            continue
        best = max(tally.items(), key=lambda kv: kv[1])
        if best[1] * 2 >= len(files):
            kinds[name] = best[0]
    return kinds


def model_inventory(
    index: NodeIndex,
    folders: Optional[Dict[str, List[str]]] = None,
    query: str = "",
    kind: str = "",
    include_empty: bool = False,
    limit: int = 40,
) -> Dict[str, Any]:
    """把"能填哪些模型文件"整理成一张 agent 能直接用的表。

    ``folders`` 给 ``{目录: [文件]}``（来自 ``/models``），没有也能跑 —— 那时
    只能靠 object_info 的选项，好处是照样说得清"这个输入能填什么"。
    """
    needle = (query or "").strip().lower()
    want_kind = (kind or "").strip().lower()
    buckets = index.model_inputs()
    resolved = resolve_model_kinds(buckets, folders)

    # 同一种模型（同 kind + 同文件集）合并：lora_name / lora_1_name … lora_50_name
    # 是五十个输入、一份答案，分开列只会把有用的信息淹掉。
    groups: Dict[Tuple[str, Tuple[str, ...]], Dict[str, Any]] = {}
    for name in sorted(buckets):
        bucket = buckets[name]
        kind_name = resolved.get(name) or bucket.get("kind") or ""
        signature = (kind_name, tuple(sorted(bucket["files"])))
        group = groups.get(signature)
        if group is None:
            group = {
                "kind": kind_name,
                "files": list(bucket["files"]),
                "inputs": [],
                "nodes": [],
            }
            groups[signature] = group
        group["inputs"].append(name)
        for entry in bucket["used_by"]:
            if entry["class"] not in group["nodes"]:
                group["nodes"].append(entry["class"])

    shown: Dict[str, Any] = {}
    matched_files = 0
    for signature in sorted(groups, key=lambda sig: (sig[0], sig[1])):
        group = groups[signature]
        kind_name = group["kind"]
        if want_kind and want_kind not in kind_name.lower():
            continue
        files = group["files"]
        if needle:
            files = [path for path in files if needle in path.lower()]
            if not files:
                continue
        matched_files += len(files)
        key = kind_name or "未识别目录"
        # 同一个 kind 下可能有好几组（比如两个不同的 lora 输入集），合并展示
        holder = shown.get(key)
        if holder is None:
            holder = shown[key] = {"files": [], "inputs": [], "nodes": [], "files_total": 0}
        for path in files:
            if path not in holder["files"]:
                holder["files"].append(path)
        for name in group["inputs"]:
            if name not in holder["inputs"]:
                holder["inputs"].append(name)
        for class_name in group["nodes"]:
            if class_name not in holder["nodes"]:
                holder["nodes"].append(class_name)
        holder["files_total"] = len(holder["files"])

    # 文件太多时按 limit 截断，但保留总数，别让 agent 以为就这么多
    trimmed: Dict[str, Any] = {}
    for key, holder in sorted(shown.items()):
        entry = dict(holder)
        if len(entry["files"]) > limit:
            entry["files"] = entry["files"][:limit]
            entry["files_shown"] = limit
        if len(entry["inputs"]) > 12:
            entry["inputs"] = entry["inputs"][:12]
            entry["inputs_total"] = len(holder["inputs"])
        trimmed[key] = entry

    report: Dict[str, Any] = {"模型": trimmed, "匹配文件数": matched_files}
    if not trimmed:
        report["建议"] = (
            "没有匹配的模型文件。去掉 query/kind 再看一次；"
            "或者这个 ComfyUI 上真的没装这类模型。"
        )
        return report

    if folders:
        known = {path for files in folders.values() for path in (files or [])}
        claimed = {path for bucket in buckets.values() for path in bucket["files"]}
        orphan = sorted(known - claimed)
        if orphan:
            report["磁盘上有但没节点能选"] = orphan[:limit]
            if len(orphan) > limit:
                report["磁盘上有但没节点能选总数"] = len(orphan)
        if include_empty:
            empty = sorted(name for name, files in folders.items() if not files)
            if empty:
                report["空目录（没装这类模型）"] = empty
    return report


# ------------------------------------------------------- 一次生成用了什么参数

# 这些字段名值得回显给用户对账：模型 / 提示词 / seed / 步数 / 尺寸 / 时长 / 采样器
_PARAM_KEYWORDS = (
    "prompt", "text", "seed", "step", "cfg", "sampler", "scheduler", "sigma",
    "denoise", "width", "height", "length", "duration", "fps", "frame", "batch",
    "strength", "scale", "guidance", "shift", "temperature", "top_k", "top_p",
    "weight_dtype", "dtype", "precision", "crf", "format", "codec", "motion",
    "negative", "positive", "audio", "volume", "quality", "resolution", "size",
)
_CARRIER_PREFIXES = (
    "MCP", "Primitive", "ComfyMath", "ComfyNumber", "ComfyInt", "ComfyFloat",
    "ComfyString", "ComfyBool", "String", "Int", "Float", "Boolean", "Seed",
)
_CARRIER_CLASSES = frozenset(
    {"RandomNoise", "PrimitiveNode", "Note", "INTConstant", "FLOATConstant",
     "STRINGConstant", "Reroute", "SimpleMath", "ComfyMathExpression"}
)
_PARAM_TEXT_LIMIT = 160


def _is_carrier(class_name: str) -> bool:
    """只负责"带一个值"的节点（MCPFloatInput、PrimitiveInt、ComfyMathExpression…）"""
    return class_name in _CARRIER_CLASSES or class_name.startswith(_CARRIER_PREFIXES)


def _worth_showing(field_name: str) -> bool:
    low = (field_name or "").lower()
    return any(word in low for word in _PARAM_KEYWORDS)


def _short(value: Any, limit: int = _PARAM_TEXT_LIMIT) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "…"
    return value


def _carrier_detail(
    nodes: Dict[str, Dict[str, Any]], node_id: str, depth: int = 3, seen: Tuple[str, ...] = ()
) -> List[str]:
    """把一串"只带值"的节点摊平成 ``expression='a * 24', value=5.0``。

    混合生成里 length 常常是 ``ComfyMathExpression(a=5.0)`` 算出来的，
    只回显"连到 11 号节点"没用 —— 得看到 5.0 才知道这次到底是几秒。
    """
    if depth <= 0 or node_id in seen:
        return []
    node = nodes.get(node_id) or {}
    parts: List[str] = []
    for name, value in (node.get("inputs") or {}).items():
        if is_link(value):
            src_id = str(value[0])
            src_class = str((nodes.get(src_id) or {}).get("class_type") or "")
            if not _is_carrier(src_class):
                continue
            parts.extend(_carrier_detail(nodes, src_id, depth - 1, seen + (node_id,)))
        else:
            parts.append(f"{name}={_short(value, 60)!r}")
    return parts


def graph_params(graph: Any, index: NodeIndex) -> Dict[str, Any]:
    """把"这次到底用了什么"摊开：模型文件 + 关键参数 + 连线的来源。

    agent 声称"完全控制所有参数"，那就得能**对账**：跑完回显模型版本、seed、
    步数、提示词、时长，连浮点表达式（length = a * 24 + 5）也要能看见，
    否则混合生成出了问题根本无从判断是哪一环。
    """
    nodes = normalize_api_graph(graph)

    models: Dict[str, List[str]] = {}
    params: Dict[str, Dict[str, Any]] = {}
    for node_id, node in nodes.items():
        class_name = str(node.get("class_type") or "")
        if not index.has(class_name):
            continue
        idefs = index.inputs(class_name)
        picked: Dict[str, Any] = {}
        for name, value in (node.get("inputs") or {}).items():
            base = name.split(".", 1)[0]
            item = idefs.get(base) or {}
            if "model_files" in item and isinstance(value, str):
                kind_name = item.get("model_kind") or "model"
                bucket = models.setdefault(kind_name, [])
                if value not in bucket:
                    bucket.append(value)
                # 不再重复写进 params：上面"模型："那行已经列全了，
                # 参数行留给真正要对账的数字（seed/步数/尺寸/时长）。
                continue
            if is_link(value):
                if not (_worth_showing(base) or item.get("model_files")):
                    continue
                src_id = str(value[0])
                src = nodes.get(src_id) or {}
                src_class = str(src.get("class_type") or "")
                note = f"←{src_id} {src_class}".strip()
                detail = _carrier_detail(nodes, src_id) if _is_carrier(src_class) else []
                if detail:
                    note += "(" + ", ".join(detail) + ")"
                picked[name] = note
                continue
            if _worth_showing(base) or _is_carrier(class_name):
                picked[name] = _short(value)
        if picked:
            params[node_id] = {"class": class_name, "values": picked}

    return {
        "models": {kind: files for kind, files in sorted(models.items())},
        "params": params,
        "nodes": len(nodes),
    }


def _fmt_param(node_id: str, name: str, value: Any) -> str:
    label = f"{node_id}.{name}"
    if isinstance(value, str) and value.startswith("←"):
        return f"{label} {value}"
    return f"{label}={value!r}"


# 参数行太挤时会截断，先保证"事后最想核对的那几个"在前
_PARAM_PRIORITY = ("seed", "steps", "duration", "length", "fps", "width", "height",
                   "prompt", "text", "cfg", "sampler", "scheduler")


def _param_rank(name: str) -> int:
    low = (name or "").lower()
    for index, word in enumerate(_PARAM_PRIORITY):
        if word in low:
            return index
    return len(_PARAM_PRIORITY)


def format_params(report: Dict[str, Any], param_limit: int = 16) -> List[str]:
    """把 :func:`graph_params` 压成给人看的几行。"""
    lines: List[str] = []
    models = report.get("models") or {}
    if models:
        pieces = []
        for kind_name, files in models.items():
            # 同一类有多个文件（video vae + audio vae）时并成一段，少占地方
            if kind_name == "model":
                pieces.append(", ".join(files))
            else:
                pieces.append(f"{kind_name}={', '.join(files)}")
        lines.append("模型：" + " · ".join(pieces))

    params = report.get("params") or {}
    rows: List[tuple] = []
    for node_id, entry in params.items():
        order = int(node_id) if str(node_id).isdigit() else 0
        for name, value in (entry.get("values") or {}).items():
            rows.append((_param_rank(name), order, node_id, name, value))
    rows.sort(key=lambda row: (row[0], row[1], row[3]))

    flat = [
        _fmt_param(node_id, name, value)
        for _rank, _order, node_id, name, value in rows[:param_limit]
    ]
    if flat:
        lines.append("参数：" + " · ".join(flat))
        if len(rows) > len(flat):
            lines.append(f"（另有 {len(rows) - len(flat)} 个参数没列出）")
    return lines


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

        # 可增长输入组：min>=1 时前几个子字段是"按位"必须有的
        for name, item in idefs.items():
            required_children = item.get("grow_required") or []
            if not required_children:
                continue
            if f"{node_id}.{name}" in intentional:
                used_intentional.add(f"{node_id}.{name}")
                infos.append(f"节点 {node_id}.{name}: 整个输入组按要求留空（{item['type']}）")
                continue
            missing = [
                child for child in required_children if f"{name}.{child}" not in inputs
            ]
            if missing:
                want = "、".join(f"'{name}.{child}'" for child in missing)
                errors.append(
                    f"节点 {node_id}.{name}: 这个可增长输入组至少要给 {want}"
                    f"（子字段按位对齐：要给第 2 个，得先给第 1 个）"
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
                    if "model_files" in item:
                        # 模型文件写错是最常见的一类错：名字长、版本多、差一个后缀就不对。
                        # 直接把数量、样例和"最像的那个"一起说出来，比让人自己翻列表快。
                        kind_hint = (
                            f"（{item['model_kind']}）" if item.get("model_kind") else ""
                        )
                        close = difflib.get_close_matches(
                            str(value), [str(opt) for opt in options], n=2, cutoff=0.6
                        )
                        errors.append(
                            f"节点 {node_id}.{name}: 没有 {value!r} 这个模型文件{kind_hint}；"
                            f"这台机器上共 {len(options)} 个可选，例如 {options[:4]}"
                            + (f"（最接近的是 {close}）" if close else "")
                        )
                    else:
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
    stats: Dict[str, Any] = {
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
    }
    # 提交前就让 agent 看见"待会儿会加载哪些模型"，跑挂了也好对账
    try:
        stats["models"] = graph_params(nodes, index)["models"]
    except Exception:  # noqa: BLE001 - 统计附加信息，坏了不影响校验结论
        pass
    return {
        "ok": not errors,
        "errors": shown_errors,
        "errors_total": len(errors),
        "warnings": warnings[:_MAX_ERRORS_SHOWN],
        "warnings_total": len(warnings),
        "infos": infos[:_MAX_ERRORS_SHOWN],
        "stats": stats,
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

# ------------------------------------------------------------------ 呈现
# 校验结果怎么讲给人/agent 听：不只是念错误，还要给出下一步动作。
# 放这里是因为 stdio 版和 HTTP 版都要用同一套话术。


def missing_input_hints(errors: List[str]) -> List[str]:
    """从错误里凑几条"接下来该干什么"，比只念错误有用。"""
    hints: List[str] = []
    joined = "\n".join(errors)
    if "不在可选项里" in joined or "这个模型文件" in joined:
        hints.append(
            "枚举值不对：用 comfy_node_schema 看该字段的 options；"
            "模型文件用 comfy_list_models(query=..., kind=...) 查真实文件名；"
            "图片文件用 comfy_list_input_images 确认真实名字。"
        )
    if "这个节点" in joined:
        hints.append("节点名不存在：先 comfy_node_catalog(query=...) 搜一下正确名字。")
    if "必填输入没连也没给值" in joined:
        hints.append(
            "必填输入没接：要么连一条线（[来源节点ID, 输出序号]），"
            "要么写进 intentional_empty 明确声明留空。"
        )
    if "环" in joined:
        hints.append("图里有环：ComfyUI 是 DAG，采样器输出不能再喂回它自己的输入。")
    if not hints:
        hints.append("按上面的错误逐条改；改完再调一次 comfy_validate_graph 确认。")
    return hints


def format_validation(report: Dict[str, Any], title: str = "图校验没通过") -> str:
    errors = report.get("errors") or []
    total = report.get("errors_total") or len(errors)
    lines = [f"{title}（{total} 个错误）"]
    if total > len(errors):
        lines.append(f"  （只显示前 {len(errors)} 条，修完这些再看剩下的）")
    for item in errors:
        lines.append(f"  · {item}")
    for item in report.get("warnings") or []:
        lines.append(f"  ⚠️ {item}")
    for item in report.get("infos") or []:
        lines.append(f"  ℹ️ {item}")
    stats = report.get("stats") or {}
    if stats:
        lines.append(
            f"统计：{stats.get('nodes')} 节点 / {stats.get('links')} 连线 / "
            f"{stats.get('classes')} 种节点类型"
        )
    for hint in missing_input_hints(errors):
        lines.append(f"👉 {hint}")
    return "\n".join(lines)
