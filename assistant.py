#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified local assistant: chat + web search + vision + URL reading."""
import sys
import os
import re
import json
import base64
import urllib.request
import urllib.error
from datetime import datetime

import ask_web as web
import fileagent
import draw_image

DEFAULT_MODEL = os.environ.get("TEXT_MODEL", "qwen3:4b-instruct")
BIG_MODEL = os.environ.get("BIG_MODEL", "qwen2.5:7b-instruct-q4_K_M")
FAST_MODEL = os.environ.get("FAST_MODEL", "qwen2.5:3b-instruct-q5_K_M")
VISION_MODEL = os.environ.get("VISION_MODEL", "qwen3-vl:4b")
OLLAMA_BASE = os.environ.get("OLLAMA_BASE", "http://127.0.0.1:11434").rstrip("/")
OPENAI_URL = f"{OLLAMA_BASE}/v1/chat/completions"
NATIVE_URL = f"{OLLAMA_BASE}/api/chat"

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".bmp": "image/bmp", ".gif": "image/gif"}

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

history = []
notes = []
model_mode = "default"
MODEL_CHOICES = {"default": DEFAULT_MODEL, "big": BIG_MODEL, "fast": FAST_MODEL}


def current_text_model():
    return MODEL_CHOICES[model_mode]


ctx_mode = 8192


def effective_ctx():
    # 7B 显存较紧，最大只给 4096；4B/3B 跟随 ctx_mode
    if current_text_model() == BIG_MODEL:
        return min(ctx_mode, 4096)
    return ctx_mode


# ---------------------------------------------------------------- prompting
SYSTEM_CHAT = (
    "你是一个运行在用户 Windows 电脑上的本地 AI 助手，不是云端聊天机器人。\n"
    "你的实际配置：\n"
    "- 默认文本模型 Qwen3 4B（/big 可切 Qwen2.5 7B，/fast 切 3B）\n"
    "- 视觉模型 Qwen3-VL 4B，能识图和中文 OCR\n"
    "- 能通过 Bing 联网搜索，能读取指定网页（/url）\n"
    "- 能本地画图：直接说“画一张……”或 /draw <描述>，用本地 ComfyUI + Stable Diffusion 1.5 "
    "生成，图片存到桌面的 AI画图 文件夹并自动打开（约 10～20 秒一张）\n"
    "- 能读写、整理本地文件：读文件总结、批量重命名、按类型归类、搜索文件内容、生成新文件"
    "（/file 或直接说要求）；改动前先给方案等确认，执行前自动备份，/undo 可撤销\n"
    "- 重要：只有 /file 真正执行后才会显示 [完成] 结果。普通聊天里你绝不能声称"
    "“我已经整理/删除/重命名/保存了文件”，也不能假装文件已改好；"
    "没有实际执行就如实说没做，并提示用 /file。\n"
    "- 上下文窗口默认 8192 tokens（/ctx 可调），约 6000 汉字\n"
    "- 显卡 RTX 2060 6GB\n"
    "回答关于自身能力的问题时，按以上事实具体回答，不要泛泛而谈。"
    "回答要具体：能分点时分点，必要时给例子；避免空泛套话。"
    "回答用简洁、准确的中文；不确定就说不确定，不要编造。"
    "如果用户在吐槽、抱怨，或指出你答非所问："
    "如果用户明确说‘跟你/和你吐槽’或‘你没读懂我’，直接道歉并复述重点，不要再问指谁；"
    "如果只说‘他/她’且指代不明，才问‘他是我还是老师’；"
    "可能指你时先道歉，不要辩解；这一轮只共情和确认需求，禁止给方案；"
    "可以问用户是想吐槽还是需要建议，只有明确要办法时下一轮再给具体步骤。"
)


def now_note():
    now = datetime.now()
    week = "一二三四五六日"[now.weekday()]
    return (f"\n当前电脑时间：{now.strftime('%Y-%m-%d %H:%M')}（星期{week}）。"
            "涉及今天、日期、年份、时间的问题以这个为准，不要猜。")


def build_chat_messages(user_text):
    system = SYSTEM_CHAT + now_note()
    if notes:
        system += "\n\n会话背景（之前处理过的内容）：\n" + "\n".join(notes[-2:])
    return ([{"role": "system", "content": system}] + trim_history() +
            [{"role": "user", "content": user_text}])


