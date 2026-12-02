# 动态编排：Agent 现场搭图

> 状态：设计稿（探针、进度、日志三项已实测验证，未实现 MCP 侧工具）
> 目标仓库：`icjztdhop/comfyui-mcp-bridge-minimaxh3`

## 1. 要解决什么

现在的模型是**「一张事先搭好的工作流 = 一个工具」**：人在 ComfyUI 界面里连线、
插 `MCP*Input` 节点声明端口，MCP 侧扫描出 JSON Schema 暴露给模型。模型只能在
这张图上填参数，`overrides` 能改节点值但不能改拓扑。

要变成**「Agent 按需求现场搭图」**：

```
用户需求
  → agent 取节点目录（有哪些节点、各要什么、各出什么）
  → agent 编排成一张图（连线 + 填参数）
  → agent 本地校验（端点都连上了吗、类型对不对、有意留空的标出来）
  → 提交给插件
  → 插件执行，每秒回进度
  → 探针把 agent 关心的那几步的实际内容回传
  → 失败时连同日志/版本/环境/显卡一起原样返回
```

**两者共存**：静态工作流工具继续用（稳定、可复用、一次搭好反复调）；
动态编排是补充，用于"这次的需求没有现成工作流"。

---

## 2. 四个已验证的事实（决定方案形态）

### 2.1 `/object_info` 有 2 MB，当成「字典」查，不要读

实测：`GET /object_info` = **2,006,713 字节**，本机 400+ 节点（含大量 UI 辅助节点）。

⇒ 定位是**可查阅的字典**，不是"要 agent 通读一遍的文档"。三个入口，按需命中：

| 工具 | 查法 | 返回 |
|---|---|---|
| `comfy_node_catalog` | 按**名字**搜 / 按**我要的输出类型**查 / 按**我要喂的输入类型**查 / 按分类 | 精简条目，50 条 ≈ 10 KB |
| `comfy_node_schema` | 按 `class_type` 取详情 | 完整输入定义（默认值、枚举、范围、是否必须连线） |
| `comfy_validate_graph` | 校验时内部查 | 报错只提涉及的字段 |

三种典型查法（这才是 agent 真实的用法）：

```
"我要一个能出 IMAGE 的节点"          → catalog(produces="IMAGE")
"我要一个吃 MODEL 的节点"            → catalog(accepts="MODEL")
"KSampler 怎么用"                    → schema("KSampler")
```

**永远不需要把 2 MB 塞进 context。** 目录接口在插件侧做服务端过滤，返回的都是精简条目；
token 预算控制在单次 ≤ 12 KB。

### 2.2 探针可行，且不需要 hook ComfyUI 内部 ✅

新增一个 `MCPProbe` 节点（`value` 输入类型为 `*`，接受任意值，默认直通），
它执行时把值 dump 到 `output/mcp_probes/`，并通过 `ui` 登记进 history。
因为 `OUTPUT_NODE = True`，`/history/{id}.outputs` 里直接就有：

```json
"2": { "text":   [{"kind":"image","images":[{"filename":"img_probe_00.png","subfolder":"mcp_probes"}],"batch":1}] },
"4": { "text":   [{"kind":"text","chars":7,"text":"探针文本 ok","label":"text_probe"}] }
```

**零额外接口**：MCP 侧现有的产物收集逻辑稍加区分就能用（按 `subfolder == "mcp_probes"`
或节点类型 `MCPProbe` 判定）。上面这段是刚才在真机（L20 + ComfyUI 0.33）跑出来的。

各类型的处理：

| 流入类型 | 落盘 | 回传 |
|---|---|---|
| `IMAGE`（4D tensor） | 前 N 张存 png | 文件 + 批次大小 |
| `LATENT`（`{"samples"}`） | 不落盘（几十 MB 且看不了） | shape / dtype / mean / std / min / max + 提示"要看图请接 VAEDecode 再探一次" |
| `AUDIO`（`{"waveform"}`） | 存 wav | 采样率 / 声道 / 秒数 |
| `STRING` | 不落盘 | 全文（>4000 字截断） |
| 其它 | — | `repr` 前 500 字 / shape+dtype |

