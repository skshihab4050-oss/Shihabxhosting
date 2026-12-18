#!/usr/bin/env python3
"""SHIHAB X HOSTING — run file.   Usage:  python3 run.py"""
import os, shutil, subprocess, sys
from pathlib import Path

# ╔══════════════════════════ CONFIG (edit here) ═══════════════════════════╗
# Firebase Console -> Project settings -> Your apps -> Web app
FIREBASE_URL = "https://adminpanel-a1bfa-default-rtdb.asia-southeast1.firebasedatabase.app"            # Firebase URL, e.g. "https://my-project.firebaseapp.com"
FIREBASE_API_KEY = "AIzaSyBfYgXyw9GhrTHnrAiU7a3-vpgw3pWzkWc"
FIREBASE_PROJECT_ID = "adminpanel-a1bfa"
FIREBASE_APP_ID = "1:954215416674:web:1f6177c9dc121582ede23b"
# Project settings -> Service accounts -> Generate new private key (put the JSON next to this file)
FIREBASE_SERVICE_ACCOUNT = "firebase-service-account.json"

# Admin login (use the normal login page). The account is created in Firebase on first run.
ADMIN_EMAIL = "shihabxhosting@gmail.com"
ADMIN_PASSWORD = "codex07"

HOST, PORT = "0.0.0.0", 8000
DATA_DIR = "data"            # user files and the database are stored here
# ╚═════════════════════════════════════════════════════════════════════════╝

ROOT = Path(__file__).resolve().parent

def die(msg):
    print("\n❌ " + msg + "\n"); sys.exit(1)

def main():
    if sys.version_info < (3, 9): die("Python 3.9 or newer is required")
    try:
        import fastapi, uvicorn, docker, firebase_admin, psutil, multipart  # noqa
    except ImportError:
        print("📦 Installing dependencies...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "-r", str(ROOT / "backend" / "requirements.txt")])
    if not shutil.which("docker"): die("Docker is not installed — run: curl -fsSL https://get.docker.com | sh")
    if subprocess.run(["docker", "info"], capture_output=True).returncode:
        die("Docker is not running, or this user has no permission (try sudo or add the user to the docker group)")
    cred = ROOT / FIREBASE_SERVICE_ACCOUNT
    if not cred.exists(): die(f"{FIREBASE_SERVICE_ACCOUNT} not found — download it from Firebase and put it next to run.py")
    if not (FIREBASE_API_KEY and FIREBASE_PROJECT_ID): print("⚠️  FIREBASE_API_KEY / FIREBASE_PROJECT_ID are empty — login will not work")
    data = (ROOT / DATA_DIR).resolve(); data.mkdir(parents=True, exist_ok=True)
    os.environ.update({
        "FIREBASE_URL": FIREBASE_URL, "FIREBASE_API_KEY": FIREBASE_API_KEY, "FIREBASE_PROJECT_ID": FIREBASE_PROJECT_ID,
        "FIREBASE_APP_ID": FIREBASE_APP_ID, "FIREBASE_CREDENTIALS": str(cred), "ADMIN_EMAILS": ADMIN_EMAIL,
        "ADMIN_PASSWORD": ADMIN_PASSWORD, "DATA_DIR": str(data), "FRONTEND_DIR": str(ROOT / "frontend"),
    })
    import uvicorn
    print(f"\n🚀 SHIHAB X HOSTING starting → http://localhost:{PORT}\n")
    uvicorn.run("main:app", app_dir=str(ROOT / "backend"), host=HOST, port=PORT)

if __name__ == "__main__":
    main()
