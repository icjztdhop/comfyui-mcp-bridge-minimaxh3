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

跑在与 AI 客户端同一台机器上，**可以和 ComfyUI 不在同一台**。

```bash
# 用 venv（推荐）
python -m venv .venv && .venv\Scripts\activate      # Windows
pip install "mcp>=1.2" httpx

# 或者直接从仓库运行（无需安装）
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
| `COMFY_MCP_LOG` | 日志级别（写 stderr，不污染 stdio 通道） | `INFO` |

`COMFY_MCP_UPLOAD_LOCAL=auto` 时：ComfyUI 在别的机器上才自动把本机图片上传，
本机则直接传路径，省流量。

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

**内置工具（11 个 + 1 个连接故障诊断工具）：**

| 工具 | 作用 |
|------|------|
| `comfy_list_workflows` | 列出所有可用工作流及其端口表 |
| `comfy_describe_workflow` | 查某张工作流的完整端口表 / JSON Schema |
| `comfy_register_workflow` | 把一整张工作流 JSON 通过网络注册成新工具 |
| `comfy_delete_workflow` | 删除动态注册的工作流 |
| `comfy_upload_image` | 上传图片到 ComfyUI input 目录，返回可复用文件名 |
| `comfy_list_input_images` | 列出 input 目录已有图片 |
| `comfy_run_workflow` | 通用通道：按名跑任意工作流 + `overrides` 改任意节点参数 |
| `comfy_result` | 按 `prompt_id` 取结果（等待超时后继续拿，不重提） |
| `comfy_queue_status` | 看当前队列 |
| `comfy_interrupt` | 中断当前任务 |
| `comfy_refresh_tools` | 重新扫描并刷新工具列表 |

**工作流工具（每张带 `MCPWorkflowInput` 的工作流一个）：**
如 `minimax_h3_ref2v(prompt, ref_image_0, ref_image_1, duration=..., ...)`。
模型通常直接调这个，**不用**走 `comfy_run_workflow`。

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

> 也可以在别处构造好工作流 JSON，直接让 AI 调 `comfy_register_workflow` 动态注册，
> 不必每次都进 ComfyUI 界面。支持 UI 格式（界面保存的）和 API 格式。

参考实现见 [`examples/MiniMax_H3_mcp.json`](examples/MiniMax_H3_mcp.json)。

---

## 测试

测试分两半，都不需要 GPU / 真实 ComfyUI：

```bash
# 端口扫描 + 参数注入（纯函数）
python tests/test_ports.py        # 56 项
python tests/test_convert.py      # 33 项

# MCP 服务器集成测试：用 MCP SDK 内存流跑真实 MCP 会话，ComfyUI 换成假的
python tests/test_mcp_server.py   # 84 项（脚本模式）
# 也可用 pytest（8 个 async 用例）
pytest tests/test_mcp_server.py
```

环境：Python ≥ 3.10，服务器侧需 `mcp>=1.2` + `httpx`（已适配 MCP SDK 1.x 与 2.x 的破坏性变更）。

---

## 协议细节

完整的协议设计、节点契约、端口扫描与 JSON Schema 生成、参数注入语义、UI→API 转换规则、
图片来源解析、控制面 HTTP 接口清单、并发与安全、版本兼容，见
[`PROTOCOL.md`](PROTOCOL.md)。

---

## 许可

MIT
