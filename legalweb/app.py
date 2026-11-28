"""Flask 应用：静态页面、法律问答 SSE、知识库管理、模拟法庭 SSE。"""

import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
from pathlib import Path
from queue import Empty as QueueEmpty
from queue import Queue
from threading import BoundedSemaphore, Lock

from flask import (
    Flask,
    Response,
    abort,
    g,
    jsonify,
    request,
    send_file,
    send_from_directory,
    stream_with_context,
)
from werkzeug.security import check_password_hash, generate_password_hash

from . import basics as basics_module
from .case_graph import CaseGraph, CaseGraphError
from .case_vectors import CaseSearch, CaseSearchError, MODEL as CASE_CLOUD_MODEL, case_reference_hits
from . import matter as matter_module
from . import qa
from .courtroom import cases as court_cases
from .courtroom import scoring as court_scoring
from .courtroom.engine import PLAYER_ROLES, TrialEngine

# LangGraph 庭审引擎（可选）：缺依赖时自动回退 legacy 引擎
try:
    from .courtroom.graph_engine import GraphTrialEngine
    LANGGRAPH_AVAILABLE = True
except ImportError:
    LANGGRAPH_AVAILABLE = False
from .database import Database, new_id, now_iso, public_message
from .documents import FORMATS, parse_document, split_sections
from .jev_gate import configured as jev_configured
from .llm import LLMClient, LLMError
from .pkulaw import PkulawClient
from .websearch import WebSearchClient, WebSearchError
from . import compaction
from . import rag
from .rag import EmbeddingClient, retrieve, terms, tokenize
from .source_meta import build_validity, parse_source_meta

LOG = logging.getLogger("legalweb")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"


class _RingLogHandler(logging.Handler):
    """运行日志：内存环形缓冲（即时查看）+ 持久化队列（后台批量落库，7 天循环删除）。"""

    def __init__(self, capacity: int = 200):
        super().__init__()
        self.records = deque(maxlen=capacity)
        self.sink = Queue()

    def emit(self, record):
        try:
            entry = {
                "time": datetime.now().isoformat(timespec="seconds"),
                "level": record.levelname,
                "name": record.name.split(".")[-1],
                "message": record.getMessage(),
            }
            self.records.append({
                **entry,
                "time": entry["time"][5:16].replace("T", " "),  # 面板展示 MM-DD HH:MM:SS
            })
            self.sink.put(entry)
        except Exception:  # noqa: BLE001 — 日志钩子永不影响主链路
            pass


def _start_log_flusher(database: Database, ring: "_RingLogHandler",
                       interval: float = 3.0) -> threading.Thread:
    """后台线程：把环形 handler 队列里的日志批量写入 app_logs，
    并删除 7 天前的记录（循环清理）。守护线程，进程退出即停。"""
    def run():
        while True:
            try:
                time.sleep(interval)
                batch = []
                while True:
                    try:
                        batch.append(ring.sink.get_nowait())
                    except QueueEmpty:
                        break
                with database.connect() as db:
                    if batch:
                        db.executemany(
                            "INSERT INTO app_logs (time, level, name, message)"
                            " VALUES (?,?,?,?)",
                            [(r["time"], r["level"], r["name"], r["message"][:2000])
                             for r in batch])
                    db.execute("DELETE FROM app_logs"
                               " WHERE time < datetime('now', '-7 days')")
            except Exception:  # noqa: BLE001 — 后台清理永不影响主链路
                pass
    thread = threading.Thread(target=run, name="app-log-flusher", daemon=True)
    thread.start()
    return thread


_RING_LOG = _RingLogHandler()
SETTING_KEYS = ("vector", "jev", "pkulaw")

# ---- 账户体系：不透明会话令牌 Cookie（DB 存储，重启/重部署不掉线） ----
AUTH_COOKIE = "law_session"
AUTH_SESSION_DAYS = 30
AUTH_USERNAME_RE = re.compile(r"^[A-Za-z0-9_\-一-鿿]{2,24}$")
AUTH_PASSWORD_MIN, AUTH_PASSWORD_MAX = 6, 128
AUTH_RATE_WINDOW = 300   # 认证端点限流窗口（秒），防爆破注册/登录
AUTH_RATE_MAX = 30
_auth_attempts: dict[str, deque] = {}
_auth_attempts_lock = Lock()


def _auth_rate_ok() -> bool:
    """每 IP 滑动窗口限流；取 X-Forwarded-For 首跳以兼容 Railway 代理。"""
    forwarded = request.headers.get("X-Forwarded-For", "")
    ip = (forwarded.split(",")[0].strip()
          if forwarded.strip() else (request.remote_addr or "?"))
    now = datetime.now(timezone.utc).timestamp()
    with _auth_attempts_lock:
        bucket = _auth_attempts.setdefault(ip, deque())
        while bucket and bucket[0] < now - AUTH_RATE_WINDOW:
            bucket.popleft()
        if len(bucket) >= AUTH_RATE_MAX:
            return False
        bucket.append(now)
        return True


def _load_settings(db) -> dict:
    """检索增强开关（settings 表，缺省全开）；键名固定，容错未知行。"""
    rows = db.execute(
        f"SELECT key, value FROM settings WHERE key IN ({','.join('?' * len(SETTING_KEYS))})",
        SETTING_KEYS).fetchall()
    stored = {row["key"]: row["value"] for row in rows}
    return {key: stored.get(key, "1") != "0" for key in SETTING_KEYS}
SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
ASSET_DIR = Path(__file__).resolve().parent.parent / "assset"
BUILTIN_KB_DIRS = (
    (SEED_DIR, ""),
    (ASSET_DIR / "law", "法条"),
    (ASSET_DIR / "case", "判例"),
)

MAX_QUESTION = 2000
MAX_COURT_QUESTION = 200
MAX_COURT_STATEMENT = 500
# The parser also enforces character and DOCX-XML limits.  Rejecting an
# overlarge request before saving it protects the uploads directory as well.
MAX_UPLOAD_BYTES = 16 * 1024 * 1024
# Product positioning changed from youth education to general legal literacy.
RETIRED_SEED_TITLES = {
    "weihuichengnianren",
    # 普法演示用节选（2026-09-29 应要求下架，仅保留正式法条/司法解释）
    "民法典与合同规则（普法节选）",
    "刑法（演示用节选）",
    "刑事诉讼法（庭审程序演示用节选）",
    # 效力治理（2026-10-03 下架）：废止或已被修改的文本不再参与检索，
    # 避免回答引用失效依据；现行有效版本（民法典、2020 二次修正等）保留。
    # 每条含旧库命名的 legacy 变体（文件名 stem 直接当标题的时代）。
    "法条 · 中华人民共和国合同法",            # 废止，已被民法典合同编取代
    "法条 · 中华人民共和国合同法(FBMCLI.1.21651)",
    "法条 · 借款合同条例",                    # 废止（1985 年国务院法规）
    "法条 · 借款合同条例(FBM-CLI.2.2307)",
    "法条 · 最高人民法院关于审理民间借贷案件适用法律若干问题的规定",            # 2015 原版
    "法条 · 最高人民法院关于审理民间借贷案件适用法律若干问题的规定(FBMCLI.3.252673)",
    "法条 · 最高人民法院关于审理民间借贷案件适用法律若干问题的规定(2020修正)",  # 第一次修正
    "法条 · 最高人民法院关于审理民间借贷案件适用法律若干问题的规定(2020修正)(FBMCLI.3.345304)",
}


def _retired_key(title: str) -> str:
    """规范化标题用于效力下架匹配：去掉 FBM 编号括注、"(1)"式副本后缀与空白。

    旧库中同一文件可能以多种标题存在（带/不带 FBM 编号、"(1)" 副本、拼音 stem），
    精确匹配会漏网，这里统一剥掉可变部分后再比对。"""
    base = title.strip()
    base = re.sub(r"\((?:FBM[-.]?CLI[.\d]*|[（(]\d+[)）])\)", "", base, flags=re.IGNORECASE)
    base = re.sub(r"[（(]\d+[)）]", "", base)          # Windows 重复下载的 "(1)" 副本
    base = re.sub(r"\(FBM[^)]*\)", "", base, flags=re.IGNORECASE)
    return re.sub(r"\s+", "", base)


_RETIRED_KEYS = {_retired_key(t) for t in RETIRED_SEED_TITLES}


def sse(payload: dict) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


# ------------------------------------------------------------------
# 獬豸记忆库：把每次问答蒸馏成一条宠物记忆（模型生成，失败退回问题摘要）
# ------------------------------------------------------------------
PET_MEMORY_LIMIT = 50      # 每个客户端保留的记忆条数上限，超出裁掉最旧
PET_MEMORY_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pet-memory")
PET_MEMORY_SLOTS = BoundedSemaphore(8)  # 2 个执行 + 最多 6 个排队，过载时宁可跳过附加体验
PET_MEMORY_PROMPT = (
    "你是法律助手「法晓」的桌宠獬豸。根据下面这次法律问答，为獬豸提炼一条关于这位用户的记忆。"
    "要求：第三人称；不超过 40 字；只记关键事实或关切（纠纷类型、身份角色、核心诉求）；"
    "不要建议、不要法条编号、不要引号和任何前后缀，直接输出记忆内容。"
)


def pet_memory_content(question: str, answer: str, complete) -> str:
    """用模型蒸馏一条记忆；complete 抛错或输出为空时退回问题摘要（≤60 字）。"""
    content = ""
    try:
        content = complete(
            [{"role": "system", "content": PET_MEMORY_PROMPT},
             {"role": "user", "content": f"问题：{question[:400]}\n回答：{answer[:1200]}"}],
            temperature=0.2, max_tokens=800)
    except Exception:  # noqa: BLE001 — 记忆是附加体验，模型故障不阻断问答
        content = ""
    content = str(content).strip().strip('"“”‘’').replace("\n", " ")[:60]
    return content or f"曾就「{question[:30]}」咨询法律问题"[:60]


def load_pet_memories(db, client_id: str, limit: int = 5) -> dict:
    """最近的记忆（新的在前）+ 总条数，随 /api/pet 一起下发。"""
    rows = db.execute(
        "SELECT id,content,created_at FROM pet_memories WHERE client_id=?"
        " ORDER BY id DESC LIMIT ?", (client_id, limit)).fetchall()
    total = db.execute("SELECT COUNT(*) AS n FROM pet_memories WHERE client_id=?",
                       (client_id,)).fetchone()["n"]
    return {"memories": [dict(row) for row in rows], "memory_count": total}


def load_pet_rewards(db, client_id: str, limit: int = 5) -> list[dict]:
    """最近成长记录，用于解释经验来源；不向前端暴露内部事件标识。"""
    rows = db.execute(
        "SELECT kind,gain,created_at FROM pet_reward_events WHERE client_id=?"
        " ORDER BY created_at DESC LIMIT ?", (client_id, limit)).fetchall()
    return [dict(row) for row in rows]


def pet_forget_old(db, client_id: str) -> None:
    """每客户端只留最近 PET_MEMORY_LIMIT 条记忆。"""
    db.execute(
        "DELETE FROM pet_memories WHERE client_id=? AND id NOT IN"
        " (SELECT id FROM pet_memories WHERE client_id=?"
        f"  ORDER BY id DESC LIMIT {PET_MEMORY_LIMIT})",
        (client_id, client_id))


def apply_pet_reward(db, client_id: str, kind: str,
                     gain: int, event_id: str) -> bool:
    """在一个事务内登记奖励事件并累加进度；返回本次是否首次发放。"""
    if kind not in ("qa", "court", "knowledge") or gain <= 0 or not event_id:
        return False
    created_at = now_iso()
    inserted = db.execute(
        "INSERT OR IGNORE INTO pet_reward_events"
        " (event_id,client_id,kind,gain,created_at) VALUES (?,?,?,?,?)",
        (event_id, client_id, kind, gain, created_at)).rowcount == 1
    if not inserted:
        return False
    # knowledge（掌握知识点）不设计数列，进度由 knowledge_points 聚合
    if kind in ("qa", "court"):
        counter = "qa_count" if kind == "qa" else "court_count"
        db.execute(
            "INSERT INTO pet_progress (client_id,exp,qa_count,court_count,updated_at)"
            " VALUES (?,?,?,?,?)"
            " ON CONFLICT(client_id) DO UPDATE SET"
            " exp=pet_progress.exp+excluded.exp,"
            f" {counter}=pet_progress.{counter}+1,"
            " updated_at=excluded.updated_at",
            (client_id, gain, kind == "qa", kind == "court", created_at))
    else:
        db.execute(
            "INSERT INTO pet_progress (client_id,exp,qa_count,court_count,updated_at)"
            " VALUES (?,?,?,?,?)"
            " ON CONFLICT(client_id) DO UPDATE SET"
            " exp=pet_progress.exp+excluded.exp, updated_at=excluded.updated_at",
            (client_id, gain, 0, 0, created_at))
    return True


