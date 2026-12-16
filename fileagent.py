#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文件操作代理：让本地 Qwen 理解文件类指令并安全地执行。

模型不直接碰磁盘。它的每一步都只是一份 JSON 计划：
  只读操作(ls/read/find) 由本模块直接执行，结果回灌给模型；
  写入操作(mkdir/write/append/rename/move/copy/delete/organize) 必须先打印计划、
  等用户确认，执行前把受影响的文件复制到 程序目录下的 backups，可用 /undo 撤销。
"""
import os
import re
import json
import time
import html
import shutil
import fnmatch
import zipfile
import urllib.request
import urllib.error

OLLAMA_BASE = os.environ.get("OLLAMA_BASE", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_URL = f"{OLLAMA_BASE}/api/chat"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BACKUP_ROOT = os.path.join(BASE_DIR, "backups")
HOME = os.path.expanduser("~")

READ_OPS = {"ls", "read", "find"}
WRITE_OPS = {"mkdir", "write", "append", "rename", "move", "copy", "delete", "organize"}

# 全盘可读写，但这几处不给动：系统目录、本程序自身、备份区
_DENY = [
    r"C:\Windows",
    r"C:\Program Files",
    r"C:\Program Files (x86)",
    r"C:\ProgramData",
    os.path.join(BASE_DIR, "app"),
    os.path.join(BASE_DIR, "models"),
    BACKUP_ROOT,
]
_DENY_NORM = [os.path.normcase(os.path.abspath(p)) for p in _DENY]

BIG_BACKUP_BYTES = 300 * 1024 * 1024   # 超过 300MB 要用户手打 yes
MAX_OPS = 20
READ_MAX = 4000
FULL_READ_MAX = 120000
CHUNK_CHARS = 2400
MAX_CHUNKS_TOTAL = 24
MAX_CHUNKS_PER_FILE = 4
MAX_PICK_FILES = 8
MAX_READ_FILES = 60
SUMMARY_DIR = os.path.join(BASE_DIR, "summaries")

TEXT_EXT = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".log",
    ".py", ".js", ".ts", ".html", ".htm", ".css", ".xml", ".yml", ".yaml",
    ".ini", ".cfg", ".conf", ".toml", ".bat", ".cmd", ".ps1", ".sh", ".sql",
    ".c", ".h", ".cpp", ".hpp", ".java", ".tex", ".rst", ".srt", ".vtt",
}
DOC_EXT = {".docx", ".xlsx"}


# ---------------------------------------------------------------- 路径与校验
def norm_path(p):
    p = str(p or "").strip().strip('"').strip("'")
    p = p.replace("/", os.sep)
    p = os.path.expandvars(os.path.expanduser(p))
    return os.path.abspath(p)


def is_denied(p):
    try:
        real = os.path.realpath(p)
    except OSError:
        real = os.path.abspath(p)
    for cand in (os.path.abspath(p), real):
        n = os.path.normcase(cand)
        if re.fullmatch(r"[a-z]:\\", n):          # 盘符根目录
            return True
        if any(n == d or n.startswith(d + os.sep) for d in _DENY_NORM):
            return True
    return False


def _existing_path(cand):
    """从候选串里找出真实存在的路径。
    中文常把路径和后面的说明粘在一起（如 D:\\Projects这个文件夹），
    所以从长到短截尾，取最长的那个存在路径。"""
    cand = cand.rstrip("，。；、）)\"'：:！？!?")
    drive, _ = os.path.splitdrive(cand)
    min_len = len(drive) + 2 if drive else 2
    p = cand
    while len(p) >= min_len:
        full = norm_path(p)
        if os.path.exists(full):
            return full
        p = p[:-1]
    return None


def paths_in_text(text):
    """用户原话里真实存在的路径，用来给模型做锚点、并纠正抄错的路径。"""
    out = []
    for m in _PATH_RE.finditer(text or ""):
        p = _existing_path(m.group(0))
        if p and p not in out:
            out.append(p)
    return out


def _fix_read_path(op, known):
    """只读操作里模型把路径抄错时，按用户原话里的真实路径纠正。"""
    p = norm_path(op.get("path"))
    if os.path.exists(p):
        return p, False
    want_file = op.get("op") == "read"
    base = os.path.basename(p).lower()
    for k in known:
        if want_file and not os.path.isfile(k):
            continue
        if not want_file and not os.path.isdir(k):
            continue
        if os.path.basename(k).lower() == base or len(known) == 1:
            return k, True
    return p, False


def check_path(op_name, p, must_exist=False, must_be_dir=False, must_be_file=False):
    if not p:
        return f"{op_name}: 缺少 path"
    if is_denied(p):
        return f"{op_name}: 不允许操作系统/程序目录 {p}"
    if must_exist and not os.path.exists(p):
        return f"{op_name}: 路径不存在 {p}"
    if must_be_dir and not os.path.isdir(p):
        return f"{op_name}: 不是目录 {p}"
    if must_be_file and not os.path.isfile(p):
        return f"{op_name}: 不是文件 {p}"
    return None


# ---------------------------------------------------------------- 文本抽取
def _decode(data):
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _docx_text(path):
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode("utf-8", "replace")
    xml = re.sub(r"</w:p\s*>", "\n", xml)
    xml = re.sub(r"<w:tab[^>]*/>", "\t", xml)
    xml = re.sub(r"<w:br[^>]*/>", "\n", xml)
    return html.unescape(re.sub(r"<[^>]+>", "", xml))


def _xlsx_text(path, max_rows=300):
    out = []
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            sx = z.read("xl/sharedStrings.xml").decode("utf-8", "replace")
            for si in re.findall(r"<si>(.*?)</si>", sx, re.S):
                shared.append(html.unescape(re.sub(r"<[^>]+>", "", si)))
        sheets = [n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)]
        for sheet in sorted(sheets):
            out.append(f"--- {os.path.basename(sheet)} ---")
            data = z.read(sheet).decode("utf-8", "replace")
            rows = re.findall(r"<row[^>]*>(.*?)</row>", data, re.S)
            for row in rows[:max_rows]:
                cells = []
                for m in re.finditer(r"<c([^>]*)>(.*?)</c>", row, re.S):
                    attrs, inner = m.group(1), m.group(2)
                    t = re.search(r't="([^"]+)"', attrs)
                    v = re.search(r"<v>(.*?)</v>", inner, re.S)
                    if t and t.group(1) == "s" and v:
                        idx = int(v.group(1))
                        cells.append(shared[idx] if 0 <= idx < len(shared) else "")
                    elif v:
                        cells.append(html.unescape(v.group(1)))
                    else:
                        it = re.search(r"<t[^>]*>(.*?)</t>", inner, re.S)
                        cells.append(html.unescape(it.group(1)) if it else "")
                if any(c.strip() for c in cells):
                    out.append("\t".join(cells))
            if len(rows) > max_rows:
                out.append(f"…（该表还有 {len(rows) - max_rows} 行未显示）")
    return "\n".join(out)


def _pdf_text(path):
    exe = shutil.which("pdftotext")
    if not exe:
        return None
    try:
        import subprocess
        r = subprocess.run([exe, "-enc", "UTF-8", path, "-"],
                           capture_output=True, timeout=60)
        if r.returncode == 0:
            return r.stdout.decode("utf-8", "replace")
    except Exception:
        return None
    return None


def extract_text(path, max_chars=READ_MAX):
    """返回 (文本, 是否截断)。不支持的格式返回 (None, 提示)。"""
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".docx":
            text = _docx_text(path)
        elif ext == ".xlsx":
            text = _xlsx_text(path)
        elif ext == ".pdf":
            text = _pdf_text(path)
            if text is None:
                return None, "PDF 需要 pdftotext（未安装），可先转成 docx/txt 再读。"
        elif ext in TEXT_EXT or ext == "":
            with open(path, "rb") as f:
                text = _decode(f.read())
        elif ext in {".doc", ".xls", ".ppt", ".pptx"}:
            return None, f"暂不支持直接读取 {ext}，请先另存为 docx/xlsx/txt。"
        else:
            return None, f"这是二进制/未知格式（{ext or '无扩展名'}），无法当文本读取。"
    except Exception as e:
        return None, f"读取失败: {e}"
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > max_chars:
        return text[:max_chars], True
    return text, False


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024.0


# ---------------------------------------------------------------- 只读操作
def _op_ls(op):
    p = norm_path(op.get("path"))
    err = check_path("ls", p, must_exist=True, must_be_dir=True)
    if err:
        return False, err
    try:
        entries = sorted(os.scandir(p), key=lambda e: (not e.is_dir(), e.name.lower()))
    except Exception as e:
        return False, f"无法列出目录: {e}"
    lines, total = [], len(entries)
    for e in entries[:150]:
        try:
            if e.is_dir():
                lines.append(f"{e.name}\t<目录>")
            else:
                st = e.stat()
                lines.append(f"{e.name}\t{human_size(st.st_size)}\t"
                             f"{time.strftime('%Y-%m-%d', time.localtime(st.st_mtime))}")
        except OSError:
            lines.append(f"{e.name}\t<无法读取>")
    if total > 150:
        lines.append(f"…（共 {total} 项，只显示前 150 项）")
    head = f"{p} 下有 {total} 项："
    return True, head + "\n" + ("\n".join(lines) if lines else "（空目录）")


def _op_read(op):
    p = norm_path(op.get("path"))
    err = check_path("read", p, must_exist=True, must_be_file=True)
    if err:
        return False, err
    try:
        limit = int(op.get("max_chars") or READ_MAX)
    except (TypeError, ValueError):
        limit = READ_MAX
    limit = max(200, min(limit, 12000))
    text, truncated = extract_text(p, limit)
    if text is None:
        return False, f"{p}: {truncated}"
    note = "（内容较长，只显示前一部分）" if truncated else ""
    return True, f"{p} 的内容{note}：\n{text}"


def _iter_files(root, limit=4000):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not is_denied(os.path.join(dirpath, d))]
        for fn in filenames:
            yield os.path.join(dirpath, fn)
            limit -= 1
            if limit <= 0:
                return


def _op_find(op):
    root = norm_path(op.get("path"))
    err = check_path("find", root, must_exist=True, must_be_dir=True)
    if err:
        return False, err
    name = (op.get("name") or "").strip()
    words = (op.get("text") or "").strip()
    if not name and not words:
        return False, "find 需要 name（文件名通配符）或 text（搜索内容）之一"
    hits, scanned = [], 0
    pattern = name.lower() if name else None
    for fp in _iter_files(root):
        scanned += 1
        try:
            if pattern and fnmatch.fnmatch(os.path.basename(fp).lower(), pattern):
                hits.append(fp)
                continue
            if words:
                if os.path.getsize(fp) > 5 * 1024 * 1024:
                    continue
                ext = os.path.splitext(fp)[1].lower()
                if ext and ext not in TEXT_EXT:
                    continue
                with open(fp, "rb") as f:
                    if words.lower() in _decode(f.read()).lower():
                        hits.append(fp)
        except (OSError, ValueError):
            continue
        if len(hits) >= 60:
            break
    if not hits:
        return True, f"在 {root} 下扫描 {scanned} 个文件，没找到匹配项。"
    tail = f"\n（已扫描 {scanned} 个文件，最多列 60 个）"
    return True, f"找到 {len(hits)} 个：\n" + "\n".join(hits) + tail


_READ_FUNCS = {"ls": _op_ls, "read": _op_read, "find": _op_find}


def execute_read(op):
    fn = _READ_FUNCS.get(op.get("op"))
    if not fn:
        return False, f"未知只读操作: {op.get('op')}"
    return fn(op)


# ---------------------------------------------------------------- 备份
class Batch:
    def __init__(self):
        base = time.strftime("%Y%m%d_%H%M%S")
        self.id, i = base, 1
        # 同一秒内连续操作时避免覆盖上一批的备份清单
        while os.path.exists(os.path.join(BACKUP_ROOT, "manifests", self.id + ".json")):
            self.id = f"{base}_{i:02d}"
            i += 1
        self.changes = []
        self._dest = os.path.join(BACKUP_ROOT, "files", self.id)

    def _backup_one(self, src):
        drive, rest = os.path.splitdrive(os.path.abspath(src))
        rel = (drive.rstrip(":") + rest).lstrip("\\/")
        rel = re.sub(r'[<>:"|?*]', "_", rel)
        dest = os.path.join(self._dest, rel)
        base, i = dest, 1
        while os.path.exists(dest):
            dest = f"{base}.{i}"
            i += 1
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.isdir(src):
            shutil.copytree(src, dest)
        else:
            shutil.copy2(src, dest)
        return dest

    def record_create(self, path):
        self.changes.append({"kind": "create", "path": path})

    def record_modify(self, path):
        self.changes.append({"kind": "modify", "path": path,
                             "backup": self._backup_one(path)})

    def record_delete(self, path):
        self.changes.append({"kind": "delete", "path": path,
                             "backup": self._backup_one(path)})

    def record_move(self, src, dst):
        self.changes.append({"kind": "move", "src": src, "dst": dst,
                             "backup": self._backup_one(src)})

    def save(self):
        if not self.changes:
            return None
        os.makedirs(os.path.join(BACKUP_ROOT, "manifests"), exist_ok=True)
        path = os.path.join(BACKUP_ROOT, "manifests", self.id + ".json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"id": self.id, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "changes": self.changes}, f, ensure_ascii=False, indent=1)
        return path


def backup_size(paths):
    total = 0
    for p in paths:
        if os.path.isfile(p):
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
        elif os.path.isdir(p):
            for dp, _, fns in os.walk(p):
                for fn in fns:
                    try:
                        total += os.path.getsize(os.path.join(dp, fn))
                    except OSError:
                        pass
    return total


# ---------------------------------------------------------------- 写入校验
def validate_write(op):
    name = op.get("op")
    if name not in WRITE_OPS:
        return f"未知操作: {name}"
    p = norm_path(op.get("path"))
    if not p:
        return f"{name}: 缺少 path"
    if is_denied(p):
        return f"{name}: 不允许操作系统/程序目录 {p}"

    if name == "mkdir":
        if os.path.exists(p) and not os.path.isdir(p):
            return f"mkdir: {p} 已存在且不是目录"
        return None

    if name in ("write", "append"):
        if name == "append" and not os.path.isfile(p):
            return f"append: 文件不存在 {p}"
        if name == "write" and os.path.exists(p) and not op.get("overwrite"):
            return f"write: {p} 已存在；要覆盖必须设置 overwrite=true"
        parent = os.path.dirname(p)
        if parent and not os.path.isdir(parent):
            return f"{name}: 上级目录不存在 {parent}（先用 mkdir 创建）"
        if not isinstance(op.get("content"), str):
            return f"{name}: content 必须是字符串"
        return None

    if name == "rename":
        if not os.path.exists(p):
            return f"rename: 源路径不存在 {p}"
        match = op.get("match")
        if match:
            if not os.path.isdir(p):
                return "rename: 批量改名时 path 必须是目录"
            if not any(k in op for k in ("prefix", "suffix", "replace")):
                return "rename: 批量改名需要 prefix / suffix / replace 之一"
            return None
        to = op.get("to")
        if not to:
            return "rename: 需要 to（新文件名或新路径）"
        if not os.path.isdir(p) and not os.access(p, os.R_OK):
            return f"rename: 无法访问 {p}"
        return None

    if name in ("move", "copy"):
        if not os.path.exists(p):
            return f"{name}: 源路径不存在 {p}"
        to = op.get("to")
        if not to:
            return f"{name}: 需要 to"
        return None

    if name == "delete":
        if not os.path.exists(p):
            return f"delete: 路径不存在 {p}"
        return None

    if name == "organize":
        if not os.path.isdir(p):
            return f"organize: 不是目录 {p}"
        if op.get("by", "ext") not in ("ext", "date"):
            return "organize: by 只能是 ext 或 date"
        return None
    return None


def _dest_path(op):
    p = norm_path(op.get("path"))
    to = str(op.get("to") or "").strip()
    if not to:
        return None
    if not re.match(r"^(?:[A-Za-z]:[\\/]|\\\\)", to.replace("/", "\\")):
        to = os.path.join(os.path.dirname(p), to)
    return norm_path(to)


# ---------------------------------------------------------------- 写入执行
def _ensure_dir(ctx, d):
    """创建目录，并把本次新建的每一层记入变更，撤销时可删掉空目录。"""
    if not d:
        return
    missing, cur = [], os.path.abspath(d)
    while cur and not os.path.isdir(cur):
        missing.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    if not missing:
        return
    os.makedirs(d, exist_ok=True)
    for m in reversed(missing):
        ctx.record_create(m)


def _do_write(ctx, op):
    name = op.get("op")
    p = norm_path(op.get("path"))

    if name == "mkdir":
        existed = os.path.isdir(p)
        _ensure_dir(ctx, p)
        return True, ("目录已存在" if existed else f"已创建目录 {p}")

    if name == "write":
        existed = os.path.isfile(p)
        if existed:
            ctx.record_modify(p)
        _ensure_dir(ctx, os.path.dirname(p))
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(op["content"])
        if not existed:
            ctx.record_create(p)
        return True, ("已覆盖" if existed else "已新建") + f" {p}"

    if name == "append":
        ctx.record_modify(p)
        with open(p, "a", encoding="utf-8", newline="") as f:
            f.write(op["content"])
        return True, f"已追加到 {p}"

    if name == "rename":
        match = op.get("match")
        if match:
            pattern = match.lower()
            done, skipped = [], 0
            for e in os.scandir(p):
                if not e.is_file() or not fnmatch.fnmatch(e.name.lower(), pattern):
                    continue
                stem, ext = os.path.splitext(e.name)
                new = e.name
                if "replace" in op:
                    new = new.replace(str(op["replace"]), str(op.get("with", "")))
                else:
                    new = f"{op.get('prefix', '')}{stem}{op.get('suffix', '')}{ext}"
                if not new or new == e.name:
                    skipped += 1
                    continue
                dst = os.path.join(p, new)
                if os.path.exists(dst):
                    skipped += 1
                    continue
                ctx.record_move(e.path, dst)
                os.rename(e.path, dst)
                done.append(f"{e.name} → {new}")
            if not done:
                return True, f"没有需要改名的文件（跳过 {skipped} 个）"
            return True, f"已重命名 {len(done)} 个" + (f"，跳过 {skipped} 个" if skipped else "") + "：\n" + "\n".join(done)

        dst = _dest_path(op)
        if dst is None:
            return False, "rename: 需要 to"
        if os.path.exists(dst) and os.path.normcase(dst) != os.path.normcase(p):
            return False, f"目标已存在 {dst}"
        ctx.record_move(p, dst)
        os.rename(p, dst)
        return True, f"已重命名 {p} → {dst}"

    if name in ("move", "copy"):
        dst = _dest_path(op)
        if dst is None:
            return False, f"{name}: 需要 to"
        if os.path.exists(dst) and os.path.normcase(dst) != os.path.normcase(p):
            return False, f"目标已存在 {dst}"
        _ensure_dir(ctx, os.path.dirname(dst))
        if name == "move":
            ctx.record_move(p, dst)
            shutil.move(p, dst)
            return True, f"已移动 {p} → {dst}"
        if os.path.isdir(p):
            shutil.copytree(p, dst)
        else:
            shutil.copy2(p, dst)
        ctx.record_create(dst)
        return True, f"已复制 {p} → {dst}"

    if name == "delete":
        is_dir = os.path.isdir(p)
        if is_dir and not op.get("recursive"):
            try:
                os.rmdir(p)
            except OSError:
                return False, f"目录非空，如需整个删除请设置 recursive=true：{p}"
            ctx.record_create(p)
            return True, f"已删除空目录 {p}"
        ctx.record_delete(p)
        if is_dir:
            shutil.rmtree(p)
        else:
            os.remove(p)
        return True, f"已删除 {p}"

    if name == "organize":
        by = op.get("by", "ext")
        moved = []
        for e in os.scandir(p):
            if not e.is_file():
                continue
            if by == "ext":
                ext = os.path.splitext(e.name)[1].lstrip(".").lower() or "无扩展名"
                sub = ext
            else:
                sub = time.strftime("%Y-%m", time.localtime(e.stat().st_mtime))
            target_dir = os.path.join(p, sub)
            dst = os.path.join(target_dir, e.name)
            if os.path.exists(dst):
                continue
            _ensure_dir(ctx, target_dir)
            ctx.record_move(e.path, dst)
            shutil.move(e.path, dst)
            moved.append(f"{e.name} → {sub}/")
        if not moved:
            return True, f"{p} 没有需要整理的文件"
        return True, f"已整理 {len(moved)} 个文件：\n" + "\n".join(moved)

    return False, f"未知操作: {name}"


# ---------------------------------------------------------------- 给用户看的描述
def describe(op):
    name = op.get("op")
    p = op.get("path", "")
    if name == "ls":
        return f"列出目录 {p}"
    if name == "read":
        return f"读取 {p}"
    if name == "find":
        what = f"名字像 {op.get('name')}" if op.get("name") else f"内容含「{op.get('text')}」"
        return f"在 {p} 下查找{what}"
    if name == "mkdir":
        return f"新建文件夹 {p}"
    if name == "write":
        act = "覆盖" if os.path.exists(norm_path(p)) else "写入"
        size = len(op.get("content") or "")
        return f"{act}文件 {p}（{size} 字）"
    if name == "append":
        return f"追加内容到 {p}（{len(op.get('content') or '')} 字）"
    if name == "rename":
        if op.get("match"):
            bits = []
            if "replace" in op:
                bits.append(f"把「{op.get('replace')}」换成「{op.get('with', '')}」")
            if op.get("prefix"):
                bits.append(f"加前缀 {op.get('prefix')}")
            if op.get("suffix"):
                bits.append(f"加后缀 {op.get('suffix')}")
            return f"批量重命名 {p} 里匹配 {op.get('match')} 的文件（{'，'.join(bits)}）"
        return f"重命名 {p} → {op.get('to')}"
    if name == "move":
        return f"移动 {p} → {op.get('to')}"
    if name == "copy":
        return f"复制 {p} → {op.get('to')}"
    if name == "delete":
        return f"删除 {p}" + ("（含子目录）" if op.get("recursive") else "")
    if name == "organize":
        how = "按扩展名" if op.get("by", "ext") == "ext" else "按修改月份"
        return f"整理 {p}：{how}分到子文件夹"
    return str(op)


# ---------------------------------------------------------------- 模型调用
def lenient_json(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    for cand in (text,
                 text[text.find("{"): text.rfind("}") + 1],
                 text[text.find("["): text.rfind("]") + 1]):
        if not cand:
            continue
        for attempt in (cand, re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", cand)):
            try:
                return json.loads(attempt)
            except json.JSONDecodeError:
                continue
    return None


def parse_plan(raw):
    obj = lenient_json(raw)
    if isinstance(obj, list):
        return {"say": "", "ops": obj}
    if isinstance(obj, dict):
        ops = obj.get("ops") or obj.get("operations") or []
        say = obj.get("say") or obj.get("intent") or obj.get("thought") or ""
        return {"say": str(say), "ops": ops if isinstance(ops, list) else []}
    return None


def _call(messages, model, ctx, as_json=True, temperature=0.1, max_tokens=900):
    body = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": {"temperature": temperature, "num_predict": max_tokens,
                    "num_ctx": max(4096, min(ctx, 8192))},
    }
    if as_json:
        body["format"] = "json"
    req = urllib.request.Request(
        OLLAMA_URL, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            d = json.load(r)
    except urllib.error.URLError as e:
        print(f"\n[错误] 连不上 Ollama: {e}")
        print("       请先启动 Ollama 服务（例如运行 ollama serve）")
        return None
    return d.get("message", {}).get("content", "")


def _system_prompt(known_paths=()):
    desk = os.path.join(HOME, "Desktop")
    dl = os.path.join(HOME, "Downloads")
    docs = os.path.join(HOME, "Documents")
    pics = os.path.join(HOME, "Pictures")
    fwd = lambda p: p.replace("\\", "/")
    anchor = ""
    if known_paths:
        anchor = ("\n用户这次提到的、已确认存在的路径（必须一字不差地原样复制，绝对不要改写）：\n"
                  + "\n".join(fwd(p) for p in known_paths) + "\n")
    return f"""你是一个文件操作规划器，运行在用户自己的 Windows 电脑上。你只输出 JSON，不写任何解释文字。