探针自己的异常**永远不外抛**（记 warning，返回 `{"kind":"error"}`），
不能让"观察"这件事把整个任务搞挂。

### 2.3 进度可以做到节点级 ✅

ComfyUI 在采样循环里发 `progress` 事件：

```python
{"value": 3, "max": 20, "prompt_id": "...", "node": "5"}   # main.py:499
{"node": "5", "display_node": "5", "prompt_id": "..."}     # execution.py:496 "executing"
```

插件跑在 ComfyUI 进程内，可以旁路捕获这两个事件（包一层 `PromptServer.send_sync`，
`server.py:1392`），把最近状态存进内存 dict，暴露 `GET /mcp/progress/{prompt_id}`。

⇒ MCP 侧**仍然用 httpx 轮询**，不需要新依赖 `websockets`；轮询频率从 5 秒提到 1 秒，
文案从「已等待 62 秒」升级成「KSampler 7/20 · 已等 62 秒」。

patched 失败就降级成现在的"只报等待秒数"，不报错。

### 2.4 日志只要「这次跑起来之后产生的」

**不是**把整份日志给出去（39 KB 里绝大部分是启动过程、插件扫描、模型加载，
跟这次失败无关，还会淹掉真正原因）。

做法：提交前先探一次 `GET /internal/logs/raw`，记下**当前字节数**和**当时最后一行的时间戳**；
失败或完成后再探一次，只取增量。日志行以 ISO 时间戳开头，所以还能按时间二次过滤。

```
提交前：mark = {bytes: 39257, ts: "2026-12-02T11:04:56.513903"}
失败后：tail = raw[mark.bytes:]  → 只看本次生成开始后的行
轮转兜底：若 len(raw) < mark.bytes（ring buffer 被截断），退化为按 ts 过滤
```

| 用途 | 接口 | 实测 |
|---|---|---|
| 日志增量 | `GET /internal/logs/raw` | 200，39 KB 纯文本（`/internal/logs` 是 34 KB 带 ANSI 的 JSON） |
| 版本 / 环境 | `GET /system_stats` | `comfyui_version: 0.33.0`、`python_version`、`pytorch_version: 2.13.0+cu130`、`argv`、`devices[]`（GPU 名 + 显存） |
| 失败原因 | `/history/{id}.status.messages` | 含 `execution_error`（异常类型、消息、traceback） |

诊断包 = 上述三项拼装，一次失败全给齐，agent 不用再问一轮。

---

## 3. 图格式：让 agent 直接产出 API 格式

这是本设计里最关键的一个决定。

| | UI 格式（界面存的） | **API 格式（选它）** |
|---|---|---|
| 结构 | `nodes[]` + `links[]` + `widgets_values` | `{node_id: {class_type, inputs}}` |
| 连线表达 | 数组下标 + `[link_id, src, slot, dst, slot, type]` | `inputs.foo = ["3", 0]` |
| 校验难度 | 要同时校验 nodes/links 两套索引对齐 | 只校验引用完整性 |
| agent 出错概率 | 高（忘了改 links、slot 错位） | 低（改 inputs 就是改连线） |

⇒ 用户要的「确保所有端点都连上」，在 API 格式里退化成天然的**引用完整性检查**，
不需要维护第二套数据结构。现有的 `graph_convert` 只用于"读 UI 格式的老工作流"，
新路径不经过它。

提交时 MCP 侧补 `_meta.title`，然后 `POST /prompt`。

---

## 4. 校验器（MCP 侧本地跑，不联网）

`comfy_validate_graph(prompt, intentional_empty[])`

| 检查 | 级别 |
|---|---|
| `class_type` 在节点目录里存在 | error |
| 连线 `["3", 0]` 指向的节点存在 | error |
| 引用的输出 slot 在 `RETURN_TYPES` 范围内 | error |
| 连线类型兼容（含 `*` 通配） | error |
| `required` 输入缺失（widget 值与连线都没有），且不在 `intentional_empty` | error |
| 有环 | error |
| 孤儿节点（无下游、也不是输出节点） | warning |
| 一个输出节点都没有 | warning |
| `optional` 输入缺失 | info |

