# HomeBase — Wi-Fi Manager

A small dashboard for the home fiber router (XPON ONT at 192.168.1.1). It runs only on this Mac, at http://localhost:8765, and needs nothing installed besides the Python that comes with macOS.

## Start

Double-click `start.command`, or run:

```
/usr/bin/python3 app.py
```

Use Apple's Python (`/usr/bin/python3`). macOS hides the other devices on the network from Homebrew's Python, so with that one the device list shows only this Mac. `start.command` picks Apple's Python for you.

Then open http://localhost:8765.

## What it does

- **Router login**: the same username, password and verification code as the router's own page. The password is never saved. The router allows one admin at a time, so log out on your phone first.
- **Devices**: every device on your network, with Wi-Fi status from the router once you're logged in. Each device is identified as best it can be: the name it gave the router when it joined (e.g. "Galaxy-M02"), the name it announces over Bonjour, and whether the iPhone/iPad sync port is open. From those it shows a type and brand, such as "Samsung · Android phone". Devices with a randomized MAC address are tagged "private", since their address says nothing about the maker.
- **Speed**: runs Apple's `networkQuality` test. Every result is saved in `speed_history.json` on this Mac (the last 500) and drawn on the **Speed history** chart: download and upload over time, with a 24 h / 7 days / 30 days / All range, hover for any test's numbers, and a table view.
- **Wi-Fi controls**: set the most devices allowed on Wi-Fi, and block or unblock devices (blocked devices lose internet access; the router holds up to 16). Each change goes through the router's own page: HomeBase loads it in a hidden frame, changes only that field, presses the router's own button, then reloads the page to check the change stuck. It refuses to touch the MAC filter's White List mode, where one wrong step cuts off every device.
- **Names**: rename any device; names are kept in `names.json` on this Mac.
- **Router pages**: read-only view of everything the router shows.

On first login the app saves copies of the router's pages in `dumps/`. Those, `names.json` and `speed_history.json` are ignored by git, since they hold your Wi-Fi and ISP settings.

If the device list shows only this Mac, HomeBase is running on a Python that macOS hides the network from. Restart it with `/usr/bin/python3 app.py`.