def submit_pet_memory(work) -> bool:
    """把附加记忆任务送入有界线程池；过载时不拖垮主问答链路。"""
    if not PET_MEMORY_SLOTS.acquire(blocking=False):
        LOG.warning("獬豸记忆队列已满，跳过本次记忆")
        return False
    try:
        future = PET_MEMORY_EXECUTOR.submit(work)
    except RuntimeError:
        PET_MEMORY_SLOTS.release()
        LOG.warning("獬豸记忆任务无法提交", exc_info=True)
        return False
    future.add_done_callback(lambda _future: PET_MEMORY_SLOTS.release())
    return True



def text_value(data: dict, key: str, *, limit: int | None = None) -> str:
    """Read an optional JSON string without turning malformed input into 500s."""
    value = data.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        abort(400, f"{key} 必须是字符串")
    value = value.strip()
    if limit is not None and len(value) > limit:
        abort(400, f"{key} 不能超过 {limit} 个字符")
    return value


def index_document(database: Database, embedder: EmbeddingClient,
                   path: Path, filename: str, title: str) -> dict:
    """解析 + 分块 + FTS + 可选向量，写入知识库。"""
    sections = parse_document(path, filename)
    chunks = split_sections(sections)
    source_id = new_id()
    title = (title or Path(filename).stem).strip()[:120]
    meta = parse_source_meta(sections[0]["text"] if sections else "", title)
    embeddings, space = [], ""
    if embedder.configured:
        try:
            embeddings, space = embedder.embed_texts([chunk["text"] for chunk in chunks])
        except ValueError as exc:
            LOG.warning("embedding degraded for %s: %s", title, exc)
    with database.connect() as db:
        db.execute("INSERT INTO sources (id,title,filename,status,chunk_count,created_at,meta)"
                   " VALUES (?,?,?,?,?,?,?)",
                   (source_id, title, filename, "ready", len(chunks), now_iso(),
                    json.dumps(meta, ensure_ascii=False) if meta else ""))
        for chunk, vector in zip_longest(chunks, embeddings):
            cursor = db.execute(
                "INSERT INTO chunks (source_id, ordinal, section, text, embedding, embedding_space)"
                " VALUES (?,?,?,?,?,?)",
                (source_id, chunk["ordinal"], chunk["section"], chunk["text"],
                 json.dumps(vector) if vector else None, space or None))
            db.execute("INSERT INTO chunks_fts (rowid, tokens) VALUES (?, ?)",
                       (cursor.lastrowid, tokenize(chunk["text"])))
    return {"id": source_id, "title": title, "filename": filename,
            "chunk_count": len(chunks), "vector_indexed": bool(embeddings)}


def _doc_display_title(path) -> str:
    """文档展示标题：Markdown 优先取首个一级标题；文件名去掉 FBM 来源编号。"""
    stem = re.sub(r"\s*\((?:FBM[-\w.]*)\)\s*", "", path.stem).strip() or path.stem
    if path.suffix.lower() == ".md":
        try:
            head = path.read_text(encoding="utf-8", errors="ignore")[:2000]
            match = re.search(r"^#\s+(.+?)\s*$", head, re.MULTILINE)
            if match:
                return match.group(1)[:120]
        except OSError:
            pass
    return stem


def builtin_documents():
    """Yield unique built-in RAG documents from seed, law and case folders."""
    candidates = []
    for directory, category in BUILTIN_KB_DIRS:
        if not directory.exists():
            continue
        for path in directory.rglob("*"):
            if path.is_file() and path.suffix.lower() in FORMATS:
                candidates.append((path, category))
    candidates.sort(key=lambda item: (" (1)" in item[0].stem, str(item[0])))
    seen_digests = set()
    for path, category in candidates:
        if path.stem.startswith("NOTES-"):
            continue
        digest = hashlib.sha256(path.read_bytes()).digest()
        if digest in seen_digests:
            LOG.info("skip duplicate built-in source %s", path.name)
            continue
        seen_digests.add(digest)
        display = _doc_display_title(path)
        title = f"{category} · {display}" if category else display
        # 效力治理：文件仍保留在仓库，但废止/已被修改的文本不再进入检索
        # （按规范化标题匹配，拦截 FBM 编号 / "(1)" 副本等变体）
        if _retired_key(title) in _RETIRED_KEYS or title in RETIRED_SEED_TITLES:
            continue
        # 旧版命名（文件名 stem 直接当标题）作迁移对照
        legacy = f"{category} · {path.stem}" if category else path.stem
        yield path, title[:120], legacy[:120]


def backfill_source_meta(database: Database) -> None:
    """旧库补录：从每个来源的首个分块解析效力元数据（幂等，有 meta 即跳过）。"""
    with database.connect() as db:
        rows = db.execute(
            "SELECT s.id, s.title,"
            " (SELECT c.text FROM chunks c WHERE c.source_id=s.id"
            "  ORDER BY c.ordinal LIMIT 1) AS head"
            " FROM sources s WHERE s.meta=''").fetchall()
        for row in rows:
            meta = parse_source_meta(row["head"] or "", row["title"])
            if meta:
                db.execute("UPDATE sources SET meta=? WHERE id=?",
                           (json.dumps(meta, ensure_ascii=False), row["id"]))


def seed_sources(database: Database, embedder: EmbeddingClient):
    """Idempotently index the bundled legal provisions and precedent corpus."""
    with database.connect() as db:
        for title in RETIRED_SEED_TITLES:
            db.execute("DELETE FROM sources WHERE title=?", (title,))
        # 规范化匹配兜底：清掉 FBM 编号 / "(1)" 副本等变体命名的旧来源
        rows = db.execute("SELECT id, title FROM sources").fetchall()
        for row in rows:
            if _retired_key(row["title"]) in _RETIRED_KEYS:
                db.execute("DELETE FROM sources WHERE id=?", (row["id"],))
                LOG.info("效力下架（规范化匹配）：%s", row["title"])
        existing = {row["title"] for row in db.execute("SELECT title FROM sources")}
    for path, title, legacy in builtin_documents():
        # 清理旧版命名的同名来源（FBM 编号 / 拼音文件名标题），避免新旧重复
        if legacy != title:
            with database.connect() as db:
                db.execute("DELETE FROM sources WHERE title=?", (legacy,))
            existing.discard(legacy)
        if title in existing:
            continue
        try:
            summary = index_document(database, embedder, path, path.name, title)
            existing.add(title)
            LOG.info("seeded knowledge source %s (%d chunks)", title, summary["chunk_count"])
        except ValueError as exc:
            LOG.warning("seed %s failed: %s", path.name, exc)
    backfill_source_meta(database)


