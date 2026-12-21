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
MAX_PROMOS_MERCADONA = 400
MAX_PROMOS_AHORRAMAS = 400
MAX_PROMOS_ALCAMPO = 300
MAX_LOGS_FILAS = 400
TARGET_ING_ID = os.environ.get("TARGET_ING_ID", "").strip()
TARGET_SUPER = os.environ.get("TARGET_SUPER", "").strip().lower()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

SINONIMOS = {
    "serrano": ["serrano", "curado"],
    "curado": ["curado", "serrano"],
    "hamburguesa": ["hamburguesa", "burguer", "burger"],
    "hamburguesas": ["hamburguesa", "burguer", "burger"],
    "burguer": ["burguer", "burger", "hamburguesa"],
    "burger": ["burger", "burguer", "hamburguesa"],
    "patatas": ["patatas", "patata"],
    "galletas": ["galletas", "galleta"],
    "empanadillas": ["empanadillas", "empanadilla"],
    "elpozo": ["elpozo", "el pozo", "pozo"],
    "pozo": ["elpozo", "el pozo", "pozo"],
}

STOPWORDS_BUSQUEDA = {"de", "del", "la", "el", "los", "las", "con", "sin", "en", "para", "y"}

BLACKLIST_PROMOS = {
    "clasificar", "categorías", "categorias", "folletos y promociones",
    "folletos", "promociones", "alimentación", "alimentacion", "congelados",
    "cuidado personal", "limpieza", "hogar", "bebidas", "perfumería",
    "perfumeria", "iniciar sesión", "iniciar sesion", "mi cuenta", "carrito",
    "cookies", "aviso legal", "contacto", "ayuda", "buscar", "filtrar",
    "ver todo", "más información", "mas informacion", "añadir a la cesta",
    "ver todos los frescos", "ver listado", "envío gratis", "envio gratis",
}

OFERTAS_HEADERS = [
    "id", "supermercado", "tipo", "titulo", "detalle",
    "fecha_fin", "enlace", "fecha_alta", "precio", "imagen_url"
]

CATALOGO_MERCADONA_CACHE = None


def enviar_telegram(mensaje):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": mensaje},
            timeout=10,
        )
    except Exception as e:
        print(f"⚠️ No se pudo enviar aviso por Telegram: {e}")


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


def obtener_o_crear_pestana(sheet, nombre_pestana, filas=1500, cols=15, headers=None):
    try:
        ws = sheet.worksheet(nombre_pestana)
        if headers and len(ws.get_all_values()) == 0:
            ws.append_row(headers)
        return ws
    except gspread.WorksheetNotFound:
        ws = sheet.add_worksheet(title=nombre_pestana, rows=str(filas), cols=str(cols))
        if headers:
            ws.append_row(headers)
        return ws


def normalizar_texto(texto):
    texto = str(texto).lower().strip()
    return "".join(
        c for c in unicodedata.normalize("NFD", texto)
        if unicodedata.category(c) != "Mn"
    )


def normalizar_compacto(texto):
    """Elimina espacios y signos para que 'elpozo' coincida siempre con 'el pozo'."""
    return re.sub(r"[^a-z0-9]", "", normalizar_texto(texto))


def debe_procesar_super(nombre_super):
    if not TARGET_SUPER:
        return True
    return normalizar_texto(nombre_super) == normalizar_texto(TARGET_SUPER)


def es_producto_al_peso_o_corte(titulo, texto=""):
    blob = f"{titulo} {texto}".lower()
    patrones = (
        r"\bal\s+corte\b",
        r"\ba\s+peso\b",
        r"\bpeso\s+variable\b",
        r"\bseg[uú]n\s+(?:peso|corte)\b",
        r"\bpieza\s+\d+\s*(?:g|kg)\s*aprox",
        r"\bgranel\b",
    )
    return any(re.search(p, blob, re.I) for p in patrones)


def extraer_tokens_busqueda(termino):
    """Devuelve (token_principal, tokens_marca_extra)."""
    crudos = [t for t in normalizar_texto(termino).split() if t and t not in STOPWORDS_BUSQUEDA]
    if not crudos:
        return "", []
    principal = crudos[0]
    marca = crudos[1:]
    # Agrupar "el" + "pozo" si venían separados tras quitar stopwords
    return principal, marca


def generar_variantes_busqueda(termino):
    """Prioriza siempre búsquedas que conserven la marca."""
    raw = str(termino or "").strip()
    t_norm = normalizar_texto(raw)
    variantes = [raw]

    # Normalizar ElPozo <-> El Pozo
    if re.search(r"el\s*pozo", t_norm):
        variantes.append(re.sub(r"(?i)el\s+pozo", "elpozo", raw))
        variantes.append(re.sub(r"(?i)elpozo", "el pozo", raw))

    palabras = raw.split()
    # Variantes con burger/burguer manteniendo marca
    if re.search(r"hamburguesas?", t_norm):
        sin_plural = re.sub(r"(?i)hamburguesas", "hamburguesa", raw)
        variantes.append(sin_plural)
        variantes.append(re.sub(r"(?i)hamburguesas?", "burger", raw))
        variantes.append(re.sub(r"(?i)hamburguesas?", "burguer", raw))
        if re.search(r"el\s*pozo", t_norm):
            variantes.append("burger el pozo")
            variantes.append("hamburguesa el pozo")
            variantes.append("burger elpozo")
    elif len(palabras) >= 1 and palabras[0].lower().endswith("s") and len(palabras[0]) > 4:
        variantes.append(" ".join([palabras[0][:-1]] + palabras[1:]))

    # Solo buscar por el genérico si NO hay marca explícita, o como último fallback
    if len(palabras) >= 2:
        variantes.append(palabras[0])

    vistas = set()
    res = []
    for v in variantes:
        k = normalizar_texto(v)
        if k and k not in vistas:
            vistas.add(k)
            res.append(v.strip())
    return res


def coincide_token_en_titulo(tok, tit_norm, tit_comp):
    variantes = SINONIMOS.get(tok, [tok])
    for v in variantes:
        if v in tit_norm or normalizar_compacto(v) in tit_comp:
            return True
    return False


