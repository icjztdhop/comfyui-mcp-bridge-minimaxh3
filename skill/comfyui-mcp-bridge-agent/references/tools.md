# 工具手册

17 个内置工具 + 每张合格工作流各一个（有 `minimax_h3_ref2v` 时共 18 个）。
**按组查，不要通读**——先看「我要干什么」那一组。

返回形式有两种：JSON 对象，或多行文本（成功/失败摘要）。标了 **JSON** 的可直接解析字段，
标了 **文本** 的直接给人读。不要假设所有工具都返回 JSON。

> **两种传输，同一份工具表。** 客户端可能连的是 ComfyUI 的 `/mcp`（HTTP 单端口），
> 也可能连的是本地 `mcp_server.py`（stdio）。工具名、参数、返回形状**完全一致**，
> 所以本手册不需要分母版。差异只有三处：
> - `comfy_connection_problem` 只在 stdio 形态存在（HTTP 形态连不上就是个空列表）
> - 图片内联上限：HTTP 是 1MB，stdio 是 4MB。图片再大就只给 URL
> - 工作流工具在 HTTP 形态下多两个参数 `wait` / `timeout`（见下面「工作流工具」一段）

---

## 组 1 · 先看环境有什么

### `comfy_list_workflows`
列出所有可被当成工具的工作流及参数表。**排查"工具怎么没出现"和"参数叫什么"时用。**

| 参数 | 类型 | 说明 |
|---|---|---|
| `include_all` | bool，默认 false | 连没配 `MCPWorkflowInput`、被禁用的也列出来 |

返回 **JSON**：每项含工具名、工作流文件名、参数端口表（名字/类型/是否必填/默认值）。

> 工具名和文件名**不同名**是正常的（`minimax_h3_ref2v` ↔ `MiniMax_H3_mcp`）。
> `comfy_run_workflow` / `comfy_describe_workflow` 两个都认。

### `comfy_describe_workflow`
看一张工作流的完整端口表 + JSON Schema + 告警。

| 参数 | 说明 |
|---|---|
| `workflow`（必填） | 工作流名，工具名或文件名都行 |
| `include_prompt` | true 时顺便返回编译出来的 API prompt，深挖参数注入时用 |

### `comfy_refresh_tools`
重新扫描。**在 ComfyUI 里新存了工作流之后必须调**，否则工具列表还是旧的。无参数。

### `comfy_connection_problem`（条件出现，仅 stdio）
只在**连不上 ComfyUI** 时出现在工具列表最前面。调它拿诊断原因和排查建议。

> 它一出现就说明工作流工具全部没加载。此时不要尝试任何生成。
> HTTP 形态没有这个工具：那种情况下你连 `tools/list` 都拿不到（详见
> [`troubleshooting.md`](troubleshooting.md) §「MCP 没接上」）。

---

## 组 2 · 跑现成工作流

排序：工作流自带的专属工具（如 `minimax_h3_ref2v`）→ `comfy_run_workflow` → 路径 B。

### 工作流工具（`minimax_h3_ref2v` 这类）

每张合格工作流就是自己的工具，参数是它图里声明的端口（用
`comfy_describe_workflow` 或直接看 `tools/list` 的 schema）。

HTTP 形态下它**多两个参数**，因为它们不属于图里的端口：

| 参数 | 默认 | 什么时候用 |
|---|---|---|
| `wait` | `true` | 生成超过一分钟就传 `false`：立刻拿 `prompt_id`，再用 `comfy_wait` 接着等。单端口形态不推进度，硬等会撞客户端自己的工具超时 |
| `timeout` | 900 | 想给这次等待设个显式上限 |

调一个不存在的工作流工具时，错误文案里会列出当前可用的名字——照着改，别猜。

### `comfy_run_workflow`
通用逃生通道。按名跑任意工作流，能用 `overrides` 改**没暴露成端口**的任意节点参数。

| 参数 | 说明 |
|---|---|
| `workflow`（必填） | 工作流名，或内联工作流 JSON 字符串（以 `{` 开头） |
| `inputs` | `{端口名: 值}`，走命名端口 |
| `overrides` | `{"节点ID.输入名": 值}` 或 `{"节点标题.输入名": 值}`，如 `"115.megapixels"`、`"Int (Full).value"` |
| `wait` | false → 提交完立刻返回 `prompt_id` |
| `timeout` | 本次等待上限（秒） |

