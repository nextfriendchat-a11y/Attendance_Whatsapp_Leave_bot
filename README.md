# WhatsApp SL / CL leave bot

Python bot that lets employees apply **Sick Leave (SL)** and **Casual Leave (CL)** by WhatsApp, and lets admin-approved remote employees **clock in / clock out** by WhatsApp (see below).
It uses the OpenWA gateway (dedicated HR number) and the attendance portal's bot API.

When an employee confirms a leave the bot:

1. Marks each working day in `attendanceLogs` with status `SL` / `CL` (the Excel export shows it in the clock-in cell).
2. Deducts the employee's leave balance for the year (balance may go negative; it is flagged).
3. Notifies the managers of every team the employee belongs to (contacts flagged **Manager**) and every contact flagged **HR**, so both are aware.

## Conversation

```
Employee: SL
Bot:      Sick Leave (SL) for Adeel Ahmed. Which month?  1. December 2026 (this month)  2. January 2027 (next month)  3. An earlier month (needs HR approval)
Employee: 1
Bot:      Single day or multiple days?  1. Single  2. Multiple
Employee: 1
Bot:      Which date? Send only the day number (e.g. 1) — month is December 2026. Or "today" / "tomorrow".
Employee: tomorrow
Bot:      Please confirm: Sick Leave (SL) on Tue 01-Dec-2026 (1 day). Reply YES or NO.
Employee: yes
Bot:      Marked... Remaining SL: 7 of 8. Your manager and HR have been notified.
```

Month: reply `1` (this month), `2` (next month) or a month name such as `January`. Multiple days: reply `2`, then a range such as
`3-6` (in the chosen month). Sundays are skipped (Saturdays are allowed).
Other commands: `BALANCE`, `CANCEL`, `LEAVE` (asks SL or CL). Sessions expire after 15 minutes.

**Portal link:** when someone asks for the link (`link`, `what is the link`, `portal`, `link bhejo`, ...) the bot replies with the portal URL. The URL is read from the website on every message, so an admin can change it under **Admin > Dashboard > WhatsApp bot link** and the new link is sent immediately (no bot restart). `LINK <code> <PIN>` still links a number to an employee.

### Earlier months need HR approval

Only the current and next month are applied directly. For an earlier month (reply `3` or type a past month name, up to 12 months back):

1. After the employee confirms, nothing is marked. The bot sends every **HR** contact a request with a short reference, e.g. `K7M2P`.
2. HR replies `APPROVE K7M2P` or `REJECT K7M2P` on WhatsApp. `PENDING` lists open requests.
3. On approval the leave is marked, the balance is deducted, and the employee, managers and HR are notified. On rejection the employee is told and nothing is marked.

The first HR reply wins, HR cannot decide their own request, and requests expire after 7 days. The website also refuses
earlier-month dates on the direct apply endpoint, so the rule cannot be bypassed.

### Managers and HR (web)

On **Admin > Teams & Contacts** tick **HR** and/or **Manager** on a contact. Managers are linked to employees through
**Teams > Managers** (a manager can lead several teams); HR contacts are notified for every leave. If an employee is in no team,
the bot tells them only HR was notified.

### Linking a number

The bot matches the sender's number against **Admin > Teams & Contacts** (or the cell number on **Admin > Employees**).
WhatsApp sometimes hides the number behind a private `@lid` id; then the bot asks the employee to reply once with
`LINK <employee code> <PIN>` (the portal PIN). After that the chat is remembered. 5 wrong PINs lock linking for 30 minutes.

## Remote attendance (CLOCK IN / CLOCK OUT)

Employees the admin has allowed (**Admin > Employees > Edit > Allow remote attendance via WhatsApp**) can mark attendance by WhatsApp, like the fingerprint device:

```
Employee: clock in        (also: login, check in)
Bot:      ✅ Clocked in at 9:05 AM — Thu 17-Dec-2026. Send CLOCK OUT when you finish. Your manager and HR have been notified.
Employee: clock out       (also: logout, check out)
Bot:      ✅ Clocked out at 6:02 PM — Thu 17-Dec-2026. You clocked in at 9:05 AM. Thank you!
```