`intentional_empty` 接受 `["5.negative", "10.seed"]` 这种 `节点.字段` 写法——
这就是用户说的「agent 也能标注有些输入或输出有意留空」。

**校验器完全跑在 MCP 侧**：需要节点目录（从插件拉一次并缓存），不需要 ComfyUI 在线。
agent 可以在提交前反复跑，不产生 GPU 成本。

---

## 5. 新增工具清单

| 工具 | 作用 |
|---|---|
| `comfy_node_catalog` | 节点目录（关键词/分类过滤 + 分页） |
| `comfy_node_schema` | 单节点完整输入定义；标明「必须连线」vs「可直接填值」 |
| `comfy_list_models` | 模型清单：按目录列权重 + 每个输入位置能填什么 + 哪些节点在用 |
| `comfy_validate_graph` | 上述校验器 |
| `comfy_run_graph` | 提交任意 API 图 → 进度 → 产物 + 探针快照 + 参数回显 +（失败时）诊断包 |

`comfy_run_graph` 参数：

```jsonc
{
  "graph": { "1": {...}, "2": {...} },       // API 格式，或 JSON 字符串
  "intentional_empty": ["5.negative"],        // 声明式留空，只影响校验
  "probe_labels": ["final"],                  // 只回传这些 label 的快照（可选）
  "save_as": null,                            // 填工具名则跑通后固化成新的静态工作流工具
  "wait": true,
  "timeout": 900
}
```

返回文本分三段：产物 / 探针快照 / （失败时）诊断包（错误 + 本次日志增量 + 版本环境显卡）。

### 5.1 固化（`save_as`）

跑通后把这张图连同探针一起注册成新的静态工作流工具，复用现有
`POST /mcp/workflows`。这样「现搭一次 → 以后直接调」，动态编排的成果能沉淀。

注意：固化的是 **API 格式**图，要转回 UI 格式才能被人接手在界面里打开调试——
这一步在阶段三做，阶段二先只保证「能被再次调用」。

### 5.2 模型清单：为什么不能靠输入名猜

`/object_info` 里模型文件和普通枚举**完全同形**（都是 `COMBO` + 字符串选项），
节点定义里没有任何字段说"这是 lora"。而同一批文件会被几十个输入复用：

```
lora_name / lora_1_name … lora_50_name   → 同一批 lora
vae_name / vae_name_1 … vae_name_10      → 同一批 vae
```

所以判定分两步，各管一件事：

1. **是不是模型文件** —— 看选项里有没有 `.safetensors` / `.ckpt` / `.gguf` 这类后缀。
   不看输入名，`stage_a`、`model`、`bbox_detector` 这些怪名字照样认得出。
   注意**不能要求"全部都像"**：`vae_name` 的选项是
   `[audio_vae.safetensors, video_vae.safetensors, pixel_space]`，
   夹了个非文件哨兵，要求全像会把整类 VAE 漏掉。
2. **属于哪一类** —— 先按输入名猜（别名表 + 词根），再用 `/models/<folder>`
   的真实文件表反查：一个文件同时出现在两个目录的概率极低，覆盖过半就采用。
   猜不出来就留空，归到「未识别目录」，绝不硬塞（实测 `pose_estimator`、
   sam2 的 `model` 就是这种：文件在 `custom_nodes` 自带的目录里，`/models` 不枚举）。

`/models` 只在 ComfyUI 0.3.x 之后才有；404 时退化成"只看节点定义"，
照样能回答"这个输入能填哪些文件"，只是没有目录名和"某类根本没装"这个信息。

### 5.3 参数回显：让"完全控制"可对账

`comfy_run_graph` 在成功和失败两条路上都会回显：

```
模型：diffusion_models=... · text_encoders=... · vae=..., ...
参数：11.noise_seed=83914 · 10.steps=8 · 5.width=448 · 5.length ←6 ComfyMathExpression(value=0.25, expression='max(5, round(a * 24)) …')
```

* 模型文件不重复进参数行（上面那行已经列全了）；
* 关键是**连线要能摊平**：`length` 连到 `ComfyMathExpression` 时，把链式上游的
  `value` / `expression` 一起带出来 —— 否则混合生成出了问题，根本看不出这次到底是几秒；
