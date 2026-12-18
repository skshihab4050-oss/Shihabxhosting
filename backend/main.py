"""SHIHAB X HOSTING — backend (FastAPI + Docker + Firebase Auth + SQLite)"""
from collections import deque
import io, json, os, re, secrets, shutil, sqlite3, subprocess, threading, time, zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import docker, firebase_admin, psutil
from firebase_admin import auth as fb_auth, credentials
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

DATA = Path(os.getenv("DATA_DIR", "/srv/shx"))
(DATA / "projects").mkdir(parents=True, exist_ok=True)
ADMINS = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}
ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",")]
PYVERS = {"3.9", "3.10", "3.11", "3.12"}
firebase_admin.initialize_app(credentials.Certificate(os.environ["FIREBASE_CREDENTIALS"]))
dk = docker.from_env()

# ---------------- database ----------------
db = sqlite3.connect(DATA / "shx.db", check_same_thread=False, isolation_level=None)
db.row_factory = sqlite3.Row
lock = threading.RLock()
db.executescript("""
CREATE TABLE IF NOT EXISTS users(email TEXT PRIMARY KEY, name TEXT, plan TEXT DEFAULT 'Free', banned INTEGER DEFAULT 0, joined TEXT);
CREATE TABLE IF NOT EXISTS projects(id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT, name TEXT, file TEXT, cmd TEXT, pyver TEXT, auto INTEGER, created TEXT);
CREATE TABLE IF NOT EXISTS env(owner TEXT, k TEXT, v TEXT, PRIMARY KEY(owner, k));
CREATE TABLE IF NOT EXISTS audit(ts TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS config(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS coupons(code TEXT PRIMARY KEY, plan TEXT, days INTEGER, uses INTEGER);
CREATE TABLE IF NOT EXISTS tickets(id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT, subject TEXT, status TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS msgs(ticket INTEGER, who TEXT, body TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS popups(id INTEGER PRIMARY KEY AUTOINCREMENT, dest TEXT, body TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS chat(id INTEGER PRIMARY KEY AUTOINCREMENT, usr TEXT, who TEXT, body TEXT, ts TEXT, seen INTEGER DEFAULT 0);
""")
for _c in ("exp TEXT", "lim INTEGER", "susp INTEGER DEFAULT 0"):
    try: db.execute("ALTER TABLE users ADD COLUMN " + _c)
    except sqlite3.OperationalError: pass

def now(): return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
def q(sql, *a):
    with lock: return db.execute(sql, a).fetchall()
def x(sql, *a):
    with lock: return db.execute(sql, a)
def audit(msg): x("INSERT INTO audit VALUES(?,?)", now(), msg)

DEFAULT = {"ann": "", "maint": False, "reg": True, "maxmb": 25, "theme": {}, "plans": [
    {"n": "Free", "pr": "BDT 0", "pj": 2, "ram": 256, "st": "500 MB", "f": ["2 projects", "256 MB RAM", "Community support"]},
    {"n": "Pro", "pr": "BDT 499/month", "pj": 10, "ram": 1024, "st": "5 GB", "f": ["10 projects", "1 GB RAM", "24/7 Uptime", "GitHub Deploy"]},
    {"n": "Ultra", "pr": "BDT 1499/month", "pj": 50, "ram": 4096, "st": "25 GB", "f": ["50 projects", "4 GB RAM", "Priority support", "Custom domain"]}]}

def cfg():
    r = q("SELECT v FROM config WHERE k='main'")
    return {**DEFAULT, **json.loads(r[0]["v"])} if r else DEFAULT

def plan_of(email):
    r = q("SELECT plan FROM users WHERE email=?", email)
    name = r[0]["plan"] if r else "Free"
    ps = cfg()["plans"]
    return next((p for p in ps if p["n"] == name), ps[0])

# ---------------- docker ----------------
def cname(pid): return f"shx-{pid}"
def pdir(pid): return DATA / "projects" / str(pid)

def container(pid):
    try: return dk.containers.get(cname(pid))
    except docker.errors.NotFound: return None

def kill(pid):
    c = container(pid)
    if c:
        try: c.remove(force=True)
        except Exception: pass

def halt(pid):
    c = container(pid)
    if c:
        try: c.stop(timeout=5)
        except Exception: pass

