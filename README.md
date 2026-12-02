# comfyui-mcp-bridge

让 AI（WorkBuddy / Claude Desktop / Cursor 等支持 MCP 的客户端）通过 **MCP 协议**
直接驱动 ComfyUI 生成内容 —— 不需要让模型去拼 30 多个节点的 JSON 图。

核心思想：**一张带 `MCPWorkflowInput` 节点的工作流，自动变成一个独立的 MCP 工具。**
工具名来自节点里填的 `tool_name`，参数表来自图里的 `MCP*Input` 端口节点。
模型看到的是：

```
minimax_h3_ref2v(prompt: str, ref_image_0: str, duration: float = 10.0, ...)
```

而不是「请构造一个 32 节点的 API prompt」。

---

## 架构

```
┌─────────────────────┐         MCP (stdio)         ┌──────────────────────────┐
│  AI 客户端            │ ─────────────────────────▶ │  mcp_server.py           │
│  (WorkBuddy等)        │ ◀───────────────────────── │  （独立进程，只依赖 mcp +  │
└─────────────────────┘     工具列表 / 调用结果       │   httpx，不装 torch）      │
                                                          │
                                                          │ HTTP
                                                          ▼
                              ┌───────────────────────────────────────────┐
                              │  ComfyUI 进程                               │
                              │  ┌─────────────────────────────────────┐   │
                              │  │ custom_nodes/comfyui_mcp_bridge      │   │
                              │  │  • 6 个 MCP*Input 节点（命名端口）     │   │
                              │  │  • routes.py：/mcp/* 控制面（纯函数）  │   │
                              │  └─────────────────────────────────────┘   │
                              │            │ 官方接口                         │
                              │            ▼                                 │
                              │  POST /prompt · GET /history · GET /view    │
                              └───────────────────────────────────────────┘
```

**两半，职责清晰：**

| 一半 | 进程 | 依赖 | 做什么 |
|------|------|------|--------|
| 控制面 `/mcp/*` | ComfyUI 进程内 | aiohttp（ComfyUI 自带） | 工作流发现、端口扫描、参数注入、UI→API 转换 |
| 执行 | ComfyUI 进程内 | — | 走官方 `POST /prompt` `/history` `/view` |
| MCP 服务器 `mcp_server.py` | 独立进程 | `mcp` + `httpx` | 把工具暴露给 AI 客户端，编排「编译→入队→等结果→取产物」 |

MCP 服务器**不碰 ComfyUI 内部实现**，编译之后全走官方接口，所以跨 ComfyUI 版本稳定。

**插件是必需的，不是可选的。** 工作流发现、端口扫描、参数注入、UI→API 转换、
图片上传全部在插件里；MCP 服务器只是个瘦客户端，它自己只调
`/mcp/workflows|compile|upload` 和官方的 `/history|view|queue|interrupt`。
所以没装插件时 `/mcp/ping` 是 404，工具列表基本空，**只能取旧结果、看队列、中断，
生成一定不行**。反过来说，MCP 服务器装在另一台机器上完全没问题——
它不需要 ComfyUI、不需要 GPU、不需要装插件。

---

## 安装

### 1. ComfyUI 侧（控制面 + 节点）

把 `comfyui_mcp_bridge/` 整个目录拷到 ComfyUI 的 `custom_nodes/` 下，重启 ComfyUI：

```bash
git clone <this-repo> /tmp/comfyui-mcp-bridge
cp -r /tmp/comfyui-mcp-bridge/comfyui_mcp_bridge <ComfyUI>/custom_nodes/
# 重启 ComfyUI
```

启动日志里应该能看到：

```
[MCP Bridge] 控制面路由已挂载于 /mcp/*
[MCP Bridge] 已注册 6 个节点: MCPImageInput, MCPTextInput, ...
```

验证控制面是否活着（返回 `ok` 即正常）：

```bash
curl http://127.0.0.1:8188/mcp/ping
# {"ok": true, "pong": true, "version": "1.0.0"}
```

> 控制面只依赖 ComfyUI 自带的 `aiohttp`，**不需要额外 pip 安装**。

### 2. MCP 服务器侧（独立进程）

跑在与 AI 客户端同一台机器上，**可以和 ComfyUI 不在同一台**，也**不需要装插件**。
它只依赖 `mcp` + `httpx`。

```bash
# ① 一行式，不管 Python 环境（最终用户最省事）
uv tool run --from git+https://github.com/icjztdhop/comfyui-mcp-bridge-minimaxh3 \
  comfyui-mcp-server

# ② pip 安装，得到一个 comfyui-mcp-server 命令（内网/固定版本）
pip install "comfyui-mcp-bridge @ git+https://github.com/icjztdhop/comfyui-mcp-bridge-minimaxh3"

# ③ 开发：直接从仓库跑
pip install "mcp>=1.2" httpx
python mcp_server.py
```