def puntuar_y_ordenar_candidatos(termino, candidatos):
    """Puntúa priorizando coincidencia de MARCA + TIPO de producto."""
    principal, extras = extraer_tokens_busqueda(termino)
    if not principal or not candidatos:
        return candidatos[:TOP_N_CANDIDATOS]

    # Si hay marca multi-palabra tipo ["el", "pozo"], comprobar también junta
    marca_junta = "".join(extras) if len(extras) >= 2 else ""

    puntuados = []
    for cand in candidatos:
        tit_norm = normalizar_texto(cand.get("titulo", ""))
        tit_comp = normalizar_compacto(tit_norm)

        tiene_principal = coincide_token_en_titulo(principal, tit_norm, tit_comp)
        aciertos_marca = sum(1 for tok in extras if coincide_token_en_titulo(tok, tit_norm, tit_comp))
        if marca_junta and marca_junta in tit_comp:
            aciertos_marca = len(extras)

        if not tiene_principal and aciertos_marca == 0:
            continue

        score = 0.0
        if tiene_principal:
            score += 60
        else:
            score -= 60

        if extras:
            ratio_marca = aciertos_marca / len(extras)
            if ratio_marca == 1.0:
                score += 100  # Coincidencia total de marca
            elif aciertos_marca > 0:
                score += 40 * ratio_marca
            else:
                score -= 70  # El usuario pidió marca y este producto NO la lleva

        score -= len(tit_norm) * 0.04
        puntuados.append((score, cand))

    if not puntuados:
        return candidatos[:TOP_N_CANDIDATOS]

    puntuados.sort(key=lambda x: x[0], reverse=True)
    return [c for _, c in puntuados[:TOP_N_CANDIDATOS]]


def es_texto_basura_promo(texto):
    t_norm = normalizar_texto(texto)
    if len(t_norm) < 4 or len(t_norm) > 150:
        return True
    if t_norm in BLACKLIST_PROMOS:
        return True
    if any(b in t_norm for b in (
        "iniciar sesion", "politica de cookies", "todos los derechos",
        "atencion al cliente", "wishlist-addproduct", "envio gratis",
        "llevate el envio",
    )):
        return True
    if re.match(r"^bajada de precio a\s*\d+[.,]\d{1,2}\s*€?", t_norm):
        return True
    return False


def es_imagen_basura_promo(url, alt=""):
    u = str(url or "").lower().strip()
    a = str(alt or "").lower().strip()
    if not u or u.startswith("data:image/svg"):
        return True
    bad = (
        "wishlist", "scale", "bascula", "balanza", "peso", "weight",
        "variable", "placeholder", "no-image", "icon-", "/icons/", "badge", "svg"
    )
    return any(k in u for k in bad) or any(
        k in a for k in ("peso variable", "balanza", "báscula", "icono")
    )


def limpiar_enlace_promo(url, base_url):
    raw = str(url or "").strip()
    if not raw:
        return base_url
    full = raw if raw.startswith("http") else f"{base_url.rstrip('/')}/{raw.lstrip('/')}"
    low = full.lower()
    if any(bad in low for bad in ("wishlist", "addproduct", "ajax", "json", "cart-add")):
        return base_url
    return full


def extraer_img_lazy(el, base_url=""):
    if not el:
        return ""
    imgs = el.select("img.tile-image, .product-image img, .image-container img") + el.find_all("img")
    vistas = set()
    for img in imgs:
        url = ""
        for attr in ("data-src", "data-original", "src"):
            val = str(img.get(attr) or "").strip()
            if val and not val.startswith("data:image"):
                url = val
                break
        if not url:
            srcset = str(img.get("srcset") or "").strip()
            if srcset:
                url = srcset.split(",")[0].strip().split(" ")[0]
        if not url or url in vistas:
            continue
        vistas.add(url)
        if url.startswith("/") and base_url:
            url = f"{base_url.rstrip('/')}{url}"
        if not es_imagen_basura_promo(url, img.get("alt", "")):
            return url
    return ""


def limpiar_numero_pack(texto):
    if not texto:
        return None
    limpio = re.sub(
        r"\d+[.,]\d{1,2}\s*€?\s*/\s*(kg|kilo|l|litro|100\s*g|100\s*ml)",
        " ",
        str(texto).lower(),
    )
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
    if not titulo or not precio_pack:
        return None, ""
    t = str(titulo).lower()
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


def extraer_formato_corto(titulo):
    if not titulo:
        return ""
    t = str(titulo)
    m_pack = re.search(r"(\d+)\s*[x×]\s*(\d+[.,]?\d*)\s*(kg|kilos?|g|gr|gramos?|l|litros?|ml|ud|uds)\b", t, re.I)
    if m_pack:
        return f"{m_pack.group(1)}x{m_pack.group(2).replace('.', ',')} {m_pack.group(3)}"
    m = re.search(r"(\d+[.,]?\d*)\s*(kg|kilos?|g|gr|gramos?|l|litros?|ml|uds?|unidades?)\b", t, re.I)
    if m:
        return f"{m.group(1).replace('.', ',')} {m.group(2)}"
    return ""


def parse_titulos_previos(detalle):
    res = {"Mercadona": "-", "Alcampo": "-", "Ahorramás": "-"}
    m = re.search(r"M:\s*(.*?)\s*\|\s*AL:\s*(.*?)\s*\|\s*AH:\s*(.*)", str(detalle or ""))
    if m:
        res["Mercadona"] = m.group(1).strip() or "-"
        res["Alcampo"] = m.group(2).strip() or "-"
        res["Ahorramás"] = m.group(3).strip() or "-"
    return res


def reintentar_con_backoff(fn, intentos=2, espera_base=2.5, etiqueta=""):
    ultimo_error = None
    for intento in range(1, intentos + 1):
        try:
            res = fn()
            if res:
                return res, ""
            ultimo_error = "Sin resultados"
        except Exception as e:
            ultimo_error = str(e)
        if intento < intentos:
            pausa = espera_base * intento + random.uniform(0.4, 1.2)
            print(f"   ↻ Reintento {intento}/{intentos - 1} en {etiqueta} (esperando {pausa:.1f}s)...")
            time.sleep(pausa)
    return None, ultimo_error or "Error desconocido"