def start(p, owner):
    kill(p["id"])
    plan = plan_of(owner)
    env = {r["k"]: r["v"] for r in q("SELECT k,v FROM env WHERE owner=?", owner)}
    script = "[ -f requirements.txt ] && pip install --no-cache-dir -r requirements.txt; exec " + p["cmd"]
    try:
        dk.containers.run(
            f"python:{p['pyver']}-slim", ["sh", "-c", script], name=cname(p["id"]), detach=True,
            working_dir="/app", volumes={str(pdir(p["id"])): {"bind": "/app", "mode": "rw"}},
            environment=env, mem_limit=f"{plan['ram']}m", memswap_limit=f"{plan['ram']}m",
            nano_cpus=int(0.5e9), pids_limit=256, cap_drop=["ALL"], security_opt=["no-new-privileges"],
            restart_policy={"Name": "on-failure", "MaximumRetryCount": 5} if p["auto"] else {},
            labels={"shx": "1"})
    except docker.errors.DockerException as e:
        raise HTTPException(500, f"Could not start: {e}")

STATS = {}
HIST = {}
def stats_loop():
    while True:
        try:
            for c in dk.containers.list(filters={"label": "shx"}):
                try:
                    s = c.stats(stream=False)
                    cd = s["cpu_stats"]["cpu_usage"]["total_usage"] - s["precpu_stats"]["cpu_usage"]["total_usage"]
                    sd = s["cpu_stats"].get("system_cpu_usage", 0) - s["precpu_stats"].get("system_cpu_usage", 0)
                    cpu = round(cd / sd * s["cpu_stats"].get("online_cpus", 1) * 100) if sd > 0 else 0
                    ram = round(s["memory_stats"].get("usage", 0) / 1048576)
                    STATS[c.name] = (cpu, ram); HIST.setdefault(c.name, deque(maxlen=60)).append([cpu, ram])
                except Exception: pass
        except Exception: pass
        time.sleep(10)
threading.Thread(target=stats_loop, daemon=True).start()

def view(p):
    c = container(p["id"])
    running = bool(c and c.status == "running")
    cpu, ram = STATS.get(cname(p["id"]), (0, 0)) if running else (0, 0)
    up = "—"
    if running:
        s = datetime.fromisoformat(c.attrs["State"]["StartedAt"][:19]).replace(tzinfo=timezone.utc)
        sec = int((datetime.now(timezone.utc) - s).total_seconds())
        up = f"{sec // 86400}d {sec % 86400 // 3600}h" if sec >= 86400 else f"{sec // 3600}h {sec % 3600 // 60}m"
    return {"id": p["id"], "name": p["name"], "file": p["file"], "st": "running" if running else "stopped",
            "cpu": cpu, "ram": ram, "up": up, "owner": p["owner"], "py": p["pyver"], "auto": bool(p["auto"]), "cmd": p["cmd"]}

# ---------------- auth ----------------
def user(authorization: str = Header(None)):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Log in")
    try: t = fb_auth.verify_id_token(authorization[7:])
    except Exception: raise HTTPException(401, "Invalid token, please log in again")
    email = (t.get("email") or f"{t['uid']}@github.local").lower()
    is_admin = email in ADMINS and bool(t.get("email_verified"))  # unverified emails cannot become admin
    r = q("SELECT * FROM users WHERE email=?", email)
    if not r:
        if not cfg()["reg"] and not is_admin: raise HTTPException(403, "New registrations are closed")
        x("INSERT INTO users VALUES(?,?,?,?,?)", email, t.get("name") or email.split("@")[0], "Free", 0, now()[:10])
        r = q("SELECT * FROM users WHERE email=?", email)
    u = dict(r[0])
    if u.get("exp") and u["exp"] < now()[:10] and u["plan"] != "Free":  # plan expired
        x("UPDATE users SET plan='Free', exp=NULL WHERE email=?", email); u["plan"] = "Free"
    if u["banned"]: raise HTTPException(403, "Your account has been banned")
    u["role"] = "admin" if is_admin else "user"
    return u

def admin(u=Depends(user)):
    if u["role"] != "admin": raise HTTPException(403, "Admins only")
    return u

def writable(u=Depends(user)):
    if cfg()["maint"] and u["role"] != "admin": raise HTTPException(503, "The site is under maintenance")
    if u.get("susp") and u["role"] != "admin": raise HTTPException(403, "Your account is suspended")
    return u

def own(pid, u):
    r = q("SELECT * FROM projects WHERE id=?", pid)
    if not r or (r[0]["owner"] != u["email"] and u["role"] != "admin"):
        raise HTTPException(404, "Project not found")
    return dict(r[0])