`overrides` 的典型用途：同一张工作流换一个更省显存的 VAE / 换采样器，不必改图。
键的两种写法优先用**节点 ID**（标题会重名）。找不到键会报错并列出可用键。

### `comfy_result`
按 `prompt_id` **非阻塞**看一眼。任务没完就返回"还在跑"。等待超时后用它继续拿结果。

### `comfy_wait`
按 `prompt_id` **阻塞**等到出结果并取产物。视频这类几分钟的任务，
配合 `wait=false` 提交 + 反复 `comfy_wait` 比一次性长等更稳（能绕开客户端工具超时）。

| 参数 | 说明 |
|---|---|
| `prompt_id`（必填） | |
| `timeout` | 本次上限，默认取 `COMFY_MCP_TIMEOUT`（900 秒） |

> **超时不等于失败。** 拿到 `prompt_id` 就还有救。重新提交会让 GPU 白算一遍并堵住队列。

### `comfy_queue_status` / `comfy_interrupt`
无参数。前者看正在跑什么、排了几个；后者中断当前任务。
`comfy_queue_status` 也是**最好的连通性探针**——比任何别的调用都便宜。

---

## 组 3 · 素材

### `comfy_upload_image`
把图存进 ComfyUI 的 input 目录，返回可复用文件名。

| 参数 | 说明 |
|---|---|
| `source`（必填） | http(s) URL / data URI / 裸 base64 |
| `filename` | 建议名 |
| `subfolder` | 默认 `mcp_inputs` |

> **多数时候不需要它。** 图片端口本身直接吃 URL / data URI / 绝对路径 / 文件名。
> 只有"同一张图反复用、想省流量"或"要跨机器复用"时才先上传。

### `comfy_list_input_images`
列 input 目录已有图片（`prefix` 过滤，`limit` 默认 200）。复用旧素材时先看一眼，省一次上传。

---

## 组 4 · 动态编排（当字典查）

1200+ 节点，`/object_info` 有 1.9MB。**绝对不能通读**，只能按需查。

### `comfy_node_catalog` — 查
| 参数 | 说明 |
|---|---|
| `query` | 按名字/显示名/分类/描述搜关键词 |
| `accepts` | 它能接受什么类型，如 `IMAGE`（"我要把 IMAGE 喂给谁"） |
| `produces` | 它能产出什么类型，如 `LATENT` |
| `category` | 分类前缀，如 `sampling` / `loaders` |
| `limit` / `offset` | 分页，默认 30，上限 200 |
| `include_deprecated` | 连废弃节点一起列 |

返回 **JSON**：`{"匹配总数": N, "本页": "1-30（共 30 条）", "nodes": [...]}`，
还有 `翻页` 提示（用 `offset` 看下一页）或 `建议`（没匹配到时怎么换找法）。

**两个方向都要会用**：
- 从"我要什么"出发 → `produces="IMAGE"`
- 从"我手上有什么"出发 → `accepts="IMAGE"`

### `comfy_node_schema` — 详
`class`（必填），节点类型名。返回 **JSON**：每个输入的类型、能否直接填值、默认值、
枚举可选项，以及 `outputs[].index`。

三个字段最关键：
- `must_connect`：这些输入不连线就报错
- `outputs[].index`：连线要写 `[id, index]`，**从 0 开始**
- `model_kind` / `model_files_total`：这个输入要的是哪一类模型、这类一共几个文件

### `comfy_list_models` — 模型清单
| 参数 | 说明 |
|---|---|
| `query` | 文件名子串，如 `minimax` / `fp8` |
| `kind` | 只看某目录：`loras` / `vae` / `diffusion_models` / `text_encoders` / `checkpoints` |
| `include_empty` | 把"整类都没装"的空目录也列出来 |
| `limit` | 每类最多列几个，默认 40 |

返回 **JSON**：`{"来源": "...", "用途": {...}, "模型": {目录: {files, files_total, inputs, nodes}}}`。

