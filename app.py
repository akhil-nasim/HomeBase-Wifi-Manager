#!/usr/bin/env python3
"""HomeBase: local Wi-Fi manager for the XPON ONT router (Boa web server) at 192.168.1.1.

Runs a small dashboard on http://localhost:8765 using only the Python standard
library. It logs in to the router the same way the router's own login page
does, reads connected devices, scans the LAN, runs speed tests and lets you
browse the router's pages. Nothing is written to the router yet: write actions
(blocking devices, client limits) are added only once the router's own forms
have been checked, because these firmwares fill most form values with
JavaScript and a blind re-post could overwrite settings.
"""
import concurrent.futures
import http.cookiejar
import http.server
import ipaddress
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

ROUTER = os.environ.get("ROUTER_URL", "http://192.168.1.1").rstrip("/")
PORT = int(os.environ.get("PORT", "8765"))
HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
DUMP_DIR = HERE / "dumps"
LOGIN_PATH = "/admin/login_en.asp"
LOGIN_ACTION = "/boaform/admin/formLogin_en"
ENCODING = "gbk"

MAC_RE = re.compile(r"(?<![0-9A-Fa-f:-])((?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2})(?![0-9A-Fa-f:-])")
IP_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
LINK_RE = re.compile(r"""['"]([^'"\s<>]+?\.(?:asp|html?)(?:\?[^'"\s<>]*)?)['"]""", re.I)
# Pages never fetched by the crawler: anything that could act on the router.
RISKY_PAGE = re.compile(
    r"logout|logoff|reboot|restart|reset|restore|default|upgrade|firmware|factory|"
    r"backup|saveconf|login|/boaform/", re.I)
# Pages whose MAC rows are rules or the router's own addresses, not devices.
NOT_DEVICE_PAGE = re.compile(r"filter|acl|wlactrl|bind|wan|pon|loid|route|qos|portmap", re.I)


# --------------------------------------------------------------------------- HTML parsing

def strip_tags(html):
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


