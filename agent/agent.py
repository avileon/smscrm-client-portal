"""
smscrm client-portal agent  (Windows .exe or `python agent.py`)

How it reads smscrm: drives the real web app in a browser (your installed Chrome/Edge, logged-in
session saved locally) and reads the JSON the app itself loads:
  /entities/EntitiesListGroups   -> Entities/GetEntitiesListByGroup   (ID number -> entity_ID)
  /entities/MainContext/{id}     -> Entities/GetPersonalData          (name, mobile)
                                    Insurance/GetInsuranceItems       (policies)

Commands (double-click the exe with no args for a menu):
  login                 open a visible browser, log in to smscrm once, session is saved
  lookup --id 123..     print one customer's policies as JSON  [--mock] [--debug]
  serve  [--mock]       local demo: portal page + /api/lookup on http://127.0.0.1:8765
  worker [--mock]       production: poll the WordPress queue (insfm-client-portal plugin)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import logging
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse

for _s in (sys.stdout, sys.stderr):  # Hebrew output on cp1252 consoles/pipes
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

if os.name == "nt":  # UTF-8 console code page
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
        # disable QuickEdit: a mouse click in the console must not pause the agent
        _h = ctypes.windll.kernel32.GetStdHandle(-10)
        _m = ctypes.c_uint32()
        if ctypes.windll.kernel32.GetConsoleMode(_h, ctypes.byref(_m)):
            ctypes.windll.kernel32.SetConsoleMode(_h, (_m.value & ~0x0040) | 0x0080)
    except Exception:
        pass

FROZEN = getattr(sys, "frozen", False)
HERE = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent   # config/session live here
RES = Path(getattr(sys, "_MEIPASS", HERE))                                                       # bundled read-only files
PORTAL_HTML = RES / "portal" / "index.html" if FROZEN else HERE.parent / "portal" / "index.html"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(HERE / "agent.log", encoding="utf-8")],
)
log = logging.getLogger("agent")

DEFAULT_CFG = {
    "base_url": "https://app.smscrm.co.il",
    "browser_channel": "auto",          # auto | chrome | msedge | chromium
    "headless": True,
    "session_file": "session_state.json",
    "index_ttl_minutes": 20,
    "keepalive_minutes": 3,
    "portal": {"verify_phone_last4": True, "rate_limit_per_ip_per_10min": 8, "include_archived": True},
    "worker": {"site_url": "https://insfm.co.il", "agent_key": "", "poll_seconds": 3},
}


# ---------------------------------------------------------------- helpers
def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    p = HERE / "config.json"
    if p.exists():
        user = json.loads(p.read_text(encoding="utf-8"))
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            elif not k.startswith("_"):
                cfg[k] = v
    else:
        p.write_text(json.dumps(DEFAULT_CFG, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("created %s", p)
    return cfg


def valid_il_id(raw) -> str | None:
    d = re.sub(r"\D", "", str(raw or ""))
    if not d or len(d) > 9:
        return None
    d = d.zfill(9)
    total = 0
    for i, ch in enumerate(d):
        n = int(ch) * (1 if i % 2 == 0 else 2)
        total += n - 9 if n > 9 else n
    return d if total % 10 == 0 else None


def digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def mask_id(i: str) -> str:
    return "*****" + i[-4:]


def iso_date(s) -> str:
    """'31/12/2026' | '2026-12-31T00:00:00' | '31.12.2026' -> '2026-12-31'"""
    s = str(s or "").strip()
    if not s or s.startswith("0001") or s.lower() == "none":
        return ""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return m.group(0)
    m = re.match(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", s)
    if m:
        return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    return s


# ---------------------------------------------------------------- smscrm parsing
def walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


def index_entities(payload) -> dict[str, int]:
    """Any dict with entity_ID + a field holding a valid Israeli ID -> {id9: entity_ID}."""
    out = {}
    for d in walk(payload):
        if "entity_ID" not in d:
            continue
        cands = [d["entity_SSN"]] if "entity_SSN" in d else []
        cands += [v for k, v in d.items() if re.search(r"ssn|tz|teudat|id_?num", k, re.I) and "type" not in k.lower()]
        cands += [v for v in d.values() if isinstance(v, str) and 5 <= len(digits(v)) <= 9 and digits(v) == v.strip()]
        for c in cands:
            i = valid_il_id(c)
            if i and i != "000000000":
                out.setdefault(i, d["entity_ID"])
                break
    return out


def parse_person(payload) -> dict:
    p = (payload.get("personalDataList") or [{}])[0]
    e = p.get("entity") or {}
    ci = p.get("entityContactInfo") or {}
    return {
        "ssn": valid_il_id(e.get("entity_SSN")) or "",
        "name": f"{e.get('entity_First_Name', '')} {e.get('entity_Last_Name', '')}".strip(),
        "phone": ci.get("entity_Mobile_Phone") or ci.get("entity_Phone") or "",
    }


def parse_policies(payload, include_archived=True) -> list[dict]:
    out = []
    for w in payload.get("entityItemAndForms") or []:
        it = w.get("entityItem") or {}
        archived = it.get("item_Is_Archive") == 1 or it.get("item_Is_Exist") == 0
        if archived and not include_archived:
            continue
        st = it.get("itemGenStatus")
        prem = str(it.get("itemGenPremia") or "").strip()
        try:
            prem = f"{float(prem):.2f}".rstrip("0").rstrip(".") if prem else ""
        except ValueError:
            prem = digits(prem)
        out.append({
            "company": (it.get("shM_HEVRA") or "").strip(),
            "type": (it.get("shem_Pol") or it.get("shM_KRN") or "").strip(),
            "policy_no": (it.get("itemPolNum") or "").strip(),
            "status": "הסתיימה" if archived else ("פעילה" if st in (1, None) else "לא פעילה"),
            "date": iso_date(it.get("itemGenExp")),   # meaning not confirmed (start vs end) -> shown neutrally
            "start": "",
            "end": "",
            "premium": prem,
            "asset": "",
        })
    return out


# ---------------------------------------------------------------- CRM access
class CrmClient:
    def __init__(self, cfg: dict, mock=False, debug=False, headless=None):
        self.cfg, self.mock, self.debug = cfg, mock, debug
        self.headless = cfg.get("headless", True) if headless is None else headless
        self.base = cfg["base_url"].rstrip("/")
        self.index: dict[str, int] = {}
        self.index_at = 0.0
        self._pw = self._browser = self._ctx = self._page = None
        if mock:
            self.mock_db = json.loads((RES / "mock_data.json").read_text(encoding="utf-8"))

    # -- lifecycle
    def _launch(self, headless):
        from playwright.sync_api import sync_playwright
        if not self._pw:
            self._pw = sync_playwright().start()
        ch = self.cfg.get("browser_channel", "auto")
        order = ["chrome", "msedge", None] if ch == "auto" else [None if ch == "chromium" else ch]
        err = None
        for c in order:
            try:
                kw = {"headless": headless, "timeout": 60000}
                return self._pw.chromium.launch(channel=c, **kw) if c else self._pw.chromium.launch(**kw)
            except Exception as e:
                err = e
        raise RuntimeError(f"No usable browser (Chrome/Edge): {err}")

    def start(self):
        if self.mock:
            return
        log.info("starting browser (headless=%s)", self.headless)
        self._browser = self._launch(self.headless)
        log.info("browser ok")
        state = HERE / self.cfg["session_file"]
        if not state.exists():
            raise RuntimeError("No saved smscrm session. Run option 1 (login)")
        self._ctx = self._browser.new_context(storage_state=str(state), locale="he-IL")
        self._ctx.set_default_timeout(30000)
        self._page = self._ctx.new_page()
        self.last_active = 0.0
        self.keepalive(force=True)

    # -- session upkeep
    def _save_state(self):
        try:
            self._ctx.storage_state(path=str(HERE / self.cfg["session_file"]))
        except Exception:
            pass

    def keepalive(self, force=False):
        """Touch smscrm every few minutes so the login does not expire while idle."""
        if self.mock or not self._page:
            return
        if not force and time.time() - self.last_active < self.cfg.get("keepalive_minutes", 3) * 60:
            return
        try:
            self._open("/Dashboard", [], quiet=True)
            self._save_state()
        except RuntimeError:
            log.warning("session expired - logging in again")
            self.relogin()

    def relogin(self):
        """Auto-login with SMSCRM_USER/SMSCRM_PASS if set, otherwise open a visible window for the user."""
        user, pwd = os.environ.get("SMSCRM_USER"), os.environ.get("SMSCRM_PASS")
        state = HERE / self.cfg["session_file"]
        if user and pwd:
            p = self._page
            p.goto(self.base + "/Dashboard", wait_until="domcontentloaded")
            p.wait_for_timeout(1500)
            if re.search(r"login", p.url, re.I):
                p.locator("input[type=password]").first.wait_for(timeout=15000)
                p.locator("input[type=email], input[type=text], input:not([type])").first.fill(user)
                p.locator("input[type=password]").first.fill(pwd)
                p.locator("input[type=password]").first.press("Enter")
                for _ in range(40):
                    p.wait_for_timeout(500)
                    if urlparse(p.url).hostname == urlparse(self.base).hostname and not re.search(r"login", p.url, re.I):
                        break
            if not re.search(r"login", p.url, re.I):
                self._save_state()
                self.last_active = time.time()
                log.info("auto re-login ok")
                return
            log.warning("auto re-login failed - opening a login window")
        print("\n*** smscrm login expired. A browser window will open - please log in. ***\n")
        if not interactive_login(self, self.cfg):
            raise RuntimeError("Login not completed")
        try:
            self._ctx.close()
        except Exception:
            pass
        self._ctx = self._browser.new_context(storage_state=str(state), locale="he-IL")
        self._ctx.set_default_timeout(30000)
        self._page = self._ctx.new_page()
        self._open("/Dashboard", [], quiet=True)
        self.last_active = time.time()

    def close(self):
        for o in (self._ctx, self._browser):
            try:
                o and o.close()
            except Exception:
                pass
        if self._pw:
            self._pw.stop()

    # -- page load + capture of the app's own JSON
    def _open(self, path: str, wanted: list[str], wait_s=15, quiet=False) -> dict[str, list]:
        got: dict[str, list] = {w: [] for w in wanted}

        def on_resp(r):
            for w in wanted:
                if w in r.url:
                    try:
                        got[w].append(r.json())
                    except Exception:
                        pass

        p = self._page
        p.on("response", on_resp)
        if not quiet:
            log.info("open %s", path)
        try:
            p.goto(self.base + path, wait_until="domcontentloaded")
            end = time.time() + wait_s
            while time.time() < end and not all(got.values()):
                p.wait_for_timeout(250)
            p.wait_for_timeout(600)  # late duplicates
        finally:
            p.remove_listener("response", on_resp)
        if not quiet:
            log.info("  url=%s captured=%s", p.url, {k.split('/')[-1]: len(v) for k, v in got.items()})
        if re.search(r"login|account|signin", p.url, re.I):
            raise RuntimeError("smscrm session expired")
        self.last_active = time.time()
        if self.debug:
            d = HERE / "debug"
            d.mkdir(exist_ok=True)
            for w, v in got.items():
                (d / f"{w.split('/')[-1]}.json").write_text(json.dumps(v, ensure_ascii=False, indent=1), encoding="utf-8")
        return got

    def _refresh_index(self):
        got = self._open("/entities/EntitiesListGroups", ["Entities/GetEntitiesListByGroup"])
        idx = {}
        for payload in got["Entities/GetEntitiesListByGroup"]:
            idx.update(index_entities(payload))
        if not idx:
            raise RuntimeError("Customer list not captured (layout changed?)")
        self.index, self.index_at = idx, time.time()
        log.info("customer index: %d", len(idx))
        self._ctx.storage_state(path=str(HERE / self.cfg["session_file"]))  # keep session fresh

    def _search_ui(self, il_id: str) -> int | None:
        """Fallback when the ID is not in the loaded list page: type it in the list search box."""
        p = self._page
        hits: list = []

        def on_resp(r):
            if "Entities/" in r.url:
                try:
                    hits.append(r.json())
                except Exception:
                    pass

        p.on("response", on_resp)
        try:
            if "/entities/EntitiesListGroups" not in p.url:
                self._open("/entities/EntitiesListGroups", ["Entities/GetEntitiesListByGroup"])
            box = p.locator("input[placeholder*='חיפוש'], input[type=search]").first
            for q in (il_id, il_id.lstrip("0")):
                box.fill("")
                box.fill(q)
                box.press("Enter")
                p.wait_for_timeout(2500)
                for h in hits:
                    eid = index_entities(h).get(il_id)
                    if eid:
                        self.index[il_id] = eid
                        return eid
                row = p.locator("tbody tr", has_text=q).first
                if row.count():
                    with p.expect_navigation(url=re.compile(r"/entities/MainContext/\d+"), timeout=10000):
                        row.locator("td").nth(1).click()
                    m = re.search(r"/MainContext/(\d+)", p.url)
                    if m:
                        self.index[il_id] = int(m.group(1))
                        return int(m.group(1))
        except Exception as e:
            log.warning("ui search failed: %s", e)
        finally:
            p.remove_listener("response", on_resp)
        return None

    def lookup(self, il_id: str) -> dict | None:
        if self.mock:
            time.sleep(0.6)
            rec = self.mock_db.get(il_id)
            return json.loads(json.dumps(rec)) if rec else None
        try:
            return self._lookup(il_id)
        except RuntimeError as e:
            if "expired" not in str(e):
                raise
            self.relogin()
            return self._lookup(il_id)

    def _lookup(self, il_id: str) -> dict | None:
        stale = time.time() - self.index_at > self.cfg.get("index_ttl_minutes", 20) * 60
        if stale or il_id not in self.index:
            self._refresh_index()
        eid = self.index.get(il_id) or self._search_ui(il_id)
        if not eid:
            return None
        got = self._open(f"/entities/MainContext/{eid}",
                         ["Entities/GetPersonalData", "Insurance/GetInsuranceItems"])
        if not got["Entities/GetPersonalData"] or not got["Insurance/GetInsuranceItems"]:
            raise RuntimeError("Customer page data not captured")
        person = parse_person(got["Entities/GetPersonalData"][-1])
        if person["ssn"] and person["ssn"] != il_id:  # paranoia: never show another person's data
            log.error("SSN mismatch for entity %s", eid)
            return None
        ins = max(got["Insurance/GetInsuranceItems"], key=lambda j: len(j.get("entityItemAndForms") or []))
        return {
            "customer": {"name": person["name"], "phone": person["phone"], "agent": ""},
            "policies": parse_policies(ins, self.cfg["portal"].get("include_archived", True)),
        }


# ---------------------------------------------------------------- portal logic
def handle_request(crm: CrmClient, cfg: dict, raw_id: str, phone4: str) -> tuple[int, dict]:
    il_id = valid_il_id(raw_id)
    if not il_id:
        return 400, {"ok": False, "error": "מספר תעודת זהות לא תקין"}
    rec = crm.lookup(il_id)
    generic = (404, {"ok": False, "error": "לא נמצאו פרטים התואמים לנתונים שהוזנו"})
    if not rec:
        return generic
    if cfg["portal"].get("verify_phone_last4", True):
        if len(digits(phone4)) != 4 or digits(rec["customer"].get("phone"))[-4:] != digits(phone4):
            return generic
    c = rec["customer"]
    log.info("lookup ok id=%s policies=%d", mask_id(il_id), len(rec["policies"]))
    return 200, {
        "ok": True,
        "customer": {"name": c.get("name", ""), "id_masked": mask_id(il_id), "agent": c.get("agent", "")},
        "policies": rec["policies"],
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
    }


# ---------------------------------------------------------------- commands
def interactive_login(crm: "CrmClient", cfg) -> bool:
    """Visible browser; saves the session as soon as a logged-in smscrm page shows, then closes."""
    b = crm._launch(headless=False)
    state = HERE / cfg["session_file"]
    ctx = b.new_context(storage_state=str(state) if state.exists() else None, locale="he-IL")
    page = ctx.new_page()
    page.goto(cfg["base_url"] + "/Dashboard")
    print("\n>>> A browser window opened. Log in to smscrm there.")
    print(">>> The window closes by itself once you are logged in.\n")
    saved = False
    deadline = time.time() + 600
    while not page.is_closed() and time.time() < deadline:
        try:
            page.wait_for_timeout(1500)
            u = urlparse(page.url)
            if u.hostname == urlparse(cfg["base_url"]).hostname and not re.search(r"login|account|signin", page.url, re.I):
                page.wait_for_timeout(2000)
                ctx.storage_state(path=str(state))
                print("[OK] session saved:", state)
                saved = True
                break
        except Exception:
            break
    try:
        b.close()
    except Exception:
        pass
    if not saved:
        print("[!] No session saved (smscrm was not reached)")
    return saved


def cmd_login(args, cfg):
    crm = CrmClient(cfg)
    try:
        interactive_login(crm, cfg)
    finally:
        crm._pw and crm._pw.stop()


def ensure_session(cfg, mock):
    if not mock and not (HERE / cfg["session_file"]).exists():
        print("No saved smscrm session yet - opening login first.")
        cmd_login(None, cfg)
        if not (HERE / cfg["session_file"]).exists():
            raise RuntimeError("Login not completed")


def cmd_lookup(args, cfg):
    ensure_session(cfg, args.mock)
    crm = CrmClient(cfg, mock=args.mock, debug=args.debug)
    crm.start()
    try:
        il = valid_il_id(args.id)
        if not il:
            print("Invalid ID number (checksum)")
            return
        res = crm.lookup(il)
        out = HERE / "lookup_result.json"
        out.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        if not res:
            print("Customer not found in smscrm")
        else:
            print(f"Customer found: {len(res['policies'])} policies, phone ends {digits(res['customer'].get('phone'))[-4:] or '----'}")
            for p in res["policies"]:
                print(f"  - {p['policy_no'] or '(no number)'}  end={p['end'] or '-'}  premium={p['premium'] or '-'}  {p['status'] == 'פעילה' and 'active' or 'archived'}")
        print(f"Full result (Hebrew): {out}")
        if args.debug:
            print(f"Raw smscrm data: {HERE / 'debug'}")
    finally:
        crm.close()


def cmd_serve(args, cfg):
    ensure_session(cfg, args.mock)
    crm = CrmClient(cfg, mock=args.mock)
    crm.start()
    hits: dict[str, list[float]] = {}
    limit = cfg["portal"].get("rate_limit_per_ip_per_10min", 8)

    class H(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if urlparse(self.path).path in ("/", "/index.html"):
                self._send(200, PORTAL_HTML.read_bytes(), "text/html; charset=utf-8")
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if urlparse(self.path).path != "/api/lookup":
                return self._send(404, {"error": "not found"})
            ip, now = self.client_address[0], time.time()
            hits[ip] = [t for t in hits.get(ip, []) if now - t < 600] + [now]
            if len(hits[ip]) > limit:
                return self._send(429, {"ok": False, "error": "יותר מדי ניסיונות. נסו שוב בעוד מספר דקות"})
            try:
                data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                code, body = handle_request(crm, cfg, data.get("id", ""), data.get("phone4", ""))
            except Exception as e:
                log.exception("lookup error")
                code, body = 502, {"ok": False, "error": "המערכת אינה זמינה כרגע", "detail": str(e)[:200]}
            self._send(code, body)

        def log_message(self, *a):
            pass

    HTTPServer.allow_reuse_address = False  # Windows would otherwise let two agents share the port
    try:
        srv = HTTPServer(("127.0.0.1", args.port), H)
    except OSError:
        raise RuntimeError(f"Port {args.port} is busy - another agent window is still open. Close it and retry.")  # single thread: Playwright sync API
    url = f"http://127.0.0.1:{args.port}"
    log.info("portal on %s  (mock=%s)", url, args.mock)
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass
    srv.timeout = 20
    try:
        while True:
            srv.handle_request()   # returns after a request or 20s idle
            crm.keepalive()
    except KeyboardInterrupt:
        pass
    finally:
        crm.close()


def cmd_worker(args, cfg):
    import requests
    w = cfg["worker"]
    if not w.get("agent_key") or w["agent_key"].startswith("CHANGE-ME"):
        print("\nAgent key needed: WordPress > Settings > 'אזור אישי – smscrm' > copy the key.")
        key = input("Paste the agent key here and press Enter: ").strip()
        if len(key) < 20:
            raise RuntimeError("Invalid key")
        w["agent_key"] = key
        cp = HERE / "config.json"
        cur = json.loads(cp.read_text(encoding="utf-8")) if cp.exists() else {}
        cur.setdefault("worker", {}).update({"agent_key": key, "site_url": w["site_url"]})
        cp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        print("[OK] key saved to config.json\n")
    base = w["site_url"].rstrip("/") + "/wp-json/insfm-portal/v1/agent"
    hdr = {"X-Agent-Key": w["agent_key"]}
    ensure_session(cfg, args.mock)
    crm = CrmClient(cfg, mock=args.mock)
    crm.start()
    log.info("worker polling %s every %ss (mock=%s)", base, w.get("poll_seconds", 3), args.mock)
    print("\n[OK] Worker running. Keep this window open (minimize it). Customers can use the website now.\n")
    try:
        while True:
            try:
                r = requests.get(base + "/jobs", headers=hdr, timeout=15)
                if r.status_code == 401:
                    log.error("website rejected the agent key (401) - fix worker.agent_key in config.json")
                    time.sleep(30)
                    continue
                r.raise_for_status()
                for job in r.json().get("jobs", []):
                    try:
                        code, body = handle_request(crm, cfg, job["id_number"], job.get("phone4", ""))
                    except Exception:
                        log.exception("job %s failed", job["job"])
                        code, body = 502, {"ok": False, "error": "המערכת אינה זמינה כרגע"}
                    requests.post(f"{base}/jobs/{job['job']}", headers=hdr, json={"code": code, "result": body}, timeout=15)
            except Exception as e:
                log.warning("poll error: %s", e)
                time.sleep(10)
            crm.keepalive()
            time.sleep(w.get("poll_seconds", 3))
    except KeyboardInterrupt:
        pass
    finally:
        crm.close()


def menu() -> list[str]:
    print("""
  smscrm agent
  ------------
  1  Login to smscrm (once)
  2  Demo - sample data          (opens portal in browser)
  3  Demo - real smscrm data     (local only, opens portal in browser)
  4  Check one customer by ID number
  5  Worker - connect to website
