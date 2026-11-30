#!/usr/bin/env python3
"""
NetAcad Course Monitor
Logs into https://www.netacad.com with Playwright (headless Chromium),
navigates to the course page, finds all assessments/exams/quizzes,
and sends a Telegram notification when any item becomes unlocked/available.
"""

import os
import sys
import json
import time
import re
import requests
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout


NETACAD_EMAIL    = os.environ.get("NETACAD_EMAIL")
NETACAD_PASSWORD = os.environ.get("NETACAD_PASSWORD")
COURSE_URL       = os.environ.get("NETACAD_COURSE_URL",
                   "https://www.netacad.com/launch?id=bdb89972-26c3-4dae-8768-23e8cafc820c&tab=learning")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID")
STATE_FILE = "seen_netacad.json"

# Keywords that mean an item is LOCKED (we skip these)
LOCKED_KEYWORDS = ["locked", "unavailable", "not available", "coming soon", "closed"]

# Module types we care about
ALERT_TYPES = ["quiz", "exam", "assessment", "assignment", "test", "practice"]


def send_telegram(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[!] Telegram credentials not set.")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }, timeout=15)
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
                return json.load(f)
        except Exception:
            pass
    return {"seen_items": {}}


def save_state(state: dict):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def is_locked(text: str) -> bool:
    t = text.lower()
    return any(kw in t for kw in LOCKED_KEYWORDS)


def is_assessment_type(text: str) -> bool:
    t = text.lower()
    return any(kw in t for kw in ALERT_TYPES)


def run_monitor():
    if not NETACAD_EMAIL or not NETACAD_PASSWORD:
        print("[!] NETACAD_EMAIL and NETACAD_PASSWORD environment variables are required.")
        sys.exit(1)

    state = load_state()
    seen = state.get("seen_items", {})
    is_initial = len(seen) == 0

    print(f"[*] Starting NetAcad monitor for: {COURSE_URL}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"
        )
        page = ctx.new_page()

        # ----- LOGIN -----
        print("[*] Navigating to NetAcad login...")
        page.goto("https://www.netacad.com/", timeout=30000)
        time.sleep(2)

        # Click Sign In button
        try:
            page.click("text=Sign In", timeout=8000)
        except PWTimeout:
            try:
                page.click("a[href*='login'], button[class*='login'], a[class*='signin']", timeout=8000)
            except PWTimeout:
                page.goto("https://id.cisco.com/signin/oauth/vFOzBBKBhgvRD/authorize", timeout=30000)

        time.sleep(3)
        print(f"[*] Login page URL: {page.url}")

        # Fill email
        try:
            page.fill("input[type='email'], input[name='username'], input[id*='email'], input[id*='user']",
                      NETACAD_EMAIL, timeout=10000)
            time.sleep(0.5)
        except PWTimeout:
            print("[!] Could not find email field")

        # Click Next if needed (Cisco has 2-step)
        for btn in ["text=Next", "text=Continue", "input[type='submit']"]:
            try:
                page.click(btn, timeout=3000)
                time.sleep(2)
                break
            except PWTimeout:
                pass

        # Fill password
        try:
            page.fill("input[type='password']", NETACAD_PASSWORD, timeout=10000)
            time.sleep(0.5)
        except PWTimeout:
            print("[!] Could not find password field")

        # Submit login
        for btn in ["text=Sign In", "text=Login", "text=Log In", "input[type='submit']", "button[type='submit']"]:
            try:
                page.click(btn, timeout=3000)
                time.sleep(3)
                break
            except PWTimeout:
                pass

        print(f"[*] Post-login URL: {page.url}")

        # ----- NAVIGATE TO COURSE -----
        print(f"[*] Opening course page...")
        page.goto(COURSE_URL, timeout=30000)
        page.wait_for_load_state("networkidle", timeout=30000)
        time.sleep(4)

        print(f"[+] Course page loaded: {page.url}")

        # ----- SCAN ITEMS -----
        # Collect all visible text items and their status (locked/available)
        # NetAcad renders content as list items or cards
        items_found = []

        # Try to find module rows / items on the page
        # Look for elements that mention quiz/exam/assignment
        all_text_elements = page.query_selector_all(
            "li, .item-row, .activity-row, .module-item, .assessment-item, [class*='item'], [class*='activity'], [class*='module']"
        )

        for el in all_text_elements:
            try:
                text = el.inner_text().strip()
                if not text or len(text) < 5:
                    continue
                if not is_assessment_type(text):
                    continue

                # Try to get a link
                link_el = el.query_selector("a[href]")
                href = ""
                if link_el:
                    href = link_el.get_attribute("href") or ""
                    if href and not href.startswith("http"):
                        href = "https://www.netacad.com" + href

                # Build a stable ID
                item_id = re.sub(r'\s+', '_', text[:80].lower())

                locked = is_locked(text)
                items_found.append({
                    "id": item_id,
                    "text": text[:200],
                    "url": href or COURSE_URL,
                    "locked": locked
                })
            except Exception:
                pass

        # Deduplicate by id
        seen_ids_in_scan = set()
        unique_items = []
        for it in items_found:
            if it["id"] not in seen_ids_in_scan:
                seen_ids_in_scan.add(it["id"])
                unique_items.append(it)

        print(f"[+] Found {len(unique_items)} assessment-type items on the page.")
        for it in unique_items:
            status = "LOCKED" if it["locked"] else "AVAILABLE"
            print(f"    [{status}] {it['text'][:80]}")

        browser.close()

    # ----- COMPARE STATE & ALERT -----
    if is_initial:
        print("[*] First run: saving baseline state...")
        for it in unique_items:
            seen[it["id"]] = {"locked": it["locked"], "text": it["text"]}
        state["seen_items"] = seen
        save_state(state)

        send_telegram(
            "<b>🎓 NetAcad Monitor Activated!</b>\n\n"
            f"✅ Course is being watched: <b>Networking Academy</b>\n"
            f"📋 Assessments indexed: <b>{len(unique_items)}</b>\n\n"
            "<i>You'll get an instant alert the moment any exam, quiz, or assignment becomes available!</i>\n\n"
            f"🔗 <a href='{COURSE_URL}'>Open NetAcad Course</a>"
        )
        print("[+] Initial baseline saved and welcome Telegram message sent.")
        return

    # Check for newly unlocked items
    new_available = []
    for it in unique_items:
        prev = seen.get(it["id"])
        if it["locked"]:
            # Update state to reflect still locked
            seen[it["id"]] = {"locked": True, "text": it["text"]}
            continue
        # Item is currently AVAILABLE
        if prev is None or prev.get("locked", True):
            # Was not seen before OR was previously locked → newly unlocked!
            new_available.append(it)
        seen[it["id"]] = {"locked": False, "text": it["text"]}

    if not new_available:
        print("[*] No newly unlocked assessments detected.")
    else:
        print(f"[🚨] {len(new_available)} item(s) newly available!")
        for it in new_available:
            title_line = it["text"].split("\n")[0][:120]
            msg = (
                "🚨 <b>NetAcad Exam / Assessment Unlocked!</b>\n\n"
                f"📌 <b>Item:</b> {title_line}\n\n"
                f"🔗 <a href='{it['url']}'>Open on NetAcad</a>"
            )
            send_telegram(msg)
            time.sleep(1)

    state["seen_items"] = seen
    save_state(state)
    print("[+] State updated.")


if __name__ == "__main__":
    run_monitor()
