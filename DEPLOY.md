# 部署指南：comfyui-mcp-bridge

从零到可用的部署清单。目标：把 ComfyUI 变成「一张工作流 = 一个 MCP 工具」，
让任意支持 MCP 的 AI 客户端（WorkBuddy / Claude Desktop / Cursor / Cline / Continue …）
直接驱动它生成内容。

---

## 0. 需要什么

| 东西 | 说明 |
|------|------|
| 一台跑起来的 **ComfyUI** | 带 GPU 的 Linux/Windows 都行，本例 `http://<host>:8188` |
| 一张带 `MCPWorkflowInput` 的工作流 | 仓库自带 `mcp_workflows/MiniMax_H3_mcp.json` 可直接用 |
| 一台跑 **AI 客户端** 的机器 | 可以和 ComfyUI 同机，也可以不同机（MCP 服务器只依赖 `mcp` + `httpx`） |
| 远程 shell 权限 | SSH / JupyterLab 终端，用于把插件放进 `custom_nodes/` 并重启 |

> 插件在 ComfyUI 侧**零额外 pip 依赖**（只用 ComfyUI 自带的 aiohttp）。

---

## 1. 架构（一句话）

**单端口（默认，客户端不装东西）：**

```
AI 客户端  ──MCP over HTTP──▶  ComfyUI :8188
                                 └─ /mcp          ← MCP 端点（http_mcp.py）
                                 └─ /mcp/*        ← 控制面 + 7 个节点
                                 └─ 进程内入队 / output/（产物）
```

**双端口（本机开发，可选）：**

```
AI 客户端  ──MCP(stdio)──▶  mcp_server.py（独立进程）
                                │ HTTP
                                ▼
                          ComfyUI :8188
                            ├─ custom_nodes/comfyui-mcp-bridge  ← 控制面 /mcp/* + 7 个节点
                            └─ POST /prompt · GET /history · GET /view（官方接口）
```

一张带 `MCP 工作流入口` 节点的工作流，自动变成一个 MCP 工具（如 `minimax_h3_ref2v`）。

---

## 2. 装 ComfyUI 侧（插件）

本仓库**根目录本身就是 ComfyUI 节点包**（含 `__init__.py`），所以直接克隆到
`custom_nodes/` 即可，不需要再复制任何子目录。

```bash
cd <ComfyUI>/custom_nodes
git clone --depth 1 https://github.com/icjztdhop/comfyui-mcp-bridge-minimaxh3.git comfyui-mcp-bridge
```

也可以用 ComfyUI-Manager → **Install via Git URL**，粘贴同一个仓库地址。

重启 ComfyUI，日志应出现：

```
[MCP Bridge] 已挂上进度旁路捕获
[MCP Bridge] 控制面路由已挂载于 /mcp/*
[MCP Bridge] MCP 端点已挂载：POST/GET/DELETE /mcp（JSON-RPC over HTTP）
[MCP Bridge] 已注册 7 个节点: MCPBooleanInput, MCPFloatInput, MCPImageInput, MCPIntInput, MCPProbe, MCPTextInput, MCPWorkflowInput
```

验证（两个都要通）：

```bash
curl http://127.0.0.1:8188/mcp/ping
# {"ok": true, "pong": true, "version": "1.0.0"}

curl http://127.0.0.1:8188/mcp
# {"name":"comfyui-mcp-bridge","version":"1.0.0","protocolVersion":"2025-06-18",
#  "transport":"streamable-http","tools":18,"note":"..."}
```

装到这一步，**单端口形态就已经可以用了** —— 客户端填 `http://<host>:8188/mcp` 即可，
§3 那节可以整段跳过（那是给本机 stdio 开发准备的）。

> 如果你用便携包（如 ModelScope 上的 `comfy_portable_cuda13.zip`），
> 启动命令需要带上 `LD_LIBRARY_PATH=<便携包>/python/lib`；重启时只 kill ComfyUI 进程，
> 别去重跑外层启动器（有些全家桶启动器会重新拉一遍仓库）。

---

## 3. 装 MCP 服务器侧（AI 客户端那台）· 仅 stdio 形态需要

> **单端口形态请跳过本节。** 上面的插件装完，客户端填一个 URL 就够了，
> 这一节是给「本机开发 / 客户端只支持 command」的场景准备的。

MCP 服务器是**独立进程**，由 AI 客户端以 stdio 拉起，不需要手动常驻。
它只依赖 `mcp` + `httpx`，**不需要 ComfyUI、不需要 GPU、不需要装本仓库的插件**。

三种装法，按「省事 → 可控」排：