### 3. 在 AI 客户端里接上这个服务器

见 [`examples/mcp_client_config.example.json`](examples/mcp_client_config.example.json)
（Claude Desktop / Cursor 的 `mcpServers` 格式；WorkBuddy 里走 MCP 连接器，
指向同一个 `mcp_server.py` 即可）：

```json
{
  "mcpServers": {
    "comfyui-bridge": {
      "command": "python",
      "args": ["/abs/path/to/comfyui-mcp-bridge/mcp_server.py"],
      "env": { "COMFY_URL": "http://127.0.0.1:8188" }
    }
  }
}
```

用上面 ①② 装的话，`command` / `args` 换成对应那条命令即可
（`"command": "uv", "args": ["tool","run","--from","git+https://…","comfyui-mcp-server"]`，
或者 `"command": "C:/path/to/Scripts/comfyui-mcp-server.exe", "args": []`）。

> **要发给别人？** 两半必须分开装：插件 `git clone` 进 `custom_nodes/`，
> MCP 服务器 `uv tool run` / `pip install`。只装一半的话工具列表基本是空的——
> 详见 [`DEPLOY.md`](DEPLOY.md) §3.5。

---

## 配置（环境变量）

`comfyui-mcp-bridge` 控制面一般不需要配置。MCP 服务器通过环境变量配置：

| 变量 | 含义 | 默认 |
|------|------|------|
| `COMFY_URL` | ComfyUI 地址 | `http://127.0.0.1:8188` |
| `COMFY_MCP_TIMEOUT` | 单次生成等待上限（秒） | `900` |
| `COMFY_MCP_OUTPUT_DIR` | 产物下载目录 | `~/comfy_mcp_outputs` |
| `COMFY_MCP_DOWNLOAD` | 是否把产物下载到本地 | `1` |
| `COMFY_MCP_INLINE_IMAGES` | 是否把图片内联回给模型看（让模型「看到」结果） | `1` |
| `COMFY_MCP_MAX_INLINE_BYTES` | 单张内联图上限 | `4194304`（4MB） |
| `COMFY_MCP_MAX_INLINE_COUNT` | 最多内联几张 | `4` |
| `COMFY_MCP_UPLOAD_LOCAL` | 本地图片自动上传：`auto`/`always`/`never` | `auto` |
| `COMFY_MCP_TOOL_PREFIX` | 给工作流工具名加前缀 | 空 |
| `COMFY_MCP_REFRESH_TTL` | 工具列表刷新间隔（秒） | `10` |
| `COMFY_MCP_VIDEO_POSTER` | 视频产物抽首帧内联给模型看（需要本机有能跑的 `ffmpeg`；抽不到会在结果里明确提示，不静默） | `1` |
| `COMFY_HTTP_TRUST_ENV` | 是否让 httpx 吃 `http_proxy`/`https_proxy` 环境变量 | `0` |
| `COMFY_PROXY` | 只给 ComfyUI 请求用的代理，如 `http://127.0.0.1:7897` | 空 |
| `COMFY_MCP_LOG` | 日志级别（写 stderr，不污染 stdio 通道） | `INFO` |

`COMFY_MCP_UPLOAD_LOCAL=auto` 时：ComfyUI 在别的机器上才自动把本机图片上传，
本机则直接传路径，省流量。

> **为什么要单独管代理**：ComfyUI 常挂在非标准端口（8188），一旦被本机全局代理
> （clash / 沙箱代理 / `http_proxy`）劫持，表现是「TCP 连上了但立刻断开」或
> `Empty reply from server`，看起来像服务挂了。所以这里默认 **`trust_env=0`**，
> 要过代理请显式写 `COMFY_PROXY`。命中这类错误时，返回文本会直接点名这条原因。


---

## 如何使用（端到端）

### 场景 A：只验证插件是否装好（不接 AI，curl 直测控制面）

```bash
# 1) 控制面是否活着
curl http://127.0.0.1:8188/mcp/ping
# {"ok": true, "pong": true, "version": "1.0.0"}

# 2) 列出已暴露的工作流（工具）
curl http://127.0.0.1:8188/mcp/workflows

# 3) 编译（不真正生成，仅验证参数注入）—— 看生成的 API prompt
curl -X POST http://127.0.0.1:8188/mcp/compile \
  -H 'content-type: application/json' \
  -d '{"workflow":"MiniMax_H3_mcp","inputs":{"prompt":"测试","ref_image_0":"a.png","ref_image_1":"b.png"}}'

# 4) 一把梭跑（编译+入队+等结果）
curl -X POST http://127.0.0.1:8188/mcp/run \
  -H 'content-type: application/json' \
  -d '{"workflow":"MiniMax_H3_mcp","inputs":{"prompt":"测试","ref_image_0":"a.png","ref_image_1":"b.png"},"wait":true}'
```