当前日期：{time.strftime('%Y-%m-%d')}（涉及“今天/本月”按此日期理解）。
{anchor}
可用操作，每个 op 必须有 op 字段：
只读（系统立即执行，结果会返回给你）：
  {{"op":"ls","path":"C:/Users/x/Desktop"}}                     列出目录
  {{"op":"read","path":"C:/a/b.docx","max_chars":4000}}          读文件文本（txt/md/csv/json/docx/xlsx）
  {{"op":"find","path":"C:/a","name":"*.txt"}}                   按文件名查找，支持 * 和 ?
  {{"op":"find","path":"C:/a","text":"关键词"}}                  按文件内容查找
写入（系统会先给用户看计划，用户确认后才执行）：
  {{"op":"mkdir","path":"C:/a/新文件夹"}}
  {{"op":"write","path":"C:/a/x.md","content":"正文","overwrite":false}}
  {{"op":"append","path":"C:/a/x.md","content":"追加的正文"}}
  {{"op":"rename","path":"C:/a/旧名.txt","to":"C:/a/新名.txt"}}
  {{"op":"rename","path":"C:/a/目录","match":"*.txt","prefix":"draft_"}}   批量重命名，还可用 suffix、replace、with
  {{"op":"move","path":"C:/a/x.txt","to":"C:/b/x.txt"}}
  {{"op":"copy","path":"C:/a/x.txt","to":"C:/b/x.txt"}}
  {{"op":"delete","path":"C:/a/x.txt","recursive":false}}
  {{"op":"organize","path":"C:/Users/x/Desktop","by":"ext"}}     按扩展名(ext)或月份(date)分类