""")
    c = input("Choose 1-5: ").strip()
    if c == "4":
        return ["lookup", "--id", input("ID number: ").strip(), "--debug"]
    return {"1": ["login"], "2": ["serve", "--mock"], "3": ["serve"], "5": ["worker"]}.get(c, ["serve", "--mock"])


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    a = sub.add_parser("lookup"); a.add_argument("--id", required=True); a.add_argument("--mock", action="store_true"); a.add_argument("--debug", action="store_true")
    a = sub.add_parser("serve"); a.add_argument("--mock", action="store_true"); a.add_argument("--port", type=int, default=8765)
    a = sub.add_parser("worker"); a.add_argument("--mock", action="store_true")
    argv = sys.argv[1:] or menu()
    args = ap.parse_args(argv)
    cfg = load_config()
    try:
        {"login": cmd_login, "lookup": cmd_lookup, "serve": cmd_serve, "worker": cmd_worker}[args.cmd](args, cfg)
    except Exception as e:
        log.exception("failed: %s", e)
        if FROZEN and not sys.argv[1:]:
            input("\nPress Enter to close")
        raise SystemExit(1)
    if FROZEN and not sys.argv[1:] and args.cmd in ("lookup", "login"):
        input("\nPress Enter to close")


if __name__ == "__main__":
    main()
