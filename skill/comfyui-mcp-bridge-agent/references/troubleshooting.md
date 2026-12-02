# 症状 → 原因 → 动作

按你**看到的那行字**查。每条都是从真实故障里挖出来的，不是推测。

---

## MCP 没接上

**症状**：工具列表里没有任何 `comfy_*` 工具，模型说"我无法生成视频"。

**原因**：客户端那边根本没连上 MCP。「连不上」有两种形态，先分清是哪种。

### 先判断：客户端填的是命令还是 URL

| 客户端配置长什么样 | 形态 | 连不上的表现 |
|---|---|---|
| `command` + `args` 指向 `mcp_server.py` | stdio | 通常还能列出 `comfy_connection_problem` 告诉你为什么 |
| `url: http://<host>:8188/mcp` | HTTP 单端口 | **连 `tools/list` 都失败**，一个工具都没有 |

### 形态 1：stdio（`mcp_server.py`）

MCP 服务器没被客户端拉起，或配错了 `command` / `args`。告诉用户需要两步（缺一不可）：

1. ComfyUI 侧装插件（控制面 `/mcp/*` 和节点都在插件里，**不是可选的**）
2. AI 客户端侧配 MCP server，`env.COMFY_URL` 指向 ComfyUI 地址

配好后客户端要**重新加载 MCP server**（WorkBuddy 还要在连接器管理页点"信任/启用"）。
验证：`curl http://<comfy>:8188/mcp/ping` 应返回 `{"ok": true, "pong": true, ...}`。

### 形态 2：HTTP 单端口（`/mcp`）

**这里没有诊断工具可用** —— HTTP 形态的"MCP 服务器"就是 ComfyUI 本身，
它挂了就是彻底连不上，塞不进任何东西。只能让用户按顺序确认：

```bash
# ① 端点是不是活的（自述，含协议版本和工具数）
curl http://<host>:8188/mcp
# {"name":"comfyui-mcp-bridge","version":"1.0.0","protocolVersion":"2025-06-18",
#  "transport":"streamable-http","tools":18,...}
```

| `curl` 的结果 | 含义 | 动作 |
|---|---|---|
| 返回上面那段 JSON | 端点好的，问题在客户端侧 | 查客户端 URL 有没有写错（少了 `/mcp`、路径写成 `/mcp/`、用了 https）、有没有加多余 header |
| 404 | ComfyUI 起着，但插件没装或版本旧 | 装/更新插件并重启 ComfyUI |
| 000 / 连接被拒 | ComfyUI 没起，或端口不对 | 查进程和端口 |
| 返回 HTML 一大片 | 打到了 ComfyUI 的 Web UI 根路径 | URL 少了 `/mcp` |
| `Empty reply from server` | 本机全局代理劫持 | `curl` 加 `--noproxy '*'`；客户端所在机器同理 |

装好插件后，ComfyUI 启动日志里必须有这一行，没有就是没挂上：

```
[MCP Bridge] MCP 端点已挂载：POST/GET/DELETE /mcp（JSON-RPC over HTTP）
```

要一次验完整个链路（协议、工具、坏图拦截、真跑一张图），用仓库里的：

```bash
python tools/e2e_http_mcp.py --url http://<host>:8188
```

加 `--no-run` 跳过 GPU，加 `--save ./out` 把内联回来的图存下来人工核对。

---

## 只有 `comfy_connection_problem`

**这条只适用于 stdio 形态**；HTTP 形态下连不上就是个空工具列表，没有这个占位工具。

**症状**：工具列表最前面出现 `comfy_connection_problem`，工作流工具全没了。

**原因**：MCP server 起来了，但连不上 ComfyUI。原因在它的返回文本里。

**动作**：调它。常见三种：

| 返回里说 | 怎么办 |
|---|---|
| 连接被拒 / 超时 | ComfyUI 进程没起，或端口不对。查 `COMFY_URL` |
| `Empty reply from server` / 连上立刻断 | **本机全局代理劫持了 8188**。设 `COMFY_HTTP_TRUST_ENV=0`（默认就是），要过代理显式写 `COMFY_PROXY` |
| 404 | 连上了但插件没装 → 只剩官方接口，没有 `/mcp/*` |

> 代理这条特别坑：TCP 能连上，然后立刻断，看起来像"服务挂了"。
> 默认 `trust_env=0` 就是为了躲它，别为了"能过代理"把它打开。

---

## `明明列出来了却说找不到`

**症状**：`comfy_list_workflows` 里清楚写着 `minimax_h3_ref2v`，调 `comfy_run_workflow` 却 404。

**原因**：工具名和文件名是两回事。磁盘上是 `MiniMax_H3_mcp.json`，
工具名是节点里填的 `minimax_h3_ref2v`。

**动作**：这不是 bug（早先的版本确实只认文件名，已经修了）。
现在两个都认。**优先直接调工作流自己的工具**，不要绕 `comfy_run_workflow`。

---

## `没有这个工具：minimax_h3_ref2v`

**症状**：`tools/list` 里明明有 `minimax_h3_ref2v`，`tools/call` 却回
「没有这个工具」。注意和上一条的区别：上一条是 `comfy_run_workflow` 报 404，
这一条是**直接调工作流工具就被拒**。

**原因**：插件版本旧。早先 `tools/list` 和 `tools/call` 各扫各的，
列表里包含工作流工具，分发却只认 17 个内置的 —— 工作流工具永远调不动。
（这正是 `tools/e2e_http_mcp.py --workflow <名字>` 这一段存在的理由：
前八段全绿也发现不了它。）

