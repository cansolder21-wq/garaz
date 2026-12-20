#!/usr/bin/env python3
"""OLX -> Telegram monitor nowych ogłoszeń."""
import html
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests

try:  # podszywanie się pod Chrome (pomaga przy Cloudflare)
    from curl_cffi import requests as http
    EXTRA = {"impersonate": "chrome"}
except ImportError:
    http = requests
    EXTRA = {}

OLX_URL = os.environ["OLX_URL"].strip()
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()

LOOPS = int(os.getenv("LOOPS", "4"))                    # ile sprawdzeń na jedno uruchomienie
INTERVAL = int(os.getenv("INTERVAL_SECONDS", "75"))     # przerwa między sprawdzeniami
MAX_AGE_HOURS = int(os.getenv("MAX_AGE_HOURS", "48"))   # ignoruj stare, "odświeżone" ogłoszenia
MAX_PER_CHECK = 10                                      # zabezpieczenie przed zalewem wiadomości
FAILS_BEFORE_ALERT = 6                                  # po ilu błędach z rzędu wysłać alarm

STATE_FILE = Path(os.getenv("STATE_FILE", "seen.json"))
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.5",
}


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------- stan ----------
def load_state():
    try:
        s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        s.setdefault("seen", [])
        s.setdefault("fails", 0)
        s.setdefault("alerted", False)
        return s
    except Exception:
        return {"seen": [], "fails": 0, "alerted": False, "initialized": False}


def save_state(state):
    state["seen"] = state["seen"][-3000:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


# ---------- Telegram ----------
def tg(method, **payload):
    r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                      json={"chat_id": CHAT_ID, **payload}, timeout=20)
    if not r.ok:
        raise RuntimeError(f"Telegram {method}: {r.status_code} {r.text[:200]}")
    return r.json()


def tg_text(text):
    try:
        tg("sendMessage", text=text, parse_mode="HTML", disable_web_page_preview=True)
    except Exception as e:
        log(f"Błąd wysyłki do Telegrama: {e}")


def send_ad(ad):
    text = (f"🚗 <b>{html.escape(ad['title'])}</b>\n"
            f"💰 {html.escape(ad['price'])}\n"
            f"📍 {html.escape(ad['location'])}\n"
            f"🔗 <a href=\"{html.escape(ad['url'])}\">Otwórz ogłoszenie</a>")
    if ad.get("photo"):
        try:
            tg("sendPhoto", photo=ad["photo"], caption=text, parse_mode="HTML")
            return
        except Exception as e:
            log(f"Zdjęcie nie przeszło ({e}), wysyłam sam tekst")
    tg("sendMessage", text=text, parse_mode="HTML", disable_web_page_preview=False)


# ---------- OLX ----------
def build_url():
    """Dopisuje sortowanie od najnowszych."""
    u = urlparse(OLX_URL)
    q = [(k, v) for k, v in parse_qsl(u.query) if k != "search[order]"]
    q.append(("search[order]", "created_at:desc"))
    return urlunparse(u._replace(query=urlencode(q)))


def fetch_page():
    r = http.get(build_url(), headers=HEADERS, timeout=30, **EXTRA)
    if r.status_code != 200:
        raise RuntimeError(f"OLX zwróciło HTTP {r.status_code}")
    return r.text


def extract_state(page):
    m = re.search(r'__PRERENDERED_STATE__\s*=\s*("(?:[^"\\]|\\.)*")', page)
    if not m:
        return None
    return json.loads(json.loads(m.group(1)))


def find_ads(node):
    if isinstance(node, dict):
        ads = node.get("ads")
        if isinstance(ads, list) and ads and isinstance(ads[0], dict) and "url" in ads[0]:
            return ads
        for v in node.values():
            found = find_ads(v)
            if found:
                return found
    elif isinstance(node, list):
        for v in node:
            found = find_ads(v)
            if found:
                return found
    return None