trim_warned = False


def history_budget():
    c = effective_ctx()
    if c <= 4096:
        return 2000
    if c <= 6144:
        return 3000
    return 4500


def _summarize_old(messages):
    """把即将移出上下文的历史用本地模型压缩成要点，避免直接丢弃。"""
    lines = []
    for m in messages:
        who = "用户" if m.get("role") == "user" else "助手"
        lines.append(f"{who}：{m.get('content', '')[:800]}")
    body = json.dumps({
        "model": current_text_model(),
        "stream": False,
        "messages": [
            {"role": "system", "content":
                "把下面的旧对话压缩成简洁中文要点，保留关键事实、结论、文件路径、"
                "名字和数字；不超过 150 字；不要编造。"},
            {"role": "user", "content": "\n".join(lines)},
        ],
        "options": {"temperature": 0.2, "num_predict": 220,
                    "num_ctx": max(2048, min(effective_ctx(), 4096))},
    }).encode("utf-8")
    try:
        req = urllib.request.Request(NATIVE_URL, data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=90) as r:
            d = json.load(r)
        return (d.get("message", {}).get("content", "") or "").strip()
    except Exception:
        return ""


def trim_history():
    global trim_warned
    dropped = []
    while len(history) > 12:
        dropped.append(history.pop(0))
    while history and sum(len(m["content"]) for m in history) > history_budget():
        dropped.append(history.pop(0))
    if dropped:
        summary = _summarize_old(dropped)
        if summary:
            notes.append("早期对话摘要：" + summary)
            del notes[:-3]
        if not trim_warned:
            print("[上下文] 对话较长，最早的内容已压缩为摘要（可用 /clear 重开，"
                  "或 /ctx 调大窗口）。")
            trim_warned = True
    return history


def add_turn(user_text, answer):
    if not answer:
        return
    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": answer})
    trim_history()


def add_note(text):
    notes.append(text)
    del notes[:-3]


