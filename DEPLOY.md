# 部署指南：comfyui-mcp-bridge

一份从零到可用的完整部署清单。把 ComfyUI 变成「一张工作流 = 一个 MCP 工具」，
让任意支持 MCP 的 AI 客户端（WorkBuddy / Claude Desktop / Cursor / Cline / Continue …）直接驱动它生成内容。

---

## 0. 你需要准备的东西

| 东西 | 说明 |
|------|------|
| `bridge.tar.gz` | 插件安装包（含 `comfyui_mcp_bridge/` 代码 + `examples/` 工作流 + 文档） |
| 一台跑起来的 **ComfyUI** | 本例地址 `http://103.71.69.203:8188`（Linux，portable python） |
| 一台跑 **AI 客户端**的机器 | 可以和 ComfyUI 同机，也可以不同机（MCP 服务器只依赖 `mcp`+`httpx`） |
| 远程 shell 权限 | JupyterLab 终端 / SSH，用于把文件放进 `custom_nodes` 并重启 ComfyUI |

> 本插件 ComfyUI 侧**零额外 pip 依赖**（只用 ComfyUI 自带的 aiohttp）。

---

## 1. 架构（一句话）

```
AI 客户端  ──MCP(stdio)──▶  mcp_server.py（独立进程）
                                │ HTTP
                                ▼
                          ComfyUI :8188
                            ├─ custom_nodes/comfyui_mcp_bridge   ← 控制面 /mcp/* + 6 个节点
                            └─ POST /prompt · GET /history · GET /view（官方接口）
```

一张带 `MCP 工作流入口` 节点的工作流，自动变成一个 MCP 工具（如 `minimax_h3_ref2v`）。

---

## A. 推荐方案：发布到 GitHub + ComfyUI-Manager 安装（Git 安装）

> 本仓库的**根目录本身就是 ComfyUI 节点包**（含 `__init__.py`），所以 ComfyUI-Manager 用
> 「Git URL 安装」克隆后，直接落在 `custom_nodes/<repo-name>/`，无需再手动复制 `comfyui_mcp_bridge/` 子目录。

### A.1 推送到 GitHub（本地仓库已就绪）

仓库已 `git init` 并提交（分支 `main`，20 个文件）。你只需加 remote 并推送：

```bash
cd <本仓库目录>
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

- 在 GitHub 新建**空仓库**（不要勾选 README / LICENSE / .gitignore），保持空仓库直接 push。
- 本地分支已命名为 `main`，与 GitHub 默认分支一致，避免 clone 到空 `main` 的坑。

### A.2 在 ComfyUI 里 Git 安装

1. 打开 ComfyUI → 顶部 **Manager** → **Install via Git URL**（或在 Custom Nodes 列表搜索）。
2. 粘贴仓库 URL：`https://github.com/<你的用户名>/<仓库名>.git`
3. 点安装，等待完成后按提示 **Restart** ComfyUI。
4. 启动日志应出现 `[MCP Bridge] 已注册 6 个节点`；浏览器访问 `http://<comfy>:/8188/mcp/ping` 返回 `ok`。

> 节点侧零额外 pip 依赖，Manager 的 `pip install -r requirements.txt` 只会读到注释，不会失败。

### A.3 配置 MCP 客户端

见「3. 本地 MCP 服务器部署」与 `examples/clients/`，把 `mcp_server.py` 路径与 `COMFY_URL` 填好即可。

---

## 2. 远程 ComfyUI 安装（插件侧）

> 所有脚本在 `examples/deploy/` 下，可直接下载到远程执行。脚本里路径变量已按本例
> （`/root/comfy_portable/ComfyUI/custom_nodes` + `/root/bridge.tar.gz`）填好，按需改。

### 步骤 2.1 上传安装包
把 `bridge.tar.gz` 传到远程（JupyterLab 左上角 **Upload**，或 `scp`）。放到 `$TARBALL` 指向的路径。

### 步骤 2.2 安装插件  →  `examples/deploy/01_install_plugin.sh`
解压 `comfyui_mcp_bridge/` 到 `custom_nodes/`，并把示例工作流放进两个扫描目录（兼容）。

### 步骤 2.3 重启 ComfyUI  →  `examples/deploy/02_restart_comfy.sh`
**不要重跑 `/root/main.py`**（那是 HOPStudio modelscope 全家桶启动器，会重新克隆仓库）。
本脚本只 kill ComfyUI 子进程，再用 portal python 手动拉起。

### 步骤 2.4 验证  →  `examples/deploy/03_verify.sh`
期望：`/mcp/ping` 返回 `ok`、`/mcp/workflows` 列出 `minimax_h3_ref2v`、`/mcp/compile` 返回 200。

---

## 3. 本地 MCP 服务器部署（让 AI 能连）

MCP 服务器是**独立进程**，由 AI 客户端以 stdio 拉起，无需手动运行。

### 步骤 3.1 装依赖  →  `examples/deploy/setup_local_mcp.sh`
在本机建 venv 并 `pip install "mcp>=1.2" httpx`。

### 步骤 3.2 写客户端配置
把 `examples/clients/<你的客户端>.json` 里的：
- `command` → 你刚建好的 venv 里的 python（如 `.venv_mcp/Scripts/python.exe`）
- `args[0]` → `mcp_server.py` 的绝对路径
- `env.COMFY_URL` → 你的 ComfyUI 地址（跨机就填远程地址）

