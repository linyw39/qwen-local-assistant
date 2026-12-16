#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ask a local vision model about an image via Ollama native API."""
import sys
import os
import json
import base64
import urllib.request
import urllib.error

OLLAMA_BASE = os.environ.get("OLLAMA_BASE", "http://127.0.0.1:11434").rstrip("/")
API = f"{OLLAMA_BASE}/api/chat"
MODEL = os.environ.get("VISION_MODEL", "qwen3-vl:4b")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
}


def main():
    args = sys.argv[1:]
    if not args:
        print("用法: ask_image.py <图片路径> [问题]")
        return 1
    path = args[0].strip('"')
    question = " ".join(args[1:]) if len(args) > 1 else \
        "请详细描述这张图片的内容，并完整提取图片中的所有文字（保持原文）。"
    if not os.path.isfile(path):
        print(f"[错误] 找不到图片: {path}")
        return 1
    ext = os.path.splitext(path)[1].lower()
    mime = MIME.get(ext)
    if not mime:
        print(f"[错误] 不支持的图片格式: {ext}")
        return 1
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")

    payload = {
        "model": MODEL,
        "messages": [{"role": "user", "content": question, "images": [b64]}],
        "stream": True,
        "options": {"temperature": 0.2, "num_predict": 800},
    }
    req = urllib.request.Request(
        API, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"})

    print(f"[模型] {MODEL}\n[图片] {path}\n")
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
                    sys.stdout.write(piece)
                    sys.stdout.flush()
                if d.get("done"):
                    break
    except urllib.error.URLError as e:
        print(f"\n[错误] 连不上 Ollama: {e}\n请先启动 Ollama 服务（例如运行 ollama serve）")
        return 1
    print()
    print("[提示] 识图模型显存占用约 5.9GB。用完可执行以下命令释放：")
    print("       ollama stop qwen3-vl:4b")
    return 0


if __name__ == "__main__":
    sys.exit(main())
