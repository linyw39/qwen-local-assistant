# Qwen 本地助手（qwen-local-assistant）

跑在你自己 Windows 电脑上的中文优先本地 AI 助手，基于 **Ollama + Qwen**，纯 Python 标准库实现（零第三方依赖、无需安装任何 pip 包、无 API Key）。

集成本地聊天、识图/OCR、Bing 联网搜索、安全的本地文件操作、**本地画图（ComfyUI + SD1.5）**，以及面向大文件/大目录的**分片压缩摘要**。

## 特性

- **本地对话**：默认 `qwen3:4b-instruct`（`/big` 切 7B，`/fast` 切 3B），每轮注入当前电脑时间，时间类问题直接读系统时钟回答。
- **识图 / OCR**：`qwen3-vl:4b`，支持 `/image`、`/research`（识图后联网）、把图片拖到启动脚本上。
- **本地画图**：直接说“画一张……”或 `/draw <描述>`。本地 Qwen 先把中文描述转成英文提示词，再调用本机 ComfyUI（Stable Diffusion 1.5）出 512×512 的图（约 10～20 秒；说“横版/竖版”可切 768×512 / 512×768），存到桌面 `AI画图` 文件夹并自动打开。需要另外装好 ComfyUI 便携版和 SD1.5 模型，路径可用 `COMFY_DIR` / `COMFY_URL` 等环境变量改。
- **Bing 联网**：自动判断事实/时效问题走搜索，并列出参考来源；支持 `/web` 强制搜索、`/url` 读指定网页。
- **本地文件操作**：
  - 只读（`ls` / `read` / `find`）直接执行；
  - 写入（`mkdir` / `write` / `append` / `rename` / `move` / `copy` / `delete` / `organize`）必须**先出计划、用户输入 y 确认**；
  - 改动前自动把受影响文件备份到程序目录的 `backups/`，支持 `/undo` 撤销；
  - 禁止操作系统目录和程序自身目录（`C:\Windows`、`C:\Program Files`、`app/`、`models/`、`backups/` 等）。
- **追问不丢上下文**：说完一个路径后，接着问“你看看里面内容？”会自动沿用上一轮路径。
- **旧对话自动压缩**：历史超过条数/字数预算时，不直接丢弃，而是先用本地模型把最早几轮压成要点放进会话背景笔记（类似主流 coding agent 的 auto-compact）。
- **路径安全**：写入/读取校验同时检查 `abspath` 与 `realpath`，防止通过目录联接（junction/符号链接）绕过禁用目录。
- **大文件 / 大目录精读压缩**：
  1. 先只读**文件名/大小/路径**做第一轮筛选，让模型挑出最值得精读的文件（最多 8 个，跳过图片/二进制/明显日志；模型失败时有规则兜底）；
  2. 被选中的文本按 2400 字分片，每片让本地模型压缩成约 250 字要点，**边读边写入**临时摘要文件 `summaries/summary_<时间>.md`；
  3. 单文件最多读 4 片；摘要超过 800 字自动合并再压；
  4. 总摘要超过上下文预算（默认约 2867 字）时整体再压缩一轮并写回临时文件；
  5. 最后**重新读取磁盘上的临时摘要文件**生成回答。
  - 单次上限：24 个分片；图片与无法解析的文件会标注“未读取”。
- **随时 Ctrl+C 中断**：运行中按 Ctrl+C 取消当前操作回到输入提示符；已压缩的部分摘要保留在 `summaries/`。
- **中文路径处理**：自动处理 `D:\Projects这个文件夹里面是什么` 这种路径与说明粘在一起的输入。

## 环境要求

1. **Python 3.10+**（仅用标准库，Windows 自动用 `-X utf8` 启动）。
2. **Ollama**：安装并启动服务（`ollama serve` 或 Ollama 桌面应用，监听 `127.0.0.1:11434`）。
3. 拉取模型（按需，至少默认文本模型）：

   ```bash
   ollama pull qwen3:4b-instruct
   ollama pull qwen2.5:7b-instruct-q4_K_M   # /big
   ollama pull qwen2.5:3b-instruct-q5_K_M   # /fast
   ollama pull qwen3-vl:4b                  # 识图
   ```

4. （可选）PDF 文本抽取需要系统里有 `pdftotext`（poppler）；没有也能跑，只是 PDF 会标注无法读取。

## 运行

Windows 双击 `assistant.cmd`，或：

