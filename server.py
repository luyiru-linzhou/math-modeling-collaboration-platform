"""
AI 协作内容共享平台 — 数学建模比赛专用
Flask 版本 v3.0 — 联机协作版
"""
import os
import json
import base64
import mimetypes
import re
import shutil
import subprocess
import hashlib
import hmac
import queue
import threading
import time as time_mod
import uuid
from pathlib import Path
from datetime import datetime, timezone, timedelta
from flask import Flask, render_template_string, request, send_file, jsonify, redirect, make_response, Response
from y_py import YDoc, apply_update, encode_state_as_update, encode_state_vector

app = Flask(__name__)
app.secret_key = os.environ.get("AI_HUB_SECRET", "ai-hub-default-secret-2024")

@app.after_request
def set_charset(response):
    """确保所有响应使用 UTF-8 编码，防止中文乱码"""
    if response.content_type and "text/html" in response.content_type:
        response.headers["Content-Type"] = "text/html; charset=utf-8"
    return response

PROJECT_DIR = Path(__file__).parent.resolve()
SHARED_DIR = PROJECT_DIR / "shared_files"
SHARED_DIR.mkdir(parents=True, exist_ok=True)

CONFIG_FILE = PROJECT_DIR / "watch_config.json"
META_FILE = PROJECT_DIR / "file_meta.json"
ACTIVITY_LOG_FILE = PROJECT_DIR / "activity_log.json"
LATEX_CACHE_DIR = PROJECT_DIR / "_latex_cache"
COLLAB_STATE_DIR = PROJECT_DIR / "_collab_state"
REVISION_DIR = PROJECT_DIR / "_revisions"

# 密码配置（环境变量读取，默认值仅用于开发）
TEAM_PASSWORD = os.environ.get("AI_HUB_PASSWORD", "math2024")
ADMIN_PASSWORD = os.environ.get("AI_HUB_ADMIN_PASSWORD", "admin2024")
MAX_UPLOAD_MB = int(os.environ.get("AI_HUB_MAX_UPLOAD_MB", "50"))

# TeXLive 路径
TEXLIVE_BIN = Path("D:/texlive/2025/bin/windows")

# 禁止上传的扩展名
BLOCKED_EXTENSIONS = {
    ".exe", ".bat", ".cmd", ".ps1", ".vbs", ".msi",
    ".scr", ".com", ".dll", ".sys", ".sh"
}

# 文件状态枚举
FILE_STATUSES = ["pending", "verified", "accepted", "rejected", "final"]

SUPPORTED = {
    ".md": "Markdown", ".tex": "LaTeX", ".txt": "文本",
    ".py": "Python", ".json": "JSON", ".csv": "CSV",
    ".xlsx": "Excel", ".xls": "Excel",
    ".png": "图片", ".jpg": "图片", ".jpeg": "图片",
    ".gif": "图片", ".svg": "SVG", ".bmp": "图片", ".webp": "图片",
    ".pdf": "PDF", ".log": "日志", ".ipynb": "Jupyter",
    ".r": "R", ".m": "MATLAB", ".cpp": "C++", ".c": "C",
    ".java": "Java", ".js": "JavaScript", ".html": "HTML",
    ".css": "CSS", ".sql": "SQL",
}

CODE_LANG = {
    ".py": "python", ".r": "r", ".m": "matlab",
    ".cpp": "cpp", ".c": "c", ".java": "java",
    ".js": "javascript", ".html": "html", ".css": "css",
    ".sql": "sql", ".json": "json",
    ".tex": "latex", ".txt": "text", ".log": "text",
}

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg"}


def atomic_write_bytes(path, content):
    """Write a file completely before replacing the visible destination."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp_path.write_bytes(content)
        for attempt in range(6):
            try:
                os.replace(str(temp_path), str(path))
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time_mod.sleep(0.1 * (attempt + 1))
    finally:
        if temp_path.exists():
            temp_path.unlink()


def atomic_write_text(path, content, encoding="utf-8"):
    atomic_write_bytes(path, content.encode(encoding))


# ============================================================================
# Auth Helper
# ============================================================================

def make_auth_token(role):
    """创建签名后的 auth token（role = 'admin' 或 'member'）"""
    payload = f"{role}:{int(time_mod.time())}"
    sig = hmac.new(app.secret_key.encode(), payload.encode(), hashlib.sha256).hexdigest()[:16]
    return f"{payload}:{sig}"


def verify_auth_token(token):
    """验证 auth token，返回 ('admin'|'member'|None)"""
    if not token:
        return None
    try:
        parts = token.rsplit(":", 1)
        if len(parts) != 2:
            return None
        payload, sig = parts
        expected_sig = hmac.new(app.secret_key.encode(), payload.encode(), hashlib.sha256).hexdigest()[:16]
        if not hmac.compare_digest(sig, expected_sig):
            return None
        role = payload.split(":")[0]
        if role in ("admin", "member"):
            return role
    except Exception:
        pass
    return None


def get_auth(request_obj):
    """从请求中获取认证角色，返回 ('admin'|'member'|None)"""
    return verify_auth_token(request_obj.cookies.get("auth_token", ""))


def require_auth(admin_only=False):
    """装饰器工厂：要求登录，可选要求管理员"""
    def decorator(f):
        from functools import wraps
        @wraps(f)
        def wrapper(*args, **kwargs):
            role = get_auth(request)
            if not role:
                return jsonify({"error": "未登录", "code": "no_auth"}), 401
            if admin_only and role != "admin":
                return jsonify({"error": "需要管理员权限", "code": "admin_required"}), 403
            return f(*args, **kwargs)
        return wrapper
    return decorator


# ============================================================================
# Path Safety
# ============================================================================

def safe_resolve(stored_name):
    """将 stored_name 解析为 shared_files 内的绝对路径，禁止路径穿越"""
    candidate = (SHARED_DIR / stored_name).resolve()
    shared_root = str(SHARED_DIR.resolve())
    candidate_str = str(candidate)
    if not (candidate_str == shared_root or candidate_str.startswith(shared_root + os.sep)):
        raise ValueError(f"路径穿越被拒绝: {stored_name}")
    return candidate


# ============================================================================
# File Metadata
# ============================================================================

class AppState:
    def __init__(self):
        self.meta_lock = threading.RLock()
        self.activity_lock = threading.RLock()
        self._load_meta()
        self._load_activity_log()
        self._load_watch_config()

    # ---- file_meta.json ----
    def _load_meta(self):
        if META_FILE.exists():
            try:
                with self.meta_lock:
                    data = json.loads(META_FILE.read_text(encoding="utf-8"))
                    self.file_meta = data.get("files", {})
            except Exception:
                self.file_meta = {}
        else:
            self.file_meta = {}
        # 启动时清理：移除磁盘上不存在的幽灵条目
        self._purge_missing()

    def save_meta(self):
        with self.meta_lock:
            atomic_write_text(
                META_FILE,
                json.dumps({"files": self.file_meta}, ensure_ascii=False, indent=2, default=str),
            )

    def _purge_missing(self):
        """移除 file_meta 中磁盘上已不存在的幽灵条目"""
        missing = []
        for stored_name in list(self.file_meta.keys()):
            if not (SHARED_DIR / stored_name).exists():
                missing.append(stored_name)
        for name in missing:
            del self.file_meta[name]
        if missing:
            self.save_meta()

    def get_file_meta(self, stored_name):
        with self.meta_lock:
            return dict(self.file_meta.get(stored_name, {}))

    def set_file_meta(self, stored_name, data):
        with self.meta_lock:
            self.file_meta[stored_name] = data
            self.save_meta()

    def del_file_meta(self, stored_name):
        with self.meta_lock:
            if stored_name in self.file_meta:
                del self.file_meta[stored_name]
                self.save_meta()

    # ---- activity_log.json ----
    def _load_activity_log(self):
        if ACTIVITY_LOG_FILE.exists():
            try:
                with self.activity_lock:
                    data = json.loads(ACTIVITY_LOG_FILE.read_text(encoding="utf-8"))
                    self.activity_events = data.get("events", [])
                    self.activity_next_id = data.get("next_id", max([e.get("event_id", 0) for e in self.activity_events], default=0) + 1)
            except Exception:
                self.activity_events = []
                self.activity_next_id = 1
        else:
            self.activity_events = []
            self.activity_next_id = 1

    def save_activity_log(self):
        with self.activity_lock:
            atomic_write_text(
                ACTIVITY_LOG_FILE,
                json.dumps({"next_id": self.activity_next_id, "events": self.activity_events[-500:]},
                           ensure_ascii=False, indent=2, default=str),
            )

    def add_event(self, event_type, user, file_name, detail):
        with self.activity_lock:
            event = {
                "event_id": self.activity_next_id,
                "type": event_type,
                "timestamp": datetime.now().isoformat(),
                "user": user,
                "file": file_name,
                "detail": detail,
            }
            self.activity_events.append(event)
            self.activity_next_id += 1
            # 只保留最近 500 条
            if len(self.activity_events) > 500:
                self.activity_events = self.activity_events[-500:]
            self.save_activity_log()
            return event["event_id"]

    def get_events_after(self, after_id):
        return [e for e in self.activity_events if e["event_id"] > after_id]

    # ---- watch_config.json ----
    def _load_watch_config(self):
        self.watch_dirs = []
        if CONFIG_FILE.exists():
            try:
                data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                # 兼容旧格式
                if "watch_dir" in data and "watch_dirs" not in data:
                    self.watch_dirs = [data["watch_dir"]]
                else:
                    self.watch_dirs = data.get("watch_dirs", [])
            except Exception:
                self.watch_dirs = []
        # 验证所有路径存在
        self.watch_dirs = [d for d in self.watch_dirs if Path(d).exists() and Path(d).is_dir()]

    def save_watch_config(self):
        atomic_write_text(
            CONFIG_FILE,
            json.dumps({"watch_dirs": self.watch_dirs}, ensure_ascii=False, indent=2),
        )


state = AppState()


# ============================================================================
# Collaborative Editor — SSE-based real-time sync
# ============================================================================

EDITOR_LOCK = threading.RLock()
REVISION_LOCK = threading.RLock()
USER_COLORS = ["#e74c3c", "#3498db", "#2ecc71", "#f39c12", "#9b59b6", "#1abc9c"]

# y-py YDoc objects are thread-affine. Rooms therefore keep encoded CRDT bytes
# and reconstruct a short-lived document inside the request thread that uses it.
# editor_sessions[stored_name] = {
#     "users": {sid: {"nickname": str, "color": str, "queue": queue.Queue}},
#     "state": bytes,
#     "compile_timer": threading.Timer | None,
#     "last_content": str,
#     "last_pdf_key": str | None,
# }
editor_sessions = {}

import secrets as _secrets

def _get_session_id():
    return _secrets.token_hex(16)


def _collab_state_path(stored_name):
    key = hashlib.sha256(stored_name.encode("utf-8")).hexdigest()
    return COLLAB_STATE_DIR / f"{key}.bin"


def _doc_from_state(encoded_state):
    doc = YDoc()
    if encoded_state:
        apply_update(doc, encoded_state)
    return doc


def _content_from_state(encoded_state):
    doc = _doc_from_state(encoded_state)
    return str(doc.get_text("content"))


def _load_collab_state(stored_name):
    """Load the persisted CRDT and reconcile it with the visible .tex file."""
    fp = safe_resolve(stored_name)
    if not fp.exists() or not fp.is_file() or fp.suffix.lower() != ".tex":
        raise FileNotFoundError(stored_name)

    doc = YDoc()
    state_path = _collab_state_path(stored_name)
    if state_path.exists():
        apply_update(doc, state_path.read_bytes())

    disk_content = fp.read_text(encoding="utf-8", errors="replace")
    ytext = doc.get_text("content")
    current_content = str(ytext)
    if current_content != disk_content:
        with doc.begin_transaction() as txn:
            if len(ytext):
                ytext.delete_range(txn, 0, len(ytext))
            if disk_content:
                ytext.insert(txn, 0, disk_content)
        atomic_write_bytes(state_path, encode_state_as_update(doc))
    elif not state_path.exists():
        atomic_write_bytes(state_path, encode_state_as_update(doc))
    return encode_state_as_update(doc), disk_content


def _ensure_session(stored_name):
    with EDITOR_LOCK:
        if stored_name not in editor_sessions:
            encoded_state, content = _load_collab_state(stored_name)
            editor_sessions[stored_name] = {
                "users": {},
                "compile_timer": None,
                "compile_generation": 0,
                "compile_lock": threading.Lock(),
                "state": encoded_state,
                "revision": 0,
                "last_content": content,
                "last_pdf_key": None,
                "last_activity_log": 0.0,
                "last_snapshot_at": 0.0,
            }
        return editor_sessions[stored_name]


def _persist_collab_room(stored_name, room, doc):
    content = str(doc.get_text("content"))
    encoded_state = encode_state_as_update(doc)
    fp = safe_resolve(stored_name)
    atomic_write_text(fp, content)
    atomic_write_bytes(_collab_state_path(stored_name), encoded_state)
    room["state"] = encoded_state
    room["last_content"] = content
    return content


def _apply_collab_update(stored_name, update, nickname=""):
    """Merge one Yjs update and durably persist both text and CRDT state."""
    with EDITOR_LOCK:
        room = _ensure_session(stored_name)
        doc = _doc_from_state(room["state"])
        apply_update(doc, update)
        content = _persist_collab_room(stored_name, room, doc)
        room["revision"] += 1
        return room["revision"], content


def _replace_collab_content(stored_name, content):
    """Replace text through a Yjs transaction so connected clients receive a valid update."""
    with EDITOR_LOCK:
        room = _ensure_session(stored_name)
        doc = _doc_from_state(room["state"])
        before = encode_state_vector(doc)
        ytext = doc.get_text("content")
        with doc.begin_transaction() as txn:
            if len(ytext):
                ytext.delete_range(txn, 0, len(ytext))
            if content:
                ytext.insert(txn, 0, content)
        room["revision"] += 1
        _persist_collab_room(stored_name, room, doc)
        update = encode_state_as_update(doc, before)
        return room["revision"], update


def _revision_dir_for(stored_name):
    key = hashlib.sha256(stored_name.encode("utf-8")).hexdigest()
    return REVISION_DIR / key


def _list_revisions(stored_name):
    revision_dir = _revision_dir_for(stored_name)
    revisions = []
    for path in revision_dir.glob("*.json") if revision_dir.exists() else []:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            revisions.append({
                "id": path.stem,
                "created_at": data.get("created_at", ""),
                "user": data.get("user", ""),
                "reason": data.get("reason", "自动快照"),
                "size": len(data.get("content", "").encode("utf-8")),
                "sha256": data.get("sha256", ""),
            })
        except (OSError, ValueError):
            continue
    return sorted(revisions, key=lambda item: item["created_at"], reverse=True)


def _create_revision(stored_name, nickname, reason="自动快照"):
    with REVISION_LOCK:
        room = _ensure_session(stored_name)
        with EDITOR_LOCK:
            content = _content_from_state(room["state"])
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        existing = _list_revisions(stored_name)
        if existing and existing[0].get("sha256") == sha:
            return existing[0]["id"]

        created_at = datetime.now().isoformat()
        revision_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f") + f"_{sha[:10]}"
        revision_dir = _revision_dir_for(stored_name)
        payload = {
            "stored_name": stored_name,
            "created_at": created_at,
            "user": nickname,
            "reason": reason,
            "sha256": sha,
            "content": content,
        }
        atomic_write_text(
            revision_dir / f"{revision_id}.json",
            json.dumps(payload, ensure_ascii=False, indent=2),
        )
        revisions = sorted(revision_dir.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
        for old_path in revisions[40:]:
            try:
                old_path.unlink()
            except OSError:
                pass
        room["last_snapshot_at"] = time_mod.time()
        _broadcast_all(stored_name, "history", {"revision_id": revision_id})
        return revision_id


def _load_revision_content(stored_name, revision_id):
    if not re.fullmatch(r"[0-9]{8}_[0-9]{6}_[0-9]{6}_[a-f0-9]{10}", revision_id or ""):
        raise ValueError("版本编号无效")
    path = _revision_dir_for(stored_name) / f"{revision_id}.json"
    if not path.exists():
        raise FileNotFoundError(revision_id)
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("content", "")

def _broadcast_to_room(stored_name, event_name, data, exclude_sid=None):
    """向编辑室所有用户推送 SSE 事件"""
    room = _ensure_session(stored_name)
    with EDITOR_LOCK:
        for sid, u in list(room["users"].items()):
            if sid != exclude_sid:
                try:
                    u["queue"].put_nowait({"event": event_name, "data": data})
                except queue.Full:
                    pass  # 客户端太慢，跳过

def _broadcast_all(stored_name, event_name, data):
    """向编辑室所有用户（含发送者）推送"""
    room = _ensure_session(stored_name)
    with EDITOR_LOCK:
        for sid, u in list(room["users"].items()):
            try:
                u["queue"].put_nowait({"event": event_name, "data": data})
            except queue.Full:
                pass

def _compile_latex_async(stored_name, generation):
    """Compile one document serially and discard results from stale revisions."""
    try:
        tex_path = safe_resolve(stored_name)
        room = _ensure_session(stored_name)
    except (ValueError, FileNotFoundError):
        return

    with room["compile_lock"]:
        with EDITOR_LOCK:
            if room.get("compile_generation") != generation:
                return
            revision = room["revision"]
        _broadcast_all(stored_name, "compile_status", {"status": "compiling", "revision": revision})
        result = compile_latex(tex_path)
        with EDITOR_LOCK:
            if room.get("compile_generation") != generation or room["revision"] != revision:
                return
        if result:
            pdf_path, cache_key = result
            pdf_url = f"/latex-pdf?key={cache_key}&ts={int(time_mod.time())}"
            _broadcast_all(stored_name, "pdf_ready", {"pdf_url": pdf_url, "key": cache_key, "revision": revision})
            _broadcast_all(stored_name, "compile_status", {"status": "done", "revision": revision})
            room["last_pdf_key"] = cache_key
        else:
            error_detail = get_latex_error(tex_path)
            error_payload = {
                "status": "error",
                "revision": revision,
                "error": error_detail or "未知编译错误",
            }
            _broadcast_all(stored_name, "compile_error", error_payload)
            _broadcast_all(stored_name, "compile_status", error_payload)

def _schedule_compile(stored_name, delay=4.0):
    """Debounce edits and keep at most one effective compile per document."""
    room = _ensure_session(stored_name)
    with EDITOR_LOCK:
        if room.get("compile_timer"):
            room["compile_timer"].cancel()
        room["compile_generation"] += 1
        generation = room["compile_generation"]
        timer = threading.Timer(delay, _compile_latex_async, args=[stored_name, generation])
        timer.daemon = True
        room["compile_timer"] = timer
        timer.start()

def _add_user_to_room(stored_name, sid, nickname):
    """添加用户到编辑室，返回分配的 color"""
    room = _ensure_session(stored_name)
    with EDITOR_LOCK:
        color_idx = len(room["users"]) % len(USER_COLORS)
        color = USER_COLORS[color_idx]
        room["users"][sid] = {
            "nickname": nickname,
            "color": color,
            "queue": queue.Queue(maxsize=200),
            "awareness": None,
        }
    # 广播用户列表
    users_list = [{"nickname": u["nickname"], "color": u["color"]} for u in room["users"].values()]
    _broadcast_all(stored_name, "users", {"users": users_list})
    return color

def _remove_user_from_room(stored_name, sid, expected_queue=None):
    """从编辑室移除用户"""
    with EDITOR_LOCK:
        room = editor_sessions.get(stored_name)
        if room is None:
            return
        if sid in room["users"] and (expected_queue is None or room["users"][sid]["queue"] is expected_queue):
            del room["users"][sid]
        # 如果房间空了，清理
        if not room["users"]:
            if room.get("compile_timer"):
                room["compile_timer"].cancel()
            if stored_name in editor_sessions:
                del editor_sessions[stored_name]
            return
    users_list = [{"nickname": u["nickname"], "color": u["color"]} for u in room["users"].values()]
    _broadcast_all(stored_name, "users", {"users": users_list})


# ============================================================================
# Utility Functions
# ============================================================================

def size_str(n):
    for u in ["B", "KB", "MB", "GB"]:
        if n < 1024:
            return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


def compute_sha256(filepath):
    """计算文件 SHA256"""
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        while True:
            chunk = f.read(8192)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def safe_filename(name, max_len=80):
    """清理文件名：保留 ASCII 字母数字、._- 和中文，但文件名只保留 ASCII"""
    # 文件名本身只保留 ASCII 安全字符
    safe = re.sub(r'[^a-zA-Z0-9.\-_() ]', '_', name)
    safe = re.sub(r'_+', '_', safe)
    if len(safe) > max_len:
        stem, ext = os.path.splitext(safe)
        stem = stem[:max_len - len(ext)]
        safe = stem + ext
    return safe.strip("_.")


def safe_nick_for_filename(nickname):
    """将昵称转为文件名安全的 ASCII 片段"""
    # 如果是纯 ASCII 则保留，否则用 hash 缩写
    if re.match(r'^[a-zA-Z0-9_]+$', nickname):
        return nickname[:12]
    return hashlib.md5(nickname.encode()).hexdigest()[:8]


def generate_stored_name(original_name, nickname, question_tag):
    """生成唯一文件名：YYYYMMDD_HHMMSS_{safe_nick}_{question}_{safe_name}.{ext}"""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    stem, ext = os.path.splitext(original_name)
    if not ext:
        ext = ".txt"
    safe_stem = safe_filename(stem, 50)
    nick_tag = safe_nick_for_filename(nickname)
    return f"{ts}_{nick_tag}_{question_tag}_{safe_stem}{ext.lower()}"


def normalize_question(value):
    return value if value in {"general", "A", "B", "C"} else "general"


def store_shared_content(logical_name, content, nickname, question="general", source="upload"):
    """Store one immutable shared-file version and return its metadata."""
    logical_path = _normalize_logical_path(logical_name, Path(logical_name).name or "shared_file")
    original_name = logical_path.rsplit("/", 1)[-1]
    extension = Path(original_name).suffix.lower()
    if extension in BLOCKED_EXTENSIONS:
        raise ValueError(f"禁止上传此类型文件：{extension}")
    if len(content) > MAX_UPLOAD_MB * 1024 * 1024:
        raise ValueError(f"文件 {original_name} 超过 {MAX_UPLOAD_MB}MB 限制")

    question = normalize_question(question)
    stored_name = generate_stored_name(original_name, nickname, question)
    destination = SHARED_DIR / stored_name
    atomic_write_bytes(destination, content)
    metadata = {
        "original_name": original_name,
        "logical_path": logical_path,
        "stored_name": stored_name,
        "uploaded_by": nickname,
        "uploaded_at": datetime.now().isoformat(),
        "source": source,
        "sha256": hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "status": "pending",
        "question": question,
        "mime_type": mimetypes.guess_type(original_name)[0] or "application/octet-stream",
    }
    try:
        state.set_file_meta(stored_name, metadata)
    except Exception:
        try:
            destination.unlink()
        except OSError:
            pass
        raise
    return metadata


def get_nickname(request_obj):
    """从 Cookie 读取昵称"""
    nick = request_obj.cookies.get("nickname", "")
    if not nick:
        import random
        nick = f"TeamMember_{random.randint(1000, 9999)}"
    return nick


def scan_files():
    """扫描 shared_files 目录，返回带元数据的文件列表"""
    files = []
    if not SHARED_DIR.exists():
        return files
    for f in sorted(SHARED_DIR.rglob("*"), key=lambda x: x.stat().st_mtime, reverse=True):
        if not f.is_file() or f.name.startswith(".") or f.suffix.lower() in BLOCKED_EXTENSIONS:
            continue
        s = f.stat()
        stored_name = f.name
        meta = state.get_file_meta(stored_name)
        original_name = meta.get("original_name", stored_name)
        logical_path = _logical_path_for(stored_name, meta)
        extension = f.suffix.lower()
        files.append({
            "stored_name": stored_name,
            "original_name": original_name,
            "logical_path": logical_path,
            "name": f"{logical_path} {original_name}",
            "size": s.st_size,
            "size_h": size_str(s.st_size),
            "mtime": datetime.fromtimestamp(s.st_mtime).strftime("%m-%d %H:%M"),
            "mtime_raw": s.st_mtime,
            "uploaded_at": meta.get("uploaded_at", datetime.fromtimestamp(s.st_mtime).isoformat()),
            "ext": extension,
            "type": SUPPORTED.get(extension, extension.lstrip(".").upper() or "文件"),
            "uploaded_by": meta.get("uploaded_by", "legacy"),
            "source": meta.get("source", "legacy"),
            "status": meta.get("status", "pending"),
            "question": meta.get("question", "general"),
        })

    groups = {}
    for item in files:
        groups.setdefault(item["logical_path"].lower(), []).append(item)
    for versions in groups.values():
        versions.sort(key=lambda item: (item["uploaded_at"], item["mtime_raw"], item["stored_name"]))
        for index, item in enumerate(versions, start=1):
            item["version_count"] = len(versions)
            item["version_number"] = index
            item["is_latest"] = index == len(versions)
    return files


def read_text_file(filepath):
    for enc in ["utf-8", "gbk", "gb2312", "latin-1"]:
        try:
            return Path(filepath).read_text(encoding=enc)
        except (UnicodeDecodeError, Exception):
            continue
    return None


LATEX_RESOURCE_EXTENSIONS = {
    ".tex", ".png", ".jpg", ".jpeg", ".pdf", ".eps", ".svg",
    ".bib", ".cls", ".sty", ".bst",
}
LATEX_GRAPHICS_EXTENSIONS = (".pdf", ".png", ".jpg", ".jpeg", ".eps", ".svg")
WATCH_IGNORED_EXTENSIONS = {
    ".aux", ".log", ".out", ".toc", ".fls", ".fdb_latexmk", ".synctex", ".gz",
}
LOGICAL_SUBDIRS = {"sections", "tables", "figures", "images", "assets"}


def _normalize_logical_path(value, fallback):
    raw = str(value or "").replace("\\", "/").strip("/")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." or ":" in part for part in parts):
        return Path(fallback).name
    return "/".join(parts)


def _logical_path_for(stored_name, meta):
    if meta.get("logical_path"):
        return _normalize_logical_path(meta["logical_path"], meta.get("original_name", stored_name))

    watched_from = meta.get("watched_from")
    if watched_from:
        source = Path(watched_from).resolve()
        for watch_dir in getattr(state, "watch_dirs", []):
            root = Path(watch_dir).resolve()
            try:
                relative = source.relative_to(root)
            except ValueError:
                continue
            if root.name.lower() in LOGICAL_SUBDIRS:
                relative = Path(root.name) / relative
            return _normalize_logical_path(relative.as_posix(), source.name)

    return _normalize_logical_path(meta.get("original_name", stored_name), stored_name)


def _project_file_entries(current_file):
    """Choose one deterministic shared version for every logical project path."""
    current_file = Path(current_file).resolve()
    metadata = getattr(state, "file_meta", {})
    candidates = {}
    for source in SHARED_DIR.rglob("*"):
        if not source.is_file() or source.suffix.lower() not in LATEX_RESOURCE_EXTENSIONS:
            continue
        stored_name = source.name
        meta = dict(metadata.get(stored_name, {}))
        logical_path = _logical_path_for(stored_name, meta)
        status_rank = {"final": 0, "accepted": 1, "verified": 2, "pending": 3, "rejected": 4}.get(meta.get("status"), 3)
        candidate = {
            "source": source,
            "logical_path": logical_path,
            "status_rank": status_rank,
            "uploaded_at": meta.get("uploaded_at", ""),
            "current": source.resolve() == current_file,
        }
        candidates.setdefault(logical_path.lower(), []).append(candidate)

    selected = []
    for group in candidates.values():
        current = next((item for item in group if item["current"]), None)
        if current is not None:
            selected.append(current)
            continue
        group.sort(key=lambda item: item["uploaded_at"], reverse=True)
        group.sort(key=lambda item: item["status_rank"])
        selected.append(group[0])
    selected.sort(key=lambda item: item["logical_path"].lower())
    return selected


def _latex_cache_key(tex_file, is_snippet=None):
    tex_file = Path(tex_file).resolve()
    if is_snippet is None:
        content = tex_file.read_text(encoding="utf-8", errors="replace")
        is_snippet = "\\documentclass" not in content and "\\begin{document}" not in content
    digest = hashlib.md5()
    digest.update(b"workspace-compiler-v3-missing-placeholders\0")
    digest.update(f"wrap={is_snippet}\0entry={tex_file.name}\0".encode("utf-8"))
    if is_snippet:
        digest.update(b"snippet-preamble-v2-bm\0")
    found_current = False
    for item in _project_file_entries(tex_file):
        source = item["source"]
        found_current = found_current or source.resolve() == tex_file
        digest.update(item["logical_path"].encode("utf-8"))
        digest.update(b"\0")
        digest.update(source.read_bytes())
        digest.update(b"\0")
    if not found_current:
        digest.update(tex_file.name.encode("utf-8"))
        digest.update(tex_file.read_bytes())
    return digest.hexdigest()


def _prepare_latex_workspace(tex_file, work_dir, is_snippet, original_content):
    entries = _project_file_entries(tex_file)
    current_item = next((item for item in entries if item["source"].resolve() == tex_file.resolve()), None)
    entry_logical = current_item["logical_path"] if current_item else tex_file.name

    for item in entries:
        destination = work_dir / Path(item["logical_path"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        if item["source"].resolve() == tex_file.resolve() and is_snippet:
            wrapped = r"""\documentclass[12pt,a4paper]{ctexart}
