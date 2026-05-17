import os
import io
import re
import httpx
import pandas as pd
from sqlalchemy import delete
from collections import defaultdict
from datetime import datetime, timedelta
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, func, select, text
from sqlalchemy.orm import declarative_base, sessionmaker
from fastapi import FastAPI, UploadFile, File, HTTPException, Depends
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware

DATABASE_URL = "sqlite+aiosqlite:///./varuna_cdr.db"
engine = create_async_engine(DATABASE_URL, echo=False)
AsyncSessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
Base = declarative_base()


class Case(Base):
    __tablename__ = "cases"
    id = Column(Integer, primary_key=True)
    case_number = Column(String, unique=True)
    title = Column(String)
    subscriber_number = Column(String)
    officer_name = Column(String, default="")
    officer_designation = Column(String, default="")
    status = Column(String, default="active")
    created_at = Column(DateTime, default=datetime.utcnow)


class CDRRecord(Base):
    __tablename__ = "cdr_records"
    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("cases.id"))
    calling_number = Column(String)
    called_number = Column(String)
    call_type = Column(String)
    direction = Column(String, default="OUTGOING")
    call_datetime = Column(DateTime)
    duration_seconds = Column(Integer, default=0)


app = FastAPI(title="VARUNA CDR Intelligence Platform")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


@app.on_event("startup")
async def startup():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Migrate old DBs
        for col in ["subscriber_number", "officer_name", "officer_designation"]:
            try:
                await conn.execute(text(f"ALTER TABLE cases ADD COLUMN {col} VARCHAR DEFAULT ''"))
            except:
                pass


