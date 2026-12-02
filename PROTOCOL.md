# ComfyUI MCP 桥接协议

版本 `1.0.0`

这份文档定义 AI 通过 MCP 控制 ComfyUI 生成内容的完整协议：ComfyUI 侧要加哪些节点、
节点语义是什么、控制面 HTTP 接口长什么样、`/mcp` 这一根 URL 上的 JSON-RPC 契约，
以及一张工作流怎么变成模型能直接调的 MCP 工具。

**默认形态是单端口 `/mcp`**（§9）：客户端只填一个 URL，不装 Python、不开新端口。
stdio 形态（`mcp_server.py`）保留给本机开发，两者共用同一份工具定义。

---

## 1. 设计目标

**让模型调工作流，而不是让模型画工作流。**

一个反面做法是：把 ComfyUI 的节点图 JSON 直接暴露给模型，让它自己拼 32 个节点、连
好 link、算对 slot 序号。这条路行不通——图结构复杂、模型容易接错线、每次生成都要
重新生成几十 KB 的 JSON、而且模型根本不知道你装了哪些自定义节点。

本协议的做法是**把工作流当成一个函数**：

```
minimax_h3_ref2v(prompt, ref_image_0, ref_image_1, duration=10.0, seed=..., fast_mode=false) -> video
```

工作流作者（人）在 ComfyUI 里用可视化界面把图连好，然后往图里插几个 `MCP*Input`
节点，标注"这几个位置是参数"。桥接层把这张图编译成一个带 JSON Schema 的 MCP 工具。
模型只看到函数签名，看不到图。

四条设计原则：

| 原则 | 含义 |
| --- | --- |
| **端口即节点** | 参数不是"注入到某个节点的某个字段"这种外部映射表，而是图里一个实体节点。改工作流时端口跟着走，不会失配。 |
| **控制面与执行面分离** | 参数注入、格式转换是纯函数，放在插件的 `/mcp/*` 里；执行只在插件内部这一处收口（单端口形态进程内入队，或回落官方 `/prompt`），因此「图怎么编译」和「活怎么跑」可以各自演进。 |
| **必填就是必填** | 声明为必填的端口，只认本次调用传进来的值，绝不沿用节点上残留的旧值。 |
| **报错要能自愈** | 所有错误消息都写给模型看：缺了哪个参数、当前有哪些可用参数、下一步该调什么。模型能靠错误消息自己改对。 |

---

## 2. 分层结构

两条路径并存，语义一致，传输不同。默认走第一条（单端口）。

**A. 单端口（`/mcp`，生产形态）**

```
┌──────────────────────────────────────────────────────┐
│  AI 客户端（WorkBuddy / Cursor / 自研 ...）            │
└───────────────────────┬──────────────────────────────┘
                        │ MCP over HTTP（JSON-RPC，一根 URL）
┌───────────────────────┴──────────────────────────────┐
│  ComfyUI 进程（:8188）                                 │
│  ┌────────────────────────────────────────────────┐  │
│  │ /mcp  ← http_mcp.py（协议层，不含业务）            │  │
│  │  · initialize / tools/list / tools/call          │  │
│  │  · 产物内联 or 给 URL                             │  │
│  └───────────────────┬────────────────────────────┘  │
│  ┌───────────────────┴────────────────────────────┐  │
│  │ tool_impl.py（17 个工具的实现，全 async）          │  │
│  └───────────────────┬────────────────────────────┘  │
│  ┌───────────────────┴────────────────────────────┐  │
│  │ 控制面 /mcp/*（本插件，纯函数）                    │  │
│  │  · 工作流发现与端口扫描 · UI 图 → API prompt       │  │
│  │  · 参数注入 · 图片上传                            │  │
│  └───────────────────┬────────────────────────────┘  │
│  ┌───────────────────┴────────────────────────────┐  │
│  │ 执行：进程内入队（PromptQueue + validate_prompt）  │  │
│  │      产物：直接读 output/                         │  │
│  └────────────────────────────────────────────────┘  │
│  ┌────────────────────────────────────────────────┐  │
│  │ MCP* 节点（本插件）图里的参数占位              │  │
│  └────────────────────────────────────────────────┘  │
└──────────────────────────────────────────────────────┘
```

**B. stdio（`mcp_server.py`，本机开发形态）**