# ---------------- files ----------------
def unzip(data, d, limit):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(i.file_size for i in z.infolist()) > limit * 5: raise HTTPException(413, "Zip file is too large")
            root = d.resolve()
            for i in z.infolist():
                tgt = (d / i.filename).resolve()
                if tgt != root and root not in tgt.parents: raise HTTPException(400, "Invalid zip file")
            z.extractall(d)
    except zipfile.BadZipFile:
        raise HTTPException(400, "The zip file is corrupted")

def flatten(d):
    items = list(d.iterdir())
    if len(items) == 1 and items[0].is_dir():
        sub = items[0].rename(d / ".flat")
        for i in list(sub.iterdir()): shutil.move(str(i), str(d / i.name))
        sub.rmdir()

def find_main(d):
    pys = sorted(d.rglob("*.py"), key=lambda f: (len(f.relative_to(d).parts), f.name))
    if not pys: raise HTTPException(400, "No .py file found")
    pref = next((f for f in pys if f.stem in ("main", "app", "bot", "run", "index")), pys[0])
    return pref.relative_to(d).as_posix()

def new_project(u, name, pyver, cmd, auto, fill):
    lim = u.get("lim")  # None = unlimited
    if u["role"] != "admin" and lim is not None and q("SELECT COUNT(*) n FROM projects WHERE owner=?", u["email"])[0]["n"] >= lim:
        raise HTTPException(403, f"Your project limit ({lim}) is reached. Contact support to increase it.")
    if pyver not in PYVERS: raise HTTPException(400, "Python version is invalid")
    name = re.sub(r"[^\w.-]", "-", name)[:40] or "project"
    pid = x("INSERT INTO projects(owner,name,file,cmd,pyver,auto,created) VALUES(?,?,?,?,?,?,?)",
            u["email"], name, "", cmd, pyver, int(auto), now()).lastrowid
    d = pdir(pid); d.mkdir(parents=True)
    try:
        fill(d)
        main = find_main(d)
        cmd = (cmd or "").strip()
        m = re.match(r"python3? (\S+)", cmd)
        if not cmd or (m and not (d / m.group(1)).exists()): cmd = f"python {main}"
        x("UPDATE projects SET file=?, cmd=? WHERE id=?", main, cmd, pid)
        p = dict(q("SELECT * FROM projects WHERE id=?", pid)[0])
        start(p, u["email"])
        audit(f"{u['email']}: New project {name}")
        return p
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True); x("DELETE FROM projects WHERE id=?", pid); kill(pid)
        raise e if isinstance(e, HTTPException) else HTTPException(500, str(e))

# ---------------- app ----------------
app = FastAPI(title="SHIHAB X HOSTING API")
app.add_middleware(CORSMiddleware, allow_origins=ORIGINS, allow_methods=["*"], allow_headers=["*"])

@app.get("/healthz")
def health(): return {"ok": True}

@app.get("/api/me")
def me(u=Depends(user)): return {"email": u["email"], "name": u["name"], "plan": u["plan"], "role": u["role"], "lim": u.get("lim"), "susp": bool(u.get("susp"))}

@app.get("/api/config")
def public_config(): return cfg()

@app.get("/api/projects")
def projects(u=Depends(user)):
    rows = q("SELECT * FROM projects ORDER BY id DESC") if u["role"] == "admin" else q("SELECT * FROM projects WHERE owner=? ORDER BY id DESC", u["email"])
    return [view(dict(r)) for r in rows]

@app.post("/api/projects")
async def upload(files: list[UploadFile] = File(...), name: str = Form(""), pyver: str = Form("3.12"),
                 cmd: str = Form("python main.py"), auto: bool = Form(True), u=Depends(writable)):
    mb = cfg()["maxmb"]; limit = mb * 1048576; total = 0; blobs = []
    for f in files:
        data = await f.read(limit + 1); total += len(data)
        if total > limit: raise HTTPException(413, f"Total file size exceeds {mb} MB")
        blobs.append((Path(f.filename or "file").name, data))
    def fill(d):
        for fn, data in blobs:
            if fn.lower().endswith(".zip"): unzip(data, d, limit)
            else: (d / fn).write_bytes(data)
        flatten(d)
    return view(new_project(u, name or blobs[0][0].rsplit(".", 1)[0], pyver, cmd, auto, fill))

class GH(BaseModel):
    repo: str
    branch: str = "main"

@app.post("/api/github/deploy")
def github(b: GH, u=Depends(writable)):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", b.repo) or not re.fullmatch(r"\w[\w./-]{0,59}", b.branch):
        raise HTTPException(400, "Invalid repo or branch name")
    def fill(d):
        try:
            r = subprocess.run(["git", "clone", "--depth", "1", "-b", b.branch, f"https://github.com/{b.repo}.git", str(d)],
                               capture_output=True, text=True, timeout=120, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "Cloning is taking too long")
        if r.returncode: raise HTTPException(400, "Clone failed — check that the repo is public and the branch exists")
        shutil.rmtree(d / ".git", ignore_errors=True)
    return view(new_project(u, b.repo.split("/")[1], "3.12", "", True, fill))

