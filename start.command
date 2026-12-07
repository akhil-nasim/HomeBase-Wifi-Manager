#!/bin/bash
# Double-click to start HomeBase, then it opens in your browser.
cd "$(dirname "$0")"
# Apple's Python can see every device on the network; Homebrew's Python is
# hidden from it by macOS privacy rules, so prefer Apple's when it's there.
PY=/usr/bin/python3
[ -x "$PY" ] || PY=python3
(sleep 1; open http://localhost:8765) &
"$PY" app.py
# Keep the window open so any error message stays readable.
read -n 1 -s -r -p "HomeBase stopped. Press any key to close this window."