### 场景 B：接上 AI，让模型直接调工具

只要 MCP 服务器在跑（见安装第 2、3 步），你在 AI 客户端里对模型说：

> 用 minimax 做一个 5 秒的视频，参考图用 `C:/x/a.png` 和 `C:/x/b.png`，提示词是 "a cat dancing"。

模型会自动调用 `minimax_h3_ref2v(prompt="a cat dancing", ref_image_0="C:/x/a.png", ref_image_1="C:/x/b.png", duration=5.0)`。
服务器自动：编译 → 入队 ComfyUI → 等结果 → 下载产物 → **把预览内联回给模型看**（模型能「看到」生成结果，图片靠 `COMFY_MCP_INLINE_IMAGES=1`）。

- 本地图片跨机器：ComfyUI 在别的机器上时，本地图片路径对它无意义，把 `COMFY_MCP_UPLOAD_LOCAL` 留 `auto`，服务器会自动把本机图片上传。
- 想看后端在干嘛：开 `COMFY_MCP_LOG=DEBUG`。

### 场景 C：ComfyUI 已经装在别的机器（你的现状）

ComfyUI 跑在 `103.71.69.203:8188`，你本机只跑 `mcp_server.py`：

```bash
# 本机
export COMFY_URL=http://103.71.69.203:8188
python mcp_server.py        # 实际由 AI 客户端以 stdio 拉起，无需手动跑
```

AI 客户端配置里 `env.COMFY_URL` 填远程地址即可（见下一章）。远程 ComfyUI 侧的桥接插件装好、重启后，`comfy_list_workflows` 就会列出 `minimax_h3_ref2v`。

---

## 其他 AI 如何连接（任意 MCP 客户端）

本桥接是一个**标准 MCP 服务器**，通过 stdio 与任何支持 MCP 的客户端通信。
只要客户端能启动一个子进程（`command` + `args` + `env`），就能接上。
通用字段只有一个 MCP server，指向 `mcp_server.py`：

| 字段 | 值 |
|------|-----|
| `command` | `python`（或 `python3` / 绝对路径，取决于你装 `mcp`+`httpx` 的解释器） |
| `args` | `["/绝对路径/comfyui-mcp-bridge/mcp_server.py"]` |
| `env.COMFY_URL` | ComfyUI 地址，如 `http://103.71.69.203:8188` |
| `env.COMFY_MCP_INLINE_IMAGES` | `1`（让模型看到生成结果，推荐） |
| `env.COMFY_MCP_UPLOAD_LOCAL` | `auto` |

### Claude Desktop

编辑 `~/Library/Application Support/Claude/claude_desktop_config.json`（macOS）或
`%APPDATA%\Claude\claude_desktop_config.json`（Windows）：

```json
{
  "mcpServers": {
    "comfyui-bridge": {
      "command": "python",
      "args": ["C:/abs/path/comfyui-mcp-bridge/mcp_server.py"],
      "env": {
        "COMFY_URL": "http://103.71.69.203:8188",
        "COMFY_MCP_INLINE_IMAGES": "1",
        "COMFY_MCP_UPLOAD_LOCAL": "auto"
      }
    }
  }
}
```
重启 Claude Desktop 后即出现 `minimax_h3_ref2v` 等工具。

### Cursor

`~/.cursor/mcp.json`（或项目内 `.cursor/mcp.json`）：

```json
{
  "mcpServers": {
    "comfyui-bridge": {
      "command": "python",
      "args": ["/abs/path/comfyui-mcp-bridge/mcp_server.py"],
      "env": { "COMFY_URL": "http://103.71.69.203:8188" }
    }
  }
}
```

### Cline（VS Code 扩展）

`Ctrl+Shift+P` → `Cline: Open MCP Settings`，在 `cline_mcp_settings.json` 加入同样的 `mcpServers` 条目。

### Continue（VS Code 扩展）

`config.yaml` 的 `mcpServers` 段（Continue 用 YAML）：

```yaml
mcpServers:
  - name: comfyui-bridge
    transport:
      type: stdio
      command: python
      args: ["/abs/path/comfyui-mcp-bridge/mcp_server.py"]
      env:
        COMFY_URL: http://103.71.69.203:8188
        COMFY_MCP_INLINE_IMAGES: "1"
```

### WorkBuddy