class Exec(BaseModel):
    cmd: str

@app.post("/api/projects/{pid}/exec")
def exec_cmd(pid: int, b: Exec, u=Depends(writable)):
    own(pid, u); c = container(pid)
    if not c or c.status != "running": raise HTTPException(409, "The project is not running")
    code, out = c.exec_run(["timeout", "60", "sh", "-c", b.cmd[:500]])
    return {"out": out.decode(errors="replace")[-4000:].strip() or f"(exit {code})"}

@app.post("/api/projects/{pid}/{action}")
def action(pid: int, action: str, u=Depends(writable)):
    if action not in ("start", "stop", "restart"): raise HTTPException(404)
    p = own(pid, u)
    halt(pid) if action == "stop" else start(p, p["owner"])
    audit(f"{u['email']}: {action} {p['name']}")
    return view(p)

@app.delete("/api/projects/{pid}")
def delete(pid: int, u=Depends(writable)):
    p = own(pid, u); kill(pid); shutil.rmtree(pdir(pid), ignore_errors=True)
    x("DELETE FROM projects WHERE id=?", pid); audit(f"{u['email']}: deleted {p['name']}")
    return {"ok": True}

@app.get("/api/projects/{pid}/logs", response_class=PlainTextResponse)
def logs(pid: int, u=Depends(user)):
    own(pid, u); c = container(pid)
    return c.logs(tail=300).decode(errors="replace") if c else "(project has not started yet)"

class Content(BaseModel):
    content: str

def main_path(p):
    f = (pdir(p["id"]) / p["file"]).resolve()
    if pdir(p["id"]).resolve() not in f.parents: raise HTTPException(400, "Invalid file path")
    return f

@app.get("/api/projects/{pid}/file", response_class=PlainTextResponse)
def get_file(pid: int, u=Depends(user)):
    f = main_path(own(pid, u))
    return f.read_text(errors="replace") if f.exists() else ""

@app.put("/api/projects/{pid}/file")
def put_file(pid: int, b: Content, u=Depends(writable)):
    if len(b.content) > 1_000_000: raise HTTPException(413, "File is too large")
    main_path(own(pid, u)).write_text(b.content); return {"ok": True}

class Env(BaseModel):
    k: str
    v: str

@app.get("/api/env")
def env_list(u=Depends(user)):
    return [{"k": r["k"], "v": "••••••••"} for r in q("SELECT k FROM env WHERE owner=? ORDER BY k", u["email"])]

@app.put("/api/env")
def env_put(b: Env, u=Depends(writable)):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", b.k): raise HTTPException(400, "Key is invalid (A-Z, 0-9, _)")
    x("INSERT OR REPLACE INTO env VALUES(?,?,?)", u["email"], b.k, b.v[:2000]); return {"ok": True}

@app.delete("/api/env/{k}")
def env_del(k: str, u=Depends(writable)):
    x("DELETE FROM env WHERE owner=? AND k=?", u["email"], k); return {"ok": True}

# ---------------- admin ----------------
@app.get("/api/admin/users")
def a_users(_=Depends(admin)):
    return [{"e": r["email"], "n": r["name"], "plan": r["plan"], "role": "admin" if r["email"] in ADMINS else "user",
             "ban": bool(r["banned"]), "j": r["joined"], "lim": r["lim"], "susp": bool(r["susp"])} for r in q("SELECT * FROM users ORDER BY joined DESC")]

class UserPatch(BaseModel):
    email: str
    plan: str | None = None
    ban: bool | None = None
    lim: int | None = None   # -1 = unlimited
    susp: bool | None = None

