# comfyui-mcp-bridge-agent · 上手包

**给 agent 读的，不是给人读的。**

主仓库（`README.md` / `PROTOCOL.md` / `DEPLOY.md` 共 1700+ 行）是给**维护者**看的：
协议怎么设计、路由怎么挂载、UI→API 怎么转换。一个 agent 不需要这些，
它需要的是「用户说了这句话，我该调哪个工具、参数怎么给、什么时候会失败」。

这就是这个包的全部内容。

---

## 里面有什么

```
comfyui-mcp-bridge-agent/
├── SKILL.md                     ← agent 的入口（约 250 行，读完就能干活）
├── references/                  ← 按需查，不要通读
│   ├── tools.md                 17 个内置工具 + 工作流工具：签名 / 返回形状 / 何时用
│   ├── api-graph.md             API 图写法、三种动态类型、探针、时长公式
│   ├── limits.md                实测边界：显存、磁盘、跑得动/跑不动的完整账
│   └── troubleshooting.md       按报错原文查：症状 → 原因 → 动作
├── recipes/                     ← 照抄就能跑
│   ├── 01-用现成工作流.md
│   ├── 02-自己连图.md
│   └── 03-混合生成.md
└── scripts/
    └── doctor.py                一条命令摸清环境（只读，零依赖）
```

**为什么这么分：** 入口必须薄。agent 的上下文有限，把 1700 行文档塞给它等于什么都没塞。
所以 SKILL.md 只放「决策」——选哪条路、什么顺序、哪些事别做；
细节全部推到 `references/`，等真的卡住再查一行。这和 ComfyUI 那 1200 个节点
「当字典查、不通读」是同一个道理。

---

## 三种用法

### ① 装成 skill（推荐）

```bash
cp -r comfyui-mcp-bridge-agent ~/.workbuddy/skills/
```

之后对话里提到「生成视频」「comfyui」等，agent 会自动加载 `SKILL.md`。

其他支持 skill 的客户端（Claude Code 等）同理，放进各自的 skills 目录即可。

### ② 丢进 agent 的工作目录

不想装 skill 就直接把目录放到项目里，让 agent 读 `SKILL.md`：

```
你的项目/
├── comfyui-mcp-bridge-agent/   ← 把它放这儿
└── ...
```

然后一句话：「先读 comfyui-mcp-bridge-agent/SKILL.md，再按里面的步骤做」。

### ③ 只给入口文件

上下文很紧的时候，光把 `SKILL.md` 贴给 agent 也已经够用了——
三条路径、五条铁律、路由表都在里面。`references/` 是加分项，不是必需项。

---

## 前提：MCP 得先接上

这个包假设 `comfy_*` 工具已经可用。**没接上的话，包里任何内容都跑不起来。**

需要两件事，缺一不可：

1. **ComfyUI 侧装插件** —— 拷进 `custom_nodes/` 重启。控制面 `/mcp/*`、MCP 端点 `/mcp`
   和 7 个节点都在插件里
2. **客户端侧接上** —— 二选一：
   - **单端口（推荐，不用装任何东西）**：MCP 服务器类型选 `http`，URL 填 `http://<comfy>:8188/mcp`
   - **stdio（本机开发）**：`command` 指向 `mcp_server.py`，`env.COMFY_URL` 指 ComfyUI 地址

验证（两个都通才算好）：

```bash
curl http://<comfy>:8188/mcp/ping     # 控制面 → {"ok": true, "pong": true, ...}
curl http://<comfy>:8188/mcp          # MCP 端点 → {"name":"comfyui-mcp-bridge", "tools":18, ...}
```

配好之后客户端要**重新加载 MCP server**。WorkBuddy 还要去连接器管理页点「信任 / 启用」，
只写 `mcp.json` 不会自动生效。

完整步骤见主仓库 `README.md` 的「安装」和 `DEPLOY.md`。

---

## 五分钟验收

拿到一台新机器，按这个顺序确认包是不是真的能用：

```bash
# 1. 自检（只读，不占 GPU，不提交任务）
python scripts/doctor.py --url http://<comfy>:8188

# 2. 手上有本仓库的话，再跑一遍协议层端到端
#    （会真跑一张 256px 小图约 1 秒；加 --no-run 跳过 GPU）
python tools/e2e_http_mcp.py --url http://<comfy>:8188 --save ./out

# 3. 如果自检说「现成工作流可跑」，让 agent 按配方 1 走一遍
#    → 应该拿到一个 mp4 + 内联预览 + 参数回显

# 4. 如果自检说「混合生成可跑」，按配方 3 走一遍
#    → 61 秒左右，两个探针分别回 [1,512,512,3] 和 [22,448,448,3]
```

`doctor.py` 的退出码：`0` 至少一条路能跑 / `1` 控制面不通 /
`2` 控制面通了但 `/mcp` 端点不通或没有可用的路。加 `--json` 给程序读。

**自检最该看的四行**：控制面通不通、**MCP 端点通不通**（这一行不过，客户端就一个工具都列不出来）、
显卡总量多少、`diffusion_models` 和 `vae` 里有什么。后两项决定「能不能出视频」，其他都是细节。

---

## 包里的数字都是实测的

`limits.md` 和 `recipes/` 里的体积、耗时、显存、节点数、帧数，全部来自真实跑通或真实失败，
不是估算。比如：

- Krea 2 最小可跑整包 17.0G，那台机器清完只剩 3.5G → **装不下**（差 11G）
- 混合生成跑完 `45408 / 46068 MiB` → **上限就是 SD1.5 这一档**
- `duration=5` 实际出 5.17 秒（帧数对齐到 `%17==5`）
- sd2vid 24 节点 / 31 连线 / 61.0 秒

**这些数字绑定一台具体机器**（L20 46GB / 60GB 盘 / ComfyUI 0.33）。
换机器要重新测——`doctor.py` 就是干这个的。判断**方法**可以照搬，**阈值**不能。

---

## 维护

包源文件在仓库里：`skill/comfyui-mcp-bridge-agent/`。
改完重新打包：

```bash
python tools/pack_skill.py        # 出到仓库外的 comfyui-mcp-bridge-agent-skill.zip
```

tool 列表变了就同步 `references/tools.md`；踩到新坑就补 `troubleshooting.md`；
实测了新数字就更新 `limits.md`。**别在 SKILL.md 里堆细节**——它会变厚，然后就没人读了。