```
┌──────────────────────────────────────────────────────┐
│  AI 客户端                                            │
└───────────────────────┬──────────────────────────────┘
                        │ MCP（stdio, JSON-RPC）
┌───────────────────────┴──────────────────────────────┐
│  mcp_server.py（独立进程，mcp + httpx）                │
│  · 工作流 → MCP 工具（动态工具列表）                    │
│  · 产物下载 / 图片内联回传                              │
│  · 本地图片自动上传（远程 ComfyUI 时）                   │
└───────────────────────┬──────────────────────────────┘
                        │ HTTP
┌───────────────────────┴──────────────────────────────┐
│  ComfyUI 进程                                          │
│  · 控制面 /mcp/*（纯函数）                              │
│  · 执行面（官方）POST /prompt · GET /history · /view    │
└──────────────────────────────────────────────────────┘
```

**关于「要不要碰 ComfyUI 内部结构」**：A 路径确实碰了——它就在进程里，直接调
`PromptQueue` 和 `execution.validate_prompt`，比 HTTP 自打少一层回环。
代价是内部 API 在版本间变过多次（方法名、`validate_prompt` 签名、队列项是
5 元组还是 6 元组、有没有 `SENSITIVE_EXTRA_DATA_KEYS`），所以代码里全部
**按能力探测而不是按版本号判断**，探测失败回落到官方 `POST /prompt`。

B 路径不碰内部：控制面只做纯数据变换，执行交给官方接口，所以插件升级
ComfyUI 时最稳。两条路都保留，就是为了在「少依赖」和「少踩版本坑」之间能选。

---

## 3. 节点契约

装上插件后，ComfyUI 的 `MCP` 分类下会出现 7 个节点：5 个参数端口节点
（Text / Int / Float / Boolean / Image）+ 1 个工作流入口 `MCPWorkflowInput`
+ 1 个探针 `MCPProbe`。

### 3.1 参数端口节点

五个端口节点共享同一套语义：**节点上的 `name` widget 就是 MCP 工具的参数名**，
调用时传进来的值会写到该节点被指定的那个 widget 上。

| 节点 | 输出类型 | 被注入的 widget | 端口 kind |
| --- | --- | --- | --- |
| `MCPImageInput` | `IMAGE`, `MASK` | `source` | `image` |
| `MCPTextInput` | `STRING` | `value` | `text` |
| `MCPIntInput` | `INT` | `value` | `int` |
| `MCPFloatInput` | `FLOAT` | `value` | `float` |
| `MCPBooleanInput` | `BOOLEAN` | `value` | `boolean` |

公共 widget：

- **`name`** —— 端口名，即模型看到的参数名。同一张工作流里必须唯一，重复直接报错
  而不是静默取其一。留空则该节点被跳过（并产生一条告警）。
- **`description`** —— 参数说明，会原样进入 JSON Schema 的 `description`。
  **这是模型判断该传什么的唯一依据**，值得认真写。
- **`required_port`** —— 是否必填。必填端口会进 JSON Schema 的 `required`，
  且注入时强制校验（见 §5.2）。

类型专属 widget：

- `MCPImageInput.fallback` —— 纯字符串。`source` 为空时的兜底图（ComfyUI `input`
  目录下的文件名或绝对路径）。留着它工作流才能在 ComfyUI 界面里手动点"运行"调试。
  *设计说明：这里刻意用 `STRING` 而不是文件名下拉框（`COMBO`）——下拉框的选项依赖
  运行时文件系统，会带来服务端 combo 校验失败、前端把未知值重置、widget 槽位序号
  不稳定等一连串脆弱点。*
- `MCPIntInput` / `MCPFloatInput` 的 **`minimum` / `maximum`** —— 取值范围。
  两者相等（例如都是 0）视为"不限制"。设了范围会进 JSON Schema 的
  `minimum`/`maximum`，注入时也会夹取。

### 3.2 工作流声明节点 `MCPWorkflowInput`

一张工作流最多一个（多了只有第一个生效并告警）。**没有这个节点的工作流不会被暴露成
MCP 工具**——这是显式开关，避免把界面里所有草稿工作流都变成模型可调的工具。

| widget | 含义 |
| --- | --- |
| `tool_name` | MCP 工具名。会被清洗成 `[a-zA-Z0-9_-]`，超 64 字符截断。 |
| `description` | 工具说明。**模型判断"什么时候该用这张工作流"的唯一依据。** |
| `output_kind` | `auto` / `image` / `video` / `audio` / `text` / `none`，用于提示模型产出形态。 |
| `enabled` | 关掉则该工作流不出现在工具列表里。 |

该节点 `OUTPUT_NODE = True`，执行时输出一行声明文本，本身不参与生成。

---

## 4. 端口扫描

`scan_workflow(workflow, object_info, fallback_tool_name) -> WorkflowSpec`

