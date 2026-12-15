import os
import re
import json
import time
import random
from datetime import datetime
import requests
import gspread
from google.oauth2.service_account import Credentials
from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup

# --- CONFIGURACIÓN ---
SHEET_NAME = "Pickle_Precios_DB"
CODIGO_POSTAL_MERCADONA = "28038"  # Cambia por tu CP

def conectar_google_sheets():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]
    creds_json = os.environ.get("GOOGLE_CREDENTIALS_JSON")
    if creds_json:
        creds_dict = json.loads(creds_json)
        creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    else:
        creds = Credentials.from_service_account_file("credentials.json", scopes=scopes)
    
    client = gspread.authorize(creds)
    return client.open(SHEET_NAME)

def obtener_precio_mercadona(producto_id):
    if not producto_id:
        return None
    url = f"https://tienda.mercadona.es/api/products/{str(producto_id).strip()}/?lang=es&wh={CODIGO_POSTAL_MERCADONA}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    }
    try:
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code == 200:
            data = res.json()
            precio_str = data.get("price_instructions", {}).get("unit_price")
            return float(precio_str) if precio_str else None
    except Exception as e:
        print(f"⚠️ Error Mercadona ({producto_id}): {e}")
    return None

def limpiar_numero(texto):
    if not texto:
        return None
    match = re.search(r"(\d+[.,]\d{1,2})", str(texto))
    if match:
        return float(match.group(1).replace(",", "."))
    return None

def extraer_precio_desde_html(html):
    soup = BeautifulSoup(html, "html.parser")
    
    # 1. Buscar en bloques JSON-LD (Schema Product)
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string)
            if isinstance(data, list):
                data = data[0]
            if data.get("@type") == "Product" and "offers" in data:
                offers = data["offers"]
                if isinstance(offers, list):
                    offers = offers[0]
                price = offers.get("price")
                if price:
                    return float(str(price).replace(",", "."))
        except Exception:
            continue

    # 2. Buscar en meta tags estándar
    for prop in ["product:price:amount", "og:price:amount"]:
        meta = soup.find("meta", property=prop) or soup.find("meta", attrs={"name": prop})
        if meta and meta.get("content"):
            val = limpiar_numero(meta["content"])
            if val:
                return val

    # 3. Respaldo por atributos/clases habituales en tiendas online
    selectores = [
        "[data-test='fop-price']",          # Alcampo
        ".price .value",                    # Ahorramás (Salesforce)
        "[itemprop='price']",               # Estándar HTML5
        ".product-price",
        ".sales .value"
    ]
    for sel in selectores:
        el = soup.select_one(sel)
        if el:
            val = el.get("content") or el.get_text(strip=True)
            num = limpiar_numero(val)
            if num:
                return num
    return None

def obtener_precio_web(page, url):
    if not url or not str(url).startswith("http"):
        return None
    try:
        page.goto(url.strip(), wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(random.randint(2500, 4000))
        html = page.content()
        return extraer_precio_desde_html(html)
    except Exception as e:
        print(f"⚠️ Error web ({url}): {e}")
        return None

def main():
    print("🚀 Iniciando rastreo de precios...")
    sheet = conectar_google_sheets()
    ws_base = sheet.worksheet("Ingredientes_Base")
    ws_dest = sheet.worksheet("Precios_Actuales")

    productos = ws_base.get_all_records()
    resultados = []
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"]
        )
        context = browser.new_context(
            viewport={"width": 1366, "height": 768},
            locale="es-ES",
            timezone_id="Europe/Madrid",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
        # Ocultar huella webdriver básica
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        page = context.new_page()

        for item in productos:
            nombre = item.get("nombre", "")
            if not nombre:
                continue
            print(f"🔍 Consultando: {nombre}...")

            p_merc = obtener_precio_mercadona(item.get("mercadona_id"))
            p_alca = obtener_precio_web(page, item.get("alcampo_url"))
            p_ahor = obtener_precio_web(page, item.get("ahorramas_url"))

            precios_validos = {
                "Mercadona": p_merc,
                "Alcampo": p_alca,
                "Ahorramás": p_ahor
            }
            precios_filtrados = {k: v for k, v in precios_validos.items() if v is not None}

            if precios_filtrados:
                mas_barato = min(precios_filtrados, key=precios_filtrados.get)
                precio_min = precios_filtrados[mas_barato]
            else:
                mas_barato = "Sin datos"
                precio_min = ""

            resultados.append([
                item.get("id", ""),
                nombre,
                p_merc if p_merc is not None else "",
                p_alca if p_alca is not None else "",
                p_ahor if p_ahor is not None else "",
                mas_barato,
                precio_min,
                ahora
            ])
            time.sleep(random.uniform(1.0, 2.0))

        browser.close()

    ws_dest.clear()
    encabezados = [
        "id", "nombre", "precio_mercadona", "precio_alcampo",
        "precio_ahorramas", "mas_barato", "precio_minimo", "ultima_actualizacion"
    ]
    ws_dest.update(values=[encabezados] + resultados, range_name="A1")
    print("✅ ¡Precios actualizados en Google Sheets!")

if __name__ == "__main__":
    main()
