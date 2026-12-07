# HomeBase — Wi-Fi Manager

A small dashboard for the home fiber router (XPON ONT at 192.168.1.1). It runs only on this Mac, at http://localhost:8765, and needs nothing installed besides the Python that comes with macOS.

## Start

Double-click `start.command`, or run:

```
python3 app.py
```

Then open http://localhost:8765.

## What it does

- **Router login**: the same username, password and verification code as the router's own page. The password is never saved. The router allows one admin at a time, so log out on your phone first.
- **Devices**: every device on your network, with names and Wi-Fi status from the router's tables once you're logged in. Devices with a randomized MAC address are tagged "private".
- **Speed**: runs Apple's `networkQuality` test and keeps your last 30 results.
- **Router pages**: read-only view of everything the router shows.

Blocking devices and Wi-Fi client limits come next. They get added after the router's own forms are checked, because this firmware fills most settings in with JavaScript, and re-sending a form blindly could overwrite them.

On first login the app saves copies of the router's pages in `dumps/` (ignored by git, since they hold your Wi-Fi and ISP settings).

If the device list shows only this Mac, macOS is hiding the network from the app. Allow Terminal (or Python) under System Settings → Privacy & Security → Local Network, then restart the app.
