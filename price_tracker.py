#!/usr/bin/env python3
"""
Rastreador de precios + stock (Ashley Furniture) con alertas al celular.

Uso:
  python price_tracker.py --debug   # muestra qué lee de cada página (no guarda ni avisa)
  python price_tracker.py --test    # manda una notificación de prueba
  python price_tracker.py           # revisa todo UNA vez (ideal para cron / Programador de tareas)
  python price_tracker.py --loop    # revisa cada CHECK_EVERY_HOURS horas sin parar

Requisitos:  pip install requests
Opcional (si Ashley bloquea las peticiones normales; el flujo de GitHub ya lo instala):
  pip install playwright && playwright install chromium
"""
import argparse
import json
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

# =====================================================================
#  AQUÍ AGREGAS MÁS MUEBLES: copia un bloque {...} y cambia nombre/url.
#  "target" es opcional: precio objetivo (ej. 750). Déjalo en None si
#  solo quieres que avise en el precio más bajo.
# =====================================================================
PRODUCTS = [
    {
        "name": 'Neo (Ashley Luxe) redonda 54"',
        "url": "https://www.ashleyfurniture.com/p/neo_dining_table/D954-50.html",
        "target": None,
    },
    {
        "name": "Kristiland redonda",
        "url": "https://www.ashleyfurniture.com/p/kristiland_dining_table/D797D4.html",
        "target": None,
    },
]

# ---------------------------- Ajustes --------------------------------
CHECK_EVERY_HOURS = 6      # cada cuánto revisar en modo --loop
MIN_OBSERVATIONS = 8       # lecturas mínimas antes de declarar "precio más bajo"
USE_BROWSER = os.getenv("USE_BROWSER", "0") == "1"  # 1 = usar siempre Chromium (si no, solo cuando requests es bloqueado)
STATE_FILE = Path(__file__).with_name("price_history.json")

# Notificaciones (configúralas como variables de entorno):
#   NTFY_TOPIC  -> nombre secreto de tu canal en https://ntfy.sh (app gratis para el celular)
#   TG_TOKEN / TG_CHAT -> bot de Telegram (opcional)
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")
TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_CHAT = os.getenv("TG_CHAT", "")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}


# ------------------------- Descarga de página ------------------------
def fetch_browser(url):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-blink-features=AutomationControlled"])
        ctx = browser.new_context(user_agent=HEADERS["User-Agent"], locale="en-US",
                                  viewport={"width": 1366, "height": 900})
        page = ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(4000)
        html = page.content()
        browser.close()
        return html


def fetch(url):
    if USE_BROWSER:
        return fetch_browser(url)
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        return r.text
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else None
        if code in (403, 406, 429, 503):
            print(f"  (requests bloqueado con {code}; probando con navegador)")
            return fetch_browser(url)
        raise


# ----------------------------- Lectura -------------------------------
def _walk(x):
    if isinstance(x, dict):
        yield x
        for v in x.values():
            yield from _walk(v)
    elif isinstance(x, list):
        for v in x:
            yield from _walk(v)


def _num(s):
    try:
        return float(str(s).replace("$", "").replace(",", "").strip())
    except ValueError:
        return None


def _plain(html):
    html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def parse(html):
    """Devuelve (precio, en_stock, fuente). Cualquiera puede ser None si no se pudo leer."""
    price, stock, src = None, None, []

    # 1) Datos estructurados JSON-LD (lo más confiable)
    for block in re.findall(r"<script[^>]*ld\+json[^>]*>(.*?)</script>", html, re.S | re.I):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        for node in _walk(data):
            offers = node.get("offers") if isinstance(node, dict) else None
            if isinstance(offers, dict):
                offers = [offers]
            for o in offers or []:
                if not isinstance(o, dict):
                    continue
                p = _num(o.get("price") or o.get("lowPrice"))
                if p and price is None:
                    price = p
                    src.append("json-ld precio")
                a = str(o.get("availability", "")).lower()
                if a and stock is None:
                    stock = "instock" in a or "limitedavailability" in a
                    src.append("json-ld stock")

    text = _plain(html)

    # 2) Precio por texto de la página
    if price is None:
        m = re.search(r"Sale Price\s*\$\s?([\d,]+(?:\.\d{1,2})?)", text)
        if m:
            price = _num(m.group(1))
            src.append("texto 'Sale Price'")
        else:
            h1 = re.search(r"<h1", html, re.I)
            if h1:
                tail = _plain(html[h1.start():])[:1500]
                m = re.search(r"\$\s?([\d,]+(?:\.\d{1,2})?)", tail)
                if m:
                    price = _num(m.group(1))
                    src.append("primer $ después del título")

    # 3) Stock por texto de la página
    if stock is None:
        low = text.lower()
        if any(k in low for k in ("no longer available", "just sold out", "sold out")):
            stock = False
            src.append("texto: agotado")
        elif "add to cart" in low:
            stock = True
            src.append("texto: add to cart")

    return price, stock, src