def normalize(ad):
    loc = ad.get("location") or {}
    parts = [loc.get("cityName"), loc.get("districtName")]
    location = ", ".join(p for p in parts if p) or "brak lokalizacji"

    price = ad.get("price") or {}
    reg = price.get("regularPrice") or {}
    price_txt = price.get("displayValue")
    if not price_txt and reg.get("value") is not None:
        price_txt = f"{reg['value']} {reg.get('currencyCode', 'PLN')}"
    price_txt = price_txt or "brak ceny"

    url = ad.get("url", "")
    if url.startswith("/"):
        url = "https://www.olx.pl" + url

    photo = None
    photos = ad.get("photos") or []
    if photos and isinstance(photos[0], str):
        photo = photos[0].replace("{width}", "600").replace("{height}", "450")
        if "{" in photo or not photo.startswith("http"):
            photo = None

    return {"id": str(ad.get("id") or url), "title": ad.get("title") or "(bez tytułu)",
            "price": price_txt, "location": location, "url": url,
            "photo": photo, "created": ad.get("createdTime")}


def fallback_parse(page):
    """Awaryjnie: same linki /d/oferta/..., gdy zmieni się struktura JSON."""
    out, seen = [], set()
    for m in re.finditer(r'href="((?:https://www\.olx\.pl)?/d/oferta/[^"#?]+)', page):
        path = m.group(1)
        if path in seen:
            continue
        seen.add(path)
        url = path if path.startswith("http") else "https://www.olx.pl" + path
        slug = path.rstrip("/").split("/")[-1]
        out.append({"id": slug, "title": slug.replace("-", " ").rsplit(" ", 1)[0],
                    "price": "sprawdź w ogłoszeniu", "location": "Toruń",
                    "url": url, "photo": None, "created": None})
    return out


def get_ads():
    page = fetch_page()
    st = None
    try:
        st = extract_state(page)
    except Exception as e:
        log(f"Nie udało się sparsować JSON: {e}")
    raw = find_ads(st) if st else None
    ads = [normalize(a) for a in raw] if raw else fallback_parse(page)
    if not ads:
        raise RuntimeError("Brak ogłoszeń w odpowiedzi (zmieniona struktura strony lub blokada)")
    return ads


def too_old(ad):
    if not ad.get("created"):
        return False
    try:
        dt = datetime.fromisoformat(ad["created"].replace("Z", "+00:00"))
        return datetime.now(timezone.utc) - dt > timedelta(hours=MAX_AGE_HOURS)
    except Exception:
        return False


# ---------- główna logika ----------
def check(state):
    try:
        ads = get_ads()
    except Exception as e:
        state["fails"] += 1
        log(f"Błąd ({state['fails']}): {e}")
        if state["fails"] >= FAILS_BEFORE_ALERT and not state["alerted"]:
            tg_text(f"⚠️ Monitor OLX nie może pobrać ogłoszeń od {state['fails']} prób.\n"
                    f"Ostatni błąd: {html.escape(str(e))}\nBędę próbować dalej.")
            state["alerted"] = True
        return

    if state["alerted"]:
        tg_text("✅ Monitor OLX znów działa.")
    state["fails"], state["alerted"] = 0, False

    seen = set(state["seen"])
    new = [a for a in ads if a["id"] not in seen]

    if not state.get("initialized"):
        state["seen"] += [a["id"] for a in ads]
        state["initialized"] = True
        tg_text(f"✅ Bot działa! Zapamiętałem {len(ads)} obecnych ogłoszeń. "
                f"Od teraz dostaniesz powiadomienie o każdym nowym.")
        log(f"Inicjalizacja: {len(ads)} ogłoszeń")
        return

    to_send = [a for a in new if not too_old(a)][:MAX_PER_CHECK]
    for a in reversed(to_send):  # od najstarszego do najnowszego
        try:
            send_ad(a)
            log(f"Wysłano: {a['title']}")
            time.sleep(1)
        except Exception as e:
            log(f"Nie wysłano {a['id']}: {e}")
            new = [x for x in new if x["id"] != a["id"]]  # spróbuje ponownie przy kolejnym sprawdzeniu
    state["seen"] += [a["id"] for a in new]
    log(f"Sprawdzono: {len(ads)} ogłoszeń, nowych: {len(new)}")


def main():
    state = load_state()
    for i in range(LOOPS):
        check(state)
        save_state(state)
        if i < LOOPS - 1:
            time.sleep(INTERVAL + random.uniform(-8, 8))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # skrypt nigdy nie ma kończyć się czerwonym błędem na stałe
        log(f"Nieobsłużony błąd: {e}")
        sys.exit(0)
