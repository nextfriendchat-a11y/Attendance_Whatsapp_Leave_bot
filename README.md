# WhatsApp SL / CL leave bot

Python bot that lets employees apply **Sick Leave (SL)** and **Casual Leave (CL)** by WhatsApp.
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
`3-6` (in the chosen month). Weekends are skipped.
Other commands: `BALANCE`, `CANCEL`, `LEAVE` (asks SL or CL). Sessions expire after 15 minutes.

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

## Notes

- The bot polls OpenWA every `POLL_SECONDS` (default 5). The Render free tier may sleep; the first request after a sleep can take ~1 minute and is retried automatically.
- Keep `.env` private — it contains the OpenWA API key. Rotate the key in the OpenWA dashboard if it is ever shared.
- Annual Leave (AL) is recorded by admins only (Admin > Leaves > Record leave).
