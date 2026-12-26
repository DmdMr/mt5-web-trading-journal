#!/bin/zsh
set -e
cd "$HOME/TradingApp"
if ! lsof -i :8765 >/dev/null 2>&1; then
  nohup "$HOME/TradingApp/.venv/bin/python" -m uvicorn server:app --host 127.0.0.1 --port 8765 >/tmp/tradingapp.log 2>&1 &
  sleep 1.5
fi
open -a "Google Chrome" --args --app="http://127.0.0.1:8765" 2>/dev/null || open "http://127.0.0.1:8765"