- `用途` 告诉你某类文件能填在哪些输入（`unet_name` / `lora_name`…）、哪些节点在用
- 同一个文件可能被很多输入复用（`lora_1_name`…`lora_50_name`），所以按**用途**列，不按节点

> `/object_info` 里模型文件和普通枚举长得一模一样（都是 COMBO）。
> 判定靠"选项里有 `.safetensors` / `.ckpt` / `.gguf` 后缀"，再用 `/models/<目录>` 的真实文件表反查目录。
> 所以输入名叫 `model` / `stage_a` / `lora_7_name` 的时候，**靠名字根本猜不出是哪类**——必须查。

### `comfy_validate_graph` — 提交前必做
| 参数 | 说明 |
|---|---|
| `graph`（必填） | `{节点ID: {class_type, inputs}}` |
| `intentional_empty` | 声明"故意留空"的必填输入，`["5.negative"]` |

**零 GPU 消耗**。检查：节点存在性、连线引用与输出序号、类型匹配、必填缺失、
枚举合法性、环、接不到输出的死分支。

返回 **文本**（不是 JSON）：
- 通过 → `✅ 校验通过：24 节点 / 31 连线 / 12 种节点，输出节点 1` + 会加载的模型 + 警告/提示
- 不通过 → 抛错，带逐条错误清单和修改建议

### `comfy_run_graph` — 跑你连的图
| 参数 | 说明 |
|---|---|
| `graph` | `{节点ID: {class_type, inputs}}`，也可传 JSON 字符串 |
| `prompt_id` | **续等**一个已提交的图（超时后用），此时不用给 `graph` |
| `intentional_empty` | 同 validate |
| `wait` | false → 立刻返回 `prompt_id` |
| `timeout` | 本次上限（秒），默认取 `COMFY_MCP_TIMEOUT` |
| `force` | 校验不过也强行提交（只建议调试） |
| `save_as` / `tool_name` / `description` / `overwrite` | 顺手存成工作流并注册成新工具 |

行为：
1. 先自动校验，不过直接返回错误清单
2. 提交后**每秒**一条进度：`已等待 43 秒 / 上限 480 秒 · 节点 125 SamplerCustomAdvanced 8/20（40%）`
3. `MCPProbe` 节点的值原样带回（文本 + 图像快照）
4. 成功/失败都回显**这次用了什么模型、什么参数**：

```
模型：diffusion_models=minimax_h3_ref2va_pruned_int8_convrot.safetensors · vae=...
参数：11.noise_seed=83914 · 10.steps=8 · 5.length ←6 ComfyMathExpression(value=0.25, expression='max(5, round(a * 24)) …')
```

5. 失败返回诊断包：ComfyUI 原始报错 + traceback + **本次生成开始后**的日志增量
   （不是整个 log 文件）+ ComfyUI/Python/PyTorch 版本 + 显卡型号与显存 + 启动参数

---

## 组 5 · 注册 / 删除工作流

### `comfy_register_workflow`
把一整张工作流 JSON 通过网络注册成新工具。

| 参数 | 说明 |
|---|---|
| `workflow_json`（必填） | 完整 JSON 字符串。UI 格式和 API 格式都支持 |
| `name` | 存盘名，默认取 `MCPWorkflowInput.tool_name` |
| `overwrite` | 同名覆盖 |

工作流里必须有 `MCPWorkflowInput` 节点定义工具名和说明，参数用 `MCP*Input` 节点声明。
**写成 `comfy_run_graph(graph, save_as=..., tool_name=...)` 通常更省事**——它跑通才存，不会存一张没验证过的图。

### `comfy_delete_workflow`
`name`（必填）。只能删动态注册的（可写目录里的），界面保存的删不了。

---

## 附带：7 个节点

| 节点 | 用途 |
|---|---|
| `MCPWorkflowInput` | 工作流入口，填 `tool_name` / `description` / `output_kind` |
| `MCPImageInput` | 图片参数端口 |
| `MCPTextInput` | 文本参数端口 |
| `MCPIntInput` / `MCPFloatInput` / `MCPBooleanInput` | 数值/开关参数端口 |
| `MCPProbe` | 探针：把流经的值 dump 成快照并登记到 `/history` |

参数端口的 `name` 字段**就是** MCP 工具里的参数名，同图内必须唯一。
