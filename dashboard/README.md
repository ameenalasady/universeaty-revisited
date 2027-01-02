# Universeaty Admin Dashboard

Local-network administrative interface for the **Universeaty** scraper system. Served by the
Raspberry Pi on port `8085` (`universeaty-dashboard.service`) and styled to match the main app
(dark, monochrome, glassy — Montserrat + shadcn/ui tokens).

## Features

The first three cards answer whether everything works, and the header names the worst problem.

- **Seat checks**: when the last one ended and what it covered, a column for each of the last
  24 hours with the share of courses that were missed, the same for groups over 1, 6 and 24
  hours, and how long checks take. It turns red when at least half of the courses were missed
  in the last 30 minutes, or when no check has ended for 5 minutes. Yellow starts at a tenth.
- **Email**: emails today by provider, how much of each provider's daily limit went to alerts
  and to access codes, when the limits reset (in your time zone), whether alerts go through a
  later provider or the backup now and why, and the last problems.
- **Texts**: on, paused, out of credit or off, and how many watches can't be alerted because of
  that. A rough number of texts and days left, the Twilio balance and when it was read, the
  budget, alerts in 24 hours against the limit, texts per day (with the sign-in codes that were
  texted until January 2027), and texts that were not accepted.
- **Overview stats**: watches by status, unique users (and how many have only a phone number),
  watched courses, seat snapshots. Pending watches of finished terms are counted as "term
  ended", because their seats aren't checked any more.
- **Service**: `universeaty.service` status (PID, RAM, uptime, started) and **Restart Scraper**.
- **Host**: CPU temperature, load, RAM and disk, uptime, size of the database and the log.
- **Charts**: seat openings and watches created and notified in the last 14 days, and log
  traffic of the last 24 hours.
- **Top courses and users**: most-watched courses, seat openings (7 days), top users.
- **Watch requests**: search by course, email address or the last 2 digits of a phone number.
  Filters for the status, the kind of contact (email, phone or both) and the term, details in
  each row, and a CSV of the rows on the page.
- **Live logs**: the log as it is written, with filters for the level, search, pause and download.

Of a phone number, only the last 2 digits ever leave the server. That includes the CSV and the
live log.

## Architecture

```
dashboard/
├── backend/            Flask app (Waitress, port 8085)
│   ├── run.py          WSGI entrypoint
│   ├── app/
│   │   ├── config.py   Resolves data sources (DB + log) relative to the repo root
│   │   ├── main.py     App setup, SPA serving, JSON API error handlers
│   │   ├── routes/     health.py · database.py · logs.py · status.py
│   │   └── utils/      health.py (what the first cards say) · log_stats.py (reads the log) ·
│   │                   database.py · terms.py · privacy.py · log_tailer.py · metrics.py · cache.py
│   ├── tests/          pytest
│   ├── requirements.txt (-dev.txt for the tests)
│   └── static/         Vite build output (gitignored, produced by `npm run build`)
└── frontend/           React 19 + TypeScript + Vite 8 + Tailwind v4 + shadcn/ui + recharts
```

The dashboard reads the same production SQLite DB and log file as the scraper, strictly
**read-only** (`file:...?mode=ro`), with TTL-cached queries so it stays snappy against the
~250 MB production DB. It works with an older database that lacks tables or columns.

- **Log:** read once, including the rotated files needed for 24 hours, and after that only what
  was added. The patterns are in `log_stats.py`. If you reword a log message that it reads in the
  main backend, `tests/test_backend_messages.py` fails until the pattern follows.
- **Limits:** the email providers' hosts and daily limits and the limits for texts are set in
  `backend/.env`. That file has secrets too, so only the lines with the names in `LIMIT_DEFAULTS`
  and `HOST_NAMES` (`config.py`) are used.
- **Finished terms:** the database has only the IDs of terms. Their names come from the main API
  (`/terms`, every 10 minutes) or, if it never answered, from the ID. The main backend's own
  `terms.py` then tells whether a term is over.
- **Never contacted:** Twilio, the email providers and MyTimetable. The balance is the last one
  that the main backend logged.

### API endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/status` | Host + service metrics (both systemd units, uptime seconds) |
| GET | `/api/health` | Seat checks, email and texts |
| GET | `/api/db/summary` | Legacy summary (counts) |
| GET | `/api/db/overview` | Rich stats + 14-day daily series (watches/snapshots/notified) |
| GET | `/api/db/top` | Top courses, seat openings (7d), top users, terms |
| GET | `/api/db/watches` | Paginated/searchable watches (`page`, `limit`, `search`, `status`, `contact`, `term`) |
| GET | `/api/logs/stats` | API requests and log lines of the last 24 hours |
| GET | `/api/logs/stream` | SSE live log tail (last 80 lines + rotation handling) |
| POST | `/api/service/restart` | `sudo systemctl restart universeaty.service` |

These environment variables override where things are, for local testing:
`DASHBOARD_DATABASE_PATH`, `DASHBOARD_LOG_FILE_PATH`, `DASHBOARD_LIMITS_PATH` (in place of
`backend/.env`) and `DASHBOARD_API_URL` (the main API, `http://127.0.0.1:5000`).

## Local development

```bash
# Backend (from dashboard/backend) — venv with flask, flask-cors, waitress
DASHBOARD_DATABASE_PATH=/path/to/course_watches.db \
DASHBOARD_LOG_FILE_PATH=/path/to/timetable_checker.log \
python run.py

# Frontend (from dashboard/frontend)
npm install
npm run dev          # dev server; API points at http://192.168.0.43:8085
npm run build        # type-check + build into ../backend/static
npm run lint
npm run format:check
```

### Tests

The tests make their own database and log by running the main backend's code against fake
servers, so they need its dependencies too. They read no `.env` and contact nothing.

```bash
# From dashboard/backend, in a virtual environment
pip install -r requirements-dev.txt
python -m pytest
```

Production has SQLite 3.34.1, so don't use anything newer, like `RETURNING` or `->>`.

## Deployment

A GitHub push to `master` triggers a webhook (`webhook.service` on the Pi) that runs
`/home/ameen/universeaty_deploy.sh`, which:

1. `git fetch origin master && git reset --hard origin/master`
2. `npm install && npm run build` in `dashboard/frontend` → outputs to `dashboard/backend/static/`
3. Installs `backend/requirements.txt` **and** `dashboard/backend/requirements.txt` into the venv
4. Restarts `universeaty.service` and `universeaty-dashboard.service`

The dashboard is then served properly by the Flask backend (not prebuilt static hosting) on
`http://<pi-ip>:8085` for local-network access.