**动作**：升级插件并重启 ComfyUI。新版分发顺序是「先查内置、再查工作流索引」，
未知工具的错误文案里还会列出当前可用的工作流工具名。
装好后用 `--workflow` 跑一遍验收确认。

---

## `Required input is missing a`

**症状**：校验通过了，入队被拒，报某个 autogrow 子字段缺失。

**原因**：`COMFY_AUTOGROW_V3` 的组内成员**按位对齐**。你只写 `values.b`，等于跳过了 `values.a`。

**动作**：把前面的一起给（`values.a` + `values.b` + …），或者
`intentional_empty=["3.values"]` 整组声明留空。

**这类错误静态校验抓不到**——它只看到"有个子字段给了"，看不出位序缺失。
所以写 autogrow 节点后**必须真提交一次**。这是唯一躲不过实测的一类错。

---

## 校验通过，但节点名/模型名报错

**症状**：`Node 'KSamplerX' not found` 或 `Value not in list: 'xxx.safetensors'`。

**原因**：名字写错。节点名和模型文件名都是**精确匹配**，大小写敏感。

**动作**：

- 节点 → `comfy_node_catalog(query="sampler")`
- 模型 → `comfy_list_models(query="minimax")`

报错信息里会给出「共 N 个可选 + 最接近的是 X」，直接抄那个名字。
**不要**根据报错猜"大概是拼写问题"然后自己改——用查的那个。

---

## 跑得"太快了"，1 秒就返回

**症状**：明明是个 60 秒的视频任务，提交后立刻说完成。

**原因**：**ComfyUI 执行缓存命中**。完全相同的 prompt 会直接返回上次的结果，不重算。

**动作**：这不是故障。想真跑一遍就改一个会改变图的值——最省事的是改 `seed`。
汇报时要说清"这次命中了缓存"，别让用户以为新生成了一张。

---

## 超时了，但任务还在跑

**症状**：返回 `⏳ … prompt_id=xxx`，或客户端工具超时。

**原因**：等待上限到了，GPU 还在算。

**动作**：

```
comfy_run_graph(prompt_id="xxx")   # 或 comfy_wait(prompt_id="xxx")
```

**绝对不要重新提交。** 那会让 GPU 从头再算一遍，还会堵住队列。

预防：长任务（视频 > 3 分钟）先 `wait=false` 拿 `prompt_id`，再分段 `comfy_wait`。

---

## `prompt_id` 查不到结果了

**原因**：ComfyUI 重启过，`/history` 是内存里的，重启即清空。

**动作**：只能重跑。先 `comfy_queue_status` 确认队列是空的（不是还在跑）。

---

## 显存不够 / OOM

**症状**：`CUDA out of memory` / `Allocation on device` 失败。

**动作**：按顺序试，别一上来就换模型：

1. **降分辨率**。面积减半 = 显存约减半，视频尤其明显（448² → 384²）
2. **降帧数**。`length` / `duration` 减半
3. **换更小的量化**。`comfy_list_models` 看有没有 int8/fp8 变体
4. **拆成两次执行**。混合生成的图尤其需要——两套模型同时驻留会撞墙

诊断包里会给显卡型号和显存总量，先看那个数字再判断该降多少。

---

## 磁盘满

**症状**：`No space left on device`，或保存到一半失败。

**动作**：清理 release 空间。注意**别删模型**——那是最大的资产，而且重下要很久。
优先级：`output/` 里的历史产物 > `temp/` > pip 缓存。

能腾出的量通常很小（实测清 pip 缓存 + 临时文件只有 0.1GB）。
如果差得多，只能扩盘，别指望"清理一下就够了"。

---

## 视频没有首帧预览 / "抽不到首帧"

**症状**：结果里有视频路径，但没有内联预览图，或提示 ffmpeg 不可用。

**原因**：本机没有能跑的 `ffmpeg`。Windows 上尤其坑：WinGet 装的 `ffmpeg` 在
`Links\ffmpeg.EXE` 是个 **0 字节 app-alias 占位符**，`shutil.which` 会当答案返回，
一启动就 `WinError 193`。

**动作**：不影响视频本身（视频已经在服务器上生成好了）。要让预览生效就装一个真 ffmpeg，
或者干脆不看预览——探针能给中间帧。

---

## 图片端口"少一张"的困惑

**症状**：传了 2 张参考图，但感觉第 2 张没生效。

**原因**：没勾 `required_port` 的可选图片端口，**不传值会被从图里整条摘掉**
（断开下游连线、连端口节点一起删）。这是**故意设计**——

"少一张参考图"和"给一张空白图"是两回事。塞空白图只会污染条件、拖慢采样。

**动作**：确认你确实传了每一张。要退回"沿用节点旧值"的老行为，
编译时传 `prune_optional=false`（`overrides` 里改）。

---

## 验证顺序（别跳步）

出问题时按这个顺序，每一步只验一件事：

```
1. comfy_queue_status                    # 通道通不通
2. comfy_list_workflows                  # 工具注册对不对
3. comfy_list_models                     # 模型在不在
4. comfy_validate_graph(graph)           # 图本身对不对（零成本）
5. comfy_run_graph(graph, wait=false)    # 能不能入队
6. comfy_wait(prompt_id)                 # 能不能跑完
```

卡在哪一步，问题就只在那一步。第 4 步能过、第 5 步被拒，基本就是 autogrow 或模型名。