### 3.1 一行式（最终用户首选，不用管 Python 环境）

```bash
uv tool run --from git+https://github.com/icjztdhop/comfyui-mcp-bridge-minimaxh3 \
  comfyui-mcp-server
```

`uv` 会自动拉源码、建隔离环境、跑命令（`uvx` 是它的简写）。客户端配置里
`command` 写 `uv`、`args` 写 `["tool","run","--from","git+https://…","comfyui-mcp-server"]`
就行——第一次启动会慢几秒（下载依赖），之后走缓存。

### 3.2 pip 安装（内网 / 想固定版本）

```bash
python -m venv .venv
.venv/Scripts/activate            # Windows
# source .venv/bin/activate       # Linux/macOS
pip install "comfyui-mcp-bridge @ git+https://github.com/icjztdhop/comfyui-mcp-bridge-minimaxh3"
# 或离线：pip install comfyui_mcp_bridge-1.0.0-py3-none-any.whl
```

装完会得到一个 `comfyui-mcp-server` 命令（Windows 是 `Scripts\comfyui-mcp-server.exe`）。
这个 wheel **只含 `mcp_server.py` 一个模块 + 一个入口**，`mcp`/`httpx` 是硬依赖会自动装上。

> 版本对齐：插件和 MCP 服务器是同一个仓库的同一个版本号。升级时两边一起升，
> `GET /mcp/ping` 返回的 `version` 就是插件侧版本，对不上会体现在新工具/新参数缺失上。

### 3.3 直接跑仓库里的脚本（开发/调试用）

```bash
pip install "mcp>=1.2" httpx
python /绝对路径/comfyui-mcp-bridge/mcp_server.py
```

### 3.4 客户端配置

| 字段 | 值 |
|------|-----|
| `command` | 见下（按上面三种装法选一个） |
| `args` | 见下 |
| `env.COMFY_URL` | ComfyUI 地址，跨机就填远程地址（**必填**） |
| `env.COMFY_MCP_INLINE_IMAGES` | `1`（让模型看到图片结果） |
| `env.COMFY_MCP_UPLOAD_LOCAL` | `auto`（跨机时自动把本机图片传过去） |

```jsonc
// 3.1 uvx 一行式
{ "command": "uv",
  "args": ["tool","run","--from","git+https://github.com/icjztdhop/comfyui-mcp-bridge-minimaxh3","comfyui-mcp-server"] }

// 3.2 pip 安装后（Windows 注意用 .exe 全路径）
{ "command": "C:/path/to/.venv/Scripts/comfyui-mcp-server.exe", "args": [] }

// 3.3 直接跑脚本
{ "command": "C:/path/to/.venv/Scripts/python.exe", "args": ["C:/path/to/comfyui-mcp-bridge/mcp_server.py"] }
```

各客户端完整示例见 `examples/clients/`：

- `claude_desktop_config.json` — Claude Desktop
- `cursor_mcp.json` — Cursor
- `cline_mcp_settings.json` — Cline (VS Code)
- `continue_config.yaml` — Continue (VS Code)
- `workbuddy_mcp.json` — WorkBuddy（`~/.workbuddy/mcp.json`）

> **WorkBuddy 专属**：写进 `mcp.json` 后不会自动激活，需要到**连接器管理页（右上角）**
> 找到该 server 点「信任 / 启用」。

---

## 3.5 分发给别人：两半分开给

| | 装在哪 | 怎么给 | 能不能用 pip |
|---|---|---|---|
| **插件**（`/mcp` 端点 + `/mcp/*` 控制面 + 7 个节点） | ComfyUI 那台机器的 `custom_nodes/` | git clone / ComfyUI-Manager Git URL / zip 解压 | ❌ 见下方警告 |
| **MCP 服务器**（`mcp_server.py`，仅 stdio 形态需要） | AI 客户端那台机器 | `uv tool run` / `pip install` / wheel | ✅ 就是给 pip 用的 |

> **单端口形态只需要第一样。** 只装插件、客户端填 `http://<host>:8188/mcp`，
> 对方机器上不用 Python、不用 pip、不用第二个进程。分发时先问一句「你只要能连
> 一个 URL，还是要在本机跑 stdio」，答案不同给的东西完全不同。