* 参数行按"事后最想核对"的顺序排（seed / steps / 时长 / 尺寸 / 提示词 …），
  超长才截断，并说明还有几个没列。

---

## 6. 分阶段

**阶段一（地基）— 已完成**
1. `MCPProbe` 节点（实测通过）
2. 节点目录与详情：**改在 MCP 侧实现**（`mcp_graph.NodeIndex`），
   插件不再提供 `/mcp/node-catalog` —— 原因是插件侧 `build_object_info()`
   只保留了 `input`，`output` / `category` 全丢，导致「谁能产出 IMAGE」查不到。
   与其维护两份实现，不如让 MCP 侧直接吃 `/object_info` 原文件。
3. `comfy_node_catalog` / `comfy_node_schema`（实测通过）
4. `comfy_validate_graph` + 单测（87 项）

**阶段二（执行与观测）— 已完成**
5. `/mcp/progress/{prompt_id}`（旁路捕获 `executing`/`progress`）+ 每秒进度
6. `comfy_run_graph`：提交任意图 + 探针快照归组 + `save_as` 固化
7. 失败诊断包（错误 + **本次日志增量** + 版本/环境/显卡）

**阶段二·补（模型与参数完全可控）— 已完成**
8. `comfy_list_models` + `NodeIndex.model_inputs()` 反向索引（§5.2）
9. `graph_params()` 参数回显 + 模型文件写错的定向提示（§5.3）
10. `tools/e2e_graph.py mixed`：生成 → 首帧 → 再生成，真机 6 秒跑通

**阶段三（可选增强）**
11. 标记已有节点（不插探针节点）：hook `executed` 事件按 `node_id` dump
12. 固化时把 API 图转回 UI 格式，方便人接手在界面里调试
13. 节点目录的 skill 优化（常用组合 recipe、按任务给候选子图）

---

## 6.1 实测记录（ComfyUI 0.33.0 / L20 46GB）

| 场景 | 结果 |
|---|---|
| `tiny`：catalog 查 `EmptyImage` + `ImageInvert` → 拼 4 节点图 | 校验通过，1.0 秒跑完，探针回 `shape [1,512,512,3]` + 快照 |
| `guard`：缺 `images` + 不存在的节点 | 提交前拦下，4 条错误 + 2 条改法提示，**零 GPU 消耗** |
| `real`：MiniMax-H3 真工作流 35 节点 + 探针 | 校验通过；86.4 秒；**85 次进度回调**；探针回 `shape [56,480,864,3]` + 2 张快照；视频 115–184KB 落盘 |
| `mixed`：t2v → 首帧 → 再拿它做 i2v（28 节点 / 42 连线） | 校验通过；**6.1 秒**；两段各出一个 mp4（40KB / 16KB）；两个探针都回 `[5,256,448,3]`；参数回显里模型 4 类齐全、`length ← ComfyMathExpression(value=0.25)` 摊得开 |
| `sd2vid`：SD1.5 文生图 → 同一张图 → MiniMax 图生视频（24 节点 / 31 连线） | 校验通过；**61.0 秒**；55 次进度回调；探针 `[1,512,512,3]`（出图）与 `[22,448,448,3]`（视频帧）；mp4 56KB；参数回显同时列出 checkpoints 与 diffusion_models 两套权重、两个 seed、两个步数 |
| 失败路径（假 ComfyUI 注入 OOM） | 返回原始报错 + traceback + 本次日志 + 版本/显卡/启动参数 |

### 四个只有真跑才会暴露的坑

1. **V3 动态类型会引发大面积误报。** ComfyUI 0.3x 的 `COMFY_MATCHTYPE_V3`
   （switch 节点）、`COMFY_AUTOGROW_V3`（`values.a` / `ref_images.ref_image_0`）、
   `COMFY_DYNAMICCOMBO_V3`（`format.codec`）在静态检查里必须先认成通配，
   否则一张完全合法的 34 节点工作流会报 7 个错。已加进 `WILDCARD_TYPES` /
   `DYNAMIC_TYPE_PREFIXES`，并规定「点号子字段归到父字段」。
