# SHIHAB X HOSTING

Support: https://t.me/ShihabxHosting

## Files
```
SHIHAB-X-HOSTING/
├─ run.py                 <- RUN FILE (Firebase URL and admin login go here)
├─ frontend/index.html    <- website (one login page, user panel and admin panel)
├─ backend/main.py        <- server API
├─ backend/requirements.txt, backend/Dockerfile
├─ docker-compose.yml, Caddyfile, .env.example   (optional Docker + HTTPS setup)
└─ firebase-service-account.json   <- you add this (downloaded from Firebase)
```

## Quick start
1. Firebase Console -> Authentication -> Sign-in method: enable **Email/Password, Google, GitHub**. Add your domain/IP under Authorized domains.
2. Project settings -> Service accounts -> **Generate new private key**. Save it as `firebase-service-account.json` next to `run.py`.
3. Open `run.py` and fill in `FIREBASE_URL`, `FIREBASE_API_KEY`, `FIREBASE_PROJECT_ID`, `FIREBASE_APP_ID`. Admin email/password are already set.
4. Install Docker on the server (`curl -fsSL https://get.docker.com | sh`), then run:
```bash
python3 run.py
```
5. Open `http://SERVER-IP:8000` and log in with the admin email and password on the normal login page — you will get the admin panel. The admin account is created in Firebase automatically on first run.

For a domain with HTTPS use `docker compose up -d --build` (see `.env.example`) or put Nginx/Caddy in front.

## Features
- Theme Studio (admin): 6 presets, custom colors, site name/logo, corner roundness — applies to every user instantly
- Coupon Manager: create coupon codes; users redeem them for a plan for N days, then the plan reverts to Free automatically
- Support tickets: users open tickets, admins reply from the Ticket Inbox
- Templates: one-click Telegram Bot, Discord Bot and Worker
- Command palette: press `Ctrl+K` to jump to any page
- User/project/plan management, live console, code editor, environment variables, GitHub deploy, server monitor, audit log, maintenance mode

## Security
- Change the admin password in `run.py` before going live (it was shared in chat). After the first run you may also clear it — the account already exists in Firebase.
- Keep `firebase-service-account.json` secret.
- User code runs in separate Docker containers (RAM/CPU limits), but running untrusted code is risky — keep nothing important on this server. Enable a firewall (`ufw allow 22,8000/tcp`).
- Back up the `data/` folder regularly.

## Limitations
- GitHub deploy supports public repos only. There is no automatic payment gateway — sell plans with coupons via Telegram Support.
- Changing environment variables requires restarting the project.