@app.patch("/api/admin/users")
def a_patch(b: UserPatch, a=Depends(admin)):
    email = b.email.lower()
    if b.plan is not None:
        if b.plan not in [p["n"] for p in cfg()["plans"]]: raise HTTPException(400, "Invalid plan")
        x("UPDATE users SET plan=? WHERE email=?", b.plan, email); audit(f"{a['email']}: {email} → {b.plan}")
    if b.ban is not None:
        if email in ADMINS: raise HTTPException(400, "The admin cannot be banned")
        x("UPDATE users SET banned=? WHERE email=?", int(b.ban), email)
        if b.ban:
            for r in q("SELECT id FROM projects WHERE owner=?", email): halt(r["id"])
        audit(f"{a['email']}: {'Ban' if b.ban else 'Unban'} {email}")
    if b.lim is not None:
        x("UPDATE users SET lim=? WHERE email=?", None if b.lim < 0 else b.lim, email); audit(f"{a['email']}: project limit {email} = {'unlimited' if b.lim < 0 else b.lim}")
    if b.susp is not None:
        if email in ADMINS: raise HTTPException(400, "The admin cannot be suspended")
        x("UPDATE users SET susp=? WHERE email=?", int(b.susp), email)
        if b.susp:
            for r in q("SELECT id FROM projects WHERE owner=?", email): halt(r["id"])
        audit(f"{a['email']}: {'suspend' if b.susp else 'unsuspend'} {email}")
    return {"ok": True}

@app.delete("/api/admin/users")
def a_del(email: str, a=Depends(admin)):
    email = email.lower()
    if email in ADMINS: raise HTTPException(400, "The admin cannot be deleted")
    for r in q("SELECT id FROM projects WHERE owner=?", email):
        kill(r["id"]); shutil.rmtree(pdir(r["id"]), ignore_errors=True)
    x("DELETE FROM projects WHERE owner=?", email); x("DELETE FROM env WHERE owner=?", email); x("DELETE FROM users WHERE email=?", email)
    audit(f"{a['email']}: User deleted {email}"); return {"ok": True}

@app.get("/api/admin/system")
def a_sys(_=Depends(admin)):
    return {"cpu": round(psutil.cpu_percent(interval=0.3)), "ram": round(psutil.virtual_memory().percent),
            "disk": round(psutil.disk_usage(str(DATA)).percent)}

@app.get("/api/admin/audit")
def a_audit(_=Depends(admin)):
    return [f"{r['ts']} — {r['msg']}" for r in q("SELECT * FROM audit ORDER BY rowid DESC LIMIT 100")]

class Cfg(BaseModel):
    ann: str = ""
    maint: bool = False
    reg: bool = True
    maxmb: int = 25
    theme: dict = {}
    plans: list[dict]

@app.put("/api/admin/config")
def a_cfg(b: Cfg, a=Depends(admin)):
    try:
        plans = [{"n": str(p["n"])[:20], "pr": str(p["pr"])[:30], "pj": max(1, int(p["pj"])), "ram": max(64, int(p["ram"])),
                  "st": str(p.get("st", ""))[:20], "f": [str(i)[:60] for i in p.get("f", [])][:8]} for p in b.plans]
    except (KeyError, ValueError, TypeError):
        raise HTTPException(400, "Invalid plan data")
    new = {"ann": b.ann[:500], "maint": b.maint, "reg": b.reg, "maxmb": min(max(b.maxmb, 1), 500), "theme": clean_theme(b.theme), "plans": plans}
    x("INSERT OR REPLACE INTO config VALUES('main',?)", json.dumps(new)); audit(f"{a['email']}: Site settings updated")
    return {"ok": True}

@app.post("/api/admin/bulk/{act}")
def a_bulk(act: str, a=Depends(admin)):
    if act not in ("start", "stop"): raise HTTPException(404)
    for r in q("SELECT * FROM projects"):
        halt(r["id"]) if act == "stop" else start(dict(r), r["owner"])
    audit(f"{a['email']}: All Projects {act}"); return {"ok": True}

# ---------------- Theme / config.js ----------------
def clean_theme(t):
    out = {}
    if t.get("preset") in ("violet", "emerald", "ocean", "sunset", "rose", "mono"): out["preset"] = t["preset"]
    for k in ("ac", "ac2"):
        if isinstance(t.get(k), str) and re.fullmatch(r"#[0-9a-fA-F]{6}", t[k]): out[k] = t[k]
    try: out["r"] = min(max(int(t.get("r", 14)), 4), 28)
    except (TypeError, ValueError): pass
    if t.get("name"): out["name"] = str(t["name"])[:30]
    if t.get("logo"): out["logo"] = str(t["logo"])[:3]
    return out

@app.get("/config.js")
def config_js():
    pid = os.getenv("FIREBASE_PROJECT_ID", "")
    dom = os.getenv("FIREBASE_URL", "").replace("https://", "").replace("http://", "").strip("/") or (f"{pid}.firebaseapp.com" if pid else "")
    fb = {"apiKey": os.getenv("FIREBASE_API_KEY", ""), "authDomain": dom, "projectId": pid, "appId": os.getenv("FIREBASE_APP_ID", "")}
    return Response("window.SHX_CONFIG=" + json.dumps({"firebase": fb, "adminEmails": [], "serverMode": True}) + ";", media_type="application/javascript")

