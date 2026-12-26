# Local MT5 Trading Journal (macOS Web App)

A local-first FastAPI + Lightweight Charts dashboard that reads MetaTrader 5 trade history and candle exports, displays a Monday–Sunday spillover calendar with weekly P&L %, lets you draw on charts with OHLC magnet snapping, stores pre/post-trade notes and pasted TradingView screenshots in SQLite, and exports timestamped snapshots to a folder.

> **Compatibility note:** This pipeline was originally developed and tested on an **Intel Mac running macOS Sonoma** using MetaTrader 5 under Wine. It can also work on Apple Silicon (M-series) Macs or Windows with path adjustments, though you should test your own terminal, EA/script behavior, and `.venv` setup before relying on it.

---

## Project Structure

```text
TradingApp/
├── .gitignore
├── .venv/
├── attachments/          # Pasted TradingView screenshots (gitignored)
├── config.json           # Local paths (gitignored)
├── exports/              # Snapshot exports + latest/ (gitignored)
├── journal.db            # SQLite notes, drawings, attachments (gitignored)
├── run.sh                # Optional local launcher helper
├── server.py             # FastAPI backend + CSV/SQLite sync
└── static/
    └── index.html        # Single-file UI + Lightweight Charts v5 + drawing canvas
```

---

## 1. Add the MQ5 Export Script to MetaTrader 5

Connecting MT5 to the web app requires an MQ5 export script/EA (keep your `.mq5` file in the project/repo or copy it into MT5's `MQL5` directory) that writes `deals.csv`, `account.csv`, and `rates_<pid>_<TF>.csv` into `MQL5/Files/journal`.

1. Open **MetaTrader 5** (under Wine on macOS, or natively on Windows).
2. Press **F4** (or click **Tools → MetaQuotes Language Editor**) to open **MetaEditor**.
3. In MetaEditor, open your export `.mq5` file—or create a new script/EA via **File → New**, paste the `.mq5` code, and save it inside `MQL5/Scripts/` or `MQL5/Experts/` (use **File → Open Data Folder** in MT5 if you need to locate the exact `MQL5` path).
4. Press **F7** (or click **Compile**) and verify the **Errors** tab shows `0 errors`.
5. Back in MT5, drag the compiled script/EA onto a chart, enable **Algo Trading** (and **Allow DLL imports** only if your script actually requires it), and confirm files appear in `MQL5/Files/journal`:
   * `deals.csv`
   * `account.csv`
   * `rates_<position_id>_<TF>.csv`

---

## 2. Python Virtual Environment & Dependencies

Create and activate a virtual environment inside `~/TradingApp`:

```bash
cd ~/TradingApp
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
```

Install the required packages (matching the tested lock/environment):

```bash
python -m pip install \
  annotated-doc==0.0.7 \
  annotated-types==0.8.0 \
  anyio==4.16.0 \
  click==8.5.1 \
  fastapi==0.168.5 \
  h11==0.16.0 \
  idna==3.22 \
  numpy==2.5.5 \
  opentelemetry-api==1.46.2 \
  pandas==3.1.2 \
  pydantic==2.14.4 \
  pydantic_core==2.50.5 \
  python-dateutil==4.0.0 \
  python-multipart==0.0.37 \
  starlette==1.11.2 \
  typing_extensions==4.16.0 \
  typing-inspection==0.4.5 \
  tzdata==2026.6 \
  uvicorn==0.58.0
```

> If `pip` cannot resolve an exact pre-release/yanked pin on your Python version (for example, newer macOS/Python builds), fall back to installing the core packages directly:
> `python -m pip install fastapi uvicorn pandas numpy python-multipart`

---

## 3. Configure `config.json`

Create `~/TradingApp/config.json` pointing to your MT5 `journal` output folder, export destination, and optional Obsidian vault:

```json
{
  "mt5_files": "/Users/<you>/Library/Application Support/net.metaquotes.wine.metatrader5/drive_c/Program Files/MetaTrader 5/MQL5/Files/journal",
  "export_dest": "/Users/<you>/TradingApp/exports",
  "obsidian_vault": "/Users/<you>/Desktop/MT5-Obs",
  "journal_dir": "Trading/Journal",
  "sync_obsidian_on_export": true
}
```

---

## 4. Run the Web App

With `.venv` activated inside `~/TradingApp`:

```bash
cd ~/TradingApp
source .venv/bin/activate
python3 -m uvicorn server:app --host 127.0.0.1 --port 8765 --reload
```

Open **`http://127.0.0.1:8765`** in your browser.

* **Export button:** Click **Export Trades to Folder** in the top bar to copy a timestamped snapshot (`mt5_export_YYYY-MM-DD_HH-MM-SS/`) plus `latest/` into your configured export folder.
* **Charts & drawings:** Switch timeframes, view Entry/Exit/SL/TP price lines, toggle **Magnet: OHLC**, draw trendlines/H-lines/V-lines, and click **Save Drawings**.
* **Notes & TradingView screenshots:** Fill in before/after/comment notes and press `Cmd+V` (macOS) or `Ctrl+V` (Windows/Linux) in the review panel to attach screenshots.
* **Weekly review:** Click any **Week P&L %** cell in the calendar to open the on-demand weekly drawer and note editor.

---

## 5. Optional: Background Service on macOS (`launchd`)

If you want `uvicorn` running automatically on `127.0.0.1:8765` instead of keeping a Terminal tab open:

1. Place your plist at `~/Library/LaunchAgents/com.demid.mt5journal.plist` pointing to `.venv/bin/python`.
2. Load it:
   ```bash
   launchctl load ~/Library/LaunchAgents/com.demid.mt5journal.plist
   curl -i [http://127.0.0.1:8765/api/overview](http://127.0.0.1:8765/api/overview)
   ```
3. Check `/tmp/tradingapp.err.log` if startup fails.

---

## Troubleshooting

* **500 on `/` (`index.html` missing):** Confirm `~/TradingApp/static/index.html` exists.
* **404 on `/api/overview` (`deals.csv` not found):** Verify `mt5_files` in `config.json` matches the folder where your MQ5 script writes `deals.csv`.
* **Port `8765` already in use:** Run `lsof -i :8765` to see if an older `uvicorn` or `launchd` job is already serving the app.