在 `~/.workbuddy/mcp.json` 写入（或直接在 MCP 连接器里添加 server）：

```json
{
  "mcpServers": {
    "comfyui-bridge": {
      "command": "C:/Users/Administrator/.workbuddy/binaries/python/envs/comfymcp/Scripts/python.exe",
      "args": ["C:/Users/Administrator/WorkBuddy/2026-09-02-14-35-31/comfyui-mcp-bridge/mcp_server.py"],
      "env": { "COMFY_URL": "http://103.71.69.203:8188" }
    }
  }
}
```
**注意**：WorkBuddy 写入 `mcp.json` 后不会自动激活，需到**连接器管理页（右上角）**找到该 server 点「信任 / 启用」，之后对话里就能直接让模型调用。

> 任何其它支持 MCP 的客户端（如 5ire、Cherry Studio、LibreChat、自研客户端）只需提供同样的
> `command/args/env` 三元组即可。完整示例文件见 [`examples/clients/`](examples/clients/)。

---

## 给 AI 用：内置工具 + 工作流工具

服务器暴露两类工具：

**内置工具（17 个 + 1 个连接故障诊断工具）：**

| 工具 | 作用 |
|------|------|
| `comfy_list_workflows` | 列出所有可用工作流及其端口表 |
| `comfy_describe_workflow` | 查某张工作流的完整端口表 / JSON Schema |
| `comfy_register_workflow` | 把一整张工作流 JSON 通过网络注册成新工具 |
| `comfy_delete_workflow` | 删除动态注册的工作流 |
| `comfy_upload_image` | 上传图片到 ComfyUI input 目录，返回可复用文件名 |
| `comfy_list_input_images` | 列出 input 目录已有图片 |
| `comfy_run_workflow` | 通用通道：按名跑任意工作流 + `overrides` 改任意节点参数 |
| `comfy_result` | 按 `prompt_id` 非阻塞看一眼结果 |
| `comfy_wait` | **阻塞等一个已提交的任务并取产物**（视频这类几分钟的任务，配合 `wait=false` 用） |
| `comfy_queue_status` | 看当前队列 |
| `comfy_interrupt` | 中断当前任务 |
| `comfy_refresh_tools` | 重新扫描并刷新工具列表 |
| `comfy_node_catalog` | **节点字典·查**：按名字/接受类型/产出类型/分类搜节点（1200+ 节点，只能按需查） |
| `comfy_node_schema` | **节点字典·详**：一个节点的全部输入、默认值、枚举可选项、输出 slot 序号 |
| `comfy_list_models` | **模型清单**：按目录列出装了哪些权重，并说明每个位置能填哪些、哪些节点在用 |
| `comfy_validate_graph` | **提交前校验**：连线引用、输出序号、类型、必填缺失、枚举、环、死分支 |
| `comfy_run_graph` | **跑 agent 自己连的图**：校验 → 提交 → 每秒进度 → 探针回传 → 失败诊断包 + 参数回显 |

> `comfy_run_workflow` / `comfy_describe_workflow` 的 `workflow` 参数，
> **工具名和文件名都认**：`minimax_h3_ref2v`（`tools/list` 里显示的名字）和
> `MiniMax_H3_mcp`（磁盘上的文件名）指向同一张工作流。两者本来就不同名，
> 早先只认文件名，照着工具名回填会拿到一个「明明列出来了却说找不到」的 404。

**工作流工具（每张带 `MCPWorkflowInput` 的工作流一个）：**
如 `minimax_h3_ref2v(prompt, ref_image_0, ref_image_1, duration=..., ...)`。
模型通常直接调这个，**不用**走 `comfy_run_workflow`。

### 生成很慢时会发生什么

视频动辄 3-10 分钟，而 MCP 客户端自己的工具调用往往有超时。所以：

1. 等待期间服务端每 5 秒发一次 MCP 进度通知
   （`已等待 120 秒 / 上限 900 秒 · 正在执行`）。`progress` 是已等待秒数，
   `total` 是这次等待的上限 —— 客户端支持进度条时能直接看出「还要不要等」；
2. 真撞上 `COMFY_MCP_TIMEOUT` **不会报错**，而是返回
   `⏳ … prompt_id=xxx`，并提示用 `comfy_wait` 续等 —— 任务还在 GPU 上跑，
   重新提交等于白算一遍；
3. 想彻底避开客户端超时，用 `comfy_run_workflow(wait=false)` 先拿 `prompt_id`，
   再 `comfy_wait` 分段等。

> `comfy_run_graph` 的进度是**每秒一条**，而且带节点名与步数：
> `已等待 43 秒 / 上限 480 秒 · 节点 125 SamplerCustomAdvanced 8/20（40%）`。
> 实测一次 35 节点、86.4 秒的视频生成，客户端收到 85 次进度通知。

