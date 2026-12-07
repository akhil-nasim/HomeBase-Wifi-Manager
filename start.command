#!/bin/bash
# Double-click to start HomeBase, then it opens in your browser.
cd "$(dirname "$0")"
(sleep 1; open http://localhost:8765) &
exec python3 app.py
