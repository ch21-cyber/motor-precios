import os
import re
import json
import time
import random
from urllib.parse import quote_plus
from datetime import datetime
import requests
import gspread
from google.oauth2.service_account import Credentials
from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup

# --- CONFIGURACIÓN ---
SHEET_NAME = "Pickle_Precios_DB"
CODIGO_POSTAL_MERCADONA = "28038"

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

def limpiar_numero(texto):
    if not texto:
        return None
    match = re.search(r"(\d+[.,]\d{1,2})", str(texto))
    if match:
        return float(match.group(1).replace(",", "."))
    return None

def obtener_mercadona_por_id(producto_id):
    if not producto_id:
        return None, None
    url = f"https://tienda.mercadona.es/api/products/{str(producto_id).strip()}/?lang=es&wh={CODIGO_POSTAL_MERCADONA}"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    try:
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code == 200:
            data = res.json()
            precio = data.get("price_instructions", {}).get("unit_price")
            titulo = data.get("display_name", "")
            return (float(precio) if precio else None), titulo
    except Exception as e:
        print(f"⚠️ Error Mercadona ID ({producto_id}): {e}")
    return None, None

import unicodedata

CATALOGO_MERCADONA_CACHE = None

def normalizar_texto(texto):
    texto = str(texto).lower().strip()
    return "".join(
        c for c in unicodedata.normalize("NFD", texto)
        if unicodedata.category(c) != "Mn"
    )

def extraer_productos_recursivo(nodo, lista):
    if isinstance(nodo, dict):
        if "id" in nodo and "display_name" in nodo and "price_instructions" in nodo:
            lista.append(nodo)
        for v in nodo.values():
            extraer_productos_recursivo(v, lista)
    elif isinstance(nodo, list):
        for item in nodo:
            extraer_productos_recursivo(item, lista)

def cargar_catalogo_mercadona():
    global CATALOGO_MERCADONA_CACHE
    if CATALOGO_MERCADONA_CACHE is not None:
        return CATALOGO_MERCADONA_CACHE

    print("📦 Descargando catálogo JSON de Mercadona...")
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    productos = []
    try:
        res = requests.get(
            f"https://tienda.mercadona.es/api/categories/?lang=es&wh={CODIGO_POSTAL_MERCADONA}",
            headers=headers,
            timeout=15
        )
        if res.status_code == 200:
            subcat_ids = []
            for cat in res.json().get("results", []):
                for sub in cat.get("categories", []):
                    if "id" in sub:
                        subcat_ids.append(sub["id"])

            for sid in subcat_ids:
                r = requests.get(
                    f"https://tienda.mercadona.es/api/categories/{sid}/?lang=es&wh={CODIGO_POSTAL_MERCADONA}",
                    headers=headers,
                    timeout=10
                )
                if r.status_code == 200:
                    extraer_productos_recursivo(r.json(), productos)
    except Exception as e:
        print(f"⚠️ Error cargando catálogo Mercadona: {e}")

    CATALOGO_MERCADONA_CACHE = productos
    return productos

def buscar_mercadona_api(termino):
    """Busca en el catálogo JSON de Mercadona por coincidencia de palabras."""
    catalogo = cargar_catalogo_mercadona()
    palabras = [p for p in normalizar_texto(termino).split() if len(p) > 2]
    if not palabras:
        return None, None, None

    mejor_prod = None
    mejor_score = 0

    for prod in catalogo:
        nombre_norm = normalizar_texto(prod.get("display_name", ""))
        coincidencias = sum(1 for p in palabras if p in nombre_norm)
        if coincidencias == len(palabras):
            # Prioriza coincidencias exactas y nombres más cortos/directos
            score = coincidencias * 10 - len(nombre_norm) * 0.01
            if score > mejor_score:
                mejor_score = score
                mejor_prod = prod

    if mejor_prod:
        prod_id = str(mejor_prod.get("id"))
        precio_str = mejor_prod.get("price_instructions", {}).get("unit_price")
        precio = float(precio_str) if precio_str else None
        titulo = mejor_prod.get("display_name", "")
        return precio, prod_id, titulo

    return None, None, None

def extraer_precio_ficha_html(html):
    soup = BeautifulSoup(html, "html.parser")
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
                    return float(str(price).replace(",", ".")), data.get("name", "")
        except Exception:
            continue

    for prop in ["product:price:amount", "og:price:amount"]:
        meta = soup.find("meta", property=prop) or soup.find("meta", attrs={"name": prop})
        if meta and meta.get("content"):
            val = limpiar_numero(meta["content"])
            if val:
                return val, ""

    for sel in ["[data-test='fop-price']", ".price .value", "[itemprop='price']", ".sales .value"]:
        el = soup.select_one(sel)
        if el:
            num = limpiar_numero(el.get("content") or el.get_text(strip=True))
            if num:
                return num, ""
    return None, ""