输入可以是 ComfyUI 界面导出的 **UI 格式**（含 `nodes`/`links`），也可以是
**API 格式**（`{节点ID: {class_type, inputs}}`）。UI 格式会先经过 §6 的转换。

产出 `WorkflowSpec`：

```python
WorkflowSpec(
    api_prompt   = {...},        # 可直接 POST /prompt 的 API prompt
    ports        = [Port, ...],  # 端口表
    tool_name    = "minimax_h3_ref2v",
    description  = "...",
    output_kind  = "video",
    enabled      = True,
    warnings     = [...],        # 非致命问题，会带给调用方
    source_format= "ui",
)
```

端口排序规则：文本端口优先，其余按名字排。这样模型看到的参数表里 `prompt` 在前。

### JSON Schema 生成

`WorkflowSpec.input_schema()` 生成标准 JSON Schema：

- kind → JSON type：`image`/`text` → `string`，`int` → `integer`，
  `float` → `number`，`boolean` → `boolean`
- 图片端口额外带 `"format": "uri-reference"` 和一段来源说明（见 §7）
- 有默认值时写进 `default`，并在 `description` 末尾附 `默认值: ...`
- `required_port=True` 的端口进 `required`
- `additionalProperties: false` —— 参数表是封闭的，模型传错名字会被客户端挡住

---

## 5. 参数注入

`apply_inputs(spec, values, overrides, strict) -> (prompt, notes)`

注入是**纯函数**：深拷贝 `spec.api_prompt` 后在副本上改，不动任何全局状态。
每个并发请求各改自己的副本，参数随任务一起排队，**不存在并发串参数的可能**。
这是"端口即节点"模型最重要的收益。

### 5.1 类型强转

模型传来的值不一定是正确类型（常见：数字传成字符串、布尔传成 `"yes"`）。

| kind | 规则 |
| --- | --- |
| `image` | 列表 → 拼成多行（多行 = 批量输入）；其余 `str()` |
| `text` | 列表 → 换行拼接；其余 `str()` |
| `boolean` | 字符串按 `1/true/yes/on/是` 判真；其余 `bool()` |
| `int` | `int(round(float(v)))`，然后按 `minimum`/`maximum` 夹取 |
| `float` | `float(v)`，然后夹取 |

`int`/`float` 转换失败抛 `PortError`，消息里带端口名和收到的原值。

### 5.2 必填校验语义（重要）

必填端口**只认本次传进来的值**。以下三种都算"没给"：

- 键不存在
- 值是 `None`
- 值是空白字符串 / 空列表 / 空字典

注意 `False` 和 `0` **是有效值**，不算空。

**为什么不沿用节点上的旧值：** 工作流保存时，`MCPTextInput` 的 `value` 里往往还留着
上次调试的提示词，`MCPImageInput` 的 `fallback` 里留着上次的图。如果模型漏传 `prompt`
就自动沿用旧值，结果是**静默生成一个看起来正常、参数却全错的产物**——这是最难排查的
一类失败。所以必填端口宁可报错。

报错消息会额外指出哪些端口有残留旧值，并提示"不想每次都传就把 `required_port` 取消勾选"。

非必填的**标量**端口（int/float/bool/text）行为相反：传 `None` 表示"不覆盖，用节点上的
默认值"；传空字符串则**照样写入**（空的负面提示词是合法需求，不能被旧值顶回来）。

### 5.2.1 可选图片端口：不传 = 摘掉支路

非必填的**图片**端口，只要有"没给"（键不存在 / `None` / 空串 / 空列表），就把那条支路
从图里摘掉：断开所有指向该端口节点的连线，并把端口节点本身删掉。

理由很实际：参考图这类输入，「少一张」和「给一张空白图」是两种完全不同的语义。

- 摘掉 → 下游 Autogrow 输入组（`ref_images.ref_image_N`）少一个条目，模型只按实际给出的
  参考图做条件；
- 塞一张 1×1 或全黑图 → 那也是一张"参考图"，会进 tokenizer、进每一层采样，
  既污染条件又拖慢速度。

实现见 `ports._prune_branch()`。编译时可传 `prune_optional: false` 退回老行为
（保留节点、让 `source` 留空，通常紧接着就会因为"没有可用图片"执行失败）。

摘除动作会写进 `notes`，例如：
`可选端口 'ref_image_5' 没传值，已把这条参考支路从图里摘掉（断开 1 处连线）`。

### 5.3 override 逃生通道

`overrides` 能改任意节点的任意输入，用于工作流里没设成端口的参数：

```json
{
  "115.megapixels": 1.0,
  "Int (Full).value": 28,
  "136.ref_images.ref_image_8": ["137", 0]
}
```

