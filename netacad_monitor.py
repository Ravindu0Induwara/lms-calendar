#!/usr/bin/env python3
"""
NetAcad Course Monitor
Logs into https://www.netacad.com with Playwright (headless Chromium),
navigates to the course page, scans all modules/assessments/exams/assignments,
and sends a Telegram notification ONLY when something new is uploaded, unlocked, or changed.
"""

import os
import sys
import json
import time
import re
import html
import hashlib
import requests
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout


NETACAD_EMAIL = os.environ.get("NETACAD_EMAIL")
NETACAD_PASSWORD = os.environ.get("NETACAD_PASSWORD")
COURSE_URL = os.environ.get(
    "NETACAD_COURSE_URL",
    "https://www.netacad.com/launch?id=bdb89972-26c3-4dae-8768-23e8cafc820c&tab=learning",
)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
STATE_FILE = os.environ.get("NETACAD_STATE_FILE", "seen_netacad.json")

LOCKED_KEYWORDS = ["locked", "unavailable", "not available", "coming soon", "closed", "restricted"]
ALERT_TYPES = ["quiz", "exam", "assessment", "assignment", "test", "practice", "packet tracer", "lab", "module"]


def send_telegram(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[!] Telegram credentials not set.")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if r.status_code == 200:
            print("[+] Telegram alert sent!")
            return True
        print(f"[!] Telegram error {r.status_code}: {r.text}")
    except Exception as e:
        print(f"[!] Telegram send failed: {e}")
    return False


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    data.setdefault("initialized", len(data.get("seen_items", {})) > 0)
                    data.setdefault("seen_items", {})
                    return data
        except Exception as e:
            print(f"[!] Warning: Could not read {STATE_FILE}: {e}")
    return {"initialized": False, "seen_items": {}}


def save_state(state: dict):
    state["last_updated"] = int(time.time())
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def is_locked(text: str) -> bool:
    t = text.lower()
    return any(kw in t for kw in LOCKED_KEYWORDS)


def is_relevant_item(text: str) -> bool:
    t = text.lower()
    return any(kw in t for kw in ALERT_TYPES)


def dismiss_cookie_banner(page):
    for selector in [
        "button:has-text('Accept All')",
        "button:has-text('Accept')",
        "#onetrust-accept-btn-handler",
    ]:
        try:
            page.click(selector, timeout=2000)
            time.sleep(0.5)
            break
        except PWTimeout:
            pass


def perform_login(page):
    """Logs into NetAcad via the course launch URL redirect or Sign In flow."""
    print("[*] Opening course URL (will redirect to login if needed)...")
    page.goto(COURSE_URL, timeout=45000, wait_until="domcontentloaded")
    time.sleep(4)
    dismiss_cookie_banner(page)

    # If on netacad landing/launch without login form, click Sign In / Login if present
    if "netacad.com" in page.url and not page.query_selector("input[type='password']"):
        for btn in ["text=Sign In", "text=Log In", "text=Login", "a[href*='login']", "button[class*='login']"]:
            try:
                page.click(btn, timeout=3000)
                time.sleep(3)
                break
            except PWTimeout:
                pass

    print(f"[*] Current auth URL: {page.url}")

    # Fill email if email field is visible
    email_selectors = "input[type='email'], input[name='username'], input[name='identifier'], input[id*='email'], input[id*='user']"
    try:
        page.wait_for_selector(email_selectors, timeout=10000)
        page.fill(email_selectors, NETACAD_EMAIL)
        time.sleep(0.5)
        for btn in ["button:has-text('Next')", "button:has-text('Continue')", "input[type='submit']", "button[type='submit']"]:
            try:
                if not page.query_selector("input[type='password']"):
                    page.click(btn, timeout=3000)
                    time.sleep(2.5)
                    break
            except PWTimeout:
                pass
    except PWTimeout:
        print("[*] Email field not shown (may already be authenticated or different flow).")

    # Fill password if password field is visible
    try:
        page.wait_for_selector("input[type='password']", timeout=10000)
        page.fill("input[type='password']", NETACAD_PASSWORD)
        time.sleep(0.5)
        for btn in ["button:has-text('Sign In')", "button:has-text('Log In')", "button:has-text('Verify')", "input[type='submit']", "button[type='submit']"]:
            try:
                page.click(btn, timeout=3000)
                time.sleep(4)
                break
            except PWTimeout:
                pass
    except PWTimeout:
        print("[*] Password field not shown.")

    print(f"[*] Post-login URL: {page.url}")


def extract_items_from_frame(frame) -> list:
    items = []
    selectors = (
        "li, .item-row, .activity-row, .module-item, .assessment-item, "
        "[class*='item'], [class*='activity'], [class*='module'], [role='listitem']"
    )
    try:
        elements = frame.query_selector_all(selectors)
    except Exception:
        return items

    for el in elements:
        try:
            text = el.inner_text().strip()
            if not text or len(text) < 5 or len(text) > 500:
                continue
            if not is_relevant_item(text):
                continue

            link_el = el.query_selector("a[href]")
            href = ""
            if link_el:
                href = link_el.get_attribute("href") or ""
                if href and not href.startswith("http"):
                    href = "https://www.netacad.com" + href

            # Normalize whitespace for stable ID
            first_line = re.sub(r"\s+", " ", text.split("\n")[0]).strip()
            item_id = hashlib.md5(first_line.lower().encode("utf-8")).hexdigest()[:16]

            # Check aria-disabled / disabled / lock icons in HTML too
            inner_html = el.inner_html().lower()
            locked = is_locked(text) or ("lock" in inner_html and "unlock" not in inner_html) or ("aria-disabled=\"true\"" in inner_html)

            items.append({
                "id": item_id,
                "title": first_line[:150],
                "text": re.sub(r"\s+", " ", text)[:250],
                "url": href or COURSE_URL,
                "locked": locked,
            })
        except Exception:
            pass
    return items


def run_monitor():
    if not NETACAD_EMAIL or not NETACAD_PASSWORD:
        print("[!] NETACAD_EMAIL and NETACAD_PASSWORD environment variables are required.")
        sys.exit(1)

    state = load_state()
    seen = state.get("seen_items", {})
    is_initial = not state.get("initialized", False)

    print(f"[*] Starting NetAcad monitor (initialized={state.get('initialized')}) for: {COURSE_URL}")

    unique_items = []
    api_items = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
        )
        page = ctx.new_page()

        # Intercept JSON API responses for course/assessment metadata if available
        def handle_response(resp):
            try:
                if "application/json" in (resp.headers.get("content-type") or "") and resp.status == 200:
                    url_l = resp.url.lower()
                    if any(k in url_l for k in ["course", "module", "assessment", "activity", "curriculum", "learning"]):
                        data = resp.json()
                        text_blob = json.dumps(data)
                        if len(text_blob) > 100 and any(k in text_blob.lower() for k in ["exam", "quiz", "assessment"]):
                            api_items.append((resp.url, data))
            except Exception:
                pass

        page.on("response", handle_response)

        perform_login(page)

        print("[*] Navigating to course page...")
        page.goto(COURSE_URL, timeout=45000, wait_until="domcontentloaded")
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except PWTimeout:
            pass
        time.sleep(5)

        print(f"[+] Course page loaded: {page.url}")

        # Scan main frame + any embedded iframes
        raw_items = []
        for frame in page.frames:
            raw_items.extend(extract_items_from_frame(frame))

        seen_ids_in_scan = set()
        for it in raw_items:
            if it["id"] not in seen_ids_in_scan:
                seen_ids_in_scan.add(it["id"])
                unique_items.append(it)

        print(f"[+] Found {len(unique_items)} course/assessment items on the page (API payloads captured: {len(api_items)}).")
        for it in unique_items:
            status = "LOCKED" if it["locked"] else "AVAILABLE"
            print(f"    [{status}] {it['title'][:80]}")

        browser.close()

    # If scan returned 0 items (e.g. transient load issue or login wall), do NOT wipe state or spam Telegram
    if len(unique_items) == 0:
        print("[!] Warning: 0 items found on NetAcad page. Skipping state overwrite and notifications.")
        if not state.get("initialized"):
            # Mark initialized so we never spam activation alerts even if page structure yields 0 items
            state["initialized"] = True
            save_state(state)
        return

    # First-time baseline: save silently without spamming Telegram
    if is_initial:
        print("[*] Initial baseline run: indexing existing NetAcad items silently...")
        for it in unique_items:
            seen[it["id"]] = {"locked": it["locked"], "title": it["title"], "text": it["text"]}
        state["seen_items"] = seen
        state["initialized"] = True
        save_state(state)
        print(f"[+] Baseline saved ({len(unique_items)} items). No alert sent until something changes.")
        return

    # Compare against previous state: alert ONLY on newly added, newly unlocked, or changed items
    alerts = []
    for it in unique_items:
        prev = seen.get(it["id"])
        if prev is None:
            if not it["locked"]:
                alerts.append(("🆕 New Exam / Material Available!", it))
        else:
            was_locked = prev.get("locked", True)
            if was_locked and not it["locked"]:
                alerts.append(("🚨 NetAcad Exam / Assessment Unlocked!", it))
            elif not it["locked"] and prev.get("text") != it["text"]:
                alerts.append(("🔄 NetAcad Item Updated!", it))

        seen[it["id"]] = {"locked": it["locked"], "title": it["title"], "text": it["text"]}

    if not alerts:
        print("[*] No new, unlocked, or changed NetAcad items detected.")
    else:
        print(f"[🚨] {len(alerts)} NetAcad change(s) detected!")
        for header, it in alerts:
            safe_title = html.escape(it["title"])
            safe_url = html.escape(it["url"], quote=True)
            msg = (
                f"<b>{header}</b>\n\n"
                f"📌 <b>Item:</b> {safe_title}\n\n"
                f"🔗 <a href='{safe_url}'>Open on NetAcad</a>"
            )
            send_telegram(msg)
            time.sleep(1)

    state["seen_items"] = seen
    state["initialized"] = True
    save_state(state)
    print("[+] NetAcad state updated.")


if __name__ == "__main__":
    run_monitor()
