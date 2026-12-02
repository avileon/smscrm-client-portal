"""
smscrm client-portal agent (Windows / any OS)

Modes:
  python agent.py recon               open a visible browser, log in, record every JSON/XHR + HTML snapshot
                                      while you click through a customer -> calibrates selectors / API capture
  python agent.py lookup --id 123456782 [--mock]
                                      fetch one customer's policies, print JSON
  python agent.py serve [--mock] [--port 8765]
                                      local demo: serves ../portal/index.html + /api/lookup on 127.0.0.1
  python agent.py worker [--mock]     production: polls the WordPress queue (insfm-client-portal plugin),
                                      answers lookups, posts results back. Outbound HTTPS only, no open ports.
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

HERE = Path(__file__).resolve().parent
PORTAL_HTML = HERE.parent / "portal" / "index.html"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(HERE / "agent.log", encoding="utf-8")],
)
log = logging.getLogger("agent")


# ---------------------------------------------------------------- helpers
def load_config() -> dict:
    p = HERE / "config.json"
    if not p.exists():
        p = HERE / "config.example.json"
        log.warning("config.json missing - using config.example.json")
    cfg = json.loads(p.read_text(encoding="utf-8"))
    cfg["username"] = os.environ.get("SMSCRM_USER") or cfg.get("username", "")
    cfg["password"] = os.environ.get("SMSCRM_PASS") or cfg.get("password", "")
    return cfg


def valid_il_id(raw: str) -> str | None:
    """Israeli ID checksum. Returns 9-digit normalized ID or None."""
    d = re.sub(r"\D", "", raw or "")
    if not d or len(d) > 9:
        return None
    d = d.zfill(9)
    total = 0
    for i, ch in enumerate(d):
        n = int(ch) * (1 if i % 2 == 0 else 2)
        total += n - 9 if n > 9 else n
    return d if total % 10 == 0 else None


def last4(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")[-4:]


def mask_id(i: str) -> str:
    return "*****" + i[-4:]


# ---------------------------------------------------------------- CRM access
class CrmClient:
    """Wraps a single Playwright browser session against app.smscrm.co.il."""

    def __init__(self, cfg: dict, mock: bool = False, headless: bool | None = None):
        self.cfg = cfg
        self.mock = mock
        self.sel = cfg["selectors"]
        self.headless = cfg.get("headless", True) if headless is None else headless
        self._pw = self._browser = self._ctx = self._page = None
        if mock:
            self.mock_db = json.loads((HERE / "mock_data.json").read_text(encoding="utf-8"))

    # -- lifecycle
    def start(self):
        if self.mock:
            return
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=self.headless)
        state = HERE / self.cfg.get("session_file", "session_state.json")
        self._ctx = self._browser.new_context(
            storage_state=str(state) if state.exists() else None, locale="he-IL"
        )
        self._ctx.set_default_timeout(self.cfg.get("timeout_ms", 20000))
        self._page = self._ctx.new_page()
        self.ensure_login()

    def close(self):
        for o in (self._ctx, self._browser):
            try:
                o and o.close()
            except Exception:
                pass
        if self._pw:
            self._pw.stop()

    # -- auth
    def is_logged_in(self) -> bool:
        try:
            return self._page.locator(self.sel["logged_in_marker"]).first.is_visible(timeout=2500)
        except Exception:
            return False

    def ensure_login(self):
        p = self._page
        p.goto(self.cfg["base_url"] + "/Dashboard", wait_until="domcontentloaded")
        if self.is_logged_in():
            return
        if not (self.cfg["username"] and self.cfg["password"]):
            raise RuntimeError("Missing SMSCRM_USER / SMSCRM_PASS")
        log.info("logging in to smscrm")
        p.goto(self.cfg["login_url"], wait_until="domcontentloaded")
        p.locator(self.sel["login_user"]).first.fill(self.cfg["username"])
        p.locator(self.sel["login_pass"]).first.fill(self.cfg["password"])
        p.locator(self.sel["login_submit"]).first.click()
        p.wait_for_load_state("networkidle")
        if not self.is_logged_in():
            self._snapshot("login_failed")
            raise RuntimeError("Login failed (2FA/captcha? see snapshots/)")
        self._ctx.storage_state(path=str(HERE / self.cfg.get("session_file", "session_state.json")))
        log.info("login ok, session saved")

    # -- lookup
    def lookup(self, il_id: str) -> dict | None:
        if self.mock:
            time.sleep(0.6)  # feel of a real fetch
            rec = self.mock_db.get(il_id)
            return json.loads(json.dumps(rec)) if rec else None
        try:
            return self._lookup_live(il_id)
        except Exception as e:
            log.warning("lookup failed (%s) - re-login and retry once", e)
            self._snapshot("lookup_error")
            self.ensure_login()
            return self._lookup_live(il_id)

    def _lookup_live(self, il_id: str) -> dict | None:
        p, s = self._page, self.sel
        captured: list = []
        api = self.cfg.get("api_capture", {})
        frag = (api.get("url_contains") or "").lower()

        def on_resp(r):
            if frag and frag in r.url.lower():
                try:
                    captured.append(r.json())
                except Exception:
                    pass

        if frag:
            p.on("response", on_resp)
        try:
            # 1. open customer
            tpl = self.cfg.get("search_url_template")
            if tpl:
                p.goto(tpl.format(id=il_id), wait_until="networkidle")
            else:
                box = p.locator(s["search_input"]).first
                box.fill(il_id)
                if s.get("search_submit"):
                    p.locator(s["search_submit"]).first.click()
                else:
                    box.press("Enter")
                p.wait_for_load_state("networkidle")
            res = p.locator(s["customer_result"]).first
            if not res.is_visible(timeout=5000):
                return None
            res.click()
            p.wait_for_load_state("networkidle")

            customer = {
                "name": self._text(s.get("customer_name")),
                "phone": self._text(s.get("customer_phone")),
            }

            # 2. policies
            if s.get("policies_tab"):
                tab = p.locator(s["policies_tab"]).first
                if tab.is_visible(timeout=3000):
                    tab.click()
                    p.wait_for_load_state("networkidle")

            if captured:
                policies = self._from_json(captured[-1], api.get("list_path", ""))
            else:
                policies = self._from_table(s["policies_table"])
            return {"customer": customer, "policies": policies}
        finally:
            if frag:
                p.remove_listener("response", on_resp)

    def _text(self, selector: str | None) -> str:
        if not selector:
            return ""
        try:
            return self._page.locator(selector).first.inner_text(timeout=2000).strip()
        except Exception:
            return ""

    def _map_key(self, header: str) -> str:
        h = header.strip()
        # longest match wins ("מספר פוליסה" before "פוליסה")
        for k in sorted(self.cfg["column_map"], key=len, reverse=True):
            if k in h:
                return self.cfg["column_map"][k]
        return h

    def _from_table(self, selector: str) -> list[dict]:
        rows = self._page.eval_on_selector(
            selector,
            """t => {
                const hs = [...t.querySelectorAll('thead th, tr:first-child th')].map(x => x.innerText.trim());
                return [...t.querySelectorAll('tbody tr')].map(tr =>
                    Object.fromEntries([...tr.querySelectorAll('td')].map((td,i) => [hs[i] || ('col'+i), td.innerText.trim()])));
            }""",
        )
        return [{self._map_key(k): v for k, v in r.items() if v} for r in rows]

    def _from_json(self, data, path: str) -> list[dict]:
        for part in [x for x in path.split(".") if x]:
            data = data[part]
        if isinstance(data, dict):
            data = next((v for v in data.values() if isinstance(v, list)), [])
        return [{self._map_key(str(k)): v for k, v in row.items()} for row in data]

    def _snapshot(self, tag: str):
        try:
            d = HERE / "snapshots"
            d.mkdir(exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            self._page.screenshot(path=str(d / f"{ts}-{tag}.png"), full_page=True)
            (d / f"{ts}-{tag}.html").write_text(self._page.content(), encoding="utf-8")
        except Exception:
            pass


# ---------------------------------------------------------------- portal logic (shared by serve/worker)
def handle_request(crm: CrmClient, cfg: dict, raw_id: str, phone4: str) -> tuple[int, dict]:
    il_id = valid_il_id(raw_id)
    if not il_id:
        return 400, {"ok": False, "error": "מספר תעודת זהות לא תקין"}
    rec = crm.lookup(il_id)
    generic = (404, {"ok": False, "error": "לא נמצאו פרטים התואמים לנתונים שהוזנו"})
    if not rec:
        return generic
    if cfg.get("portal", {}).get("verify_phone_last4", True):
        if not phone4 or last4(rec["customer"].get("phone", "")) != re.sub(r"\D", "", phone4):
            return generic  # same message: don't reveal that the ID exists
    cust = rec["customer"]
    log.info("lookup ok id=%s policies=%d", mask_id(il_id), len(rec["policies"]))
    return 200, {
        "ok": True,
        "customer": {"name": cust.get("name", ""), "id_masked": mask_id(il_id), "agent": cust.get("agent", "")},
        "policies": rec["policies"],
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
    }


# ---------------------------------------------------------------- modes
def cmd_lookup(args, cfg):
    crm = CrmClient(cfg, mock=args.mock)
    crm.start()
    try:
        il = valid_il_id(args.id)
        print(json.dumps(crm.lookup(il) if il else {"error": "bad id"}, ensure_ascii=False, indent=2))
    finally:
        crm.close()


def cmd_serve(args, cfg):
    crm = CrmClient(cfg, mock=args.mock)
    crm.start()
    hits: dict[str, list[float]] = {}
    limit = cfg.get("portal", {}).get("rate_limit_per_ip_per_10min", 8)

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
            ip = self.client_address[0]
            now = time.time()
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

    # single-threaded on purpose: Playwright sync API must stay on one thread
    srv = HTTPServer(("127.0.0.1", args.port), H)
    log.info("portal demo on http://127.0.0.1:%d  (mock=%s)", args.port, args.mock)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        crm.close()


def cmd_worker(args, cfg):
    import requests

    w = cfg["worker"]
    base = w["site_url"].rstrip("/") + "/wp-json/insfm-portal/v1/agent"
    hdr = {"X-Agent-Key": w["agent_key"]}
    crm = CrmClient(cfg, mock=args.mock)
    crm.start()
    log.info("worker polling %s every %ss (mock=%s)", base, w.get("poll_seconds", 3), args.mock)
    try:
        while True:
            try:
                r = requests.get(base + "/jobs", headers=hdr, timeout=15)
                r.raise_for_status()
                for job in r.json().get("jobs", []):
                    try:
                        code, body = handle_request(crm, cfg, job["id_number"], job.get("phone4", ""))
                    except Exception as e:
                        log.exception("job %s failed", job["job"])
                        code, body = 502, {"ok": False, "error": "המערכת אינה זמינה כרגע"}
                    requests.post(f"{base}/jobs/{job['job']}", headers=hdr,
                                  json={"code": code, "result": body}, timeout=15)
            except Exception as e:
                log.warning("poll error: %s", e)
                time.sleep(10)
            time.sleep(w.get("poll_seconds", 3))
    except KeyboardInterrupt:
        pass
    finally:
        crm.close()


def cmd_recon(args, cfg):
    """Visible browser. Records JSON responses + HTML/PNG per navigation into recon/."""
    from playwright.sync_api import sync_playwright

    out = HERE / "recon"
    out.mkdir(exist_ok=True)
    n = {"i": 0}
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=False)
        ctx = b.new_context(locale="he-IL")
        page = ctx.new_page()

        def on_resp(r):
            if "json" in (r.headers.get("content-type") or ""):
                n["i"] += 1
                try:
                    (out / f"xhr-{n['i']:04d}.json").write_text(
                        json.dumps({"url": r.url, "status": r.status, "body": r.json()}, ensure_ascii=False, indent=1),
                        encoding="utf-8")
                except Exception:
                    pass

        page.on("response", on_resp)
        page.goto(cfg["login_url"])
        print("\n>>> התחבר/י, פתח/י לקוח לדוגמה ואת לשונית הפוליסות. סגירת הדפדפן = סיום.\n")
        last_url, last_len = "", 0
        while not page.is_closed():
            try:
                page.wait_for_timeout(1500)
                html = page.content()
                # snapshot on URL change or significant DOM change (SPA tabs)
                if page.url != last_url or abs(len(html) - last_len) > 2000:
                    last_url, last_len = page.url, len(html)
                    n["i"] += 1
                    page.screenshot(path=str(out / f"page-{n['i']:04d}.png"), full_page=True)
                    (out / f"page-{n['i']:04d}.html").write_text(f"<!-- {page.url} -->\n" + html, encoding="utf-8")
                    ctx.storage_state(path=str(HERE / cfg.get("session_file", "session_state.json")))
            except Exception:
                break
        try:
            b.close()
        except Exception:
            pass
    print(f"saved to {out}  - שלח/י את התיקייה (בלי session_state.json) לכיול הסלקטורים")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("recon")
    a = sub.add_parser("lookup"); a.add_argument("--id", required=True); a.add_argument("--mock", action="store_true")
    a = sub.add_parser("serve"); a.add_argument("--mock", action="store_true"); a.add_argument("--port", type=int, default=8765)
    a = sub.add_parser("worker"); a.add_argument("--mock", action="store_true")
    args = ap.parse_args()
    cfg = load_config()
    {"recon": cmd_recon, "lookup": cmd_lookup, "serve": cmd_serve, "worker": cmd_worker}[args.cmd](args, cfg)


if __name__ == "__main__":
    main()