键格式为 `<节点ID或节点标题>.<输入名>`。按标题匹配时会命中所有同名标题的节点。

**解析要点：** 输入名自身可能带点号（动态输入组，见 §6.2），所以不能用
`rsplit(".", 1)`。实现是从左往右找第一个能匹配上节点的前缀，剩下整段都算输入名。

打不中目标时 `strict=True` 报错、`strict=False` 记 notes——静默无效的 override
比报错危险得多。

### 5.4 `strict`

- `True`（默认）：未知端口名、缺必填端口、override 未命中 → 抛 `PortError`
- `False`：以上都只写进 `notes` 返回，继续执行

`strict=False` 用于"先跑起来看看"的调试场景，正式调用一律 `strict=True`。

---

## 6. UI 格式 → API 格式转换

ComfyUI 界面导出的工作流是**图结构**（`nodes` + `links`），而 `/prompt` 要的是
**扁平字典**。转换规则如下——这部分踩过的坑最多。

### 6.1 基本映射

```
{节点ID: {"class_type": 类型, "inputs": {...}, "_meta": {"title": 标题}}}
```

widget 值按 `object_info` 里的输入顺序对位填入；连线输入写成 `["源节点ID", 输出槽位]`。

### 6.2 动态输入组用扁平点路径键（ComfyUI 0.33+ Autogrow）

新版 ComfyUI 的动态输入组（例如 MiniMax 的 8 个参考图输入）在 API 格式里
**必须**写成扁平的点路径键：

```json
"inputs": {
  "ref_images.ref_image_0": ["137", 0],
  "ref_images.ref_image_1": ["139", 0],
  "values.a": 1024
}
```

**不能**嵌套成 `{"ref_images": {"ref_image_0": ...}}`，也**不能**写成下划线式
`ref_images_ref_image_0`。节点定义里 `name` 字段的值直接就是 API 键。

### 6.3 widget 提升为插槽

界面上把一个 widget 拖成输入插槽后（例如把 `RandomNoise.noise_seed` 接到外部节点），
该输入在 API 格式里从字面值变成连线引用 `["节点ID", 槽位]`，且不再占用
`widgets_values` 的位置。转换器需要按 `object_info` 对齐剩余 widget 的顺序。

### 6.4 节点 mode

| mode | 含义 | 转换处理 |
| --- | --- | --- |
| 0 | always | 正常输出 |
| 2 | mute / never | 从 prompt 中移除；下游引用它的输入被断开 |
| 4 | bypass | 不输出该节点，**按类型把输入透传给输出**（找同类型的输入接上），实现"绕过" |

### 6.5 纯前端虚拟节点

以下节点只存在于界面，不进 API prompt：

- `Reroute` / `RerouteNode` —— 递归向上解析到真实源节点
- `Note` / `MarkdownNote` —— 直接丢弃
- 旧版 `PrimitiveNode` —— 塌缩成字面值，写进所有下游引用它的输入

---

## 7. 图片来源解析

`MCPImageInput.source` 接受多种形态，**由 ComfyUI 侧解析**（不是 MCP 服务器侧）：

| 形态 | 例子 |
| --- | --- |
| data URI | `data:image/png;base64,iVBORw0...` |
| http(s) URL | `https://example.com/a.png` |
| 绝对路径 | `D:/refs/char.png`（运行 ComfyUI 那台机器上的路径） |
| input 目录文件名 | `char_sheet.png`、`mcp_inputs/a.png` |
| 裸 base64 | `iVBORw0KGgo...` |
| `file://` URI | `file:///D:/refs/a.png` |

多行 = 批量输入，会拼成一个 batch（要求各图尺寸一致）。

安全约束：input 目录相对路径解析后会校验是否越界，防目录穿越。

`IS_CHANGED` 用来源指纹计算，保证换图会触发重新执行、同图能命中缓存。

---

## 8. 控制面 HTTP 接口

所有响应都是 JSON，统一带 `ok` 字段。失败时 `{"ok": false, "error": "..."}`。

### `GET /mcp/ping`
存活探测。→ `{"ok": true, "pong": true, "version": "1.0.0"}`

### `GET /mcp/info`
能力与配置自述：端口节点类型表、工作流搜索路径、可写目录、capabilities 列表。

### `GET /mcp/workflows?all=0`
列出所有工作流及其完整规格（端口表 + JSON Schema）。
默认只返回**有 `MCPWorkflowInput` 且 enabled** 的；`all=1` 连不合格的也列出（排查用）。

