import os
import re
import json
import time
import random
import unicodedata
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
TOP_N_CANDIDATOS = 6

SINONIMOS = {
    "serrano": ["serrano", "curado"],
    "curado": ["curado", "serrano"],
    "hamburguesa": ["hamburguesa", "burguer"],
    "hamburguesas": ["hamburguesa", "burguer"],
    "patatas": ["patatas", "patata"],
    "galletas": ["galletas", "galleta"],
    "empanadillas": ["empanadillas", "empanadilla"],
}

CATALOGO_MERCADONA_CACHE = None


def conectar_google_sheets():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds_json = os.environ.get("GOOGLE_CREDENTIALS_JSON")
    if creds_json:
        creds_dict = json.loads(creds_json)
        creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    else:
        creds = Credentials.from_service_account_file("credentials.json", scopes=scopes)

    client = gspread.authorize(creds)
    return client.open(SHEET_NAME)


def obtener_o_crear_pestana(sheet, nombre_pestana, filas=1500, cols=15):
    try:
        return sheet.worksheet(nombre_pestana)
    except gspread.WorksheetNotFound:
        return sheet.add_worksheet(title=nombre_pestana, rows=str(filas), cols=str(cols))


def normalizar_texto(texto):
    texto = str(texto).lower().strip()
    return "".join(
        c for c in unicodedata.normalize("NFD", texto)
        if unicodedata.category(c) != "Mn"
    )


def limpiar_numero_pack(texto):
    if not texto:
        return None
    # 1) Eliminar precios por unidad (ej: "19,25 €/kg", "1,03 €/L", "0,50 €/100g")
    limpio = re.sub(
        r"\d+[.,]\d{1,2}\s*€?\s*/\s*(kg|kilo|l|litro|ud|unidad|100\s*g|100\s*ml)",
        " ",
        str(texto).lower(),
    )
    # 2) Ahora sí, buscar el precio real de caja con símbolo €
    matches = re.findall(r"(\d+[.,]\d{1,2})\s*€", limpio)
    if matches:
        return float(matches[-1].replace(",", "."))
    m = re.search(r"(\d+[.,]\d{1,2})", limpio)
    return float(m.group(1).replace(",", ".")) if m else None


def extraer_precio_referencia_texto(texto):
    if not texto:
        return None, ""
    match = re.search(
        r"(\d+[.,]\d{1,2})\s*€?\s*/\s*(kg|kilo|l|litro|ud|unidad|100\s*g|100\s*ml)",
        str(texto).lower(),
    )
    if match:
        val = float(match.group(1).replace(",", "."))
        unidad = match.group(2)
        if "100" in unidad:
            val = round(val * 10, 2)
            unidad = "kg" if "g" in unidad else "l"
        elif unidad in ["kilo", "kg"]:
            unidad = "kg"
        elif unidad in ["litro", "l"]:
            unidad = "l"
        return val, unidad
    return None, ""


def calcular_ref_desde_titulo(titulo, precio_pack):
    """Calcula el precio real por kg o L a partir del peso/volumen escrito en el título."""
    if not titulo or not precio_pack:
        return None, ""
    t = str(titulo).lower()
    # Packs tipo "3 x 200 g" o "6x1l"
    m_pack = re.search(r"(\d+)\s*[x×]\s*(\d+[.,]?\d*)\s*(kg|kilos?|g|gr|gramos?|l|litros?|ml)\b", t)
    if m_pack:
        cant = float(m_pack.group(1)) * float(m_pack.group(2).replace(",", "."))
        uni = m_pack.group(3)
    else:
        m = re.search(r"(\d+[.,]?\d*)\s*(kg|kilos?|g|gr|gramos?|l|litros?|ml)\b", t)
        if not m:
            return None, ""
        cant = float(m.group(1).replace(",", "."))
        uni = m.group(2)

    if uni in ["g", "gr", "gramo", "gramos"]:
        kg_l, u_ref = cant / 1000.0, "kg"
    elif uni == "ml":
        kg_l, u_ref = cant / 1000.0, "l"
    elif uni in ["kg", "kilo", "kilos"]:
        kg_l, u_ref = cant, "kg"
    else:
        kg_l, u_ref = cant, "l"

    if kg_l > 0:
        return round(float(precio_pack) / kg_l, 2), u_ref
    return None, ""