\usepackage{amsmath,amsfonts,amssymb}
\usepackage{bm}
\usepackage{geometry}
\geometry{margin=2.5cm}
\usepackage{graphicx}
\usepackage{siunitx}
\usepackage{hyperref}
\usepackage{booktabs}
\usepackage{float}
\usepackage{array}
\begin{document}
""" + original_content + r"""
\end{document}
"""
            destination.write_text(wrapped, encoding="utf-8")
        else:
            shutil.copy2(item["source"], destination)

    destination = work_dir / Path(entry_logical)
    if not destination.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        if is_snippet:
            destination.write_text(
                "\\documentclass[12pt,a4paper]{ctexart}\n\\begin{document}\n" + original_content + "\n\\end{document}\n",
                encoding="utf-8",
            )
        else:
            shutil.copy2(tex_file, destination)
    return destination


def _latex_compile_context(work_dir, dest_tex):
    """Return a TeX-safe entry argument and search environment for a workspace."""
    work_dir = Path(work_dir).resolve()
    dest_tex = Path(dest_tex).resolve()
    directories = ["."]
    directories.extend(
        path.relative_to(work_dir).as_posix()
        for path in sorted(work_dir.rglob("*"))
        if path.is_dir()
    )

    environment = os.environ.copy()
    existing = environment.get("TEXINPUTS", "")
    search_path = os.pathsep.join(directories)
    environment["TEXINPUTS"] = search_path + os.pathsep + existing
    return dest_tex.relative_to(work_dir).as_posix(), environment


def _is_latex_comment(text, position):
    line_start = text.rfind("\n", 0, position) + 1
    prefix = text[line_start:position]
    for index, character in enumerate(prefix):
        if character != "%":
            continue
        backslashes = 0
        cursor = index - 1
        while cursor >= 0 and prefix[cursor] == "\\":
            backslashes += 1
            cursor -= 1
        if backslashes % 2 == 0:
            return True
    return False


def _patch_missing_latex_resources(tex_file, work_dir):
    """Replace missing body resources with visible boxes in the build copy only."""
    tex_file = Path(tex_file)
    work_dir = Path(work_dir)
    content = tex_file.read_text(encoding="utf-8", errors="replace")
    document_start = content.find("\\begin{document}")
    if document_start < 0:
        return []

    prefix_end = document_start + len("\\begin{document}")
    body = content[prefix_end:]
    ignored_ranges = [
        (match.start(), match.end())
        for match in re.finditer(
            r"\\begin\{(verbatim\*?|lstlisting|minted|tcode)\}.*?\\end\{\1\}",
            body,
            flags=re.DOTALL,
        )
    ]
    search_roots = [work_dir]
    search_roots.extend(sorted(path for path in work_dir.rglob("*") if path.is_dir()))
    missing = []

    def should_ignore(match):
        return _is_latex_comment(body, match.start()) or any(
            start <= match.start() < end for start, end in ignored_ranges
        )

    def resource_exists(reference, extensions):
        reference = reference.strip().strip('"')
        if not reference or any(token in reference for token in ("\\", "#", "{")):
            return True
        relative = Path(reference.replace("/", os.sep))
        candidates = [relative]
        if relative.suffix.lower() not in extensions:
            candidates.extend(Path(str(relative) + extension) for extension in extensions)
        if relative.is_absolute():
            return any(candidate.is_file() for candidate in candidates)
        return any((root / candidate).is_file() for root in search_roots for candidate in candidates)

    def placeholder(kind, reference):
        label = "Missing image" if kind == "image" else "Missing file"
        return (
            r"\begingroup\setlength{\fboxsep}{8pt}"
            r"\fbox{\parbox[c][2.4cm][c]{0.85\linewidth}{\centering"
            + f"\\textbf{{{label}}}\\par\\texttt{{\\detokenize{{{reference}}}}}"
            + r"}}\endgroup"
        )

    def replace_graphic(match):
        if should_ignore(match):
            return match.group(0)
        reference = match.group("reference").strip()
        if resource_exists(reference, LATEX_GRAPHICS_EXTENSIONS):
            return match.group(0)
        missing.append(("image", reference))
        return placeholder("image", reference)

    def replace_input(match):
        if should_ignore(match):
            return match.group(0)
        reference = match.group("reference").strip()
        if resource_exists(reference, (".tex",)):
            return match.group(0)
        missing.append(("file", reference))
        return placeholder("file", reference)

    body = re.sub(
        r"\\includegraphics\s*(?:\[[^\]]*\]\s*)?\{(?P<reference>[^{}]+)\}",
        replace_graphic,
        body,
    )
    body = re.sub(
        r"\\(?:input|include|subfile)\s*\{(?P<reference>[^{}]+)\}",
        replace_input,
        body,
    )
    tex_file.write_text(content[:prefix_end] + body, encoding="utf-8")
    return list(dict.fromkeys(missing))


def _prune_latex_cache(max_pdfs=80, max_logs=80):
    for extension, limit in ((".pdf", max_pdfs), (".log", max_logs)):
        files = sorted(LATEX_CACHE_DIR.glob(f"*{extension}"), key=lambda path: path.stat().st_mtime, reverse=True)
        for old_file in files[limit:]:
            try:
                old_file.unlink()
            except OSError:
                pass


def _patch_missing_inputs(tex_file, source_dir):
    """智能处理 \input/\include 引用：自动匹配 renamed 文件 + 注释缺失"""
    content = tex_file.read_text(encoding="utf-8", errors="replace")
    modified = False
    replacements = {}  # {old_ref: matched_filename}

    def find_match(ref_name):
        """在 source_dir 中查找匹配 ref_name 的文件"""
        # 转义特殊字符用于正则
        base = os.path.basename(ref_name)
        stem, _ = os.path.splitext(base)

        # 1. 精确匹配
        for ext in ["", ".tex"]:
            candidate = source_dir / (ref_name + ext)
            if candidate.exists():
                return candidate.name

        # 2. 在 source_dir 中搜索文件名包含 stem 的 .tex 文件
        candidates = []
        for f in source_dir.glob("*.tex"):
            f_stem = os.path.splitext(f.name)[0]
            if stem.lower() in f_stem.lower() or f_stem.lower() in stem.lower():
                candidates.append(f.name)

        # 3. 最佳匹配：按原文件名查 metadata
        if not candidates:
            for sn, meta in state.file_meta.items():
                orig = meta.get("original_name", "")
                if stem.lower() in orig.lower() or orig.lower() in stem.lower():
                    fp = source_dir / sn
                    if fp.exists():
                        candidates.append(sn)

        if candidates:
            return candidates[0]  # 返回第一个匹配
        return None

    def replace_missing(m):
        nonlocal modified
        filename = m.group(1).strip()

        candidate = source_dir / filename
        if candidate.exists():
            return m.group(0)
        for ext in [".tex", ""]:
            c2 = source_dir / (filename + ext)
            if c2.exists():
                return m.group(0)

        # 尝试智能匹配
        match = find_match(filename)
        if match:
            replacements[filename] = match
            return m.group(0).replace(filename, match)

        modified = True
        return f"% [缺失文件] {m.group(0).strip()}"

    # 匹配 \input{...}, \include{...}, \subfile{...}
    content = re.sub(r'\\(?:input|include|subfile)\{([^}]+)\}', replace_missing, content)

    if modified or replacements:
        tex_file.write_text(content, encoding="utf-8")


def compile_latex(tex_path):
    """Compile a shared LaTeX project with deterministic dependencies and caching."""
    tex_file = Path(tex_path)
    if not tex_file.exists():
        return None

    original_content = tex_file.read_text(encoding="utf-8", errors="replace")
    is_snippet = ('\\documentclass' not in original_content and
                  '\\begin{document}' not in original_content)
    cache_key = _latex_cache_key(tex_file, is_snippet)
    cached_pdf = LATEX_CACHE_DIR / f"{cache_key}.pdf"

    if cached_pdf.exists():
        return (cached_pdf, cache_key)

    LATEX_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    work_dir = LATEX_CACHE_DIR / f"build_{cache_key}"
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    log_file = LATEX_CACHE_DIR / f"{cache_key}.log"

    try:
        dest_tex = _prepare_latex_workspace(tex_file, work_dir, is_snippet, original_content)
        missing_resources = _patch_missing_latex_resources(dest_tex, work_dir)

        compilers = [
            str(TEXLIVE_BIN / "xelatex.exe"),
            str(TEXLIVE_BIN / "pdflatex.exe"),
            "xelatex",
            "pdflatex",
        ]
        latex_exe = None
        for c in compilers:
            if Path(c).exists() or c in ("xelatex", "pdflatex"):
                try:
                    test = subprocess.run([c, "--version"], capture_output=True,
                                          encoding="utf-8", errors="replace", timeout=10)
                    if test.returncode == 0:
                        latex_exe = c
                        break
                except Exception:
                    continue
        if latex_exe is None:
            atomic_write_text(log_file, "未找到 xelatex 或 pdflatex。请检查 TeXLive 安装和 PATH。")
            return None

        entry_argument, compile_environment = _latex_compile_context(work_dir, dest_tex)
        cmd_base = [latex_exe, "-interaction=nonstopmode",
                    "-halt-on-error", "-output-directory", str(work_dir),
                    entry_argument]

        result1 = subprocess.run(cmd_base, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace",
                                 cwd=str(work_dir), env=compile_environment, timeout=60)
        result2 = subprocess.run(cmd_base, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace",
                                 cwd=str(work_dir), env=compile_environment, timeout=60)
        pdf_file = work_dir / f"{dest_tex.stem}.pdf"
        log_parts = [
            f"=== Compiler: {latex_exe} ===",
            f"=== Auto-wrap: {is_snippet} ===",
            "=== Missing resources replaced ===\n" + (
                "\n".join(f"{kind}: {reference}" for kind, reference in missing_resources)
                if missing_resources else "None"
            ),
            f"=== Pass 1 (exit {result1.returncode}) ===\n{result1.stdout}\n{result1.stderr}",
            f"=== Pass 2 (exit {result2.returncode}) ===\n{result2.stdout}\n{result2.stderr}",
        ]
        atomic_write_text(log_file, "\n".join(log_parts))

        if result1.returncode == 0 and result2.returncode == 0 and pdf_file.exists():
            shutil.move(str(pdf_file), str(cached_pdf))
            shutil.rmtree(work_dir, ignore_errors=True)
            _prune_latex_cache()
            return (cached_pdf, cache_key)
        shutil.rmtree(work_dir, ignore_errors=True)
        _prune_latex_cache()
        return None

    except subprocess.TimeoutExpired:
        atomic_write_text(log_file, "LaTeX 编译超过 60 秒，任务已终止。")
        shutil.rmtree(work_dir, ignore_errors=True)
        return None
    except Exception as exc:
        atomic_write_text(log_file, f"LaTeX 编译内部错误：{type(exc).__name__}: {exc}")
        shutil.rmtree(work_dir, ignore_errors=True)
        return None


# ============================================================================
# Watch Import
# ============================================================================

def import_from_watch_dirs():
    """Import stable changed files without blocking page requests."""
    imported = []
    for watch_dir_str in list(state.watch_dirs):
        watch_path = Path(watch_dir_str)
        if not watch_path.exists() or not watch_path.is_dir():
            continue
        # 安全检查：禁止导入 shared_files 本身
        try:
            if str(watch_path.resolve()) == str(SHARED_DIR.resolve()) or \
               str(watch_path.resolve()).startswith(str(SHARED_DIR.resolve()) + os.sep):
                continue
        except Exception:
            continue

        for src_file in watch_path.rglob("*"):
            if not src_file.is_file() or src_file.name.startswith("."):
                continue
            if src_file.suffix.lower() in BLOCKED_EXTENSIONS:
                continue
            if src_file.suffix.lower() in WATCH_IGNORED_EXTENSIONS:
                continue

            # 防半截文件：文件最后修改时间距今至少 5 秒
            src_stat = src_file.stat()
            if time_mod.time() - src_stat.st_mtime < 5:
                continue

            if src_stat.st_size > MAX_UPLOAD_MB * 1024 * 1024:
                continue

            source_meta = [
                (stored_name, meta) for stored_name, meta in list(state.file_meta.items())
                if meta.get("watched_from") == str(src_file)
            ]
            latest_source = max(source_meta, key=lambda item: item[1].get("uploaded_at", ""), default=None)
            if latest_source:
                stored_name, previous = latest_source
                if (previous.get("source_mtime") == src_stat.st_mtime and
                        previous.get("source_size") == src_stat.st_size):
                    if not previous.get("logical_path"):
                        previous = dict(previous)
                        previous["logical_path"] = _logical_path_for(stored_name, previous)
                        state.set_file_meta(stored_name, previous)
                    continue

            try:
                sha = compute_sha256(str(src_file))
            except Exception:
                continue

            matching = next(((name, meta) for name, meta in source_meta if meta.get("sha256") == sha), None)
            if matching:
                stored_name, existing = matching
                existing = dict(existing)
                existing["source_mtime"] = src_stat.st_mtime
                existing["source_size"] = src_stat.st_size
                existing["logical_path"] = _logical_path_for(stored_name, existing)
                state.set_file_meta(stored_name, existing)
                continue

            stored_name = generate_stored_name(src_file.name, "Host", "general")
            dest = SHARED_DIR / stored_name
            try:
                shutil.copy2(str(src_file), str(dest))
            except Exception:
                continue

            meta = {
                "original_name": src_file.name,
                "stored_name": stored_name,
                "uploaded_by": "Host",
                "uploaded_at": datetime.now().isoformat(),
                "source": "watch_import",
                "watched_from": str(src_file),
                "source_mtime": src_stat.st_mtime,
                "source_size": src_stat.st_size,
                "logical_path": _logical_path_for(stored_name, {
                    "watched_from": str(src_file), "original_name": src_file.name,
                }),
                "sha256": sha,
                "size": src_stat.st_size,
                "status": "pending",
                "question": "general",
                "mime_type": mimetypes.guess_type(src_file.name)[0] or "application/octet-stream",
            }
            state.set_file_meta(stored_name, meta)
            state.add_event("watch_import", "Host", stored_name,
                            f"从监控目录导入了 {src_file.name} ({size_str(src_stat.st_size)})")
            imported.append(stored_name)
    return imported


WATCH_STOP_EVENT = threading.Event()
WATCH_THREAD = None


def _watch_loop():
    while not WATCH_STOP_EVENT.is_set():
        try:
            import_from_watch_dirs()
        except Exception as exc:
            print(f"Watch scan failed: {exc}")
        WATCH_STOP_EVENT.wait(3.0)


def start_background_services():
    global WATCH_THREAD
    if WATCH_THREAD and WATCH_THREAD.is_alive():
        return
    WATCH_STOP_EVENT.clear()
    WATCH_THREAD = threading.Thread(target=_watch_loop, name="file-watch", daemon=True)
    WATCH_THREAD.start()


# ============================================================================
# HTML Templates
# ============================================================================

LOGIN_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>AI 协作内容共享平台 — 登录</title>
<style>
:root { --bg: #f5f5f5; --card: #ffffff; --text: #333; --muted: #888; --border: #e0e0e0; --accent: #4CAF50; --radius: 8px; }
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Microsoft YaHei', sans-serif; background: var(--bg); display: flex; align-items: center; justify-content: center; height: 100vh; }
.login-card { background: var(--card); padding: 40px; border-radius: var(--radius); box-shadow: 0 2px 12px rgba(0,0,0,0.1); width: 380px; text-align: center; }
.login-card h1 { font-size: 24px; margin-bottom: 8px; }
.login-card .sub { color: var(--muted); font-size: 14px; margin-bottom: 24px; }
.login-card label { display: block; font-size: 13px; font-weight: 600; margin-bottom: 4px; color: var(--muted); text-align: left; }
.login-card input[type="password"] { width: 100%; padding: 10px 14px; border: 1px solid var(--border); border-radius: var(--radius); font-size: 14px; font-family: inherit; margin-bottom: 16px; }
.login-card input[type="password"]:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px rgba(76,175,80,0.15); }
.login-card button { width: 100%; padding: 10px; border: none; border-radius: var(--radius); font-size: 15px; cursor: pointer; font-weight: 600; background: var(--accent); color: white; }
.login-card button:hover { background: #45a049; }
.login-card .hint { font-size: 12px; color: var(--muted); margin-top: 16px; }
.error-msg { background: #ffebee; color: #c62828; padding: 10px; border-radius: var(--radius); margin-bottom: 16px; font-size: 13px; display: none; }
.error-msg.show { display: block; }
</style>
</head>
<body>
<div class="login-card">
  <h1>&#x1F916; AI 协作内容共享平台</h1>
  <p class="sub">数学建模比赛 — 团队共享空间</p>
  <div class="error-msg" id="errorMsg">{{ error_msg }}</div>
  <form method="POST" action="/login">
    <label for="pwd">&#x1F511; 输入团队密码</label>
    <input type="password" id="pwd" name="password" placeholder="输入密码后回车..." autofocus>
    <button type="submit">进入平台</button>
  </form>
  <p class="hint">&#x1F4A1; 输入团队密码进入队员模式<br>输入管理员密码进入管理模式</p>
</div>
{% if error_msg %}
<script>document.getElementById('errorMsg').classList.add('show');</script>
{% endif %}
</body>
</html>
"""

