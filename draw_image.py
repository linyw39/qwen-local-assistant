#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地画图：一句话描述 -> 本地 Qwen 转英文提示词 -> ComfyUI(SD1.5) 出图。

用法：
  在 Qwen 助手里直接说“画一张……”，或用 /draw <描述>
  命令行：python draw_image.py "画一只戴红围巾的小猫"
"""
import sys
import os
import re
import json
import time
import random
import subprocess
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

OLLAMA_BASE = os.environ.get("OLLAMA_BASE", "http://127.0.0.1:11434").rstrip("/")
COMFY_URL = os.environ.get("COMFY_URL", "http://127.0.0.1:8188").rstrip("/")
COMFY_DIR = os.environ.get("COMFY_DIR", r"D:\creative_env\ComfyUI_cu126\ComfyUI_windows_portable")
COMFY_PY = os.path.join(COMFY_DIR, "python_embeded", "python.exe")
COMFY_MAIN = os.path.join(COMFY_DIR, "ComfyUI", "main.py")
COMFY_LOG = os.path.join(os.path.dirname(COMFY_DIR), "comfyui_server.log")
OUT_DIR = os.environ.get("DRAW_OUT_DIR") or os.path.join(
    os.environ.get("USERPROFILE") or os.path.expanduser("~"), "Desktop", "AI画图")
CKPT = "v1-5-pruned-emaonly-fp16.safetensors"
NEG_DEFAULT = "blurry, low quality, bad anatomy, watermark, text, signature"

# ------------------------------------------------------------------ 意图识别
DRAW_CUES = ("画一张", "画一幅", "画个", "画只", "画张", "画幅", "画一下", "画一个",
             "画一只", "画一只", "帮我画", "给我画", "请画", "来张图", "来一张图",
             "来幅图", "来一张画", "生成一张图", "生成图片", "生成一张图片",
             "生成一幅", "生成一张插画", "出一张图", "画张图", "画个图", "画图吧")
NOT_DRAW = ("重命名", "整理文件", "备份", "表格", "报告", "excel", "ppt", "word",
            "代码", "流程图", "思维导图", "架构图", "示意图", "重点")
DRAW_START = re.compile(r"^(?:请|麻烦)?(?:帮我|给我)?\s*(?:画|绘制)\s*(?:一|1)?\s*[个只张幅条份]\s*\S")


def looks_like_draw(text):
    """判断一句话是不是要画图。"""
    t = (text or "").strip()
    if not t:
        return False
    low = t.lower()
    if low.startswith("/draw"):
        return True
    if low.startswith("/"):
        return False
    if any(k in low for k in NOT_DRAW):
        return False
    return any(c in t for c in DRAW_CUES) or bool(DRAW_START.match(t))


# ------------------------------------------------------------------ HTTP 小工具
def _get(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read()


def _post_json(url, payload, timeout=30):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _is_up(url, timeout=2):
    try:
        _get(url, timeout=timeout)
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ 1. 中文描述 -> 英文提示词
def translate_prompt(desc, model="qwen3:4b-instruct"):
    system = (
        "你是 Stable Diffusion 1.5 的提示词助手。用户用中文描述想画的画面。\n"
        "请把它改写成适合 SD1.5 的英文正向提示词：逗号分隔的关键词短语，"
        "包含主体、外观、动作、场景、光线、构图、风格、画质词；不要写成句子，不要出现中文。\n"
        "再给一行英文负向提示词（不想要的东西）。\n"
        "严格只输出两行，不要解释、不要编号：\n"
        "PROMPT: ...\n"
        "NEGATIVE: ..."
    )
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": desc}],
        "stream": False,
        "options": {"temperature": 0.3, "num_predict": 220},
    }
    try:
        raw = _post_json(f"{OLLAMA_BASE}/api/chat", payload, timeout=180)
        content = json.loads(raw).get("message", {}).get("content", "")
    except Exception:
        content = ""
    m = re.search(r"PROMPT\s*[:：]\s*(.+)", content, re.I)
    n = re.search(r"NEGATIVE\s*[:：]\s*(.+)", content, re.I)
    prompt = m.group(1).strip() if m else ""
    neg = n.group(1).strip() if n else ""
    prompt = prompt.strip("`\"' \r\n")
    neg = neg.strip("`\"' \r\n")
    if len(prompt) < 8:
        prompt = desc
    if not neg:
        neg = NEG_DEFAULT
    if len(prompt) > 500:
        prompt = prompt[:500]
    if len(neg) > 200:
        neg = neg[:200]
    return prompt, neg


def unload_ollama_models():
    """画图前把 Ollama 里挂着的模型卸掉，给 SD 腾显存。"""
    try:
        ps = json.loads(_get(f"{OLLAMA_BASE}/api/ps", timeout=5))
        for m in ps.get("models", []):
            name = m.get("name") or m.get("model")
            if not name:
                continue
            try:
                _post_json(f"{OLLAMA_BASE}/api/generate",
                           {"model": name, "keep_alive": 0}, timeout=20)
            except Exception:
                pass
    except Exception:
        pass


# ------------------------------------------------------------------ 2. ComfyUI 服务
def ensure_comfy():
    if _is_up(f"{COMFY_URL}/system_stats"):
        return True
    logf = open(COMFY_LOG, "ab")
    flags = 0x00000008 | 0x00000020 | 0x08000000  # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
    subprocess.Popen(
        [COMFY_PY, "-s", COMFY_MAIN, "--windows-standalone-build",
         "--disable-auto-launch", "--listen", "127.0.0.1", "--port", "8188"],
        cwd=COMFY_DIR, stdout=logf, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True,
    )
    for _ in range(80):
        time.sleep(1.5)
        if _is_up(f"{COMFY_URL}/system_stats"):
            return True
    return False


def _pick_checkpoint():
    try:
        info = json.loads(_get(f"{COMFY_URL}/object_info/CheckpointLoaderSimple", timeout=10))
        ckpts = info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0]
        if CKPT in ckpts:
            return CKPT
        if ckpts:
            return ckpts[0]
    except Exception:
        pass
    return CKPT


def _free_comfy():
    try:
        _post_json(f"{COMFY_URL}/free", {"unload_models": True, "free_memory": True}, timeout=15)
    except Exception:
        pass


def comfy_generate(prompt, negative, width=512, height=512, steps=20, cfg=7.5):
    ckpt = _pick_checkpoint()
    seed = random.randint(1, 2 ** 31 - 1)
    wf = {
        "3": {"class_type": "KSampler", "inputs": {
            "seed": seed, "steps": steps, "cfg": cfg, "sampler_name": "euler",
            "scheduler": "normal", "denoise": 1.0, "model": ["4", 0],
            "positive": ["6", 0], "negative": ["7", 0], "latent_image": ["5", 0]}},
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {
            "width": width, "height": height, "batch_size": 1}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["4", 1]}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": negative, "clip": ["4", 1]}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["3", 0], "vae": ["4", 2]}},
        "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "qwen_draw", "images": ["8", 0]}},
    }
    raw = _post_json(f"{COMFY_URL}/prompt", {"prompt": wf}, timeout=30)
    pid = json.loads(raw)["prompt_id"]
    image = None
    t0 = time.time()
    while time.time() - t0 < 300:
        try:
            hist = json.loads(_get(f"{COMFY_URL}/history/{pid}", timeout=10))
        except Exception:
            hist = {}
        if pid in hist:
            outs = hist[pid].get("outputs", {})
            for node in outs.values():
                imgs = node.get("images") or []
                if imgs:
                    image = imgs[0]
                    break
            if image:
                break
        time.sleep(1.5)
    if not image:
        raise RuntimeError("ComfyUI 出图超时")
    q = urllib.parse.urlencode({
        "filename": image.get("filename", ""),
        "subfolder": image.get("subfolder", ""),
        "type": image.get("type", "output"),
    })
    data = _get(f"{COMFY_URL}/view?{q}", timeout=30)
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "draw_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".png")
    with open(path, "wb") as f:
        f.write(data)
    return path


def _parse_size(text):
    if any(k in text for k in ("竖版", "竖图", "竖屏", "手机壁纸", "9:16")):
        return 512, 768
    if any(k in text for k in ("横版", "横图", "横屏", "宽屏", "16:9", "桌面壁纸")):
        return 768, 512
    return 512, 512


# ------------------------------------------------------------------ 主入口
def draw(text, model="qwen3:4b-instruct", say=print, open_after=True):
    """一句话画图。返回 (图片路径, 英文提示词)。失败抛异常。"""
    desc = re.sub(r"^/draw\s*", "", text.strip()).strip() or text.strip()
    width, height = _parse_size(desc)
    say("[画图] 1/3 理解画面，转成英文提示词 ...")
    prompt, negative = translate_prompt(desc, model=model)

    say("[画图] 2/3 启动/连接本地 ComfyUI ...")
    unload_ollama_models()
    if not ensure_comfy():
        raise RuntimeError("ComfyUI 启动失败，日志见 " + COMFY_LOG)

    say(f"[画图] 3/3 正在生成 {width}x{height}，一般 5～15 秒 ...")
    path = comfy_generate(prompt, negative, width=width, height=height)
    _free_comfy()
    say(f"[画图] 完成：{path}")
    say(f"[画图] 英文提示词：{prompt}")
    if open_after:
        try:
            os.startfile(path)
        except Exception:
            pass
    return path, prompt


def main():
    args = sys.argv[1:]
    if not args:
        print('用法: python draw_image.py "画一只戴红围巾的小猫"')
        return 1
    text = " ".join(args)
    try:
        draw(text, model=os.environ.get("TEXT_MODEL", "qwen3:4b-instruct"))
    except Exception as e:
        print(f"[错误] 画图失败：{e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