def formatear_tamano_mercadona(pi):
    """Devuelve texto corto de formato/peso (ej. '200 g', '1 L') desde price_instructions."""
    unit_size = pi.get("unit_size")
    size_format = str(pi.get("size_format", "")).strip()
    if not unit_size:
        return ""
    try:
        num = float(unit_size)
        if size_format.lower() == "kg" and num < 1:
            return f"{int(round(num * 1000))} g"
        if size_format.lower() == "l" and num < 1:
            return f"{int(round(num * 1000))} ml"
        num_str = str(int(num)) if num.is_integer() else str(num).replace(".", ",")
        return f"{num_str} {size_format}".strip()
    except Exception:
        return f"{unit_size} {size_format}".strip()


# ================= MERCADONA =================

def extraer_productos_recursivo(nodo, lista):
    if isinstance(nodo, dict):
        if "id" in nodo and "display_name" in nodo and "price_instructions" in nodo:
            lista.append(nodo)
        for v in nodo.values():
            extraer_productos_recursivo(v, lista)
    elif isinstance(nodo, list):
        for item in nodo:
            extraer_productos_recursivo(item, lista)


def recolectar_ids_categorias(nodo, ids):
    if isinstance(nodo, dict):
        if "id" in nodo and "categories" in nodo:
            for sub in nodo["categories"]:
                if "id" in sub:
                    ids.add(sub["id"])
                recolectar_ids_categorias(sub, ids)
    elif isinstance(nodo, list):
        for item in nodo:
            recolectar_ids_categorias(item, ids)


def cargar_catalogo_mercadona():
    global CATALOGO_MERCADONA_CACHE
    if CATALOGO_MERCADONA_CACHE is not None:
        return CATALOGO_MERCADONA_CACHE

    print("📦 Descargando catálogo completo de Mercadona...")
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    productos = []
    try:
        res = requests.get(
            f"https://tienda.mercadona.es/api/categories/?lang=es&wh={CODIGO_POSTAL_MERCADONA}",
            headers=headers,
            timeout=15,
        )
        if res.status_code == 200:
            subcat_ids = set()
            recolectar_ids_categorias(res.json().get("results", []), subcat_ids)

            for sid in subcat_ids:
                r = requests.get(
                    f"https://tienda.mercadona.es/api/categories/{sid}/?lang=es&wh={CODIGO_POSTAL_MERCADONA}",
                    headers=headers,
                    timeout=10,
                )
                if r.status_code == 200:
                    data_cat = r.json()
                    extraer_productos_recursivo(data_cat, productos)
                    for sub2 in data_cat.get("categories", []):
                        sid2 = sub2.get("id")
                        if sid2 and sid2 not in subcat_ids:
                            r2 = requests.get(
                                f"https://tienda.mercadona.es/api/categories/{sid2}/?lang=es&wh={CODIGO_POSTAL_MERCADONA}",
                                headers=headers,
                                timeout=10,
                            )
                            if r2.status_code == 200:
                                extraer_productos_recursivo(r2.json(), productos)
    except Exception as e:
        print(f"⚠️ Error cargando catálogo Mercadona: {e}")

    unicos = {str(p["id"]): p for p in productos}
    CATALOGO_MERCADONA_CACHE = list(unicos.values())
    return CATALOGO_MERCADONA_CACHE