**插件分发**（对方只要有 ComfyUI）：

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/icjztdhop/comfyui-mcp-bridge-minimaxh3
# 重启 ComfyUI，日志应出现：
#   [MCP Bridge] 控制面路由已挂载于 /mcp/*
#   [MCP Bridge] MCP 端点已挂载：POST/GET/DELETE /mcp（JSON-RPC over HTTP）
#   [MCP Bridge] 已注册 7 个节点: ...
```

或者在 ComfyUI-Manager 里「Install via Git URL」填同一个地址（已在 `DEPLOY.md` A 章验证）。
离线就打包 `custom_nodes/comfyui-mcp-bridge/` 整个目录发过去，解压即可——**没有 pip 依赖**。

> ⚠️ **不要** `pip install` 这个仓库来「装节点」。仓库根的 `__init__.py` 只在
> 被 ComfyUI 当作节点包加载时才生效；pip 装出来的只有 `mcp_server.py`，
> 控制面根本不会出现（`/mcp/ping` 依旧 404）。

**常见误区：只装一半。** 只装 MCP 服务器、不装插件 → 工具列表基本是空的，
`comfy_upload_image` / `comfy_run_workflow` 全部报错，因为
`/mcp/workflows`、`/mcp/compile`、`/mcp/upload` 都在插件里。
只有 `/history`、`/view`、`/queue`、`/interrupt` 是 ComfyUI 官方接口，
所以「取旧结果 / 看队列 / 中断」能凑合，**生成一定不行**。

**发给不熟的人，给这段就够**：

```
1) 你的 ComfyUI：git clone <repo> 到 custom_nodes/，重启
2) 你的 AI 客户端：装 uv，然后 command=uv、args=["tool","run","--from","git+<repo>","comfyui-mcp-server"]、env 里 COMFY_URL=<ComfyUI 地址>
3) 重启客户端，能看到 minimax_h3_ref2v 工具就通了
```

---

## 4. 权重与磁盘（MiniMax-H3 为例）

插件本身很轻，**重的是模型权重**。示例工作流（`minimax_h3_ref2v`）需要 5 个文件、
约 42GB；权重来源、批量下载命令、以及 `int8_convrot` 对 cu130 的要求，
见 README 的「在一台干净的 GPU 机器上跑通（实测记录）」一节。

---

## 5. 验证（不接 AI，先 curl）

```bash
# 0) MCP 端点自述 —— 客户端连的就是这个，它不通后面全白搭
curl http://127.0.0.1:8188/mcp
# {"name":"comfyui-mcp-bridge","version":"1.0.0","protocolVersion":"2025-06-18",
#  "transport":"streamable-http","tools":18,"note":"..."}

# 1) 控制面
curl http://127.0.0.1:8188/mcp/ping

# 2) 工作流（工具）列表
curl http://127.0.0.1:8188/mcp/workflows

# 3) 只编译，不生成 —— 验证参数注入
curl -X POST http://127.0.0.1:8188/mcp/compile -H 'content-type: application/json' -d '{
  "workflow": "MiniMax_H3_mcp",
  "inputs": {"prompt": "测试", "ref_image_0": "a.png", "ref_image_1": "b.png", "duration": 5}
}'