2. **进度通知在 MCP SDK 1.x 上会静默消失。** 1.x 的 `ServerSession`
   **没有** `report_progress`，得从请求上下文里取 `progressToken` 再自己调
   `send_progress_notification`；而且 1.x 的 handler 收不到 ctx，
   `session` 只能从 `request_context` 摸。两条路都要兜（见 `_report_progress`）。
3. **ComfyUI 对完全相同的 prompt 会命中执行缓存。** 第二次跑同一张图 1 秒就
   "完成"，进度、耗时、探针快照全是上一次的缓存结果 —— 验证耗时类指标时必须换 `seed`。
4. **可增长输入组的子字段是"按位"的。** `ComfyMathExpression.values` 是
   `min: 1` + `names: [a,b,c…]`，只写 `values.b` 会被入队阶段拒掉：
   `Required input is missing a` —— 想给第 2 个值，得先有第 1 个。
   静态校验原先只看"父字段存不存在"，于是漏了这种错，白白提交一次。
   现在 `autogrow_required_children()` 会把 `min` 换算成"前 N 个子字段必须给"，
   并且 `intentional_empty=["3.values"]` 可以整组声明留空。
   **教训**：`COMFY_*_V3` 只"放过"是不够的，模板里的 `min` / `names` 得当成约束读进来。

### 混合生成的真实上限（实测）

`sd2vid` 跑完那一刻 `nvidia-smi` 是 **45408 / 46068 MiB** —— 只剩 660MB。

这意味着同一条 DAG 里，两套模型是**同时驻留显存**的：

| 组件 | 占用 |
|---|---|
| SD1.5 checkpoint（1.99G 权重） | ~2G |
| MiniMax unet（19.5G 权重，int8） | ~20G |
| qwen3vl_32b 文本编码器（14.6G 权重，nvfp4） | ~15G |
| 两个 VAE（5.5G 权重） | ~5.5G |
| 激活值 / 中间张量 | ~3G |
| **合计** | **45.4G / 46G** |

所以这条链路的上限就是 **SD1.5 这一档**。换 SDXL、FLUX、Krea 这类更大的图像模型，
显存直接爆 —— 不是"慢一点"，是 OOM。

真要用更大的图像模型，只有两条路：

1. **拆成两次执行**：第一次只出图并 `SaveImage`，第二次 `LoadImage` → 视频。
   两次 prompt 之间 ComfyUI 会把模型换出去，显存够；代价是多一次权重加载（几十秒），
   以及多一次 MCP 工具调用（图要先落到 `input/` 或 `output/`）。
2. **换更小的量化**：但这台机器上 SD1.5 fp16 已经是能装下的最好选择了。

顺带记一笔体积账（2026-12 实测）：Krea 2 是 108B/125B 的模型，仓库 146GB；
最小可用整包是 `krea2_turbo_fp8_scaled`(12.24G) + `qwen3vl_4b_int8`(4.52G) +
`qwen_image_vae`(0.24G) ≈ **17G**，而服务器 60G 盘上只剩 1.5G（MiniMax 那套已占 40G）。
盘和显存两头都差一个数量级，**装不下也跑不动**，除非扩盘 + 拆成两次执行。

---

## 7. 风险

| 风险 | 处理 |
|---|---|
| agent 搭出 40 个节点的大图，校验错误一次报几十条 | 校验结果按 `node.field` 归组，只回前 20 条 + 总数 |
| 探针把 output 目录塞满 | 只存前 N 张、`mcp_probes/` 单独目录、提供清理路由 |
| `MCPProbe` 的 `*` 输入类型在更老的 ComfyUI 上不支持 | 0.33 实测通过；更老版本降级为按类型各插一个探针（待测） |
| patch `send_sync` 与未来版本签名冲突 | patch 失败即降级，只报等待秒数 |
| agent 不知道某些节点"必须配合"（如 KSampler 要 model+clip+vae） | 在 `comfy_node_schema` 里给 `RETURN_TYPES`/必需输入，并在目录里标注常见组合（后续可加 recipe 提示） |