def parsear_producto_mercadona(data):
    pi = data.get("price_instructions", {})
    unit_price = pi.get("unit_price")
    ref_price = pi.get("reference_price")
    ref_format = str(pi.get("reference_format", "")).lower()

    p_pack = float(unit_price) if unit_price else None
    p_ref = float(ref_price) if ref_price else None

    titulo = str(data.get("display_name", "")).strip()
    formato = formatear_tamano_mercadona(pi)
    # Añade el tamaño al título si no viene ya incluido (para verlo en la App)
    if formato and not re.search(r"\b\d+[.,]?\d*\s*(kg|g|gr|l|ml|ud|uds)\b", titulo.lower()):
        titulo = f"{titulo} {formato}"

    if p_ref is None and p_pack is not None:
        p_ref, ref_format = calcular_ref_desde_titulo(titulo, p_pack)

    img = data.get("thumbnail", "")
    if not img and data.get("photos"):
        img = data["photos"][0].get("regular", "") or data["photos"][0].get("thumbnail", "")
    prod_id = str(data.get("id", ""))

    return {
        "titulo": titulo,
        "precio_pack": p_pack,
        "precio_ref": p_ref,
        "unidad_ref": ref_format,
        "imagen": img,
        "id_o_url": prod_id,
    }


def obtener_mercadona_por_id(producto_id):
    if not producto_id:
        return None
    url = f"https://tienda.mercadona.es/api/products/{str(producto_id).strip()}/?lang=es&wh={CODIGO_POSTAL_MERCADONA}"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    try:
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code == 200:
            return parsear_producto_mercadona(res.json())
    except Exception as e:
        print(f"⚠️ Error Mercadona ID ({producto_id}): {e}")
    return None


def buscar_top_mercadona(termino):
    catalogo = cargar_catalogo_mercadona()
    tokens = [t for t in normalizar_texto(termino).split() if len(t) > 2]
    if not tokens:
        return []

    puntuados = []
    for prod in catalogo:
        nombre_norm = normalizar_texto(prod.get("display_name", ""))
        aciertos = 0
        for tok in tokens:
            variantes = SINONIMOS.get(tok, [tok])
            if any(v in nombre_norm for v in variantes):
                aciertos += 1

        if aciertos > 0:
            ratio = aciertos / len(tokens)
            if ratio >= 0.5:
                score = (ratio * 100) + (aciertos * 10) - (len(nombre_norm) * 0.05)
                puntuados.append((score, prod))

    puntuados.sort(key=lambda x: x[0], reverse=True)
    return [parsear_producto_mercadona(p[1]) for p in puntuados[:TOP_N_CANDIDATOS]]


# ================= ALCAMPO & AHORRAMÁS =================

def aceptar_cookies_si_existen(page):
    try:
        btn = page.query_selector("#onetrust-accept-btn-handler, button[id*='accept']")
        if btn and btn.is_visible():
            btn.click()
            page.wait_for_timeout(800)
    except Exception:
        pass


def extraer_ficha_html(html, url_actual):
    soup = BeautifulSoup(html, "html.parser")
    titulo = ""
    precio_pack = None
    imagen = ""

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string)
            if isinstance(data, list):
                data = data[0]
            if data.get("@type") == "Product":
                titulo = data.get("name", "")
                img_raw = data.get("image", "")
                if isinstance(img_raw, list) and img_raw:
                    imagen = img_raw[0]
                elif isinstance(img_raw, str):
                    imagen = img_raw
                offers = data.get("offers", {})
                if isinstance(offers, list):
                    offers = offers[0]
                price = offers.get("price")
                if price:
                    precio_pack = float(str(price).replace(",", "."))
                break
        except Exception:
            continue

    if precio_pack is None:
        for prop in ["product:price:amount", "og:price:amount"]:
            meta = soup.find("meta", property=prop) or soup.find("meta", attrs={"name": prop})
            if meta and meta.get("content"):
                precio_pack = limpiar_numero_pack(meta["content"])
                if precio_pack:
                    break

    if not imagen:
        og_img = soup.find("meta", property="og:image")
        if og_img:
            imagen = og_img.get("content", "")

    if not imagen:
        img_el = soup.select_one("img[data-test*='image'], .product-image img, .primary-image img, main img[src*='http']")
        if img_el:
            imagen = img_el.get("src") or img_el.get("data-src") or ""

    if imagen and imagen.startswith("/"):
        if "ahorramas.com" in url_actual:
            imagen = "https://www.ahorramas.com" + imagen
        elif "alcampo.es" in url_actual:
            imagen = "https://www.compraonline.alcampo.es" + imagen

    if not titulo:
        h1 = soup.find("h1")
        if h1:
            titulo = h1.get_text(strip=True)

    texto_completo = soup.get_text(" ", strip=True)
    precio_ref, unidad_ref = extraer_precio_referencia_texto(texto_completo)
    if precio_ref is None:
        precio_ref, unidad_ref = calcular_ref_desde_titulo(titulo, precio_pack)

    return {
        "titulo": titulo,
        "precio_pack": precio_pack,
        "precio_ref": precio_ref,
        "unidad_ref": unidad_ref,
        "imagen": imagen,
        "id_o_url": url_actual,
    }