class PageParser(HTMLParser):
    """Collects forms (with their fields) and table rows from a page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms, self.rows = [], []
        self.form = self.select = self.textarea = None
        self.row = self.cell = None
        self.recent_text = []

    def handle_starttag(self, tag, attrs):
        a = {k: (v if v is not None else "") for k, v in attrs}
        if tag == "form":
            self.form = {"name": a.get("name", ""), "action": a.get("action", ""),
                         "method": (a.get("method") or "get").lower(), "fields": []}
            self.forms.append(self.form)
        elif tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = {"text": "", "th": tag == "th"}
        elif self.form is not None and tag == "input" and a.get("name"):
            ftype = (a.get("type") or "text").lower()
            if ftype in ("button", "submit", "reset", "image"):
                return
            self.form["fields"].append({
                "kind": "input", "type": ftype, "name": a["name"], "value": a.get("value", ""),
                "checked": "checked" in a, "label": self._label()})
        elif self.form is not None and tag == "select" and a.get("name"):
            self.select = {"kind": "select", "name": a["name"], "options": [], "label": self._label()}
            self.form["fields"].append(self.select)
        elif tag == "option" and self.select is not None:
            self.select["options"].append({"value": a.get("value"), "text": "", "selected": "selected" in a})
        elif self.form is not None and tag == "textarea" and a.get("name"):
            self.textarea = {"kind": "textarea", "name": a["name"], "value": "", "label": self._label()}
            self.form["fields"].append(self.textarea)

    def handle_endtag(self, tag):
        if tag == "form":
            self.form = None
        elif tag == "select":
            self.select = None
        elif tag == "textarea":
            self.textarea = None
        elif tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append(self.cell)
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.cell is not None:
                self.row.append(self.cell)
                self.cell = None
            cells = [{"text": re.sub(r"\s+", " ", c["text"]).strip(), "th": c["th"]} for c in self.row]
            if any(c["text"] for c in cells):
                self.rows.append(cells)
            self.row = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell["text"] += data
        if self.select is not None and self.select["options"]:
            opt = self.select["options"][-1]
            opt["text"] += data.strip()
            if opt["value"] is None:
                opt["value"] = opt["text"]
        if self.textarea is not None:
            self.textarea["value"] += data
        stripped = data.strip()
        if stripped:
            self.recent_text = (self.recent_text + [stripped])[-3:]

    def _label(self):
        return self.recent_text[-1].rstrip(":：").strip() if self.recent_text else ""


def parse_page(html):
    p = PageParser()
    try:
        p.feed(html)
        p.close()
    except Exception:  # broken router HTML: keep what was parsed
        pass
    for form in p.forms:
        for f in form["fields"]:
            if f["kind"] == "select":
                chosen = next((o for o in f["options"] if o["selected"]), f["options"][0] if f["options"] else None)
                f["value"] = chosen["value"] if chosen else ""
    return p.forms, p.rows


def norm_mac(mac):
    parts = re.split(r"[:-]", mac.strip())
    return ":".join(p.zfill(2) for p in parts).lower()


def is_private_mac(mac):
    """Locally administered bit set: phones/laptops using a randomized MAC."""
    return int(mac.split(":")[0], 16) & 0b10 != 0


# --------------------------------------------------------------------------- router client

class SessionExpired(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Router:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        # Same session, but redirects are handed back to the browser untouched.
        self.raw = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect)
        self.logged_in = False
        self.home = None
        self.login_form = None
        self.pages = {}          # path -> {"title", "forms", "macs", "device_rows"}
        self.last_error = ""

    def _request(self, path, data=None, referer=None, timeout=10):
        url = path if path.startswith("http") else ROUTER + path
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data, encoding=ENCODING).encode("ascii")
        req = urllib.request.Request(url, data=body, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh) wifi-manager",
            "Referer": referer or (ROUTER + "/"),
        })
        with self.opener.open(req, timeout=timeout) as r:
            return r.geturl(), r.read().decode(ENCODING, "replace")

    def proxy(self, method, path, body=None, ctype=None):
        """Pass a browser request to the router with this session.

        The dashboard loads router pages through this in a hidden frame and
        presses the router's own buttons, so the router's scripts compute
        every hidden field exactly as they do on the router's own site.
        """
        headers = {"User-Agent": "Mozilla/5.0 (Macintosh) wifi-manager", "Referer": ROUTER + path}
        if ctype:
            headers["Content-Type"] = ctype
        req = urllib.request.Request(ROUTER + path, data=body, method=method, headers=headers)
        try:
            with self.raw.open(req, timeout=30) as r:
                status, hdrs, data = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            status, hdrs, data = e.code, e.headers, e.read()
        location = hdrs.get("Location") or ""
        if location.startswith(ROUTER):
            location = location[len(ROUTER):] or "/"
        if "login" in location.lower():
            self.logged_in = False
        return status, hdrs.get("Content-Type") or "application/octet-stream", location, data

    def get(self, path):
        final, html = self._request(path)
        if "login" in urllib.parse.urlparse(final).path.lower() and "login" not in path.lower():
            self.logged_in = False
            raise SessionExpired("The router logged this session out. Log in again.")
        return html

    # --- login -------------------------------------------------------------
    def login_challenge(self):
        """Fetch a fresh login page; return the verification code it displays."""
        self.reset()
        _, html = self._request(LOGIN_PATH)
        forms, _ = parse_page(html)
        form = next((f for f in forms if "login" in f["action"].lower()), forms[0] if forms else None)
        if not form:
            raise RuntimeError("Could not find the login form on the router page.")
        self.login_form = form
        m = re.search(r"""id=["']?check_code["']?[^>]*value=["']([^"']+)""", html) or \
            re.search(r"""check_code'\)\.value\s*=\s*'([^']+)'""", html)
        return m.group(1) if m else ""

    def login(self, username, password, code):
        if not self.login_form:
            self.login_challenge()
        data = {f["name"]: f.get("value", "") for f in self.login_form["fields"]
                if f["kind"] != "input" or f["type"] not in ("checkbox", "radio") or f["checked"]}
        data.update({"username": username, "psd": password, "verification_code": code})
        action = self.login_form["action"] or LOGIN_ACTION
        _, html = self._request(action, data, referer=ROUTER + LOGIN_PATH)
        self.login_form = None
        # The answer page varies by firmware; the reliable check is whether
        # the router still sends us back to the login page afterwards.
        final, _ = self._request("/")
        if "login" in urllib.parse.urlparse(final).path.lower():
            alert = re.search(r"""alert\(\s*["']([^"']+)""", html)
            msg = alert.group(1) if alert else strip_tags(html)[:200]
            raise RuntimeError(msg or "The router refused the login. Check the username, password and code.")
        self.logged_in = True
        self.home = urllib.parse.urlparse(final).path or "/"
        return self.home

    # --- discovery ---------------------------------------------------------
    def crawl(self, limit=120):
        """Fetch every reachable read-only page once, save a copy, index it."""
        DUMP_DIR.mkdir(exist_ok=True)
        start = [self.home or "/", "/admin/index.asp", "/"]
        queue, seen = list(dict.fromkeys(start)), set()
        while queue and len(seen) < limit:
            path = queue.pop(0)
            if path in seen or RISKY_PAGE.search(path):
                continue
            seen.add(path)
            try:
                html = self.get(path)
            except SessionExpired:
                raise
            except Exception:
                continue
            safe = re.sub(r"[^A-Za-z0-9._-]+", "_", path.strip("/")) or "root"
            (DUMP_DIR / f"{safe}.html").write_text(html, encoding="utf-8")
            self._index(path, html)
            for link in LINK_RE.findall(html):
                absolute = urllib.parse.urljoin(ROUTER + path, link)
                if not absolute.startswith(ROUTER):
                    continue
                rel = absolute[len(ROUTER):] or "/"
                if rel not in seen and not RISKY_PAGE.search(rel):
                    queue.append(rel)
        (DUMP_DIR / "_index.json").write_text(json.dumps(self.pages, indent=2), encoding="utf-8")
        return self.pages

    def _index(self, path, html):
        forms, rows = parse_page(html)
        title = re.search(r"(?is)<title>(.*?)</title>", html)
        device_rows = [] if NOT_DEVICE_PAGE.search(path) else device_rows_from(rows)
        self.pages[path] = {
            "title": strip_tags(title.group(1)) if title else "",
            "forms": [{"name": f["name"], "action": f["action"], "fields": len(f["fields"])} for f in forms],
            "macs": len(MAC_RE.findall(html)),
            "device_rows": len(device_rows),
        }
        return forms, rows, device_rows

    # --- devices -----------------------------------------------------------
    def devices(self):
        found = {}
        for path, info in list(self.pages.items()):
            if not info["device_rows"]:
                continue
            _, _, rows = self._index(path, self.get(path))
            for d in rows:
                entry = found.setdefault(d["mac"], {"mac": d["mac"], "ip": "", "name": "", "sources": []})
                entry["ip"] = entry["ip"] or d["ip"]
                entry["name"] = entry["name"] or d["name"]
                entry["sources"].append(path)
                if re.search(r"wl|wifi|wlan|wireless", path, re.I):
                    entry["wifi"] = True
                    entry.update({k: v for k, v in d["extra"].items() if k not in entry})
        # The router's DHCP list ("LAN Device Info") holds the names devices
        # send when they join, e.g. "Galaxy-M02". It's built by a script, so
        # read the script's data rather than the HTML table.
        try:
            html = self.get(LAN_DEVICES_PAGE)
        except SessionExpired:
            raise
        except Exception:
            html = ""
        for rec in js_records(html, "clts"):
            mac = rec.get("macAddr", "")
            if not MAC_RE.fullmatch(mac):
                continue
            entry = found.setdefault(norm_mac(mac), {"mac": norm_mac(mac), "ip": "", "name": "", "sources": []})
            entry["ip"] = entry["ip"] or rec.get("ipAddr", "")
            if rec.get("devname"):
                entry["hostname"] = rec["devname"]
            entry["sources"].append(LAN_DEVICES_PAGE)
        return list(found.values())


LAN_DEVICES_PAGE = "/status_ethernet_info_en.asp"


def js_records(html, array):
    """Read `array.push(new it_nr("0", new it("key", "value"), ...))` lines."""
    out = []
    for line in re.findall(rf"{re.escape(array)}\.push\((.*?)\);\s*$", html, re.M):
        out.append(dict(re.findall(r'new it\("([^"]+)",\s*"?([^")]*)"?\)', line)))
    return out


# --------------------------------------------------------------------------- identifying devices

def mdns_name(ip, timeout=0.8):
    """Ask a device for its own name (Bonjour / mDNS reverse lookup)."""
    labels = list(reversed(ip.split("."))) + ["in-addr", "arpa"]
    query = struct.pack(">6H", 0x4842, 0, 1, 0, 0, 0)
    query += b"".join(bytes([len(p)]) + p.encode() for p in labels) + b"\0" + struct.pack(">2H", 12, 1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(query, (ip, 5353))
        data, _ = sock.recvfrom(4096)
    except OSError:
        return ""
    finally:
        sock.close()
    try:
        qd, an = struct.unpack(">2H", data[4:8])
        off = 12
        for _ in range(qd):
            _, off = _dns_name(data, off)
            off += 4
        for _ in range(an):
            _, off = _dns_name(data, off)
            rtype, _, _, rdlen = struct.unpack(">2HIH", data[off:off + 10])
            off += 10
            if rtype == 12:
                return _dns_name(data, off)[0].rstrip(".")
            off += rdlen
    except (struct.error, IndexError, UnicodeDecodeError):
        pass
    return ""


def _dns_name(data, off):
    parts, jumped, end = [], False, off
    for _ in range(64):
        n = data[off]
        if n == 0:
            off += 1
            break
        if n & 0xC0 == 0xC0:
            if not jumped:
                end = off + 2
            off, jumped = ((n & 0x3F) << 8) | data[off + 1], True
            continue
        parts.append(data[off + 1:off + 1 + n].decode())
        off += 1 + n
    return ".".join(parts) + ".", (end if jumped else off)


def port_open(ip, port, timeout=0.6):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


# Name patterns -> (kind, brand). Checked against router and Bonjour names.
DEVICE_PATTERNS = [
    (r"iphone", "iPhone", "Apple"), (r"ipad", "iPad", "Apple"),
    (r"macbook|imac|mac-?mini|mac-?pro|mac-?studio", "Mac", "Apple"),
    (r"apple-?tv", "Apple TV", "Apple"), (r"apple-?watch", "Apple Watch", "Apple"),
    (r"galaxy-?tab|sm-t\d", "Android tablet", "Samsung"),
    (r"galaxy|samsung|\bsm-[a-z]\d|\bs2\d\b|\bs2\d-?(ultra|plus)\b", "Android phone", "Samsung"),
    (r"moto|motorola", "Android phone", "Motorola"), (r"pixel", "Android phone", "Google"),
    (r"redmi|xiaomi|poco|\bmi-", "Android phone", "Xiaomi"), (r"oneplus", "Android phone", "OnePlus"),
    (r"vivo", "Android phone", "Vivo"), (r"oppo", "Android phone", "Oppo"),
    (r"realme", "Android phone", "Realme"), (r"nokia", "Android phone", "Nokia"),
    (r"chromecast|google-?tv", "Chromecast / Google TV", "Google"),
    (r"bravia|webos|tizen|smart-?tv|\btv\b|firetv|fire-tv", "Smart TV", ""),
    (r"echo|alexa|kindle", "Amazon device", "Amazon"),
    (r"desktop-|laptop-|windows", "Windows PC", ""),
    (r"android", "Android device", ""),
]
GENERIC_NAME = re.compile(r"^(android|localhost|unknown|espressif)(-\d+)?$", re.I)


def classify(d):
    if d.get("gateway"):
        return "Router", ""
    if d.get("self"):
        return "Mac (this one)", "Apple"
    text = " ".join(filter(None, [d.get("hostname"), d.get("mdns")])).lower()
    for pattern, kind, brand in DEVICE_PATTERNS:
        if re.search(pattern, text):
            return kind, brand
    if d.get("ios"):
        return "iPhone or iPad", "Apple"
    return "", ""


def identify(devices):
    """Fill in kind, brand and a best name for each device, in parallel."""
    def probe(d):
        ip = d.get("ip")
        if ip and not d.get("self") and not d.get("gateway"):
            d["mdns"] = mdns_name(ip)
            d["ios"] = port_open(ip, 62078)  # iPhone/iPad sync service
        d["kind"], d["brand"] = classify(d)
        mdns = re.sub(r"\.local$", "", d.get("mdns") or "")
        d["name"] = d.get("name") or d.get("hostname") or ("" if GENERIC_NAME.match(mdns) else mdns)
        if not d.get("mdns"):
            d.pop("mdns", None)
    with concurrent.futures.ThreadPoolExecutor(16) as pool:
        list(pool.map(probe, devices))


def device_rows_from(rows):
    """Turn table rows that contain a MAC address into device records."""
    out, header = [], []
    for cells in rows:
        texts = [c["text"] for c in cells]
        if all(c["th"] for c in cells) or (not any(MAC_RE.search(t) for t in texts) and len(texts) > 2):
            header = [t.lower() for t in texts]
            continue
        macs = [m for t in texts for m in MAC_RE.findall(t)]
        if not macs:
            continue
        # "MAC Address | xx:xx..." two-cell rows are the router's own details.
        if len(texts) == 2 and not MAC_RE.search(texts[0]):
            continue
        mac = norm_mac(macs[0])
        ip = next((m for t in texts for m in IP_RE.findall(t)), "")
        name, extra = "", {}
        for i, t in enumerate(texts):
            h = header[i] if i < len(header) and len(header) == len(texts) else ""
            if not t or MAC_RE.search(t) or IP_RE.search(t):
                continue
            if h and re.search(r"host|name|device", h):
                name = t
            elif h:
                extra[h] = t
            elif not name and re.search(r"[A-Za-z]", t) and len(t) <= 40:
                name = t
        out.append({"mac": mac, "ip": ip, "name": name, "extra": extra})
    return out


# --------------------------------------------------------------------------- local network

def run(cmd, timeout=60):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout


def wifi_link():
    out = run(["system_profiler", "SPAirPortDataType"], timeout=30)
    block = out.split("Current Network Information:", 1)[-1].split("Other Local Wi-Fi Networks", 1)[0]
    info = {}
    for key in ("PHY Mode", "Channel", "Security", "Signal / Noise", "Transmit Rate", "MCS Index"):
        m = re.search(rf"{re.escape(key)}:\s*(.+)", block)
        if m:
            info[key] = m.group(1).strip()
    return info


def own_addresses():
    iface = "en0"
    ip = run(["ipconfig", "getifaddr", iface], timeout=5).strip()
    ether = re.search(r"ether\s+([0-9a-f:]+)", run(["ifconfig", iface], timeout=5))
    return ip, norm_mac(ether.group(1)) if ether else ""


def lan_scan():
    """Ping every address on this /24, then read the ARP table."""
    my_ip, my_mac = own_addresses()
    if not my_ip:
        return []
    net = ipaddress.ip_network(f"{my_ip}/24", strict=False)

    def ping(ip):
        subprocess.run(["ping", "-c", "1", "-W", "400", str(ip)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    with concurrent.futures.ThreadPoolExecutor(64) as pool:
        list(pool.map(ping, net.hosts()))
    devices = [{"mac": my_mac, "ip": my_ip, "name": "This Mac", "self": True}]
    devices += [d for d in parse_arp(run(["arp", "-an"], timeout=10)) if ipaddress.ip_address(d["ip"]) in net]
    gateway = re.search(r"gateway:\s*(\S+)", run(["route", "-n", "get", "default"], timeout=5))
    for d in devices:
        if gateway and d["ip"] == gateway.group(1):
            d.update(name="Router", gateway=True)
    return devices


def parse_arp(text):
    out = []
    for line in text.splitlines():
        m = re.match(r"\? \((\d+\.\d+\.\d+\.\d+)\) at ([0-9a-fA-F:]+) on", line)
        if m and m.group(2).lower() != "ff:ff:ff:ff:ff:ff":
            out.append({"mac": norm_mac(m.group(2)), "ip": m.group(1), "name": ""})
    return out


# macOS hides other devices' hardware addresses (and shows 02:00:00:00:00:00
# for our own) from apps without Local Network / Location access.
MASKED_MAC = "02:00:00:00:00:00"
APPLE_PYTHON = "/usr/bin/python3"
SCAN_HINT = ("macOS is hiding other devices from this copy of Python. Start HomeBase with Apple's Python "
             f"instead: double-click start.command, or run {APPLE_PYTHON} app.py. "
             "Logging in to the router also lists devices.")


def speed_test():
    out = run(["networkQuality", "-c", "-s"], timeout=120)
    data = json.loads(out)
    mbps = lambda v: round(v / 1e6, 1) if isinstance(v, (int, float)) else None
    return {
        "time": int(time.time()),
        "download_mbps": mbps(data.get("dl_throughput")),
        "upload_mbps": mbps(data.get("ul_throughput")),
        "idle_latency_ms": round(data["base_rtt"], 1) if isinstance(data.get("base_rtt"), (int, float)) else None,
        "responsiveness_rpm": data.get("responsiveness") or data.get("dl_responsiveness"),
    }


# --------------------------------------------------------------------------- speed history

HISTORY_FILE = HERE / "speed_history.json"
HISTORY_KEEP = 500


def load_history():
    try:
        return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return []


def _save_history(items):
    items = sorted({int(r["time"]): r for r in items if isinstance(r.get("time"), (int, float))}.values(),
                   key=lambda r: r["time"])[-HISTORY_KEEP:]
    HISTORY_FILE.write_text(json.dumps(items, indent=1), encoding="utf-8")
    return items


def run_and_record_speed_test():
    result = speed_test()
    _save_history(load_history() + [result])
    return result


def import_history(items):
    """Merge results kept by older versions in the browser."""
    keys = ("time", "download_mbps", "upload_mbps", "idle_latency_ms", "responsiveness_rpm")
    clean = [{k: r.get(k) for k in keys} for r in items if isinstance(r, dict)]
    clean = [r for r in clean if isinstance(r["time"], (int, float)) and isinstance(r["download_mbps"], (int, float))]
    return _save_history(load_history() + clean)


# --------------------------------------------------------------------------- device names

NAMES_FILE = HERE / "names.json"


def load_names():
    try:
        return json.loads(NAMES_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def save_name(mac, name):
    if not MAC_RE.fullmatch(mac.strip()):
        raise ValueError("Not a MAC address.")
    names = load_names()
    name = name.strip()[:40]
    if name:
        names[norm_mac(mac)] = name
    else:
        names.pop(norm_mac(mac), None)
    NAMES_FILE.write_text(json.dumps(names, indent=2), encoding="utf-8")
    return names


# --------------------------------------------------------------------------- web server

router = Router()


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "wifi-manager"

    def log_message(self, fmt, *args):  # keep the terminal quiet
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _trusted(self, proxied=False):
        """Refuse requests from other websites (CSRF / DNS rebinding)."""
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("localhost", "127.0.0.1"):
            return False
        if self.command != "POST":
            return True
        if not proxied:
            return self.headers.get("X-Wifi-Manager") == "1"
        # Router forms submitted inside the dashboard's frame can't add a
        # header, so require that they come from this dashboard's own origin.
        mine = (f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}")
        origin = self.headers.get("Origin")
        if origin:
            return origin in mine
        return (self.headers.get("Referer") or "").startswith(tuple(m + "/" for m in mine))

    def _proxy(self):
        if not self._trusted(proxied=True):
            return self._send(403, {"error": "forbidden"})
        body = None
        if self.command == "POST":
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            status, ctype, location, data = router.proxy(
                self.command, self.path, body, self.headers.get("Content-Type"))
        except Exception as e:
            return self._send(502, f"Router unreachable: {e}".encode(), "text/plain; charset=utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def _api(self, fn):
        try:
            with router.lock:
                self._send(200, fn())
        except SessionExpired as e:
            self._send(401, {"error": str(e)})
        except Exception as e:
            self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_GET(self):
        if not self._trusted():
            return self._send(403, {"error": "forbidden"})
        path = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(path.query)
        if path.path == "/":
            return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        routes = {
            "/api/status": lambda: {"logged_in": router.logged_in, "router": ROUTER,
                                     "pages": len(router.pages), "home": router.home},
            "/api/wifi": wifi_link,
            "/api/devices": self.devices,
            "/api/pages": lambda: router.pages,
            "/api/page": lambda: self.page(q.get("path", [""])[0]),
            "/api/names": load_names,
            "/api/speedhistory": load_history,
        }
        if path.path in routes:
            return self._api(routes[path.path])
        if path.path.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        self._proxy()

    def do_POST(self):
        if not self.path.startswith("/api/"):
            return self._proxy()
        if not self._trusted():
            return self._send(403, {"error": "forbidden"})
        body = self._body()
        routes = {
            "/api/login/challenge": lambda: {"code": router.login_challenge()},
            "/api/login": lambda: self.login(body),
            "/api/logout": lambda: (router.reset(), {"ok": True})[1],
            "/api/crawl": lambda: {"pages": len(router.crawl())},
            "/api/speedtest": run_and_record_speed_test,
            "/api/speedhistory/import": lambda: import_history(body.get("items") or []),
            "/api/names": lambda: save_name(body.get("mac", ""), body.get("name", "")),
        }
        if self.path in routes:
            return self._api(routes[self.path])
        self._send(404, {"error": "not found"})

    def login(self, body):
        home = router.login(body.get("username", ""), body.get("password", ""), body.get("code", ""))
        pages = router.crawl()
        return {"ok": True, "home": home, "pages": len(pages)}

    def devices(self):
        merged = {}
        router_error = ""
        if router.logged_in:
            try:
                for d in router.devices():
                    merged[d["mac"]] = {**d, "on_router": True}
            except SessionExpired as e:
                router_error = str(e)
        scanned = lan_scan()
        scan_hint = SCAN_HINT if len(scanned) <= 1 or any(d["mac"] == MASKED_MAC for d in scanned) else ""
        for d in scanned:
            entry = merged.setdefault(d["mac"], {"mac": d["mac"], "ip": "", "name": "", "sources": []})
            entry["ip"] = entry.get("ip") or d["ip"]
            entry["name"] = entry.get("name") or d["name"]
            entry["online"] = True
            entry["self"] = entry.get("self") or d.get("self", False)
            if d.get("gateway"):
                entry.update(gateway=True, name=entry.get("name") or "Router")
        identify(list(merged.values()))
        names = load_names()
        for d in merged.values():
            d["private_mac"] = is_private_mac(d["mac"])
            if d["mac"] in names:
                d["name"] = names[d["mac"]]
                d["named"] = True
        devs = sorted(merged.values(), key=lambda d: tuple(int(x) for x in (d.get("ip") or "999.0.0.0").split(".")))
        return {"devices": devs, "router_connected": router.logged_in,
                "router_error": router_error, "scan_hint": scan_hint}

    def page(self, path):
        if not path.startswith("/") or RISKY_PAGE.search(path):
            raise ValueError("That page is not opened by this tool.")
        html = router.get(path)
        forms, rows = parse_page(html)
        return {"path": path, "forms": forms, "rows": [[c["text"] for c in r] for r in rows][:200]}


def main():
    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        if e.errno == 48:  # EADDRINUSE on macOS
            raise SystemExit(
                f"Port {PORT} is already in use: HomeBase (or another app) is already running.\n"
                f"Open http://localhost:{PORT}, or stop the old copy with:\n"
                f"  kill $(lsof -tiTCP:{PORT} -sTCP:LISTEN)")
        raise
    print(f"HomeBase running at http://localhost:{PORT}  (Ctrl+C to stop)")
    if own_addresses()[1] == MASKED_MAC:
        print(f"Note: macOS hides other devices from this Python ({sys.executable}).\n"
              f"      For the full device list, start HomeBase with: {APPLE_PYTHON} app.py")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
