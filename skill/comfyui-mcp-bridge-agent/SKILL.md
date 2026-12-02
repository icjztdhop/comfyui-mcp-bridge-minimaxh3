---
name: comfyui-mcp-bridge-agent
description: 用 MCP 工具驱动 ComfyUI 生成图片/视频/音频。当用户要求"生成视频""文生视频""图生视频""用 minimax 做一个""把这张图动起来""跑个工作流""自己连一张图""混合生成""先出图再生成视频"，或提到 ComfyUI / minimax_h3 / 探针 / comfy_* 工具时使用。也用于排查"为什么生成不出来""显存/磁盘不够""模型没装"这类问题。
agent_created: true
---

# 用 MCP 驱动 ComfyUI

你手上有一组 `comfy_*` 工具，它们背后是一台真 GPU 机器上的 ComfyUI。
你的活儿是**把用户的一句话变成一次成功的生成**，不是把 JSON 拼对。

三条路，选错路会浪费一次几分钟的 GPU 时间。先读「意图路由」，别急着调工具。

---

## 第 0 步：确认工具在不在（每次新会话都做）

调 `comfy_queue_status`。

| 结果 | 含义 | 你该做什么 |
|---|---|---|
| 返回队列 | 通了 | 继续往下 |
| 工具列表里**只有** `comfy_connection_problem` | 连不上 ComfyUI（**仅 stdio 形态**有这个占位工具） | 调它看原因，按返回的建议处理；别硬试生成 |
| 工具列表是空的 / 连 `tools/list` 都失败 | **HTTP 形态**下 ComfyUI 挂了或端口不对 | 停下，让用户先确认 `http://<host>:8188/mcp` 能不能打开，见 [`references/troubleshooting.md`](references/troubleshooting.md) §「MCP 端点连不上」 |
| 根本没有 `comfy_*` 工具 | MCP 没接上 | 停下，告诉用户需要先配 MCP server，附 [`references/troubleshooting.md`](references/troubleshooting.md) §「MCP 没接上」 |

**为什么两种形态的失败长得不一样**：stdio 版是本地进程，它能连上 ComfyUI 才能列出工具，
所以它有能力在连不上时塞一个 `comfy_connection_problem` 进来告诉你原因；HTTP 版的
"服务器"就是 ComfyUI 本身，它挂了就是连不上，此时你连工具列表都拿不到。
后者你看不到任何诊断工具，只能靠用户确认地址。

**不要**在没有工具时报"我无法生成视频"就结束——那是配置问题，不是能力问题，用户需要知道差哪一步。

---

## 意图路由

| 用户的话 | 走哪条路 | 第一个调用 |
|---|---|---|
| "做个视频""生成一段 XX 的视频" | **A 现成工作流** | `comfy_list_workflows` |
| "把这张图变成视频""参考这几张图" | **A 现成工作流** | 直接调 `minimax_h3_ref2v`（详见下） |
| "先出图，再让这张图动起来" | **C 混合生成** | `comfy_list_models` |
| "我要 XX 效果，有现成工作流吗" | **A**，没有就转 **B** | `comfy_list_workflows` |
| "帮我搭个 XX 流程""这个节点怎么连" | **B 自己连图** | `comfy_node_catalog` |
| "用的什么模型""装了哪些权重" | 查字典 | `comfy_list_models` |
| "跑不出来""报错了""卡住了" | 看 [`references/troubleshooting.md`](references/troubleshooting.md) | `comfy_queue_status` |
| "还能不能再跑更大的模型" | 看 [`references/limits.md`](references/limits.md) | — |

判断口诀：**现成工作流能用就绝不自建**。自建意味着你要为每一个连线负责，
而现成工作流的参数已经被人调对了。

---

## 路径 A：用现成工作流（90% 的情况）

ComfyUI 上每张配了 `MCPWorkflowInput` 的工作流，**本身就是一个 MCP 工具**。
工具名像 `minimax_h3_ref2v`，参数像 `prompt` / `ref_image_0` / `duration`。