- Writes the standard `attendanceLogs` record (status `P`, time in / time out), so it appears in the admin Attendance list (with a **WhatsApp** badge), the Excel export and the desktop apps.
- Managers of the employee's teams and HR contacts get a WhatsApp message on every clock-in and clock-out.
- Employees who are not allowed get "Remote attendance is not enabled for your account".
- Same rules as the fingerprint device: one clock-in and one clock-out per day, and clock-in is refused if the previous working day (Saturday and Sunday skipped) has no clock-out. Admin fixes yesterday via **Admin > Attendance > Edit**, or marks a clock-in for any date up to today with **Mark clock-in** on the same page.
- **Overnight:** if the employee clocked in on 17 Dec at 6 PM and sends `clock out` at 1 AM on 18 Dec, it closes the 17 Dec record. The bot replies "Clocked out at 1:00 AM — Fri 18-Dec-2026 (shift of Thu 17-Dec-2026)" and managers/HR get the same wording. Allowed up to `REMOTE_MAX_SHIFT_HOURS` (Website env, default 16 h) after the clock-in.
- The employee must be linked to the bot like for SL/CL (cell number on the employee/contact, or `LINK <code> <PIN>`).

## Setup

1. **Website**: set `BOT_API_SECRET` (min 16 chars) in the Vercel project environment and redeploy.
   Seed teams and numbers once: `cd Website && npm run seed-teams` (review unmatched names it prints on the Teams page).
2. **Bot machine** (Python 3.9+):

   ```powershell
   cd Whatsapp
   python -m venv .venv
   .venv\Scripts\pip install -r requirements.txt
   copy .env.example .env   # then fill in values
   .venv\Scripts\python bot.py --check
   .venv\Scripts\python bot.py
   ```

   `WEBSITE_BASE_URL` must be the deployed portal URL and `BOT_API_SECRET` must match the Website value.
3. In the OpenWA dashboard make sure the session is **ready** (scan the QR with the HR phone if needed).

Files written at runtime: `state.json` (conversations and processed message ids, survives restarts) and `bot.log` (rotating).

## Run 24/7 on Windows

**Option A — NSSM (recommended)**

```powershell
nssm install ServionLeaveBot "C:\path\to\Whatsapp\.venv\Scripts\python.exe" "C:\path\to\Whatsapp\bot.py"
nssm set ServionLeaveBot AppDirectory "C:\path\to\Whatsapp"
nssm set ServionLeaveBot AppExit Default Restart
nssm start ServionLeaveBot
```

**Option B — Task Scheduler**: create a task "At startup", run `.venv\Scripts\python.exe bot.py` with
"Start in" = the Whatsapp folder, tick "Run whether user is logged on or not", and set "If the task fails, restart every 1 minute".

Disable sleep on the machine (`powercfg /change standby-timeout-ac 0`).

## Run on Render (free Web Service)

The bot serves a tiny health endpoint on `$PORT` (returns `200 ok`), which lets it run as a free **Web Service**. The endpoint only starts when `PORT` is set, so local runs are unaffected.

1. **New → Web Service**, connect the repo `nextfriendchat-a11y/Attendance_Whatsapp_Leave_bot`, branch `main`. The repo root is this folder, so no root directory is needed.
2. **Runtime:** Python 3. Set `PYTHON_VERSION` to `3.11` (or newer) in the environment.
3. **Instance type:** Free.
4. **Build command:** `pip install -r requirements.txt`
5. **Start command:** `python bot.py`
6. **Environment variables:** add the same values as `.env` (`OPENWA_BASE_URL`, `OPENWA_API_KEY`, `OPENWA_SESSION_ID`, `WEBSITE_BASE_URL`, `BOT_API_SECRET`, `TIMEZONE`, `POLL_SECONDS`, `BACKLOG_SECONDS`, `LOG_LEVEL`). Do not upload `.env`.
7. **Keep it awake:** free Web Services spin down after about 15 minutes without inbound HTTP traffic, and then the bot stops polling. Create a free monitor (for example UptimeRobot) that requests `https://<your-service>.onrender.com/` every 5 minutes.
8. Check the logs for `OpenWA session ... status=ready`. If it says `not ready`, scan the QR in the OpenWA dashboard.

Limits of the free tier:
- The disk is ephemeral. `state.json` (conversations and processed message ids) is lost when the service restarts or redeploys. On restart the bot only looks back `BACKLOG_SECONDS`, so messages sent during a restart or spin-down that are older than that window get no reply. Employees should resend those.
- Run only one instance (the bot polls, so two copies would reply twice). Stop any local copy from the Windows setup above before deploying.

## Notes

- The bot polls OpenWA every `POLL_SECONDS` (default 8; keep it at 8 or higher, lower values can trigger OpenWA's HTTP 429 rate limit). On a free Web Service, the first request after a spin-down can take about a minute while the service wakes; keep the pinger in place to avoid this.
- Keep `.env` private — it contains the OpenWA API key. Rotate the key in the OpenWA dashboard if it is ever shared.
- Annual Leave (AL) is recorded by admins only (Admin > Leaves > Record leave).
