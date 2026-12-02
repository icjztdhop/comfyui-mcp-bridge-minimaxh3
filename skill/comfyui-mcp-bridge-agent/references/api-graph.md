# API 图：怎么写、怎么不写错

## 格式

```text
{
  "节点ID": {"class_type": "节点类型名", "inputs": { ... }}
}
```

- `节点ID` 是**字符串**，自己起，习惯用 `"1"` `"2"` `"10"`（留空隙方便插入）
- `inputs` 里，**填值**就是字面量，**连线**就是 `["源节点ID", 输出slot序号]`
- slot 序号**从 0 开始**，顺序看 `comfy_node_schema` 的 `outputs[].index`

为什么不用界面导出的 UI 格式：API 格式下「端点有没有连上」就等于「那个引用指得到吗」，
不需要第二套 `links` 数组来交叉验证。少一个能写错的地方。

---

## 起手：从 schema 生成 inputs

正确的做法不是凭记忆写 `inputs`，而是：

1. `comfy_node_schema(class=...)` 拿到输入表
2. 只把**能直接填值**的必填项按默认值填上
3. 需要连线的项（`must_connect`）先空着，等你连

`tools/e2e_graph.py` 里的 `widgets_from(schema)` 就是干这个的，可以直接借鉴这个思路。

---

## 三种动态类型（新版本 ComfyUI 才有）

旧节点都是固定类型，写死就行。新的 V3 节点有三种花样，**不处理就会「校验过了但入队被拒」**。

### `COMFY_MATCHTYPE_V3` — 通配
"接什么就是什么"，常见于 switch / 选择类节点。校验时当 `*` 处理，不要因为它不是具体类型就判错。

### `COMFY_AUTOGROW_V3` — 可增长输入组
图里写成**点号子字段**：

```json
{
  "14": {"class_type": "MiniMaxH3ReferenceToVideo",
         "inputs": {"ref_images.ref_image_0": ["6", 0],
                    "ref_images.ref_image_1": ["9", 0]}}
}
```

**⚠️ 最大的坑：子字段按位对齐，不能跳。**

`ComfyMathExpression` 的 `values` 是个 autogrow 组，成员是 `a`、`b`、`c`…
你只想传第二个参数时**不能**只写 `values.b`：

```json
{"class_type": "ComfyMathExpression", "inputs": {"values.b": ["7", 0], "expression": "..."}}
```

入队会拒：`Required input is missing a`。因为组内是**位置对齐**的——`b` 存在意味着 `a` 必须先存在。
正确写法是把前面的一起给（`values.a` + `values.b`），或者用 `intentional_empty=["3.values"]` 整组声明留空。

静态校验**不一定**能抓到这类问题（它看到的是"有个子字段给了"，看不出位序缺失）。
所以碰到 autogrow 节点，写完**必须真提交一次**才知道对不对。这是唯一必须靠实测的一类错误。

查子字段名：`comfy_node_schema` 返回里这个输入会带 `values.a` / `values.b` 这样的键。

### `COMFY_DYNAMICCOMBO_V3` — 带子字段的组合
主选项选了 A，才会冒出 A 专属的子字段。`SaveVideo` 的 `format.codec` 就是：

```json
{
  "25": {"class_type": "SaveVideo",
         "inputs": {"video": ["24", 0], "filename_prefix": "video/out",
                    "format": "auto", "format.codec": "auto",
                    "codec": "auto", "bit_depth": 8}}
}
```

主字段和子字段**都要写**。只写子字段等于没选父选项。

---

## 输出节点

图里必须至少有**一个**节点能让 ComfyUI 把结果登记到 `/history`，否则跑完什么也拿不到。

| 类型 | 输出节点 |
|---|---|
| 图片 | `SaveImage` |
| 视频 | `SaveVideo`（上游通常要先 `CreateVideo`） |
| 音频 | `SaveAudio` |

`CreateVideo` 需要 `images` + `audio` + `fps`；MiniMax 这类带音轨的模型，
音频要从 `VAEDecodeAudio` 来，别漏。

---

## 探针 `MCPProbe`

```json
{
  "7": {"class_type": "MCPProbe",
        "inputs": {"label": "sd_image", "value": ["6", 0], "max_images": 1}}
}
```

| 输入 | 说明 |
|---|---|
| `label` | 快照名，会出现在返回结果里，也做文件名前缀 |
| `value` | 要看的任意值（IMAGE / LATENT / AUDIO / STRING / 其它） |
| `passthrough` | 默认 true，原样输出，**所以插进去不用改下游连线** |
| `max_images` | IMAGE 批次最多存几张，默认 4（避免一次刷出几百 MB） |

返回值按类型不同：
- **IMAGE** → `shape / dtype / min / max / mean` + `output/mcp_probes/*.png` 快照
- **LATENT** → 统计量
- **AUDIO** → 存 wav
- **字符串** → 原样回传

`mean` 接近 0 就是全黑——一眼看出采样器没起作用。这比"存下来再读回来"省一次 IO 和一次提交。

探针是**输出节点**（`OUTPUT_NODE=True`），所以它自己能进 `/history`，
MCP 侧不需要任何额外接口就能取回。

---

## 时长表达式（MiniMax-H3）

`duration → length(帧数)` 由 `ComfyMathExpression` 算，公式：

```
max(5, round(a * 24)) + (5 - (max(5, round(a * 24)) % 17)) % 17
```

意思是向上对齐到「帧数 %17 == 5」。所以**实际时长总比你要的长一点**：

| 你要 | 实际帧数 | 实际时长 |
|---|---|---|
| 2 秒 | 56 | 2.33 秒 |
| 5 秒 | 124 | 5.17 秒 |
| 10 秒 | — | 10.12 秒 |
| 0.25 秒（测试用） | 5 | 0.21 秒 |

不用公式也行，直接把 `length` 填成整数帧数。要精确控制秒数就自己算帧数。

图里连法是：

```json
{
  "15": {"class_type": "ComfyMathExpression",
         "inputs": {"values.a": ["16", 0], "expression": "max(5, round(a * 24)) + ..."}},
  "16": {"class_type": "MCPFloatInput", "inputs": {"name": "seconds", "value": 0.5}}
}
```

`comfy_run_graph` 回显时会把它展开成 `5.length ←6 ComfyMathExpression(value=0.25, expression='...')`，
看到 `value=0.25` 就知道表达式真的按你给的参数算了。

---

## 类型不匹配怎么修

校验报"类型不匹配"时，先确认**是不是自己数错了 slot**。常见错法：

| 你以为 | 实际 |
|---|---|
| `CheckpointLoaderSimple` 输出 VAE 在 index 0 | MODEL=0 / CLIP=1 / **VAE=2** |
| `VAEDecode` 输出 LATENT | 输出 **IMAGE** |
| `MiniMaxH3ReferenceToVideo` 输出视频文件 | 输出 **LATENT**（要再过 VAE 解码） |

不确定就 `comfy_node_schema` 看 `outputs` 数组，不要背。

---

## 混合生成时不要落盘

第一段的 `IMAGE` 直接连第二段的图像输入端口：

```text
"6":  {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}}
"14": {"class_type": "MiniMaxH3ReferenceToVideo",
       "inputs": {"ref_images.ref_image_0": ["6", 0], ... 其余输入略 }}
```

（这两行是摘录，完整可跑的图见 `recipes/03-混合生成.md`。）

不要 `SaveImage` → `LoadImage`。多一次磁盘往返、多一次解析，还可能踩文件名冲突。
一个 `prompt` 里跑完，探针照样能看中间那张图。
