#!/usr/bin/env python3
"""
Мониторинг объявлений на 999.md.

Как работает:
  1. Вы настраиваете поиск на сайте 999.md (марка, модель, цена от/до, год и т.д.)
     и копируете адрес страницы с результатами в SEARCH_URL ниже.
  2. Скрипт раз в несколько минут открывает эту страницу в невидимом браузере,
     собирает объявления и сравнивает со списком уже виденных.
  3. Если появилось новое объявление в нужном ценовом диапазоне — присылает
     сообщение в Telegram (и пишет в консоль).

Запуск:
  pip install playwright requests
  playwright install chromium
  python monitor_999.py
"""

import json
import os
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

# ======================= НАСТРОЙКИ =======================

# Адрес страницы поиска с уже выставленными фильтрами (скопируйте из браузера).
# Сейчас: Mercedes E-Class W211, дизель, серый, на учёте в РМ, до 3000 €
SEARCH_URL = os.getenv("SEARCH_URL", "").strip() or (
    "https://999.md/ru/list/transport/cars?o_1_2095=34205&o_4_151=24&o_1080_17=50"
    "&o_1278_775=18592&to_9441_2=3000&unit_9441_2=eur"
)

def _env_int(name, default):
    v = os.getenv(name, "").strip()
    return int(v) if v.isdigit() else default

# Дополнительный фильтр по цене (на случай, если фильтр сайта не сработал).
# Поставьте None, чтобы не проверять. Можно задать через переменные окружения.
MIN_PRICE = _env_int("MIN_PRICE", None)    # например 8000
MAX_PRICE = _env_int("MAX_PRICE", 3000)    # например 12000
CURRENCY = os.getenv("CURRENCY", "").strip() or "€"  # "€", "$" или "lei"

# Слова, которые обязательно должны быть в названии (без учёта регистра).
# Например ["golf"] или ["camry", "hybrid"]. Пустой список — не проверять.
# Через окружение: REQUIRED_WORDS="camry,hybrid"
REQUIRED_WORDS = [w.strip() for w in (os.getenv("REQUIRED_WORDS", "").strip() or "e-class").split(",") if w.strip()]

# Браузер: пусто — Chromium от Playwright; "chrome" — уже установленный Google Chrome.
BROWSER_CHANNEL = os.getenv("BROWSER_CHANNEL", "").strip() or None

# Как часто проверять (в минутах). Не ставьте слишком часто, чтобы не нагружать сайт.
CHECK_EVERY_MIN = 5

# Telegram: токен бота от @BotFather и ваш chat_id (узнать можно у @userinfobot).
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# Файл, где хранятся уже виденные объявления.
STATE_FILE = Path(__file__).with_name("seen_ads.json")

# =========================================================

AD_HREF_RE = re.compile(r"^(?:https?://(?:www\.)?999\.md)?/(?:ru|ro|en)/(\d{6,})(?:[/?#].*)?$")
PRICE_RE = re.compile(
    r"(?<!\d)(\d{1,3}(?:[ \u00a0\u202f.,]\d{3})*|\d+)[ \u00a0\u202f]*(€|eur|\$|usd|lei|mdl|леев|лей)",
    re.IGNORECASE,
)
CURRENCY_ALIASES = {
    "€": "€", "eur": "€",
    "$": "$", "usd": "$",
    "lei": "lei", "mdl": "lei", "леев": "lei", "лей": "lei",
}

# JS, который выполняется на странице: находит ссылки на объявления
# и для каждой берёт текст карточки (название + цена).
EXTRACT_JS = """
() => {
  const out = {};
  const re = /\\/(ru|ro|en)\\/(\\d{6,})(?:[\\/?#]|$)/;
  for (const a of document.querySelectorAll('a[href]')) {
    const href = a.getAttribute('href') || '';
    const m = href.match(re);
    if (!m) continue;
    // Платная реклама сверху и снизу списка (adType=booster, placement=HEADER/FOOTER)
    // показывает любые машины, не подходящие под фильтр, — пропускаем её.
    let placement = '';
    try { placement = new URL(a.href).searchParams.get('placement') || ''; } catch (e) {}
    if (/HEADER|FOOTER/i.test(placement)) continue;
    const id = m[2];
    // Поднимаемся вверх по DOM, пока не найдём блок карточки с ценой.
    let el = a, card = a;
    for (let i = 0; i < 8 && el; i++) {
      const t = (el.innerText || '');
      if (/(€|\\$|lei|леев|mdl)/i.test(t) && t.length < 800) { card = el; break; }
      el = el.parentElement;
    }
    const h = card.querySelector('h1,h2,h3,h4,h5,[role=heading]');
    const title = ((h && h.innerText) || a.getAttribute('title') || '').trim();
    const text = (card.innerText || '').trim();
    if (!out[id]) out[id] = { id, title, text, href: a.href };
  }
  return Object.values(out);
}
"""