@app.get("/", response_class=HTMLResponse)
async def frontend():
    with open("index.html", "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.post("/api/cases")
async def create_case(payload: dict, db: AsyncSession = Depends(get_db)):
    case = Case(
        case_number=payload["case_number"],
        title=payload["title"],
        subscriber_number=payload["subscriber_number"],
        officer_name=payload.get("officer_name", ""),
        officer_designation=payload.get("officer_designation", "")
    )
    db.add(case)
    await db.commit()
    await db.refresh(case)
    return {
        "id": case.id,
        "case_number": case.case_number,
        "title": case.title,
        "subscriber_number": case.subscriber_number,
        "officer_name": case.officer_name,
        "officer_designation": case.officer_designation
    }


@app.get("/api/cases")
async def list_cases(db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(Case).order_by(Case.created_at.desc()))
    return [
        {
            "id": c.id,
            "case_number": c.case_number,
            "title": c.title,
            "status": c.status,
            "officer_name": c.officer_name or "",
            "officer_designation": c.officer_designation or "",
            "created_at": c.created_at.isoformat()
        }
        for c in res.scalars()
    ]


@app.get("/api/cases/{case_id}")
async def get_case(case_id: int, db: AsyncSession = Depends(get_db)):
    case = (await db.execute(select(Case).where(Case.id == case_id))).scalar_one_or_none()
    if not case:
        raise HTTPException(404)
    rec_count = (await db.execute(
        select(func.count(CDRRecord.id)).where(CDRRecord.case_id == case_id)
    )).scalar()
    return {
        "id": case.id,
        "case_number": case.case_number,
        "title": case.title,
        "subscriber_number": case.subscriber_number,
        "officer_name": case.officer_name or "",
        "officer_designation": case.officer_designation or "",
        "record_count": rec_count
    }


@app.delete("/api/cases/{case_id}")
async def delete_case(case_id: int, db: AsyncSession = Depends(get_db)):
    case = await db.get(Case, case_id)
    if not case:
        raise HTTPException(404, "Case not found")
    await db.execute(delete(CDRRecord).where(CDRRecord.case_id == case_id))
    await db.delete(case)
    await db.commit()
    return {"ok": True}


# ---- CSV UPLOAD WITH ROBUST PARSER ----
@app.post("/api/cases/{case_id}/upload")
async def upload_cdr(case_id: int, file: UploadFile = File(...), db: AsyncSession = Depends(get_db)):
    case = (await db.execute(select(Case).where(Case.id == case_id))).scalar_one_or_none()
    if not case:
        raise HTTPException(404, "Case not found")
    if not case.subscriber_number:
        raise HTTPException(400, "Case has no subscriber number.")

    content = await file.read()
    
    # Try multiple encodings
    df = None
    for enc in ["utf-8", "utf-8-sig", "latin-1", "cp1252"]:
        try:
            df = pd.read_csv(io.BytesIO(content), dtype=str, keep_default_na=False, encoding=enc)
            break
        except:
            continue
    if df is None:
        raise HTTPException(400, "Could not read CSV file. Ensure it is a valid CSV.")

    df.columns = df.columns.str.strip().str.lower()

    # ---- COLUMN ROLE DETECTION ----
    def detect_roles(df):
        roles = {}
        cols = list(df.columns)

        # Priority name mappings
        number_names = ['called_number','b_number','phone','mobile','destination','contact','number','dialled','dialed','to_number']
        date_names   = ['call_date','date','calldate','call_dt']
        time_names   = ['call_time','time','calltime']
        dt_names     = ['call_datetime','datetime','timestamp','call_timestamp','date_time']
        dur_names    = ['call_duration','duration','duration_sec','duration_s','talktime','talk_time','seconds','dur']
        type_names   = ['call_type','type','category','call_category','service_type','call_class']
        cost_names   = ['call_cost','cost','charge','rate']  # to skip, not a duration

        for col in cols:
            cl = col.lower()
            if any(n in cl for n in number_names) and 'number' not in roles:
                roles['number'] = col
            elif any(n in cl for n in dt_names) and 'datetime' not in roles:
                roles['datetime'] = col
            elif any(n in cl for n in date_names) and 'date' not in roles and 'datetime' not in roles:
                roles['date'] = col
            elif any(n in cl for n in time_names) and 'time' not in roles and 'datetime' not in roles:
                roles['time'] = col
            elif any(n in cl for n in dur_names) and 'duration' not in roles:
                # make sure it's not cost
                if not any(c in cl for c in cost_names):
                    roles['duration'] = col
            elif any(n in cl for n in type_names) and 'category' not in roles:
                roles['category'] = col

        sample = df.head(10)

        # Auto-detect by value inspection for remaining columns
        for col in cols:
            if col in roles.values():
                continue
            vals = sample[col].astype(str).str.strip()
            non_empty = vals[vals.str.len() > 0]
            if len(non_empty) == 0:
                continue

            # Detect call type by keywords
            cat_kw = ['voice','sms','text','call','incoming','outgoing','roaming','local','std','international','missed','mms']
            if 'category' not in roles and any(kw in v.lower() for v in non_empty for kw in cat_kw):
                roles['category'] = col
                continue

            # Detect datetime (combined)
            if 'datetime' not in roles:
                for v in non_empty.head(3):
                    if (' ' in v or 'T' in v) and ':' in v:
                        for fmt in ["%d-%m-%Y %H:%M:%S","%d-%m-%Y %H:%M","%Y-%m-%d %H:%M:%S","%Y-%m-%d %H:%M",
                                    "%d/%m/%Y %H:%M:%S","%d/%m/%Y %H:%M","%m/%d/%Y %H:%M:%S","%m/%d/%Y %H:%M",
                                    "%d-%m-%Y %I:%M:%S %p","%Y-%m-%dT%H:%M:%S"]:
                            try:
                                datetime.strptime(v.strip(), fmt)
                                roles['datetime'] = col
                                break
                            except:
                                continue
                    if 'datetime' in roles:
                        break

            # Detect date
            if 'date' not in roles and 'datetime' not in roles:
                for v in non_empty.head(3):
                    for fmt in ["%d-%m-%Y","%Y-%m-%d","%d/%m/%Y","%m/%d/%Y","%d.%m.%Y"]:
                        try:
                            datetime.strptime(v.strip(), fmt)
                            roles['date'] = col
                            break
                        except:
                            continue
                    if 'date' in roles:
                        break

            # Detect time
            if 'time' not in roles and 'datetime' not in roles:
                for v in non_empty.head(3):
                    for fmt in ["%H:%M:%S","%H:%M","%I:%M:%S %p","%I:%M %p"]:
                        try:
                            datetime.strptime(v.strip(), fmt)
                            roles['time'] = col
                            break
                        except:
                            continue
                    if 'time' in roles:
                        break

            # Detect phone number
            if 'number' not in roles:
                cleaned = non_empty.str.replace(r'[^0-9+]', '', regex=True)
                lens = cleaned.str.len()
                if (lens >= 8).sum() >= len(non_empty) * 0.6:
                    roles['number'] = col
                    continue

            # Detect duration (numeric, reasonable seconds range, not year-range)
            if 'duration' not in roles:
                try:
                    nums = pd.to_numeric(non_empty.str.replace(r'[^0-9.]','',regex=True), errors='coerce').dropna()
                    if len(nums) > 0:
                        mn, mx = nums.min(), nums.max()
                        if mx < 86400 and mn >= 0 and not (mn > 1990 and mx < 2100):
                            roles['duration'] = col
                except:
                    pass

        return roles

    roles = detect_roles(df)

    errors = []
    if 'number' not in roles:
        errors.append(f"phone number column (tried: called_number, b_number, phone, mobile…)")
    if 'duration' not in roles:
        errors.append(f"duration column (tried: call_duration, duration, talktime…)")
    if 'datetime' not in roles and 'date' not in roles:
        errors.append(f"date/time column (tried: call_date, call_datetime, date, time…)")

    if errors:
        raise HTTPException(400, f"Could not auto-detect: {', '.join(errors)}. Your columns: {list(df.columns)}. See CSV Format Guide in the app.")

    DATETIME_FMTS = [
        "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
        "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M",
        "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%d-%m-%Y %I:%M:%S %p"
    ]
    DATE_FMTS = ["%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d.%m.%Y", "%Y/%m/%d"]
    TIME_FMTS = ["%H:%M:%S", "%H:%M", "%I:%M:%S %p", "%I:%M %p"]

    records = []
    skipped = 0
    for idx, row in df.iterrows():
        try:
            # Parse datetime
            dt = None
            if 'datetime' in roles:
                for fmt in DATETIME_FMTS:
                    try:
                        dt = datetime.strptime(str(row[roles['datetime']]).strip(), fmt)
                        break
                    except:
                        continue
            elif 'date' in roles:
                d = None
                for fmt in DATE_FMTS:
                    try:
                        d = datetime.strptime(str(row[roles['date']]).strip(), fmt).date()
                        break
                    except:
                        continue
                if d is None:
                    skipped += 1; continue
                t_obj = None
                if 'time' in roles:
                    for fmt in TIME_FMTS:
                        try:
                            t_obj = datetime.strptime(str(row[roles['time']]).strip(), fmt).time()
                            break
                        except:
                            continue
                if t_obj is None:
                    t_obj = datetime.strptime("00:00:00", "%H:%M:%S").time()
                dt = datetime.combine(d, t_obj)
            if dt is None:
                skipped += 1; continue

            # Parse duration
            dur_raw = str(row[roles['duration']]).strip()
            cleaned = re.sub(r'[^0-9.]', '', dur_raw)
            duration = int(float(cleaned)) if cleaned else 0

            # Parse number
            num_raw = str(row[roles['number']]).strip()
            # Handle scientific notation
            if 'e' in num_raw.lower() and '.' in num_raw:
                try:
                    num_raw = str(int(float(num_raw)))
                except:
                    pass
            number = re.sub(r'[^0-9+]', '', num_raw)
            if len(number) < 5:
                skipped += 1; continue

            # Parse call type
            call_type = 'VOICE'
            if 'category' in roles:
                cat = str(row[roles['category']]).upper().strip()
                if cat in ('SMS', 'TEXT', 'MESSAGE', 'MMS'):
                    call_type = 'SMS'
                elif cat in ('INCOMING', 'IN'):
                    call_type = 'VOICE'
                else:
                    call_type = 'VOICE'

            records.append(CDRRecord(
                case_id=case_id,
                calling_number=case.subscriber_number,
                called_number=number,
                call_type=call_type,
                direction="OUTGOING",
                call_datetime=dt,
                duration_seconds=duration
            ))
        except Exception as e:
            skipped += 1
            continue

    if not records:
        raise HTTPException(400, f"No valid records parsed from {len(df)} rows (skipped {skipped}). Detected columns: {roles}. Please check the CSV Format Guide.")

    db.add_all(records)
    await db.commit()
    return {"inserted": len(records), "skipped": skipped, "message": f"Imported {len(records)} records successfully."}


@app.get("/api/cases/{case_id}/records")
async def get_records(case_id: int, page: int = 1, page_size: int = 50, db: AsyncSession = Depends(get_db)):
    offset = (page - 1) * page_size
    total = (await db.execute(
        select(func.count(CDRRecord.id)).where(CDRRecord.case_id == case_id)
    )).scalar()
    res = await db.execute(
        select(CDRRecord).where(CDRRecord.case_id == case_id)
        .order_by(CDRRecord.call_datetime.desc()).offset(offset).limit(page_size)
    )
    rows = res.scalars().all()
    return {
        "total": total,
        "page": page,
        "pages": max(1, (total + page_size - 1) // page_size),
        "records": [
            {"id": r.id, "called_number": r.called_number, "call_datetime": r.call_datetime.isoformat(),
             "duration_seconds": r.duration_seconds, "call_type": r.call_type}
            for r in rows
        ]
    }


@app.get("/api/cases/{case_id}/analysis/frequency")
async def frequency(case_id: int, db: AsyncSession = Depends(get_db)):
    res = await db.execute(
        select(CDRRecord.called_number, func.count(CDRRecord.id).label("cnt"))
        .where(CDRRecord.case_id == case_id)
        .group_by(CDRRecord.called_number)
        .order_by(func.count(CDRRecord.id).desc()).limit(30)
    )
    return [{"called_number": r.called_number, "call_count": r.cnt} for r in res.all()]


@app.get("/api/cases/{case_id}/analysis/hourly")
async def hourly(case_id: int, db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(CDRRecord.call_datetime).where(CDRRecord.case_id == case_id))
    hours = [0] * 24
    for dt in res.scalars():
        if dt:
            hours[dt.hour] += 1
    return [{"hour": i, "count": hours[i]} for i in range(24)]


@app.get("/api/cases/{case_id}/relationship-mapping")
async def relationship_mapping(case_id: int, db: AsyncSession = Depends(get_db)):
    case = (await db.execute(select(Case).where(Case.id == case_id))).scalar_one_or_none()
    if not case:
        raise HTTPException(404)
    result = await db.execute(
        select(CDRRecord.called_number, CDRRecord.call_type, CDRRecord.duration_seconds, CDRRecord.call_datetime)
        .where(CDRRecord.case_id == case_id)
    )
    rows = result.all()
    if not rows:
        return {"entities": [], "relationships": []}

    contacts = defaultdict(lambda: {"voice": 0, "sms": 0, "duration": 0, "first": None, "last": None})
    for r in rows:
        n = r.called_number
        ct = (r.call_type or '').upper()
        contacts[n]["sms" if ct == "SMS" else "voice"] += 1
        contacts[n]["duration"] += r.duration_seconds or 0
        dt = r.call_datetime
        if dt:
            if contacts[n]["first"] is None or dt < contacts[n]["first"]:
                contacts[n]["first"] = dt
            if contacts[n]["last"] is None or dt > contacts[n]["last"]:
                contacts[n]["last"] = dt

    entities = [{"id": case.subscriber_number, "type": "Subscriber", "label": f"📱 {case.subscriber_number}", "properties": {"case_number": case.case_number, "total_calls": sum(v["voice"]+v["sms"] for v in contacts.values())}}]
    relationships = []
    for number, data in contacts.items():
        entities.append({"id": number, "type": "Contact", "label": f"📞 {number}", "properties": {"voice_calls": data["voice"], "sms": data["sms"]}})
        ltype = "MIXED" if data["voice"] > 0 and data["sms"] > 0 else ("SMS" if data["sms"] > 0 else "CALLED")
        relationships.append({
            "source": case.subscriber_number, "target": number, "type": ltype,
            "weight": data["voice"] + data["sms"],
            "properties": {"voice_calls": data["voice"], "sms": data["sms"], "total_duration": data["duration"],
                           "first_seen": data["first"].isoformat() if data["first"] else None,
                           "last_seen": data["last"].isoformat() if data["last"] else None}
        })
    return {"entities": entities, "relationships": relationships}


@app.get("/api/cases/{case_id}/analysis/behavior")
async def behavior(case_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(CDRRecord).where(CDRRecord.case_id == case_id))
    records = result.scalars().all()
    if not records:
        return {"summary": {"total_anomalies": 0, "night_activity_count": 0, "spike_events": 0, "new_contacts": 0}, "top_suspicious": [], "spike_data": [], "night_heatmap": [], "event_log": []}

    df = pd.DataFrame([{"called": r.called_number, "duration": r.duration_seconds, "hour": r.call_datetime.hour, "date": r.call_datetime.date(), "datetime": r.call_datetime} for r in records])

    night = df[(df["hour"] >= 22) | (df["hour"] <= 5)]
    long_calls = df[df["duration"] > 300]
    spike_events = 0
    spike_data = []
    if df["date"].nunique() >= 2:
        daily = df.groupby("date").size().reset_index(name="count")
        baseline = daily["count"].mean()
        for _, row in daily.iterrows():
            is_spike = row["count"] > (baseline * 1.5)
            if is_spike:
                spike_events += 1
            spike_data.append({"date": row["date"].isoformat(), "count": int(row["count"]), "baseline": round(baseline, 1), "is_spike": is_spike})
    else:
        spike_data = [{"date": df["date"].iloc[0].isoformat(), "count": len(df), "baseline": len(df), "is_spike": False}]

    contact_stats = []
    total = len(df)
    for contact in df["called"].unique():
        cdf = df[df["called"] == contact]
        cnt = len(cdf)
        nr = len(cdf[(cdf["hour"] >= 22) | (cdf["hour"] <= 5)]) / max(1, cnt)
        avg = total / max(1, df["called"].nunique())
        std = df.groupby("called").size().std() or 1
        fz = (cnt - avg) / max(1, std)
        score = (nr * 5) + (max(0, fz) * 0.5)
        flags = []
        if nr > 0.3: flags.append("night_activity")
        if fz > 1.5: flags.append("frequency_spike")
        risk = "HIGH" if score > 6 else "MEDIUM" if score > 3 else "LOW"
        contact_stats.append({"number": contact, "score": round(score, 1), "risk": risk, "flags": flags})
    top_suspicious = sorted(contact_stats, key=lambda x: x["score"], reverse=True)[:10]

    agg = defaultdict(int)
    for _, row in night.iterrows():
        agg[(row["date"].isoformat(), row["hour"])] += 1
    night_heatmap = [{"day": d, "hour": h, "count": c} for (d, h), c in agg.items()]

    event_log = []
    for _, row in night.head(50).iterrows():
        event_log.append({"timestamp": row["datetime"].isoformat(), "number": row["called"], "type": "night_activity", "description": f"Call at {row['datetime'].strftime('%H:%M')} (unusual hour)"})
    for _, row in long_calls.head(20).iterrows():
        event_log.append({"timestamp": row["datetime"].isoformat(), "number": row["called"], "type": "long_call", "description": f"Long call: {row['duration']}s (>5 min)"})
    for s in spike_data:
        if s.get("is_spike"):
            event_log.append({"timestamp": s["date"], "number": "—", "type": "spike", "description": f"Volume spike: {s['count']} calls vs baseline {s['baseline']}"})

    total_anomalies = len(event_log)
    if total_anomalies == 0:
        return {"summary": {"total_anomalies": 0, "night_activity_count": 0, "spike_events": 0, "new_contacts": 0}, "top_suspicious": [], "spike_data": spike_data, "night_heatmap": [], "event_log": []}

    return {
        "summary": {"total_anomalies": total_anomalies, "night_activity_count": len(night), "spike_events": spike_events, "new_contacts": 0},
        "top_suspicious": top_suspicious,
        "spike_data": spike_data,
        "night_heatmap": night_heatmap[:50],
        "event_log": event_log[:60]
    }


# ---- GEOLOCATION — PROPER OpenCellID SUPPORT ----
@app.post("/api/geolocation/cell")
async def cell_location(payload: dict):
    mcc = str(payload.get("mcc", "")).strip()
    mnc = str(payload.get("mnc", "")).strip()
    lac = str(payload.get("lac", "")).strip()
    cellid = str(payload.get("cellid", "")).strip()
    radio = payload.get("radio", "lte").strip()
    token = payload.get("token", "").strip()

    if not all([mcc, mnc, lac, cellid]):
        raise HTTPException(400, "mcc, mnc, lac, and cellid are required.")

    # Use provided token first, then env var
    api_key = token or os.environ.get("OPENCELLID_KEY", "")

    if api_key:
        async with httpx.AsyncClient(timeout=8.0) as client:
            # Try OpenCellID v3 API (primary)
            try:
                url = f"https://opencellid.org/cell/get?key={api_key}&mcc={mcc}&mnc={mnc}&lac={lac}&cellid={cellid}&radio={radio}&format=json"
                resp = await client.get(url)
                if resp.status_code == 200:
                    data = resp.json()
                    if "lat" in data and "lon" in data:
                        return {
                            "lat": float(data["lat"]),
                            "lon": float(data["lon"]),
                            "accuracy": data.get("range", None),
                            "source": "OpenCellID"
                        }
                    elif "error" in data:
                        # Known errors: 404 = not found, 403 = bad token
                        if data.get("error") == 404:
                            raise HTTPException(404, f"Cell tower not found in OpenCellID database. (MCC:{mcc} MNC:{mnc} LAC:{lac} CID:{cellid})")
                        elif data.get("error") == 403:
                            raise HTTPException(403, "Invalid OpenCellID API token.")
                        else:
                            raise HTTPException(400, f"OpenCellID error: {data}")
            except HTTPException:
                raise
            except Exception as e:
                pass

            # Try UnwiredLabs (fallback with same token format sometimes)
            try:
                body = {"token": api_key, "radio": radio, "mcc": int(mcc), "mnc": int(mnc),
                        "cells": [{"lac": int(lac), "cid": int(cellid)}], "address": 1}
                resp2 = await client.post("https://us1.unwiredlabs.com/v2/process.php", json=body)
                if resp2.status_code == 200:
                    d2 = resp2.json()
                    if d2.get("status") == "ok" and "lat" in d2:
                        return {
                            "lat": float(d2["lat"]),
                            "lon": float(d2["lon"]),
                            "accuracy": d2.get("accuracy"),
                            "source": "UnwiredLabs"
                        }
            except:
                pass

    raise HTTPException(404, f"Could not locate cell tower (MCC:{mcc} MNC:{mnc} LAC:{lac} CID:{cellid}). Provide a valid OpenCellID API token from https://opencellid.org")


if __name__ == "__main__":
    import uvicorn
    print("=" * 55)
    print("  VARUNA CDR Intelligence Platform")
    print("  http://localhost:8001")
    print("=" * 55)
    uvicorn.run(app, host="127.0.0.1", port=8001, log_level="info")
