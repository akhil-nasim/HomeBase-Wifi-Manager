#!/bin/bash
# Double-click to start the Wi-Fi manager, then it opens in your browser.
cd "$(dirname "$0")"
(sleep 1; open http://localhost:8765) &
exec python3 app.py