### Agent 自己连一张图（动态编排）

除了「人在 ComfyUI 里搭好、AI 只填参数」，也支持「AI 现场搭图」：

```
comfy_node_catalog(produces="IMAGE")      # 谁能给我 IMAGE
comfy_node_schema(class="KSampler")       # 它要什么、输出第几个 slot
comfy_validate_graph(graph={...})         # 本地校验，不占 GPU
comfy_run_graph(graph={...})              # 提交，每秒进度，探针回传
```

图用 **API 格式**（`{节点ID: {class_type, inputs}}`，连线写成 `inputs.foo=["3", 0]`），
因为这种格式下「端点有没有连上」就是「那个引用指得到吗」，不需要第二套 links 数组。

三个配套概念：

* **探针 `MCPProbe`**：插在任意一条线后面，把流经的值 dump 成快照并在
  `/history` 里登记（文本摘要 + `output/mcp_probes/*.png`）。
  它默认直通，所以插进去不需要改下游连线。IMAGE 会给出
  `shape / dtype / min / max / mean`（一眼看出是不是全黑），LATENT 给统计量，
  AUDIO 存 wav，字符串原样回传。
* **`intentional_empty=["5.negative"]`**：声明「这个必填输入是我故意留空的」，
  校验会放过它并记一条 info；声明了但字段其实有值，会反过来提醒你声明无效。
* **`save_as` / `tool_name`**：跑通之后顺手把这图存成 ComfyUI 上的工作流；
  没写 `MCPWorkflowInput` 的话会自动补一个，于是它立刻变成一个新的 MCP 工具。

还有一件必须查、不能猜的事：**用哪个权重**。

```
comfy_list_models(kind="diffusion_models")
→ {"diffusion_models": {"files": ["minimax_h3_ref2va_pruned_int8_convrot.safetensors"],
                        "inputs": ["unet_name"], "nodes": ["UNETLoader"]}}
```

在 `/object_info` 里，模型文件和普通枚举长得一模一样（都是 COMBO），所以判定方式是
「选项里出现 `.safetensors` / `.ckpt` / `.gguf` 这类后缀」，再拿 `/models/<目录>`
的真实文件表反查它属于哪一类 —— 输入名叫 `model`、`stage_a`、`lora_7_name` 的时候，
靠名字根本猜不出来。`comfy_node_schema` 因此会多出 `model_kind` 与
`model_files_total`；`comfy_validate_graph` 通过时也会先说一句「会加载的模型」，
写错文件名则直接列出这台机器上真实可选的文件和最接近的那个名字。

跑完（或跑挂）都会回显这次到底用了什么，方便对账：

```
模型：diffusion_models=minimax_h3_ref2va_pruned_int8_convrot.safetensors · vae=...
参数：11.noise_seed=83914 · 10.steps=8 · 5.length ←6 ComfyMathExpression(value=0.25, expression='max(5, round(a * 24)) …')
```

**混合生成**（先生成、再拿这个结果继续生成）不需要落盘：上一段的 `IMAGE` 输出
直接连进下一段的 `ref_images.ref_image_0` 就行，中间没有 `LoadImage`、没有文件往返。
浮点运算也照常：时长写成 `ComfyMathExpression`，`a` 由上游节点给，
`comfy_run_graph` 会把表达式和实参一起回显。`tools/e2e_graph.py mixed` 是一张
28 节点、两段视频、6 秒跑完的现成例子。

失败时 `comfy_run_graph` 返回完整诊断包：ComfyUI 原始报错 + traceback +
**这次生成开始之后**的终端日志增量（不是整个 log 文件）+ ComfyUI/Python/PyTorch
版本 + 显卡型号与显存 + 启动参数。


---

## 给 agent 的上手包

上面这些是给**人**看的：协议怎么设计、路由怎么挂、UI→API 怎么转。
一个 agent 不需要这些，它需要「用户说了这句话，我该调哪个工具、什么顺序、哪些事别做」。

那个东西在 [`skill/comfyui-mcp-bridge-agent/`](skill/comfyui-mcp-bridge-agent/)：

```
SKILL.md            入口（约 250 行）—— 意图路由、三条路径、五条铁律
references/         按需查：工具手册 / API 图 / 实测边界 / 排障
recipes/            照抄能跑：现成工作流 / 自己连图 / 混合生成
scripts/doctor.py   一条命令摸清环境（只读，零依赖）
```

装法：把目录拷进 `~/.workbuddy/skills/`（或任何客户端的 skills 目录）。
打包分发：`python tools/pack_skill.py` → 出一个可直接解压安装的 zip。