```json
{
  "ok": true,
  "workflows": [{
    "workflow": "MiniMax_H3_mcp",
    "tool_name": "minimax_h3_ref2v",
    "description": "...",
    "output_kind": "video",
    "ports": [{"name": "prompt", "kind": "text", "required": true, ...}],
    "input_schema": {...},
    "has_manifest": true
  }],
  "problems": [{"workflow": "broken", "error": "端口名重复: ..."}]
}
```

单张工作流坏掉不会连带整个列表失败，坏的进 `problems`。

### `GET /mcp/workflows/{name}?prompt=0`
单张工作流的规格。`prompt=1` 附带编译出的 API prompt（深度调试用）。

### `POST /mcp/workflows`
**"网络传入工作流"的入口。** 把一整张工作流 JSON 注册进 ComfyUI，注册后立刻成为
一个新的 MCP 工具。

```json
{"workflow": {...} | "…JSON字符串…", "name": "my_flow", "overwrite": false}
```

注册前会先跑一遍端口扫描，校验不通过就拒绝落盘。同名已存在且未传 `overwrite`
返回 409。

### `DELETE /mcp/workflows/{name}`
只允许删可写目录（`mcp_workflows/`）里的工作流；界面保存的工作流返回 403 拒绝。

### `POST /mcp/compile`
**核心接口。** 工作流 + 参数 → 可直接 POST 给 `/prompt` 的 API prompt。

```json
{"workflow": "名称|路径|内联JSON|内联对象", "inputs": {...}, "overrides": {...}, "strict": true, "prune_optional": true}
```
→ `{"ok": true, "prompt": {...}, "notes": [...], "warnings": [...], "output_kind": "video"}`

`prune_optional`（默认 `true`）控制"可选图片端口不传值时是否摘掉支路"，见 §5.2.1。

### `POST /mcp/upload`
把 base64 / URL 图片存进 ComfyUI `input` 目录，返回可复用的文件名。

### `GET /mcp/input-images?prefix=&limit=`
列出 `input` 目录里已有的图片。

### `POST /mcp/run`
便捷接口：编译 + 入队（可选等待完成）。**MCP 服务器默认不走这里**，它用
`/mcp/compile` + 官方 `/prompt`。这个接口主要方便 `curl` 一把梭测试。
内部用到了 ComfyUI 排队结构，因此对 `validate_prompt` 做了签名自适应，
失败时提示改用 compile 路线。

### `GET /mcp/result/{prompt_id}`
查任务状态与产物列表。

---

## 9. MCP 端点 `/mcp`（单端口形态）

§8 那套 `/mcp/*` 是**本项目自己的 REST**，AI 客户端不认。真正对客户端说 MCP 的
是同一个路径前缀下的 `/mcp` 本身 —— 一根 URL，一套 JSON-RPC，走 ComfyUI 自己的端口。

### 9.1 为什么是这个形态

真实部署里，能连到 ComfyUI 的往往只有它自己的 HTTP 端口：开不了第二个监听端口，
也没法在客户端机器上跑 Python 进程。所以 MCP 必须**寄生在 ComfyUI 的端口上**，
而不是在旁边起个 stdio 子进程。

MCP 官方 SDK 的 `streamable_http` 是 ASGI 应用（`Starlette`），ComfyUI 是 `aiohttp`，
两者跑不到一个循环里。所以这里**手写协议层**：MCP Streamable HTTP 的本质就是
JSON-RPC 2.0 over HTTP，方法集也不大，自己实现比架一层 ASGI 适配器更省事、
也更好排错。

### 9.2 传输契约

| 项 | 约定 |
|---|---|
| 路径 | `/mcp`（POST / GET / DELETE 三个方法） |
| 请求头 | `content-type: application/json`，`accept: application/json, text/event-stream` |
| 会话头 | 响应带 `Mcp-Session-Id`，后续请求带上它 |
| 响应体 | 一律 `application/json`，**不推 SSE 流** |
| 通知（无 `id`） | **202 + 空 body**（不能返回 JSON，否则客户端认为多了一条消息） |
| batch（数组） | 回数组，**顺序与请求一致**，逐个元素处理 |
| 空 batch | `-32600` |

`accept` 里那个 `text/event-stream` 是为了兼容客户端硬编码的 MCP 请求头；
服务端不实现 SSE，也不用 `id:`/`event:` 帧。客户端要是坚持等流，它会在
第一次 `content-type: application/json` 响应时死心 —— 主流客户端都支持。

### 9.3 方法集