MAIN_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>AI 协作内容共享平台</title>
<style>
:root {
  --bg: #f5f5f5; --card: #ffffff; --text: #333333; --muted: #888888;
  --border: #e0e0e0; --accent: #4CAF50; --accent-hover: #45a049;
  --danger: #e74c3c; --warning: #f39c12; --info: #3498db; --radius: 6px;
  --status-pending: #95a5a6; --status-verified: #3498db;
  --status-accepted: #2ecc71; --status-rejected: #e74c3c; --status-final: #9b59b6;
}
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Microsoft YaHei', sans-serif; background: var(--bg); color: var(--text); min-height: 100vh; }

.app { display: flex; height: 100vh; }
.sidebar { width: 300px; min-width: 300px; background: var(--card); border-right: 1px solid var(--border); display: flex; flex-direction: column; overflow-y: auto; padding: 16px; }
.main { flex: 1; display: flex; flex-direction: column; overflow: hidden; }

.sidebar h2 { font-size: 18px; margin-bottom: 4px; }
.sidebar .role-badge { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600; }
.role-admin { background: #e8f5e9; color: #2e7d32; }
.role-member { background: #e3f2fd; color: #1565c0; }
.sidebar .section { margin-bottom: 14px; padding-bottom: 14px; border-bottom: 1px solid var(--border); }
.sidebar .section:last-child { border-bottom: none; }
.sidebar label { display: block; font-size: 13px; font-weight: 600; margin-bottom: 4px; color: var(--muted); }
.sidebar input[type="text"], .sidebar input[type="password"],
.sidebar textarea, .sidebar select { width: 100%; padding: 7px 10px; border: 1px solid var(--border); border-radius: var(--radius); font-size: 13px; font-family: inherit; }
.sidebar textarea { resize: vertical; }
.sidebar button, .sidebar .btn { width: 100%; padding: 7px 12px; border: none; border-radius: var(--radius); font-size: 13px; cursor: pointer; font-weight: 500; margin-top: 4px; }
.btn-primary { background: var(--accent); color: white; }
.btn-primary:hover { background: var(--accent-hover); }
.btn-secondary { background: #eee; color: var(--text); }
.btn-secondary:hover { background: #ddd; }
.btn-danger { background: var(--danger); color: white; }
.btn-danger:hover { background: #c0392b; }

/* 统计栏 */
.stats { display: flex; gap: 12px; padding: 12px 20px; background: var(--card); border-bottom: 1px solid var(--border); }
.stat { flex: 1; text-align: center; }
.stat .num { font-size: 22px; font-weight: 700; color: var(--accent); }
.stat .lbl { font-size: 12px; color: var(--muted); }

/* 内容区 */
.content { flex: 1; display: flex; overflow: hidden; }
.file-list { width: 300px; min-width: 300px; border-right: 1px solid var(--border); background: var(--card); overflow-y: auto; padding: 10px; display: flex; flex-direction: column; }
.preview { flex: 1; overflow-y: auto; padding: 20px; background: var(--bg); }

.search-box { margin-bottom: 8px; }
.search-box input { width: 100%; padding: 7px 10px; border: 1px solid var(--border); border-radius: var(--radius); font-size: 13px; }

/* 筛选行 */
.filter-row { display: flex; gap: 4px; margin-bottom: 8px; }
.filter-row select { flex: 1; padding: 4px 6px; border: 1px solid var(--border); border-radius: var(--radius); font-size: 11px; }
.latest-toggle { display: flex !important; align-items: center; gap: 6px; margin: 0 0 8px !important; font-size: 11px !important; font-weight: 500 !important; color: var(--text) !important; cursor: pointer; }
.latest-toggle input { width: 14px; height: 14px; accent-color: var(--accent); }
.upload-actions { display: grid; grid-template-columns: 1fr 1fr; gap: 5px; margin-top: 5px; }
.upload-actions button { margin: 0; }
.file-input-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden; opacity: 0; pointer-events: none; }

/* 文件列表项 */
.file-list-inner { flex: 1; overflow-y: auto; }
.file-item { display: flex; align-items: flex-start; padding: 8px 10px; margin: 2px 0; border-radius: var(--radius); cursor: pointer; border-left: 3px solid transparent; transition: all 0.12s; position: relative; }
.file-item:hover { background: #f0f0f0; }
.file-item.active { border-left-color: var(--accent); background: #e8f5e9; }
.file-item .fi-icon { font-size: 18px; margin-right: 8px; flex-shrink: 0; }
.file-item .fi-info { flex: 1; min-width: 0; }
.file-item .fi-name { font-size: 13px; font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.file-item .fi-path { font-size: 10px; color: #607d8b; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.file-item .fi-meta { font-size: 11px; color: var(--muted); }
.file-item .fi-badges { display: flex; gap: 3px; margin-top: 2px; flex-wrap: wrap; }
.badge { display: inline-block; padding: 1px 6px; border-radius: 8px; font-size: 10px; font-weight: 600; }
.badge-status-pending { background: #ecf0f1; color: #7f8c8d; }
.badge-status-verified { background: #dbeafe; color: #1d4ed8; }
.badge-status-accepted { background: #d1fae5; color: #047857; }
.badge-status-rejected { background: #fee2e2; color: #b91c1c; }
.badge-status-final { background: #ede9fe; color: #6d28d9; }
.badge-question { background: #fef3c7; color: #92400e; }
.badge-version { background: #e8eef5; color: #455a64; }
.file-item .btn-delete { display: none; position: absolute; right: 6px; top: 50%; transform: translateY(-50%); width: 24px; height: 24px; border: none; background: var(--danger); color: white; border-radius: 50%; cursor: pointer; font-size: 11px; line-height: 24px; text-align: center; padding: 0; flex-shrink: 0; }
.file-item:hover .btn-delete { display: block; }
.file-item .btn-delete:hover { background: #c0392b; }

/* 预览区 */
.preview-header { margin-bottom: 16px; display: flex; align-items: flex-start; justify-content: space-between; flex-wrap: wrap; gap: 8px; }
.preview-header h3 { font-size: 18px; margin-bottom: 4px; }
.preview-header .ph-meta { font-size: 12px; color: var(--muted); }
.preview-body { background: var(--card); border: 1px solid var(--border); border-radius: var(--radius); padding: 20px; min-height: 400px; }
.status-select { padding: 4px 8px; border-radius: var(--radius); border: 1px solid var(--border); font-size: 12px; }

pre { background: #1e1e1e; color: #d4d4d4; padding: 16px; border-radius: var(--radius); overflow-x: auto; font-size: 13px; line-height: 1.5; }
code { font-family: 'Cascadia Code', 'Fira Code', 'Consolas', monospace; }

.markdown { line-height: 1.7; }
.markdown h1, .markdown h2, .markdown h3 { margin: 16px 0 8px; }
.markdown p { margin: 8px 0; }
.markdown ul, .markdown ol { padding-left: 20px; }
.markdown blockquote { border-left: 3px solid var(--accent); padding-left: 12px; color: var(--muted); margin: 12px 0; }
.markdown code { background: #f0f0f0; padding: 2px 6px; border-radius: 3px; font-size: 13px; }
.markdown pre { margin: 12px 0; }
.markdown pre code { background: transparent; padding: 0; }
.markdown table { border-collapse: collapse; width: 100%; margin: 12px 0; }
.markdown th, .markdown td { border: 1px solid var(--border); padding: 8px 12px; text-align: left; }
.markdown th { background: #f5f5f5; }

.data-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.data-table th { background: #f5f5f5; padding: 8px 10px; border: 1px solid var(--border); text-align: left; position: sticky; top: 0; }
.data-table td { padding: 6px 10px; border: 1px solid var(--border); }
.data-table tr:hover td { background: #fafafa; }
.table-wrap { max-height: 500px; overflow: auto; border: 1px solid var(--border); border-radius: var(--radius); }

.empty { text-align: center; padding: 80px 20px; color: #ccc; }
.empty .em-icon { font-size: 64px; }
.empty h3 { margin: 16px 0 8px; color: #aaa; }

a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
.download-btn { display: inline-block; padding: 7px 14px; background: var(--accent); color: white; border-radius: var(--radius); font-size: 13px; font-weight: 500; }
.download-btn:hover { background: var(--accent-hover); text-decoration: none; }
img.preview-img { max-width: 100%; border-radius: var(--radius); }
.pdf-frame { width: 100%; height: 700px; border: 1px solid var(--border); border-radius: var(--radius); }
.toast { position: fixed; top: 16px; right: 16px; padding: 12px 20px; border-radius: var(--radius); color: white; font-size: 14px; z-index: 9999; display: none; }
.toast.success { background: var(--accent); }
.toast.error { background: var(--danger); }
.toast.info { background: var(--info); }

/* 活动面板 */
.activity-panel { border-top: 1px solid var(--border); padding: 8px 10px; max-height: 150px; overflow-y: auto; background: #fafafa; font-size: 11px; }
.activity-panel .act-item { padding: 2px 0; color: var(--muted); border-bottom: 1px solid #f0f0f0; }

/* LaTeX */
.latex-preview { padding: 12px 0; }
.latex-preview .formula-block { margin: 16px 0; padding: 12px; background: #fafafa; border-left: 3px solid #7c3aed; border-radius: 0 var(--radius) var(--radius) 0; overflow-x: auto; }
.latex-source { margin-top: 12px; }
.latex-source summary { cursor: pointer; font-size: 13px; color: var(--muted); padding: 4px 0; }
.latex-source pre { margin-top: 8px; max-height: 400px; overflow-y: auto; }
@media (max-width: 820px) {
  .app { height: auto; min-height: 100vh; flex-direction: column; }
  .sidebar { width: 100%; min-width: 0; max-height: none; border-right: none; border-bottom: 1px solid var(--border); }
  .main { min-height: 75vh; overflow: visible; }
  .stats { padding: 8px; gap: 4px; }
  .stat .num { font-size: 17px; }
  .content { flex-direction: column; overflow: visible; }
  .file-list { width: 100%; min-width: 0; max-height: 55vh; border-right: none; border-bottom: 1px solid var(--border); }
  .preview { padding: 12px; min-height: 55vh; }
  .preview-body { padding: 12px; min-height: 300px; }
}
</style>

<script>
window.MathJax = {
  tex: { inlineMath: [['$', '$'], ['\\(', '\\)']], displayMath: [['$$', '$$'], ['\\[', '\\]']], processEscapes: true },
  options: { ignoreHtmlClass: 'no-mathjax', processHtmlClass: 'mathjax-process' }
};
</script>
<script id="MathJax-script" async src="https://cdn.jsdelivr.net/npm/mathjax@3/es5/tex-mml-chtml.js"></script>
</head>
<body>
<div class="app">
  <div class="sidebar">
    <h2>&#x1F916; AI 协作内容共享</h2>
    <div style="margin-bottom:12px;">
      <span class="role-badge {{ 'role-admin' if is_admin else 'role-member' }}">{{ '&#x1F451; 管理员' if is_admin else '&#x1F464; 队员' }}</span>
      <span style="font-size:12px;color:var(--muted);margin-left:4px;">{{ nickname }}</span>
    </div>

    <!-- 昵称修改 -->
    <div class="section">
      <label>&#x270F; 修改昵称</label>
      <form method="POST" action="/api/nickname" style="display:flex;gap:4px;">
        <input type="text" name="nickname" value="{{ nickname }}" style="flex:1;font-size:12px;padding:6px 8px;">
        <button type="submit" class="btn btn-primary" style="width:auto;padding:6px 10px;white-space:nowrap;">保存</button>
      </form>
    </div>

    <!-- 上传 -->
    <div class="section">
      <label>&#x1F4E4; 上传文件</label>
      <form id="uploadForm" enctype="multipart/form-data" method="POST" action="/upload">
        <select name="question" style="width:100%;margin-bottom:4px;padding:6px 8px;border:1px solid var(--border);border-radius:var(--radius);font-size:13px;">
          <option value="general">&#x1F4CB; 通用</option>
          <option value="A">&#x1F1E6; A 题</option>
          <option value="B">&#x1F1E7; B 题</option>
          <option value="C">&#x1F1E8; C 题</option>
        </select>
        <input type="file" name="file" id="fileInput" class="file-input-hidden" multiple onchange="document.getElementById('uploadForm').submit()">
        <input type="file" name="file" id="folderInput" class="file-input-hidden" multiple webkitdirectory directory onchange="document.getElementById('uploadForm').submit()">
        <div class="upload-actions">
          <button type="button" class="btn btn-secondary" onclick="document.getElementById('fileInput').click()">&#x1F4C4; 选择文件</button>
          <button type="button" class="btn btn-secondary" onclick="document.getElementById('folderInput').click()">&#x1F4C1; 选择目录</button>
        </div>
      </form>
      <div style="font-size:11px;color:var(--muted);margin-top:4px;">最大 {{ max_upload_mb }}MB，不支持可执行文件</div>
    </div>

    <!-- 新建 LaTeX -->
    <div class="section">
      <a href="/editor" class="btn btn-primary" style="display:block;text-align:center;text-decoration:none;background:#7c3aed;margin-bottom:4px;">&#x1F4DD; 新建 LaTeX 文档</a>
      <div style="font-size:11px;color:var(--muted);">创建在线协作编辑的 .tex 文档</div>
    </div>

    <!-- 粘贴 -->
    <div class="section">
      <label>&#x1F4DD; 粘贴文本</label>
      <form method="POST" action="/paste">
        <textarea name="text" rows="3" placeholder="在此粘贴 AI 生成的内容..."></textarea>
        <input type="text" name="filename" placeholder="文件名，如：output.md" style="margin-top:4px;">
        <select name="question" style="width:100%;margin:4px 0;padding:6px 8px;border:1px solid var(--border);border-radius:var(--radius);font-size:13px;">
          <option value="general">&#x1F4CB; 通用</option>
          <option value="A">A 题</option>
          <option value="B">B 题</option>
          <option value="C">C 题</option>
        </select>
        <button type="submit" class="btn btn-primary">&#x1F4BE; 保存文本</button>
      </form>
    </div>

    {% if is_admin %}
    <!-- 管理员：监控目录管理 -->
    <div class="section">
      <label>&#x1F4C1; 监控目录管理</label>
      <form method="POST" action="/api/watch-add" style="display:flex;gap:4px;">
        <input type="text" name="path" placeholder="添加监控目录路径..." style="flex:1;font-size:11px;padding:5px 6px;">
        <button type="submit" class="btn btn-primary" style="width:auto;padding:5px 8px;font-size:11px;">添加</button>
      </form>
      <div style="max-height:120px;overflow-y:auto;margin-top:4px;">
        {% for wd in watch_dirs %}
        <div style="display:flex;align-items:center;gap:4px;font-size:11px;padding:4px 0;border-bottom:1px solid #f0f0f0;">
          <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="{{ wd }}">&#x1F4C1; {{ wd }}</span>
          <form method="POST" action="/api/watch-remove" style="margin:0;">
            <input type="hidden" name="path" value="{{ wd }}">
            <button type="submit" class="btn-danger" style="padding:2px 6px;font-size:10px;width:auto;">&#x2716;</button>
          </form>
        </div>
        {% endfor %}
        {% if not watch_dirs %}
        <div style="font-size:11px;color:var(--muted);">暂无监控目录</div>
        {% endif %}
      </div>
      <form method="POST" action="/api/watch-scan" style="margin-top:4px;">
        <button type="submit" class="btn btn-secondary" style="font-size:11px;">&#x1F504; 手动扫描导入</button>
      </form>
    </div>
    {% endif %}

    <div style="text-align:center;color:var(--muted);font-size:11px;margin-top:auto;padding-top:8px;">
      &#x1F3C6; 数学建模比赛专用<br>AI 协作内容共享平台 v3.0<br>
      <a href="/logout" style="font-size:10px;">退出登录</a>
    </div>
  </div>

  <div class="main">
    <div class="stats">
      <div class="stat"><div class="num" id="statFiles">{{ stats.files }}</div><div class="lbl">文件总数</div></div>
      <div class="stat"><div class="num" id="statTypes">{{ stats.types }}</div><div class="lbl">文件类型</div></div>
      <div class="stat"><div class="num" id="statSize">{{ stats.size }}</div><div class="lbl">总大小</div></div>
      <div class="stat"><div class="num" id="statOnline">{{ stats.files }}</div><div class="lbl">共享文件</div></div>
    </div>

    <div class="content">
      <div class="file-list">
        <div class="search-box">
          <input type="text" id="searchInput" placeholder="&#x1F50D; 搜索文件..." oninput="filterFiles()">
        </div>
        <div class="filter-row">
          <select id="filterStatus" onchange="filterFiles()">
            <option value="">全部状态</option>
            <option value="pending">待审核</option>
            <option value="verified">已验证</option>
            <option value="accepted">已采纳</option>
            <option value="rejected">已拒绝</option>
            <option value="final">最终版</option>
          </select>
          <select id="filterQuestion" onchange="filterFiles()">
            <option value="">全部题目</option>
            <option value="general">通用</option>
            <option value="A">A题</option>
            <option value="B">B题</option>
            <option value="C">C题</option>
          </select>
        </div>
        <label class="latest-toggle"><input type="checkbox" id="latestOnly" checked onchange="filterFiles()">仅显示每个路径的最新版</label>
        <div class="file-list-inner" id="fileItems">
          {% if not files %}
          <div class="empty" style="padding:40px 10px;">
            <div style="font-size:40px;">&#x1F4C2;</div>
            <p style="font-size:13px;">暂无共享文件</p>
            <p style="font-size:12px;color:var(--muted);">上传文件或粘贴内容开始协作</p>
          </div>
          {% endif %}
          {% for f in files %}
          <div class="file-item {% if selected and selected.stored_name == f.stored_name %}active{% endif %}"
               data-name="{{ f.name|lower }}" data-status="{{ f.status }}" data-question="{{ f.question }}" data-latest="{{ 'true' if f.is_latest else 'false' }}"
               data-stored="{{ f.stored_name }}" data-ext="{{ f.ext }}"
               onclick="if('{{ f.ext }}'==='.tex'){window.location='/editor?file={{ f.stored_name|urlencode }}'}else{window.location='/?file={{ f.stored_name|urlencode }}'}">
            <div class="fi-icon">{{ f._icon }}</div>
            <div class="fi-info">
              <div class="fi-name" title="{{ f.original_name }}">{{ f.original_name }}</div>
              {% if f.logical_path != f.original_name %}<div class="fi-path" title="{{ f.logical_path }}">{{ f.logical_path }}</div>{% endif %}
              <div class="fi-meta">{{ f.type }} | {{ f.size_h }} | {{ f.mtime }} | {{ f.uploaded_by }}</div>
              <div class="fi-badges">
                <span class="badge badge-status-{{ f.status }}">{{ f.status }}</span>
                {% if f.question != 'general' %}<span class="badge badge-question">{{ f.question }}题</span>{% endif %}
                {% if f.version_count > 1 %}<span class="badge badge-version">v{{ f.version_number }}/{{ f.version_count }}</span>{% endif %}
              </div>
            </div>
            {% if is_admin %}
            <button class="btn-delete" title="删除" onclick="deleteFile(event, '{{ f.stored_name|urlencode }}')">&#x1F5D1;</button>
            {% endif %}
          </div>
          {% endfor %}
        </div>
        <!-- 活动面板 -->
        <div class="activity-panel" id="activityPanel">
          <div style="font-weight:600;margin-bottom:4px;">&#x1F4AC; 最近活动</div>
          {% for act in recent_activities %}
          <div class="act-item">{{ act.detail }}</div>
          {% endfor %}
          {% if not recent_activities %}
          <div class="act-item" style="color:#ccc;">暂无活动记录</div>
          {% endif %}
        </div>
      </div>

      <div class="preview" id="previewArea">
        {% if not selected %}
        <div class="empty">
          <div class="em-icon">&#x1F449;</div>
          <h3>请从左侧选择文件进行预览</h3>
          <p style="color:var(--muted);font-size:13px;">点击文件名即可预览</p>
        </div>
        {% else %}
        <div class="preview-header">
          <div>
            <h3>{{ selected.original_name }}</h3>
             <div class="ph-meta">
               &#x1F4E6; {{ selected.size_h }} | &#x1F552; {{ selected.mtime }} | &#x1F464; {{ selected.uploaded_by }}
              | 状态：<span class="badge badge-status-{{ selected.status }}">{{ selected.status }}</span>
              {% if selected.question != 'general' %} | &#x1F3F7; {{ selected.question }}题{% endif %}
             </div>
             {% if selected.logical_path != selected.original_name %}<div class="ph-meta">&#x1F4C1; {{ selected.logical_path }}</div>{% endif %}
          </div>
           <div style="display:flex;gap:8px;align-items:center;">
             {% if selected_versions|length > 1 %}
             <select class="status-select" title="文件版本" onchange="window.location='/?file='+encodeURIComponent(this.value)">
               {% for version in selected_versions %}
               <option value="{{ version.stored_name }}" {% if version.stored_name == selected.stored_name %}selected{% endif %}>v{{ version.version_number }} · {{ version.uploaded_by }} · {{ version.mtime }}</option>
               {% endfor %}
             </select>
             {% endif %}
            <a href="/download?file={{ selected.stored_name|urlencode }}" class="download-btn">&#x1F4E5; 下载</a>
            <a href="/raw?file={{ selected.stored_name|urlencode }}" style="font-size:12px;">查看原始文件</a>
            {% if is_admin %}
            <form method="POST" action="/api/status" style="display:flex;gap:4px;align-items:center;" id="statusForm">
              <input type="hidden" name="file" value="{{ selected.stored_name }}">
              <select name="status" class="status-select" onchange="document.getElementById('statusForm').submit()">
                {% for s in all_statuses %}
                <option value="{{ s }}" {% if s == selected.status %}selected{% endif %}>{{ s }}</option>
                {% endfor %}
              </select>
            </form>
            {% endif %}
          </div>
        </div>
        <div class="preview-body">
          {{ preview_content|safe }}
        </div>
        {% endif %}
      </div>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
var LAST_EVENT_ID = {{ last_event_id }};
var IS_ADMIN = {{ 'true' if is_admin else 'false' }};

function filterFiles() {
  var q = document.getElementById('searchInput').value.toLowerCase();
  var statusFilter = document.getElementById('filterStatus').value;
  var questionFilter = document.getElementById('filterQuestion').value;
  var latestOnly = document.getElementById('latestOnly').checked;
  document.querySelectorAll('.file-item').forEach(function(item) {
    var name = item.getAttribute('data-name') || '';
    var status = item.getAttribute('data-status') || '';
    var question = item.getAttribute('data-question') || '';
    var isLatest = item.getAttribute('data-latest') === 'true';
    var match = (!q || name.indexOf(q) >= 0) &&
                (!statusFilter || status === statusFilter) &&
                (!questionFilter || question === questionFilter) &&
                (!latestOnly || isLatest);
    item.style.display = match ? '' : 'none';
  });
}

function showToast(msg, type) {
  var t = document.getElementById('toast');
  t.textContent = msg;
  t.className = 'toast ' + (type || 'success');
  t.style.display = 'block';
  setTimeout(function() { t.style.display = 'none'; }, 4000);
}

function deleteFile(e, stored) {
  e.stopPropagation();
  var name = decodeURIComponent(stored);
  if (confirm('确定要删除 "' + name + '" 吗？\n\n此操作不可恢复。')) {
    fetch('/delete?file=' + stored, { method: 'POST' })
      .then(function(r) { return r.json(); })
      .then(function(data) {
        if (data.ok) {
          showToast('已删除', 'success');
          setTimeout(function() { window.location = '/'; }, 500);
        } else {
          showToast('删除失败：' + (data.error || '权限不足'), 'error');
        }
      })
      .catch(function(err) { showToast('请求失败：' + err, 'error'); });
  }
}

// 轮询
setInterval(function() {
  fetch('/api/poll?after=' + LAST_EVENT_ID)
    .then(function(r) { return r.json(); })
    .then(function(data) {
      if (data.events && data.events.length > 0) {
        LAST_EVENT_ID = data.latest_event_id;
        var newFiles = data.events.filter(function(e) { return e.type === 'upload' || e.type === 'paste' || e.type === 'watch_import'; });
        var otherEvents = data.events.filter(function(e) { return e.type === 'delete' || e.type === 'status_change'; });
        if (newFiles.length > 0) {
          showToast('📢 有 ' + newFiles.length + ' 个新文件，正在刷新...', 'info');
        }
        if (otherEvents.length > 0) {
          showToast('📢 文件状态已更新，正在刷新...', 'info');
        }
        if (data.events.length > 0) {
          setTimeout(function() { window.location.reload(); }, 800);
        }
      }
    })
    .catch(function() { /* 静默处理 */ });
}, 12000);

function renderMathJax() {
  if (window.MathJax && window.MathJax.typesetPromise) {
    MathJax.typesetPromise().catch(function(err) {});
  }
}
setTimeout(renderMathJax, 300);
setTimeout(renderMathJax, 800);
setTimeout(renderMathJax, 1500);

document.getElementById('uploadForm').addEventListener('submit', function(e) {
  var files = document.getElementById('fileInput').files;
  var folders = document.getElementById('folderInput').files;
  if (!files.length && !folders.length) { e.preventDefault(); showToast('请先选择文件或目录', 'error'); return; }
  showToast('正在上传 ' + (files.length + folders.length) + ' 个文件...', 'info');
});

{% if toast_message %}
showToast("{{ toast_message|e }}", "{{ toast_type }}");
{% endif %}
</script>
</body>
</html>
"""

# ============================================================================
EDITOR_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>协作编辑 - {{ stored_name or '新建文档' }}</title>
<style>
:root { --bg: #1e1e1e; --text: #d4d4d4; --muted: #888; --accent: #4CAF50; --border: #3e3e42; }
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Microsoft YaHei', sans-serif; background: var(--bg); color: var(--text); height: 100vh; display: flex; flex-direction: column; overflow: hidden; }

.toolbar { display: flex; align-items: center; gap: 10px; padding: 6px 14px; background: #323233; border-bottom: 1px solid var(--border); min-height: 40px; flex-shrink: 0; }
.toolbar a { color: var(--text); text-decoration: none; font-size: 12px; padding: 4px 10px; border-radius: 4px; background: #3e3e42; white-space: nowrap; }
.toolbar a:hover { background: #505050; }
.toolbar .doc-name { font-size: 13px; font-weight: 600; color: #fff; flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.toolbar button { padding: 5px 12px; border: none; border-radius: 4px; cursor: pointer; font-size: 11px; font-weight: 600; white-space: nowrap; }
.btn-compile { background: #3498db; color: white; }
.btn-compile:hover { background: #2980b9; }
.btn-save { background: #7c3aed; color: white; }
.btn-save:hover { background: #6d28d9; }
.save-status { font-size: 10px; color: var(--muted); white-space: nowrap; }

.users-bar { display: flex; gap: 4px; align-items: center; flex-wrap: wrap; }
.user-dot { display: flex; align-items: center; gap: 3px; font-size: 10px; padding: 2px 7px; border-radius: 8px; background: #3e3e42; white-space: nowrap; }
.user-dot .dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }

.editor-main { --editor-pane-size: 50%; flex: 1; display: flex; overflow: hidden; }
.editor-pane { flex: 0 0 var(--editor-pane-size); display: flex; flex-direction: column; min-width: 0; }
.preview-pane { flex: 1 1 0; display: flex; flex-direction: column; background: #525659; min-width: 0; }
.pane-resizer { position: relative; z-index: 2; flex: 0 0 7px; width: 7px; cursor: col-resize; touch-action: none; background: #252526; outline: none; }
.pane-resizer::before { content: ""; position: absolute; inset: 0 3px; background: var(--border); transition: background 120ms ease, box-shadow 120ms ease; }
.pane-resizer:hover::before, .pane-resizer:focus-visible::before, .pane-resizer.dragging::before { background: #3794ff; box-shadow: 0 0 0 1px #3794ff; }
body.pane-resizing { cursor: col-resize; user-select: none; }
body.pane-resizing .pdf-container iframe { pointer-events: none; }
.pane-header { padding: 3px 10px; font-size: 11px; color: var(--muted); background: #2d2d2d; border-bottom: 1px solid var(--border); display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
.status-dot { width: 6px; height: 6px; border-radius: 50%; flex-shrink: 0; }
.status-dot.idle { background: #888; }
.status-dot.compiling { background: #f39c12; animation: pulse 1s infinite; }
.status-dot.done { background: #2ecc71; }
.status-dot.error { background: #e74c3c; }
@keyframes pulse { 0%,100%{opacity:1} 50%{opacity:0.3} }

#texEditor { flex: 1; min-height: 0; overflow: hidden; background: #1e1e1e; }
#texEditor .cm-editor { height: 100%; font-size: 14px; }
#texEditor .cm-scroller { line-height: 1.6; }
.save-status.error { color: #ff6b6b; }
.save-status.saving { color: #f6c453; }
.save-status.saved { color: #7ee787; }

.pdf-container { flex: 1; overflow: hidden; position: relative; }
.pdf-container iframe { width: 100%; height: 100%; border: none; background: white; }
.pdf-overlay { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; pointer-events: none; }
.pdf-overlay .msg { background: rgba(0,0,0,0.75); color: #fff; padding: 8px 18px; border-radius: 6px; font-size: 13px; display: none; }
.pdf-overlay .msg.show { display: block; }

.statusbar { display: flex; align-items: center; gap: 14px; padding: 2px 14px; background: #007acc; color: #fff; font-size: 10px; min-height: 22px; flex-shrink: 0; }
.statusbar.error { background: #c0392b; }
.drawer-backdrop { position: fixed; inset: 40px 0 22px; background: rgba(0,0,0,0.35); z-index: 20; display: none; }
.drawer-backdrop.open { display: block; }
.history-drawer { position: fixed; top: 40px; right: 0; bottom: 22px; width: min(380px, 100vw); background: #252526; border-left: 1px solid var(--border); z-index: 21; transform: translateX(100%); transition: transform 160ms ease; display: flex; flex-direction: column; }
.history-drawer.open { transform: translateX(0); }
.history-header { min-height: 44px; padding: 8px 12px; border-bottom: 1px solid var(--border); display: flex; align-items: center; gap: 8px; }
.history-header strong { flex: 1; font-size: 13px; }
.icon-button { width: 30px; height: 30px; padding: 0 !important; background: transparent; color: var(--text); border: 1px solid var(--border) !important; font-size: 18px !important; line-height: 28px; }
.history-list { overflow-y: auto; flex: 1; }
.history-empty { color: var(--muted); font-size: 12px; padding: 24px 14px; text-align: center; }
.revision-item { padding: 10px 12px; border-bottom: 1px solid var(--border); display: grid; grid-template-columns: 1fr auto; gap: 5px 8px; }
.revision-item:hover { background: #2d2d30; }
.revision-title { font-size: 12px; color: #fff; }
.revision-meta { font-size: 10px; color: var(--muted); grid-column: 1; }
.revision-item button { grid-column: 2; grid-row: 1 / span 2; align-self: center; padding: 5px 9px; border: 1px solid #4f565e; background: #343a40; color: #fff; cursor: pointer; font-size: 11px; }
.revision-item button:hover { background: #454d55; }
.revision-item button:disabled { opacity: 0.55; cursor: wait; }
@media (max-width: 760px) {
  .toolbar { gap: 5px; padding: 5px 8px; flex-wrap: wrap; }
  .toolbar .doc-name { flex-basis: calc(100% - 60px); }
  .users-bar { order: 5; width: 100%; overflow-x: auto; flex-wrap: nowrap; }
  .editor-main { flex-direction: column; }
  .editor-pane { flex: 0 0 var(--editor-pane-size); min-height: 0; }
  .preview-pane { flex: 1 1 0; min-height: 0; }
  .pane-resizer { flex-basis: 7px; width: auto; height: 7px; cursor: row-resize; }
  .pane-resizer::before { inset: 3px 0; }
  body.pane-resizing { cursor: row-resize; }
  .history-drawer { top: 72px; }
  .drawer-backdrop { top: 72px; }
}
</style>
</head>
<body>

<div class="toolbar">
  <a href="/">&#x2190; 返回</a>
  <span class="doc-name">&#x1F4DD; {{ stored_name or '新建文档' }}</span>
  <div class="users-bar" id="usersBar"><span style="font-size:10px;color:var(--muted);">仅你在线</span></div>
  <span class="save-status" id="saveStatus"></span>
  {% if stored_name %}
  <button onclick="toggleHistory()" title="版本历史">&#x1F552; 历史</button>
  {% endif %}
  <button class="btn-compile" onclick="forceCompile()" title="Ctrl+Enter">&#x1F504; 编译</button>
  {% if not stored_name %}
  <button class="btn-save" onclick="saveNewDoc()">&#x1F4BE; 保存</button>
  {% endif %}
</div>

<div class="editor-main">
  <div class="editor-pane">
    <div class="pane-header">&#x1F4DD; LaTeX 源码 <span style="font-size:10px;">(自动同步 · Ctrl+Enter 编译)</span></div>
    <div id="texEditor"></div>
  </div>
  <div class="pane-resizer" id="paneResizer" role="separator" tabindex="0"
       aria-label="调整源码与 PDF 预览区域大小" aria-orientation="vertical"
       aria-valuemin="20" aria-valuemax="80" aria-valuenow="50"
       title="拖动调整区域大小，双击恢复均分"></div>
  <div class="preview-pane">
    <div class="pane-header">
      PDF 预览 <span class="status-dot idle" id="compileDot"></span>
      <span id="compileLabel" style="font-size:10px;">就绪</span>
    </div>
    <div class="pdf-container">
      <iframe id="pdfFrame" src="{{ initial_pdf_url or 'about:blank' }}"></iframe>
      <div class="pdf-overlay"><div class="msg" id="pdfMsg"></div></div>
    </div>
  </div>
</div>

{% if stored_name %}
<div class="drawer-backdrop" id="historyBackdrop" onclick="closeHistory()"></div>
<aside class="history-drawer" id="historyDrawer" aria-label="版本历史">
  <div class="history-header">
    <strong>版本历史</strong>
    <button class="icon-button" onclick="loadHistory()" title="刷新">&#x21BB;</button>
    <button class="icon-button" onclick="closeHistory()" title="关闭">&times;</button>
  </div>
  <div class="history-list" id="historyList"><div class="history-empty">正在加载...</div></div>
</aside>
{% endif %}

<div class="statusbar" id="statusBar">
  <span id="sbUsers">&#x1F465; 1 人在线</span>
  <span id="sbStatus">&#x2705; 就绪</span>
  <span id="sbTime"></span>
</div>

<script src="/static/editor.bundle.js"></script>
<script>
var STORED_NAME = {{ stored_name|tojson }};
var NICKNAME = {{ nickname|tojson }};
var SID = {{ sid|tojson }};
var LAST_PDF_URL = {{ initial_pdf_url|tojson }} || "";
var INITIAL_CONTENT = {{ initial_content|tojson }};
var pdfFrame = document.getElementById("pdfFrame");
var collab;

// ---- Resizable editor / preview split ----
var editorMain = document.querySelector(".editor-main");
var paneResizer = document.getElementById("paneResizer");
var compactSplitMedia = window.matchMedia("(max-width: 760px)");
var splitRatio = 50;
var splitDragging = false;

function splitMode() { return compactSplitMedia.matches ? "mobile" : "desktop"; }
function splitStorageKey() { return "aiHub.editorSplit." + splitMode(); }

function splitLimits() {
  var rect = editorMain.getBoundingClientRect();
  var available = compactSplitMedia.matches ? rect.height : rect.width;
  var minimumPixels = compactSplitMedia.matches ? 120 : 180;
  var minimum = Math.min(40, Math.max(20, minimumPixels / Math.max(available, 1) * 100));
  return { min: minimum, max: 100 - minimum };
}

function applySplitRatio(value, persist) {
  var limits = splitLimits();
  splitRatio = Math.min(limits.max, Math.max(limits.min, Number(value) || 50));
  editorMain.style.setProperty("--editor-pane-size", splitRatio.toFixed(2) + "%");
  paneResizer.setAttribute("aria-valuemin", String(Math.round(limits.min)));
  paneResizer.setAttribute("aria-valuemax", String(Math.round(limits.max)));
  paneResizer.setAttribute("aria-valuenow", String(Math.round(splitRatio)));
  if (collab && collab.view) collab.view.requestMeasure();
  if (persist) {
    try { localStorage.setItem(splitStorageKey(), splitRatio.toFixed(2)); } catch (_) {}
  }
}

function loadSplitRatio() {
  var stored = null;
  try { stored = localStorage.getItem(splitStorageKey()); } catch (_) {}
  applySplitRatio(stored === null ? 50 : Number(stored), false);
  paneResizer.setAttribute("aria-orientation", compactSplitMedia.matches ? "horizontal" : "vertical");
}

function updateSplitFromPointer(event) {
  if (!splitDragging) return;
  var rect = editorMain.getBoundingClientRect();
  var offset = compactSplitMedia.matches ? event.clientY - rect.top : event.clientX - rect.left;
  var available = compactSplitMedia.matches ? rect.height : rect.width;
  applySplitRatio(offset / Math.max(available, 1) * 100, false);
}

function finishSplitDrag(event) {
  if (!splitDragging) return;
  splitDragging = false;
  paneResizer.classList.remove("dragging");
  document.body.classList.remove("pane-resizing");
  if (event && paneResizer.hasPointerCapture(event.pointerId)) paneResizer.releasePointerCapture(event.pointerId);
  applySplitRatio(splitRatio, true);
}

paneResizer.addEventListener("pointerdown", function(event) {
  if (event.pointerType === "mouse" && event.button !== 0) return;
  event.preventDefault();
  splitDragging = true;
  paneResizer.classList.add("dragging");
  document.body.classList.add("pane-resizing");
  paneResizer.setPointerCapture(event.pointerId);
  updateSplitFromPointer(event);
});
paneResizer.addEventListener("pointermove", updateSplitFromPointer);
paneResizer.addEventListener("pointerup", finishSplitDrag);
paneResizer.addEventListener("pointercancel", finishSplitDrag);
paneResizer.addEventListener("dblclick", function() { applySplitRatio(50, true); });
paneResizer.addEventListener("keydown", function(event) {
  var delta = 0;
  if (compactSplitMedia.matches) {
    if (event.key === "ArrowUp") delta = -2;
    if (event.key === "ArrowDown") delta = 2;
  } else {
    if (event.key === "ArrowLeft") delta = -2;
    if (event.key === "ArrowRight") delta = 2;
  }
  if (event.key === "Home") { event.preventDefault(); applySplitRatio(splitLimits().min, true); return; }
  if (event.key === "End") { event.preventDefault(); applySplitRatio(splitLimits().max, true); return; }
  if (delta) { event.preventDefault(); applySplitRatio(splitRatio + delta, true); }
});
compactSplitMedia.addEventListener("change", loadSplitRatio);
window.addEventListener("resize", function() { applySplitRatio(splitRatio, false); });
loadSplitRatio();

async function forceCompile() {
  if (!STORED_NAME) { showSaveStatus("请先保存文档", "error"); return; }
  setCompileStatus("compiling", "编译中...");
  showPdfOverlay("编译中...", false);
  try { await collab.compile(); }
  catch (error) {
    setCompileStatus("error", "编译请求失败");
    showPdfOverlay("编译请求失败: " + error.message, true);
  }
}

// ---- UI ----
function updatePdf(url) {
  if (url !== LAST_PDF_URL) { LAST_PDF_URL = url; pdfFrame.src = url; }
  hidePdfOverlay();
}

function setCompileStatus(status, label) {
  document.getElementById("compileDot").className = "status-dot " + status;
  document.getElementById("compileLabel").textContent = label;
  document.getElementById("sbStatus").textContent = status === "compiling" ? "编译中..." : status === "error" ? "编译失败" : "就绪";
}

function showPdfOverlay(msg, isError) {
  var el = document.getElementById("pdfMsg");
  el.textContent = msg;
  el.className = "msg show";
  el.style.color = isError ? "#e74c3c" : "#fff";
}

function hidePdfOverlay() { document.getElementById("pdfMsg").className = "msg"; }

function showSaveStatus(msg, state) {
  var el = document.getElementById("saveStatus");
  el.textContent = msg;
  el.className = "save-status " + (state || "");
}

function updateUsers(users) {
  var count = users.length || 1;
  var bar = document.getElementById("usersBar");
  bar.replaceChildren();
  users.forEach(function(u) {
    var item = document.createElement("span"); item.className = "user-dot";
    var dot = document.createElement("span"); dot.className = "dot"; dot.style.background = u.color;
    item.append(dot, document.createTextNode(u.nickname)); bar.appendChild(item);
  });
  document.getElementById("sbUsers").textContent = count + " 人在线";
}

function formatBytes(size) {
  if (size < 1024) return size + " B";
  return (size / 1024).toFixed(1) + " KB";
}

function closeHistory() {
  var drawer = document.getElementById("historyDrawer");
  if (!drawer) return;
  drawer.classList.remove("open");
  document.getElementById("historyBackdrop").classList.remove("open");
}

async function toggleHistory() {
  var drawer = document.getElementById("historyDrawer");
  if (!drawer) return;
  var opening = !drawer.classList.contains("open");
  drawer.classList.toggle("open", opening);
  document.getElementById("historyBackdrop").classList.toggle("open", opening);
  if (opening) await loadHistory();
}

async function loadHistory() {
  var list = document.getElementById("historyList");
  if (!list || !STORED_NAME) return;
  list.replaceChildren();
  var loading = document.createElement("div"); loading.className = "history-empty"; loading.textContent = "正在加载..."; list.appendChild(loading);
  try {
    var response = await fetch("/api/editor/history?file=" + encodeURIComponent(STORED_NAME));
    var data = await response.json();
    if (!response.ok || !data.ok) throw new Error(data.error || "读取失败");
    list.replaceChildren();
    if (!data.revisions.length) {
      var empty = document.createElement("div"); empty.className = "history-empty"; empty.textContent = "暂无历史版本"; list.appendChild(empty); return;
    }
    data.revisions.forEach(function(revision) {
      var item = document.createElement("div"); item.className = "revision-item";
      var title = document.createElement("div"); title.className = "revision-title"; title.textContent = revision.reason || "自动快照";
      var meta = document.createElement("div"); meta.className = "revision-meta";
      var date = new Date(revision.created_at); meta.textContent = (isNaN(date) ? revision.created_at : date.toLocaleString()) + " · " + (revision.user || "未知") + " · " + formatBytes(revision.size || 0);
      var button = document.createElement("button"); button.textContent = "恢复";
      button.addEventListener("click", function() { restoreRevision(revision, button); });
      item.append(title, meta, button); list.appendChild(item);
    });
  } catch (error) {
    list.replaceChildren(); var failed = document.createElement("div"); failed.className = "history-empty"; failed.textContent = "历史读取失败：" + error.message; list.appendChild(failed);
  }
}

async function restoreRevision(revision, button) {
  if (!confirm("恢复到 " + new Date(revision.created_at).toLocaleString() + " 的版本？当前内容会先保留为历史版本。")) return;
  button.disabled = true; button.textContent = "恢复中";
  try {
    await collab.flush();
    var response = await fetch("/api/editor/restore", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ file: STORED_NAME, revision_id: revision.id }) });
    var data = await response.json();
    if (!response.ok || !data.ok) throw new Error(data.error || "恢复失败");
    showSaveStatus("历史版本已恢复", "saved"); closeHistory();
  } catch (error) {
    showSaveStatus("恢复失败：" + error.message, "error"); button.disabled = false; button.textContent = "恢复";
  }
}

window.saveNewDoc = async function() {
  var content = collab.getText();
  var filename = prompt("文件名:", "new_document.tex") || "new_document.tex";
  var resp = await fetch("/api/tex-save", { method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content: content, filename: filename, question: "general" }),
  });
  var data = await resp.json();
  if (data.ok) window.location.href = "/editor?file=" + encodeURIComponent(data.stored_name);
};

collab = window.CollabEditor.create({
  parent: document.getElementById("texEditor"),
  storedName: STORED_NAME,
  nickname: NICKNAME,
  sid: SID,
  initialContent: INITIAL_CONTENT,
  streamUrl: "/api/editor/stream",
  updateUrl: "/api/editor/update",
  leaveUrl: "/api/editor/leave",
  onSaveState: function(state, message) { showSaveStatus(message, state); },
  onUsers: updateUsers,
  onPdf: function(url) { updatePdf(url); setCompileStatus("done", "编译完成"); },
  onCompile: forceCompile,
  onHistoryChanged: function() {
    var drawer = document.getElementById("historyDrawer");
    if (drawer && drawer.classList.contains("open")) loadHistory();
  },
  onCompileState: function(data) {
    if (data.status === "compiling" || data.status === "queued") {
      setCompileStatus("compiling", data.status === "queued" ? "等待编译" : "编译中...");
      showPdfOverlay(data.status === "queued" ? "等待编译..." : "编译中...", false);
    } else if (data.status === "done") {
      setCompileStatus("done", "编译完成"); hidePdfOverlay();
    } else if (data.status === "error") {
      setCompileStatus("error", "编译失败"); showPdfOverlay("编译失败: " + (data.error || "未知错误"), true);
    }
  }
});

window.addEventListener("beforeunload", function() { collab.destroy(); });

document.getElementById("sbTime").textContent = new Date().toLocaleTimeString();
setInterval(function() { document.getElementById("sbTime").textContent = new Date().toLocaleTimeString(); }, 30000);
collab.view.focus();
</script>
</body>
</html>
"""

# Keep existing render functions (same as before)
# ============================================================================

def get_icon(ext):
    icons = {
        ".md": "📝", ".tex": "📐", ".txt": "📄", ".py": "🐍",
        ".json": "📋", ".csv": "📊", ".xlsx": "📈", ".xls": "📈",
        ".png": "🖼️", ".jpg": "🖼️", ".jpeg": "🖼️", ".gif": "🎞️",
        ".svg": "🎨", ".pdf": "📕", ".log": "📜", ".ipynb": "📓",
        ".r": "📊", ".m": "🔢", ".cpp": "⚙️", ".c": "⚙️",
        ".java": "☕", ".js": "📜", ".html": "🌐", ".css": "🎨",
        ".sql": "🗄️",
    }
    return icons.get(ext, "📎")


def html_escape(text):
    return (text.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace('"', "&quot;")
                .replace("'", "&#x27;"))


def process_inline(text):
    links = []

    def save_link(match):
        label = match.group(1)
        url = match.group(2).strip()
        has_unsafe_scheme = re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url) and not re.match(
            r"^(?:https?://|mailto:)", url, flags=re.IGNORECASE
        )
        if has_unsafe_scheme or url.startswith("//"):
            rendered = html_escape(match.group(0))
        else:
            rendered = f'<a href="{html_escape(url)}">{html_escape(label)}</a>'
        links.append(rendered)
        return f"{{{{SAFELINK{len(links) - 1}}}}}"

    text = re.sub(r"\[(.+?)\]\((\S+)\)", save_link, text)
    text = html_escape(text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"\*(.+?)\*", r"<em>\1</em>", text)
    text = re.sub(r"`(.+?)`", r"<code>\1</code>", text)
    for index, rendered in enumerate(links):
        text = text.replace(f"{{{{SAFELINK{index}}}}}", rendered)
    return text


def render_table(rows):
    if len(rows) < 2:
        return ""
    header_cells = [c.strip() for c in rows[0].strip("|").split("|")]
    data_rows = rows[2:] if len(rows) > 2 else []
    html = ["<table>", "<thead><tr>"]
    for cell in header_cells:
        html.append(f"<th>{process_inline(cell)}</th>")
    html.append("</tr></thead><tbody>")
    for row in data_rows:
        html.append("<tr>")
        cells = [c.strip() for c in row.strip("|").split("|")]
        for cell in cells:
            html.append(f"<td>{process_inline(cell)}</td>")
        html.append("</tr>")
    html.append("</tbody></table>")
    return "\n".join(html)


def render_markdown(text):
    math_placeholders = []
    def save_display_math(m):
        math_placeholders.append(m.group(0))
        return f"{{{{MATHBLOCK{len(math_placeholders)-1}}}}}"
    # 先保护 $$ 公式块
    text = re.sub(r'\$\$(.+?)\$\$', save_display_math, text, flags=re.DOTALL)
    def save_inline_math(m):
        math_placeholders.append(m.group(0))
        return f"{{{{MATHBLOCK{len(math_placeholders)-1}}}}}"
    # 再保护 $ 行内公式（要求 $ 前后不能是数字，避免误匹配）
    text = re.sub(r'(?<!\d)\$(.+?)\$(?!\d)', save_inline_math, text)

    lines = text.split("\n")
    html = []
    in_code_block = False
    code_lines = []
    table_rows = []

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            if in_code_block:
                html.append(f"<pre><code>{html_escape(chr(10).join(code_lines))}</code></pre>")
                code_lines = []
                in_code_block = False
            else:
                in_code_block = True
            i += 1
            continue
        if in_code_block:
            code_lines.append(line)
            i += 1
            continue
        if "|" in line and line.strip().startswith("|"):
            table_rows.append(line)
            i += 1
            continue
        elif table_rows:
            html.append(render_table(table_rows))
            table_rows = []
        if line.startswith("###### "): html.append(f"<h6>{process_inline(line[7:])}</h6>")
        elif line.startswith("##### "): html.append(f"<h5>{process_inline(line[6:])}</h5>")
        elif line.startswith("#### "): html.append(f"<h4>{process_inline(line[5:])}</h4>")
        elif line.startswith("### "): html.append(f"<h3>{process_inline(line[4:])}</h3>")
        elif line.startswith("## "): html.append(f"<h2>{process_inline(line[3:])}</h2>")
        elif line.startswith("# "): html.append(f"<h1>{process_inline(line[2:])}</h1>")
        elif line.startswith("> "): html.append(f"<blockquote><p>{process_inline(line[2:])}</p></blockquote>")
        elif line.strip().startswith("- ") or line.strip().startswith("* "):
            html.append(f"<li>{process_inline(line.strip()[2:])}</li>")
        elif re.match(r"^\d+\.\s", line.strip()):
            content = re.sub(r"^\d+\.\s", "", line.strip())
            html.append(f"<li>{process_inline(content)}</li>")
        elif line.strip() in {"---", "***", "___"}: html.append("<hr>")
        elif not line.strip(): html.append("<br>")
        else: html.append(f"<p>{process_inline(line)}</p>")
        i += 1
    if table_rows:
        html.append(render_table(table_rows))

    result = f"<div class='markdown mathjax-process'>{''.join(html)}</div>"
    for idx, placeholder_content in enumerate(math_placeholders):
        inner = placeholder_content.strip("$")
        result = result.replace(
            f"{{{{MATHBLOCK{idx}}}}}",
            f'<span class="formula-block" style="display:inline-block;margin:4px 0;padding:6px 10px;background:#fafafa;border-left:3px solid #7c3aed;border-radius:0 4px 4px 0;">$${html_escape(inner)}$$</span>'
        )
    return result


def render_latex_preview(content):
    truncated = False
    if len(content) > 10000:
        content = content[:10000]
        truncated = True
    parts = ['<div class="latex-preview mathjax-process">']
    doc_match = re.search(r'\\begin\{document\}(.+?)\\end\{document\}', content, re.DOTALL)
    body = doc_match.group(1) if doc_match else content
    has_content = False
    segments = re.split(r'(\$\$.+?\$\$|\$.+?\$)', body, flags=re.DOTALL)
    for seg in segments:
        if not seg.strip():
            continue
        if seg.startswith("$$") and seg.endswith("$$"):
            parts.append(f'<div class="formula-block"><div class="formula-label">📐 公式</div>$${html_escape(seg[2:-2].strip())}$$</div>')
            has_content = True
        elif seg.startswith("$") and seg.endswith("$"):
            parts.append(f'<div class="formula-block"><div class="formula-label">📐 行内公式</div>$${html_escape(seg[1:-1].strip())}$$</div>')
            has_content = True
        else:
            text = html_escape(seg.strip())
            text = re.sub(r'\\section\*?\{([^}]*)\}', r'<h4 style="margin-top:16px;color:#333;">\1</h4>', text)
            text = re.sub(r'\\textbf\{([^}]*)\}', r'<strong>\1</strong>', text)
            text = re.sub(r'\\textit\{([^}]*)\}', r'<em>\1</em>', text)
            text = re.sub(r'\\begin\{itemize\}', r'<ul>', text)
            text = re.sub(r'\\end\{itemize\}', r'</ul>', text)
            text = re.sub(r'\\begin\{enumerate\}', r'<ol>', text)
            text = re.sub(r'\\end\{enumerate\}', r'</ol>', text)
            text = re.sub(r'\\item\s', r'<li>', text)
            text = re.sub(r'\\\\', r'<br>', text)
            text = re.sub(r'\\[a-zA-Z]+\{([^}]*)\}', r'\1', text)
            text = re.sub(r'\\[a-zA-Z]+', '', text)
            text = text.strip()
            if text and not text.isspace():
                parts.append(f'<div style="line-height:1.7;margin:4px 0;">{text}</div>')
                has_content = True
    if not has_content:
        parts.append('<p style="color:var(--muted);">未检测到公式内容，以下是源代码：</p>')
    parts.append('</div>')
    parts.append('<details class="latex-source"><summary>📐 查看 LaTeX 源代码</summary>')
    parts.append(f'<pre><code>{html_escape(content)}</code></pre>')
    parts.append('</details>')
    if truncated:
        parts.append('<p style="color:var(--muted);font-size:12px;margin-top:8px;">⚠️ 仅显示前 10000 字符</p>')
    return "\n".join(parts)


def get_latex_error(tex_path):
    """提取 LaTeX 编译失败的具体错误信息"""
    tex_file = Path(tex_path)
    is_snippet = True
    try:
        content = tex_file.read_text(encoding="utf-8", errors="replace")
        is_snippet = ('\\documentclass' not in content and '\\begin{document}' not in content)
    except Exception:
        pass
    cache_key = _latex_cache_key(tex_file, is_snippet)
    log_file = LATEX_CACHE_DIR / f"{cache_key}.log"
    if not log_file.exists():
        return None

    log_text = log_file.read_text(encoding="utf-8", errors="replace")
    missing = list(dict.fromkeys(re.findall(r"File `([^']+)' not found", log_text)))
    if missing:
        files = "、".join(missing[:5])
        subject = "该文件" if len(missing) == 1 else "这些文件"
        return f"缺少引用文件：{files}。请将{subject}上传到共享平台或移除对应引用。"

    lines = log_text.splitlines()
    errors = []
    for index, line in enumerate(lines):
        line = line.strip()
        if line.startswith('! '):
            err = line[2:].strip()
            if 'Emergency stop' in err:
                continue
            if err == "Undefined control sequence.":
                for context_line in lines[index + 1:index + 5]:
                    match = re.match(r"\s*l\.(\d+)\s*(.*)", context_line)
                    if match:
                        command = match.group(2).strip()[:120]
                        err = f"未定义控制命令（第 {match.group(1)} 行：{command}）"
                        break
            errors.append(err)
    if not errors:
        for line in lines:
            if 'Error:' in line:
                errors.append(line.strip())
    if errors:
        return '；'.join(list(dict.fromkeys(errors))[:3])

    for line in lines:
        if line.startswith("LaTeX 编译"):
            return line.strip()
    return "未知编译错误，请查看完整日志"


def render_preview(filepath):
    ext = Path(filepath).suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        return f'<img src="/raw?file={Path(filepath).name}" class="preview-img" alt="预览图片">'
    if ext == ".pdf":
        return f'<iframe src="/raw?file={Path(filepath).name}" class="pdf-frame"></iframe>'
    if ext not in SUPPORTED:
        label = html_escape(ext.lstrip(".").upper() or "此格式")
        return (f'<div class="empty" style="padding:48px 20px;">'
                f'<div style="font-size:42px;">&#x1F4CE;</div>'
                f'<h3>{label} 文件暂不支持在线预览</h3>'
                f'<p style="font-size:13px;color:var(--muted);">可使用上方下载按钮获取原文件</p></div>')
    if ext in {".xlsx", ".xls"}:
        try:
            import pandas as pd
            xl = pd.ExcelFile(filepath)
            html_parts = []
            for sheet in xl.sheet_names:
                df = pd.read_excel(filepath, sheet_name=sheet)
                html_parts.append(f"<h4 style='margin:8px 0;'>工作表：{html_escape(str(sheet))}</h4>")
                html_parts.append(f"<div class='table-wrap'>{df.head(200).to_html(classes='data-table', index=False, escape=True)}</div>")
                if len(df) > 200:
                    html_parts.append(f"<p style='color:var(--muted);font-size:12px;'>仅显示前 200 行，共 {len(df)} 行</p>")
            return "\n".join(html_parts)
        except Exception as e:
            return f"<p style='color:red;'>解析 Excel 出错：{html_escape(str(e))}</p>"
    if ext == ".csv":
        try:
            import pandas as pd
            df = pd.read_csv(filepath)
            rows = min(len(df), 200)
            html = f"<div class='table-wrap'>{df.head(200).to_html(classes='data-table', index=False, escape=True)}</div>"
            if len(df) > 200:
                html += f"<p style='color:var(--muted);font-size:12px;margin-top:8px;'>仅显示前 {rows} 行，共 {len(df)} 行 × {len(df.columns)} 列</p>"
            else:
                html += f"<p style='color:var(--muted);font-size:12px;margin-top:8px;'>共 {len(df)} 行 × {len(df.columns)} 列</p>"
            return html
        except Exception as e:
            return f"<p style='color:red;'>解析 CSV 出错：{html_escape(str(e))}</p>"

    content = read_text_file(filepath)
    if content is None:
        return "<p style='color:red;'>无法读取此文件（可能是二进制文件或编码不兼容）</p>"

    if ext == ".md":
        return render_markdown(content)
    if ext == ".tex":
        result = compile_latex(filepath)
        if result:
            pdf_path, cache_key = result
            pdf_url = f"/latex-pdf?key={cache_key}"
            return (f'<div style="background:#525659;padding:16px;border-radius:8px;">'
                    f'<iframe src="{pdf_url}" class="pdf-frame" style="height:85vh;background:white;border-radius:4px;"></iframe>'
                    f'</div>')
        else:
            content2 = read_text_file(filepath)
            if content2:
                # 提取编译错误详情
                error_detail = get_latex_error(filepath)
                error_html = ""
                if error_detail:
                    error_html = (
                        f'<div style="background:#fff3cd;padding:12px;border-radius:6px;margin-bottom:12px;border:1px solid #ffc107;">'
                        f'<strong>⚠️ LaTeX 编译失败</strong><br>'
                        f'<span style="font-size:13px;">{html_escape(error_detail)}</span><br>'
                        f'<a href="/latex-log?file={Path(filepath).name}" style="font-size:12px;">查看完整编译日志</a>'
                        f'</div>'
                    )
                return error_html + render_latex_preview(content2)
            return "<p style='color:red;'>无法读取文件</p>"
    if ext == ".json":
        try:
            data = json.loads(content)
            formatted = json.dumps(data, indent=2, ensure_ascii=False)
            return f"<pre><code>{html_escape(formatted)}</code></pre>"
        except json.JSONDecodeError:
            return f"<pre><code>{html_escape(content)}</code></pre>"
    if ext == ".ipynb":
        try:
            nb = json.loads(content)
            cells = nb.get("cells", [])
            parts = [f"<p><strong>📓 Jupyter Notebook</strong> — 共 {len(cells)} 个单元格</p>"]
            for i, cell in enumerate(cells[:20]):
                ct = cell.get("cell_type", "code")
                src = "".join(cell.get("source", []))
                label = f"单元格 {i+1}（{'Markdown' if ct == 'markdown' else '代码'}）"
                parts.append(f"<details {'open' if i < 2 else ''}><summary>{label}</summary>")
                if ct == "markdown":
                    parts.append(f"<div class='markdown'>{render_markdown(src)}</div>")
                else:
                    parts.append(f"<pre><code>{html_escape(src[:3000])}</code></pre>")
                parts.append("</details>")
            if len(cells) > 20:
                parts.append(f"<p style='color:var(--muted);font-size:12px;'>... 还有 {len(cells) - 20} 个单元格未显示</p>")
            return "\n".join(parts)
        except json.JSONDecodeError:
            return f"<pre><code>{html_escape(content)}</code></pre>"
    lang = CODE_LANG.get(ext)
    if lang:
        return f"<pre><code>{html_escape(content)}</code></pre>"
    return f"<pre><code>{html_escape(content)}</code></pre>"


# ============================================================================
# Routes
# ============================================================================

@app.route("/")
def index():
    role = get_auth(request)
    if not role:
        return render_template_string(LOGIN_TEMPLATE, error_msg="")

    is_admin = (role == "admin")
    nickname = get_nickname(request)

    files = scan_files()
    for f in files:
        f["_icon"] = get_icon(f["ext"])

    stats = {
        "files": len(files),
        "types": len(set(f["type"] for f in files)),
        "size": size_str(sum(f["size"] for f in files)),
    }

    selected = None
    selected_versions = []
    preview_content = ""
    selected_stored = request.args.get("file", "")
    if selected_stored:
        try:
            sp = safe_resolve(selected_stored)
            if sp.exists() and sp.is_file():
                selected = next((dict(item) for item in files if item["stored_name"] == selected_stored), None)
                if selected is None:
                    meta = state.get_file_meta(selected_stored)
                    selected = {
                        "stored_name": selected_stored, "original_name": meta.get("original_name", sp.name),
                        "logical_path": _logical_path_for(selected_stored, meta), "name": meta.get("original_name", sp.name),
                        "size_h": size_str(sp.stat().st_size), "mtime": datetime.fromtimestamp(sp.stat().st_mtime).strftime("%m-%d %H:%M"),
                        "uploaded_by": meta.get("uploaded_by", "legacy"), "status": meta.get("status", "pending"),
                        "question": meta.get("question", "general"), "version_number": 1, "version_count": 1,
                    }
                selected_versions = sorted(
                    [dict(item) for item in files if item["logical_path"].lower() == selected["logical_path"].lower()],
                    key=lambda item: item["version_number"], reverse=True,
                )
                preview_content = render_preview(str(sp))
        except ValueError:
            pass

    recent = sorted(state.activity_events, key=lambda e: e["event_id"], reverse=True)[:10]

    # 当前最大的 event_id
    last_event_id = state.activity_next_id - 1

    resp = make_response(render_template_string(
        MAIN_TEMPLATE,
        is_admin=is_admin,
        nickname=nickname,
        watch_dirs=state.watch_dirs,
        files=files,
        stats=stats,
        selected=selected,
        selected_versions=selected_versions,
        preview_content=preview_content,
        recent_activities=[{"detail": e["detail"]} for e in recent],
        last_event_id=last_event_id,
        all_statuses=FILE_STATUSES,
        max_upload_mb=MAX_UPLOAD_MB,
        toast_message=request.args.get("toast", ""),
        toast_type=request.args.get("toast_type", "success"),
    ))
    # 如果昵称未设置或新生成，设置 cookie
    if not request.cookies.get("nickname"):
        resp.set_cookie("nickname", nickname, max_age=365*24*3600)
    return resp


@app.route("/login", methods=["POST"])
def login():
    password = request.form.get("password", "").strip()
    if not password:
        return render_template_string(LOGIN_TEMPLATE, error_msg="请输入密码")

    if password == ADMIN_PASSWORD:
        role = "admin"
    elif password == TEAM_PASSWORD:
        role = "member"
    else:
        return render_template_string(LOGIN_TEMPLATE, error_msg="密码错误，请重试")

    token = make_auth_token(role)
    resp = make_response(redirect("/"))
    resp.set_cookie("auth_token", token, max_age=24*3600, httponly=True)
    return resp


@app.route("/logout")
def logout():
    resp = make_response(redirect("/"))
    resp.delete_cookie("auth_token")
    return resp


@app.route("/upload", methods=["POST"])
def upload():
    role = get_auth(request)
    if not role:
        return redirect("/?toast=请先登录&toast_type=error")

    uploads = [item for item in request.files.getlist("file") if item and item.filename]
    if not uploads:
        return redirect("/?toast=未选择文件&toast_type=error")

    nickname = get_nickname(request)
    question = normalize_question(request.form.get("question", "general"))

    try:
        prepared = []
        total_size = 0
        for item in uploads:
            content = item.read(MAX_UPLOAD_MB * 1024 * 1024 + 1)
            if len(content) > MAX_UPLOAD_MB * 1024 * 1024:
                raise ValueError(f"文件 {Path(item.filename).name} 超过 {MAX_UPLOAD_MB}MB 限制")
            total_size += len(content)
            if total_size > MAX_UPLOAD_MB * 3 * 1024 * 1024:
                raise ValueError(f"单次上传总量不能超过 {MAX_UPLOAD_MB * 3}MB")
            prepared.append((item.filename, content))

        saved = []
        for logical_name, content in prepared:
            meta = store_shared_content(logical_name, content, nickname, question, "upload")
            saved.append(meta)
            state.add_event("upload", nickname, meta["stored_name"],
                            f"{nickname} 上传了 {meta['logical_path']} ({size_str(meta['size'])})")

        first = saved[0]
        message = f"上传成功：{first['original_name']}" if len(saved) == 1 else f"已上传 {len(saved)} 个文件"
        resp = make_response(redirect(f"/?file={first['stored_name']}&toast={message}"))
        if not request.cookies.get("nickname"):
            resp.set_cookie("nickname", nickname, max_age=365*24*3600)
        return resp
    except Exception as e:
        return redirect(f"/?toast=上传失败：{str(e)}&toast_type=error")


@app.route("/paste", methods=["POST"])
def paste():
    role = get_auth(request)
    if not role:
        return redirect("/?toast=请先登录&toast_type=error")

    text = request.form.get("text", "")
    filename = request.form.get("filename", "").strip()
    nickname = get_nickname(request)
    question = normalize_question(request.form.get("question", "general"))

    if not text.strip():
        return redirect("/?toast=文本内容为空&toast_type=error")
    try:
        if not filename:
            filename = f"pasted_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
        if not Path(filename).suffix:
            filename += ".md"

        meta = store_shared_content(filename, text.encode("utf-8"), nickname, question, "paste")
        stored_name = meta["stored_name"]
        state.add_event("paste", nickname, stored_name,
                        f"{nickname} 粘贴了 {meta['logical_path']} ({size_str(meta['size'])})")

        resp = make_response(redirect(f"/?file={stored_name}&toast=保存成功：{filename}"))
        if not request.cookies.get("nickname"):
            resp.set_cookie("nickname", nickname, max_age=365*24*3600)
        return resp
    except Exception as e:
        return redirect(f"/?toast=保存失败：{str(e)}&toast_type=error")


@app.route("/delete", methods=["POST"])
def delete_file():
    role = get_auth(request)
    if not role:
        return jsonify({"ok": False, "error": "未登录"}), 401
    if role != "admin":
        return jsonify({"ok": False, "error": "仅管理员可删除文件"}), 403

    stored_name = request.args.get("file", "")
    if not stored_name:
        return jsonify({"ok": False, "error": "缺少文件路径"})
    try:
        fp = safe_resolve(stored_name)
        if not fp.exists():
            return jsonify({"ok": False, "error": "文件不存在"})
        # Windows 文件锁重试：先等一小段时间让其他进程释放句柄
        import time as time_mod2
        for attempt in range(5):
            try:
                fp.unlink()
                break
            except PermissionError:
                if attempt < 4:
                    time_mod2.sleep(0.5)
                else:
                    raise
        state.del_file_meta(stored_name)
        with EDITOR_LOCK:
            room = editor_sessions.pop(stored_name, None)
            if room and room.get("compile_timer"):
                room["compile_timer"].cancel()
        collab_state = _collab_state_path(stored_name)
        if collab_state.exists():
            collab_state.unlink()
        shutil.rmtree(_revision_dir_for(stored_name), ignore_errors=True)
        state.add_event("delete", "Host", stored_name, f"Host 删除了 {stored_name}")
        return jsonify({"ok": True})
    except ValueError:
        return jsonify({"ok": False, "error": "路径不合法"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/download")
def download():
    role = get_auth(request)
    if not role:
        return "请先登录", 401

    stored_name = request.args.get("file", "")
    if not stored_name:
        return "缺少文件名", 400
    try:
        fp = safe_resolve(stored_name)
        if not fp.exists():
            return "文件未找到", 404
        return send_file(str(fp), as_attachment=True, download_name=stored_name)
    except ValueError:
        return "路径不合法", 403


@app.route("/raw")
def raw():
    role = get_auth(request)
    if not role:
        return "请先登录", 401

    stored_name = request.args.get("file", "")
    if not stored_name:
        return "缺少文件名", 400
    try:
        fp = safe_resolve(stored_name)
        if not fp.exists():
            return "文件未找到", 404
        return send_file(str(fp))
    except ValueError:
        return "路径不合法", 403


@app.route("/latex-pdf")
def latex_pdf():
    role = get_auth(request)
    if not role:
        return "请先登录", 401

    key = request.args.get("key", "")
    if not key:
        return "缺少 key", 400
    if not re.match(r'^[a-f0-9]{32}$', key):
        return "无效的 key", 400
    pdf_file = LATEX_CACHE_DIR / f"{key}.pdf"
    if not pdf_file.exists():
        return "PDF 未找到", 404
    return send_file(str(pdf_file))


@app.route("/latex-log")
def latex_log():
    role = get_auth(request)
    if not role:
        return "请先登录", 401

    stored_name = request.args.get("file", "")
    if not stored_name:
        return "缺少文件名", 400
    try:
        fp = safe_resolve(stored_name)
        if not fp.exists():
            return "文件不存在", 404
        content = fp.read_text(encoding="utf-8", errors="replace")
        is_snippet = "\\documentclass" not in content and "\\begin{document}" not in content
        cache_key = _latex_cache_key(fp, is_snippet)
        log_file = LATEX_CACHE_DIR / f"{cache_key}.log"
        if not log_file.exists():
            return "无编译日志", 404
        return f"<pre>{html_escape(log_file.read_text(encoding='utf-8', errors='replace'))}</pre>"
    except ValueError:
        return "路径不合法", 403


# ---- API Routes ----

@app.route("/api/nickname", methods=["POST"])
def api_nickname():
    role = get_auth(request)
    if not role:
        return redirect("/")

    nickname = request.form.get("nickname", "").strip()
    if not nickname or len(nickname) > 20:
        return redirect("/?toast=昵称无效（1-20字符）&toast_type=error")
    # 只允许中英文数字下划线
    if not re.match(r'^[\w一-鿿]+$', nickname):
        return redirect("/?toast=昵称只能包含中英文、数字、下划线&toast_type=error")

    resp = make_response(redirect("/?toast=昵称已更新&toast_type=success"))
    resp.set_cookie("nickname", nickname, max_age=365*24*3600)
    return resp


@app.route("/api/whoami")
def api_whoami():
    role = get_auth(request)
    if not role:
        return jsonify({"error": "未登录"}), 401
    return jsonify({
        "nickname": get_nickname(request),
        "role": role,
        "is_admin": (role == "admin"),
    })


@app.route("/api/files")
def api_files():
    role = get_auth(request)
    if not role:
        return jsonify({"error": "未登录"}), 401
    files = scan_files()
    for f in files:
        f.pop("_icon", None)
    return jsonify({"files": files})


@app.route("/api/poll")
def api_poll():
    role = get_auth(request)
    if not role:
        return jsonify({"error": "未登录"}), 401
    try:
        after = int(request.args.get("after", "0"))
    except ValueError:
        after = 0

    events = state.get_events_after(after)
    return jsonify({
        "events": events,
        "latest_event_id": state.activity_next_id - 1,
        "server_time": datetime.now().isoformat(),
    })


@app.route("/api/status", methods=["POST"])
def api_status():
    role = get_auth(request)
    if not role:
        return redirect("/?toast=请先登录&toast_type=error")
    if role != "admin":
        return redirect("/?toast=仅管理员可修改文件状态&toast_type=error")

    stored_name = request.form.get("file", "")
    new_status = request.form.get("status", "")
    if new_status not in FILE_STATUSES:
        return redirect("/?toast=无效的状态值&toast_type=error")

    try:
        fp = safe_resolve(stored_name)
        if not fp.exists():
            return redirect("/?toast=文件不存在&toast_type=error")
    except ValueError:
        return redirect("/?toast=路径不合法&toast_type=error")

    meta = state.get_file_meta(stored_name)
    old_status = meta.get("status", "pending")
    meta["status"] = new_status
    state.set_file_meta(stored_name, meta)
    state.add_event("status_change", "Host", stored_name,
                    f"Host 将 {meta.get('original_name', stored_name)} 状态从 {old_status} 改为 {new_status}")
    return redirect(f"/?file={stored_name}&toast=状态已更新：{old_status} → {new_status}")


@app.route("/api/watch-list")
def api_watch_list():
    role = get_auth(request)
    if not role or role != "admin":
        return jsonify({"error": "需要管理员权限"}), 403
    return jsonify({"watch_dirs": state.watch_dirs})


@app.route("/api/watch-add", methods=["POST"])
def api_watch_add():
    role = get_auth(request)
    if not role or role != "admin":
        return redirect("/?toast=仅管理员可管理监控目录&toast_type=error")

    path_str = request.form.get("path", "").strip()
    if not path_str:
        return redirect("/?toast=请输入目录路径&toast_type=error")
    try:
        p = Path(path_str).resolve()
        if not p.exists():
            return redirect("/?toast=目录不存在&toast_type=error")
        if not p.is_dir():
            return redirect("/?toast=路径不是目录&toast_type=error")
        # 安全检查：禁止 shared_files 及其子目录
        shared_root = str(SHARED_DIR.resolve())
        if str(p) == shared_root or str(p).startswith(shared_root + os.sep):
            return redirect("/?toast=不允许监控 shared_files 自身或其子目录&toast_type=error")
        if str(p) in state.watch_dirs:
            return redirect("/?toast=该目录已在监控列表中&toast_type=error")
        state.watch_dirs.append(str(p))
        state.save_watch_config()
        return redirect(f"/?toast=已添加监控目录：{p}")
    except Exception as e:
        return redirect(f"/?toast=添加失败：{str(e)}&toast_type=error")


@app.route("/api/watch-remove", methods=["POST"])
def api_watch_remove():
    role = get_auth(request)
    if not role or role != "admin":
        return redirect("/?toast=仅管理员可管理监控目录&toast_type=error")

    path_str = request.form.get("path", "").strip()
    if path_str in state.watch_dirs:
        state.watch_dirs.remove(path_str)
        state.save_watch_config()
        return redirect("/?toast=已移除监控目录")
    return redirect("/?toast=目录不在监控列表中&toast_type=error")


@app.route("/api/watch-scan", methods=["POST"])
def api_watch_scan():
    role = get_auth(request)
    if not role or role != "admin":
        return redirect("/?toast=仅管理员可执行导入&toast_type=error")

    imported = import_from_watch_dirs()
    if imported:
        return redirect(f"/?toast=导入了 {len(imported)} 个新文件")
    return redirect("/?toast=未发现新文件&toast_type=info")


# ---- Legacy compatibility ----

@app.route("/set-dir", methods=["POST"])
def set_dir():
    """旧路由，重定向到 watch-add（仅管理员）"""
    role = get_auth(request)
    if not role or role != "admin":
        return redirect("/?toast=仅管理员可管理监控目录&toast_type=error")
    return redirect("/?toast=请使用管理员面板添加监控目录&toast_type=info")


# ---- Collaborative Editor Routes ----

@app.route("/editor")
def editor_page():
    """协作 LaTeX 编辑器页面"""
    role = get_auth(request)
    if not role:
        return redirect("/")

    stored_name = request.args.get("file", "")
    nickname = get_nickname(request)
    is_admin = (role == "admin")
    sid = _get_session_id()

    initial_content = ""
    file_meta_info = {}
    initial_pdf_url = ""

    if stored_name:
        try:
            fp = safe_resolve(stored_name)
            if fp.exists() and fp.is_file():
                initial_content = fp.read_text(encoding="utf-8", errors="replace")
                file_meta_info = state.get_file_meta(stored_name)
                # 尝试获取已有的 PDF
                result = compile_latex(str(fp))
                if result:
                    _, cache_key = result
                    initial_pdf_url = f"/latex-pdf?key={cache_key}"
        except ValueError:
            stored_name = ""
    else:
        # 新建模式：空模板
        stored_name = ""

    return render_template_string(EDITOR_TEMPLATE,
        nickname=nickname, is_admin=is_admin,
        stored_name=stored_name,
        initial_content=initial_content,
        initial_pdf_url=initial_pdf_url,
        file_meta=file_meta_info,
        sid=sid,
    )


@app.route("/api/editor/stream")
def editor_stream():
    """SSE 事件流 — 服务器→客户端实时推送"""
    role = get_auth(request)
    if not role:
        return "请先登录", 401

    stored_name = request.args.get("file", "")
    sid = request.args.get("sid", "")
    if not stored_name or not sid:
        return "缺少参数", 400

    try:
        fp = safe_resolve(stored_name)
        if not fp.exists() or not fp.is_file() or fp.suffix.lower() != ".tex":
            return "协作编辑仅支持已存在的 LaTeX 文件", 404
        _ensure_session(stored_name)
    except (ValueError, FileNotFoundError):
        return "文件路径无效", 400

    nickname = get_nickname(request)

    def event_stream():
        q = None
        try:
            _create_revision(stored_name, nickname, "进入编辑器时版本")
            color = _add_user_to_room(stored_name, sid, nickname)
            room = _ensure_session(stored_name)
            q = room["users"][sid]["queue"]
            with EDITOR_LOCK:
                users_list = [{"nickname": u["nickname"], "color": u["color"]} for u in room["users"].values()]
                awareness_updates = [u["awareness"] for u in room["users"].values() if u.get("awareness")]
                update = base64.b64encode(room["state"]).decode("ascii")
                pdf_url = f"/latex-pdf?key={room['last_pdf_key']}" if room.get("last_pdf_key") else ""
                revision = room["revision"]
            init_data = json.dumps({
                "update": update,
                "revision": revision,
                "users": users_list,
                "awareness": awareness_updates,
                "pdf_url": pdf_url,
                "color": color,
            }, ensure_ascii=False)
            yield f"event: init\ndata: {init_data}\n\n"

            last_heartbeat = time_mod.time()
            while True:
                try:
                    msg = q.get(timeout=10)
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'], ensure_ascii=False)}\n\n"
                except queue.Empty:
                    now = time_mod.time()
                    if now - last_heartbeat > 15:
                        yield ": heartbeat\n\n"
                        last_heartbeat = now
        finally:
            if q is not None:
                _remove_user_from_room(stored_name, sid, expected_queue=q)

    resp = Response(event_stream(), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.route("/api/editor/update", methods=["POST"])
def editor_update():
    """客户端→服务器：更新文档内容或光标"""
    role = get_auth(request)
    if not role:
        return jsonify({"ok": False, "error": "未登录"}), 401

    data = request.get_json(force=True) or {}
    stored_name = data.get("file", "")
    sid = data.get("sid", "")
    msg_type = data.get("type", "content")

    if not stored_name:
        return jsonify({"ok": False, "error": "缺少文件"})

    try:
        fp = safe_resolve(stored_name)
    except ValueError:
        return jsonify({"ok": False, "error": "路径不合法"}), 400
    if not fp.exists() or not fp.is_file() or fp.suffix.lower() != ".tex":
        return jsonify({"ok": False, "error": "协作编辑仅支持已存在的 LaTeX 文件"}), 404

    nickname = get_nickname(request)

    if msg_type == "yjs_update":
        encoded = data.get("update", "")
        if not encoded or len(encoded) > 8 * 1024 * 1024:
            return jsonify({"ok": False, "error": "协作更新为空或过大"}), 400
        try:
            update = base64.b64decode(encoded, validate=True)
            revision, _ = _apply_collab_update(stored_name, update, nickname)
        except Exception as exc:
            return jsonify({"ok": False, "error": f"无法合并协作更新：{exc}"}), 400
        room = _ensure_session(stored_name)
        _broadcast_to_room(stored_name, "yjs_update", {
            "update": encoded,
            "revision": revision,
            "from_user": nickname,
        }, exclude_sid=sid)
        _schedule_compile(stored_name)
        now = time_mod.time()
        if now - room.get("last_activity_log", 0) >= 30:
            room["last_activity_log"] = now
            state.add_event("tex_edit", nickname, stored_name, f"{nickname} 正在协作编辑 {stored_name}")
        if now - room.get("last_snapshot_at", 0) >= 60:
            _create_revision(stored_name, nickname, "协作自动快照")
        return jsonify({"ok": True, "revision": revision})

    if msg_type == "awareness":
        encoded = data.get("awareness", "")
        if not encoded or len(encoded) > 128 * 1024:
            return jsonify({"ok": False, "error": "在线状态更新无效"}), 400
        try:
            base64.b64decode(encoded, validate=True)
        except Exception:
            return jsonify({"ok": False, "error": "在线状态编码无效"}), 400
        room = _ensure_session(stored_name)
        with EDITOR_LOCK:
            if sid not in room["users"]:
                return jsonify({"ok": False, "error": "协作连接尚未建立"}), 409
            room["users"][sid]["awareness"] = encoded
        _broadcast_to_room(stored_name, "awareness", {"awareness": encoded}, exclude_sid=sid)
        return jsonify({"ok": True})

    if msg_type == "force_compile":
        room = _ensure_session(stored_name)
        _create_revision(stored_name, nickname, "编译前版本")
        _broadcast_all(stored_name, "compile_status", {"status": "queued", "revision": room["revision"]})
        _schedule_compile(stored_name, delay=0)
        return jsonify({"ok": True, "status": "queued", "revision": room["revision"]})

    return jsonify({"ok": False, "error": "不支持的协作消息类型"}), 400


@app.route("/api/editor/history")
def editor_history():
    role = get_auth(request)
    if not role:
        return jsonify({"ok": False, "error": "未登录"}), 401
    stored_name = request.args.get("file", "")
    try:
        fp = safe_resolve(stored_name)
        if not fp.exists() or fp.suffix.lower() != ".tex":
            raise FileNotFoundError(stored_name)
    except (ValueError, FileNotFoundError):
        return jsonify({"ok": False, "error": "文件不存在"}), 404
    return jsonify({"ok": True, "revisions": _list_revisions(stored_name)})


@app.route("/api/editor/restore", methods=["POST"])
def editor_restore():
    role = get_auth(request)
    if not role:
        return jsonify({"ok": False, "error": "未登录"}), 401
    data = request.get_json(force=True) or {}
    stored_name = data.get("file", "")
    revision_id = data.get("revision_id", "")
    nickname = get_nickname(request)
    try:
        fp = safe_resolve(stored_name)
        if not fp.exists() or fp.suffix.lower() != ".tex":
            raise FileNotFoundError(stored_name)
        content = _load_revision_content(stored_name, revision_id)
        _create_revision(stored_name, nickname, "恢复前版本")
        revision, update = _replace_collab_content(stored_name, content)
    except (ValueError, FileNotFoundError, json.JSONDecodeError) as exc:
        return jsonify({"ok": False, "error": str(exc) or "版本不存在"}), 400

    encoded = base64.b64encode(update).decode("ascii")
    _broadcast_all(stored_name, "yjs_update", {
        "update": encoded, "revision": revision, "from_user": nickname,
    })
    _create_revision(stored_name, nickname, "恢复历史版本")
    _schedule_compile(stored_name, delay=0)
    state.add_event("tex_restore", nickname, stored_name, f"{nickname} 恢复了 {stored_name} 的历史版本")
    return jsonify({"ok": True, "revision": revision})


@app.route("/api/editor/leave", methods=["POST"])
def editor_leave():
    """客户端离开编辑室"""
    role = get_auth(request)
    if not role:
        return jsonify({"ok": False, "error": "未登录"}), 401

    data = request.get_json(force=True) or {}
    stored_name = data.get("file", "")
    sid = data.get("sid", "")
    if stored_name and sid:
        _remove_user_from_room(stored_name, sid)
    return jsonify({"ok": True})


@app.route("/api/tex-save", methods=["POST"])
def api_tex_save():
    """保存新建的 LaTeX 文档"""
    role = get_auth(request)
    if not role:
        return jsonify({"ok": False, "error": "未登录"}), 401

    data = request.get_json(force=True) or {}
    content = data.get("content", "")
    filename = data.get("filename", "new_doc.tex")
    nickname = get_nickname(request)
    question = normalize_question(data.get("question", "general"))

    if not filename.endswith(".tex"):
        filename += ".tex"

    meta = store_shared_content(filename, content.encode("utf-8"), nickname, question, "tex_editor")
    stored_name = meta["stored_name"]
    state.add_event("tex_create", nickname, stored_name, f"{nickname} 创建了 LaTeX 文档 {filename}")
    return jsonify({"ok": True, "stored_name": stored_name})


# ============================================================================
# Startup
# ============================================================================

if __name__ == "__main__":
    start_background_services()
    print(f"\n  AI Collaboration Platform v3.0")
    print(f"  Shared dir: {SHARED_DIR}")
    print(f"  Team password: {'SET' if TEAM_PASSWORD != 'math2024' else 'default (math2024)'}")
    print(f"  Admin password: {'SET' if ADMIN_PASSWORD != 'admin2024' else 'default (admin2024)'}")
    print(f"  Max upload: {MAX_UPLOAD_MB} MB")
    print(f"  Watch dirs: {len(state.watch_dirs)}")
    print(f"  URL: http://0.0.0.0:8501\n")
    app.run(host="0.0.0.0", port=8501, debug=False)