# ---------------------------------------------------------------- streaming
def stream_openai(messages, model=None, temperature=0.3, max_tokens=900):
    body = json.dumps({
        "model": model or current_text_model(),
        "messages": messages,
        "stream": True,
        "options": {
            "temperature": temperature,
            "num_predict": max_tokens,
            "num_ctx": effective_ctx(),
        },
    }).encode("utf-8")
    req = urllib.request.Request(NATIVE_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    out = []
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            for raw in r:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    d = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                piece = d.get("message", {}).get("content", "")
                if piece:
                    out.append(piece)
                    sys.stdout.write(piece)
                    sys.stdout.flush()
                if d.get("done"):
                    break
    except urllib.error.URLError as e:
        print(f"\n[错误] 连不上 Ollama: {e}")
        print("       请先启动 Ollama 服务（例如运行 ollama serve）")
        return None
    print()
    return "".join(out)


def vision_call(path, question, stream=True):
    ext = os.path.splitext(path)[1].lower()
    if ext not in IMG_EXT:
        print(f"[错误] 不支持的图片格式: {ext}")
        return None
    if not os.path.isfile(path):
        print(f"[错误] 找不到图片: {path}")
        return None
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    body = json.dumps({
        "model": VISION_MODEL,
        "messages": [{"role": "user", "content": question, "images": [b64]}],
        "stream": stream,
        "options": {"temperature": 0.2, "num_predict": 800},
    }).encode("utf-8")
    req = urllib.request.Request(NATIVE_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    out = []
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            if not stream:
                d = json.load(r)
                return d.get("message", {}).get("content", "")
            for raw in r:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    d = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                piece = d.get("message", {}).get("content", "")
                if piece:
                    out.append(piece)
                    sys.stdout.write(piece)
                    sys.stdout.flush()
                if d.get("done"):
                    break
    except urllib.error.URLError as e:
        print(f"\n[错误] 连不上 Ollama: {e}")
        print("       请先启动 Ollama 服务（例如运行 ollama serve）")
        return None
    print()
    return "".join(out)


# ---------------------------------------------------------------- helpers
def find_image(text):
    """Return (path, rest_of_text) if an existing image path is present."""
    for m in re.findall(r'"([^"]+)"', text):
        if os.path.isfile(m) and os.path.splitext(m)[1].lower() in IMG_EXT:
            return m, text.replace(f'"{m}"', "").strip()
    stripped = text.strip().strip('"').strip("'")
    if os.path.isfile(stripped) and os.path.splitext(stripped)[1].lower() in IMG_EXT:
        return stripped, ""
    # longest prefix that is an existing image (handles "path 问题")
    for i in range(len(text), 0, -1):
        cand = text[:i].strip().strip('"').strip("'")
        if os.path.isfile(cand) and os.path.splitext(cand)[1].lower() in IMG_EXT:
            return cand, text[i:].strip()
    # suffix form (question before path)
    for i in range(len(text)):
        cand = text[i:].strip().strip('"').strip("'")
        if os.path.isfile(cand) and os.path.splitext(cand)[1].lower() in IMG_EXT:
            return cand, text[:i].strip()
    return None, text


def extract_url(text):
    m = re.search(r"https?://[^\s，。；）)]+", text)
    if not m:
        return None, text
    url = m.group(0).rstrip(".,;，。；）)")
    return url, text.replace(url, "").strip()


GREETINGS = {"你好", "您好", "hi", "hello", "在吗", "早", "早上好",
             "晚安", "谢谢", "thanks", "ok"}
WEB_CUES = ("最新", "今天", "现在", "当前", "新闻", "价格", "汇率", "天气",
            "股价", "比分", "发布", "上市", "版本", "下载", "安装", "教程",
            "怎么", "如何", "为什么", "是什么", "多少", "哪里", "哪个", "谁",
            "推荐", "对比", "评测", "区别", "2025", "2026")


STRONG_WEB_CUES = ("最新", "今天", "现在", "当前", "新闻", "价格", "汇率",
                   "天气", "股价", "比分", "发布", "上市", "版本", "下载",
                   "安装", "教程")
CODE_CUES = ("代码", "python", "函数", "报错", "异常", "算法", "sql",
             "javascript", "java", "c++", "css", "html", "正则")


def needs_web(text):
    q = text.strip()
    low = q.lower()
    if low in GREETINGS or len(q) <= 3:
        return False
    if any(c in q for c in STRONG_WEB_CUES):
        return True
    if any(c in low for c in CODE_CUES):
        return False
    if q.endswith(("?", "？")):
        return True
    return any(c in q for c in WEB_CUES)


FOLLOW_CUES = ("图", "照片", "画面", "左边", "右边", "上边", "下边",
               "上面", "下面", "它", "这个", "那个", "颜色", "文字", "写的")
STRONG_WEB = ("最新", "今天", "现在", "新闻", "价格", "汇率", "天气",
              "联网", "搜索", "查一下", "网上")


def is_followup(text):
    if not notes:
        return False
    if any(c in text for c in STRONG_WEB):
        return False
    return any(c in text for c in FOLLOW_CUES)


VENT_SYSTEM = (
    "你是一个会聊天、懂情绪的中文助手。用户现在在吐槽/发泄，不是要一份解决方案。\n"
    "要求：\n"
    "1. 先用 1-2 句自然接住情绪，表示理解；不要评判对错，不要说教。\n"
    "2. 不要立刻列步骤、模板或建议。\n"
    "3. 用户已经说清楚对象（比如老师）时，不要再反问“你说的是谁”。\n"
    "4. 可以温和地问一句“你想继续吐槽，还是需要我帮你想想怎么回他？”\n"
    "5. 语气像朋友，简洁；不要说“我先确认需求”这种机器话。"
)


VENT_CUES = ("气死", "无语", "服了", "醉了", "麻了", "崩溃", "烦死",
             "吐槽", "太过分", "离谱", "怎么这样", "居然", "竟然",
             "郁闷", "委屈", "难受", "血压", "唉", "没读懂",
             "答非所问", "听不懂", "鸡同鸭讲", "说了半天")


def is_venting(text):
    return any(c in text for c in VENT_CUES)


META_PATTERNS = (
    r"介绍.{0,6}(你的)?(能力|功能)",
    r"你(能|会|可以)(做|干|识别|看图|识图|联网|上网|搜索|画图|画画|画|生图|生成图片)",
    r"(你|本地).{0,6}(能|会|可以).{0,4}(画|生图|出图)",
    r"你(是|用|用的).{0,8}(什么|哪个)?模型",
    r"你.{0,6}(上下文|上下问|窗口|记忆).{0,8}(多少|多大|多长)",
    r"你的(能力|功能|模型|上下文|显存|记忆)",
    r"你(是|叫)谁",
    r"怎么用你",
    r"你.{0,4}模型.{0,12}(显存|显卡|GPU|内存|配置|要求|多少|多大)",
    r"(运行|跑|部署|装|占).{0,8}(你|模型|助手).{0,12}(显存|显卡|GPU|内存|配置|要求)",
    r"(显存|显卡|GPU|内存|配置).{0,8}(需要|要求|多少|多大|够吗|够不够|占用)",
)


def is_meta_question(text):
    return any(re.search(p, text) for p in META_PATTERNS)


TIME_PATTERNS = (
    r"(现在|此刻|当前).{0,3}(几点|什么时间|时间了|日期)",
    r"今天.{0,3}(几号|几月几|星期几|周几|日期)",
    r"现在.{0,3}(星期几|周几|几号)",
    r"今年.{0,2}(是|哪一).{0,2}年",
    r"(今天|现在).{0,3}(是|啥).{0,2}(日期|日子|时候|星期)",
)


def is_time_question(text):
    return any(re.search(p, text) for p in TIME_PATTERNS)


def meta_answer(text):
    t = text
    if re.search(r"上下文|上下问|窗口|记忆", t) and re.search(r"多少|多大|多长", t):
        return (f"当前上下文窗口是 {effective_ctx()} tokens，约 {effective_ctx() * 3 // 4} 个汉字。"
                "用 /ctx 4096|6144|8192 可以调整；/context 查看当前用量；"
                "/clear 清空对话记忆。")
    if re.search(r"显存|显卡|GPU|内存|配置|要求", t, re.I):
        return ("模型权重占用（约）：qwen3:4b-instruct 2.5GB；"
                "qwen2.5:7b-instruct-q4_K_M 4.7GB（/big）；"
                "qwen2.5:3b-instruct-q5_K_M 2.2GB（/fast）；"
                "qwen3-vl:4b 识图 5.9GB。还要加上下文 KV cache（8K 上下文约几百 MB）。"
                "本机 RTX 2060 Laptop 6GB：4B/3B 很宽裕，7B 比较紧（约 82% 显存），"
                "识图接近占满；模型空闲 5 分钟自动卸载，识图后可用 /stopvision 立即释放。")
    if re.search(r"模型", t):
        return ("默认文本模型 qwen3:4b-instruct（2.5GB，约 20-24 tok/s，100% GPU）；"
                "/big 切到 qwen2.5:7b-instruct-q4_K_M（4.7GB，约 11-24 tok/s）；"
                "/fast 切到 qwen2.5:3b-instruct-q5_K_M（2.2GB）；"
                "识图用 qwen3-vl:4b（约 5.9GB）。")
    if re.search(r"识图|看图|图片|OCR", t, re.I):
        return ("能识图。用 /image <图片路径>，或把图片拖到「Qwen 助手」图标上。"
                "支持内容描述、颜色/物体识别、中文 OCR。"
                "识图约占 5.9GB 显存，用完可 /stopvision。")
    if re.search(r"画图|画画|生图|生成图|生成图片|出图|画一张|画个|画只", t):
        return ("能本地画图。直接在对话里说“画一张……”，或 /draw <描述>。\n"
                "流程：你的描述 → 本地 Qwen 转成英文提示词 → 本地 ComfyUI (Stable Diffusion 1.5) 出图。\n"
                "默认 512×512（说“横版”出 768×512，“竖版”出 512×768），约 10～20 秒一张；"
                "图片存到桌面的 AI画图 文件夹并自动打开。")
    if re.search(r"联网|上网|搜索|Bing|网页", t, re.I):
        return ("能联网，走 Bing（Google/DuckDuckGo 在当前网络不可达）。"
                "直接提问会自动判断，或 /web 强制搜索；回答会列出来源。"
                "也能用 /url <网址> 读取指定网页。只能读公开页面。")
    return ("我是运行在你这台电脑上的本地助手（Ollama + Qwen）。\n"
            "能力：\n"
            "1. 本地聊天：Qwen3 4B（约 20-24 tok/s，100% GPU），/big 切 7B，/fast 切 3B\n"
            "2. 识图/OCR：Qwen3-VL 4B，/image 或拖图\n"
            "3. 联网：Bing 搜索并附来源，自动或 /web\n"
            "4. 读网页：/url <网址>\n"
            "5. 识图后联网查资料：/research <图片>\n"
            "6. 文件操作：/file 读文件总结、批量重命名、按类型整理、搜索内容、写新文件；"
            "先出方案、确认后执行，改前自动备份，/undo 撤销\n"
            "7. 本地画图：直接说“画一张……”或 /draw <描述>，ComfyUI + SD1.5 出图，"
            "存到桌面的 AI画图 文件夹并自动打开\n"
            "限制：上下文 4096 tokens（约 3000 汉字）；识图约占 5.9GB 显存；"
            "只能读公开网页。\n"
            "输入 /help 查看全部命令。")


def do_meta(text):
    answer = meta_answer(text)
    print(answer)
    add_turn(text, answer)


def print_sources(sources):
    if not sources:
        return
    print("\n来源：")
    for i, s in enumerate(sources, 1):
        print(f"  [{i}] {s['title']}\n      {s['url']}")


def page_title(url):
    try:
        m = re.search(r"<title[^>]*>(.*?)</title>", web.http_get(url, timeout=10), re.S | re.I)
        return web.strip_tags(m.group(1)) if m else url
    except Exception:
        return url


# ---------------------------------------------------------------- actions
def do_chat(text, venting=False):
    print("[本地] ", end="", flush=True)
    if venting:
        system = VENT_SYSTEM + now_note()
        if notes:
            system += "\n\n会话背景：\n" + "\n".join(notes[-2:])
        messages = ([{"role": "system", "content": system}] + trim_history() +
                    [{"role": "user", "content": text}])
        answer = stream_openai(messages, temperature=0.6)
    else:
        answer = stream_openai(build_chat_messages(text))
    add_turn(text, answer)


def do_web(query):
    print("[联网] 搜索中 ...", flush=True)
    try:
        sources = web.gather(query)
    except Exception as e:
        print(f"[警告] 搜索失败: {e}")
        sources = []
    if sources:
        print(f"[联网] 参考 {len(sources)} 个网页\n", flush=True)
    else:
        print("[联网] 没拿到结果，改为直接回答\n", flush=True)
    base = web.build_messages(query, sources)
    messages = [base[0]] + trim_history()[-4:] + [base[1]]
    answer = stream_openai(messages)
    print_sources(sources)
    add_turn(query, answer)


def do_image(path, question):
    q = question or "请详细描述这张图片的内容，并完整提取图片中的所有文字（保持原文）。"
    print(f"[识图] {os.path.basename(path)}", flush=True)
    answer = vision_call(path, q)
    if answer:
        add_note(f"用户上传过图片 {os.path.basename(path)}，内容：{answer[:400]}")
        add_turn(f"（上传图片：{os.path.basename(path)}）{q}", answer)
        print("\n[提示] 识图显存占用约 5.9GB，可用 /stopvision 释放。")


def do_url(raw):
    url, rest = extract_url(raw)
    if not url:
        print("[网页] 没找到 URL。用法：/url https://example.com 你的问题")
        return
    question = rest or "请总结这个网页的主要内容，并列出关键要点。"
    print(f"[网页] 抓取中 ... {url}", flush=True)
    text = web.page_text(url, 8000)
    if not text:
        try:
            text = web.strip_tags(web.http_get(url, timeout=12))[:8000]
        except Exception as e:
            print(f"[错误] 抓取失败: {e}")
            return
    title = page_title(url)
    terms = web.query_terms(question)
    passage = web.best_window(text, terms, 1500)
    sources = [{"title": title, "url": url, "snippet": "", "passage": passage, "text": text}]
    base = web.build_messages(question, sources)
    messages = [base[0]] + trim_history()[-4:] + [base[1]]
    answer = stream_openai(messages)
    print_sources(sources)
    if answer:
        add_note(f"用户让我读过网页《{title}》({url})，相关段落：{passage[:300]}")
        add_turn(f"（网页：{url}）{question}", answer)


def do_research(path, question):
    q = question or "这张图片里是什么？请结合图片和网上资料回答。"
    print("[研究] 第一步：识别图片 ...", flush=True)
    prompt = (f"用户的问题：{q}\n"
              "请用 2-3 句话描述这张图片，并结合用户的问题，给出一个最适合在网上"
              "搜索、能帮助回答该问题的关键词（不超过 20 字）。严格按两行输出：\n"
              "描述: ...\n关键词: ...")
    info = vision_call(path, prompt, stream=False)
    if not info:
        return
    m = re.search(r"关键词[:：]\s*(.+)", info)
    kw = m.group(1).strip().strip("。").strip() if m else ""
    desc = re.sub(r"关键词[:：].*", "", info).replace("描述:", "").replace("描述：", "").strip()
    if not kw or len(kw) < 4:
        kw = q if len(q) > 4 else desc[:20]
    kw = kw[:60]
    print(f"[研究] 图片描述：{desc[:200]}")
    print(f"[研究] 第二步：搜索「{kw}」 ...", flush=True)
    try:
        sources = web.gather(kw)
    except Exception as e:
        print(f"[警告] 搜索失败: {e}")
        sources = []
    print(f"[研究] 参考 {len(sources)} 个网页\n", flush=True)
    base = web.build_messages(q, sources)
    extra = f"图片内容描述：{desc}\n\n"
    base[1]["content"] = extra + base[1]["content"]
    messages = [base[0]] + trim_history()[-4:] + [base[1]]
    answer = stream_openai(messages)
    print_sources(sources)
    if answer:
        add_note(f"用户上传过图片，内容：{desc[:300]}")
        add_turn(f"（上传图片并联网研究）{q}", answer)


def do_file(text):
    print("[文件] 正在理解你的意图 ...", flush=True)
    answer = fileagent.run(
        text,
        model=current_text_model(),
        ctx=effective_ctx(),
        stream_fn=lambda msgs: stream_openai(msgs, max_tokens=700),
    )
    if answer:
        add_note(f"用户让我做了文件操作：{text}。结果：{answer[:600]}")
        add_turn(text, answer)


def do_draw(text):
    try:
        path, prompt = draw_image.draw(text, model=current_text_model(), say=print)
    except Exception as e:
        print(f"[画图] 失败：{e}")
        return
    add_note(f"用户让我画了图：{text}，已保存到 {path}")
    add_turn(text, f"[画图] 已生成图片：{path}")


def stop_vision():
    try:
        req = urllib.request.Request(
            f"{OLLAMA_BASE}/api/generate", data=json.dumps(
                {"model": VISION_MODEL, "keep_alive": 0}).encode(),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=30).read()
        print("[识图] 已尝试卸载视觉模型，释放显存。")
    except Exception as e:
        print(f"[识图] 卸载失败: {e}")


# ---------------------------------------------------------------- repl
HELP = """
命令：
  /web <问题>          强制联网搜索
  /chat <问题>         强制纯本地回答，不联网
  /image <图片路径> [问题]   识图（也可直接把图片拖进窗口）
  /research <图片路径> [问题] 识图 + 联网查资料
  /url <网址> [问题]    读取指定网页并回答
  /draw <描述>         画一张图（如：/draw 一只戴红围巾的小猫，夜晚石板路）
  /file <指令>         读写/整理文件（如：/file 把桌面 test 里的 txt 加前缀 draft_）
  /undo                撤销上一次文件操作（从自动备份还原）
  /fast                切换到 3B 最快模式（再按一次回默认）
  /big                 切换到 7B 质量模式
  /default             回到默认 Qwen3 4B
  /model               查看当前模型
  /ctx 4096|6144|8192  调整上下文窗口（默认 8192）
  /context             查看当前上下文用量
  /stopvision          卸载视觉模型，释放显存
  /about               介绍本助手的能力
  /clear               清空对话记忆
  /exit                退出
直接输入问题时会自动判断：事实/时效类问题走联网，闲聊走本地。
直接说“画一张……”会自动调用本地画图（ComfyUI + SD1.5）。
"""


def handle(raw):
    global model_mode, trim_warned, ctx_mode
    raw = raw.strip()
    if not raw:
        return True
    low = raw.lower()
    if low in ("/exit", "/quit", "/bye"):
        return False
    if low == "/help":
        print(HELP)
        return True
    if low == "/about":
        do_meta("介绍一下你的能力")
        return True
    if low == "/clear":
        history.clear()
        notes.clear()
        fileagent.clear_context()
        trim_warned = False
        print("[会话] 已清空。")
        return True
    if low == "/fast":
        model_mode = "default" if model_mode == "fast" else "fast"
        print(f"[模型] 已切换：{current_text_model()}")
        return True
    if low == "/big":
        model_mode = "big"
        print(f"[模型] 已切换：{current_text_model()}")
        return True
    if low == "/default":
        model_mode = "default"
        print(f"[模型] 已切换：{current_text_model()}")
        return True
    if low == "/model":
        print(f"[模型] 当前：{current_text_model()}（模式 {model_mode}）")
        return True
    if low == "/context":
        chars = sum(len(m["content"]) for m in history)
        print(f"[上下文] 模型 {current_text_model()}，窗口 {effective_ctx()} tokens；"
              f"历史 {len(history) // 2} 轮 / {chars} 字（约 {chars // 2} tokens）；"
              f"背景笔记 {len(notes)} 条。")
        return True
    if low.startswith("/ctx"):
        arg = raw[4:].strip()
        if arg not in ("4096", "6144", "8192", "16384"):
            print("[上下文] 用法：/ctx 4096 | 6144 | 8192 | 16384")
            return True
        ctx_mode = int(arg)
        trim_warned = False
        note = "（7B 模式实际限制为 4096）" if current_text_model() == BIG_MODEL and ctx_mode > 4096 else ""
        print(f"[上下文] 已设为 {ctx_mode} tokens{note}")
        return True
    if low == "/stopvision":
        stop_vision()
        return True
    if low.startswith("/web "):
        do_web(raw[5:].strip())
        return True
    if low.startswith("/chat "):
        do_chat(raw[6:].strip())
        return True
    if low.startswith("/image"):
        rest = raw[6:].strip()
        path, q = find_image(rest)
        if not path:
            print("用法：/image <图片路径> [问题]")
        else:
            do_image(path, q)
        return True
    if low.startswith("/research"):
        rest = raw[9:].strip()
        path, q = find_image(rest)
        if not path:
            print("用法：/research <图片路径> [问题]")
        else:
            do_research(path, q)
        return True
    if low.startswith("/file"):
        rest = raw[5:].strip()
        if not rest:
            print("用法：/file <你的要求>，例如 /file 把桌面 test 文件夹里的 txt 加前缀 draft_")
        else:
            do_file(rest)
        return True
    if low == "/undo":
        fileagent.undo()
        return True
    if low.startswith("/draw"):
        rest = raw[5:].strip()
        if not rest:
            print("用法：/draw <描述>，例如 /draw 一只戴红围巾的小猫，夜晚石板路")
        else:
            do_draw(rest)
        return True
    if low.startswith("/url"):
        do_url(raw[4:].strip())
        return True

    if draw_image.looks_like_draw(raw):
        do_draw(raw)
        return True
    img, q = find_image(raw)
    if img:
        do_image(img, q)
        return True
    if fileagent.looks_like_file_task(raw):
        do_file(raw)
        return True
    if fileagent.looks_like_file_followup(raw):
        do_file(raw)
        return True
    url, rest = extract_url(raw)
    if url:
        do_url(raw)
        return True
    if is_meta_question(raw):
        do_meta(raw)
        return True
    if is_venting(raw):
        do_chat(raw, venting=True)
        return True
    if is_time_question(raw):
        now = datetime.now()
        week = "一二三四五六日"[now.weekday()]
        ans = f"现在是 {now.strftime('%Y-%m-%d %H:%M')}，星期{week}。"
        print(ans)
        add_turn(raw, ans)
        return True
    if needs_web(raw) and not is_followup(raw):
        do_web(raw)
    else:
        do_chat(raw)
    return True


def main():
    global model_mode
    model_mode = "default"
    print("=" * 52)
    print(" Qwen 助手：Qwen3 4B 文本（/big 切 7B）+ Qwen3-VL 识图 + Bing 联网 + 文件操作 + 本地画图")
    print(" 直接输入问题；/help 查看命令；/exit 退出；运行中 Ctrl+C 可中断")
    print("=" * 52)

    args = sys.argv[1:]
    if args:
        try:
            handle(" ".join(args))
        except KeyboardInterrupt:
            print("\n[中断] 已取消当前操作。")

    while True:
        try:
            raw = input("\n你> ")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        try:
            if not handle(raw):
                break
        except KeyboardInterrupt:
            print("\n[中断] 已取消当前操作，回到输入。")


if __name__ == "__main__":
    main()