| 方法 | 行为 |
|---|---|
| `initialize` | 协商 `protocolVersion`，回 `capabilities.tools`、`serverInfo`、`instructions` |
| `notifications/initialized` | 202 空 body，登记会话 |
| `ping` | 回空 result |
| `tools/list` | 17 个内置工具 + 每张合格工作流各一个 |
| `tools/call` | 先查内置分发器，查不到再当工作流工具（转发成 `comfy_run_workflow`） |
| `resources/list`、`prompts/list` | 回空列表（本服务不提供这两种原语，但客户端会问） |
| 其它 | `-32601 Method not found` |

版本协商：`PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")`。
客户端要的版本在列表里就照给；**要的是没见过的版本时降级到最新**，不报错 ——
MCP 允许这样，报错只会让新客户端直接连不上。

### 9.3.1 工作流工具怎么分发（一个真踩过的坑）

工作流工具（如 `minimax_h3_ref2v`）**不是独立的 handler**，它就是
`comfy_run_workflow` + 一个固定的 workflow 文件名。所以 `tools/call` 的查找顺序是：

1. 先查 `tool_impl.DISPATCH`（17 个内置）
2. 查不到 → 查工作流索引（`_workflow_index()`，工具名 → workflow 文件名）
3. 都没有 → `isError=true`，并在文案里列出当前可用的工作流工具

**列表和分发必须读同一份索引。** 曾经 `tools/list` 单独扫一遍、`tools/call` 只查内置，
结果就是「列得出来、调不动」——前面八项验收全绿也发现不了，因为没人真调过工作流工具。
现在两处共用 `_workflow_index()`，`tools/e2e_http_mcp.py --workflow <名字>` 专门验这条。

转发时有两个细节：端口参数要装进 `inputs`（平铺在顶层会被 `run_workflow` 静默丢掉），
`wait`/`timeout` 不属于端口、不能混进 `inputs`。

工作流工具的 schema 在 HTTP 形态下比 stdio 多两个参数：

| 参数 | 默认 | 为什么要加 |
|---|---|---|
| `wait` | `true` | 单端口不推进度，长任务必须能「先拿 prompt_id 再 `comfy_wait` 续等」，否则必撞客户端自己的工具超时 |
| `timeout` | 900 | 同上，给模型一个显式上限 |

### 9.4 错误分两层，别混

这是最容易做错的地方：

| 情况 | 回什么 | 为什么 |
|---|---|---|
| JSON 解析失败 | `-32700` | 协议层错 |
| `jsonrpc` 不是 `"2.0"` / 缺 `method` | `-32600` | 协议层错 |
| 方法不认识 | `-32601` | 协议层错 |
| 参数不是对象、缺必填 | `-32602` | 协议层错 |
| **工具内部失败**（ComfyUI 报错、模型文件不存在、图连不上） | `result.isError = true` + 文本说明 | **业务层错** |

工具失败**必须**走 `isError`，不能回 JSON-RPC error：后者会被客户端当成
「这条连接有问题」，模型看不到内容，也学不到「换个模型名再试」。
`isError` 的文本是给模型读的，要写清「什么错了 + 接下来该查什么」。

对应实现里 `_handle_message()` 的一条铁律：**先取 `id`，再进 try**。
所有校验都在 try 内失败成 error 对象，不冒泡成 aiohttp 的 500 HTML 页 ——
客户端收到 HTML 只会报「invalid JSON response」，把真实原因全遮住。

### 9.5 产物怎么回

`tools/call` 的 `result.content` 是块数组，本服务产出两种：

| 块类型 | 何时 |
|---|---|
| `{"type":"text","text":"..."}` | 永远有。人/模型都读的摘要：耗时、参数回显、产物清单 |
| `{"type":"image","data":"<base64>","mimeType":"image/png"}` | 图片/音频，且**满足内联条件**时 |
| 文本里给绝对 URL | 视频，或超过内联阈值/张数时 |

内联条件（三者同时满足）：

```python
kind in ("image", "audio")                    # 视频不内联
and len(raw) <= INLINE_MAX_BYTES              # 默认 1MB
and inlined < INLINE_MAX_COUNT                # 默认 4 张
```

阈值比 stdio 形态小（1MB vs 4MB），因为 base64 会把体积撑大约 1.33 倍，
单端口下整个响应体是同步解析的，太大客户端会卡。

URL 形态给的是**绝对地址**（`http://host:8188/view?...`），客户端自己下；
只给相对路径的话，客户端拼不出正确 host。

### 9.6 GET 与 DELETE

- `GET /mcp` → 200，自述：`{"name","version","protocolVersion","transport":"streamable-http","tools":N,"note"}`。
  这不是 MCP 规范要求的，是用来给人 `curl` 一眼确认「端点活着、认哪些版本、有几个工具」。