输出格式，只输出这个对象：
{{"say":"一句话说明你理解的任务","ops":[…]}}

规则：
1. 路径一律用正斜杠 / 写，例如 {fwd(desk)}。
2. 不确定目录里有什么就先 ls，不确定内容就先 read；拿到结果后再给写入 ops。
3. 不要编造路径和文件名。任务已完成、或只需回答不需要操作时，ops 写 []。
4. 一次最多 {MAX_OPS} 个 ops。批量改名必须用 match+prefix/suffix/replace，不要逐个列举。
5. 用户没说删除就不要 delete；覆盖已有文件必须 overwrite=true。
6. 用户说的“桌面/下载/文档/图片”分别对应：
   桌面={fwd(desk)} 下载={fwd(dl)} 文档={fwd(docs)} 图片={fwd(pics)}
7. 用户给的路径可能是中文或带空格，原样保留，不要改写。
8. 只做用户要求的事，不要顺手多删多改。
9. 写文件内容时只能用读到的真实内容，不要编造文件里没有的信息。
10. 用户说“整理/归类/归档/分类”就是指把散落的文件按类型或月份移动到子文件夹（organize），
    先 ls 看清楚，再给 organize；不要只回答“已经分好类了”而不动手。
11. 用户要求改名/删除/整理/写入时，必须给出对应的写入 ops，不能只在文字里说“已完成”。"""


# ---------------------------------------------------------------- 主流程
def _confirm(prompt):
    try:
        return input(prompt).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


def _print_plan(wops, paths):
    print(f"\n[计划] 共 {len(wops)} 个操作：")
    for i, o in enumerate(wops, 1):
        print(f"  {i}. {describe(o)}")
    size = backup_size(paths)
    if size > 0:
        print(f"[备份] 执行前会把受影响的文件（约 {human_size(size)}）复制到 "
              f"{BACKUP_ROOT}，可用 /undo 还原。")
    return size


def _execute_all(wops):
    ctx = Batch()
    results, failed = [], 0
    for o in wops:
        label = describe(o)          # 执行前取描述，避免写完后状态变了
        try:
            ok, msg = _do_write(ctx, o)
        except Exception as e:
            ok, msg = False, f"执行出错: {e}"
        if not ok:
            failed += 1
        results.append(("成功" if ok else "失败") + "：" + label + "\n    " + msg)
        print(f"\n[{'完成' if ok else '失败'}] {label}")
        print("        " + msg.replace("\n", "\n        "))
    manifest = ctx.save()
    if manifest:
        print(f"\n[备份] 已保存：{manifest}")
        print("       不满意可输入 /undo 全部还原。")
    return results, failed


def _summary_messages(text, results):
    body = "\n\n".join(results)
    return [
        {"role": "system", "content":
            "你是运行在用户电脑上的本地文件助手。用简洁中文向用户汇报刚才的文件操作结果："
            "说清楚做了什么、结果如何、有没有失败或需要用户注意的地方。不要编造，不要列无意义清单。"},
        {"role": "user", "content": f"用户的原始要求：{text}\n\n执行结果：\n{body}"},
    ]


def _affected_paths(wops):
    paths = []
    for o in wops:
        p = norm_path(o.get("path"))
        if not p:
            continue
        if o.get("op") in ("write", "append", "delete", "move", "copy") and os.path.exists(p):
            paths.append(p)
        elif o.get("op") == "rename":
            if o.get("match") and os.path.isdir(p):
                paths.append(p)
            elif os.path.exists(p):
                paths.append(p)
        elif o.get("op") == "organize" and os.path.isdir(p):
            paths.append(p)
    return paths


def _preload(known, budget=4000):
    """用户原话里点名的文件，规划前先读好塞给模型，省掉一轮“读→再规划”。"""
    chunks, used = [], 0
    for p in known[:3]:
        if not os.path.isfile(p):
            continue
        body, truncated = extract_text(p, min(3000, budget - used))
        if not body:
            continue
        chunk = f"【{p.replace(chr(92), '/')}】\n{body}" + ("\n（后面内容已截断）" if truncated else "")
        chunks.append(chunk)
        used += len(chunk)
        if used >= budget:
            break
    return "\n\n".join(chunks)


# ---------------------------------------------------------------- 精读与压缩摘要
_LAST = {"paths": []}
_READ_CUES = ("内容", "总结", "概括", "讲了什么", "讲的什么", "写的什么", "说了什么",
              "什么内容", "什么意思", "分析", "详细", "精读", "读一下", "读读",
              "看看", "看一下", "看下")
_FOLLOW_CUES = ("里面", "内容", "这个文件夹", "这个目录", "这个文件", "那个文件夹",
                "那个目录", "那份", "那个文件", "文件夹里", "文件里", "总结", "概括",
                "讲的什么", "讲了什么", "写的什么", "说了什么", "看看", "看一下")


def last_paths():
    return list(_LAST["paths"])


def clear_context():
    _LAST["paths"] = []


def looks_like_file_followup(text):
    """上一轮刚看过某个路径，这轮只说“看看里面内容”之类的追问。"""
    if not _LAST["paths"] or not os.path.exists(_LAST["paths"][0]):
        return False
    if any(k in text for k in ("/image", "/research", "/url", "/web", "/file")):
        return False
    if paths_in_text(text):
        return False
    return any(c in text for c in _FOLLOW_CUES)


def _is_content_read_task(text, known):
    if not known or _wants_write(text):
        return False
    return any(c in text for c in _READ_CUES)


def _collect_targets(paths, limit=MAX_READ_FILES):
    files, seen = [], set()
    for p in paths:
        if os.path.isfile(p):
            key = os.path.normcase(p)
            if key not in seen:
                seen.add(key)
                files.append(p)
        elif os.path.isdir(p):
            for root, dirs, names in os.walk(p):
                dirs[:] = sorted(d for d in dirs
                                 if not d.startswith(".")
                                 and not is_denied(os.path.join(root, d)))
                for n in sorted(names):
                    if n.startswith("."):
                        continue
                    fp = os.path.join(root, n)
                    if is_denied(fp):
                        continue
                    key = os.path.normcase(fp)
                    if key in seen:
                        continue
                    seen.add(key)
                    files.append(fp)
                    if len(files) >= limit:
                        return files
        if len(files) >= limit:
            break
    return files


def _llm_compress(model, ctx, label, text, max_tokens=320):
    msgs = [
        {"role": "system", "content":
            "你是资料整理助手。把给出的内容压缩成简洁中文要点，保留关键名称、数字、"
            "日期、路径、结论；不要编造，不要评论，不要客套。不超过 250 字。"},
        {"role": "user", "content": f"待压缩内容（{label}）：\n{text}"},
    ]
    return (_call(msgs, model, ctx, as_json=False, temperature=0.2,
                  max_tokens=max_tokens) or "").strip()


def _compress_to_budget(model, ctx, label, body, budget, max_rounds=4):
    rounds = 0
    while len(body) > budget and rounds < max_rounds:
        rounds += 1
        batches = [body[i:i + CHUNK_CHARS] for i in range(0, len(body), CHUNK_CHARS)]
        print(f"[压缩] {label} {len(body)} 字 > 预算 {budget} 字，"
              f"第 {rounds} 轮（{len(batches)} 批）...", flush=True)
        outs = []
        for bi, b in enumerate(batches, 1):
            s = _llm_compress(model, ctx, f"{label} 第 {bi}/{len(batches)} 批",
                              b, max_tokens=360)
            if s:
                outs.append(s)
        new = "\n".join(outs)
        if not new or len(new) >= len(body):
            break
        body = new
    return body


def _fallback_pick(files, text, limit=MAX_PICK_FILES):
    """模型筛选失败时的规则兜底：优先说明文档/脚本/结果，跳过日志和二进制。"""
    low = text.lower()
    want_log = any(w in text for w in ("日志", "log", "报错", "错误"))

    def score(fp):
        ext = os.path.splitext(fp)[1].lower()
        name = os.path.basename(fp).lower()
        s = 0
        if ext in TEXT_EXT or ext in DOC_EXT or ext == ".pdf":
            s += 2
        if ext == ".log":
            s += 3 if want_log else -3
        if ext in (".py", ".js", ".ts", ".sh", ".bat", ".cmd", ".md", ".txt", ".json"):
            s += 2
        if any(w in low for w in re.findall(r"[a-z0-9_]{3,}", name)):
            s += 4
        if any(k in text and k in name for k in ("结果", "报告", "说明", "readme", "config", "参数")):
            s += 3
        return s

    try:
        ranked = sorted(files, key=lambda p: (-score(p), os.path.getsize(p)))
    except OSError:
        ranked = sorted(files, key=lambda p: -score(p))
    return ranked[:limit]


def _select_files(text, files, model, ctx):
    """第一轮：只看文件名/大小/类型，让模型挑出最值得精读的文件。"""
    if len(files) <= 2:
        return files, "文件很少，直接精读"
    entries = []
    for i, fp in enumerate(files, 1):
        try:
            sz = human_size(os.path.getsize(fp))
        except OSError:
            sz = "?"
        entries.append(f"{i}. {fp.replace(chr(92), '/')}  ({sz})")
    listing = "\n".join(entries)
    msgs = [
        {"role": "system", "content":
            "你是文件筛选助手。用户想了解一批文件的内容。请只根据文件名、大小、路径，"
            "选出最值得精读的文件：优先说明文档、脚本、结果和配置；跳过图片、二进制，"
            "以及明显的运行日志/缓存（除非用户明确提到日志/报错）。"
            f"最多选 {MAX_PICK_FILES} 个。只输出 JSON："
            '{"pick":[序号,...],"reason":"一句话"}'},
        {"role": "user", "content": f"用户问题：{text}\n\n文件清单（共 {len(files)} 个）：\n{listing}"},
    ]
    raw = _call(msgs, model, ctx, as_json=True, temperature=0.1, max_tokens=300)
    picked, reason = [], ""
    if raw:
        obj = lenient_json(raw)
        if isinstance(obj, dict):
            reason = str(obj.get("reason") or "")
            nums = obj.get("pick") or obj.get("files") or []
            if isinstance(nums, list):
                for x in nums:
                    try:
                        idx = int(x)
                    except (TypeError, ValueError):
                        continue
                    if 1 <= idx <= len(files) and files[idx - 1] not in picked:
                        picked.append(files[idx - 1])
                    if len(picked) >= MAX_PICK_FILES:
                        break
    if not picked:
        picked = _fallback_pick(files, text)
        reason = reason or "模型未返回有效筛选，按文件名/类型规则挑选"
    return picked, reason


def _read_and_summarize(text, paths, model, ctx, stream_fn):
    """先按文件名筛选重要文件，再逐步分片读取、压缩摘要写入临时文件，最后读回摘要文件回答。"""
    files_all = _collect_targets(paths)
    if not files_all:
        print("[精读] 目标路径下没有文件。")
        return ""
    if len(files_all) > 2:
        print(f"[选读] 共 {len(files_all)} 个文件，先按文件名做第一轮分析 ...", flush=True)
    files, reason = _select_files(text, files_all, model, ctx)
    print(f"[选读] 选中 {len(files)}/{len(files_all)} 个：{reason}")
    for fp in files:
        print(f"       - {os.path.basename(fp)}")
    os.makedirs(SUMMARY_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    spath = os.path.join(SUMMARY_DIR, f"summary_{stamp}.md")
    budget = max(1200, min(3000, int(ctx * 0.35)))
    header = (f"# 文件内容摘要（自动生成）\n"
              f"生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
              f"用户需求：{text}\n"
              f"目标路径：{', '.join(p.replace(chr(92), '/') for p in paths)}\n"
              f"选读：{', '.join(os.path.basename(p) for p in files)}\n\n")
    with open(spath, "w", encoding="utf-8") as f:
        f.write(header)
    print(f"[精读] 逐篇读取并压缩摘要（预算约 {budget} 字，单文件最多 {MAX_CHUNKS_PER_FILE} 段）")
    print(f"[精读] 临时摘要文件：{spath}")
    chunks_used, done, unread = 0, 0, []
    for idx, fp in enumerate(files, 1):
        name = fp.replace(chr(92), "/")
        if chunks_used >= MAX_CHUNKS_TOTAL:
            unread = files[idx - 1:]
            break
        body, err = extract_text(fp, FULL_READ_MAX)
        if body is None:
            with open(spath, "a", encoding="utf-8") as f:
                f.write(f"## {name}\n（未读取：{err}）\n\n")
            continue
        body = body.strip()
        if not body:
            with open(spath, "a", encoding="utf-8") as f:
                f.write(f"## {name}\n（空文件）\n\n")
            continue
        pieces = [body[i:i + CHUNK_CHARS] for i in range(0, len(body), CHUNK_CHARS)]
        cap = min(MAX_CHUNKS_PER_FILE, MAX_CHUNKS_TOTAL - chunks_used)
        cut = len(pieces) > cap
        if cut:
            pieces = pieces[:cap]
        print(f"[精读] {idx}/{len(files)} {os.path.basename(fp)}"
              f"（{human_size(os.path.getsize(fp))}，读 {len(pieces)} 段）", flush=True)
        sums = []
        for ci, piece in enumerate(pieces, 1):
            chunks_used += 1
            print(f"       压缩 {ci}/{len(pieces)} ...", flush=True)
            s = _llm_compress(model, ctx,
                              f"{os.path.basename(fp)} 第 {ci}/{len(pieces)} 段", piece)
            if s:
                sums.append(s)
        merged = "\n".join(sums).strip()
        merged = _compress_to_budget(model, ctx, os.path.basename(fp), merged, 800, max_rounds=2)
        if cut:
            merged += "\n（原文较长，只读并压缩了前几段）"
        with open(spath, "a", encoding="utf-8") as f:
            f.write(f"## {name}\n{merged or '（无摘要）'}\n\n")
        done += 1
    if unread:
        print(f"[精读] 分片预算已满，其余 {len(unread)} 个选中文件未展开。")
        with open(spath, "a", encoding="utf-8") as f:
            f.write(f"## 未展开的文件（{len(unread)} 个）\n"
                    + "\n".join("- " + p.replace(chr(92), "/") for p in unread[:30]) + "\n\n")
    # 总摘要超预算：整体再压缩并写回临时文件
    with open(spath, encoding="utf-8") as f:
        full = f.read()
    body = full[len(header):] if full.startswith(header) else full
    if len(body) > budget:
        body = _compress_to_budget(model, ctx, "总摘要", body, budget, max_rounds=3)
        with open(spath, "w", encoding="utf-8") as f:
            f.write(header + body + "\n")
    # 最终再读回临时保存的摘要文件来回答
    with open(spath, encoding="utf-8") as f:
        saved = f.read()
    max_saved = budget + 900
    if len(saved) > max_saved:
        saved = saved[:max_saved] + "\n（摘要过长已截断）"
    msgs = [
        {"role": "system", "content":
            "你是本地文件助手。下面是从目标文件逐步读取、压缩后保存到临时摘要文件的内容。"
            "请根据它用简洁中文回答用户的问题：说清这些文件/目录里有什么、各文件讲什么；"
            "保留关键名称和数字；不要编造摘要里没有的信息；标注“未读取/空文件”的要如实说明。"},
        {"role": "user", "content": f"用户问题：{text}\n\n临时摘要文件内容：\n{saved}"},
    ]
    print(f"\n[精读] 已读回临时摘要文件（{done} 个文件有摘要），生成回答：", flush=True)
    if stream_fn:
        answer = stream_fn(msgs) or ""
    else:
        answer = _call(msgs, model, ctx, as_json=False, temperature=0.3, max_tokens=700) or ""
    return answer


def run(text, model=None, ctx=8192, stream_fn=None):
    """理解用户文件指令 → 规划 → 确认 → 执行 → 汇报。返回给主程序的回答文本。"""
    if not model:
        print("[文件] 没有指定文本模型。")
        return ""
    known = paths_in_text(text) or list(_LAST["paths"])
    if known:
        _LAST["paths"] = known[:5]
    if _is_content_read_task(text, known):
        try:
            return _read_and_summarize(text, known, model, ctx, stream_fn)
        except KeyboardInterrupt:
            print("\n[精读] 已中断。已完成的部分保留在 summaries/ 摘要文件里。")
            return ""
    system = _system_prompt(known)
    preloaded = _preload(known)
    if preloaded:
        system += "\n\n用户提到的文件，系统已经替你读好了，直接用这些内容，不要再重复读取：\n" + preloaded
    msgs = [{"role": "system", "content": system},
            {"role": "user", "content": text}]
    last_results = []
    read_done = False
    nudged = False
    repeat = 0
    read_sigs = set()

    for rnd in range(5):
        raw = _call(msgs, model, ctx)
        if raw is None:
            return ""
        plan = parse_plan(raw)
        if plan is None:
            msgs.append({"role": "assistant", "content": raw})
            msgs.append({"role": "user", "content":
                         "上面不是合法 JSON。请只输出 {\"say\":\"…\",\"ops\":[…]} 这一个对象。"})
            continue

        say, ops = plan["say"], plan["ops"]
        if say:
            print(f"[理解] {say}")
        if len(ops) > MAX_OPS:
            msgs.append({"role": "assistant", "content": json.dumps(plan, ensure_ascii=False)})
            msgs.append({"role": "user", "content":
                         f"ops 太多了（{len(ops)} 个，上限 {MAX_OPS}）。请合并成更少的操作。"})
            continue

        unknown = [o for o in ops if isinstance(o, dict) and o.get("op") not in READ_OPS | WRITE_OPS]
        if unknown:
            msgs.append({"role": "assistant", "content": json.dumps(plan, ensure_ascii=False)})
            msgs.append({"role": "user", "content":
                         f"这些操作不认识：{json.dumps(unknown, ensure_ascii=False)}。"
                         f"只能用：{'、'.join(sorted(READ_OPS | WRITE_OPS))}。"})
            continue

        rops = [o for o in ops if o.get("op") in READ_OPS]
        wops = [o for o in ops if o.get("op") in WRITE_OPS]

        if rops:
            sigs = [json.dumps({k: o.get(k) for k in ("op", "path", "name", "text")},
                               ensure_ascii=False, sort_keys=True) for o in rops]
            if sigs and all(s in read_sigs for s in sigs):
                repeat += 1
                print("[读取] 内容已经读过，跳过重复读取")
                if repeat >= 2:
                    print("[文件] 模型卡在重复读取，已停止本轮；没有修改任何文件。")
                    if stream_fn and last_results:
                        msgs.append({"role": "user", "content":
                                     "请根据上文读到的内容用中文回答用户，"
                                     "并明确说明文件还没有写入/修改。"})
                        return stream_fn(msgs) or ""
                    return ""
                msgs.append({"role": "assistant", "content": json.dumps(plan, ensure_ascii=False)})
                msgs.append({"role": "user", "content":
                             "这些读取刚刚已经执行过，结果就在上一条消息里。不要再重复读取，"
                             "直接用已有内容输出写入 ops（write/append，content 写完整正文）；"
                             "如果确实不需要写入，就输出 ops=[]。"})
                continue
            read_sigs.update(sigs)
            parts = []
            for o in rops:
                used, fixed = o, False
                if o.get("op") in ("read", "ls"):
                    fixed_path, fixed = _fix_read_path(o, known)
                    if fixed:
                        used = dict(o)
                        used["path"] = fixed_path.replace("\\", "/")
                        print(f"[修正] 模型路径写成 {o.get('path')}，按你给的 {fixed_path} 读取")
                print(f"[读取] {describe(used)}", flush=True)
                ok, res = execute_read(used)
                if not ok:
                    print(f"       {res}")
                    if "路径不存在" in res:
                        res += "\n（路径不存在时，先 ls 上一级目录确认真实名字，不要猜。）"
                parts.append(f"操作 {json.dumps(used, ensure_ascii=False)}\n结果（{'成功' if ok else '失败'}）：\n{res}")
            read_done = True
            last_results.extend(parts)
            msgs.append({"role": "assistant", "content": json.dumps(plan, ensure_ascii=False)})
            msgs.append({"role": "user", "content":
                         "读取结果如下：\n\n" + "\n\n".join(parts) +
                         "\n\n继续：如果用户要求生成、保存、写入或修改文件，必须输出对应的 write/append "
                         "操作，content 里写完整正文；如果任务只是问答、确实不需要改动文件，就 ops 输出 []。"})
            if wops:
                msgs[-1]["content"] += "（刚才计划里的写入操作先别执行，重新输出确认后的版本。）"
            continue

        if wops:
            errors = []
            for o in wops:
                err = validate_write(o)
                if err:
                    errors.append(err)
            if errors:
                print("\n[校验] 计划有问题，已让模型修正：")
                for e in errors:
                    print("       " + e)
                msgs.append({"role": "assistant", "content": json.dumps(plan, ensure_ascii=False)})
                msgs.append({"role": "user", "content":
                             "这些操作没通过校验，请修正后重新输出完整 JSON：\n" + "\n".join(errors) +
                             "\n（注意：路径用 /；覆盖要 overwrite=true；上级目录不存在先 mkdir。）"})
                continue

            paths = _affected_paths(wops)
            size = _print_plan(wops, paths)
            if size > BIG_BACKUP_BYTES:
                print(f"[注意] 这次要备份约 {human_size(size)}，超过 300MB。"
                      "确认请完整输入 yes。")
                ans = _confirm("执行？输入 yes 继续（其他任意键取消）：")
                ok_go = ans == "yes"
            else:
                ans = _confirm("执行？[y/N] ")
                ok_go = ans in ("y", "yes", "是", "好", "可以")
            if not ok_go:
                print("[取消] 没有修改任何文件。你可以换个说法再让我规划。")
                return ""

            results, failed = _execute_all(wops)
            body = "\n\n".join(results)
            answer = ""
            if stream_fn:
                print()
                answer = stream_fn(_summary_messages(text, results)) or ""
            if not answer:
                answer = body
            return answer

        # 没有操作
        if not nudged and _wants_write(text):
            nudged = True
            msgs.append({"role": "assistant", "content": json.dumps(plan, ensure_ascii=False)})
            msgs.append({"role": "user", "content":
                         "用户要求的是实际改动文件，但你还没有给出任何写入操作。"
                         "如果确实要做，请输出写入 ops（organize/rename/move/write 等）；"
                         "如果确认不需要改动，就保持 ops 为 [] 并说明理由。"})
            continue
        if rnd == 0 and not say:
            print("[文件] 我不确定要操作哪个文件。请给出完整路径，或说明是桌面/下载里的哪个文件。")
            return ""
        if read_done or say:
            if stream_fn:
                msgs.append({"role": "user", "content":
                             "请根据上面的结果用中文回答用户，不要输出 JSON。"})
                print()
                answer = stream_fn(msgs) or say
                return answer
            print(say)
            return say
        break

    print("[文件] 规划轮次过多，已停下。请把指令说得更具体些（哪个目录、哪些文件、要怎么做）。")
    return ""


# ---------------------------------------------------------------- 撤销
def _undo_one(ch):
    kind = ch.get("kind")
    if kind == "create":
        p = ch["path"]
        if os.path.isfile(p):
            os.remove(p)
            return f"已删除新建的 {p}"
        if os.path.isdir(p) and not os.listdir(p):
            os.rmdir(p)
            return f"已删除新建的空目录 {p}"
        return f"跳过 {p}（已不是新建时的样子，请手动确认）"
    if kind in ("modify", "delete"):
        p, b = ch["path"], ch["backup"]
        if not os.path.exists(b):
            return f"跳过 {p}（备份丢失）"
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if os.path.isdir(b):
            if os.path.exists(p):
                shutil.rmtree(p)
            shutil.copytree(b, p)
        else:
            if os.path.isdir(p):
                shutil.rmtree(p)
            shutil.copy2(b, p)
        return f"已还原 {p}"
    if kind == "move":
        src, dst = ch["src"], ch["dst"]
        if os.path.exists(dst) and not os.path.exists(src):
            os.makedirs(os.path.dirname(src), exist_ok=True)
            shutil.move(dst, src)
            return f"已移回 {src}"
        if os.path.exists(src):
            return f"跳过 {src}（原位置已存在）"
        return f"跳过 {src}（目标已不在 {dst}）"
    return f"未知变更 {kind}"


def undo():
    mdir = os.path.join(BACKUP_ROOT, "manifests")
    if not os.path.isdir(mdir):
        print("[撤销] 还没有任何备份记录。")
        return
    files = sorted((f for f in os.listdir(mdir) if f.endswith(".json")), reverse=True)
    target = None
    for fn in files:
        try:
            with open(os.path.join(mdir, fn), encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not data.get("undone"):
            target = (fn, data)
            break
    if not target:
        print("[撤销] 没有可撤销的操作（备份都已还原过）。")
        return
    fn, data = target
    changes = data.get("changes", [])
    print(f"[撤销] 将还原 {data.get('time')} 的 {len(changes)} 项改动：")
    for ch in changes:
        if ch.get("kind") == "move":
            print(f"  - {ch['dst']} → {ch['src']}")
        elif ch.get("kind") in ("modify", "delete"):
            print(f"  - 还原 {ch['path']}")
        else:
            print(f"  - 删除新建的 {ch.get('path')}")
    if _confirm("确认还原？[y/N] ") not in ("y", "yes", "是", "好"):
        print("[撤销] 已取消。")
        return
    for ch in reversed(changes):
        try:
            print("  " + _undo_one(ch))
        except Exception as e:
            print(f"  还原失败 {ch}: {e}")
    data["undone"] = True
    with open(os.path.join(mdir, fn), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print("[撤销] 完成。")


# ---------------------------------------------------------------- 自动路由
_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\[^\\/\s]+\\|~/|\./)[^\s，。；、）)\"']+")
_FOLDER_WORDS = ("桌面", "下载", "文档", "图片", "文件夹", "目录", "回收站")
_ACTION_WORDS = ("整理", "归类", "归档", "重命名", "改名", "删除", "删掉", "新建", "创建",
                 "移动", "移到", "复制", "拷贝", "备份", "搜索", "查找", "总结", "读取",
                 "读一下", "看一下", "看看", "打开", "批量", "清理", "改名", "汇总", "合并",
                 "有什么", "有哪些", "里面", "列出", "列一下", "内容")
_WRITE_CUES = ("整理", "归类", "归档", "重命名", "改名", "删除", "删掉", "移动", "移到",
               "复制", "拷贝", "新建", "创建", "写入", "写到", "写一份", "写成", "写进",
               "写个", "保存", "输出到", "导出", "生成", "备份", "清理", "批量", "合并")


def _wants_write(text):
    return any(w in (text or "") for w in _WRITE_CUES)


def looks_like_file_task(text):
    if any(k in text for k in ("/image", "/research", "/url", "/web", "/file")):
        return False
    m = _PATH_RE.search(text)
    if m:
        if _existing_path(m.group(0)):
            return True
        cand = m.group(0).rstrip("，。；）)")
        if re.match(r"^[A-Za-z]:[\\/]", cand) and "." in cand:
            return True
    if any(w in text for w in _FOLDER_WORDS) and any(a in text for a in _ACTION_WORDS):
        return True
    if "文件" in text and any(a in text for a in _ACTION_WORDS):
        return True
    return False