def diagnose(html):
    """Muestra qué recibimos realmente de la página (para ver si es un bloqueo)."""
    t = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    print(f"    [diag] tamaño HTML: {len(html)} | título: {(t.group(1).strip()[:100] if t else 'sin título')}")
    print(f"    [diag] ¿json-ld?: {'ld+json' in html} | ¿<h1>?: {'<h1' in html.lower()} | ¿'$'?: {'$' in _plain(html)}")
    print(f"    [diag] inicio del texto: {_plain(html)[:300]}")


# --------------------------- Notificaciones --------------------------
def notify(title, msg, url=""):
    sent = False
    try:
        if NTFY_TOPIC:
            headers = {"Title": title, "Tags": "moneybag"}
            if url:
                headers["Click"] = url
            requests.post(f"https://ntfy.sh/{NTFY_TOPIC}", data=msg.encode("utf-8"),
                          headers=headers, timeout=20)
            sent = True
        if TG_TOKEN and TG_CHAT:
            requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          data={"chat_id": TG_CHAT, "text": f"{title}\n{msg}\n{url}"}, timeout=20)
            sent = True
    except requests.RequestException as e:
        print(f"! No pude enviar la notificación: {e}")
    if not sent:
        print(f"[ALERTA] {title}\n{msg}\n{url}")


# ------------------------------ Estado -------------------------------
def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ------------------------------ Lógica -------------------------------
def reasons_to_alert(item, price, in_stock):
    """Motivos para avisar. Solo avisa si hay stock."""
    if not in_stock or price is None:
        return []
    last = item.get("last_alert_price")
    if last is not None and price > last:
        item["last_alert_price"] = last = None  # el precio subió: re-armar la alerta
    if last is not None and price >= last:
        return []  # ya avisé de este precio (o uno menor)

    reasons = []
    target = item.get("target")
    if target and price <= target:
        reasons.append(f"está en o bajo tu precio objetivo (${target:,.2f})")

    before = [h["price"] for h in item["history"] if h.get("price")]
    # "Más bajo": suficientes lecturas, ya hubo precios más altos y hoy es <= al mínimo visto
    if len(before) >= MIN_OBSERVATIONS and max(before) > price and price <= min(before):
        reasons.append(f"es el precio más bajo que he visto (antes llegó a ${max(before):,.2f})")
    return reasons


def run_once(debug=False):
    state = {} if debug else load_state()
    for p in PRODUCTS:
        url = p["url"].split("?")[0]
        name = p["name"]
        item = state.setdefault(url, {"history": []})
        item["name"], item["target"] = name, p.get("target")

        html = ""
        try:
            html = fetch(url)
            price, in_stock, src = parse(html)
        except Exception as e:  # noqa: BLE001
            print(f"! {name}: error al descargar ({e})")
            continue

        stock_txt = {True: "EN STOCK", False: "AGOTADO", None: "stock desconocido"}[in_stock]
        print(f"- {name}: {('$%.2f' % price) if price else 'precio no leído'} | {stock_txt} | {', '.join(src)}")
        if price is None or in_stock is None:
            diagnose(html)
        if debug:
            continue

        if price is None:
            item["fails"] = item.get("fails", 0) + 1
            if item["fails"] == 3:
                notify("Rastreador: no puedo leer el precio",
                       f"{name}: 3 intentos seguidos sin leer el precio. Revisa el script (--debug).", url)
            continue
        item["fails"] = 0

        reasons = reasons_to_alert(item, price, in_stock)
        if reasons:
            notify("Alerta de precio", f"{name}: ${price:,.2f} y hay stock. " + " y ".join(reasons).capitalize() + ".", url)
            item["last_alert_price"] = price

        item["history"].append({"t": datetime.now(timezone.utc).isoformat(timespec="minutes"),
                                "price": price, "in_stock": in_stock})
        item["history"] = item["history"][-2000:]
        time.sleep(random.uniform(3, 8))  # no saturar el sitio

    if not debug:
        save_state(state)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--test", action="store_true")
    args = ap.parse_args()

    if args.test:
        notify("Prueba del rastreador", "Si ves esto, las notificaciones funcionan.")
        return
    if args.loop:
        while True:
            run_once()
            time.sleep(CHECK_EVERY_HOURS * 3600 + random.uniform(-600, 600))
    else:
        run_once(debug=args.debug)


if __name__ == "__main__":
    main()