@app.on_event("startup")
def boot():
    pw = os.getenv("ADMIN_PASSWORD", "")
    for em in ADMINS:
        try:
            u = fb_auth.get_user_by_email(em)
            if not u.email_verified: print(f"⚠️  {em} is not verified in Firebase — verify the email to get admin access")
        except fb_auth.UserNotFoundError:
            if pw:
                fb_auth.create_user(email=em, password=pw, email_verified=True, display_name="Admin"); print(f"✅ Admin account created: {em}")
            else: print(f"⚠️  ADMIN_PASSWORD is empty — account {em} was not created")
        except Exception as e: print("Firebase admin check failed:", e)

# ---------------- Coupon ----------------
class Code(BaseModel):
    code: str

@app.post("/api/redeem")
def redeem(b: Code, u=Depends(writable)):
    code = b.code.strip().upper(); r = q("SELECT * FROM coupons WHERE code=? AND uses>0", code)
    if not r: raise HTTPException(400, "Invalid coupon or no uses left")
    c = r[0]; today = datetime.now(timezone.utc).date()
    start_d = date.fromisoformat(u["exp"]) if u.get("exp") and u["plan"] == c["plan"] and u["exp"] >= today.isoformat() else today
    if x("UPDATE coupons SET uses=uses-1 WHERE code=? AND uses>0", code).rowcount < 1: raise HTTPException(400, "Coupon fully used")
    exp = (start_d + timedelta(days=c["days"])).isoformat()
    x("UPDATE users SET plan=?, exp=? WHERE email=?", c["plan"], exp, u["email"]); audit(f"{u['email']}: Coupon {code} → {c['plan']}")
    return {"plan": c["plan"], "exp": exp}

class NewCoupon(BaseModel):
    plan: str
    days: int = 30
    uses: int = 1

@app.get("/api/admin/coupons")
def c_list(_=Depends(admin)): return [dict(r) for r in q("SELECT * FROM coupons ORDER BY rowid DESC")]

@app.post("/api/admin/coupons")
def c_new(b: NewCoupon, a=Depends(admin)):
    if b.plan not in [p["n"] for p in cfg()["plans"]]: raise HTTPException(400, "Invalid plan")
    code = "SX-" + secrets.token_hex(3).upper()
    x("INSERT INTO coupons VALUES(?,?,?,?)", code, b.plan, min(max(b.days, 1), 3650), min(max(b.uses, 1), 10000))
    audit(f"{a['email']}: Coupon created {code}"); return {"code": code}

@app.delete("/api/admin/coupons/{code}")
def c_del(code: str, _=Depends(admin)): x("DELETE FROM coupons WHERE code=?", code); return {"ok": True}

# ---------------- Support Tickets ----------------
class NewTicket(BaseModel):
    subject: str
    body: str

class Body(BaseModel):
    body: str

def tk(tid, u):
    r = q("SELECT * FROM tickets WHERE id=?", tid)
    if not r or (r[0]["owner"] != u["email"] and u["role"] != "admin"): raise HTTPException(404, "Ticket not found")
    return dict(r[0])

@app.get("/api/tickets")
def t_list(u=Depends(user)):
    rows = q("SELECT * FROM tickets ORDER BY id DESC LIMIT 200") if u["role"] == "admin" else q("SELECT * FROM tickets WHERE owner=? ORDER BY id DESC", u["email"])
    return [dict(r) for r in rows]

@app.post("/api/tickets")
def t_new(b: NewTicket, u=Depends(writable)):
    s, m = b.subject.strip()[:100], b.body.strip()[:2000]
    if not s or not m: raise HTTPException(400, "Enter a subject and details")
    tid = x("INSERT INTO tickets(owner,subject,status,created) VALUES(?,?,?,?)", u["email"], s, "open", now()).lastrowid
    x("INSERT INTO msgs VALUES(?,?,?,?)", tid, u["email"], m, now()); return {"id": tid}

@app.get("/api/tickets/{tid}")
def t_get(tid: int, u=Depends(user)):
    t = tk(tid, u)
    t["msgs"] = [{"who": "admin" if r["who"] in ADMINS else r["who"], "body": r["body"], "ts": r["ts"]} for r in q("SELECT * FROM msgs WHERE ticket=? ORDER BY rowid", tid)]
    return t