各客户端配置文件：
- `examples/clients/claude_desktop_config.json` — Claude Desktop
- `examples/clients/cursor_mcp.json` — Cursor
- `examples/clients/cline_mcp_settings.json` — Cline (VS Code)
- `examples/clients/continue_config.yaml` — Continue (VS Code)
- `examples/clients/workbuddy_mcp.json` — WorkBuddy（`~/.workbuddy/mcp.json`）

### 步骤 3.3 启用（WorkBuddy 专属）
WorkBuddy 写入 `mcp.json` 后**不会自动激活**，需到**连接器管理页（右上角）**找到该 server 点
「信任 / 启用」。启用后，对话里让模型调用 `minimax_h3_ref2v` 即可。

> 其它客户端（Claude/Cursor 等）重启客户端即生效；这是标准 MCP，任何兼容客户端都能接。

---

## 4. 如何使用（端到端）

**A. 不接 AI，curl 直测（验证部署）：**
```bash
curl http://127.0.0.1:8188/mcp/ping
curl http://127.0.0.1:8188/mcp/workflows
curl -X POST http://127.0.0.1:8188/mcp/compile -H 'content-type: application/json' \
  -d '{"workflow":"MiniMax_H3_mcp","inputs":{"prompt":"测试","ref_image_0":"a.png","ref_image_1":"b.png"}}'
```

**B. 接上 AI，自然语言驱动：**
> 用 minimax 做一个 5 秒的视频，参考图用 `C:/x/a.png` 和 `C:/x/b.png`，提示词是 "a cat dancing"

模型会自动调用 `minimax_h3_ref2v(prompt=..., ref_image_0=..., ref_image_1=..., duration=5.0)`。
服务器自动：编译 → 入队 ComfyUI → 等结果 → 下载产物 → **内联回给模型看**。

**C. ComfyUI 在别的机器（你的现状）：** 本机只跑 `mcp_server.py`，`COMFY_URL` 填远程地址即可。

---

## 5. 其他 AI 如何连接（通用字段）

任何支持 MCP 的客户端，配置三元组都一样：

| 字段 | 值 |
|------|-----|
| `command` | python（装了 mcp+httpx 的解释器） |
| `args` | `["/绝对路径/comfyui-mcp-bridge/mcp_server.py"]` |
| `env.COMFY_URL` | ComfyUI 地址 |
| `env.COMFY_MCP_INLINE_IMAGES` | `1`（让模型看到生成结果，推荐） |
| `env.COMFY_MCP_UPLOAD_LOCAL` | `auto` |

更多客户端细节见 `README.md` 的「其他 AI 如何连接」章，以及 `examples/clients/`。

---

## 6. 把任意工作流变成工具（进阶）

1. ComfyUI 里拖入 **`MCP 工作流入口 (Workflow)`** 节点，填 `tool_name` / `description` / `output_kind`。
2. 每个要暴露的参数拖一个 `MCP*Input` 节点（图片/文本/整数/浮点/布尔），`name` 即工具参数名。
3. 把 `name` 连到下游节点的 widget。
4. 保存工作流到 `user/default/workflows/` 或插件 `mcp_workflows/`，`comfy_refresh_tools` 后即出现新工具。

**必填端口语义：** 勾了 `required_port` 的端口只认当次传入的值，绝不沿用节点残留旧值。

---

## 7. 故障排查

| 现象 | 处理 |
|------|------|
| `/mcp/ping` 连不上 | ComfyUI 没起 / 端口错；先确认 ComfyUI 在跑 |
| `/mcp/workflows` 为空 | 工作流没放进扫描目录；看 `03_verify.sh`，确认 `mcp_workflows/` 有 json |
| 客户端看不到工具 | WorkBuddy 没点「信任/启用」；其它客户端没重启 |
| 节点报 `无法解析图片来源` | 图片端口传了不存在的文件名；可选端口别留默认文件名，见 README「必填端口语义」 |
| 代理告警 `Cannot connect to 103.71.69.203:17890` | 仅影响 ComfyUI-Manager 在线更新，不影响桥接，可忽略 |

---

## 8. 文件清单（本仓库 = Git 安装源）

```
comfyui-mcp-bridge/                # 仓库根目录 = ComfyUI 节点包
├── DEPLOY.md                      # 本文件
├── README.md                      # 架构 / 配置 / 使用 / 其他 AI 连接
├── PROTOCOL.md                    # 协议细节（节点契约、参数注入、转换规则）
├── pyproject.toml                 # setuptools，含 comfyui-mcp-server 入口
├── requirements.txt               # 仅注释：节点侧无额外 pip 依赖
├── .env.example
├── .gitignore
├── __init__.py                    # 节点入口 + /mcp/* 路由注册
├── nodes.py                       # 6 个 MCP*Input 节点
├── routes.py                      # 控制面 /mcp/*（已修复 plugin_dir 扫描路径）
├── ports.py                       # 端口扫描 + 参数注入
├── graph_convert.py               # UI→API 转换
├── media.py                       # 图片解析
├── mcp_server.py                  # MCP stdio 服务器（独立进程）
├── mcp_workflows/
│   └── MiniMax_H3_mcp.json        # 示例工作流（已包装成 MCP tool）
└── examples/
    └── clients/                   # 各 AI 客户端 MCP 配置
        ├── claude_desktop_config.json
        ├── cursor_mcp.json
        ├── cline_mcp_settings.json
        ├── continue_config.yaml
        └── workbuddy_mcp.json
```

> 远程手动安装用的 `examples/deploy/*.sh` 与 `bridge.tar.gz` 在「发布用 tarball」里单独打包，
> 不在本 Git 仓库中——Git 安装（A 章）无需它们。