- `DELETE /mcp` → 200，`{"ok":true,"closed":<bool>}`，丢掉会话。未知 session 也回 200，不报错。

会话表只记「版本 + 最后活跃时间」，**不做鉴权**。安全边界靠 ComfyUI 自己的
监听地址（默认只听 127.0.0.1，要对外请自己在前面加反代和认证）。

### 9.7 与 stdio 形态的差异

| | `/mcp`（单端口） | `mcp_server.py`（stdio） |
|---|---|---|
| 工具定义 | `tool_specs.py` | `tool_specs.py`（**同一份**） |
| 工具实现 | `tool_impl.py`（进程内调） | 调控制面 REST + 官方接口 |
| 产物取法 | 直接 `open()` 读 `output/` | `GET /view` 下载到本地目录 |
| 内联阈值 | 1MB / 4 张 | 4MB / 4 张 |
| 视频首帧海报 | 不做 | 有 `ffmpeg` 时抽 |
| 进度 | **不主动推**。长任务卡住时把「当前节点 x/y」写进返回文本；要主动看就调 `comfy_queue_status` | 通过 MCP progress 通知实时推 |
| 依赖 | 无（ComfyUI 自带的 aiohttp） | `mcp` + `httpx` |

进度这一条是**真实差异**：HTTP 形态不推 SSE，就没法像 stdio 那样把进度当通知
发出去。补偿手段是 `comfy_wait` 等待过程中把快照写进文案，以及客户端自己
轮询 `comfy_queue_status`。对生成动辄十几分钟的场景，模型看到「节点 12/30」
比干等要好，但别指望它像 stdio 那样秒级刷新。

能力语义一致，差别只在传输和取产物的路径。**新增工具要两边都加**：
先在 `tool_specs.py` 写 schema，再到 `tool_impl.py` 写 handler，
stdio 版会自动跟着走（它也从 `tool_specs.py` 读）。

---

## 10. MCP 工具映射

### 10.1 动态工作流工具

每张合格工作流 → 一个 MCP 工具：

| 工作流侧 | MCP 工具侧 |
| --- | --- |
| `MCPWorkflowInput.tool_name` | 工具名（清洗成 `[a-zA-Z0-9_-]`，截断 64） |
| `MCPWorkflowInput.description` | 工具说明（+ 自动附加产出类型提示） |
| 端口表 | `inputSchema` |

工具名冲突时自动加 `_2`、`_3` 后缀。工作流列表带 10 秒 TTL 缓存；
注册/删除工作流后强制刷新并发 `notifications/tools/list_changed`。

> **两套名字都认**：工具名来自 `MCPWorkflowInput.tool_name`（如 `minimax_h3_ref2v`），
> 工作流名来自文件名（如 `MiniMax_H3_mcp`），两者通常不同。
> `/mcp/compile`、`/mcp/run`、`/mcp/workflows/{name}` 和 MCP 侧的
> `comfy_run_workflow(workflow=...)` 先用文件名匹配，再回退到「读一遍 JSON 看
> `MCPWorkflowInput.tool_name`」，所以传哪个都能解析；报错时两个名字都会列出来。

调用流程：

```
准备参数（本地图片按需上传）
  → POST /mcp/compile（strict=true）
  → POST /prompt
  → 轮询 GET /history/{prompt_id}
  → GET /view 取产物 → 落盘 + 图片内联
```

### 10.2 内置工具

| 工具 | 用途 |
| --- | --- |
| `comfy_list_workflows` | 列出工作流和参数表（排查"工具怎么没出现"） |
| `comfy_describe_workflow` | 单张工作流详情 |
| `comfy_register_workflow` | 网络传入一整张工作流，立刻变成新工具 |
| `comfy_delete_workflow` | 删除动态注册的工作流 |
| `comfy_upload_image` | 上传图片到 input 目录 |
| `comfy_list_input_images` | 列出已有素材 |
| `comfy_run_workflow` | 通用逃生通道，支持 `overrides` |
| `comfy_result` | 按 `prompt_id` 非阻塞看一眼结果 |
| `comfy_wait` | 阻塞等一个已提交任务并取产物（长任务分段等待） |
| `comfy_queue_status` | 队列状态 |
| `comfy_interrupt` | 中断当前任务 |
| `comfy_refresh_tools` | 强制刷新工具列表 |

连不上 ComfyUI 时会额外出现 `comfy_connection_problem` 工具，调用它返回诊断和排查
建议；此时内置工具仍然保留（不会因为连接失败就整个工具列表变空），
工作流工具则沿用上一次的缓存而不是被抹掉。

### 10.3 产物回传