@app.post("/api/tickets/{tid}/reply")
def t_reply(tid: int, b: Body, u=Depends(writable)):
    if tk(tid, u)["status"] != "open": raise HTTPException(409, "Ticket closed")
    if not b.body.strip(): raise HTTPException(400, "Write a reply")
    x("INSERT INTO msgs VALUES(?,?,?,?)", tid, u["email"], b.body.strip()[:2000], now()); return {"ok": True}

@app.post("/api/tickets/{tid}/close")
def t_close(tid: int, u=Depends(user)):
    tk(tid, u); x("UPDATE tickets SET status='closed' WHERE id=?", tid); return {"ok": True}

# ---------------- Templates ----------------
TPL = {
 "telegram-bot": ("Telegram Bot", "Ready-made Telegram bot. Set BOT_TOKEN on the Env page first.", "pyTelegramBotAPI\n",
  'import os, telebot\nbot = telebot.TeleBot(os.environ["BOT_TOKEN"])\n\n@bot.message_handler(commands=["start"])\ndef start(m):\n    bot.reply_to(m, "Hello from SHIHAB X HOSTING!")\n\nbot.infinity_polling()\n'),
 "discord-bot": ("Discord Bot", "Simple Discord bot. Set DISCORD_TOKEN on the Env page first.", "discord.py\n",
  'import os, discord\nintents = discord.Intents.default(); intents.message_content = True\nc = discord.Client(intents=intents)\n\n@c.event\nasync def on_message(m):\n    if m.content == "!ping" and not m.author.bot:\n        await m.channel.send("pong 🏓")\n\nc.run(os.environ["DISCORD_TOKEN"])\n'),
 "worker": ("Background Worker", "Logs every minute — a starter for your own code.", "",
  'import time\nwhile True:\n    print("worker alive", time.strftime("%H:%M:%S"), flush=True)\n    time.sleep(60)\n'),
}

@app.get("/api/templates")
def tpl_list(_=Depends(user)): return [{"id": k, "title": v[0], "desc": v[1]} for k, v in TPL.items()]

@app.post("/api/templates/{tid}")
def tpl_use(tid: str, u=Depends(writable)):
    if tid not in TPL: raise HTTPException(404)
    def fill(d):
        (d / "main.py").write_text(TPL[tid][3])
        if TPL[tid][2]: (d / "requirements.txt").write_text(TPL[tid][2])
    return view(new_project(u, tid, "3.12", "python main.py", True, fill))

# ---------------- project control panel ----------------
def safe(p, path):
    base = pdir(p["id"]).resolve(); f = (base / (path or p["file"])).resolve()
    if f != base and base not in f.parents: raise HTTPException(400, "Invalid file path")
    return f

class ProjPatch(BaseModel):
    name: str | None = None
    cmd: str | None = None
    pyver: str | None = None
    auto: bool | None = None

@app.patch("/api/projects/{pid}")
def p_patch(pid: int, b: ProjPatch, u=Depends(writable)):
    p = own(pid, u)
    if b.name is not None: x("UPDATE projects SET name=? WHERE id=?", re.sub(r"[^\w.-]", "-", b.name)[:40] or p["name"], pid)
    if b.cmd is not None and b.cmd.strip(): x("UPDATE projects SET cmd=? WHERE id=?", b.cmd.strip()[:300], pid)
    if b.pyver is not None:
        if b.pyver not in PYVERS: raise HTTPException(400, "Python version is invalid")
        x("UPDATE projects SET pyver=? WHERE id=?", b.pyver, pid)
    if b.auto is not None: x("UPDATE projects SET auto=? WHERE id=?", int(b.auto), pid)
    return view(dict(q("SELECT * FROM projects WHERE id=?", pid)[0]))

@app.get("/api/projects/{pid}/files")
def p_files(pid: int, u=Depends(user)):
    own(pid, u); base = pdir(pid); out = []
    for f in sorted(base.rglob("*")):
        rel = f.relative_to(base)
        if f.is_file() and not any(s in (".git", "__pycache__", "node_modules") for s in rel.parts):
            out.append({"path": rel.as_posix(), "size": f.stat().st_size})
        if len(out) >= 500: break
    return out

@app.get("/api/projects/{pid}/fs", response_class=PlainTextResponse)
def fs_get(pid: int, path: str = "", u=Depends(user)):
    f = safe(own(pid, u), path)
    if not f.is_file(): raise HTTPException(404, "File not found")
    if f.stat().st_size > 1_000_000: raise HTTPException(413, "File is too large to edit")
    return f.read_text(errors="replace")