def scroll_hasta_fondo(page, selector_contador, max_pasos=22, espera_ms=1100):
    prev_count = 0
    sin_cambios = 0
    for _ in range(max_pasos):
        page.evaluate("window.scrollBy(0, 850)")
        page.wait_for_timeout(350)
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(espera_ms)
        try:
            actual = page.locator(selector_contador).count()
        except Exception:
            actual = 0
        if actual == prev_count:
            sin_cambios += 1
            if sin_cambios >= 4:
                break
        else:
            prev_count = actual
            sin_cambios = 0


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
    res = requests.get(url, headers=headers, timeout=10)
    if res.status_code == 200:
        return parsear_producto_mercadona(res.json())
    return None


def buscar_top_mercadona(termino):
    catalogo = cargar_catalogo_mercadona()
    principal, extras = extraer_tokens_busqueda(termino)
    if not principal:
        return []
    marca_junta = "".join(extras) if len(extras) >= 2 else ""

    puntuados = []
    for prod in catalogo:
        nombre_norm = normalizar_texto(prod.get("display_name", ""))
        nombre_comp = normalizar_compacto(nombre_norm)

        tiene_principal = coincide_token_en_titulo(principal, nombre_norm, nombre_comp)
        aciertos_marca = sum(1 for tok in extras if coincide_token_en_titulo(tok, nombre_norm, nombre_comp))
        if marca_junta and marca_junta in nombre_comp:
            aciertos_marca = len(extras)

        if not tiene_principal and aciertos_marca == 0:
            continue

        score = 60.0 if tiene_principal else -60.0
        if extras:
            ratio_marca = aciertos_marca / len(extras)
            if ratio_marca == 1.0:
                score += 100
            elif aciertos_marca > 0:
                score += 40 * ratio_marca
            else:
                score -= 70
        score -= len(nombre_norm) * 0.04
        if score > 0:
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


def _buscar_alcampo_query(page, query):
    candidatos = []
    search_url = f"https://www.compraonline.alcampo.es/search?q={quote_plus(query)}"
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
            titulo = h_el.get_text(strip=True) if h_el else query

        imagen = extraer_img_lazy(card, "https://www.compraonline.alcampo.es")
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
        if len(candidatos) >= TOP_N_CANDIDATOS * 3:
            break
    return candidatos


def buscar_top_alcampo(page, termino):
    variantes = generar_variantes_busqueda(termino)
    principal, extras = extraer_tokens_busqueda(termino)
    acumulados = {}

    for var in variantes:
        cands = _buscar_alcampo_query(page, var)
        for c in cands:
            acumulados[c["id_o_url"]] = c
        # Si ya hay coincidencia exacta de marca + producto, parar pronto
        if cands and extras:
            top = puntuar_y_ordenar_candidatos(termino, list(acumulados.values()))
            tit_top = normalizar_texto(top[0]["titulo"])
            if coincide_token_en_titulo(principal, tit_top, normalizar_compacto(tit_top)) and any(
                coincide_token_en_titulo(e, tit_top, normalizar_compacto(tit_top)) for e in extras
            ):
                print(f"   → Alcampo encontró {len(top)} opciones para '{termino}' (usando '{var}')")
                return top
        elif cands and not extras:
            top = puntuar_y_ordenar_candidatos(termino, list(acumulados.values()))
            print(f"   → Alcampo encontró {len(top)} opciones para '{termino}'")
            return top

    if acumulados:
        top = puntuar_y_ordenar_candidatos(termino, list(acumulados.values()))
        print(f"   → Alcampo encontró {len(top)} opciones combinadas para '{termino}'")
        return top
    print(f"   → Alcampo sin resultados para '{termino}'")
    return []