def consultar_o_buscar_alcampo(page, url_actual, termino):
    try:
        if url_actual and str(url_actual).startswith("http"):
            page.goto(url_actual.strip(), wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2500)
            precio, titulo = extraer_precio_ficha_html(page.content())
            return precio, url_actual.strip(), titulo

        # Búsqueda por nombre en Alcampo
        search_url = f"https://www.compraonline.alcampo.es/search?q={quote_plus(termino)}"
        page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(3500)

        primer_link = page.query_selector("a[href*='/products/']")
        if primer_link:
            href = primer_link.get_attribute("href")
            full_url = href if href.startswith("http") else f"https://www.compraonline.alcampo.es{href}"
            page.goto(full_url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2500)
            precio, titulo = extraer_precio_ficha_html(page.content())
            return precio, full_url, titulo
    except Exception as e:
        print(f"⚠️ Error Alcampo ({termino}): {e}")
    return None, url_actual, ""

def consultar_o_buscar_ahorramas(page, url_actual, termino):
    try:
        if url_actual and str(url_actual).startswith("http"):
            page.goto(url_actual.strip(), wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2500)
            precio, titulo = extraer_precio_ficha_html(page.content())
            return precio, url_actual.strip(), titulo

        # Búsqueda por nombre en Ahorramás (Salesforce Commerce Cloud)
        search_url = f"https://www.ahorramas.com/on/demandware.store/Sites-Ahorramas-Site/es/Search-Show?q={quote_plus(termino)}"
        page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(3500)

        primer_link = page.query_selector(".product-tile .pdp-link a, .product-tile a[href$='.html']")
        if primer_link:
            href = primer_link.get_attribute("href")
            full_url = href if href.startswith("http") else f"https://www.ahorramas.com{href}"
            page.goto(full_url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2500)
            precio, titulo = extraer_precio_ficha_html(page.content())
            return precio, full_url, titulo
    except Exception as e:
        print(f"⚠️ Error Ahorramás ({termino}): {e}")
    return None, url_actual, ""

def main():
    print("🚀 Iniciando rastreo y búsqueda automática...")
    sheet = conectar_google_sheets()
    ws_base = sheet.worksheet("Ingredientes_Base")
    ws_dest = sheet.worksheet("Precios_Actuales")

    filas = ws_base.get_all_values()
    if len(filas) < 2:
        print("No hay productos en Ingredientes_Base.")
        return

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
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        page = context.new_page()

        for idx, fila in enumerate(filas[1:], start=2):
            # Asegurar longitud mínima de 6 columnas
            while len(fila) < 6:
                fila.append("")

            ing_id, nombre, unidad, merc_id, alca_url, ahor_url = fila[:6]
            if not nombre.strip():
                continue

            if not ing_id.strip():
                ing_id = f"ing_{idx-1:02d}"
                ws_base.update_cell(idx, 1, ing_id)

            print(f"🔍 Procesando: {nombre}...")

           
            # 1. Mercadona
            if merc_id.strip():
                p_merc, t_merc = obtener_mercadona_por_id(merc_id)
            else:
                p_merc, nuevo_id, t_merc = buscar_mercadona_api(nombre)
                if nuevo_id:
                    ws_base.update_cell(idx, 4, nuevo_id)

            # 2. Alcampo
            p_alca, nueva_alca, t_alca = consultar_o_buscar_alcampo(page, alca_url, nombre)
            if nueva_alca and nueva_alca != alca_url:
                ws_base.update_cell(idx, 5, nueva_alca)

            # 3. Ahorramás
            p_ahor, nueva_ahor, t_ahor = consultar_o_buscar_ahorramas(page, ahor_url, nombre)
            
            if nueva_ahor and nueva_ahor != ahor_url:
                ws_base.update_cell(idx, 6, nueva_ahor)

            precios = {"Mercadona": p_merc, "Alcampo": p_alca, "Ahorramás": p_ahor}
            validos = {k: v for k, v in precios.items() if v is not None}

            if validos:
                mas_barato = min(validos, key=validos.get)
                precio_min = validos[mas_barato]
            else:
                mas_barato = "Sin datos"
                precio_min = ""

            detalle_productos = f"M: {t_merc or '-'} | AL: {t_alca or '-'} | AH: {t_ahor or '-'}"

            resultados.append([
                ing_id,
                nombre,
                p_merc if p_merc is not None else "",
                p_alca if p_alca is not None else "",
                p_ahor if p_ahor is not None else "",
                mas_barato,
                precio_min,
                detalle_productos,
                ahora
            ])
            time.sleep(random.uniform(1.0, 2.0))

        browser.close()

    ws_dest.clear()
    encabezados = [
        "id", "nombre", "precio_mercadona", "precio_alcampo",
        "precio_ahorramas", "mas_barato", "precio_minimo",
        "producto_detectado", "ultima_actualizacion"
    ]
    ws_dest.update(values=[encabezados] + resultados, range_name="A1")
    print("✅ ¡Precios y enlaces actualizados!")

if __name__ == "__main__":
    main()