| 产物类型 | 处理 |
| --- | --- |
| 图片 | 下载落盘 + **内联成 `ImageContent` 返回给模型看**（默认最多 4 张、单张 ≤ 4MB） |
| 视频 | 下载落盘 + 返回路径/链接，并用 `ffmpeg` 抽首帧内联（`COMFY_MCP_VIDEO_POSTER=1`）。找不到可用的 ffmpeg 时不静默：结果文本里会明确写「没抽出首帧封面」并说明怎么修 |
| 音频 / 其他 | 下载落盘，返回本地路径 + 在线 `view` 链接 |

落盘名格式 `{prompt_id前8位}_{子目录}_{原文件名}`，避免不同任务互相覆盖，
同时剥掉路径分隔符防目录穿越。

**图片内联是关键设计**：模型能真的"看到"自己生成的图，才能判断要不要调参数重试。
视频同理——抽一帧当封面，模型才有依据判断"画面对不对"，否则它只能拿到一个 mp4 路径。

### 10.4 本地图片自动上传

MCP 服务器和 ComfyUI 可能不在同一台机器上。此时模型给的本地路径对 ComfyUI 毫无意义。

`COMFY_MCP_UPLOAD_LOCAL` 控制策略：

- `auto`（默认）—— 仅当 `COMFY_URL` 指向非本机地址时，把存在的本地文件读出来
  转 data URI 上传，参数替换为返回的文件名
- `always` / `never` —— 强制开关

判定"本地文件"的条件是保守的：非 URL/data URI/多行、且 `os.path.isfile()` 为真。

### 10.5 长任务：进度、超时、续等

视频生成动辄 3-10 分钟，而 MCP 客户端自带的工具调用超时通常只有几分钟，
所以「一次调用把结果等回来」并不可靠。这里的策略是**把"还在跑"和"失败"彻底分开**：

1. **进度**：等待期间每 5 秒调一次 `session.report_progress(elapsed, limit, msg)`，
   `progress` 是已等待秒数，`total` 是**本次等待的上限**（`comfy_wait` 取 `timeout`，
   其余取 `COMFY_MCP_TIMEOUT`），`msg` 形如
   `已等待 120 秒 / 上限 900 秒 · 正在执行` / `排队中，前面还有 1 个任务`。
   给 `total` 而不是 `None`，客户端才画得出进度条；否则只能干转圈。
   客户端没申请进度 token 时该调用是 no-op，不会报错。
2. **超时不算失败**：撞上 `COMFY_MCP_TIMEOUT` 时**不抛错**，返回
   `⏳ … prompt_id=xxx` 并提示用 `comfy_wait` 续等。任务还在 GPU 上跑，
   重提交会白算一遍——这是最容易踩的坑。
3. **分段等待**：`comfy_run_workflow(wait=false)` 先拿 `prompt_id`，
   再 `comfy_wait(prompt_id, timeout)` 多次短等，彻底避开客户端超时。
4. **不重复提交**：`comfy_result` 只看不提交，`comfy_wait` 用同一个 `prompt_id` 续等。

---

## 11. 并发与安全

- **参数注入无共享状态**：每次调用深拷贝 prompt，参数随任务副本走。
- **控制面不改执行状态**：`/mcp/*` 里除注册/删除工作流外全是只读或纯函数。
- **删除受限**：只能删可写目录里的工作流，界面保存的动不了。
- **路径约束**：input 目录相对路径与产物落盘名都做了目录穿越防护。
- **日志不污染 stdio**：MCP 走 stdout，所有日志强制写 stderr。

## 12. 版本兼容

- **MCP SDK**：同时支持 1.x（`@server.list_tools()` 装饰器）和 2.x
  （构造函数 `on_list_tools` / `on_call_tool`），启动时按 `Server.__init__`
  签名自动选择。
- **ComfyUI**：控制面只依赖 `NODE_CLASS_MAPPINGS`、`folder_paths` 和 aiohttp
  路由注册这几个长期稳定的点；执行走官方 HTTP 接口。
  `POST /mcp/run` 是唯一碰内部结构的地方，且做了降级。
- **节点元信息**：UI 格式工作流若只带位置化 `widgets_values`（没有 `widgets_values_named`），
  参数名只能靠 `object_info` 还原。ComfyUI 0.3x 起大量内置节点改成了
  `io.ComfyNode` 架构，没有 `INPUT_TYPES()`，所以 `build_object_info()` 会优先走
  `GET_NODE_INFO_V1()` 拿 V1 结构，传统节点仍读 `INPUT_TYPES()`——
  漏掉这条分支的表现是"编译不报错，但整块参数悄悄变回默认值"。