@app.put("/api/projects/{pid}/fs")
def fs_put(pid: int, b: Content, path: str = "", u=Depends(writable)):
    if len(b.content) > 1_000_000: raise HTTPException(413, "File is too large")
    f = safe(own(pid, u), path); f.parent.mkdir(parents=True, exist_ok=True); f.write_text(b.content); return {"ok": True}

@app.delete("/api/projects/{pid}/fs")
def fs_del(pid: int, path: str, u=Depends(writable)):
    f = safe(own(pid, u), path)
    if f.is_file(): f.unlink()
    return {"ok": True}

@app.post("/api/upload/{pid}")
async def p_upload(pid: int, files: list[UploadFile] = File(...), u=Depends(writable)):
    own(pid, u); d = pdir(pid); limit = cfg()["maxmb"] * 1048576
    for f in files:
        data = await f.read(limit + 1)
        if len(data) > limit: raise HTTPException(413, "File exceeds the size limit")
        name = Path(f.filename or "file").name
        if name.lower().endswith(".zip"): unzip(data, d, limit)
        else: (d / name).write_bytes(data)
    return {"ok": True}

@app.get("/api/projects/{pid}/stats")
def p_stats(pid: int, u=Depends(user)):
    own(pid, u); return list(HIST.get(cname(pid), []))

@app.get("/api/projects/{pid}/backup")
def p_backup(pid: int, u=Depends(user)):
    p = own(pid, u); buf = io.BytesIO(); base = pdir(pid)
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in base.rglob("*"):
            if f.is_file() and ".git" not in f.parts: z.write(f, f.relative_to(base).as_posix())
    return Response(buf.getvalue(), media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{p["name"]}.zip"'})

# ---------------- admin popups & live chat ----------------
class PopupIn(BaseModel):
    body: str
    to: str = "*"

@app.post("/api/admin/popup")
def popup_send(b: PopupIn, a=Depends(admin)):
    if not b.body.strip(): raise HTTPException(400, "Write a message")
    x("INSERT INTO popups(dest,body,ts) VALUES(?,?,?)", "*" if b.to == "*" else b.to.lower(), b.body.strip()[:1000], now())
    audit(f"{a['email']}: popup to {b.to}"); return {"ok": True}

@app.get("/api/popups")
def popups(after: int = -1, u=Depends(user)):
    if after < 0: return {"last": q("SELECT MAX(id) m FROM popups")[0]["m"] or 0, "items": []}
    rows = q("SELECT * FROM popups WHERE id>? AND (dest='*' OR dest=?) ORDER BY id LIMIT 20", after, u["email"])
    return {"last": max([r["id"] for r in rows], default=after), "items": [{"id": r["id"], "body": r["body"], "ts": r["ts"]} for r in rows]}

class ChatIn(BaseModel):
    body: str
    email: str = ""

@app.get("/api/chat")
def chat_get(after: int = 0, u=Depends(user)):
    return [dict(r) for r in q("SELECT id,who,body,ts FROM chat WHERE usr=? AND id>? ORDER BY id LIMIT 200", u["email"], after)]

@app.post("/api/chat")
def chat_post(b: ChatIn, u=Depends(user)):
    if not b.body.strip(): raise HTTPException(400, "Write a message")
    x("INSERT INTO chat(usr,who,body,ts,seen) VALUES(?,?,?,?,0)", u["email"], "user", b.body.strip()[:1000], now()); return {"ok": True}

@app.get("/api/admin/chats")
def chats(_=Depends(admin)):
    return [dict(r) for r in q("SELECT usr, MAX(id) AS last, body, SUM(CASE WHEN who='user' AND seen=0 THEN 1 ELSE 0 END) AS unread FROM chat GROUP BY usr ORDER BY last DESC")]

@app.get("/api/admin/chat")
def chat_admin_get(email: str, after: int = 0, _=Depends(admin)):
    email = email.lower()
    rows = [dict(r) for r in q("SELECT id,who,body,ts FROM chat WHERE usr=? AND id>? ORDER BY id LIMIT 200", email, after)]
    x("UPDATE chat SET seen=1 WHERE usr=? AND who='user'", email); return rows

@app.post("/api/admin/chat")
def chat_admin_post(b: ChatIn, _=Depends(admin)):
    if not b.body.strip() or not b.email: raise HTTPException(400, "Write a message")
    x("INSERT INTO chat(usr,who,body,ts,seen) VALUES(?,?,?,?,1)", b.email.lower(), "admin", b.body.strip()[:1000], now()); return {"ok": True}

FRONT = os.getenv("FRONTEND_DIR")
if FRONT and Path(FRONT).exists():
    app.mount("/", StaticFiles(directory=FRONT, html=True), name="front")