# 4) 一把梭：编译 + 入队 + 等结果
curl -X POST http://127.0.0.1:8188/mcp/run -H 'content-type: application/json' -d '{
  "workflow": "MiniMax_H3_mcp",
  "inputs": {"prompt": "测试", "ref_image_0": "a.png", "ref_image_1": "b.png"},
  "wait": true
}'
```

- 第 3 步成功说明「桥接」这一半是好的（工作流发现、端口扫描、UI→API 转换、参数注入）。
- 第 4 步失败往往只有两类原因：**权重缺文件**（报错里带文件名和节点 id）或**显存不足**。

---

## 6. 把任意工作流变成工具（进阶）

1. ComfyUI 里拖入 **`MCP 工作流入口 (Workflow)`** 节点，填 `tool_name` / `description` / `output_kind`。
2. 每个要暴露的参数拖一个 `MCP*Input` 节点（图片/文本/整数/浮点/布尔），`name` 即工具参数名。
3. 把端口连到下游节点（或把 widget 提升后连上）。
4. 保存到 `user/default/workflows/`（或插件自带的 `mcp_workflows/`），
   然后让 AI 调 `comfy_refresh_tools`，新工具就出现了。

**必填端口**：勾了 `required_port` 的端口只认当次传入的值，绝不沿用节点残留旧值。
**可选图片端口**：不传值就把那条参考支路从图里摘掉（不是塞一张空白图）。

---

## 7. 故障排查

| 现象 | 处理 |
|------|------|
| `/mcp/ping` 连不上 | ComfyUI 没起 / 端口错；先确认能打开 `http://host:8188` |
| `/mcp` 返回 404 | 插件版本旧（没有 HTTP MCP 端点）或根本没装。升级插件并重启，日志里要有「MCP 端点已挂载」那一行 |
| `/mcp` 返回一大片 HTML | URL 少了 `/mcp`，打到了 ComfyUI Web UI |
| 客户端能连但 `tools/list` 为空 | 插件在，但工作流没扫到；先 `curl /mcp/workflows` 看控制面 |
| 连上但立刻断开、`Empty reply from server` | **本机代理劫持了非标准端口**。服务端默认 `COMFY_HTTP_TRUST_ENV=0`；确实要走代理就设 `COMFY_PROXY`；curl 排查时加 `--noproxy '*'` |
| 入队报 `Prompt has no outputs` | `validate_prompt` 的 `partial_execution_list` 传了 `[]`。已修（必须传 `None`）；旧版本请升级 |
| 入队报队列项字段对不上 / `not enough values to unpack` | ComfyUI 队列项是 5 元组还是 6 元组取决于版本。已按 `SENSITIVE_EXTRA_DATA_KEYS` 探测；旧版本请升级 |
| 校验时每个节点都说「只有 0 个输出」 | 插件内 `object_info` 缺 `output` 槽位（只在插件内路径出现，stdio 走官方接口没事）。已修；旧版本请升级 |
| `queue_status` 报 `get_running_queue` 不存在 | 该版本只有 `get_current_queue()`。已修；旧版本请升级 |
| `/mcp/workflows` 为空 | 工作流没进扫描目录；确认 `custom_nodes/comfyui-mcp-bridge/mcp_workflows/` 有 json，且插件加载日志正常 |
| 客户端看不到工具 | WorkBuddy 没点「信任/启用」；其它客户端没重启；HTTP 形态下还要确认 URL 是 `http://` 不是 `https://` |
| 报 `value_not_in_list ... not in []` | 权重没下 / 名字对不上，按报错里的文件名补齐 |
| 报「找不到工作流 'xxx'」 | `tools/list` 里显示的是**工具名**，磁盘上是**文件名**，两者通常不同。现在两个都认；还不行就按报错里列出的「文件名（工具名 …）」原样拷一个 |
| 报「无法解析图片来源」 | 必填图片端口传了不存在的文件名；可选端口别依赖节点上留的 fallback |
| 长时间没反应 | 看 stderr 日志；客户端支持进度通知的话会显示「已等待 N 秒 / 上限 M 秒 · 正在执行」 |
| 超时返回 `⏳ … prompt_id=xxx` | 正常现象，用 `comfy_wait` 接着等，**别重新提交** |
| 视频出来了但没有首帧预览 | 本机 `ffmpeg` 跑不起来。Windows 上 WinGet/Store 版会在 `Links\ffmpeg.EXE` 放 0 字节 app-alias，`ffmpeg -version` 在 cmd 里能跑、被 `subprocess` 直接调用却报 `WinError 193`。装个真 ffmpeg 或把 `...\WinGet\Packages\...\bin` 加进 PATH |

---

## 8. 仓库结构

```
comfyui-mcp-bridge/                # 仓库根 = ComfyUI 节点包
├── __init__.py                    # 节点入口 + /mcp/* 控制面 + /mcp 端点注册
├── nodes.py                       # 7 个节点（6 个 MCP*Input + 1 个探针）
├── routes.py                      # 控制面 /mcp/*（发现、编译、上传、运行）
├── http_mcp.py                    # MCP over HTTP 协议层（/mcp，手写 JSON-RPC）
├── tool_specs.py                  # 17 个内置工具的唯一定义（stdio 与 HTTP 共用）
├── tool_impl.py                   # 17 个工具的实现（进程内调，HTTP 形态用）
├── mcp_graph.py                   # 纯逻辑：校验、提示、图操作（两版共用）
├── mcp_server.py                  # MCP stdio 服务器（独立进程，只依赖 mcp+httpx）
├── ports.py                       # 端口扫描 + 参数注入 + 可选支路摘除
├── graph_convert.py               # UI→API 转换（点路径输入 / bypass / mute）
├── media.py                       # 图片来源解析（URL / data URI / 路径 / base64）
├── mcp_workflows/
│   └── MiniMax_H3_mcp.json        # 示例工作流（已包装成 MCP tool）
├── tests/                         # 全离线，无需 GPU；含 test_http_mcp.py
├── tools/e2e_http_mcp.py          # 真机端到端验收（纯标准库）
├── skill/                         # 给 agent 的上手包（可单独 zip 分发）
├── examples/clients/              # 各 AI 客户端 MCP 配置
├── PROTOCOL.md                    # 协议细节（含 /mcp 的 JSON-RPC 契约）
└── DEPLOY.md                      # 本文件
```
