# VARUNA — CDR Intelligence Platform

## Setup & Run

### 1. Install dependencies
```bash
pip install fastapi uvicorn sqlalchemy aiosqlite httpx pandas python-multipart
```

### 2. Place both files in the same folder
```
your-folder/
├── main.py
└── index.html
```

### 3. Run the server
```bash
python main.py
```

Then open: **http://localhost:8001**

---

## CSV Format Guide

Your CDR CSV must have these columns (column names are flexible):

| Field | Accepted Column Names |
|-------|----------------------|
| Called Number | `called_number`, `b_number`, `phone`, `mobile`, `destination`, `number` |
| Date (separate) | `call_date`, `date`, `calldate` |
| Time (separate) | `call_time`, `time`, `calltime` |
| Combined datetime | `call_datetime`, `datetime`, `timestamp` |
| Duration | `call_duration`, `duration`, `talktime`, `duration_sec` |
| Call Type (optional) | `call_type`, `type`, `category` |

### Accepted Date Formats
- `DD-MM-YYYY` (e.g. 17-05-2026)
- `YYYY-MM-DD` (e.g. 2026-05-17)
- `DD/MM/YYYY` (e.g. 17/05/2026)

### Accepted Time Formats
- `HH:MM:SS` (e.g. 14:32:00)
- `HH:MM` (e.g. 14:32)

### Duration
Duration should be in **seconds** (integer).

### Sample CSV (separate date/time)
```csv
called_number,call_date,call_time,call_duration,call_type
9876543210,17-05-2026,14:32:00,120,VOICE
8765432109,17-05-2026,22:10:15,45,SMS
```

### Sample CSV (combined datetime)
```csv
called_number,call_datetime,call_duration,call_type
9876543210,17-05-2026 14:32:00,120,VOICE
8765432109,17-05-2026 22:10:15,45,SMS
```

---

## Geolocation (OpenCellID)

1. Get a free API token from https://opencellid.org
2. In the Geolocation tab, paste your token OR paste the full JSON from a GSM modem/app
3. JSON format accepted:
```json
{
  "token": "pk.your_token_here",
  "radio": "lte",
  "mcc": 404,
  "mnc": 20,
  "cells": [{"lac": 1, "cid": 5632016, "psc": 0}],
  "address": 1
}
```

You can also set the token as an environment variable:
```bash
export OPENCELLID_KEY=pk.your_token_here
python main.py
```
