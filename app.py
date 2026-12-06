from __future__ import annotations
import os, json, sqlite3, threading, time
from datetime import datetime, timedelta, date
from pathlib import Path
from zoneinfo import ZoneInfo
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
from apscheduler.schedulers.background import BackgroundScheduler

load_dotenv()
BASE = Path(__file__).resolve().parent
DATA = Path("/tmp/trendpilot-data")
OUTPUTS = Path("/tmp/trendpilot-outputs")
STATIC = BASE / "static"

DATA.mkdir(parents=True, exist_ok=True)
OUTPUTS.mkdir(parents=True, exist_ok=True)
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata"))
DB = DATA / "trendpilot.db"

from trends import discover_trends
from content import generate_post
from imagegen import create_post_image
from publisher import publish_post, publishing_status

app = FastAPI(title="TrendPilot AI 2.0")
scheduler = BackgroundScheduler(timezone=TZ)
_lock = threading.Lock()

def now():
    return datetime.now(TZ)

def connect():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    with connect() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS trends(
            id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT UNIQUE, source TEXT,
            url TEXT, score INTEGER DEFAULT 50, discovered_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS posts(
            id INTEGER PRIMARY KEY AUTOINCREMENT, trend_id INTEGER, topic TEXT,
            caption TEXT, hashtags TEXT, image_path TEXT, scheduled_at TEXT,
            status TEXT DEFAULT 'scheduled', instagram_id TEXT,
            error TEXT, created_at TEXT, published_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS activity(
            id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT, detail TEXT, created_at TEXT)""")

def log(event, detail=""):
    with connect() as c:
        c.execute("INSERT INTO activity(event,detail,created_at) VALUES(?,?,?)",
                  (event, detail[:1000], now().isoformat()))

def discover_and_store():
    found = discover_trends()
    with connect() as c:
        for t in found:
            c.execute("""INSERT INTO trends(topic,source,url,score,discovered_at)
                         VALUES(?,?,?,?,?) ON CONFLICT(topic) DO UPDATE SET
                         score=excluded.score, source=excluded.source, url=excluded.url""",
                      (t["topic"], t.get("source",""), t.get("url",""),
                       int(t.get("score",50)), now().isoformat()))
    log("trend_discovery", f"{len(found)} topics refreshed")
    return found

def next_schedule_slots(count):
    # Ten evenly spaced slots between 08:00 and 22:00 local time.
    slots = []
    d = now().date()
    candidate = []
    for day_offset in range(0, 4):
        day = d + timedelta(days=day_offset)
        for hour in (8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22):
            dt = datetime(day.year, day.month, day.day, hour, 0, tzinfo=TZ)
            if dt > now() + timedelta(minutes=5):
                candidate.append(dt)
    with connect() as c:
        used = {r["scheduled_at"] for r in c.execute(
            "SELECT scheduled_at FROM posts WHERE status IN ('scheduled','pending_approval','publishing','published')")}
    for dt in candidate:
        if dt.isoformat() not in used:
            slots.append(dt)
        if len(slots) >= count: break
    return slots


def autopilot():
    if not _lock.acquire(blocking=False):
        return
    created = 0
    failed = 0
    try:
        try:
            discover_and_store()
        except Exception as e:
            log("autopilot_error", f"Trend discovery failed: {e}")
        today = now().date().isoformat()
        with connect() as c:
            existing = c.execute(
                "SELECT COUNT(*) n FROM posts WHERE substr(scheduled_at,1,10)=? AND status!='failed'",
                (today,)
            ).fetchone()["n"]
            needed = max(0, 10 - existing)
            trends = c.execute(
                "SELECT * FROM trends ORDER BY score DESC, discovered_at DESC LIMIT 50"
            ).fetchall()
        if needed == 0:
            log("autopilot", "Daily target already met")
            return
        if not trends:
            raise RuntimeError("No live trends were discovered")
        slots = next_schedule_slots(needed)
        if len(slots) < needed:
            raise RuntimeError("Not enough future schedule slots")
        for i in range(needed):
            try:
                trend = trends[i % len(trends)]
                post = generate_post(trend["topic"], trend["source"] or "")
                image_url = create_post_image(post["image_prompt"], trend["topic"])
                with connect() as c:
                    c.execute(
                        "INSERT INTO posts (trend_id,topic,caption,hashtags,image_path,scheduled_at,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
                        (trend["id"], trend["topic"], post["caption"],
                         json.dumps(post["hashtags"]), str(image_url),
                         slots[i].isoformat(), "pending_approval", now().isoformat())
                    )
                created += 1
                log("autopilot", f"Post {i + 1}/{needed} created")
            except Exception as e:
                failed += 1
                log("autopilot_post_error", f"Post {i + 1}/{needed}: {e}")
                continue
        log("autopilot", f"Completed: {created} created, {failed} failed")
    except Exception as e:
        log("autopilot_error", str(e))
    finally:
        _lock.release()

def publish_due():
    current = now()
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM posts WHERE status='approved' ORDER BY scheduled_at ASC"
        ).fetchall()
    for row in rows:
        try:
            scheduled = datetime.fromisoformat(row["scheduled_at"])
            if scheduled.tzinfo is None:
                scheduled = scheduled.replace(tzinfo=TZ)
            if scheduled > current:
                continue
            with connect() as c:
                updated = c.execute(
                    "UPDATE posts SET status='publishing',error=NULL "
                    "WHERE id=? AND status='approved'",
                    (row["id"],)
                )
                if updated.rowcount != 1:
                    continue
            try:
                result = publish_post(dict(row))
                with connect() as c:
                    c.execute(
                        """UPDATE posts SET status='published',instagram_id=?,
                        published_at=?,error=NULL WHERE id=? AND status='publishing'""",
                        (result.get("instagram_id"), now().isoformat(), row["id"])
                    )
                log("scheduled_published", f"Post #{row['id']}")
            except Exception as e:
                with connect() as c:
                    c.execute(
                        "UPDATE posts SET status='failed',error=? WHERE id=?",
                        (str(e)[:1000], row["id"])
                    )
                log("publish_error", f"Post #{row['id']}: {e}")
        except Exception as e:
            log("publisher_error", f"Post #{row['id']}: {e}")
def post_json(row):
    d = dict(row)
    d["hashtags"] = json.loads(d.get("hashtags") or "[]")
    d["image_url"] = d["image_path"] if d.get("image_path") and str(d["image_path"]).startswith(("https://", "http://")) else (f"/media/{Path(d['image_path']).name}" if d.get("image_path") else None)
    return d

@app.on_event("startup")
def startup():
    init_db()
    if not scheduler.running:
        scheduler.add_job(autopilot, "cron", hour=6, minute=5, id="daily_autopilot", replace_existing=True)
        scheduler.add_job(publish_due, "interval", seconds=45, id="publisher", replace_existing=True)
        scheduler.start()
    # On a fresh install, populate immediately instead of waiting until tomorrow.
    with connect() as c:
        count = c.execute("SELECT COUNT(*) n FROM posts WHERE substr(scheduled_at,1,10)=?",
                          (now().date().isoformat(),)).fetchone()["n"]
    if count < 10:
        threading.Thread(target=autopilot, daemon=True).start()

@app.on_event("shutdown")
def shutdown():
    if scheduler.running: scheduler.shutdown(wait=False)

app.mount("/static", StaticFiles(directory=STATIC), name="static")

@app.get("/", response_class=HTMLResponse)
def home():
    return (STATIC / "index.html").read_text(encoding="utf-8")

@app.get("/media/{filename}")
def media(filename: str):
    path = OUTPUTS / filename
    if not path.exists() or path.parent != OUTPUTS: raise HTTPException(404)
    return FileResponse(path)

@app.get("/api/health")
def health():
    return {"ok": True, "app":"TrendPilot AI 2.0", "time":now().isoformat(),
            "timezone":str(TZ), "publishing":publishing_status()}

@app.get("/api/dashboard")
def dashboard():
    with connect() as c:
        posts = c.execute("SELECT * FROM posts WHERE status!='failed' ORDER BY scheduled_at DESC LIMIT 100").fetchall()
        trends = c.execute("SELECT * FROM trends ORDER BY score DESC, discovered_at DESC LIMIT 30").fetchall()
        counts = {r["status"]:r["n"] for r in c.execute("SELECT status,COUNT(*) n FROM posts WHERE status!='failed' GROUP BY status")}
        activity = c.execute("SELECT * FROM activity ORDER BY id DESC LIMIT 8").fetchall()
    return {"posts":[post_json(r) for r in posts],
            "trends":[dict(r) for r in trends], "counts":counts,
            "activity":[dict(r) for r in activity], "health":publishing_status(),
            "timezone":str(TZ)}

@app.post("/api/autopilot/run")
def run_autopilot():
    threading.Thread(target=autopilot, daemon=True).start()
    return {"started":True, "message":"Trend discovery and daily generation started."}

@app.post("/api/trends/refresh")
def refresh_trends():
    try: return {"trends":discover_and_store()}
    except Exception as e: raise HTTPException(502, str(e))

@app.post("/api/posts/{post_id}/approve")
def publish_now(post_id: int):
    with connect() as c:
        result = c.execute(
            "UPDATE posts SET status='approved',error=NULL "
            "WHERE id=? AND status='pending_approval'",
            (post_id,)
        )
        if result.rowcount != 1:
            exists = c.execute(
                "SELECT id FROM posts WHERE id=?", (post_id,)
            ).fetchone()
            if not exists:
                raise HTTPException(404, "Post not found")
            raise HTTPException(409, "Post is not pending approval")
        row = c.execute(
            "SELECT scheduled_at FROM posts WHERE id=?", (post_id,)
        ).fetchone()
    log("post_approved", f"Post #{post_id}")
    return {
        "ok": True,
        "status": "approved",
        "scheduled_at": row["scheduled_at"],
        "message": "Approved. Instagram publishing will happen at the scheduled time."
    }
@app.post("/api/posts/{post_id}/reject")
def reject_post(post_id: int):
    with connect() as c:
        result = c.execute(
            """UPDATE posts SET status='rejected',error=NULL
            WHERE id=? AND status='pending_approval'""",
            (post_id,)
        )
        if result.rowcount == 0:
            exists = c.execute(
                "SELECT id FROM posts WHERE id=?", (post_id,)
            ).fetchone()
            if not exists:
                raise HTTPException(404, "Post not found")
            raise HTTPException(409, "Post is not pending approval")
    log("post_rejected", f"Post #{post_id}")
    return {"ok": True, "status": "rejected"}
@app.post("/api/posts/{post_id}/reschedule")
def reschedule(post_id:int, payload:dict):
    # Internal automation only; no manual scheduling UI is exposed.
    raise HTTPException(405, "Manual scheduling is disabled by design.")

@app.post("/api/posts/{post_id}/publish-now")
def publish_now_immediately(post_id: int):
    with connect() as c:
        row = c.execute(
            "SELECT * FROM posts WHERE id=?", (post_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Post not found")
        if row["status"] not in ("pending_approval", "approved"):
            raise HTTPException(
                409, f"Post cannot be published from status: {row['status']}"
            )
        updated = c.execute(
            """UPDATE posts SET status='publishing',error=NULL
            WHERE id=? AND status IN ('pending_approval','approved')""",
            (post_id,)
        )
        if updated.rowcount != 1:
            raise HTTPException(409, "Post is already being processed")
    try:
        result = publish_post(dict(row))
        with connect() as c:
            c.execute(
                """UPDATE posts SET status='published',instagram_id=?,
                published_at=?,error=NULL
                WHERE id=? AND status='publishing'""",
                (result.get("instagram_id"), now().isoformat(), post_id)
            )
        log("post_published_now", f"Post #{post_id}")
        return {
            "ok": True,
            "status": "published",
            "instagram_id": result.get("instagram_id"),
            "message": "Post published successfully."
        }
    except Exception as e:
        with connect() as c:
            c.execute(
                "UPDATE posts SET status='failed',error=? WHERE id=?",
                (str(e)[:1000], post_id)
            )
        log("publish_error", f"Post #{post_id}: {e}")
        raise HTTPException(502, f"Publishing failed: {e}")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=int(os.getenv("PORT","8502")), reload=False)