def log(msg: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def load_seen() -> set:
    if STATE_FILE.exists():
        try:
            return set(json.loads(STATE_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    return set()


def save_seen(seen: set) -> None:
    STATE_FILE.write_text(json.dumps(sorted(seen)), encoding="utf-8")


def parse_price(text: str):
    """Возвращает (число, валюта) или (None, None)."""
    m = PRICE_RE.search(text or "")
    if not m:
        return None, None
    digits = re.sub(r"[^\d]", "", m.group(1))
    if not digits:
        return None, None
    return int(digits), CURRENCY_ALIASES.get(m.group(2).lower(), m.group(2))


def matches(ad: dict) -> bool:
    title = (ad.get("title") or ad.get("text") or "").lower()
    if REQUIRED_WORDS and not all(w.lower() in title for w in REQUIRED_WORDS):
        return False
    if MIN_PRICE is None and MAX_PRICE is None:
        return True
    price, cur = ad.get("price"), ad.get("currency")
    if price is None:
        return True  # «договорная» и т.п. — лучше показать, чем пропустить
    if CURRENCY and cur and cur != CURRENCY:
        return True  # другая валюта — не отбрасываем, пусть решит человек
    if MIN_PRICE is not None and price < MIN_PRICE:
        return False
    if MAX_PRICE is not None and price > MAX_PRICE:
        return False
    return True


def fetch_ads(browser) -> list:
    context = browser.new_context(
        locale="ru-RU",
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
        ),
        viewport={"width": 1366, "height": 900},
    )
    page = context.new_page()
    try:
        page.goto(SEARCH_URL, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        # Прокручиваем, чтобы подгрузились все карточки.
        for _ in range(6):
            page.mouse.wheel(0, 2500)
            page.wait_for_timeout(700)
        raw = page.evaluate(EXTRACT_JS)
    finally:
        context.close()

    ads = []
    for r in raw:
        price, cur = parse_price(r.get("text", ""))
        lines = [l.strip() for l in (r.get("text") or "").split("\n") if l.strip()]
        lines = [l for l in lines if l.lower() not in ("выгодная цена", "top", "топ")]
        title = r.get("title") or (lines[0] if lines else "")
        details = next((l for l in lines if "км" in l or "ми" in l.split()), "")
        ads.append({
            "id": r["id"],
            "title": title.strip()[:150],
            "details": details[:150],
            "price": price,
            "currency": cur,
            "url": f"https://999.md/ru/{r['id']}",
        })
    return ads


def send_telegram(text: str) -> None:
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            data={"chat_id": TELEGRAM_CHAT_ID, "text": text,
                  "disable_web_page_preview": "false"},
            timeout=20,
        )
    except Exception as e:
        log(f"Не удалось отправить в Telegram: {e}")


def format_ad(ad: dict) -> str:
    price = f"{ad['price']:,} {ad['currency']}".replace(",", " ") if ad["price"] else "цена не указана"
    details = f"\n{ad['details']}" if ad.get("details") else ""
    return f"🚗 Новое объявление на 999.md\n{ad['title']}{details}\n💰 {price}\n{ad['url']}"


def main() -> None:
    if "--test-telegram" in sys.argv:
        send_telegram("✅ Мониторинг 999.md: тестовое сообщение работает")
        log("Тестовое сообщение отправлено (если токен и chat_id указаны).")
        return

    notify_existing = "--notify-existing" in sys.argv
    once = "--once" in sys.argv
    seen = load_seen()
    # Первый запуск определяем по наличию файла, а не по пустому списку:
    # если сейчас подходящих машин нет, первая появившаяся всё равно придёт.
    first_run = not STATE_FILE.exists()

    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        log("Telegram не настроен — новые объявления будут только в консоли.")
    log(f"Слежу за: {SEARCH_URL}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, channel=BROWSER_CHANNEL)
        while True:
            try:
                ads = fetch_ads(browser)
                if not ads:
                    log("Объявлений на странице не найдено — проверьте ссылку SEARCH_URL "
                        "(или сайт не пустил запрос).")
                new = [a for a in ads if a["id"] not in seen]
                good = [a for a in new if matches(a)]

                if first_run and not notify_existing:
                    log(f"Первый запуск: запомнил {len(ads)} текущих объявлений. "
                        f"Дальше буду сообщать только о новых.")
                else:
                    for ad in good:
                        msg = format_ad(ad)
                        log(msg.replace("\n", " | "))
                        send_telegram(msg)
                    log(f"Проверено {len(ads)} объявлений, новых подходящих: {len(good)}")

                seen.update(a["id"] for a in ads)
                save_seen(seen)
                first_run = False
            except Exception as e:
                log(f"Ошибка при проверке: {e}")

            if once:
                break
            # Небольшой случайный разброс, чтобы запросы не шли строго по часам.
            time.sleep(CHECK_EVERY_MIN * 60 + random.randint(0, 60))
        browser.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Остановлено.")
