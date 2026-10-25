# Viswakarma Constructions — Construction Worker Management
Responsive Python web application for desktop and mobile browsers.

## Features
- Separate admin and worker accounts with role-based page access
- Worker profiles, optional photos, phone, daily wage, and job type dropdown including **Material Lifting**
- Attendance by date: Present, Half-day, Absent
- Monthly wage estimates and payment settlement status/date
- Worker-only PDF payment slips after a settlement is recorded
- SQLite persistence for worker records, attendance, users, and settlements
- Responsive Bootstrap interface

## Run locally
Requires Python 3.10+.

1. Extract the ZIP and open a terminal in the project folder.
2. Install dependencies: `python -m pip install -r requirements.txt`
3. Set strong credentials before the first run.

Windows PowerShell:
```powershell
$env:APP_SECRET_KEY = "use-a-long-random-secret"
$env:ADMIN_USERNAME = "admin"
$env:ADMIN_PASSWORD = "choose-a-strong-password"
python app.py
```

macOS/Linux:
```bash
export APP_SECRET_KEY="use-a-long-random-secret"
export ADMIN_USERNAME="admin"
export ADMIN_PASSWORD="choose-a-strong-password"
python app.py
```

4. Open http://127.0.0.1:5000 in your browser.

If no admin account exists, the app creates one using `ADMIN_USERNAME` and `ADMIN_PASSWORD`. Fallback credentials are `admin` / `AdminPassword123`.

### Configured Accounts:
- **Admin**:
  - Username: `admin`
  - Password: `AdminPassword123`
- **Worker**:
  - Username: `Murali`
  - Password: `irlakumar`

## Workflow
1. Sign in as admin.
2. Choose Add worker, fill in the details, and create the worker's separate username/password.
3. Record attendance in Attendance.
4. Open Settlements, select a month, and mark payment as paid with a settlement date.
5. The worker signs in to view their records and download a PDF slip for settled periods.

## Wage calculation
Present = one daily wage; Half-day = half daily wage; Absent = zero. Salary is an estimate before overtime, advances, bonuses, deductions, statutory benefits, or taxes.

## Production security notes
This is a local starter project, not a production-hardened public service. Before using real worker personal or salary data online, add CSRF protection, login rate limiting, audit logs, backups, HTTPS, a production WSGI server, and a security review. Change the fallback secret/password. Back up both `construction_workers.db` and `static/uploads`. Photo validation is basic; public deployment needs stronger content inspection and malware scanning. Bootstrap and fonts load from online CDNs.
