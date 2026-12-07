#!/bin/bash
# Double-click to start HomeBase, then it opens in your browser.
cd "$(dirname "$0")"
(sleep 1; open http://localhost:8765) &
python3 app.py
# Keep the window open so any error message stays readable.
read -n 1 -s -r -p "HomeBase stopped. Press any key to close this window."