```bash
python -X utf8 assistant.py
```

也可以在命令行直接带问题：`python -X utf8 assistant.py 现在几点了`。

## 命令

| 命令 | 说明 |
|---|---|
| `/web <问题>` | 强制联网搜索 |
| `/chat <问题>` | 强制纯本地回答 |
| `/image <图片路径> [问题]` | 识图 / OCR |
| `/research <图片路径> [问题]` | 识图后联网查资料 |
| `/url <网址> [问题]` | 读取指定网页并回答 |
| `/draw <描述>` | 本地画图（ComfyUI + SD1.5），直接说“画一张……”也会触发 |
| `/file <指令>` | 文件操作（读写/整理/搜索/新建等） |
| `/undo` | 撤销上一次文件操作（从自动备份还原） |
| `/big` `/fast` `/default` `/model` | 切换 / 查看文本模型 |
| `/ctx 4096\|6144\|8192\|16384` | 调整上下文窗口（默认 8192） |
| `/context` | 查看当前上下文用量 |
| `/stopvision` | 卸载视觉模型释放显存 |
| `/about` `/help` `/clear` `/exit` | 能力介绍 / 帮助 / 清空会话 / 退出 |

## 自动路由规则（直接输入问题时会自动判断）

- 文本里出现**真实存在的本地路径** → 文件模式（列目录/读文件等）；追问“里面内容”等沿用上一轮路径。
- 含“内容/总结/看看/读一下/分析”等 + 路径 → 进入**精读压缩摘要**流程。
- 时间类问题（现在几点、今天几号、星期几、今年哪年）→ 直接读系统时钟回答，不联网。
- 含“最新/今天/新闻/价格/版本/下载/教程”等或问号句 → Bing 联网。
- 含写作/代码/算法关键词或闲聊 → 纯本地模型。
- 说“画一张……/画个……”或 `/draw` → 本地画图（ComfyUI + SD1.5）。
- 图片路径 → 识图；网址 → 读网页。

## 环境变量（可选）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `TEXT_MODEL` | `qwen3:4b-instruct` | 默认文本模型 |
| `BIG_MODEL` | `qwen2.5:7b-instruct-q4_K_M` | `/big` 模型 |
| `FAST_MODEL` | `qwen2.5:3b-instruct-q5_K_M` | `/fast` 模型 |
| `VISION_MODEL` | `qwen3-vl:4b` | 识图模型 |
| `WEBCHAT_MODEL` | `qwen2.5:7b-instruct-q4_K_M` | 联网总结模型 |
| `OLLAMA_BASE` | `http://127.0.0.1:11434` | Ollama 服务地址（统一供四个脚本使用） |
| `COMFY_URL` | `http://127.0.0.1:8188` | 本地 ComfyUI 服务地址 |
| `COMFY_DIR` | `D:\creative_env\ComfyUI_cu126\ComfyUI_windows_portable` | ComfyUI 便携版目录（没启动时会自动拉起） |
| `DRAW_OUT_DIR` | 桌面 `AI画图` | 画图输出目录 |

## 目录结构

```
assistant.py     主入口：REPL、命令、路由、本地聊天/识图/联网编排
fileagent.py     文件代理：路径校验、JSON 计划、确认/备份/撤销、find/ls/read、精读压缩摘要
ask_web.py       Bing 搜索 + 网页正文提取 + 来源整理
ask_image.py     识图（Ollama 原生 chat API）
draw_image.py    本地画图：Qwen 转英文提示词 + 调用 ComfyUI (SD1.5) + 存图到桌面 AI画图 文件夹
assistant.cmd    Windows 启动脚本
summaries/       运行后生成：临时摘要文件（自动创建）
backups/         运行后生成：写入前自动备份与 manifest（自动创建）
```

## 说明与限制

- 生成的小模型默认是 4B，**摘要/回答里的个别数字或细节可能有小误差**；精读流程把每片压成要点再汇总，以降低上下文压力和跑题。
- 数据默认不出本机；联网时只把搜索关键词发给 Bing，并抓取公开网页正文。
- `fileagent.py` 的全盘访问只靠“系统目录禁止 + 写入前确认 + 自动备份”做护栏，**不要把它当沙箱**；重要数据请自行做好备份。
- 仅针对 Windows 设计（使用 `cmd.exe` 启动脚本与 Windows 路径），代码中路径用 `/` 与 `\` 均兼容。

## License

未指定（如需开源许可证可自行补充）。