def create_app() -> Flask:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # Windows 注册表可能把 .js 注册成 text/plain；模块脚本按规范严格校验 MIME，必须纠正
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/javascript", ".mjs")
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES

    raw = (os.getenv("LAW_DATA_DIR") or "").strip()
    data_root = Path(raw).expanduser() if raw else Path.cwd() / ".law-data"
    database = Database(data_root)
    uploads_dir = data_root / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    embedder = EmbeddingClient()
    case_search = CaseSearch()
    case_graph = CaseGraph()
    app.extensions["case_graph"] = case_graph
    qa_llm = LLMClient("LAW_LLM")
    court_llm = LLMClient("LAW_COURT_LLM")
    pkulaw = PkulawClient()
    websearch = WebSearchClient()
    if not websearch.configured:
        LOG.info("联网搜索未配置：设置 LAW_WEBSEARCH_API_KEY 后自动启用")
    if not pkulaw.configured:
        LOG.info("北大法宝在线检索未配置：设置 LAW_PKULAW_TOKEN 后自动启用")
    legal_logger = logging.getLogger("legalweb")
    if _RING_LOG not in legal_logger.handlers:
        _RING_LOG.setLevel(logging.INFO)
        legal_logger.addHandler(_RING_LOG)
    # 运行日志持久化：后台批量落库 + 7 天循环删除
    _start_log_flusher(database, _RING_LOG)
    seed_sources(database, embedder)
    if not qa_llm.configured:
        LOG.warning("法律问答模型未配置：请设置 LAW_LLM_* 环境变量")
    if not court_llm.configured:
        LOG.warning("模拟法庭模型未配置：请设置 LAW_COURT_LLM_* 环境变量")

    # ------------------------------------------------------------------
    # 静态页面
    # ------------------------------------------------------------------
    @app.get("/health")
    def health():
        return jsonify({"ok": True})

    LANDING_DIR = WEB_DIR / "landing"

    @app.get("/")
    def index():
        """产品落地页（React 构建产物，源码见 frontend/）。"""
        return send_from_directory(LANDING_DIR, "index.html")

    @app.get("/share")
    def share():
        """落地页分享路由（前端 BrowserRouter 路由，复用同一入口）。"""
        return send_from_directory(LANDING_DIR, "index.html")

    @app.get("/app")
    def app_page():
        """应用单页（问答/工作台/法庭/常识/学习）。"""
        return send_from_directory(WEB_DIR, "app.html")

    @app.get("/landing/<path:name>")
    def landing_assets(name):
        """落地页静态资源（vite base 为 /landing/）。"""
        return send_from_directory(LANDING_DIR, name)

    @app.get("/assets/<path:name>")
    def assets(name):
        return send_from_directory(WEB_DIR, name)

    @app.get("/api/config")
    def config():
        return jsonify({"llm_configured": qa_llm.configured,
                        "court_llm_configured": court_llm.configured,
                        "embed_configured": embedder.configured,
                        "jev_configured": jev_configured(),
                        "web_search_configured": websearch.configured,
                        "case_search_configured": case_search.configured,
                        "case_graph_configured": case_graph.configured,
                        "retrieval_backend": "vector+lexical+fts5" if embedder.configured else "lexical+fts5"})

    @app.get("/api/basics")
    def basics_index():
        """法律常识：模块卡片索引（元数据），公开访问。"""
        return jsonify(basics_module.public_basics_index())

    @app.get("/api/basics/<key>")
    def basics_article(key):
        """法律常识：单篇普法文章（含上下篇），未知模块 404，公开访问。"""
        article = basics_module.public_basics_article(key)
        if article is None:
            abort(404, "未知的法律常识模块")
        return jsonify(article)

    @app.get("/basics/<key>")
    def basics_article_page(key):
        """法律常识独立文章页：/basics/<key>，与 Tab 卡片入口配套。"""
        if basics_module.public_basics_article(key) is None:
            abort(404, "未知的法律常识模块")
        return send_from_directory(WEB_DIR, "basics.html")

    # ------------------------------------------------------------------
    # 账户体系：注册/登录/登出；业务数据按 u:<user_id> 身份键隔离
    # ------------------------------------------------------------------
    def current_user() -> dict | None:
        """从会话 Cookie 解析当前用户；每请求只查一次库（缓存在 flask.g）。"""
        if "user" in g:
            return g.user or None
        token = request.cookies.get(AUTH_COOKIE, "")
        user = None
        if token:
            with database.connect() as db:
                row = db.execute(
                    "SELECT u.id,u.username,u.is_admin FROM auth_sessions s"
                    " JOIN users u ON u.id=s.user_id"
                    " WHERE s.token=? AND s.expires_at>?",
                    (token, now_iso())).fetchone()
                if row:
                    user = dict(row)
        g.user = user
        return user

    def require_user() -> dict:
        user = current_user()
        if not user:
            abort(401, "请先登录后再使用")
        return user

    def require_admin() -> dict:
        user = require_user()
        if not user["is_admin"]:
            abort(403, "仅管理员可操作")
        return user

    def user_identity(user: dict) -> str:
        return f"u:{user['id']}"

    def public_user(user: dict) -> dict:
        return {"id": user["id"], "username": user["username"],
                "is_admin": bool(user["is_admin"])}

    def issue_session(response, user_id: str) -> None:
        """签发不透明令牌：落库 + httpOnly Cookie（30 天，HTTPS 下自动加 Secure）。"""
        token = secrets.token_urlsafe(32)
        expires = ((datetime.now(timezone.utc) + timedelta(days=AUTH_SESSION_DAYS))
                   .strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z")
        with database.connect() as db:
            db.execute("DELETE FROM auth_sessions WHERE expires_at<=?", (now_iso(),))
            db.execute("INSERT INTO auth_sessions (token,user_id,created_at,expires_at)"
                       " VALUES (?,?,?,?)", (token, user_id, now_iso(), expires))
        secure = (request.is_secure
                  or request.headers.get("X-Forwarded-Proto", "").lower() == "https")
        response.set_cookie(AUTH_COOKIE, token, max_age=AUTH_SESSION_DAYS * 86400,
                            httponly=True, samesite="Lax", secure=secure, path="/")

    def claim_anonymous_data(db, client_id: str, identity: str) -> None:
        """登录/注册时把本浏览器匿名期数据并入账户；会撞唯一键的行跳过。"""
        if (len(client_id) < 8
                or not re.fullmatch(r"[A-Za-z0-9._:-]+", client_id)
                or client_id == identity):
            return
        db.execute("UPDATE conversations SET owner_id=? WHERE owner_id=?",
                   (identity, client_id))
        db.execute(
            "UPDATE pet_progress SET client_id=? WHERE client_id=?"
            " AND NOT EXISTS(SELECT 1 FROM pet_progress WHERE client_id=?)",
            (identity, client_id, identity))
        db.execute(
            "UPDATE pet_memories SET client_id=? WHERE client_id=? AND ("
            " source_event_id='' OR source_event_id NOT IN"
            " (SELECT source_event_id FROM pet_memories WHERE client_id=?"
            "  AND source_event_id<>''))",
            (identity, client_id, identity))
        db.execute(
            "UPDATE pet_reward_events SET client_id=? WHERE client_id=? AND event_id NOT IN"
            " (SELECT event_id FROM pet_reward_events WHERE client_id=?)",
            (identity, client_id, identity))

    @app.post("/api/auth/register")
    def auth_register():
        if not _auth_rate_ok():
            abort(429, "尝试过于频繁，请稍后再试")
        data = request.get_json(force=True, silent=True) or {}
        username = text_value(data, "username", limit=24).strip()
        password = str(data.get("password") or "")
        if not AUTH_USERNAME_RE.fullmatch(username):
            abort(400, "用户名需为 2-24 位字母、数字、下划线或汉字")
        if not AUTH_PASSWORD_MIN <= len(password) <= AUTH_PASSWORD_MAX:
            abort(400, "密码需为 6-128 位")
        with database.connect() as db:
            if db.execute("SELECT 1 FROM users WHERE username=?",
                          (username,)).fetchone():
                abort(409, "用户名已被使用")
            user_id = new_id()
            is_admin = 1 if not db.execute("SELECT 1 FROM users").fetchone() else 0
            db.execute("INSERT INTO users (id,username,password_hash,is_admin,created_at)"
                       " VALUES (?,?,?,?,?)",
                       (user_id, username, generate_password_hash(password),
                        is_admin, now_iso()))
            claim_anonymous_data(db, str(data.get("client_id") or ""), f"u:{user_id}")
        LOG.info("新用户注册 · %s%s", username, "（管理员）" if is_admin else "")
        response = jsonify({"user": {"id": user_id, "username": username,
                                     "is_admin": bool(is_admin)}})
        issue_session(response, user_id)
        return response

    @app.post("/api/auth/login")
    def auth_login():
        if not _auth_rate_ok():
            abort(429, "尝试过于频繁，请稍后再试")
        data = request.get_json(force=True, silent=True) or {}
        username = text_value(data, "username", limit=24).strip()
        password = str(data.get("password") or "")
        with database.connect() as db:
            row = db.execute("SELECT * FROM users WHERE username=?",
                             (username,)).fetchone()
            if not row or not check_password_hash(row["password_hash"], password):
                abort(401, "用户名或密码不正确")
            claim_anonymous_data(db, str(data.get("client_id") or ""),
                                 f"u:{row['id']}")
        response = jsonify({"user": public_user(dict(row))})
        issue_session(response, row["id"])
        return response

    @app.post("/api/auth/logout")
    def auth_logout():
        token = request.cookies.get(AUTH_COOKIE, "")
        if token:
            with database.connect() as db:
                db.execute("DELETE FROM auth_sessions WHERE token=?", (token,))
        response = jsonify({"ok": True})
        response.delete_cookie(AUTH_COOKIE, path="/")
        return response

    @app.get("/api/cases/config")
    def cases_config():
        require_user()
        return jsonify({"configured": case_search.configured, "model": case_search.model,
                        "cloud": case_search.model == CASE_CLOUD_MODEL})

    @app.post("/api/cases/search")
    def cases_search():
        require_user()
        if not request.is_json:
            return jsonify(error="请以 JSON 提交案情"), 415
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="JSON 请求必须是对象"), 400
        query = text_value(payload, "query", limit=3000)
        if not query:
            return jsonify(error="请输入案情或关键争点"), 400
        limit = payload.get("limit", 5)
        if type(limit) is not int or not 1 <= limit <= 10:
            return jsonify(error="结果数量须为 1 至 10"), 400
        try:
            matches = case_search.search(query, limit)
        except CaseSearchError as exc:
            return jsonify(error=str(exc)), 503
        except Exception as exc:
            LOG.warning("民事类案检索失败 · %s", type(exc).__name__)
            return jsonify(error="案例库或向量服务暂不可用，请检查连接配置后重试"), 503
        response = jsonify(model=case_search.model, matches=matches)
        response.cache_control.no_store = True
        return response

    def graph_api_response(operation, *args):
        try:
            result = operation(*args)
        except CaseGraphError as exc:
            return jsonify(error=str(exc)), getattr(exc, "status_code", 503)
        except Exception as exc:
            LOG.warning("民事案例图谱查询失败 · %s", type(exc).__name__)
            return jsonify(error="图谱服务暂不可用，请稍后重试"), 503
        response = jsonify(result)
        response.cache_control.no_store = True
        return response

    def graph_case_selector():
        value = request.args.get("case_no", "15")
        if not re.fullmatch(r"[1-9][0-9]{0,3}", value):
            return None
        number = int(value)
        return number if 1 <= number <= 1000 else None

    @app.get("/api/case-graph/config")
    def case_graph_config():
        require_user()
        return graph_api_response(case_graph.summary)

    @app.get("/api/case-graph/neighborhood")
    def case_graph_neighborhood():
        require_user()
        number = graph_case_selector()
        facet = request.args.get("facet", "evidence")
        if number is None or facet not in {"evidence", "law", "metadata"}:
            return jsonify(error="案例编号须为1至1000，关系视图须为evidence、law或metadata"), 400
        return graph_api_response(case_graph.neighborhood, number, facet)

    @app.get("/api/case-graph/related")
    def case_graph_related():
        require_user()
        number = graph_case_selector()
        value = request.args.get("limit", "12")
        if number is None or not re.fullmatch(r"[1-9][0-9]?", value) or not 1 <= int(value) <= 50:
            return jsonify(error="案例编号须为1至1000，关联案件数量须为1至50"), 400
        return graph_api_response(case_graph.related, number, int(value))

    @app.get("/api/auth/me")
    def auth_me():
        user = current_user()
        return jsonify({"user": public_user(user) if user else None})

    # ------------------------------------------------------------------
    # 账户数据控制：修改密码 / 导出全部数据 / 注销账号
    # ------------------------------------------------------------------
    @app.post("/api/auth/password")
    def auth_password():
        user = require_user()
        if not _auth_rate_ok():
            abort(429, "尝试过于频繁，请稍后再试")
        data = request.get_json(force=True, silent=True) or {}
        current_password = str(data.get("current_password") or "")
        new_password = str(data.get("new_password") or "")
        if not AUTH_PASSWORD_MIN <= len(new_password) <= AUTH_PASSWORD_MAX:
            abort(400, "新密码需为 6-128 位")
        if current_password == new_password:
            abort(400, "新密码不能与当前密码相同")
        token = request.cookies.get(AUTH_COOKIE, "")
        with database.connect() as db:
            row = db.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
            if not row or not check_password_hash(row["password_hash"], current_password):
                abort(403, "当前密码不正确")
            db.execute("UPDATE users SET password_hash=? WHERE id=?",
                       (generate_password_hash(new_password), user["id"]))
            # 改密后吊销其它设备上的会话，当前会话保留
            if token:
                db.execute("DELETE FROM auth_sessions WHERE user_id=? AND token<>?",
                           (user["id"], token))
        LOG.info("用户修改密码 · %s", user["username"])
        return jsonify({"ok": True})

    @app.get("/api/account/export")
    def account_export():
        """导出当前账户的全部数据（JSON 下载）。"""
        user = require_user()
        identity = user_identity(user)
        with database.connect() as db:
            conversations = [dict(row) for row in db.execute(
                "SELECT id,title,created_at FROM conversations"
                " WHERE owner_id=? ORDER BY created_at", (identity,))]
            for conversation in conversations:
                conversation["messages"] = [public_message(m) for m in db.execute(
                    "SELECT * FROM messages WHERE conversation_id=? ORDER BY created_at",
                    (conversation["id"],))]
            court_rows = db.execute(
                "SELECT id,case_id,created_at,finished_at,deliberation,analysis,transcript"
                " FROM court_sessions WHERE owner_id=? ORDER BY created_at",
                (identity,)).fetchall()
            court_sessions = []
            for row in court_rows:
                court_sessions.append({
                    "id": row["id"], "case_id": row["case_id"],
                    "created_at": row["created_at"], "finished_at": row["finished_at"],
                    "deliberation": json.loads(row["deliberation"] or "null"),
                    "analysis": row["analysis"],
                    "transcript": json.loads(row["transcript"] or "[]"),
                })
            progress = db.execute("SELECT * FROM pet_progress WHERE client_id=?",
                                  (identity,)).fetchone()
            pet = {
                "progress": dict(progress) if progress else None,
                "memories": [dict(row) for row in db.execute(
                    "SELECT content,created_at FROM pet_memories WHERE client_id=?"
                    " ORDER BY id", (identity,))],
                "rewards": [dict(row) for row in db.execute(
                    "SELECT kind,gain,created_at FROM pet_reward_events WHERE client_id=?"
                    " ORDER BY id", (identity,))],
            }
            feedback = [dict(row) for row in db.execute(
                "SELECT f.rating,f.reason,f.comment,f.created_at,m.content AS answer"
                " FROM answer_feedback f LEFT JOIN messages m ON m.id=f.message_id"
                " WHERE f.user_id=? ORDER BY f.id", (user["id"],))]
            matters = [matter_public(row) for row in db.execute(
                "SELECT * FROM matters WHERE owner_id=? ORDER BY created_at",
                (identity,)).fetchall()]
            knowledge = [dict(row) for row in db.execute(
                "SELECT article_ref,title,case_id,status,created_at,updated_at"
                " FROM knowledge_points WHERE owner_id=? ORDER BY id",
                (identity,)).fetchall()]
        payload = {
            "exported_at": now_iso(),
            "account": public_user(user),
            "conversations": conversations,
            "matters": matters,
            "knowledge": knowledge,
            "court_sessions": court_sessions,
            "pet": pet,
            "feedback": feedback,
        }
        response = jsonify(payload)
        response.headers["Content-Disposition"] = (
            'attachment; filename="faxiao-export-%s.json"' % user["id"][:12])
        return response

    @app.post("/api/account/delete")
    def account_delete():
        """注销账号：需密码二次确认，删除该账户名下的全部数据（不可恢复）。"""
        user = require_user()
        if not _auth_rate_ok():
            abort(429, "尝试过于频繁，请稍后再试")
        data = request.get_json(force=True, silent=True) or {}
        if str(data.get("confirm") or "") != "DELETE":
            abort(400, "请输入 DELETE 确认注销")
        password = str(data.get("password") or "")
        identity = user_identity(user)
        with database.connect() as db:
            row = db.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
            if not row or not check_password_hash(row["password_hash"], password):
                abort(403, "密码不正确")
            if user["is_admin"]:
                other_admins = db.execute(
                    "SELECT COUNT(*) AS n FROM users WHERE is_admin=1 AND id<>?",
                    (user["id"],)).fetchone()["n"]
                if not other_admins:
                    abort(409, "系统至少需要保留一名管理员，请先转移管理员权限")
            conversation_ids = [r["id"] for r in db.execute(
                "SELECT id FROM conversations WHERE owner_id=?", (identity,)).fetchall()]
            if conversation_ids:
                marks = ",".join("?" * len(conversation_ids))
                db.execute(f"DELETE FROM messages WHERE conversation_id IN ({marks})",
                           conversation_ids)
                db.execute(f"DELETE FROM conversations WHERE id IN ({marks})",
                           conversation_ids)
            db.execute("DELETE FROM court_sessions WHERE owner_id=?", (identity,))
            db.execute("DELETE FROM matters WHERE owner_id=?", (identity,))
            db.execute("DELETE FROM knowledge_points WHERE owner_id=?", (identity,))
            db.execute("DELETE FROM pet_progress WHERE client_id=?", (identity,))
            db.execute("DELETE FROM pet_memories WHERE client_id=?", (identity,))
            db.execute("DELETE FROM pet_reward_events WHERE client_id=?", (identity,))
            db.execute("DELETE FROM answer_feedback WHERE user_id=?", (user["id"],))
            db.execute("DELETE FROM events WHERE user_id=?", (user["id"],))
            db.execute("DELETE FROM users WHERE id=?", (user["id"],))  # 会话级联删除
        LOG.info("用户注销账号 · %s", user["username"])
        response = jsonify({"ok": True})
        response.delete_cookie(AUTH_COOKIE, path="/")
        return response

    # ------------------------------------------------------------------
    # 诊断：设置与日志（全局开关，仅管理员）
    # ------------------------------------------------------------------
    @app.get("/api/settings")
    def get_settings():
        require_admin()
        with database.connect() as db:
            enabled = _load_settings(db)
        return jsonify({"features": {
            "vector": {"enabled": enabled["vector"] and embedder.configured,
                       "configured": embedder.configured,
                       "model": embedder.model,
                       "note": "" if embedder.configured else "未配置 LAW_EMBED_BASE_URL，当前为关键词检索"},
            "jev": {"enabled": enabled["jev"] and jev_configured(),
                    "configured": jev_configured(),
                    "model": "jev-latest",
                    "note": "" if jev_configured() else "未配置 TYPESAFE_API_KEY，门控未生效"},
            "pkulaw": {"enabled": enabled["pkulaw"] and pkulaw.configured,
                       "configured": pkulaw.configured,
                       "model": f"语义检索 · 每次取 {pkulaw.size} 条",
                       "note": "" if pkulaw.configured else "未配置 LAW_PKULAW_TOKEN，在线检索停用"},
        }})

    @app.post("/api/settings")
    def update_settings():
        require_admin()
        data = request.get_json(force=True, silent=True) or {}
        updates = {key: bool(data[key]) for key in SETTING_KEYS if key in data}
        if not updates:
            abort(400, "没有可更新的设置项")
        with database.connect() as db:
            for key, value in updates.items():
                db.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (key, "1" if value else "0"))
            enabled = _load_settings(db)
        return jsonify({"ok": True, "features": {
            "vector": enabled["vector"], "jev": enabled["jev"], "pkulaw": enabled["pkulaw"]}})

    @app.get("/api/logs")
    def recent_logs():
        require_admin()
        # 优先读持久化日志（7 天窗口内最近 500 条）；刚启动未落库时回退内存环形
        try:
            with database.connect() as db:
                rows = db.execute(
                    "SELECT time, level, name, message FROM app_logs"
                    " WHERE time >= datetime('now', '-7 days')"
                    " ORDER BY id DESC LIMIT 500").fetchall()
        except sqlite3.Error:
            rows = []
        if rows:
            logs = [{"time": (row["time"] or "")[:16].replace("T", " "),
                     "level": row["level"], "name": row["name"],
                     "message": row["message"]} for row in rows]
        else:
            logs = list(reversed(_RING_LOG.records))
        return jsonify({"logs": logs})

    # ------------------------------------------------------------------
    # 知识库
    # ------------------------------------------------------------------
    chunk_cache: list[dict] | None = None
    chunk_cache_lock = Lock()

    def load_chunks() -> list[dict]:
        """Load and decode the corpus once per worker; uploads invalidate it."""
        nonlocal chunk_cache
        if chunk_cache is not None:
            return chunk_cache
        with chunk_cache_lock:
            if chunk_cache is not None:
                return chunk_cache
            chunk_cache = _load_chunks()
        return chunk_cache

    def _load_chunks() -> list[dict]:
        with database.connect() as db:
            rows = db.execute(
                "SELECT c.*, s.title AS source_title, s.meta AS source_meta,"
                " s.created_at AS source_indexed_at FROM chunks c "
                "JOIN sources s ON s.id=c.source_id ORDER BY c.source_id, c.ordinal"
            ).fetchall()
        chunks = []
        for row in rows:
            chunk = dict(row)
            chunk["embedding"] = json.loads(chunk["embedding"]) if chunk["embedding"] else None
            chunks.append(chunk)
        return chunks

    def invalidate_chunk_cache() -> None:
        nonlocal chunk_cache
        with chunk_cache_lock:
            chunk_cache = None

    def fts_lookup(word_list: list[str]) -> list[int]:
        if not word_list:
            return []
        match = " OR ".join('"' + word.replace('"', '""') + '"' for word in word_list)
        sql = ("SELECT c.id FROM chunks_fts JOIN chunks c ON c.id=chunks_fts.rowid "
               "WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts) LIMIT 24")
        try:
            with database.connect() as db:
                return [row[0] for row in db.execute(sql, (match,))]
        except sqlite3.OperationalError:
            LOG.warning("FTS 查询不可用，退回词法通道")
            return []

    @app.get("/api/kb")
    def kb_list():
        with database.connect() as db:
            rows = db.execute("SELECT id,title,filename,chunk_count,created_at,meta FROM sources"
                              " ORDER BY created_at").fetchall()
        return jsonify({"sources": [dict(row) | {
                            "validity": build_validity(row["meta"], indexed_at=row["created_at"])}
                            for row in rows],
                        "embed_configured": embedder.configured})

    @app.get("/api/kb/<source_id>")
    def kb_detail(source_id):
        with database.connect() as db:
            src = db.execute("SELECT id,title,chunk_count,created_at,meta FROM sources"
                             " WHERE id=?", (source_id,)).fetchone()
            if src is None:
                abort(404, "资料不存在")
            rows = db.execute("SELECT ordinal,section,text FROM chunks"
                              " WHERE source_id=? ORDER BY ordinal", (source_id,)).fetchall()
        return jsonify({"source": dict(src) | {
                            "validity": build_validity(src["meta"], indexed_at=src["created_at"])},
                        "chunks": [dict(row) for row in rows]})

    @app.post("/api/kb")
    def kb_upload():
        require_admin()  # 知识库写入影响全体用户并消耗向量化额度
        file = request.files.get("file")
        if file is None:
            abort(400, "缺少上传文件")
        filename = file.filename or "upload.md"
        suffix = Path(filename).suffix.lower()
        if suffix not in FORMATS:
            abort(400, "仅支持 Markdown、TXT 或 DOCX")
        title = (request.form.get("title") or Path(filename).stem).strip()[:120]
        with database.connect() as db:
            if db.execute("SELECT 1 FROM sources WHERE title=?", (title,)).fetchone():
                abort(409, "同名资料已存在于知识库")
        path = uploads_dir / f"{new_id()}{suffix}"
        file.save(path)
        try:
            summary = index_document(database, embedder, path, filename, title)
        except ValueError as exc:
            path.unlink(missing_ok=True)
            abort(400, str(exc))
        invalidate_chunk_cache()
        return jsonify(summary), 201

    # ------------------------------------------------------------------
    # 法律问答
    # ------------------------------------------------------------------
    def request_identity(data) -> str:
        request_id = text_value(data, "request_id", limit=128)
        if not request_id:
            return new_id()
        if len(request_id) < 8 or not re.fullmatch(r"[A-Za-z0-9._:-]+", request_id):
            abort(400, "请求标识格式无效")
        return request_id

    # ------------------------------------------------------------------
    # 獬豸桌宠：成长进度（按完成问答/庭审次数积累）
    # ------------------------------------------------------------------
    PET_STAGES = (
        {"key": "cub", "name": "幼獬", "need": 0, "title": "初识人间，蹒跚学步",
         "appearance": "幼角初生，浅色鬃毛"},
        {"key": "dawn", "name": "启蒙", "need": 30, "title": "开始辨认是非曲直",
         "appearance": "独角渐长，步态更轻快"},
        {"key": "keen", "name": "明辨", "need": 100, "title": "目光如炬，善恶分明",
         "appearance": "额角更挺拔，目光更灵动"},
        {"key": "just", "name": "执正", "need": 250, "title": "以角触不直，仗义执言",
         "appearance": "周身显现金色轮廓"},
        {"key": "sage", "name": "神判", "need": 500, "title": "明察秋毫，公正无私",
         "appearance": "鬃毛更丰盛，金辉更明亮"},
        {"key": "luck", "name": "祥瑞", "need": 1000, "title": "德刑昭明，天下大安",
         "appearance": "祥瑞金辉环绕全身"},
    )
    PET_GAINS = {"qa": 2, "court": 10, "knowledge": 6}

    def pet_knowledge_counts(db, identity: str) -> dict:
        """知识点掌握统计：已掌握 / 待复习（驱动獬豸的学习导航角色）。"""
        rows = db.execute(
            "SELECT status, COUNT(*) AS n FROM knowledge_points"
            " WHERE owner_id=? GROUP BY status", (identity,)).fetchall()
        counts = {row["status"]: row["n"] for row in rows}
        return {"mastered": counts.get("mastered", 0), "review": counts.get("review", 0)}

    def pet_state(row, client_id: str = "") -> dict:
        exp = row["exp"] if row else 0
        index = 0
        for i, stage in enumerate(PET_STAGES):
            if exp >= stage["need"]:
                index = i
        stage, nxt = PET_STAGES[index], (PET_STAGES[index + 1]
                                         if index + 1 < len(PET_STAGES) else None)
        span = (nxt["need"] - stage["need"]) if nxt else 1
        state = {
            "exp": exp,
            "qa_count": row["qa_count"] if row else 0,
            "court_count": row["court_count"] if row else 0,
            "stage": stage["key"], "stage_index": index,
            "stage_name": stage["name"], "stage_title": stage["title"],
            "stage_appearance": stage["appearance"],
            "next_stage_name": nxt["name"] if nxt else "",
            "next_need": max(nxt["need"] - exp, 0) if nxt else 0,
            "progress": min(int((exp - stage["need"]) * 100 / span), 100),
            "stages": [{"key": s["key"], "name": s["name"], "need": s["need"]}
                       for s in PET_STAGES],
        }
        if client_id:
            with database.connect() as db:
                state.update(load_pet_memories(db, client_id))
                state["recent_rewards"] = load_pet_rewards(db, client_id)
                state["knowledge"] = pet_knowledge_counts(db, client_id)
        return state

    def pet_tick(client_id: str, kind: str, event_id: str) -> dict:
        """按唯一业务事件累加经验；同一回答或庭审重试不会重复奖励。"""
        gain = PET_GAINS.get(kind)
        if not gain or not event_id:
            state = pet_state(None, client_id)
            state["gained"] = 0
            return state
        with database.connect() as db:
            inserted = apply_pet_reward(db, client_id, kind, gain, event_id)
            row = db.execute("SELECT * FROM pet_progress WHERE client_id=?",
                             (client_id,)).fetchone()
        state = pet_state(row, client_id)
        state["gained"] = gain if inserted else 0
        return state

    def pet_remember(client_id: str, event_id: str,
                     question: str, answer: str) -> bool:
        """用户主动开启后异步蒸馏记忆；有界队列不阻塞主问答链路。"""
        def work():
            content = pet_memory_content(question, answer, qa_llm.complete)
            try:
                with database.connect() as db:
                    inserted = db.execute(
                        "INSERT OR IGNORE INTO pet_memories"
                        " (client_id,content,source_event_id,created_at) VALUES (?,?,?,?)",
                        (client_id, content, event_id, now_iso())).rowcount == 1
                    if inserted:
                        pet_forget_old(db, client_id)
            except sqlite3.Error:
                LOG.warning("獬豸记忆写入失败", exc_info=True)
        return submit_pet_memory(work)

    @app.get("/api/pet")
    def pet_progress_api():
        identity = user_identity(require_user())
        with database.connect() as db:
            row = db.execute("SELECT * FROM pet_progress WHERE client_id=?",
                             (identity,)).fetchone()
        return jsonify(pet_state(row, identity))

    @app.delete("/api/pet/memories")
    def pet_memories_delete_api():
        identity = user_identity(require_user())
        with database.connect() as db:
            deleted = db.execute("DELETE FROM pet_memories WHERE client_id=?",
                                 (identity,)).rowcount
        return jsonify({"deleted": deleted})

    @app.delete("/api/pet/memories/<int:memory_id>")
    def pet_memory_delete_api(memory_id: int):
        identity = user_identity(require_user())
        with database.connect() as db:
            deleted = db.execute(
                "DELETE FROM pet_memories WHERE id=? AND client_id=?",
                (memory_id, identity)).rowcount
        return jsonify({"deleted": deleted})

    # 会话分类白名单（侧栏分组过滤用）
    CONVERSATION_CATEGORIES = ("劳动", "合同", "消费", "侵权", "婚姻家庭", "刑事", "其他")

    @app.get("/api/conversations")
    def conversation_list():
        identity = user_identity(require_user())
        with database.connect() as db:
            rows = db.execute(
                "SELECT c.id,c.title,c.pinned,c.category,c.created_at,"
                " COALESCE((SELECT MAX(m.created_at) FROM messages m"
                " WHERE m.conversation_id=c.id),c.created_at) AS updated_at,"
                " COALESCE((SELECT m.content FROM messages m"
                " WHERE m.conversation_id=c.id ORDER BY m.created_at DESC LIMIT 1),'') AS preview"
                " FROM conversations c WHERE c.owner_id=?"
                " AND EXISTS(SELECT 1 FROM messages m WHERE m.conversation_id=c.id)"
                " ORDER BY c.pinned DESC, updated_at DESC LIMIT 60",
                (identity,),
            ).fetchall()
        return jsonify({"conversations": [dict(row) for row in rows]})

    @app.get("/api/conversations/<conversation_id>")
    def conversation_detail(conversation_id):
        user = require_user()
        identity = user_identity(user)
        with database.connect() as db:
            row = db.execute("SELECT id,title FROM conversations WHERE id=? AND owner_id=?",
                             (conversation_id, identity)).fetchone()
            if not row:
                return jsonify({"conversation": None})
            messages = db.execute("SELECT * FROM messages WHERE conversation_id=?"
                                  " ORDER BY created_at", (conversation_id,)).fetchall()
            # 本用户在当前会话消息上的反馈状态（历史加载时回显）
            ratings = {feedback["message_id"]: feedback["rating"]
                       for feedback in db.execute(
                           "SELECT f.message_id, f.rating FROM answer_feedback f"
                           " JOIN messages m ON m.id=f.message_id"
                           " WHERE m.conversation_id=? AND f.user_id=?",
                           (conversation_id, user["id"])).fetchall()}
        rendered = []
        for message in messages:
            item = public_message(message)
            if item["role"] == "assistant" and item["id"] in ratings:
                item["feedback"] = ratings[item["id"]]
            rendered.append(item)
        with database.connect() as db:
            context = compaction.estimate_context_state(db, conversation_id)
        return jsonify({"conversation": {"id": row["id"], "title": row["title"]},
                        "messages": rendered, "context": context})

    @app.delete("/api/conversations/<conversation_id>")
    def conversation_delete(conversation_id):
        identity = user_identity(require_user())
        with database.connect() as db:
            deleted = db.execute(
                "DELETE FROM conversations WHERE id=? AND owner_id=?",
                (conversation_id, identity),
            ).rowcount
        return jsonify({"deleted": deleted})

    @app.patch("/api/conversations/<conversation_id>")
    def conversation_rename(conversation_id):
        identity = user_identity(require_user())
        data = request.get_json(force=True, silent=True) or {}
        title = text_value(data, "title", limit=60)
        category = text_value(data, "category", limit=16)
        if category and category not in CONVERSATION_CATEGORIES:
            abort(400, "无效的会话分类")
        updates, params = [], []
        if "title" in data:
            if not 1 <= len(title) <= 60:
                abort(400, "标题需为 1-60 字")
            updates.append("title=?")
            params.append(title)
        if "category" in data:
            updates.append("category=?")
            params.append(category)
        if not updates:
            abort(400, "没有可更新的字段")
        params.extend([conversation_id, identity])
        with database.connect() as db:
            updated = db.execute(
                f"UPDATE conversations SET {','.join(updates)} WHERE id=? AND owner_id=?",
                params).rowcount
        if not updated:
            return jsonify({"updated": 0})
        return jsonify({"updated": 1, "title": title or None, "category": category or None})

    @app.post("/api/conversations/<conversation_id>/pin")
    def conversation_pin(conversation_id):
        identity = user_identity(require_user())
        data = request.get_json(force=True, silent=True) or {}
        pinned = 1 if data.get("pinned") is True else 0
        with database.connect() as db:
            updated = db.execute(
                "UPDATE conversations SET pinned=? WHERE id=? AND owner_id=?",
                (pinned, conversation_id, identity)).rowcount
        return jsonify({"updated": updated, "pinned": bool(pinned)})

    @app.get("/api/conversations/<conversation_id>/export")
    def conversation_export(conversation_id):
        """把一次对话导出为 Markdown 文件（事项归档/线下留存）。"""
        identity = user_identity(require_user())
        with database.connect() as db:
            row = db.execute("SELECT id,title,created_at FROM conversations"
                             " WHERE id=? AND owner_id=?",
                             (conversation_id, identity)).fetchone()
            if not row:
                abort(404, "对话不存在")
            messages = db.execute("SELECT role,content,payload,created_at FROM messages"
                                  " WHERE conversation_id=? ORDER BY created_at",
                                  (conversation_id,)).fetchall()
        lines = [f"# {row['title']}", "",
                 f"> 由法晓导出 · 会话建立于 {row['created_at'][:19].replace('T', ' ')}", ""]
        for message in messages:
            speaker = "问" if message["role"] == "user" else "法晓"
            lines.append(f"## {speaker} · {message['created_at'][:19].replace('T', ' ')}")
            lines.append("")
            lines.append(message["content"])
            if message["role"] == "assistant":
                try:
                    citations = json.loads(message["payload"] or "{}").get("citations") or []
                except ValueError:
                    citations = []
                for citation in citations:
                    section = " / ".join(part for part in
                                         (citation.get("source"), citation.get("article")) if part)
                    lines.append(f"- 依据：{section or citation.get('label', '')}")
            lines.append("")
        lines.append("---")
        lines.append("本内容仅为一般性法律信息，不构成法律意见。")
        markdown = "\n".join(lines)
        safe_name = re.sub(r"[^\w一-鿿-]+", "_", row["title"])[:40] or "conversation"
        response = Response(markdown, mimetype="text/markdown; charset=utf-8")
        response.headers["Content-Disposition"] = (
            f'attachment; filename="{safe_name}.md"')
        return response

    @app.post("/api/conversations/<conversation_id>/intake")
    def conversation_intake(conversation_id):
        """把多轮对话蒸馏成工作台采集表单；用户在表单确认后才生成报告。"""
        identity = user_identity(require_user())
        if not qa_llm.configured:
            abort(503, "智能服务暂不可用，请稍后再试")
        with database.connect() as db:
            row = db.execute("SELECT id FROM conversations WHERE id=? AND owner_id=?",
                             (conversation_id, identity)).fetchone()
            if not row:
                abort(404, "对话不存在")
            messages = db.execute("SELECT role,content FROM messages"
                                  " WHERE conversation_id=? ORDER BY created_at",
                                  (conversation_id,)).fetchall()
        try:
            raw = qa_llm.complete(matter_module.build_distill_messages(
                [dict(item) for item in messages]), temperature=0.1, max_tokens=1500)
            intake = matter_module.parse_distilled_intake(raw)
        except (LLMError, ValueError):
            abort(503, "案情整理暂时失败，请稍后重试或手动填写")
        if not intake.get("what") or not intake.get("goal"):
            abort(422, "这段对话还不足以整理出案情，请在工作台手动填写")
        return jsonify({"intake": intake})

    # ------------------------------------------------------------------
    # 回答反馈：每条回答「有帮助 / 没帮助」；没帮助时可选原因与补充说明
    # ------------------------------------------------------------------
    FEEDBACK_REASONS = frozenset({
        "inaccurate",    # 内容不准确
        "outdated",      # 依据过时
        "irrelevant",    # 答非所问
        "unclear",       # 看不懂
        "verbose",       # 太冗长
        "other",
    })

    @app.post("/api/feedback")
    def feedback_submit():
        user = require_user()
        data = request.get_json(force=True, silent=True) or {}
        message_id = text_value(data, "message_id", limit=64)
        rating = text_value(data, "rating", limit=16)
        reason = text_value(data, "reason", limit=32)
        comment = text_value(data, "comment", limit=500)
        if rating not in ("helpful", "unhelpful"):
            abort(400, "无效的反馈类型")
        if reason and reason not in FEEDBACK_REASONS:
            abort(400, "无效的反馈原因")
        if rating == "unhelpful" and not reason:
            reason = "other"
        with database.connect() as db:
            found = db.execute(
                "SELECT m.id FROM messages m JOIN conversations c ON c.id=m.conversation_id"
                " WHERE m.id=? AND m.role='assistant' AND c.owner_id=?",
                (message_id, user_identity(user))).fetchone()
            if not found:
                abort(404, "回答不存在或无权评价")
            # 同一条回答可改判：upsert 覆盖此前的反馈
            db.execute(
                "INSERT INTO answer_feedback (message_id,user_id,rating,reason,comment,created_at)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(user_id,message_id) DO UPDATE SET"
                " rating=excluded.rating, reason=excluded.reason,"
                " comment=excluded.comment, created_at=excluded.created_at",
                (message_id, user["id"], rating, reason, comment, now_iso()))
        return jsonify({"ok": True})

    @app.get("/api/feedback")
    def feedback_list():
        """管理员查看最近反馈（带对应问答片段），用于发现答错/过时等问题。"""
        require_admin()
        with database.connect() as db:
            rows = db.execute(
                "SELECT f.rating, f.reason, f.comment, f.created_at,"
                " m.content AS answer,"
                " (SELECT q.content FROM messages q WHERE q.conversation_id=m.conversation_id"
                "  AND q.role='user' AND q.created_at<=m.created_at"
                "  ORDER BY q.created_at DESC LIMIT 1) AS question"
                " FROM answer_feedback f LEFT JOIN messages m ON m.id=f.message_id"
                " ORDER BY f.id DESC LIMIT 100").fetchall()
            stats = {row["rating"]: row["n"] for row in db.execute(
                "SELECT rating, COUNT(*) AS n FROM answer_feedback GROUP BY rating")}
            reasons = {row["reason"]: row["n"] for row in db.execute(
                "SELECT reason, COUNT(*) AS n FROM answer_feedback"
                " WHERE reason<>'' GROUP BY reason ORDER BY n DESC")}
        recent = [{**dict(row), "answer": (row["answer"] or "")[:400],
                   "question": (row["question"] or "")[:200]} for row in rows]
        return jsonify({"recent": recent, "stats": stats, "reasons": reasons})

    # ------------------------------------------------------------------
    # 产品事件埋点：登录用户的关键行为事件（白名单 + 属性裁剪，不含问题内容）
    # ------------------------------------------------------------------
    EVENT_NAMES = frozenset({
        "qa_ask",             # 发起提问（区分新会话/追问）
        "answer_received",    # 收到回答（是否带依据、引用数）
        "citation_open",      # 展开法律原文/引用
        "feedback_submitted", # 提交回答反馈
        "court_case_open",    # 打开案例详情
        "court_start",        # 开始庭审（含角色）
        "court_complete",     # 完成评议
        "court_review",       # 查看复盘
        "module_switch",      # 跨模块切换（问答 ⇄ 法庭）
        "account_export",     # 导出自己的数据
        "matter_created",     # 工作台提交案情采集
        "matter_completed",   # 工作台生成分析报告
        "matter_review",      # 查看既有事项档案
        "matter_to_court",    # 从事项档案进入推荐庭审
        "knowledge_marked",   # 标记知识点（已掌握/待复习）
        "qa_to_court",        # 从问答回答进入推荐庭审
        "reasoning_scored",   # 评议提交说理并获得评分
        "learn_map_viewed",   # 查看学习地图
        "basics_viewed",       # 查看法律常识索引
        "basics_open_article", # 从索引卡片进入普法文章（含模块）
        "basics_article_viewed", # 阅读普法文章（含模块）
        "basics_ask_clicked",  # 从普法文章带问题进入问答（不含问题文本）
    })
    EVENT_MAX_BATCH = 20
    EVENT_SUMMARY_DAYS = 30

    def _clean_event_props(props) -> dict:
        """事件属性白名单化：只保留短字符串和数值，防止埋点变成自由文本入口。"""
        if not isinstance(props, dict):
            return {}
        cleaned = {}
        for key, value in list(props.items())[:12]:
            if not isinstance(key, str) or len(key) > 32:
                continue
            if isinstance(value, bool) or isinstance(value, (int, float)):
                cleaned[key] = value
            elif isinstance(value, str):
                cleaned[key] = value[:120]
        return cleaned

    @app.post("/api/events")
    def events_submit():
        user = require_user()
        data = request.get_json(force=True, silent=True) or {}
        events = data.get("events")
        if not isinstance(events, list) or not events:
            abort(400, "缺少事件数据")
        rows = []
        for item in events[:EVENT_MAX_BATCH]:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if name not in EVENT_NAMES:
                continue
            rows.append((user["id"], name,
                         json.dumps(_clean_event_props(item.get("props")), ensure_ascii=False),
                         now_iso()))
        if not rows:
            return jsonify({"stored": 0})
        with database.connect() as db:
            db.executemany("INSERT INTO events (user_id,name,props,created_at) VALUES (?,?,?,?)",
                           rows)
        return jsonify({"stored": len(rows)})

    @app.get("/api/events/summary")
    def events_summary():
        """管理员查看近 30 天事件统计（次数 + 独立用户数）。"""
        require_admin()
        since = ((datetime.now(timezone.utc) - timedelta(days=EVENT_SUMMARY_DAYS))
                 .strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z")
        with database.connect() as db:
            rows = db.execute(
                "SELECT name, COUNT(*) AS count, COUNT(DISTINCT user_id) AS users"
                " FROM events WHERE created_at>=? GROUP BY name ORDER BY count DESC",
                (since,)).fetchall()
        return jsonify({"days": EVENT_SUMMARY_DAYS, "events": [dict(row) for row in rows]})

    # ------------------------------------------------------------------
    # 错误日志收集：AI 回答失败/中断时用户主动上报，单独存储供优化
    # ------------------------------------------------------------------
    ERROR_KINDS = ("qa_error", "stream_error")

    @app.post("/api/error-report")
    def submit_error_report():
        if not _auth_rate_ok():
            abort(429, "上报太频繁，请稍后再试")
        data = request.get_json(force=True, silent=True) or {}
        kind = (data.get("kind") or "qa_error").strip()
        if kind not in ERROR_KINDS:
            abort(400, "未知的错误类型")
        question = data.get("question")
        error = data.get("error")
        context = data.get("context")
        question = question.strip()[:2000] if isinstance(question, str) else ""
        error = error.strip()[:1000] if isinstance(error, str) else ""
        if not error:
            abort(400, "错误信息不能为空")
        if not isinstance(context, dict):
            context = {}
        user = current_user()
        with database.connect() as db:
            db.execute(
                "INSERT INTO error_reports (user_id, kind, question, error,"
                " context, created_at) VALUES (?,?,?,?,?,?)",
                (user_identity(user) if user else "", kind, question, error,
                 json.dumps({key: str(value)[:120] for key, value in
                             list(context.items())[:12]}, ensure_ascii=False),
                 now_iso()))
        LOG.info("收到错误上报 · kind=%s · user=%s", kind,
                 user_identity(user) if user else "anonymous")
        return jsonify({"ok": True})

    @app.get("/api/error-reports")
    def list_error_reports():
        require_admin()
        with database.connect() as db:
            rows = db.execute(
                "SELECT id, user_id, kind, question, error, context, created_at"
                " FROM error_reports ORDER BY id DESC LIMIT 200").fetchall()
        return jsonify({"reports": [
            {**dict(row), "context": json.loads(row["context"] or "{}")}
            for row in rows]})

    # ------------------------------------------------------------------
    # 法律问题工作台：结构化案情采集 → 事项档案（分析报告 + 推荐庭审）
    # ------------------------------------------------------------------
    def matter_public(row, *, with_result=True) -> dict:
        item = {
            "id": row["id"],
            "title": row["title"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "intake": json.loads(row["intake"] or "{}"),
        }
        if with_result:
            item["result"] = json.loads(row["result"] or "null")
            item["error"] = row["error"]
        return item

    def run_matter_analysis(matter_id: str, intake: dict):
        """检索 → 结构化分析 → 落库，SSE 返回进度与最终报告。"""

        def stream():
            yield sse({"type": "status", "text": "正在查找相关法律…"})
            with database.connect() as db:
                features = _load_settings(db)
            query = " ".join(part for part in (intake.get("what"),
                                               intake.get("goal"),
                                               intake.get("parties")) if part)
            retrieval = retrieve(query, load_chunks(), fts_lookup(terms(query)),
                                 embedder if features["vector"] else None,
                                 limit=6, use_gate=features["jev"])
            online_hits = (pkulaw.search(query)
                           if features["pkulaw"] and pkulaw.configured else [])
            evidence = qa.Evidence([*retrieval["hits"], *online_hits], query)
            for ref in evidence.refs:
                ref["validity"] = build_validity(
                    ref.get("source_meta") or "", timeliness=ref.get("timeliness") or "",
                    indexed_at=ref.get("source_indexed_at") or "")
            yield sse({"type": "status", "text": "正在生成分析报告…"})
            try:
                raw = qa_llm.complete(matter_module.build_matter_messages(intake, evidence.refs),
                                      temperature=0.15, max_tokens=3000)
                result = matter_module.parse_matter_result(raw, evidence.refs)
            except (LLMError, ValueError) as exc:
                with database.connect() as db:
                    db.execute("UPDATE matters SET status='failed', error=?, updated_at=?"
                               " WHERE id=?", (str(exc)[:300], now_iso(), matter_id))
                yield sse({"type": "error", "error": "报告生成失败，可稍后重试。"})
                return
            suggested = matter_module.match_suggested_cases(
                result["issue_type"], result["fact_summary"], intake.get("what"))
            with database.connect() as db:
                db.execute("UPDATE matters SET result=?, status='ready', error='', updated_at=?"
                           " WHERE id=?",
                           (json.dumps({"report": result, "suggested_cases": suggested},
                                       ensure_ascii=False), now_iso(), matter_id))
            yield sse({"type": "result", "matter_id": matter_id,
                       "report": result, "suggested_cases": suggested})

        return Response(stream_with_context(stream()), mimetype="text/event-stream")

    @app.post("/api/matters")
    def matter_create():
        user = user_identity(require_user())
        if not qa_llm.configured:
            abort(503, "智能服务暂不可用，请稍后再试")
        data = request.get_json(force=True, silent=True) or {}
        try:
            intake = matter_module.intake_from_request(data, text_value)
        except ValueError as exc:
            abort(400, str(exc))
        matter_id = new_id()
        title = (intake["what"][:24] + "…") if len(intake["what"]) > 24 else intake["what"]
        stamp = now_iso()
        with database.connect() as db:
            db.execute("INSERT INTO matters (id,owner_id,title,intake,result,status,created_at,updated_at)"
                       " VALUES (?,?,?,?,?,?,?,?)",
                       (matter_id, user, title, json.dumps(intake, ensure_ascii=False),
                        "", "generating", stamp, stamp))
        return run_matter_analysis(matter_id, intake)

    @app.get("/api/matters")
    def matter_list():
        identity = user_identity(require_user())
        with database.connect() as db:
            rows = db.execute("SELECT id,title,status,created_at,updated_at,intake"
                              " FROM matters WHERE owner_id=?"
                              " ORDER BY updated_at DESC LIMIT 50",
                              (identity,)).fetchall()
        return jsonify({"matters": [matter_public(row, with_result=False)
                                    for row in rows]})

    @app.get("/api/matters/<matter_id>")
    def matter_detail(matter_id):
        identity = user_identity(require_user())
        with database.connect() as db:
            row = db.execute("SELECT * FROM matters WHERE id=? AND owner_id=?",
                             (matter_id, identity)).fetchone()
        if not row:
            abort(404, "事项不存在")
        return jsonify(matter_public(row))

    @app.delete("/api/matters/<matter_id>")
    def matter_delete(matter_id):
        identity = user_identity(require_user())
        with database.connect() as db:
            deleted = db.execute("DELETE FROM matters WHERE id=? AND owner_id=?",
                                 (matter_id, identity)).rowcount
        return jsonify({"deleted": deleted})

    @app.post("/api/matters/<matter_id>/regenerate")
    def matter_regenerate(matter_id):
        identity = user_identity(require_user())
        if not qa_llm.configured:
            abort(503, "智能服务暂不可用，请稍后再试")
        with database.connect() as db:
            row = db.execute("SELECT id,intake FROM matters WHERE id=? AND owner_id=?",
                             (matter_id, identity)).fetchone()
        if not row:
            abort(404, "事项不存在")
        intake = json.loads(row["intake"] or "{}")
        # 支持携带修改后的案情重新生成（不传则沿用原案情）
        data = request.get_json(force=True, silent=True) or {}
        if data:
            try:
                intake = matter_module.intake_from_request(data, text_value)
            except ValueError as exc:
                abort(400, str(exc))
            title = (intake["what"][:24] + "…") if len(intake["what"]) > 24 else intake["what"]
            with database.connect() as db:
                db.execute("UPDATE matters SET intake=?, title=?, status='generating',"
                           " error='', updated_at=? WHERE id=?",
                           (json.dumps(intake, ensure_ascii=False), title,
                            now_iso(), matter_id))
        else:
            with database.connect() as db:
                db.execute("UPDATE matters SET status='generating', error='', updated_at=?"
                           " WHERE id=?", (now_iso(), matter_id))
        return run_matter_analysis(matter_id, intake)

    # ------------------------------------------------------------------
    # 知识复习闭环：庭审涉及的法条 → 标记已掌握/待复习 → 獬豸学习统计
    # ------------------------------------------------------------------
    @app.get("/api/knowledge")
    def knowledge_list():
        identity = user_identity(require_user())
        with database.connect() as db:
            rows = db.execute(
                "SELECT id,article_ref,title,case_id,status,created_at,updated_at"
                " FROM knowledge_points WHERE owner_id=?"
                " ORDER BY updated_at DESC LIMIT 200", (identity,)).fetchall()
            counts = pet_knowledge_counts(db, identity)
        return jsonify({"points": [dict(row) for row in rows], "summary": counts})

    @app.post("/api/knowledge")
    def knowledge_mark():
        """标记一条法条为已掌握/待复习；首次掌握发放獬豸经验（按条文去重）。"""
        user = require_user()
        identity = user_identity(user)
        data = request.get_json(force=True, silent=True) or {}
        article_ref = text_value(data, "article_ref", limit=120)
        title = text_value(data, "title", limit=120)
        case_id = text_value(data, "case_id", limit=64)
        status = text_value(data, "status", limit=16)
        if not 2 <= len(article_ref) <= 120:
            abort(400, "条文标识需为 2-120 字")
        if case_id and case_id not in court_cases.CASES:
            abort(400, "无效的案例标识")
        stamp = now_iso()
        with database.connect() as db:
            if status == "":
                # 再次点击当前状态 = 清除标记
                removed = db.execute(
                    "DELETE FROM knowledge_points WHERE owner_id=? AND article_ref=?",
                    (identity, article_ref)).rowcount
                return jsonify({"ok": True, "removed": removed, "pet": None})
            if status not in ("mastered", "review"):
                abort(400, "无效的知识点状态")
            existing = db.execute(
                "SELECT id FROM knowledge_points WHERE owner_id=? AND article_ref=?",
                (identity, article_ref)).fetchone()
            if existing:
                db.execute("UPDATE knowledge_points SET status=?, title=?, case_id=?,"
                           " updated_at=? WHERE id=?",
                           (status, title or "", case_id, stamp, existing["id"]))
                inserted = False
            else:
                db.execute("INSERT INTO knowledge_points"
                           " (owner_id,article_ref,title,case_id,status,created_at,updated_at)"
                           " VALUES (?,?,?,?,?,?,?)",
                           (identity, article_ref, title, case_id, status, stamp, stamp))
                inserted = True
        pet = None
        if inserted and status == "mastered":
            # 同一条文反复切换状态只奖励一次：奖励按 article_ref 去重
            pet = pet_tick(identity, "knowledge", f"knowledge:{article_ref}")
        return jsonify({"ok": True, "first_time": inserted, "pet": pet})

    @app.delete("/api/knowledge/<int:point_id>")
    def knowledge_delete(point_id: int):
        identity = user_identity(require_user())
        with database.connect() as db:
            deleted = db.execute(
                "DELETE FROM knowledge_points WHERE id=? AND owner_id=?",
                (point_id, identity)).rowcount
        return jsonify({"deleted": deleted})

    # ------------------------------------------------------------------
    # 学习地图：知识点 / 事项档案 / 庭审记录 按主题聚合的学习导航
    # ------------------------------------------------------------------
    LEARN_THEMES = (
        {"key": "criminal", "name": "刑事法律", "keywords": ("刑法", "刑事诉讼", "防卫", "正当防卫")},
        {"key": "network", "name": "网络与诈骗防范", "keywords": ("网络", "诈骗", "帮信", "个人信息",
                                                    "数据", "诽谤", "转账", "银行卡")},
        {"key": "contract", "name": "合同与借贷", "keywords": ("合同", "借贷", "借款", "违约", "担保")},
        {"key": "labor", "name": "劳动就业", "keywords": ("劳动", "社保", "工伤", "工资")},
        {"key": "family", "name": "婚姻家庭与继承", "keywords": ("婚姻", "离婚", "继承", "收养", "监护")},
        {"key": "consumer", "name": "消费维权", "keywords": ("消费者", "消费", "食品安全", "产品")},
        {"key": "tort", "name": "侵权责任", "keywords": ("侵权", "损害赔偿", "名誉", "隐私")},
        {"key": "procedure", "name": "诉讼程序", "keywords": ("诉讼", "案由", "管辖", "证据规则")},
    )

    def _learn_theme_of(*texts: str) -> dict | None:
        haystack = " ".join(str(text or "") for text in texts)
        for theme in LEARN_THEMES:
            if any(keyword in haystack for keyword in theme["keywords"]):
                return theme
        return None

    @app.get("/api/learn/map")
    def learn_map():
        """当前账户的学习地图：主题掌握进度 + 案例轨道 + 学习建议。"""
        identity = user_identity(require_user())
        with database.connect() as db:
            points = [dict(row) for row in db.execute(
                "SELECT article_ref,title,case_id,status FROM knowledge_points"
                " WHERE owner_id=?", (identity,)).fetchall()]
            completed_cases = {row["case_id"] for row in db.execute(
                "SELECT DISTINCT case_id FROM court_sessions"
                " WHERE owner_id=? AND finished_at IS NOT NULL", (identity,)).fetchall()}
            matter_results = [row["result"] for row in db.execute(
                "SELECT result FROM matters WHERE owner_id=? AND status='ready'",
                (identity,)).fetchall()]
        themes: dict[str, dict] = {}
        fallback = {"key": "other", "name": "其他", "mastered": 0, "review": 0,
                    "matters": 0, "cases": [], "points": []}

        def theme_bucket(theme):
            return themes.setdefault(theme["key"], {**theme,
                                                    "mastered": 0, "review": 0,
                                                    "matters": 0, "cases": [], "points": []})

        for point in points:
            case = court_cases.CASES.get(point["case_id"]) if point["case_id"] else None
            # 条文号通常不含主题词，title（案例名/语义描述）参与匹配
            theme = (_learn_theme_of(case["theme"] if case else "",
                                     point["title"], point["article_ref"])
                     or fallback)
            bucket = theme_bucket(theme)
            bucket["mastered" if point["status"] == "mastered" else "review"] += 1
            bucket["points"].append({"article_ref": point["article_ref"],
                                     "status": point["status"]})
        for raw in matter_results:
            try:
                issue_type = (json.loads(raw or "null") or {}).get("report", {}).get("issue_type", "")
            except ValueError:
                continue
            theme = _learn_theme_of(issue_type) or fallback
            theme_bucket(theme)["matters"] += 1
        for case_id, case in court_cases.CASES.items():
            theme = _learn_theme_of(case["theme"], case["title"], case["charge"]) or fallback
            bucket = theme_bucket(theme)
            bucket["cases"].append({
                "case_id": case_id, "title": case["title"], "theme": case["theme"],
                "laws_count": len(case["laws"]),
                "completed": case_id in completed_cases,
            })
        # 只保留有内容或含案例轨道的主题；案例轨道按主题归位后排序展示
        ordered = []
        for bucket in list(themes.values()) + [fallback]:
            if bucket["mastered"] or bucket["review"] or bucket["matters"] or bucket["cases"]:
                if bucket not in ordered:
                    bucket["points"] = bucket["points"][:12]
                    ordered.append(bucket)
        ordered.sort(key=lambda item: (-(item["mastered"] + item["review"] + item["matters"]),
                                       item["key"]))
        return jsonify({
            "summary": {
                "mastered": sum(point["status"] == "mastered" for point in points),
                "review": sum(point["status"] == "review" for point in points),
                "matters": len(matter_results),
                "courts_done": len(completed_cases & set(court_cases.CASES)),
                "cases_total": len(court_cases.CASES),
            },
            "themes": ordered,
        })

    @app.post("/api/ask")
    def ask():
        data = request.get_json(force=True, silent=True) or {}
        question = text_value(data, "question", limit=MAX_QUESTION)
        conversation_id = text_value(data, "conversation_id", limit=128)
        request_id = request_identity(data)
        identity = user_identity(require_user())
        use_case_search = data.get("case_search") is True
        remember_pet = data.get("remember") is True
        use_web_search = data.get("web_search") is True
        qa_mode = text_value(data, "mode", limit=32) or "ordinary"
        if not 2 <= len(question) <= MAX_QUESTION:
            abort(400, "问题长度需在 2-2000 字之间")
        if not qa_llm.configured:
            abort(503, "智能服务暂不可用，请稍后再试")
        with database.connect() as db:
            if conversation_id:
                found = db.execute("SELECT id,owner_id FROM conversations WHERE id=?",
                                   (conversation_id,)).fetchone()
                if not found or found["owner_id"] not in ("", identity):
                    conversation_id = ""
                elif not found["owner_id"]:
                    db.execute("UPDATE conversations SET owner_id=? WHERE id=?",
                               (identity, conversation_id))
            if not conversation_id:
                conversation_id = new_id()
                db.execute("INSERT INTO conversations (id,title,owner_id,created_at)"
                           " VALUES (?,?,?,?)",
                           (conversation_id, question[:60], identity, now_iso()))
            # 对话压缩：摘要覆盖前的全部历史（时间正序），交给 compaction
            old = db.execute(
                "SELECT role,content FROM messages WHERE conversation_id=?"
                " ORDER BY created_at", (conversation_id,)).fetchall()
            context_state = compaction.build_conversation_context(
                db, conversation_id, old, qa_llm, now_iso)
        tail = context_state["tail"]
        summary = context_state["summary"]
        # 近期尾部全部筛入下一轮：近 12 个用户问题 + 近 6 条回答
        # （LLM 侧用于消解指代与延续话题，检索兜底并入追问检索词）。
        previous = [row["content"] for row in tail if row["role"] == "user"][-12:]
        recent_answers = [row["content"] for row in tail
                          if row["role"] == "assistant"][-6:]

        def stream():
            # 上下文条：本次组装后的摘要+尾部用量（含是否已压缩）
            yield sse({"type": "context", **context_state["stats"]})
            yield sse({"type": "status", "text": "正在查找相关法律…"})
            with database.connect() as db:
                features = _load_settings(db)
            chunks = load_chunks()

            def run_retrieve(query: str) -> dict:
                return retrieve(query, chunks, fts_lookup(terms(query)),
                                embedder if features["vector"] else None,
                                limit=6, use_gate=features["jev"])

            retrieval = run_retrieve(question)
            # 口语问题（如"欠钱不还怎么办"）原生词法/FTS 可能整题 0 命中：
            # 用口语→法条术语扩展后的查询兜底重试一次，仍不影响正常排序。
            if not retrieval["hits"]:
                expanded = rag.expand_query(question)
                if expanded != question:
                    retrieval = run_retrieve(expanded)
                    LOG.info("口语兜底检索命中 %d 段（扩展查询）", len(retrieval["hits"]))
            # 追问（如"我应该怎么做"）本身不含法律关键词，检索必然 0 命中：
            # 把本会话最近的问题与上一条回答并入检索词兜底，对齐正在聊的主题。
            if not retrieval["hits"] and previous:
                history_query = " ".join([*previous[-3:], recent_answers[-1][:200] if recent_answers else "", question])
                retrieval = run_retrieve(history_query)
                LOG.info("追问兜底检索命中 %d 段（并入历史对话）", len(retrieval["hits"]))
            online_hits = (pkulaw.search(question)
                           if features["pkulaw"] and pkulaw.configured else [])
            # 联网搜索：开启且已配置时搜索整句问题，结果作为带链接的在线证据
            web_hits = []
            if use_web_search and websearch.configured:
                yield sse({"type": "status", "text": "正在联网搜索…"})
                try:
                    for row in websearch.search(question, count=4):
                        web_hits.append({
                            "id": f"web:{row['url'] or row['snippet'][:48]}",
                            "source_title": f"联网搜索 · {row['site'] or '网络'}",
                            "section": row["title"] or "搜索摘要",
                            "ordinal": 0,
                            "text": "\n".join(part for part in (row["title"], row["snippet"]) if part),
                            "url": row["url"],
                            "timeliness": "",
                            # 联网搜索证据用 W 编号，与本地法条 C 编号区分
                            "label_prefix": "W",
                        })
                except WebSearchError as exc:
                    LOG.warning("联网搜索失败，已跳过：%s", exc)
                    yield sse({"type": "status", "text": "联网搜索失败，已跳过"})
            online_hits = [*online_hits, *web_hits]
            case_hits = []
            case_status = ""
            if use_case_search:
                yield sse({"type": "status", "text": "正在检索课程案例…"})
                try:
                    case_hits = case_reference_hits(case_search, question)
                    case_status = "已检索课程案例" if case_hits else "课程案例库未返回候选"
                except CaseSearchError as exc:
                    case_status = str(exc)
                except Exception as exc:
                    LOG.warning("问答案例检索失败 · %s", type(exc).__name__)
                    case_status = "课程案例库暂不可用"
                yield sse({"type": "status", "text": case_status})
            backend = retrieval["backend"] + ("+pkulaw" if online_hits else "")
            if case_hits:
                backend += "+cases"
            LOG.info("问答检索 · 本地 %d 段 · 在线 %d 段 · backend=%s",
                     len(retrieval["hits"]), len(online_hits), backend)
            # 检索 0 命中不再拒答：面向普通用户仍生成完整回答
            # （系统提示会要求标注"基于一般法律知识、无条文依据"），grounded=False。
            evidence = qa.Evidence([*retrieval["hits"], *online_hits, *case_hits], question)
            messages = qa.build_messages(question, evidence, previous, recent_answers,
                                         conversation_summary=summary, mode=qa_mode)
            yield sse({"type": "status", "text": "正在生成回答…", "backend": backend})
            buffer = []
            try:
                for kind, piece in qa_llm.stream(messages, temperature=0.15, max_tokens=None, thinking=False):
                    if kind == "delta":
                        buffer.append(piece)
                        yield sse({"type": "delta", "text": piece})
            except LLMError as exc:
                yield sse({"type": "error", "error": str(exc)})
                return
            result = qa.sanitize_citations("".join(buffer), evidence.valid_labels)
            if not result["content"]:
                yield sse({"type": "error", "error": "模型输出无有效正文，请重试。"})
                return
            citations = [ref for ref in evidence.refs if ref["label"] in set(result["used"])]
            for ref in citations:
                ref["validity"] = build_validity(
                    ref.get("source_meta") or "", timeliness=ref.get("timeliness") or "",
                    indexed_at=ref.get("source_indexed_at") or "")
            if not retrieval["hits"] and not online_hits:
                notice = ("本次未检索到可直接引用的条文，回答基于一般法律知识生成，"
                          "请以官方发布文本为准；不构成法律意见。")
            elif web_hits:
                notice = ("回答参考本地知识库与联网搜索结果（搜索条目附原文链接，"
                          "网络内容未经核实，请自行甄别）；均以官方发布文本为准；不构成法律意见。")
            elif online_hits:
                notice = ("回答参考本地知识库与北大法宝在线检索（在线条目附原文链接）；"
                          "均以官方发布文本为准；不构成法律意见。")
            else:
                notice = "回答仅参考本次检索到的知识库片段，以官方发布文本为准；不构成法律意见。"
            if result["removed"]:
                notice = f"已移除 {result['removed']} 处无效引用。" + notice
            elif not result["used"]:
                notice = "本次回答未携带引用标注，请注意核对原文。" + notice
            if case_status:
                notice += f" {case_status}。裁判文书用于类案比较，法律适用须另行核对。"
            with database.connect() as db:
                user_message_id, assistant_message_id = new_id(), new_id()
                db.execute("INSERT INTO messages (id,conversation_id,role,content,payload,created_at)"
                           " VALUES (?,?,?,?,?,?)",
                           (user_message_id, conversation_id, "user", question, "{}", now_iso()))
                db.execute("INSERT INTO messages (id,conversation_id,role,content,payload,created_at)"
                           " VALUES (?,?,?,?,?,?)",
                           (assistant_message_id, conversation_id, "assistant", result["content"],
                            json.dumps({"citations": citations,
                                        "backend": backend,
                                        "grounded": bool(result["used"]),
                                        "notice": notice}, ensure_ascii=False),
                            now_iso()))
            pet = None
            if result["used"]:
                reward_event_id = f"qa:{request_id}"
                pet = pet_tick(identity, "qa", reward_event_id)
                if remember_pet and pet["gained"]:
                    pet_remember(identity, reward_event_id,
                                 question, result["content"])
            yield sse({"type": "result", "message_id": assistant_message_id,
                       "content": result["content"], "citations": citations,
                       "grounded": bool(result["used"]), "notice": notice,
                       "backend": backend, "conversation_id": conversation_id, "pet": pet})

        return Response(stream_with_context(stream()), mimetype="text/event-stream")

    # ------------------------------------------------------------------
    # 模拟法庭
    # ------------------------------------------------------------------
    def court_engine_mode() -> str:
        """LAW_COURT_ENGINE=legacy 强制旧引擎；默认 langgraph（可用时）。"""
        flag = (os.getenv("LAW_COURT_ENGINE") or "").strip().lower()
        if flag in ("legacy", "0", "false"):
            return "legacy"
        return "langgraph" if LANGGRAPH_AVAILABLE else "legacy"

    def save_court_session(session_id: str, case_id: str, engine: TrialEngine,
                           *, next_stage: str = "", checkpoint: dict | None = None,
                           owner: str = ""):
        """庭审状态落库：transcript + 引擎状态（检查点续跑用）。"""
        state = engine.export_state()
        state["next_stage"] = next_stage
        state["checkpoint"] = checkpoint
        with database.connect() as db:
            db.execute(
                "INSERT INTO court_sessions (id,case_id,owner_id,transcript,state,created_at)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET transcript=excluded.transcript,"
                " state=excluded.state",
                (session_id, case_id, owner,
                 json.dumps(engine.transcript, ensure_ascii=False),
                 json.dumps(state, ensure_ascii=False), now_iso()))

    def restore_engine(row) -> TrialEngine:
        case = court_cases.CASES.get(row["case_id"])
        if not case:
            abort(404, "案例不存在")
        engine = TrialEngine(case, court_llm)
        engine.transcript = json.loads(row["transcript"] or "[]")
        engine.load_state(json.loads(row["state"] or "null"))
        return engine

    @app.get("/api/court/cases")
    def court_case_list():
        items = [{key: case[key] for key in
                  ("id", "title", "subtitle", "theme", "duration", "charge", "disclaimer",
                   "entry_note", "learning_goal")}
                 | {"has_video": court_cases.video_path(case) is not None}
                 for case in court_cases.CASES.values()]
        return jsonify({"cases": items})

    @app.get("/api/court/cases/<case_id>")
    def court_case_detail(case_id):
        case = court_cases.CASES.get(case_id)
        if not case:
            abort(404, "案例不存在")
        view = court_cases.public_case(case)
        view["has_video"] = court_cases.video_path(case) is not None
        return jsonify(view)

    @app.post("/api/court/suggest")
    def court_suggest():
        """按问题文本推荐可练手的内置案例（问答/工作台 → 庭审直连）。"""
        require_user()
        data = request.get_json(force=True, silent=True) or {}
        text = text_value(data, "text", limit=MAX_QUESTION)
        if len(text) < 2:
            return jsonify({"cases": []})
        suggested = matter_module.match_suggested_cases(text, text)
        return jsonify({"cases": suggested})

    @app.get("/api/court/cases/<case_id>/video")
    def court_case_video(case_id):
        """案件介绍视频（Range 流式，供 <video> 拖动进度）。"""
        case = court_cases.CASES.get(case_id)
        if not case:
            abort(404, "案例不存在")
        path = court_cases.video_path(case)
        if not path:
            abort(404, "该案件暂无介绍视频")
        return send_file(path, mimetype="video/mp4", conditional=True)

    @app.post("/api/court/cases/<case_id>/trial")
    def court_trial(case_id):
        case = court_cases.CASES.get(case_id)
        if not case:
            abort(404, "案例不存在")
        if not court_llm.configured:
            abort(503, "模拟法庭服务暂不可用，请稍后再试")
        data = request.get_json(force=True, silent=True) or {}
        player_role = text_value(data, "role", limit=32) or "juror"
        if player_role not in PLAYER_ROLES:
            abort(400, "请选择有效的庭审角色")
        identity = user_identity(require_user())
        session_id = new_id()
        use_langgraph = court_engine_mode() == "langgraph"
        if use_langgraph:
            engine = GraphTrialEngine(case, court_llm, player_role=player_role)
        else:
            engine = TrialEngine(case, court_llm, player_role=player_role)

        def stream():
            yield sse({"type": "session", "session_id": session_id, "case_id": case_id,
                       "player_role": player_role})
            try:
                for event in (engine.start() if use_langgraph else engine.run()):
                    # 检查点：暂停庭审，等待用户通过 /continue 提交预判或角色发言。
                    if event.get("type") == "checkpoint":
                        save_court_session(session_id, case_id, engine,
                                           next_stage=event["next"], checkpoint=event,
                                           owner=identity)
                        yield sse(event)
                        return
                    yield sse(event)
            except LLMError as exc:
                yield sse({"type": "error", "error": str(exc)})
                return
            save_court_session(session_id, case_id, engine,
                               next_stage="await_deliberation", owner=identity)

        return Response(stream_with_context(stream()), mimetype="text/event-stream")

    @app.post("/api/court/sessions/<session_id>/continue")
    def court_continue(session_id):
        """用户在陪审员或诉讼角色检查点提交内容后，续跑庭审。"""
        identity = user_identity(require_user())
        data = request.get_json(force=True, silent=True) or {}
        with database.connect() as db:
            row = db.execute("SELECT * FROM court_sessions WHERE id=?", (session_id,)).fetchone()
        if not row or row["owner_id"] != identity:
            abort(404, "庭审会话不存在")
        if row["deliberation"]:
            abort(409, "该会话已结束")
        state = json.loads(row["state"] or "null") or {}
        checkpoint = state.get("checkpoint")
        if not checkpoint or not state.get("next_stage"):
            abort(409, "当前没有等待处理的庭审环节")
        case = court_cases.CASES.get(row["case_id"])
        if not case:
            abort(404, "案例不存在")
        kind = checkpoint["kind"]
        if kind == "role_input":
            statement = text_value(data, "statement", limit=MAX_COURT_STATEMENT)
            if not 10 <= len(statement) <= MAX_COURT_STATEMENT:
                abort(400, "角色发言需在 10-500 字之间")
            payload = {"statement": statement, "stage": checkpoint.get("stage", "")}
        elif kind == "juror_question":
            # 发问独立成轮：不需要预判，仅提交问题与对象（可为空表示结束发问）
            question = text_value(data, "question", limit=MAX_COURT_QUESTION)
            target = text_value(data, "target", limit=32)
            if question and target not in ("prosecutor", "defender", "defendant"):
                abort(400, "发问对象需为公诉人、辩护人或被告人")
            payload = {"question": question, "target": target}
        else:
            poll_id = text_value(data, "poll", limit=32)
            if not any(o["id"] == poll_id for o in case["options"]):
                abort(400, "请先选择你的阶段性预判")
            question = text_value(data, "question", limit=MAX_COURT_QUESTION)
            target = text_value(data, "target", limit=32)
            if question and target not in ("prosecutor", "defender", "defendant"):
                abort(400, "发问对象需为公诉人、辩护人或被告人")
            payload = {"poll": poll_id, "question": question, "target": target}
        if not court_llm.configured:
            abort(503, "模拟法庭服务暂不可用，请稍后再试")

        if state.get("engine") == "langgraph":
            # LangGraph 会话：图检查点库是唯一事实来源，按 thread_id 续跑。
            # LLMError 时 superstep 不提交（图自动回滚），只报错、不落库。
            engine = GraphTrialEngine(case, court_llm,
                                      player_role=state.get("player_role") or "juror",
                                      thread_id=state.get("thread_id") or "")

            def graph_stream():
                yield sse({"type": "resume", "kind": kind})
                try:
                    for event in engine.continue_(payload):
                        if event.get("type") == "checkpoint":
                            save_court_session(session_id, row["case_id"], engine,
                                               next_stage=event["next"], checkpoint=event)
                            yield sse(event)
                            return
                        yield sse(event)
                except LLMError as exc:
                    # 图状态已回滚到上一提交点：用户重新提交即可完整重放
                    yield sse({"type": "error", "error": str(exc)})
                    return
                save_court_session(session_id, row["case_id"], engine,
                                   next_stage="await_deliberation")

            return Response(stream_with_context(graph_stream()),
                            mimetype="text/event-stream")

        engine = restore_engine(row)
        next_stage = state["next_stage"]

        def stream():
            yield sse({"type": "resume", "kind": kind})
            try:
                for event in engine.apply_checkpoint(kind, payload):
                    if event.get("type") == "checkpoint":
                        # 发问轮可连续追问：apply_checkpoint 内部也可能产生新检查点
                        save_court_session(session_id, row["case_id"], engine,
                                           next_stage=event["next"], checkpoint=event)
                        yield sse(event)
                        return
                    yield sse(event)
                for event in engine.run(from_stage=next_stage):
                    if event.get("type") == "checkpoint":
                        save_court_session(session_id, row["case_id"], engine,
                                           next_stage=event["next"], checkpoint=event)
                        yield sse(event)
                        return
                    yield sse(event)
            except LLMError as exc:
                # 回滚到检查点时刻的干净状态：用户重新提交即可完整重放，不产生重复发言
                rollback = TrialEngine(case, court_llm)
                rollback.transcript = json.loads(row["transcript"] or "[]")
                rollback.load_state(state)
                save_court_session(session_id, row["case_id"], rollback,
                                   next_stage=next_stage, checkpoint=checkpoint)
                yield sse({"type": "error", "error": str(exc)})
                return
            save_court_session(session_id, row["case_id"], engine, next_stage="await_deliberation")

        return Response(stream_with_context(stream()), mimetype="text/event-stream")

    @app.post("/api/court/sessions/<session_id>/deliberation")
    def court_deliberation(session_id):
        identity = user_identity(require_user())
        data = request.get_json(force=True, silent=True) or {}
        with database.connect() as db:
            row = db.execute("SELECT * FROM court_sessions WHERE id=?", (session_id,)).fetchone()
        if not row or row["owner_id"] != identity:
            abort(404, "庭审会话不存在或未完成")
        case = court_cases.CASES.get(row["case_id"])
        if not case:
            abort(404, "案例不存在")
        if row["deliberation"]:
            abort(409, "该会话已完成过评议")
        option_id = text_value(data, "option", limit=32)
        option = next((o for o in case["options"] if o["id"] == option_id), None)
        if not option:
            abort(400, "无效的评议选项")
        years = 0
        if option.get("convict"):
            low, high = option["years_range"]
            try:
                years = int(data.get("years"))
            except (TypeError, ValueError):
                years = low
            years = max(low, min(high, years))
        valid_ids = {e["id"] for e in case["dossier"]}
        marks = [m for m in (data.get("marks") or []) if m in valid_ids][:8]
        reasoning = text_value(data, "reasoning",
                               limit=court_scoring.MAX_REASONING_CHARS)
        deliberation = {"option_id": option_id, "label": option["label"],
                        "years": years, "convict": bool(option.get("convict")),
                        "marks": marks}
        engine = restore_engine(row)

        def stream():
            analysis = ""
            score = None
            try:
                for event in engine.verdict_events(deliberation):
                    if event.get("type") == "result":
                        analysis = event.get("analysis", "")
                    if event.get("type") == "verdict":
                        # 知识复习材料：本案卷宗法条随判决下发
                        event["knowledge"] = [{"article_ref": ref, "text": text[:400]}
                                              for ref, text in case["laws"].items()]
                    yield sse(event)
                # 说理评分：附加体验，失败静默跳过，不影响主链路
                if reasoning:
                    yield sse({"type": "status", "text": "正在评价你的说理…"})
                    try:
                        raw = court_llm.complete(
                            court_scoring.build_score_messages(case, deliberation, reasoning),
                            temperature=0.15, max_tokens=800)
                        score = court_scoring.parse_score(raw)
                    except LLMError:
                        score = None
                    if score:
                        yield sse({"type": "reasoning_score", "score": score})
            except LLMError as exc:
                yield sse({"type": "error", "error": str(exc)})
                return
            with database.connect() as db:
                db.execute("UPDATE court_sessions SET deliberation=?, analysis=?,"
                           " reasoning_score=?, finished_at=?"
                           " WHERE id=?",
                           (json.dumps(deliberation, ensure_ascii=False), analysis,
                            json.dumps(score, ensure_ascii=False) if score else None,
                            now_iso(), session_id))
            pet = pet_tick(identity, "court", f"court:{session_id}")
            if pet:
                yield sse({"type": "pet", "pet": pet})

        return Response(stream_with_context(stream()), mimetype="text/event-stream")

    @app.get("/api/court/sessions")
    def court_session_list():
        """当前用户已完成评议的庭审列表（复盘入口）。"""
        identity = user_identity(require_user())
        with database.connect() as db:
            rows = db.execute(
                "SELECT id, case_id, state, deliberation, finished_at FROM court_sessions"
                " WHERE owner_id=? AND deliberation IS NOT NULL"
                " ORDER BY finished_at DESC LIMIT 20", (identity,)).fetchall()
        items = []
        for row in rows:
            case = court_cases.CASES.get(row["case_id"])
            if not case:
                continue
            deliberation = json.loads(row["deliberation"] or "null")
            if not deliberation:
                continue
            items.append({
                "session_id": row["id"],
                "case_id": row["case_id"],
                "title": case["title"],
                "subtitle": case["subtitle"],
                "theme": case["theme"],
                "finished_at": row["finished_at"],
                "your_label": deliberation.get("label", ""),
            })
        return jsonify({"sessions": items})

    @app.get("/api/court/sessions/<session_id>/review")
    def court_session_review(session_id):
        """复盘详情：已存储的评议、法院裁判与审判长复盘，不再调用模型。"""
        identity = user_identity(require_user())
        with database.connect() as db:
            row = db.execute("SELECT * FROM court_sessions WHERE id=?", (session_id,)).fetchone()
        if not row or row["owner_id"] != identity:
            abort(404, "庭审会话不存在")
        if not row["deliberation"]:
            abort(409, "该会话尚未完成评议")
        case = court_cases.CASES.get(row["case_id"])
        if not case:
            abort(404, "案例不存在")
        state = json.loads(row["state"] or "null") or {}
        deliberation = json.loads(row["deliberation"] or "null") or {}
        polls = state.get("polls") or []
        contributions = state.get("contributions") or []
        marks = deliberation.get("marks") or []
        transcript = json.loads(row["transcript"] or "[]") or []
        return jsonify({
            "session_id": session_id,
            "case": court_cases.public_case(case, with_dossier=True),
            "knowledge": [{"article_ref": ref, "text": text[:400]}
                          for ref, text in case["laws"].items()],
            "finished_at": row["finished_at"],
            "deliberation": deliberation,
            "trajectory": [{"stage": p.get("stage"), "label": p.get("label", "")} for p in polls],
            "contributions": [{"name": c.get("name", ""), "stage": c.get("stage", ""),
                                "text": c.get("text", "")} for c in contributions],
            "marks": [m for m in marks if any(e["id"] == m for e in case["dossier"])],
            "real_verdict": case["real_verdict"],
            "analysis": row["analysis"] or "",
            "reasoning_score": json.loads(row["reasoning_score"] or "null"),
            "transcript": [{"role": t.get("role", ""), "name": t.get("name", ""),
                            "text": t.get("text", ""), "player": bool(t.get("player"))}
                           for t in transcript if t.get("text")],
            "summaries": [s for s in (state.get("summaries") or []) if s],
        })

    return app