```
comfy_list_workflows           # 看有哪些，拿到参数表
→ 直接调那个工作流工具          # 不要走 comfy_run_workflow
```

**别做这三件事：**

1. 别为了跑现成工作流去 `comfy_node_catalog` 或 `comfy_validate_graph` —— 那是路径 B 的事。
2. 别用 `comfy_run_workflow` 调它 —— 除非你要用 `overrides` 改一个没暴露成参数的节点。
3. 别猜参数名。`comfy_list_workflows` 返回的表里就是全部，多的会报错。

参考图直接给：URL、data URI、绝对路径、input 目录里的文件名都行，**一般不用先 `comfy_upload_image`**。
多张图就传多个端口（`ref_image_0`、`ref_image_1`…），不传的可选端口会被自动从图里摘掉——
这是对的，别为了"凑满"塞空白图。

**时长不是精确值。** `duration` 会被工作流里的表达式向上对齐到「帧数 %17 == 5」，
所以实际比你要的长一点：2 秒 → 2.33 秒，5 秒 → 5.17 秒，10 秒 → 10.12 秒。要精确秒数就得自己算帧数走路径 B。

---

## 路径 B：自己连一张图

四步，顺序不能变：

```
comfy_node_catalog(produces="IMAGE")     # ① 谁能给我我要的东西
comfy_node_schema(class="KSampler")      # ② 它要什么、输出在第几个 slot
comfy_validate_graph(graph={...})        # ③ 本地校验，零 GPU
comfy_run_graph(graph={...})             # ④ 提交 + 每秒进度 + 探针回传
```

**图用 API 格式**，不是界面导出格式：

```json
{
  "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "xxx.safetensors"}},
  "5": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "seed": 42, "steps": 20}}
}
```

连线 = `["源节点ID", 输出slot序号]`。**slot 序号从 0 开始**，顺序看 `comfy_node_schema` 返回的 `outputs[].index`，
不要按直觉猜（`CheckpointLoaderSimple` 的 0/1/2 分别是 MODEL / CLIP / VAE）。

完整可抄的例子：[`recipes/02-自己连图.md`](recipes/02-自己连图.md)

**三个必须知道的坑**（都真实踩过，细节见 [`references/api-graph.md`](references/api-graph.md)）：

- **模型文件名只能查不能猜**。`comfy_list_models` 先看一遍，差一个后缀就是"文件不存在"。
- **AUTOGROW 子字段按位对齐**（`values.a` / `values.b`）。只写 `values.b` 会被拒：`Required input is missing a`。
  静态校验可能漏检，所以写这种节点后**一定要真提交一次**才知道。
- **必填输入故意留空要声明**：`intentional_empty=["5.negative"]`，否则校验拦住你。

跑完想留下来，加 `save_as` / `tool_name` —— 这张图会变成一个新的 MCP 工具，下次走路径 A 就行。

---

## 路径 C：混合生成（第一段的产物喂给第二段）

典型："先画一张产品图，再让这张图动起来"。

**关键：中间不落盘。** 第一段的 `IMAGE` 输出直接连进第二段的图像输入端口，
不需要 `SaveImage` + `LoadImage` 往返：

```json
"6":  {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
"14": {"class_type": "MiniMaxH3ReferenceToVideo",
       "inputs": {"ref_images.ref_image_0": ["6", 0], ...}}
```

一个 `prompt`、一次提交、一次等待。实测 24 节点 / 31 连线 / **61 秒**出片。

完整例子：[`recipes/03-混合生成.md`](recipes/03-混合生成.md)

**先算显存账再动手。** 混合生成意味着两套模型同时驻留 —— 实测跑完
`45408 / 46068 MiB`，只剩 660MB。所以这条链路的上限就是 SD1.5 这一档，
换 SDXL / FLUX / Krea 直接 OOM。跑不动就拆成两次执行（`SaveImage` → `LoadImage`）。
详见 [`references/limits.md`](references/limits.md)。