`doctor.py` 的真实输出：

```
控制面    ✅ 插件 v1.0.0，72ms
ComfyUI   ✅ 0.33.0 · torch 2.13.0+cu130
显卡      NVIDIA L20     显存 43.3 / 44.6 GB 已用，剩 1.3 GB
工作流    1 个可当工具用  · minimax_h3_ref2v (12 个参数)
判断
  ✅ 混合生成可跑（有图像 checkpoint，可出图后直接喂视频）
  ❓ 磁盘没查 —— 需要 SSH 上服务器 `df -h`
```

包里那张 24 节点的混合生成图**和 `tools/e2e_graph.py sd2vid` 跑通的是同一张**
（24 节点 / 31 连线，已用真实 `/object_info` 逐个输入名核对过）。

---

## 编写一张「可被 AI 调用」的工作流

在 ComfyUI 界面里：

1. 拖入 **`MCP 工作流入口 (Workflow)`** 节点，填：
   - `tool_name`：工具名，建议 snake_case，如 `minimax_h3_ref2v`
   - `description`：工具说明 —— 这是模型判断「什么时候该用这张工作流」的唯一依据，写详细
   - `output_kind`：`auto` / `image` / `video` / `audio` / `text` / `none`
2. 为每个想暴露给模型的参数拖一个 `MCP*Input` 节点：
   - `MCP 图片入口 (Image In)` → `source` 端口（接受 URL / data URI / 路径 / 文件名 / 裸 base64，多行=批处理）
   - `MCP 文本入口 (Text In)` → `prompt` 等文本
   - `MCP 整数入口 (Int In)` / `MCP 浮点入口 (Float In)` / `MCP 开关入口 (Bool In)`
3. 每个端口节点的 `name` 就是 MCP 工具里参数的名字（同图内必须唯一）。
4. 把 `name` 字段和下游节点连起来（或把 widget 提升后连到端口节点）。
5. 保存工作流到 `user/default/workflows/`。MCP 服务器下次 `comfy_refresh_tools` 就会看到它。

**必填端口语义（重要）：** 勾了 `required_port` 的端口，**只认当次调用传进来的值**，
不会沿用节点上残留的旧值 —— 否则模型漏传 `prompt` 时会拿上次保存的提示词静默出片，
生成一个看着正常、参数却全错的结果。

**可选图片端口语义（同样重要）：** 没勾 `required_port` 的图片端口，**不传值就把那条
支路从图里摘掉** —— 断开下游连线、连端口节点一起删掉。参考图这种输入「少一张」和
「给一张空白图」是两回事：摘掉才是模型想要的（只用传进来的那几张参考图），塞一张
全黑图只会污染条件、拖慢采样。要退回「沿用节点旧值」的老行为，编译时传
`prune_optional: false`。

> 也可以在别处构造好工作流 JSON，直接让 AI 调 `comfy_register_workflow` 动态注册，
> 不必每次都进 ComfyUI 界面。支持 UI 格式（界面保存的）和 API 格式。

参考实现见 [`mcp_workflows/MiniMax_H3_mcp.json`](mcp_workflows/MiniMax_H3_mcp.json)。

---

## 在一台干净的 GPU 机器上跑通（实测记录）

下面是 2026-12 在 **阿里云 L20（46GB 显存 / 62GB 内存 / 60GB 磁盘）+ ComfyUI 0.33
+ torch 2.13.0+cu130** 上从零到出片的完整路径，命令可直接复用。

### 1. 拿 ComfyUI：用 ModelScope 直链，别从 GitHub 拉

ModelScope 上有打包好的便携包（自带 Python 3.10 + torch cu130，装好即用）：

```bash
# 6.6GB，国内直连约 100MB/s；解压后 10.8GB
curl -L -o comfy_portable_cuda13.zip \
  'https://www.modelscope.cn/models/HOPStudio/comfyui-minimax/resolve/master/comfy_portable_cuda13.zip'
unzip -q comfy_portable_cuda13.zip -d /root

cd /root/comfy_portable/ComfyUI
LD_LIBRARY_PATH=/root/comfy_portable/python/lib \
  /root/comfy_portable/python/bin/python3 main.py --listen 0.0.0.0 --port 8188
```

> 便携包已含 ComfyUI-Manager / Easy-Use / IPAdapter / controlnet_aux 等常用节点，
> 但 **不含任何大模型权重**，MiniMax-H3 的权重得另外拉（下一步）。

### 2. 装本插件