def _buscar_ahorramas_query(page, query):
    candidatos = []
    search_url = f"https://www.ahorramas.com/on/demandware.store/Sites-Ahorramas-Site/es/Search-Show?q={quote_plus(query)}"
    page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
    aceptar_cookies_si_existen(page)
    page.wait_for_timeout(2500)

    enlaces = page.query_selector_all(".product-tile .pdp-link a, .product-tile a[href$='.html']")
    urls_vistas = []
    for a in enlaces:
        href = a.get_attribute("href") or ""
        full = href if href.startswith("http") else f"https://www.ahorramas.com{href}"
        full = full.split("?")[0]
        if full not in urls_vistas:
            urls_vistas.append(full)
        if len(urls_vistas) >= TOP_N_CANDIDATOS * 2:
            break

    for u in urls_vistas:
        page.goto(u, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(1000)
        info = extraer_ficha_html(page.content(), u)
        if info["precio_pack"] is not None:
            candidatos.append(info)
    return candidatos


def buscar_top_ahorramas(page, termino):
    variantes = generar_variantes_busqueda(termino)
    principal, extras = extraer_tokens_busqueda(termino)
    acumulados = {}

    for var in variantes:
        cands = _buscar_ahorramas_query(page, var)
        for c in cands:
            acumulados[c["id_o_url"]] = c
        if cands and extras:
            top = puntuar_y_ordenar_candidatos(termino, list(acumulados.values()))
            tit_top = normalizar_texto(top[0]["titulo"])
            if coincide_token_en_titulo(principal, tit_top, normalizar_compacto(tit_top)) and any(
                coincide_token_en_titulo(e, tit_top, normalizar_compacto(tit_top)) for e in extras
            ):
                print(f"   → Ahorramás encontró {len(top)} opciones para '{termino}' (usando '{var}')")
                return top
        elif cands and not extras:
            top = puntuar_y_ordenar_candidatos(termino, list(acumulados.values()))
            print(f"   → Ahorramás encontró {len(top)} opciones para '{termino}'")
            return top

    if acumulados:
        top = puntuar_y_ordenar_candidatos(termino, list(acumulados.values()))
        print(f"   → Ahorramás encontró {len(top)} opciones combinadas para '{termino}'")
        return top
    print(f"   → Ahorramás sin resultados para '{termino}'")
    return []


def consultar_url_fija(page, url):
    page.goto(url.strip(), wait_until="domcontentloaded", timeout=25000)
    aceptar_cookies_si_existen(page)
    page.wait_for_timeout(2000)
    return extraer_ficha_html(page.content(), url.strip())


# ================= OFERTAS Y BAJADAS POR SUPERMERCADO =================

def extraer_precios_mercadona_card(card):
    p_antes = None
    p_act = None

    for sel_ant in ("s", "del", "[class*='previous']", "[class*='old-price']", "[class*='strike']"):
        el = card.select_one(sel_ant)
        if el:
            val = limpiar_numero_pack(el.get_text(" ", strip=True))
            if val:
                p_antes = val
                break

    for sel_act in (".product-price__unit-price", "[data-testid='product-price']", "[class*='unit-price']"):
        for el in card.select(sel_act):
            cls = " ".join(el.get("class") or []).lower()
            if "previous" in cls or "old" in cls or "strike" in cls:
                continue
            val = limpiar_numero_pack(el.get_text(" ", strip=True))
            if val:
                p_act = val
                break
        if p_act:
            break

    return p_antes, p_act


def extraer_periodo_y_precios(texto, titulo="", permitir_catalogo=False):
    t = re.sub(r"\s+", " ", str(texto or "")).strip()
    tit_low = str(titulo or "").lower()

    periodo = ""
    fecha_fin = ""
    rango = re.search(
        r"(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s*(?:-|–|_|a|al)\s*(\d{1,2}/\d{1,2}(?:/\d{2,4})?)",
        t,
        re.I,
    )
    if rango:
        periodo = f"{rango.group(1)} - {rango.group(2)}"
        fecha_fin = rango.group(2)
    else:
        m_hasta = re.search(r"\bhasta\s+(\d{1,2}/\d{1,2}(?:/\d{2,4})?)", t, re.I)
        if m_hasta:
            fecha_fin = m_hasta.group(1)
            periodo = f"Hasta {fecha_fin}"

    t_sin_raza = re.sub(
        r"\b\d{1,3}\s*%\s*(?:raza\s+ib[eé]ric[ao]|ib[eé]ric[ao]|duroc|cacao|algod[oó]n|natural|vacuno|cerdo|pollo)\b",
        " ",
        t,
        flags=re.I,
    )

    t_sin_ref = re.sub(
        r"\d+[.,]\d{1,2}\s*€?\s*/\s*(kg|kilo|l|litro|100\s*g|100\s*ml)",
        " ",
        t_sin_raza,
        flags=re.I,
    )
    t_sin_ref = re.sub(
        r"\d+[.,]\d{1,2}\s*€\s+por\s+(kilogramo|kilo|litro)",
        " ",
        t_sin_ref,
        flags=re.I,
    )

    precios = [float(x.replace(",", ".")) for x in re.findall(r"(\d+[.,]\d{1,2})\s*€", t_sin_ref)]
    precio_actual = precios[-1] if precios else limpiar_numero_pack(t_sin_ref)

    m_pct = re.search(r"(-\d{1,2})\s*%|\b(\d{1,2})\s*%\s*(?:dto|descuento|en\s+la\s+2)", t_sin_raza, re.I)
    pct_num = abs(int(m_pct.group(1) or m_pct.group(2))) if m_pct else None
    pct = f"-{pct_num}%" if pct_num else ""

    precio_antes = None
    m_ant = re.search(r"precio\s+anterior[:\s]*(\d+[.,]\d{1,2})\s*€?", t_sin_ref, re.I)
    if m_ant:
        cand_ant = float(m_ant.group(1).replace(",", "."))
        if precio_actual and cand_ant > precio_actual:
            precio_antes = cand_ant

    if precio_antes is None and len(precios) >= 2 and precio_actual:
        cand = precios[0]
        if cand > precio_actual and cand <= (precio_actual * 2.8):
            if pct_num:
                esperado = precio_actual / (1 - (pct_num / 100.0))
                if abs(cand - esperado) <= max(0.45, esperado * 0.10):
                    precio_antes = cand
            else:
                precio_antes = cand

    if precio_antes is None and pct_num and precio_actual and 0 < pct_num < 90:
        precio_antes = round(precio_actual / (1 - (pct_num / 100.0)), 2)

    ts_low = t_sin_raza.lower()
    es_al_corte = es_producto_al_peso_o_corte(tit_low, ts_low)

    if re.search(r"(2[ªa]\s*unidad|segunda\s+unidad)", ts_low):
        tipo = "Promo 2ª ud."
    elif "3x2" in ts_low or "3×2" in ts_low:
        tipo = "3×2"
    elif "2x1" in ts_low or "2×1" in ts_low:
        tipo = "2×1"
    elif precio_antes and precio_actual and precio_antes > precio_actual:
        tipo = "Bajada"
    elif permitir_catalogo and ("fin de semana" in ts_low or "ofertón" in ts_low or "oferton" in ts_low):
        tipo = "Fin de semana"
    elif permitir_catalogo and "producto en folleto" in ts_low:
        tipo = "Folleto"
    elif permitir_catalogo and re.search(r"(\d+\s*€?\s*dto|\bdescuento\b|\bahorra\b)", ts_low):
        tipo = "Descuento"
    else:
        tipo = "Descartar"

    return tipo, periodo, fecha_fin, precio_antes, precio_actual, pct, es_al_corte


def limpiar_nombre_mercadona(card):
    for sel in (
        "h4[data-testid='product-cell-description-name']",
        ".product-cell__description-name",
        "h4",
        "h3",
    ):
        el = card.select_one(sel)
        if el:
            txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
            if txt and len(txt) >= 3 and "precio anterior" not in txt.lower():
                return txt[:110]
    img = card.find("img")
    if img and img.get("alt"):
        alt = re.sub(r"\s+", " ", img["alt"]).strip()
        if len(alt) >= 3:
            return alt[:110]
    return ""


def extraer_nombre_tile_ahorramas(tile):
    for sel in (".pdp-link a", ".product-name", "a[data-testid*='name']", "h2", "h3", "a[title]"):
        el = tile.select_one(sel)
        if el:
            txt = re.sub(r"\s+", " ", el.get("title") or el.get_text(" ", strip=True)).strip()
            if txt and not re.match(r"^(bajada de precio|añadir a la cesta|ver todos|ver listado)", txt, re.I):
                return txt[:110]
    img = tile.find("img")
    if img and img.get("alt"):
        alt = re.sub(r"\s+", " ", img["alt"]).strip()
        if len(alt) >= 4 and not re.match(r"^(bajada|oferta|promo|envío|envio)", alt, re.I):
            return alt[:110]
    return ""


def _extraer_tarjetas_alcampo_html(html, add_item, urls_vistas):
    soup = BeautifulSoup(html, "html.parser")
    añadidos = 0
    for a in soup.select("a[href*='/products/']"):
        href = a.get("href", "")
        if not href:
            continue
        prod_url = limpiar_enlace_promo(href, "https://www.compraonline.alcampo.es").split("?")[0]
        if prod_url in urls_vistas:
            continue

        card = a
        for _ in range(7):
            if card.parent and len(card.parent.get_text(strip=True)) < 900:
                card = card.parent
            else:
                break

        txt = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
        p_pack = limpiar_numero_pack(txt)
        if not p_pack:
            continue

        titulo = a.get("aria-label") or a.get("title") or a.get_text(strip=True)
        if not titulo or len(titulo) < 4:
            h_el = card.select_one("h2, h3, [data-test*='title']")
            titulo = h_el.get_text(strip=True) if h_el else ""
        if not titulo or es_producto_al_peso_o_corte(titulo, txt):
            continue

        tipo, periodo, f_fin, p_antes, p_act, pct, es_corte = extraer_periodo_y_precios(txt, titulo, permitir_catalogo=True)
        if es_corte or tipo == "Descartar":
            continue

        img = extraer_img_lazy(card, "https://www.compraonline.alcampo.es")
        det_partes = []
        if pct:
            det_partes.append(pct)
        elif tipo != "Bajada":
            det_partes.append(tipo)
        if p_antes and p_pack and p_antes > p_pack:
            det_partes.append(f"Antes {p_antes:.2f} € → {p_pack:.2f} €")
        if periodo:
            det_partes.append(periodo)

        urls_vistas.add(prod_url)
        add_item("Alcampo", tipo, titulo, " · ".join(det_partes), f_fin, prod_url, p_pack, img)
        añadidos += 1
    return añadidos


def actualizar_ofertas_y_novedades(sheet, page):
    """Mercadona: API + DOM (Antes -> Ahora exacto) | Ahorramás: todas las páginas | Alcampo: scroll + captura en vivo."""
    ws_of = obtener_o_crear_pestana(
        sheet,
        "Ofertas_Novedades",
        filas=1200,
        cols=10,
        headers=OFERTAS_HEADERS,
    )
    hoy = datetime.now().strftime("%Y-%m-%d")
    filas_nuevas = []
    vistas = set()

    def add_item(sup, tipo, titulo, detalle="", fecha_fin="", enlace="", precio="", img=""):
        if tipo == "Descartar":
            return
        t_clean = re.sub(r"\s+", " ", str(titulo or "")).strip()
        if es_texto_basura_promo(t_clean) or es_producto_al_peso_o_corte(t_clean, detalle):
            return
        key = (sup, tipo, normalizar_texto(t_clean)[:65])
        if key in vistas:
            return
        vistas.add(key)
        img_clean = "" if es_imagen_basura_promo(img) else str(img).strip()
        filas_nuevas.append([
            f"of_{abs(hash(key)) % 1000000}",
            sup,
            tipo,
            t_clean[:120],
            detalle[:150],
            fecha_fin,
            enlace,
            hoy,
            precio,
            img_clean,
        ])

    # 1) MERCADONA: interceptar API JSON para obtener TODOS + previous_unit_price exacto
    if debe_procesar_super("Mercadona"):
        merc_api_items = {}

        def _on_merc_response(response):
            try:
                if "tienda.mercadona.es/api/" not in response.url:
                    return
                ctype = response.headers.get("content-type", "")
                if "json" not in ctype:
                    return
                data = response.json()
                encontrados = []
                extraer_productos_recursivo(data, encontrados)
                for prod in encontrados:
                    pi = prod.get("price_instructions", {})
                    if pi.get("price_decreased") or pi.get("previous_unit_price"):
                        merc_api_items[str(prod["id"])] = prod
            except Exception:
                pass

        page.on("response", _on_merc_response)
        try:
            page.goto(
                "https://tienda.mercadona.es/home/price-drops/?home_section_type=aut_carrousel",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            page.wait_for_timeout(3500)
            scroll_hasta_fondo(page, ".product-cell, [data-test*='product']", max_pasos=24, espera_ms=900)

            count_m = 0
            # Primero usar los datos exactos de la API JSON interceptada
            for prod in merc_api_items.values():
                if count_m >= MAX_PROMOS_MERCADONA:
                    break
                pi = prod.get("price_instructions", {})
                p_act = float(pi["unit_price"]) if pi.get("unit_price") else None
                p_antes = float(pi["previous_unit_price"]) if pi.get("previous_unit_price") else None
                if not p_act:
                    continue
                nombre = str(prod.get("display_name", "")).strip()
                fmt = formatear_tamano_mercadona(pi)
                if fmt and not re.search(r"\b\d+[.,]?\d*\s*(kg|g|gr|l|ml|ud|uds)\b", nombre.lower()):
                    nombre = f"{nombre} {fmt}"
                if es_producto_al_peso_o_corte(nombre):
                    continue
                partes = []
                if p_antes and p_antes > p_act:
                    pct_calc = f"-{round(((p_antes - p_act) / p_antes) * 100)}%"
                    partes.append(pct_calc)
                    partes.append(f"Antes {p_antes:.2f} € → {p_act:.2f} €")
                else:
                    partes.append("Bajada de precio")
                img = prod.get("thumbnail", "")
                if not img and prod.get("photos"):
                    img = prod["photos"][0].get("regular", "") or prod["photos"][0].get("thumbnail", "")
                enlace = f"https://tienda.mercadona.es/product/{prod['id']}/"
                add_item("Mercadona", "Bajada", nombre, " · ".join(partes), "", enlace, p_act, img)
                count_m += 1

            # Fallback DOM si la API no trajo productos
            if count_m == 0:
                soup = BeautifulSoup(page.content(), "html.parser")
                for card in soup.select(".product-cell, [data-test*='product'], article"):
                    if count_m >= MAX_PROMOS_MERCADONA:
                        break
                    txt = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
                    if not txt or "€" not in txt:
                        continue
                    nombre = limpiar_nombre_mercadona(card)
                    if not nombre or es_producto_al_peso_o_corte(nombre, txt):
                        continue
                    p_ant_dom, p_act_dom = extraer_precios_mercadona_card(card)
                    _, periodo, f_fin, p_antes_rx, p_act_rx, pct, es_corte = extraer_periodo_y_precios(txt, nombre, permitir_catalogo=False)
                    if es_corte:
                        continue
                    p_antes = p_ant_dom or p_antes_rx
                    p_act = p_act_dom or p_act_rx
                    if not p_act:
                        continue
                    partes = []
                    if p_antes and p_antes > p_act:
                        pct_calc = pct or f"-{round(((p_antes - p_act) / p_antes) * 100)}%"
                        partes.append(pct_calc)
                        partes.append(f"Antes {p_antes:.2f} € → {p_act:.2f} €")
                    else:
                        partes.append("Bajada de precio")
                    if periodo:
                        partes.append(periodo)
                    img = extraer_img_lazy(card, "https://tienda.mercadona.es")
                    a_el = card.find("a", href=True)
                    enlace = limpiar_enlace_promo(a_el["href"] if a_el else "", "https://tienda.mercadona.es")
                    add_item("Mercadona", "Bajada", nombre, " · ".join(partes), f_fin, enlace, p_act, img)
                    count_m += 1

            print(f"   → Mercadona: {count_m} bajadas capturadas (API JSON: {len(merc_api_items)}).")
        except Exception as e:
            print(f"⚠️ Error Playwright Mercadona bajadas: {e}")
        finally:
            try:
                page.remove_listener("response", _on_merc_response)
            except Exception:
                pass

    # 2) AHORRAMÁS: paginar todas las páginas de /ofertas/?pmin=0.01&start=X&sz=60
    if debe_procesar_super("Ahorramás"):
        count_ah = 0
        start = 0
        while count_ah < MAX_PROMOS_AHORRAMAS and start <= 1800:
            url_ah = f"https://www.ahorramas.com/ofertas/?pmin=0.01&start={start}&sz=60"
            try:
                page.goto(url_ah, wait_until="domcontentloaded", timeout=30000)
                aceptar_cookies_si_existen(page)
                page.wait_for_timeout(2400)
                scroll_hasta_fondo(page, ".product-tile", max_pasos=6, espera_ms=650)
                soup = BeautifulSoup(page.content(), "html.parser")
                tiles = soup.select(".product-tile")
                if not tiles:
                    break
                for tile in tiles:
                    txt = re.sub(r"\s+", " ", tile.get_text(" ", strip=True))
                    if "bajada de precio" not in txt.lower():
                        continue
                    nombre_prod = extraer_nombre_tile_ahorramas(tile)
                    if not nombre_prod or es_producto_al_peso_o_corte(nombre_prod, txt):
                        continue
                    tipo, periodo, f_fin, p_antes, p_act, pct, es_corte = extraer_periodo_y_precios(txt, nombre_prod, permitir_catalogo=False)
                    if es_corte or not (p_antes and p_act and p_antes > p_act):
                        continue
                    pct_calc = pct or f"-{round(((p_antes - p_act) / p_antes) * 100)}%"
                    det_partes = [pct_calc, f"Antes {p_antes:.2f} € → {p_act:.2f} €"]
                    if periodo:
                        det_partes.append(periodo)
                    img = extraer_img_lazy(tile, "https://www.ahorramas.com")
                    a_el = tile.find("a", href=True)
                    url_full = limpiar_enlace_promo(a_el["href"] if a_el else "", "https://www.ahorramas.com")
                    add_item("Ahorramás", "Bajada", nombre_prod, " · ".join(det_partes), f_fin, url_full, p_act, img)
                    count_ah += 1
                    if count_ah >= MAX_PROMOS_AHORRAMAS:
                        break
                if len(tiles) < 20:
                    break
                start += 60
            except Exception as e:
                print(f"⚠️ Error leyendo Ofertas Ahorramás ({url_ah}): {e}")
                break
        print(f"   → Ahorramás: {count_ah} bajadas capturadas.")

    # 3) ALCAMPO: scroll progresivo + captura en CADA paso para vencer la virtualización del DOM
    if debe_procesar_super("Alcampo"):
        try:
            page.goto(
                "https://www.compraonline.alcampo.es/promotions?source=header+dropdown",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            aceptar_cookies_si_existen(page)
            try:
                page.wait_for_selector("a[href*='/products/']", timeout=12000)
            except Exception:
                page.wait_for_timeout(4000)

            urls_vistas = set()
            count_al = 0
            sin_nuevos = 0
            for _ in range(30):
                nuevos = _extraer_tarjetas_alcampo_html(page.content(), add_item, urls_vistas)
                count_al += nuevos
                if count_al >= MAX_PROMOS_ALCAMPO:
                    break

                try:
                    btn_more = page.query_selector("button:has-text('Ver más'), button:has-text('Cargar más')")
                    if btn_more and btn_more.is_visible():
                        btn_more.click()
                        page.wait_for_timeout(1200)
                except Exception:
                    pass

                altura_antes = page.evaluate("window.scrollY")
                page.evaluate("window.scrollBy(0, 750)")
                page.wait_for_timeout(900)
                altura_despues = page.evaluate("window.scrollY")

                if nuevos == 0 and altura_despues == altura_antes:
                    sin_nuevos += 1
                    if sin_nuevos >= 4:
                        break
                else:
                    sin_nuevos = 0

            print(f"   → Alcampo: {count_al} promos/folletos capturados.")
        except Exception as e:
            print(f"⚠️ Error leyendo Ofertas Alcampo: {e}")

    conservadas = []
    if TARGET_SUPER:
        existentes = ws_of.get_all_values()
        if len(existentes) > 1:
            for r in existentes[1:]:
                if len(r) >= 2 and not debe_procesar_super(r[1]):
                    conservadas.append(r[:10])

    total_ofertas = conservadas + filas_nuevas
    ws_of.clear()
    ws_of.update(values=[OFERTAS_HEADERS] + total_ofertas, range_name="A1")
    print(f"🏷️ Guardadas {len(total_ofertas)} bajadas/promos verificadas (nuevas en esta pasada: {len(filas_nuevas)}).")
    return len(filas_nuevas)


# ================= FLUJO PRINCIPAL =================

def main():
    modo = f"INDIVIDUAL ({TARGET_ING_ID})" if TARGET_ING_ID else (f"SUPER ({TARGET_SUPER.upper()})" if TARGET_SUPER else "COMPLETO")
    print(f"🚀 Iniciando rastreo [{modo}] con histórico, logs y bajadas por súper...")
    sheet = conectar_google_sheets()
    ws_base = sheet.worksheet("Ingredientes_Base")
    ws_dest = sheet.worksheet("Precios_Actuales")
    ws_cand = obtener_o_crear_pestana(sheet, "Candidatos", filas=1500, cols=10)
    ws_hist = obtener_o_crear_pestana(
        sheet,
        "Historial_Precios",
        filas=5000,
        cols=10,
        headers=["fecha", "id_ingrediente", "supermercado", "precio_pack", "precio_kg_l", "formato"],
    )
    ws_logs = obtener_o_crear_pestana(
        sheet,
        "Logs_Scraper",
        filas=1000,
        cols=6,
        headers=["fecha", "modo", "ingrediente", "supermercado", "estado", "detalle"],
    )

    filas = ws_base.get_all_values()
    if len(filas) < 2:
        return

    dest_prev_rows = ws_dest.get_all_values()
    dest_prev_map = {}
    if len(dest_prev_rows) > 1:
        for r in dest_prev_rows[1:]:
            if r and r[0].strip():
                dest_prev_map[r[0].strip()] = r

    resultados_actuales = []
    nuevos_candidatos = []
    nuevas_filas_hist = []
    nuevas_filas_logs = []
    rebuscados_claves = set()
    ok_count = 0
    vacio_count = 0
    ofertas_nuevas = 0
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

            prev = dest_prev_map.get(ing_id.strip(), [])
            while len(prev) < 15:
                prev.append("")

            if TARGET_ING_ID and ing_id.strip() != TARGET_ING_ID:
                if ing_id.strip() in dest_prev_map:
                    resultados_actuales.append(prev[:15])
                continue

            print(f"🔍 Procesando: {nombre}...")
            tit_prev = parse_titulos_previos(prev[13])

            def pack_prev(col_i):
                try:
                    return float(str(prev[col_i]).replace(",", ".")) if prev[col_i] != "" else None
                except Exception:
                    return None

            # --- 1. MERCADONA ---
            if debe_procesar_super("Mercadona"):
                if merc_id.strip():
                    info_merc, err_merc = reintentar_con_backoff(
                        lambda: obtener_mercadona_por_id(merc_id),
                        intentos=2,
                        etiqueta=f"Mercadona ID ({nombre})",
                    )
                else:
                    rebuscados_claves.add((ing_id, "Mercadona"))
                    top_merc, err_merc = reintentar_con_backoff(
                        lambda: buscar_top_mercadona(nombre),
                        intentos=2,
                        etiqueta=f"Mercadona búsqueda ({nombre})",
                    )
                    top_merc = top_merc or []
                    for rank, cand in enumerate(top_merc, start=1):
                        nuevos_candidatos.append([
                            ing_id, nombre, "Mercadona", rank,
                            cand["titulo"],
                            cand["precio_pack"] if cand["precio_pack"] is not None else "",
                            cand["precio_ref"] if cand["precio_ref"] is not None else "",
                            cand["imagen"],
                            cand["id_o_url"],
                        ])
                    info_merc = top_merc[0] if top_merc else None
                    if info_merc:
                        ws_base.update_cell(idx, 4, info_merc["id_o_url"])

                es_ok = bool(info_merc and info_merc.get("precio_pack"))
                ok_count += 1 if es_ok else 0
                vacio_count += 0 if es_ok else 1
                nuevas_filas_logs.append([
                    ahora, modo, nombre, "Mercadona",
                    "OK" if es_ok else "VACÍO",
                    err_merc if not info_merc else info_merc.get("titulo", "")[:80],
                ])
                p_merc = info_merc["precio_pack"] if info_merc else None
                r_merc = info_merc["precio_ref"] if info_merc else None
                t_merc = info_merc["titulo"] if info_merc else "-"
                i_merc = info_merc["imagen"] if info_merc else ""
            else:
                p_merc, r_merc, i_merc, t_merc = pack_prev(2), pack_prev(3), prev[4], tit_prev["Mercadona"]

            # --- 2. ALCAMPO ---
            if debe_procesar_super("Alcampo"):
                if alca_url.strip().startswith("http"):
                    info_alca, err_alca = reintentar_con_backoff(
                        lambda: consultar_url_fija(page, alca_url),
                        intentos=2,
                        etiqueta=f"Alcampo URL ({nombre})",
                    )
                else:
                    rebuscados_claves.add((ing_id, "Alcampo"))
                    top_alca, err_alca = reintentar_con_backoff(
                        lambda: buscar_top_alcampo(page, nombre),
                        intentos=2,
                        etiqueta=f"Alcampo búsqueda ({nombre})",
                    )
                    top_alca = top_alca or []
                    for rank, cand in enumerate(top_alca, start=1):
                        nuevos_candidatos.append([
                            ing_id, nombre, "Alcampo", rank,
                            cand["titulo"],
                            cand["precio_pack"] if cand["precio_pack"] is not None else "",
                            cand["precio_ref"] if cand["precio_ref"] is not None else "",
                            cand["imagen"],
                            cand["id_o_url"],
                        ])
                    info_alca = top_alca[0] if top_alca else None
                    if info_alca:
                        ws_base.update_cell(idx, 5, info_alca["id_o_url"])

                es_ok = bool(info_alca and info_alca.get("precio_pack"))
                ok_count += 1 if es_ok else 0
                vacio_count += 0 if es_ok else 1
                nuevas_filas_logs.append([
                    ahora, modo, nombre, "Alcampo",
                    "OK" if es_ok else "VACÍO",
                    err_alca if not info_alca else info_alca.get("titulo", "")[:80],
                ])
                p_alca = info_alca["precio_pack"] if info_alca else None
                r_alca = info_alca["precio_ref"] if info_alca else None
                t_alca = info_alca["titulo"] if info_alca else "-"
                i_alca = info_alca["imagen"] if info_alca else ""
            else:
                p_alca, r_alca, i_alca, t_alca = pack_prev(5), pack_prev(6), prev[7], tit_prev["Alcampo"]

            # --- 3. AHORRAMÁS ---
            if debe_procesar_super("Ahorramás"):
                if ahor_url.strip().startswith("http"):
                    info_ahor, err_ahor = reintentar_con_backoff(
                        lambda: consultar_url_fija(page, ahor_url),
                        intentos=2,
                        etiqueta=f"Ahorramás URL ({nombre})",
                    )
                else:
                    rebuscados_claves.add((ing_id, "Ahorramás"))
                    top_ahor, err_ahor = reintentar_con_backoff(
                        lambda: buscar_top_ahorramas(page, nombre),
                        intentos=2,
                        etiqueta=f"Ahorramás búsqueda ({nombre})",
                    )
                    top_ahor = top_ahor or []
                    for rank, cand in enumerate(top_ahor, start=1):
                        nuevos_candidatos.append([
                            ing_id, nombre, "Ahorramás", rank,
                            cand["titulo"],
                            cand["precio_pack"] if cand["precio_pack"] is not None else "",
                            cand["precio_ref"] if cand["precio_ref"] is not None else "",
                            cand["imagen"],
                            cand["id_o_url"],
                        ])
                    info_ahor = top_ahor[0] if top_ahor else None
                    if info_ahor:
                        ws_base.update_cell(idx, 6, info_ahor["id_o_url"])

                es_ok = bool(info_ahor and info_ahor.get("precio_pack"))
                ok_count += 1 if es_ok else 0
                vacio_count += 0 if es_ok else 1
                nuevas_filas_logs.append([
                    ahora, modo, nombre, "Ahorramás",
                    "OK" if es_ok else "VACÍO",
                    err_ahor if not info_ahor else info_ahor.get("titulo", "")[:80],
                ])
                p_ahor = info_ahor["precio_pack"] if info_ahor else None
                r_ahor = info_ahor["precio_ref"] if info_ahor else None
                t_ahor = info_ahor["titulo"] if info_ahor else "-"
                i_ahor = info_ahor["imagen"] if info_ahor else ""
            else:
                p_ahor, r_ahor, i_ahor, t_ahor = pack_prev(8), pack_prev(9), prev[10], tit_prev["Ahorramás"]

            for sup_name, p_val, r_val, t_val in [
                ("Mercadona", p_merc, r_merc, t_merc),
                ("Alcampo", p_alca, r_alca, t_alca),
                ("Ahorramás", p_ahor, r_ahor, t_ahor),
            ]:
                if debe_procesar_super(sup_name) and isinstance(p_val, (int, float)) and p_val > 0:
                    nuevas_filas_hist.append([
                        ahora, ing_id, sup_name,
                        p_val,
                        r_val if isinstance(r_val, (int, float)) and r_val > 0 else "",
                        extraer_formato_corto(t_val),
                    ])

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

        if not TARGET_ING_ID:
            ofertas_nuevas = actualizar_ofertas_y_novedades(sheet, page)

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

    if nuevos_candidatos:
        existentes = ws_cand.get_all_values()
        conservados = []
        vistos_cand = set()
        if len(existentes) > 1:
            for row in existentes[1:]:
                if row and len(row) >= 3 and (row[0], row[2]) not in rebuscados_claves:
                    u_clean = str(row[8] if len(row) > 8 else "").split("?")[0]
                    k = (row[0], row[2], u_clean)
                    if k not in vistos_cand:
                        vistos_cand.add(k)
                        conservados.append(row[:9])

        nuevos_unicos = []
        for row in nuevos_candidatos:
            u_clean = str(row[8]).split("?")[0]
            k = (row[0], row[2], u_clean)
            if k not in vistos_cand:
                vistos_cand.add(k)
                nuevos_unicos.append(row)

        ws_cand.clear()
        enc_cand = [
            "id_ingrediente", "nombre_buscado", "supermercado", "rank",
            "titulo_producto", "precio_pack", "precio_kg_l", "imagen_url", "id_o_url"
        ]
        ws_cand.update(values=[enc_cand] + conservados + nuevos_unicos, range_name="A1")

    if nuevas_filas_hist:
        ws_hist.append_rows(nuevas_filas_hist, value_input_option="USER_ENTERED")

    if nuevas_filas_logs:
        logs_actuales = ws_logs.get_all_values()
        enc_logs = logs_actuales[0] if logs_actuales else ["fecha", "modo", "ingrediente", "supermercado", "estado", "detalle"]
        cuerpo = (logs_actuales[1:] if len(logs_actuales) > 1 else []) + nuevas_filas_logs
        if len(cuerpo) > MAX_LOGS_FILAS:
            cuerpo = cuerpo[-MAX_LOGS_FILAS:]
        ws_logs.clear()
        ws_logs.update(values=[enc_logs] + cuerpo, range_name="A1")

    resumen = (
        f"🛒 Despensa & Menú [{modo}]\n"
        f"✅ OK: {ok_count}\n"
        f"⚠️ Vacíos: {vacio_count}\n"
        f"🏷️ Bajadas/promos: {ofertas_nuevas}\n"
        f"🕒 {ahora}"
    )
    print(resumen)
    enviar_telegram(resumen)


if __name__ == "__main__":
    main()