---

## 探针：让生成过程回传你要看的东西

想看"这一帧到底长什么样""latent 是不是全黑"，在图里插 `MCPProbe`：

```json
"7": {"class_type": "MCPProbe", "inputs": {"label": "stage1", "value": ["6", 0], "max_images": 1}}
```

它**默认直通**（输出就是输入），所以插进去不用改下游连线。跑完 `comfy_run_graph` 会把
探针当时的值带回来：IMAGE 给 `shape/dtype/min/max/mean` 和一张 png 快照，
LATENT 给统计量，AUDIO 存 wav，字符串原样返回。

用探针代替"把中间结果存盘再读回来"——省一次 IO，也省一次提交。

---

## 五条铁律

1. **不猜模型文件名。** 先 `comfy_list_models`。猜错的代价是一次失败的提交。
2. **提交前先 `comfy_validate_graph`。** 它零成本；错的图提交上去要等几十秒才报错。
3. **超时不是失败。** 拿到 `prompt_id` 就还有救，用 `comfy_run_graph(prompt_id=...)` 或
   `comfy_wait` 接着等。**重新提交等于让 GPU 白算一遍**，还会把队列堵住。
4. **长任务先 `wait=false`。** 视频动辄 3-10 分钟，超过客户端工具超时。先拿 id，再分段等。
5. **失败时读诊断包，不要瞎改。** `comfy_run_graph` 失败会返回 ComfyUI 原始报错 +
   **本次生成期间**的日志增量 + 版本/显卡/启动参数。里面通常直接点名是哪个节点、哪个文件。

---

## 交付给用户什么

生成完你会拿到产物路径和（图片/视频首帧的）内联预览。汇报时说清四件事：

- **产出**：文件路径 / 时长 / 分辨率
- **用了什么**：模型名 + 关键参数（`comfy_run_graph` 会自动回显，直接抄）
- **花了多久**
- **有没有打折**：时长被对齐成了多少、可选参考图是否被摘掉

不要只说"生成好了"。用户需要能复现这次结果。

---

## 按需查阅（不要通读）

| 你要解决的 | 打开 |
|---|---|
| 某个工具的完整参数 / 返回形状 | [`references/tools.md`](references/tools.md) |
| API 图写法、动态类型、探针细节 | [`references/api-graph.md`](references/api-graph.md) |
| 这台机器能跑什么、跑不动什么（实测数字） | [`references/limits.md`](references/limits.md) |
| 报错 → 原因 → 动作 | [`references/troubleshooting.md`](references/troubleshooting.md) |
| 照抄一张能跑的图 | [`recipes/`](recipes/) |
| 一条命令摸清当前环境 | `python scripts/doctor.py` |

`scripts/doctor.py` 只依赖标准库，不碰 GPU、不提交任务，纯读：
控制面通不通、工具几个、装了哪些模型、显卡和磁盘还剩多少。
**新接手一台机器，先跑它**，比逐个调工具快。

---

## 这个包不负责什么

- 不装 ComfyUI、不下模型 —— 那是部署，见仓库 `DEPLOY.md`
- 不改 ComfyUI 本体 —— 它只通过插件的 `/mcp/*` 和 ComfyUI 的排队/产物接口说话
- 不保证任意组合能跑 —— 显存和磁盘是硬边界，`references/limits.md` 里是实测值，不是估算

**关于你走的哪条传输**：工具名、参数表、返回形状在两种形态下**完全一样**，
所以你不需要判断自己连的是 `/mcp`（HTTP）还是 `mcp_server.py`（stdio）。
唯一会暴露差异的是失败形态（见第 0 步）和进度推送（HTTP 不主动推进度，
长任务卡住时返回文本里会带「当前节点 x/y」，也可以自己轮 `comfy_queue_status`）。