```bash
cd /root/comfy_portable/ComfyUI/custom_nodes
git clone --depth 1 https://github.com/icjztdhop/comfyui-mcp-bridge-minimaxh3.git comfyui-mcp-bridge
# 重启 ComfyUI，日志里应看到：
#   [MCP Bridge] 控制面路由已挂载于 /mcp/*
#   [MCP Bridge] 已注册 6 个节点: ...
curl -s http://127.0.0.1:8188/mcp/ping        # {"ok":true,"pong":true,...}
```

### 3. 拉 MiniMax-H3 权重（约 42GB，磁盘要留够）

`Comfy-Org/MiniMax-H3` 在 ModelScope 有完整镜像（和 HF 同一批文件，国内直连快）。
示例工作流用到的 5 个文件：

| 放到 | 文件 | 体积 |
|------|------|------|
| `models/diffusion_models/` | `minimax_h3_ref2va_pruned_int8_convrot.safetensors` | 21.0 GB |
| `models/text_encoders/` | `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` | 15.7 GB |
| `models/vae/` | `minimax_h3_video_vae_fp16.safetensors` | 5.2 GB |
| `models/vae/` | `minimax_h3_audio_vae_fp32.safetensors` | 0.6 GB |
| `models/loras/` | `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors` | 1.9 GB |

批量下载（带断点续传 + 体积校验）：

```bash
BASE=https://www.modelscope.cn/models/Comfy-Org/MiniMax-H3/resolve/master
M=/root/comfy_portable/ComfyUI/models
for p in \
  diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors \
  text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors \
  vae/minimax_h3_video_vae_fp16.safetensors \
  vae/minimax_h3_audio_vae_fp32.safetensors \
  loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors ; do
  mkdir -p "$M/$(dirname "$p")"
  curl -L -C - --retry 5 -o "$M/$p" "$BASE/$p"
done
```

- `int8_convrot` 需要 cu130 的 torch（便携包就是），比 fp16 省一半显存。
- 磁盘紧的话把 `video_vae_fp16` 换成 `minimax_h3_video_vae_int8_convrot.safetensors`（2.8GB），
  编译时用 `overrides` 改一下就行，不必改工作流：
  `{"119.vae_name": "minimax_h3_video_vae_int8_convrot.safetensors"}`
- 60GB 盘装完这些剩约 4GB，够出片但不宽裕；权重别下一堆 bf16 变体。

### 4. 验证链路（不接 AI，先 curl）

```bash
# 工具是否被发现
curl -s http://127.0.0.1:8188/mcp/workflows | python3 -m json.tool | head -40

# 只编译不生成：看参数有没有正确注入、没传的参考图有没有被摘掉
curl -s -X POST http://127.0.0.1:8188/mcp/compile -H 'content-type: application/json' -d '{
  "workflow": "MiniMax_H3_mcp",
  "inputs": {"prompt": "a cat stretching in morning light", "ref_image_0": "a.png", "ref_image_1": "b.png", "duration": 5}
}' | python3 -m json.tool | grep -E '"ok"|ref_images|摘掉'
```

编译通过（`"ok": true`，且 notes 里说明可选参考图被摘除）就说明桥接这一半是好的，
剩下的失败只可能是权重缺失或显存不足 —— 报错里会直接点出是哪个节点、哪个文件。

### 5. 接上 AI

见上文「WorkBuddy / Claude Desktop / Cursor」各节，`COMFY_URL` 填这台机器的地址即可。

### 6. 端到端实测记录（L20 46GB / 62GB RAM / 60GB 盘）

真正跑通、输入输出都对得上的三组数据（`fast_mode=true`、8 张参考图、864×480）：

| `duration` | 帧数 | 实际时长 | 端到端耗时 | 文件 |
|-----------|------|---------|-----------|------|
| 2 | 56 | 2.33 s | 33 秒 | 165 KB |
| 5 | 124 | 5.17 s | 59 / 62 秒 | 363 KB |

- 输出都带音轨（AAC），分辨率由工作流的 `ResolutionSelector` 决定（16:9 → 864×480）；
- **显存峰值 45,386 MiB（≈44.3 GB）**：46GB 的 L20 基本被吃满。
  也就是说这个组合（int8 unet + 15.7GB nvfp4 文本编码器 + fp16 VAE）**别指望塞进 24GB 卡**；
  小卡得往更激进的量化走（`minimax_h3_ref2va_pruned_w6a8` unet + `int8_convrot` 文本编码器），
  这条路径本机没实测，只按文件体积推的，上手前先自己试一趟；
- 8 张图自动上传到 `input/mcp_inputs/ref_image_N_<hash>.png`，同图复用不打乱缓存。

