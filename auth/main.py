"""
MinerU Auth & History Service
FastAPI + SQLite + JWT
Port: 8780
"""
import os, time, asyncio, uuid, hashlib, json as _json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Optional

import httpx
import jwt
import sqlite3
from fastapi import FastAPI, HTTPException, Depends, UploadFile, File, Form, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import JSONResponse
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
DB_PATH    = os.environ.get("DB_PATH", "/data/mineru.db")
MINERU_URL = os.environ.get("MINERU_URL", "http://127.0.0.1:8765")
JWT_SECRET = os.environ.get("JWT_SECRET", "mineru-secret-change-in-production")
JWT_ALGO   = "HS256"
JWT_EXP_H  = 720   # 30 days

# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------
def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id       TEXT PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            pw_hash  TEXT NOT NULL,
            created  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tasks (
            id          TEXT PRIMARY KEY,
            user_id     TEXT NOT NULL,
            filename    TEXT NOT NULL,
            status      TEXT NOT NULL DEFAULT 'pending',
            mineru_id   TEXT,
            submitted   TEXT NOT NULL,
            finished    TEXT,
            pages       INTEGER,
            md_content  TEXT,
            images_json TEXT,
            error       TEXT,
            FOREIGN KEY(user_id) REFERENCES users(id)
        );
    """)
    conn.commit()
    conn.close()

# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------
def hash_pw(pw: str) -> str:
    return hashlib.sha256(pw.encode()).hexdigest()

def make_token(user_id: str) -> str:
    exp = datetime.utcnow() + timedelta(hours=JWT_EXP_H)
    return jwt.encode({"sub": user_id, "exp": exp}, JWT_SECRET, algorithm=JWT_ALGO)

def decode_token(token: str) -> str:
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
        return payload["sub"]
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")

security = HTTPBearer()

def current_user(creds: HTTPAuthorizationCredentials = Depends(security)) -> str:
    return decode_token(creds.credentials)

# ---------------------------------------------------------------------------
# MinerU result parsing helpers
# ---------------------------------------------------------------------------
def parse_mineru_result(result_json: dict) -> tuple[str, list, int]:
    """
    Parse MinerU /tasks/{id}/result response.
    Returns (md_content, images_list, pages).

    MinerU result format:
    {
      "backend": "pipeline",
      "version": "3.0.1",
      "results": {
        "<filename>": {
          "md_content": "...",
          "images": {"img_name.jpg": "data:image/...;base64,...", ...}
        }
      }
    }
    """
    md_content = ""
    images_list = []
    pages = 0

    results = result_json.get("results", {})
    if not results:
        return md_content, images_list, pages

    # Take first (and usually only) file result
    file_result = next(iter(results.values()))
    md_content = file_result.get("md_content", "") or ""

    # Convert images dict {name: data_url} → list of {name, url}
    images_raw = file_result.get("images", {}) or {}
    if isinstance(images_raw, dict):
        images_list = [{"name": k, "url": v} for k, v in images_raw.items()]
    elif isinstance(images_raw, list):
        images_list = images_raw

    # Estimate pages from markdown
    pages = md_content.count("<!-- Page") or 0

    return md_content, images_list, pages

# ---------------------------------------------------------------------------
# Background poller
# ---------------------------------------------------------------------------
_poll_queue: dict[str, str] = {}   # local_task_id -> mineru_task_id

async def poll_loop():
    """Background loop: periodically poll MinerU for running tasks."""
    while True:
        await asyncio.sleep(3)
        if not _poll_queue:
            continue
        to_remove = []
        conn = get_conn()
        try:
            for task_id, mineru_id in list(_poll_queue.items()):
                try:
                    async with httpx.AsyncClient(timeout=15) as c:
                        r = await c.get(f"{MINERU_URL}/tasks/{mineru_id}")
                    if r.status_code == 404:
                        # Task expired from MinerU's memory
                        conn.execute(
                            "UPDATE tasks SET status='failed', error='Task expired in MinerU', finished=? WHERE id=?",
                            (datetime.utcnow().isoformat(), task_id)
                        )
                        conn.commit()
                        to_remove.append(task_id)
                        continue
                    if r.status_code != 200:
                        continue
                    data = r.json()
                    state = data.get("status", "")  # MinerU uses "status" not "state"

                    if state == "completed":
                        # Fetch full result
                        md_content  = ""
                        images_json = "[]"
                        pages = 0
                        try:
                            async with httpx.AsyncClient(timeout=60) as c:
                                rr = await c.get(f"{MINERU_URL}/tasks/{mineru_id}/result")
                            if rr.status_code == 200:
                                rd = rr.json()
                                md_content, imgs, pages = parse_mineru_result(rd)
                                images_json = _json.dumps(imgs)
                        except Exception as ex:
                            pass
                        conn.execute(
                            "UPDATE tasks SET status='done', finished=?, md_content=?, images_json=?, pages=? WHERE id=?",
                            (datetime.utcnow().isoformat(), md_content, images_json, pages, task_id)
                        )
                        conn.commit()
                        to_remove.append(task_id)

                    elif state in ("failed", "error"):
                        conn.execute(
                            "UPDATE tasks SET status='failed', finished=?, error=? WHERE id=?",
                            (datetime.utcnow().isoformat(), data.get("error", "Parse failed"), task_id)
                        )
                        conn.commit()
                        to_remove.append(task_id)

                except Exception:
                    pass
        finally:
            conn.close()
        for tid in to_remove:
            _poll_queue.pop(tid, None)

# ---------------------------------------------------------------------------
# App lifecycle
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    # Re-enqueue any tasks that were running when the service restarted
    conn = get_conn()
    rows = conn.execute("SELECT id, mineru_id FROM tasks WHERE status='running' AND mineru_id IS NOT NULL").fetchall()
    for row in rows:
        _poll_queue[row["id"]] = row["mineru_id"]
    conn.close()
    asyncio.create_task(poll_loop())
    yield

app = FastAPI(title="MinerU Auth Service", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)

# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------
class RegisterReq(BaseModel):
    username: str
    password: str

class LoginReq(BaseModel):
    username: str
    password: str

# ---------------------------------------------------------------------------
# Auth endpoints
# ---------------------------------------------------------------------------
@app.post("/auth/register")
def register(req: RegisterReq):
    if len(req.username) < 3:
        raise HTTPException(400, "Username too short (min 3 chars)")
    if len(req.password) < 6:
        raise HTTPException(400, "Password too short (min 6 chars)")
    conn = get_conn()
    try:
        uid = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO users(id,username,pw_hash,created) VALUES(?,?,?,?)",
            (uid, req.username.strip(), hash_pw(req.password), datetime.utcnow().isoformat())
        )
        conn.commit()
        return {"token": make_token(uid), "username": req.username.strip()}
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Username already taken")
    finally:
        conn.close()

@app.post("/auth/login")
def login(req: LoginReq):
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM users WHERE username=?", (req.username.strip(),)
        ).fetchone()
        if not row or row["pw_hash"] != hash_pw(req.password):
            raise HTTPException(401, "Invalid username or password")
        return {"token": make_token(row["id"]), "username": row["username"]}
    finally:
        conn.close()

@app.get("/auth/me")
def me(user_id: str = Depends(current_user)):
    conn = get_conn()
    try:
        row = conn.execute("SELECT username,created FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(404, "User not found")
        return {"username": row["username"], "created": row["created"]}
    finally:
        conn.close()

# ---------------------------------------------------------------------------
# Submit (proxy to MinerU + record in DB)
# ---------------------------------------------------------------------------
@app.post("/api/submit")
async def submit(
    file: UploadFile = File(...),
    backend: Optional[str] = Form("pipeline"),
    parse_method: Optional[str] = Form("auto"),
    lang: Optional[str] = Form(None),
    start_page_id: Optional[int] = Form(0),
    end_page_id: Optional[int] = Form(-1),
    return_images: Optional[str] = Form("true"),
    formula_enable: Optional[str] = Form("true"),
    table_enable: Optional[str] = Form("true"),
    return_content_list: Optional[str] = Form("false"),
    return_middle_json: Optional[str] = Form("false"),
    return_model_json: Optional[str] = Form("false"),
    return_origin_pdf: Optional[str] = Form("false"),
    is_json_md_dump: Optional[str] = Form("false"),
    user_id: str = Depends(current_user)
):
    file_bytes = await file.read()
    if len(file_bytes) == 0:
        raise HTTPException(400, "Uploaded file is empty")

    form_data = {
        "backend": backend or "pipeline",
        "parse_method": parse_method or "auto",
        "start_page_id": str(start_page_id or 0),
        "end_page_id": str(end_page_id if end_page_id is not None else -1),
        "return_images": return_images or "true",
        "formula_enable": formula_enable or "true",
        "table_enable": table_enable or "true",
        "return_content_list": return_content_list or "false",
        "return_middle_json": return_middle_json or "false",
        "return_model_json": return_model_json or "false",
        "return_origin_pdf": return_origin_pdf or "false",
        "is_json_md_dump": is_json_md_dump or "false",
    }
    if lang:
        form_data["lang"] = lang

    try:
        # /file_parse is async — it returns a task_id immediately without waiting for processing.
        # Use a short connect timeout (10s) + generous read timeout (60s) for the initial response.
        # Actual inference runs in background; we poll via /tasks/{id} separately.
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=60.0, read=120.0, write=120.0, pool=60.0)
        ) as c:
            r = await c.post(
                f"{MINERU_URL}/file_parse",
                data=form_data,
                files={"files": (file.filename, file_bytes, file.content_type or "application/pdf")}
            )
    except httpx.TimeoutException as e:
        raise HTTPException(504, f"MinerU did not respond in time (file upload or task creation timed out): {e}")
    except httpx.RequestError as e:
        raise HTTPException(502, f"Cannot reach MinerU: {e}")

    if r.status_code not in (200, 201):
        raise HTTPException(r.status_code, f"MinerU rejected file: {r.text[:300]}")

    mineru_resp = r.json()
    mineru_id   = mineru_resp.get("task_id")
    if not mineru_id:
        raise HTTPException(502, f"No task_id in MinerU response: {mineru_resp}")

    # Save to DB
    task_id = str(uuid.uuid4())
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO tasks(id,user_id,filename,status,mineru_id,submitted) VALUES(?,?,?,?,?,?)",
            (task_id, user_id, file.filename, "running", mineru_id, datetime.utcnow().isoformat())
        )
        conn.commit()
    finally:
        conn.close()

    # Register for background polling
    _poll_queue[task_id] = mineru_id

    return {"task_id": task_id, "mineru_id": mineru_id, "filename": file.filename}

# ---------------------------------------------------------------------------
# Task status
# ---------------------------------------------------------------------------
@app.get("/api/tasks/{task_id}")
def task_status(task_id: str, user_id: str = Depends(current_user)):
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT id,filename,status,submitted,finished,pages,error,mineru_id FROM tasks WHERE id=? AND user_id=?",
            (task_id, user_id)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        d = dict(row)
        # Re-enqueue if running but not in queue (e.g. after service restart)
        if d["status"] == "running" and task_id not in _poll_queue and d["mineru_id"]:
            _poll_queue[task_id] = d["mineru_id"]
        return d
    finally:
        conn.close()

@app.get("/api/tasks/{task_id}/result")
def task_result(task_id: str, user_id: str = Depends(current_user)):
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT status,md_content,images_json,pages,error,filename FROM tasks WHERE id=? AND user_id=?",
            (task_id, user_id)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        d = dict(row)
        # Parse images from JSON string
        try:
            d["images"] = _json.loads(d["images_json"]) if d["images_json"] else []
        except Exception:
            d["images"] = []
        del d["images_json"]
        return d
    finally:
        conn.close()

# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------
@app.get("/api/history")
def history(user_id: str = Depends(current_user)):
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id,filename,status,submitted,finished,pages,error FROM tasks WHERE user_id=? ORDER BY submitted DESC",
            (user_id,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()

@app.get("/api/history/{task_id}/result")
def history_result(task_id: str, user_id: str = Depends(current_user)):
    return task_result(task_id, user_id)

@app.delete("/api/history/{task_id}")
def delete_history(task_id: str, user_id: str = Depends(current_user)):
    conn = get_conn()
    try:
        row = conn.execute("SELECT id FROM tasks WHERE id=? AND user_id=?", (task_id, user_id)).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        conn.commit()
        _poll_queue.pop(task_id, None)
        return {"ok": True}
    finally:
        conn.close()

@app.get("/health")
def health():
    return {"status": "ok"}