def buscar_top_alcampo(page, termino, reintento=False):
    """Extrae los Top 6 directamente de la parrilla de búsqueda de Alcampo."""
    candidatos = []
    try:
        search_url = f"https://www.compraonline.alcampo.es/search?q={quote_plus(termino)}"
        page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
        aceptar_cookies_si_existen(page)

        try:
            page.wait_for_selector("a[href*='/products/']", timeout=12000)
        except Exception:
            page.wait_for_timeout(4000)

        page.evaluate("window.scrollBy(0, 700)")
        page.wait_for_timeout(1500)

        soup = BeautifulSoup(page.content(), "html.parser")
        urls_vistas = set()

        for a in soup.select("a[href*='/products/']"):
            href = a.get("href", "")
            if not href:
                continue
            full_url = href if href.startswith("http") else f"https://www.compraonline.alcampo.es{href}"
            full_url = full_url.split("?")[0]
            if full_url in urls_vistas:
                continue

            card = a
            for _ in range(5):
                if card.parent and len(card.parent.get_text(strip=True)) < 500:
                    card = card.parent
                else:
                    break

            texto_card = card.get_text(" ", strip=True)
            precio_pack = limpiar_numero_pack(texto_card)
            if not precio_pack:
                continue

            titulo = a.get("aria-label") or a.get("title") or a.get_text(strip=True)
            if not titulo or len(titulo) < 3:
                h_el = card.select_one("h2, h3, [data-test*='title']")
                titulo = h_el.get_text(strip=True) if h_el else termino

            img_el = card.select_one("img")
            imagen = ""
            if img_el:
                imagen = img_el.get("src") or img_el.get("data-src") or ""
                if imagen.startswith("/"):
                    imagen = "https://www.compraonline.alcampo.es" + imagen

            precio_ref, unidad_ref = extraer_precio_referencia_texto(texto_card)
            if precio_ref is None:
                precio_ref, unidad_ref = calcular_ref_desde_titulo(titulo, precio_pack)

            urls_vistas.add(full_url)
            candidatos.append({
                "titulo": titulo[:120],
                "precio_pack": precio_pack,
                "precio_ref": precio_ref,
                "unidad_ref": unidad_ref,
                "imagen": imagen,
                "id_o_url": full_url,
            })
            if len(candidatos) >= TOP_N_CANDIDATOS:
                break

        print(f"   → Alcampo encontró {len(candidatos)} opciones para '{termino}'")
    except Exception as e:
        print(f"⚠️ Error búsqueda Alcampo ({termino}): {e}")

    # Si no hay resultados, reintentar una sola vez con búsqueda más corta
    if not candidatos and not reintento:
        palabras = [p for p in normalizar_texto(termino).split() if len(p) > 2]
        if len(palabras) > 2:
            termino_corto = " ".join(palabras[:2])
            print(f"   ↻ Reintentando Alcampo con '{termino_corto}'...")
            return buscar_top_alcampo(page, termino_corto, reintento=True)

    return candidatos