`duration → 帧数` 由工作流里的表达式节点算，公式是
`max(5, round(d*24)) + (5 - max(5, round(d*24)) % 17) % 17` —— 也就是向上对齐到
「`%17 == 5`」的帧数。所以**实际时长会比 `duration` 略长**：
2 秒 → 2.33 秒，5 秒 → 5.17 秒，10 秒 → 10.12 秒。上表两行都实测对上了。

跑这一趟顺带挖出并修掉了三个真实问题（都是「单测全绿但实际用不了」的类型）：

1. `comfy_run_workflow` 只认工作流文件名，不认工具名 → 404（见上文提示框）；
2. Windows 上 WinGet 版 ffmpeg 在 `Links\ffmpeg.EXE` 是个 **0 字节 app-alias 占位符**，
   `shutil.which` 会把它当答案返回，`subprocess` 一启动就 `WinError 193`，
   于是「视频首帧预览」永远静默失效。现在会跳过 0 字节候选、并去
   `WinGet\Packages\...\bin\ffmpeg.exe` 里捞真身；
3. 进度通知的 `total` 一直是 `None`，客户端只能显示转圈，看不出「上限多少秒」。

---

## 测试

六组测试都不需要 GPU / 真实 ComfyUI（集成测试里的 ComfyUI 是假的，但协议是真的）：

```bash
# 端口扫描 + 参数注入（纯函数）：端口表、必填语义、可选支路摘除、override、类型夹取
python tests/test_ports.py        # 68 项

# UI->API 转换：点路径动态输入、widget 提升、bypass/mute/Reroute、幂等性
python tests/test_convert.py      # 45 项

# MCP 服务器集成测试：用 MCP SDK 内存流跑真实 MCP 会话
python tests/test_mcp_server.py   # 99 项

# 工作流解析：工具名 / 文件名双向认、报错里两个名字都写出来
python tests/test_routes.py       # 15 项（需要 aiohttp，本地没装会自动跳过）

# 节点索引 / 图校验 / 诊断包 / 模型清单 / 参数回显（纯逻辑，零依赖）
python tests/test_graph.py        # 144 项

# 动态编排链路：当字典查 → 校验 → 跑图 → 探针回传 → 失败诊断包（假 ComfyUI + 真 MCP 会话）
python tests/test_dynamic.py      # 83 项（需要 mcp，缺依赖会自动跳过）
```

环境：Python ≥ 3.10，MCP 服务器侧需 `mcp>=1.2` + `httpx`
（已适配 MCP SDK 1.x 的装饰器风格与 2.x 的 `on_list_tools/on_call_tool` 风格）。

> `tests/_bootstrap.py` 会为「仓库根目录就是节点包」的布局造一个包上下文，
> 这样测试里能直接 `from comfyui_mcp_bridge.ports import ...`，
> 不用把生产代码的相对导入改成绝对导入。

### 端到端冒烟（要真 ComfyUI + 真权重）

上面四组测试里的 ComfyUI 是假的——逻辑对不代表接上真东西能用。要验这一层：

```bash
export COMFY_URL=http://127.0.0.1:8188
python tools/e2e_smoke.py list           # 真 MCP 握手 + 列工具 + 打印端口表
python tools/e2e_smoke.py run            # 真跑一次生成，产物落 tools/outputs/
```

它会真的起 `mcp_server.py` 子进程、真的握手、真的上传图片、真的等 GPU 出片。

动态编排这一层另有五个子命令，分别验「编排闭环」「提交前的护栏」「长任务的进度与探针」
「混合生成 + 参数全由 agent 指定」「真图像模型出图再喂给视频模型」：

```bash
python tools/e2e_graph.py tiny    # 从零拼一张小图（不加载权重，几秒）
python tools/e2e_graph.py guard   # 坏图必须在提交前被拦住（零 GPU 消耗）
python tools/e2e_graph.py real --workflow MiniMax_H3_mcp --duration 2 --timeout 480
python tools/e2e_graph.py mixed --duration 0.25 --steps 8   # 生成 → 首帧 → 再生成
python tools/e2e_graph.py sd2vid --duration 0.5 --steps 8   # SD1.5 出图 → 这张图 → 视频
```
换个工具或换批图：`--tool my_tool --images 2 --duration 3`；
想把某个权重临时换掉（比如省磁盘的 int8 VAE）：

```bash
python tools/e2e_smoke.py run --via escape \
  --override "119.vae_name=minimax_h3_video_vae_int8_convrot.safetensors"
```

---

## 协议细节

完整的协议设计、节点契约、端口扫描与 JSON Schema 生成、参数注入语义、UI→API 转换规则、
图片来源解析、控制面 HTTP 接口清单、并发与安全、版本兼容，见
[`PROTOCOL.md`](PROTOCOL.md)。

---

## 许可

MIT
