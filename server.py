import copy
import json
import math
import shutil
import sqlite3
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
DB_PATH = APP_DIR / "journal.db"
ATTACH_DIR = APP_DIR / "attachments"
ATTACH_DIR.mkdir(parents=True, exist_ok=True)

EXIT_REASONS = {
    0: "manual",
    1: "mobile",
    2: "web",
    3: "expert",
    4: "SL",
    5: "TP",
    6: "stop-out",
}

app = FastAPI(title="Local MT5 Trading Journal")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
app.mount("/attachments", StaticFiles(directory=ATTACH_DIR), name="attachments")


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trade_journals (
                pid INTEGER PRIMARY KEY,
                pre_trade TEXT NOT NULL DEFAULT '',
                post_trade TEXT NOT NULL DEFAULT '',
                comments TEXT NOT NULL DEFAULT '',
                tv_link TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trade_attachments (
                id TEXT PRIMARY KEY,
                pid INTEGER NOT NULL,
                filename TEXT NOT NULL,
                caption TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS week_notes (
                week_key TEXT PRIMARY KEY,
                note TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chart_drawings (
                chart_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )


init_db()


def load_config() -> dict:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg["mt5_files"] = str(Path(cfg["mt5_files"]).expanduser())
    cfg["export_dest"] = str(Path(cfg["export_dest"]).expanduser())
    cfg["obsidian_vault"] = str(Path(cfg["obsidian_vault"]).expanduser())
    cfg.setdefault("journal_dir", "Trading/Journal")
    return cfg


def safe_float(v, default=0.0) -> float:
    try:
        x = float(v)
        return default if (math.isnan(x) or math.isinf(x)) else x
    except Exception:
        return default


def iso_week_key(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def load_deals(files_dir: Path) -> pd.DataFrame:
    deals_path = files_dir / "deals.csv"
    if not deals_path.exists():
        raise FileNotFoundError(f"deals.csv not found in {files_dir}")
    df = pd.read_csv(deals_path)
    df["time"] = pd.to_datetime(df["time"], unit="s")
    for col in ("commission", "swap", "fee", "profit"):
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
    df["net"] = df["profit"] + df["commission"] + df["swap"] + df["fee"]
    return df.sort_values(["time", "ticket"]).reset_index(drop=True)


def build_trades(deals: pd.DataFrame) -> list[dict]:
    trades = []
    trading = deals[deals["type"].isin([0, 1]) & (deals["position_id"] > 0)]
    for pid, g in trading.groupby("position_id"):
        ins = g[g["entry"] == 0]
        outs = g[g["entry"].isin([1, 2, 3])]
        if ins.empty or outs.empty:
            continue
        if outs["volume"].sum() < ins["volume"].sum() - 1e-8:
            continue

        def vwap(d):
            w = d["volume"].to_numpy(dtype=float)
            p = d["price"].to_numpy(dtype=float)
            return float(np.average(p, weights=w)) if w.sum() > 0 else float(p[-1])

        def first_nonzero(col):
            vals = list(ins[col]) + list(outs[col])
            return next((float(v) for v in vals if pd.notna(v) and float(v) > 0), 0.0)

        first, last = ins.iloc[0], outs.iloc[-1]
        entry = vwap(ins)
        exit_price = vwap(outs)
        sl = round(first_nonzero("sl"), 6)
        tp = round(first_nonzero("tp"), 6)
        net = float(g["net"].sum())
        opened = pd.Timestamp(first["time"])
        closed = pd.Timestamp(last["time"])
        symbol = str(first["symbol"])
        direction = "buy" if int(first["type"]) == 0 else "sell"
        closed_date = closed.date()

        trades.append({
            "pid": int(pid),
            "symbol": symbol,
            "direction": direction,
            "lots": round(float(ins["volume"].sum()), 2),
            "entry": round(entry, 6),
            "exit": round(exit_price, 6),
            "sl": sl,
            "tp": tp,
            "opened": opened.isoformat(),
            "opened_ts": int(opened.timestamp()),
            "closed": closed.isoformat(),
            "closed_ts": int(closed.timestamp()),
            "day": closed_date.isoformat(),
            "week_key": iso_week_key(closed_date),
            "hour": int(closed.hour),
            "weekday": int(closed.weekday()),
            "duration_min": int((closed - opened).total_seconds() // 60),
            "exit_reason": EXIT_REASONS.get(int(last["reason"]), str(int(last["reason"]))),
            "commission": round(float(g["commission"].sum()), 2),
            "swap": round(float(g["swap"].sum()), 2),
            "fee": round(float(g["fee"].sum()), 2),
            "pnl_rub": round(net, 2),
            "result": "win" if net > 0.005 else "loss" if net < -0.005 else "breakeven",
        })
    return sorted(trades, key=lambda t: t["closed"])


def get_journal_maps() -> tuple[dict, dict, dict]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        journals = {
            r["pid"]: dict(r)
            for r in conn.execute("SELECT * FROM trade_journals").fetchall()
        }
        attachments: dict[int, list[dict]] = {}
        for r in conn.execute(
            "SELECT * FROM trade_attachments ORDER BY created_at DESC"
        ).fetchall():
            attachments.setdefault(r["pid"], []).append({
                "id": r["id"],
                "filename": r["filename"],
                "url": f"/attachments/{r['pid']}/{r['filename']}",
                "caption": r["caption"],
                "created_at": r["created_at"],
            })
        weeks = {
            r["week_key"]: dict(r)
            for r in conn.execute("SELECT * FROM week_notes").fetchall()
        }
    return journals, attachments, weeks


_DATA_CACHE: dict = {}


def get_trades_cached(files_dir: Path):
    """Parse deals.csv only when the file changed (the UI calls the API a lot)."""
    path = files_dir / "deals.csv"
    stamp = (path.stat().st_mtime_ns, path.stat().st_size) if path.exists() else None
    hit = _DATA_CACHE.get(str(files_dir))
    if hit and stamp is not None and hit["stamp"] == stamp:
        return hit["deals"], copy.deepcopy(hit["trades"])
    deals = load_deals(files_dir)  # raises FileNotFoundError when missing
    trades = build_trades(deals)
    _DATA_CACHE[str(files_dir)] = {"stamp": stamp, "deals": deals, "trades": trades}
    return deals, copy.deepcopy(trades)


def compute_dataset(files_dir: Path) -> dict:
    deals, trades = get_trades_cached(files_dir)
    journals, attachments, week_notes = get_journal_maps()

    account = {}
    acc_path = files_dir / "account.csv"
    if acc_path.exists():
        row = pd.read_csv(acc_path).iloc[0].to_dict()
        account = {
            "login": str(row.get("login", "")),
            "server": str(row.get("server", "")),
            "currency": str(row.get("currency", "RUB")),
            "balance": round(safe_float(row.get("balance")), 2),
            "equity": round(safe_float(row.get("equity")), 2),
        }

    by_day: dict[str, dict] = {}
    day_balances: dict[str, float] = {}
    for t in trades:
        day = t["day"]
        if day not in day_balances:
            ts = pd.Timestamp(day)
            day_balances[day] = float(deals.loc[deals["time"] < ts, "net"].sum())
        rec = by_day.setdefault(day, {
            "date": day,
            "week_key": t["week_key"],
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "pnl_rub": 0.0,
            "balance_start": round(day_balances[day], 2),
            "pnl_pct": 0.0,
        })
        rec["trades"] += 1
        if t["result"] == "win":
            rec["wins"] += 1
        elif t["result"] == "loss":
            rec["losses"] += 1
        rec["pnl_rub"] = round(rec["pnl_rub"] + t["pnl_rub"], 2)

    for day, rec in by_day.items():
        base = rec["balance_start"]
        rec["pnl_pct"] = round((rec["pnl_rub"] / base) * 100.0, 3) if base > 0 else 0.0

    for t in trades:
        rec = by_day.get(t["day"], {})
        base = rec.get("balance_start", 0.0)
        t["pnl_pct"] = round((t["pnl_rub"] / base) * 100.0, 3) if base > 0 else 0.0
        t["balance_start"] = round(base, 2)
        j = journals.get(t["pid"], {})
        t["journal"] = {
            "pre_trade": j.get("pre_trade", ""),
            "post_trade": j.get("post_trade", ""),
            "comments": j.get("comments", ""),
            "tv_link": j.get("tv_link", ""),
            "updated_at": j.get("updated_at", ""),
        }
        t["attachments"] = attachments.get(t["pid"], [])

    # Equity & drawdown
    equity_curve = []
    running_pnl = 0.0
    peak_pnl = 0.0
    max_dd_rub = 0.0
    for t in trades:
        running_pnl += t["pnl_rub"]
        peak_pnl = max(peak_pnl, running_pnl)
        dd_rub = running_pnl - peak_pnl
        max_dd_rub = min(max_dd_rub, dd_rub)
        equity_curve.append({
            "time": t["closed"][:16].replace("T", " "),
            "pnl_rub": round(running_pnl, 2),
            "drawdown_rub": round(dd_rub, 2),
        })

    # Breakdowns
    by_symbol: dict[str, dict] = {}
    by_exit: dict[str, dict] = {}
    by_side: dict[str, dict] = {}
    by_weekday = [0.0] * 7
    by_hour = {str(h): 0.0 for h in range(24)}
    durations_vs_pnl = []

    for t in trades:
        s = by_symbol.setdefault(t["symbol"], {"symbol": t["symbol"], "trades": 0, "wins": 0, "pnl_rub": 0.0})
        s["trades"] += 1
        s["wins"] += 1 if t["result"] == "win" else 0
        s["pnl_rub"] = round(s["pnl_rub"] + t["pnl_rub"], 2)

        e = by_exit.setdefault(t["exit_reason"], {"reason": t["exit_reason"], "trades": 0, "pnl_rub": 0.0})
        e["trades"] += 1
        e["pnl_rub"] = round(e["pnl_rub"] + t["pnl_rub"], 2)

        d = by_side.setdefault(t["direction"], {"side": t["direction"], "trades": 0, "wins": 0, "pnl_rub": 0.0})
        d["trades"] += 1
        d["wins"] += 1 if t["result"] == "win" else 0
        d["pnl_rub"] = round(d["pnl_rub"] + t["pnl_rub"], 2)

        by_weekday[t["weekday"]] = round(by_weekday[t["weekday"]] + t["pnl_rub"], 2)
        by_hour[str(t["hour"])] = round(by_hour[str(t["hour"])] + t["pnl_rub"], 2)
        durations_vs_pnl.append({
            "pid": t["pid"],
            "symbol": t["symbol"],
            "duration_min": t["duration_min"],
            "pnl_rub": t["pnl_rub"],
        })

    gross_win = sum(t["pnl_rub"] for t in trades if t["pnl_rub"] > 0)
    gross_loss = abs(sum(t["pnl_rub"] for t in trades if t["pnl_rub"] < 0))
    wins_count = sum(1 for t in trades if t["result"] == "win")

    kpis = {
        "total_trades": len(trades),
        "win_rate": round((wins_count / len(trades)) * 100.0, 1) if trades else 0.0,
        "net_pnl_rub": round(sum(t["pnl_rub"] for t in trades), 2),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "max_drawdown_rub": round(max_dd_rub, 2),
        "trading_days": len(by_day),
        "total_costs_rub": round(sum(t["commission"] + t["swap"] + t["fee"] for t in trades), 2),
    }

    months = sorted({d[:7] for d in by_day.keys()})
    return {
        "account": account,
        "kpis": kpis,
        "trades": trades,
        "trades_by_pid": {t["pid"]: t for t in trades},
        "by_day": by_day,
        "months": months,
        "equity_curve": equity_curve,
        "analytics": {
            "by_symbol": sorted(by_symbol.values(), key=lambda x: x["pnl_rub"], reverse=True),
            "by_exit": sorted(by_exit.values(), key=lambda x: x["pnl_rub"], reverse=True),
            "by_side": list(by_side.values()),
            "by_weekday": by_weekday,
            "by_hour": by_hour,
            "durations_vs_pnl": durations_vs_pnl,
        },
        "week_notes": week_notes,
    }


class ExportRequest(BaseModel):
    dest_folder: Optional[str] = None


class TradeJournalPayload(BaseModel):
    pre_trade: str = ""
    post_trade: str = ""
    comments: str = ""
    tv_link: str = ""


class WeekNotePayload(BaseModel):
    note: str = ""


@app.get("/")
def index():
    return FileResponse(APP_DIR / "static" / "index.html")


@app.get("/api/overview")
def api_overview():
    cfg = load_config()
    try:
        data = compute_dataset(Path(cfg["mt5_files"]))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {
        "config": cfg,
        "account": data["account"],
        "kpis": data["kpis"],
        "months": data["months"],
        "equity_curve": data["equity_curve"],
        "analytics": data["analytics"],
    }


@app.get("/api/month")
def api_month(ym: Optional[str] = None):
    cfg = load_config()
    data = compute_dataset(Path(cfg["mt5_files"]))
    months = data["months"]
    if not months:
        return {"month": None, "weeks": []}
    target = ym if ym in months else months[-1]
    year, month = map(int, target.split("-"))

    first_day = date(year, month, 1)
    last_day = (
        date(year + 1, 1, 1) - timedelta(days=1)
        if month == 12
        else date(year, month + 1, 1) - timedelta(days=1)
    )
    grid_start = first_day - timedelta(days=first_day.weekday())
    grid_end = last_day + timedelta(days=(6 - last_day.weekday()))

    by_day = data["by_day"]
    weeks = []
    cursor = grid_start
    while cursor <= grid_end:
        week_start = cursor
        week_key = iso_week_key(week_start)
        days = []
        week_rub = 0.0
        week_pct_sum = 0.0
        week_base = 0.0
        has_data = False
        for _ in range(7):
            key = cursor.isoformat()
            rec = by_day.get(key)
            in_month = (cursor.year == year and cursor.month == month)
            if rec and rec["trades"] > 0:
                has_data = True
                week_rub += rec["pnl_rub"]
                week_pct_sum += rec["pnl_pct"]
                if week_base <= 0 and rec["balance_start"] > 0:
                    week_base = rec["balance_start"]
                days.append({
                    "date": key,
                    "day": cursor.day,
                    "in_month": in_month,
                    "has_trade": True,
                    "pnl_rub": rec["pnl_rub"],
                    "pnl_pct": rec["pnl_pct"],
                    "trades": rec["trades"],
                })
            else:
                days.append({
                    "date": key,
                    "day": cursor.day,
                    "in_month": in_month,
                    "has_trade": False,
                    "pnl_rub": 0.0,
                    "pnl_pct": None,
                    "trades": 0,
                })
            cursor += timedelta(days=1)

        week_pct = (week_rub / week_base) * 100.0 if week_base > 0 else week_pct_sum
        weeks.append({
            "week_key": week_key,
            "week_start": week_start.isoformat(),
            "week_end": (week_start + timedelta(days=6)).isoformat(),
            "days": days,
            "has_data": has_data,
            "week_pnl_rub": round(week_rub, 2),
            "week_pnl_pct": round(week_pct, 2) if has_data else None,
            "is_green": week_rub >= 0 if has_data else None,
        })

    return {"month": target, "months": months, "weeks": weeks}


@app.get("/api/weeks/{week_key}")
def api_week_detail(week_key: str):
    cfg = load_config()
    data = compute_dataset(Path(cfg["mt5_files"]))
    rows = [t for t in data["trades"] if t["week_key"] == week_key]
    wins = sum(1 for t in rows if t["result"] == "win")
    losses = sum(1 for t in rows if t["result"] == "loss")
    pnl_rub = round(sum(t["pnl_rub"] for t in rows), 2)
    days = sorted({t["day"] for t in rows})
    base = data["by_day"][days[0]]["balance_start"] if days else 0.0
    pnl_pct = round((pnl_rub / base) * 100.0, 2) if base > 0 else 0.0
    best = max(rows, key=lambda t: t["pnl_rub"], default=None)
    worst = min(rows, key=lambda t: t["pnl_rub"], default=None)
    note_rec = data["week_notes"].get(week_key, {})
    return {
        "week_key": week_key,
        "trades_count": len(rows),
        "wins": wins,
        "losses": losses,
        "win_rate": round((wins / len(rows)) * 100.0, 1) if rows else 0.0,
        "pnl_rub": pnl_rub,
        "pnl_pct": pnl_pct,
        "best_trade": best,
        "worst_trade": worst,
        "note": note_rec.get("note", ""),
        "updated_at": note_rec.get("updated_at", ""),
        "trades": list(reversed(rows)),
    }


@app.post("/api/weeks/{week_key}/note")
def api_save_week_note(week_key: str, payload: WeekNotePayload):
    now = datetime.now().isoformat(timespec="seconds")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO week_notes (week_key, note, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(week_key) DO UPDATE SET note = excluded.note, updated_at = excluded.updated_at
            """,
            (week_key, payload.note, now),
        )
    return {"status": "ok", "week_key": week_key, "updated_at": now}


@app.get("/api/trades")
def api_trades(
    symbol: Optional[str] = None,
    result: Optional[str] = None,
    month: Optional[str] = None,
    week_key: Optional[str] = None,
):
    cfg = load_config()
    data = compute_dataset(Path(cfg["mt5_files"]))
    rows = data["trades"]
    if symbol:
        rows = [r for r in rows if r["symbol"].lower() == symbol.lower()]
    if result:
        rows = [r for r in rows if r["result"] == result.lower()]
    if week_key:
        rows = [r for r in rows if r["week_key"] == week_key]
    elif month:
        rows = [r for r in rows if r["day"].startswith(month)]
    return {"trades": list(reversed(rows))}


@app.get("/api/trades/{pid}/rates")
def api_trade_rates(pid: int, tf: str = "H1"):
    cfg = load_config()
    mt5_dir = Path(cfg["mt5_files"])
    try:
        _, all_trades = get_trades_cached(mt5_dir)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    trade = next((t for t in all_trades if t["pid"] == pid), None)
    available = sorted(p.stem.split("_")[-1] for p in mt5_dir.glob(f"rates_{pid}_*.csv"))
    csv_path = mt5_dir / f"rates_{pid}_{tf}.csv"
    candles = []
    if csv_path.exists():
        df = pd.read_csv(csv_path)
        candles = [
            {"time": int(t), "open": float(o), "high": float(h), "low": float(lo), "close": float(c)}
            for t, o, h, lo, c in zip(df["time"], df["open"], df["high"], df["low"], df["close"])
        ]
    return {
        "tf": tf,
        "available_tfs": available,
        "candles": candles,
        "trade": trade,
    }


@app.post("/api/trades/{pid}/journal")
def api_save_trade_journal(pid: int, payload: TradeJournalPayload):
    now = datetime.now().isoformat(timespec="seconds")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO trade_journals (pid, pre_trade, post_trade, comments, tv_link, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(pid) DO UPDATE SET
                pre_trade = excluded.pre_trade,
                post_trade = excluded.post_trade,
                comments = excluded.comments,
                tv_link = excluded.tv_link,
                updated_at = excluded.updated_at
            """,
            (pid, payload.pre_trade, payload.post_trade, payload.comments, payload.tv_link, now),
        )
    return {"status": "ok", "pid": pid, "updated_at": now}


@app.post("/api/trades/{pid}/attachments")
async def api_upload_attachment(pid: int, file: UploadFile = File(...), caption: str = ""):
    ext = Path(file.filename or "chart.png").suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
        ext = ".png"
    att_id = uuid.uuid4().hex[:10]
    filename = f"{att_id}{ext}"
    target_dir = ATTACH_DIR / str(pid)
    target_dir.mkdir(parents=True, exist_ok=True)
    content = await file.read()
    (target_dir / filename).write_bytes(content)

    now = datetime.now().isoformat(timespec="seconds")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO trade_attachments (id, pid, filename, caption, created_at) VALUES (?, ?, ?, ?, ?)",
            (att_id, pid, filename, caption, now),
        )
    return {
        "id": att_id,
        "pid": pid,
        "filename": filename,
        "url": f"/attachments/{pid}/{filename}",
        "caption": caption,
        "created_at": now,
    }


@app.delete("/api/attachments/{att_id}")
def api_delete_attachment(att_id: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT pid, filename FROM trade_attachments WHERE id = ?", (att_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Attachment not found")
        conn.execute("DELETE FROM trade_attachments WHERE id = ?", (att_id,))
    (ATTACH_DIR / str(row["pid"]) / row["filename"]).unlink(missing_ok=True)
    return {"status": "ok", "id": att_id}


@app.post("/api/export")
def api_export(req: ExportRequest):
    cfg = load_config()
    src = Path(cfg["mt5_files"])
    if not (src / "deals.csv").exists():
        raise HTTPException(status_code=404, detail="deals.csv not found in MT5 files folder")

    dest_root = Path(req.dest_folder or cfg["export_dest"]).expanduser()
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    snapshot_dir = dest_root / f"mt5_export_{stamp}"
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    copied = 0
    for pattern in ("deals.csv", "account.csv", "rates_*.csv"):
        for f in src.glob(pattern):
            shutil.copy2(f, snapshot_dir / f.name)
            copied += 1

    latest_dir = dest_root / "latest"
    if latest_dir.exists():
        shutil.rmtree(latest_dir)
    shutil.copytree(snapshot_dir, latest_dir)

    data = compute_dataset(src)
    return {
        "status": "ok",
        "copied_files": copied,
        "snapshot_dir": str(snapshot_dir),
        "total_trades": data["kpis"]["total_trades"],
    }




class DrawingsPayload(BaseModel):
    drawings: list[dict] = []


@app.get("/api/drawings/{chart_key}")
def api_get_drawings(chart_key: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT payload, updated_at FROM chart_drawings WHERE chart_key = ?",
            (chart_key,),
        ).fetchone()
    if not row:
        return {"chart_key": chart_key, "drawings": [], "updated_at": ""}
    return {
        "chart_key": chart_key,
        "drawings": json.loads(row["payload"] or "[]"),
        "updated_at": row["updated_at"],
    }


@app.post("/api/drawings/{chart_key}")
def api_save_drawings(chart_key: str, payload: DrawingsPayload):
    now = datetime.now().isoformat(timespec="seconds")
    encoded = json.dumps(payload.drawings)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO chart_drawings (chart_key, payload, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(chart_key) DO UPDATE SET
                payload = excluded.payload,
                updated_at = excluded.updated_at
            """,
            (chart_key, encoded, now),
        )
    return {"status": "ok", "chart_key": chart_key, "updated_at": now}


# ---------------------------------------------------------------------------
# Weekly plans: every ISO week has pages, a page is text and screenshot blocks
# in any order. Stored in the app database and optionally saved to Obsidian.
# ---------------------------------------------------------------------------
import io
import re

try:
    from PIL import Image, ImageOps
except Exception:  # Pillow is optional: without it screenshots are stored as uploaded
    Image = None

PLAN_DIR = ATTACH_DIR / "plans"
WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})$")
MAX_UPLOAD = 25 * 1024 * 1024
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def init_plan_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS plan_pages (
                id TEXT PRIMARY KEY,
                week_key TEXT NOT NULL,
                title TEXT NOT NULL,
                position INTEGER NOT NULL DEFAULT 0,
                blocks TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_plan_pages_week ON plan_pages(week_key)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS plan_images (
                id TEXT PRIMARY KEY,
                page_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )


init_plan_db()


class PlanNewPage(BaseModel):
    title: str = "Untitled"


class PlanPagePayload(BaseModel):
    title: Optional[str] = None
    blocks: Optional[list[dict]] = None


def _week_or_400(week_key: str) -> tuple[int, int]:
    m = WEEK_RE.match(week_key)
    if not m:
        raise HTTPException(status_code=400, detail="Week must look like 2026-W52")
    try:
        date.fromisocalendar(int(m[1]), int(m[2]), 1)
    except ValueError:
        raise HTTPException(status_code=400, detail="That week does not exist")
    return int(m[1]), int(m[2])


def _page_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    files = {
        r["id"]: r["filename"]
        for r in conn.execute("SELECT id, filename FROM plan_images WHERE page_id = ?", (row["id"],))
    }
    blocks = []
    for b in json.loads(row["blocks"] or "[]"):
        if b.get("type") == "image":
            name = files.get(b.get("image_id"))
            if not name:
                continue
            b = {**b, "url": f"/attachments/plans/{row['id']}/{name}"}
        blocks.append(b)
    return {
        "id": row["id"],
        "week_key": row["week_key"],
        "title": row["title"],
        "position": row["position"],
        "blocks": blocks,
        "updated_at": row["updated_at"],
    }


def _clean_blocks(conn: sqlite3.Connection, page_id: str, blocks: list) -> list:
    known = {r[0] for r in conn.execute("SELECT id FROM plan_images WHERE page_id = ?", (page_id,))}
    out = []
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        bid = str(b.get("id") or uuid.uuid4().hex[:8])[:32]
        if b.get("type") == "text":
            out.append({"id": bid, "type": "text", "text": str(b.get("text", ""))[:200_000]})
        elif b.get("type") == "image" and b.get("image_id") in known:
            out.append(
                {"id": bid, "type": "image", "image_id": b["image_id"], "caption": str(b.get("caption", ""))[:500]}
            )
    return out


@app.get("/api/plans")
def api_plans():
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, week_key, title, updated_at FROM plan_pages ORDER BY week_key DESC, position, created_at"
        ).fetchall()
    weeks: dict[str, list] = {}
    for r in rows:
        weeks.setdefault(r["week_key"], []).append(
            {"id": r["id"], "title": r["title"], "updated_at": r["updated_at"]}
        )
    return {"weeks": [{"week_key": k, "pages": v} for k, v in weeks.items()]}


@app.get("/api/plans/{week_key}")
def api_plan_week(week_key: str):
    _week_or_400(week_key)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM plan_pages WHERE week_key = ? ORDER BY position, created_at", (week_key,)
        ).fetchall()
        return {"week_key": week_key, "pages": [_page_out(conn, r) for r in rows]}


@app.post("/api/plans/{week_key}/pages")
def api_plan_new_page(week_key: str, payload: PlanNewPage):
    _week_or_400(week_key)
    page_id = uuid.uuid4().hex[:10]
    now = datetime.now().isoformat(timespec="seconds")
    title = (payload.title or "Untitled").strip()[:120] or "Untitled"
    first = json.dumps([{"id": uuid.uuid4().hex[:8], "type": "text", "text": ""}])
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        pos = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM plan_pages WHERE week_key = ?", (week_key,)
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO plan_pages (id, week_key, title, position, blocks, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (page_id, week_key, title, pos, first, now, now),
        )
        row = conn.execute("SELECT * FROM plan_pages WHERE id = ?", (page_id,)).fetchone()
        return _page_out(conn, row)


@app.put("/api/plan-pages/{page_id}")
def api_plan_save_page(page_id: str, payload: PlanPagePayload):
    now = datetime.now().isoformat(timespec="seconds")
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM plan_pages WHERE id = ?", (page_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Page not found")
        title = row["title"] if payload.title is None else (payload.title.strip()[:120] or "Untitled")
        blocks = row["blocks"] if payload.blocks is None else json.dumps(_clean_blocks(conn, page_id, payload.blocks))
        conn.execute(
            "UPDATE plan_pages SET title = ?, blocks = ?, updated_at = ? WHERE id = ?",
            (title, blocks, now, page_id),
        )
    return {"status": "ok", "id": page_id, "updated_at": now}


@app.delete("/api/plan-pages/{page_id}")
def api_plan_delete_page(page_id: str):
    with sqlite3.connect(DB_PATH) as conn:
        found = conn.execute("SELECT 1 FROM plan_pages WHERE id = ?", (page_id,)).fetchone()
        if not found:
            raise HTTPException(status_code=404, detail="Page not found")
        conn.execute("DELETE FROM plan_images WHERE page_id = ?", (page_id,))
        conn.execute("DELETE FROM plan_pages WHERE id = ?", (page_id,))
    shutil.rmtree(PLAN_DIR / page_id, ignore_errors=True)
    return {"status": "ok", "id": page_id}


def _store_image(content: bytes, ext: str) -> tuple[bytes, str]:
    """Shrink very large screenshots (phone screenshots are huge). Falls back to the original."""
    if Image is None:
        return content, ext
    try:
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(content)))
        if max(im.size) > 2400:
            im.thumbnail((2400, 2400), Image.LANCZOS)
        buf = io.BytesIO()
        if ext == ".png" or im.mode in ("RGBA", "LA", "P"):
            im.save(buf, "PNG", optimize=True)
            return buf.getvalue(), ".png"
        im.convert("RGB").save(buf, "JPEG", quality=90, optimize=True)
        return buf.getvalue(), ".jpg"
    except Exception:
        return content, ext


@app.post("/api/plan-pages/{page_id}/images")
async def api_plan_upload_image(page_id: str, file: UploadFile = File(...)):
    with sqlite3.connect(DB_PATH) as conn:
        if not conn.execute("SELECT 1 FROM plan_pages WHERE id = ?", (page_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Page not found")
    content = await file.read()
    if len(content) > MAX_UPLOAD:
        raise HTTPException(status_code=413, detail="Image is larger than 25 MB")
    ext = Path(file.filename or "shot.png").suffix.lower()
    if ext not in IMAGE_EXTS:
        ext = ".png"
    content, ext = _store_image(content, ext)
    image_id = uuid.uuid4().hex[:10]
    filename = f"{image_id}{ext}"
    target = PLAN_DIR / page_id
    target.mkdir(parents=True, exist_ok=True)
    (target / filename).write_bytes(content)
    now = datetime.now().isoformat(timespec="seconds")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO plan_images (id, page_id, filename, created_at) VALUES (?, ?, ?, ?)",
            (image_id, page_id, filename, now),
        )
    return {"id": image_id, "url": f"/attachments/plans/{page_id}/{filename}", "bytes": len(content)}


@app.delete("/api/plan-images/{image_id}")
def api_plan_delete_image(image_id: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT page_id, filename FROM plan_images WHERE id = ?", (image_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Image not found")
        conn.execute("DELETE FROM plan_images WHERE id = ?", (image_id,))
    (PLAN_DIR / row["page_id"] / row["filename"]).unlink(missing_ok=True)
    return {"status": "ok", "id": image_id}


def _safe_name(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|#^\[\]]', " ", s)).strip()[:80]


@app.post("/api/plans/{week_key}/export")
def api_plan_export(week_key: str):
    """Write the week's pages as Markdown notes (plus images) into the Obsidian week folder."""
    year, week = _week_or_400(week_key)
    cfg = load_config()
    vault = Path(cfg["obsidian_vault"])
    if not vault.exists():
        raise HTTPException(status_code=400, detail=f"Obsidian vault folder not found: {vault}. Check obsidian_vault in config.json")
    mon = date.fromisocalendar(year, week, 1)
    sun = mon + timedelta(days=6)
    folder = (
        vault / cfg.get("journal_dir", "Trading/Journal") / str(mon.year) / f"Q{(mon.month - 1) // 3 + 1}"
        / f"W{week:02d} ({mon:%d.%m}-{sun:%d.%m})" / "Plan"
    )
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM plan_pages WHERE week_key = ? ORDER BY position, created_at", (week_key,)
        ).fetchall()
        pages = [_page_out(conn, r) for r in rows]
    if not pages:
        raise HTTPException(status_code=404, detail="This week has no plan pages yet")

    assets = folder / "assets"
    folder.mkdir(parents=True, exist_ok=True)
    used: set[str] = set()
    written, skipped, image_count = [], [], 0
    for n, page in enumerate(pages, start=1):
        name = _safe_name(page["title"]) or f"Page {n}"
        while name.lower() in used:
            name += " 2"
        used.add(name.lower())
        target = folder / f"{name}.md"
        if target.exists() and "source: mt5-journal" not in target.read_text(encoding="utf-8", errors="ignore")[:600]:
            skipped.append(f"{target.name} already exists and was written by you, so it was kept; the plan was saved as '{name} (app).md'")
            target = folder / f"{name} (app).md"
        lines = [
            "---", "type: plan", f"week: {week_key}", f"page: {page['title']}", "source: mt5-journal",
            f"updated: {page['updated_at']}", "---", f"# {page['title']}", "",
        ]
        slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower() or f"page-{n}"
        shots = 0
        for b in page["blocks"]:
            if b["type"] == "text":
                if b["text"].strip():
                    lines += [b["text"].rstrip(), ""]
            else:
                src = PLAN_DIR / page["id"] / Path(b["url"]).name
                if not src.exists():
                    continue
                shots += 1
                image_count += 1
                assets.mkdir(parents=True, exist_ok=True)
                dest_name = f"{week_key}_{slug}_{shots:02d}{src.suffix}"
                shutil.copyfile(src, assets / dest_name)
                lines += [f"![[{dest_name}]]"]
                if b.get("caption"):
                    lines += [f"*{b['caption']}*"]
                lines += [""]
        target.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        written.append(target.name)
    return {"status": "ok", "folder": str(folder), "pages": len(written), "images": image_count, "files": written, "skipped": skipped}