def buscar_top_ahorramas(page, termino):
    candidatos = []
    try:
        search_url = f"https://www.ahorramas.com/on/demandware.store/Sites-Ahorramas-Site/es/Search-Show?q={quote_plus(termino)}"
        page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
        aceptar_cookies_si_existen(page)
        page.wait_for_timeout(3000)

        enlaces = page.query_selector_all(".product-tile .pdp-link a, .product-tile a[href$='.html']")
        urls_vistas = []
        for a in enlaces:
            href = a.get_attribute("href") or ""
            full = href if href.startswith("http") else f"https://www.ahorramas.com{href}"
            full = full.split("?")[0]
            if full not in urls_vistas:
                urls_vistas.append(full)
            if len(urls_vistas) >= TOP_N_CANDIDATOS:
                break

        for u in urls_vistas:
            page.goto(u, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(1500)
            info = extraer_ficha_html(page.content(), u)
            if info["precio_pack"] is not None:
                candidatos.append(info)
    except Exception as e:
        print(f"⚠️ Error búsqueda Ahorramás ({termino}): {e}")
    return candidatos


def consultar_url_fija(page, url):
    try:
        page.goto(url.strip(), wait_until="domcontentloaded", timeout=25000)
        aceptar_cookies_si_existen(page)
        page.wait_for_timeout(2000)
        return extraer_ficha_html(page.content(), url.strip())
    except Exception as e:
        print(f"⚠️ Error URL fija ({url}): {e}")
        return None


# ================= FLUJO PRINCIPAL =================

def main():
    print("🚀 Iniciando rastreo Top 6 (conservando candidatos previos por supermercado)...")
    sheet = conectar_google_sheets()
    ws_base = sheet.worksheet("Ingredientes_Base")
    ws_dest = sheet.worksheet("Precios_Actuales")
    ws_cand = obtener_o_crear_pestana(sheet, "Candidatos", filas=1500, cols=10)

    filas = ws_base.get_all_values()
    if len(filas) < 2:
        return

    resultados_actuales = []
    nuevos_candidatos = []
    rebuscados_claves = set()
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            viewport={"width": 1366, "height": 768},
            locale="es-ES",
            timezone_id="Europe/Madrid",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        page = context.new_page()

        for idx, fila in enumerate(filas[1:], start=2):
            while len(fila) < 6:
                fila.append("")

            ing_id, nombre, unidad, merc_id, alca_url, ahor_url = fila[:6]
            if not nombre.strip():
                continue

            if not ing_id.strip():
                ing_id = f"ing_{idx-1:02d}"
                ws_base.update_cell(idx, 1, ing_id)

            print(f"🔍 Procesando: {nombre}...")

            # --- 1. MERCADONA ---
            info_merc = None
            if merc_id.strip():
                info_merc = obtener_mercadona_por_id(merc_id)
            else:
                rebuscados_claves.add((ing_id, "Mercadona"))
                top_merc = buscar_top_mercadona(nombre)
                for rank, cand in enumerate(top_merc, start=1):
                    nuevos_candidatos.append([
                        ing_id, nombre, "Mercadona", rank,
                        cand["titulo"],
                        cand["precio_pack"] if cand["precio_pack"] is not None else "",
                        cand["precio_ref"] if cand["precio_ref"] is not None else "",
                        cand["imagen"],
                        cand["id_o_url"],
                    ])
                if top_merc:
                    info_merc = top_merc[0]
                    ws_base.update_cell(idx, 4, info_merc["id_o_url"])

            # --- 2. ALCAMPO ---
            info_alca = None
            if alca_url.strip().startswith("http"):
                info_alca = consultar_url_fija(page, alca_url)
            else:
                rebuscados_claves.add((ing_id, "Alcampo"))
                top_alca = buscar_top_alcampo(page, nombre)
                for rank, cand in enumerate(top_alca, start=1):
                    nuevos_candidatos.append([
                        ing_id, nombre, "Alcampo", rank,
                        cand["titulo"],
                        cand["precio_pack"] if cand["precio_pack"] is not None else "",
                        cand["precio_ref"] if cand["precio_ref"] is not None else "",
                        cand["imagen"],
                        cand["id_o_url"],
                    ])
                if top_alca:
                    info_alca = top_alca[0]
                    ws_base.update_cell(idx, 5, info_alca["id_o_url"])

            # --- 3. AHORRAMÁS ---
            info_ahor = None
            if ahor_url.strip().startswith("http"):
                info_ahor = consultar_url_fija(page, ahor_url)
            else:
                rebuscados_claves.add((ing_id, "Ahorramás"))
                top_ahor = buscar_top_ahorramas(page, nombre)
                for rank, cand in enumerate(top_ahor, start=1):
                    nuevos_candidatos.append([
                        ing_id, nombre, "Ahorramás", rank,
                        cand["titulo"],
                        cand["precio_pack"] if cand["precio_pack"] is not None else "",
                        cand["precio_ref"] if cand["precio_ref"] is not None else "",
                        cand["imagen"],
                        cand["id_o_url"],
                    ])
                if top_ahor:
                    info_ahor = top_ahor[0]
                    ws_base.update_cell(idx, 6, info_ahor["id_o_url"])

            p_merc = info_merc["precio_pack"] if info_merc else None
            r_merc = info_merc["precio_ref"] if info_merc else None
            t_merc = info_merc["titulo"] if info_merc else "-"
            i_merc = info_merc["imagen"] if info_merc else ""

            p_alca = info_alca["precio_pack"] if info_alca else None
            r_alca = info_alca["precio_ref"] if info_alca else None
            t_alca = info_alca["titulo"] if info_alca else "-"
            i_alca = info_alca["imagen"] if info_alca else ""

            p_ahor = info_ahor["precio_pack"] if info_ahor else None
            r_ahor = info_ahor["precio_ref"] if info_ahor else None
            t_ahor = info_ahor["titulo"] if info_ahor else "-"
            i_ahor = info_ahor["imagen"] if info_ahor else ""

            refs_validas = {
                k: v for k, v in {
                    "Mercadona": r_merc,
                    "Alcampo": r_alca,
                    "Ahorramás": r_ahor,
                }.items() if isinstance(v, (int, float)) and v > 0
            }

            if refs_validas:
                mas_barato = min(refs_validas, key=refs_validas.get)
                mejor_ref = refs_validas[mas_barato]
            else:
                mas_barato = "Sin datos"
                mejor_ref = ""

            detalle = f"M: {t_merc} | AL: {t_alca} | AH: {t_ahor}"

            resultados_actuales.append([
                ing_id, nombre,
                p_merc if p_merc is not None else "", r_merc if r_merc is not None else "", i_merc,
                p_alca if p_alca is not None else "", r_alca if r_alca is not None else "", i_alca,
                p_ahor if p_ahor is not None else "", r_ahor if r_ahor is not None else "", i_ahor,
                mas_barato, mejor_ref, detalle, ahora,
            ])
            time.sleep(random.uniform(0.6, 1.1))

        browser.close()

    ws_dest.clear()
    enc_dest = [
        "id", "nombre",
        "precio_mercadona", "ref_mercadona", "img_mercadona",
        "precio_alcampo", "ref_alcampo", "img_alcampo",
        "precio_ahorramas", "ref_ahorramas", "img_ahorramas",
        "mas_barato_kg_l", "mejor_precio_kg_l",
        "producto_detectado", "ultima_actualizacion",
    ]
    ws_dest.update(values=[enc_dest] + resultados_actuales, range_name="A1")

    # Conservar candidatos antiguos de los (producto, supermercado) que no se han rebuscado
    if nuevos_candidatos:
        existentes = ws_cand.get_all_values()
        conservados = []
        if len(existentes) > 1:
            for row in existentes[1:]:
                if row and len(row) >= 3 and (row[0], row[2]) not in rebuscados_claves:
                    conservados.append(row[:9])

        ws_cand.clear()
        enc_cand = [
            "id_ingrediente", "nombre_buscado", "supermercado", "rank",
            "titulo_producto", "precio_pack", "precio_kg_l", "imagen_url", "id_o_url"
        ]
        ws_cand.update(values=[enc_cand] + conservados + nuevos_candidatos, range_name="A1")

    print("✅ ¡Todo actualizado sin perder candidatos previos!")


if __name__ == "__main__":
    main()
