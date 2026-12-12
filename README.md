# Construction Pro — Multi-Owner Construction Worker Management
Responsive Python web application for desktop and mobile browsers supporting **Developer**, **Construction Owner**, and **Worker** roles.

## Features
- **Developer Console (`/developer`)**:
  - Add, edit, activate/deactivate, and delete **Construction Owners**
  - View platform-wide counts of owners, active workers, today's attendance, and worker logins
  - Configure platform fallback Android SIM SMS Gateway (`/developer/sms-settings`) and developer account (`/developer/account`)
- **Construction Owner Workspace (`/owner`)**:
  - Isolated per-owner dashboard showing only that construction's workers, attendance, and wage totals
  - Add workers with a new login OR link an existing worker account (by username or phone) so workers working across multiple constructions see everything under one login
  - Daily attendance (Present, Half-day, Absent) and incremental/weekly wage settlements with per-owner Android SIM SMS alerts (`/owner/sms-settings`)
  - Owner account management (`/owner/account`)
- **Multi-Construction Worker Portal (`/worker`)**:
  - Overall summary across all active constructions the worker works for
  - Construction cards showing per-site days worked, estimated earnings, and pending/settled status
  - Detailed attendance history and downloadable **PDF payment slips** per construction and settlement
- **Phone / Username Login & OTP Security**:
  - Login with username or 10-digit mobile phone number
  - Verification OTPs sent via Android SIM Gateway for password changes (`/change-password`) and password resets (`/forgot-password`)

## Run locally
Requires Python 3.10+.

1. Install dependencies: `python -m pip install -r requirements.txt`
2. Set strong credentials before deployment (optional for local testing):

Windows PowerShell:
```powershell
$env:APP_SECRET_KEY = "use-a-long-random-secret"
$env:DEV_USERNAME = "developer"
$env:DEV_PASSWORD = "choose-a-strong-password"
python app.py
```

3. Open http://127.0.0.1:5000 in your browser.

### Default / Migrated Accounts
- **Developer**:
  - Username: `developer` (override with `DEV_USERNAME`)
  - Password: `DevPassword123` (override with `DEV_PASSWORD`)
- **Existing Owner (migrated from legacy `admin`)**:
  - Username: `admin`
  - Password: `AdminPassword123`

## Workflow
1. Sign in as **Developer** (`/developer`) and add Construction Owners (company name, owner name, username, password, phone).
2. Each **Construction Owner** signs in with their credentials (`/owner`), adds workers (or links existing workers by username/phone), marks daily attendance, and records wage settlements.
3. Each **Worker** signs in (`/worker`) to view their stats across every construction they work for and download PDF payment slips.

## Wage calculation
Present = one daily wage; Half-day = half daily wage; Absent = zero. Salary is an estimate before overtime, advances, bonuses, deductions, statutory benefits, or taxes.

## Deployment (Render Backend + Vercel Frontend)
1. **Backend on Render (`render.yaml`)**:
   - Create a new **Blueprint** (or **Web Service**) on Render connected to this GitHub repository (`Construction_Pro`).
   - Render reads `render.yaml`, installs `requirements.txt` (including `gunicorn`), and starts `gunicorn app:app --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 120` with `/healthz` health checks.
   - Note: Render's free tier uses an ephemeral filesystem; for persistent SQLite storage across restarts/deploys, attach a Render Persistent Disk (e.g., `/var/data`) and set `DATABASE_PATH=/var/data/construction_workers.db`.
2. **Frontend on Vercel (`vercel.json`)**:
   - Import the same GitHub repository (`Construction_Pro`) in Vercel.
   - `vercel.json` proxies all routes (`/(.*)`) to `https://construction-pro-backend.onrender.com/$1` so sessions and cookies stay same-origin. If Render gives your service a different `.onrender.com` URL, update `destination` in `vercel.json` and push to GitHub.

