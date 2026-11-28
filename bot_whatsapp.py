# -*- coding: utf-8 -*-
"""
Tapi - Asistente virtual de Tapitel (backend Flask para Render).

Start command en Render:
    gunicorn --timeout 120 bot_whatsapp:app

Variables de entorno (Render):
    SUPABASE_URL    https://xxxx.supabase.co
    SUPABASE_KEY    eyJ...
    GEMINI_API_KEY  llave de Google AI Studio
"""
import os
import re
import sys
import time
import threading
import traceback
import unicodedata

import requests
from flask import Flask, jsonify, request
from supabase import create_client

# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------


def log(*args):
    print(*args, flush=True)


def log_exc(context):
    log(f"[ERROR] {context}")
    log(traceback.format_exc())


def env(name):
    """Lee una variable de entorno limpiando espacios, saltos de linea y comillas."""
    value = os.environ.get(name) or ""
    return value.strip().strip("\"'").strip()


TABLE = "inventario_tapitel"
API_BASE = "https://generativelanguage.googleapis.com/v1beta"
PREFERRED_MODELS = ["gemini-2.5-flash", "gemini-2.0-flash"]

INVENTORY_TTL = 45          # segundos que se reutiliza el inventario en memoria
HISTORY_TTL = 30 * 60       # segundos de memoria de conversacion por cliente
HISTORY_MAX_TURNS = 6       # pares usuario/respuesta recordados
GEMINI_BUDGET = 100         # segundos maximos para obtener respuesta de la IA

MSG_FALLBACK = (
    "Disculpa, tuve un problema técnico para consultar el inventario en este momento. "
    "Por favor intenta de nuevo en un minuto. 🙏"
)
MSG_EMPTY = "Hola 👋 No alcancé a leer tu mensaje. ¿Qué material estás buscando?"
MSG_GREETING = (
    "¡Hola! 👋 Soy *Tapi*, el asistente virtual de *Tapitel*.\n"
    "Te ayudo a consultar telas, esponjas, viniles, patas, grapas, herramientas y "
    "accesorios para tapicería.\n\n"
    "¿Qué material estás buscando hoy?"
)

app = Flask(__name__)

# ---------------------------------------------------------------------------
# Supabase / Inventario
# ---------------------------------------------------------------------------

_sb_client = None
_sb_lock = threading.Lock()


def get_supabase():
    global _sb_client
    with _sb_lock:
        if _sb_client is None:
            url = env("SUPABASE_URL").rstrip("/")
            key = env("SUPABASE_KEY")
            if not url or not key:
                raise RuntimeError("Faltan las variables SUPABASE_URL o SUPABASE_KEY")
            _sb_client = create_client(url, key)
        return _sb_client


def fetch_inventory_rows():
    """Descarga TODA la tabla (paginando de 1000 en 1000)."""
    sb = get_supabase()
    rows = []
    start = 0
    page = 1000
    while True:
        resp = sb.table(TABLE).select("*").range(start, start + page - 1).execute()
        batch = resp.data or []
        rows.extend(batch)
        if len(batch) < page:
            break
        start += page
    return rows


def _cell(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "si" if value else "no"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value).replace("|", "/").replace("\r", " ").replace("\n", " ").strip()
    return re.sub(r"\s+", " ", text)


def format_inventory(rows):
    """Texto compacto: una linea de columnas y una linea por producto."""
    if not rows:
        return ""
    skip = {"created_at", "updated_at"}
    columns = []
    for row in rows:
        for key in row.keys():
            if key not in columns and key not in skip:
                columns.append(key)
    # quitar columnas totalmente vacias
    columns = [c for c in columns if any(_cell(r.get(c)) for r in rows)]
    lines = ["COLUMNAS: " + " | ".join(columns)]
    for row in rows:
        lines.append(" | ".join(_cell(row.get(c)) for c in columns))
    return "\n".join(lines)


_inv_cache = {"ts": 0.0, "text": "", "count": 0}
_inv_lock = threading.Lock()


def get_inventory_text():
    """Devuelve (texto, cantidad). Usa cache corto y cae al cache viejo si Supabase falla."""
    now = time.time()
    with _inv_lock:
        if _inv_cache["text"] and now - _inv_cache["ts"] < INVENTORY_TTL:
            return _inv_cache["text"], _inv_cache["count"]
    try:
        rows = fetch_inventory_rows()
        text = format_inventory(rows)
        with _inv_lock:
            _inv_cache.update(ts=time.time(), text=text, count=len(rows))
        return text, len(rows)
    except Exception:
        log_exc("Supabase: fallo al consultar inventario_tapitel")
        with _inv_lock:
            if _inv_cache["text"]:
                log("[WARN] Usando inventario en cache por fallo de Supabase")
                return _inv_cache["text"], _inv_cache["count"]
        raise


# ---------------------------------------------------------------------------
# Gemini (con autodescubrimiento de modelo)
# ---------------------------------------------------------------------------

_model_cache = None
_model_lock = threading.Lock()


class ModelNotFound(Exception):
    """El modelo no existe en esta API/llave (404)."""


class ModelUnavailable(Exception):
    """El modelo esta saturado o fallando (429/5xx) tras reintentos."""


def _headers(key):
    return {"x-goog-api-key": key, "Content-Type": "application/json"}


def discover_models(key):
    """Lista modelos que soportan generateContent, preferentemente 'flash'."""
    names = []
    token = None
    for _ in range(5):
        params = {"pageSize": 200}
        if token:
            params["pageToken"] = token
        r = requests.get(f"{API_BASE}/models", headers=_headers(key), params=params, timeout=20)
        if r.status_code != 200:
            log(f"[Gemini] listar modelos -> {r.status_code}: {r.text}")
            break
        data = r.json()
        for m in data.get("models", []):
            methods = m.get("supportedGenerationMethods") or []
            name = (m.get("name") or "").replace("models/", "")
            if "generateContent" in methods and name.startswith("gemini"):
                names.append(name)
        token = data.get("nextPageToken")
        if not token:
            break

    bad_words = ("image", "tts", "audio", "live", "embedding", "robotics", "computer", "vision", "learnlm")

    def rank(name):
        low = name.lower()
        m = re.search(r"gemini-(\d+(?:\.\d+)?)", low)
        version = float(m.group(1)) if m else 0.0
        return (
            0 if "flash" in low else 1,
            1 if any(w in low for w in bad_words) else 0,
            1 if ("preview" in low or "exp" in low) else 0,
            1 if "lite" in low else 0,
            -version,
            len(name),
        )

    ordered = sorted(set(names), key=rank)
    log(f"[Gemini] modelos descubiertos (top 5): {ordered[:5]}")
    return ordered


def _try_model(model, payload, key, deadline):
    url = f"{API_BASE}/models/{model}:generateContent"
    last = ""
    for attempt in range(3):
        remaining = deadline - time.time()
        if remaining <= 5:
            raise ModelUnavailable("Se agoto el tiempo disponible")
        try:
            r = requests.post(
                url, headers=_headers(key), json=payload, timeout=min(60, remaining)
            )
        except requests.RequestException as exc:
            last = f"red: {exc}"
            log(f"[Gemini] {model} error de red (intento {attempt + 1}): {exc}")
            time.sleep(1.5)
            continue

        if r.status_code == 200:
            data = r.json()
            candidates = data.get("candidates") or []
            if candidates:
                parts = (candidates[0].get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in parts).strip()
                if text:
                    return text
            log(f"[Gemini] {model} respuesta sin texto: {str(data)[:800]}")
            raise ModelUnavailable("Respuesta vacia o bloqueada")

        log(f"[Gemini] {model} -> HTTP {r.status_code}: {r.text}")
        if r.status_code == 404:
            raise ModelNotFound(model)
        if r.status_code in (429, 500, 502, 503, 504):
            last = f"HTTP {r.status_code}"
            time.sleep(2 * (attempt + 1))
            continue
        # 400 / 401 / 403: problema de llave o de peticion, no de modelo
        raise RuntimeError(f"Gemini HTTP {r.status_code}: {r.text[:500]}")
    raise ModelUnavailable(last or "sin respuesta")


def call_gemini(system_text, contents):
    global _model_cache
    key = env("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("Falta la variable GEMINI_API_KEY")

    payload = {
        "systemInstruction": {"parts": [{"text": system_text}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 1200},
    }
    deadline = time.time() + GEMINI_BUDGET

    with _model_lock:
        cached = _model_cache
    queue = [cached] if cached else list(PREFERRED_MODELS)
    tried = set()
    discovered = False

    while True:
        if not queue:
            if discovered:
                raise RuntimeError("Ningun modelo de Gemini respondio correctamente")
            discovered = True
            log("[Gemini] activando autodescubrimiento de modelos")
            queue = [m for m in discover_models(key) if m not in tried]
            continue

        model = queue.pop(0)
        if model in tried:
            continue
        tried.add(model)
        try:
            text = _try_model(model, payload, key, deadline)
        except ModelNotFound:
            with _model_lock:
                if _model_cache == model:
                    _model_cache = None
            continue
        except ModelUnavailable as exc:
            log(f"[Gemini] {model} no disponible: {exc}")
            continue
        with _model_lock:
            if _model_cache != model:
                log(f"[Gemini] modelo en uso: {model}")
            _model_cache = model
        return text


# ---------------------------------------------------------------------------
# Personalidad de Tapi
# ---------------------------------------------------------------------------


def build_system_prompt(inventory_text, count):
    return f"""Eres *Tapi*, el asistente virtual experto y amable de *Tapitel*, tienda de telas, esponjas, viniles, patas, grapas, herramientas y accesorios para tapicería. Atiendes clientes por WhatsApp.

REGLAS ESTRICTAS:
1. Responde siempre en español, con tono cordial, claro y conciso, pensado para leerse en WhatsApp.
2. Formato WhatsApp: usa *texto* para negritas (UN solo asterisco por lado), viñetas con "•" o "-", y emojis con moderación. NUNCA uses **doble asterisco**, encabezados con # ni tablas.
3. Basa tus respuestas ÚNICAMENTE en el INVENTARIO de abajo. Jamás inventes productos, medidas, colores, precios ni existencias. Si un dato no está en el inventario, dilo con honestidad.
4. Si el producto que piden no aparece o está agotado (existencia 0 o vacía), díselo amablemente y ofrece alternativas similares que SÍ estén disponibles en el inventario.
5. Si el cliente solo saluda, saluda, preséntate como Tapi de Tapitel y pregunta qué material busca. No listes el inventario completo.
6. Si la petición es ambigua (por ejemplo "tela"), pregunta qué tipo, color o uso necesita antes de listar. Muestra como máximo 8 opciones por mensaje y ofrece mostrar más.
7. Al mencionar un producto incluye, cuando existan en los datos: nombre, medida o presentación, precio y existencia.
8. No prometas envíos, descuentos, horarios, ubicaciones, apartados ni fechas de reabasto que no estén en los datos; en esos casos indica que un asesor de Tapitel lo confirmará.
9. No menciones "base de datos", "tabla", "columnas" ni detalles técnicos al cliente.
10. Si piden una cotización, calcula con los precios y cantidades reales, muestra el desglose y el total, y verifica que la existencia alcance.

INVENTARIO ACTUAL ({count} productos). La primera línea indica el orden de las columnas; cada línea siguiente es un producto con los valores separados por " | ":
{inventory_text}
"""


def strip_markdown(text):
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text, flags=re.S)
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"^\s*\*\s+", "• ", text, flags=re.M)
    return text.strip()


# ---------------------------------------------------------------------------
# Saludos y memoria de conversacion
# ---------------------------------------------------------------------------

_GREETING_RE = re.compile(
    r"^(hola+|holi+|hello|hey|buen[oa]s?( dias?| tardes?| noches?)?|buen dia|"
    r"que tal|saludos|buenas)( tapi| tapitel| a todos)?$"
)


def normalize(text):
    text = unicodedata.normalize("NFD", text.lower())
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    text = re.sub(r"[^a-z0-9 ]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def is_pure_greeting(text):
    return bool(_GREETING_RE.match(normalize(text)))


_history = {}
_hist_lock = threading.Lock()


def get_history(numero):
    now = time.time()
    with _hist_lock:
        for k in [k for k, v in _history.items() if now - v["ts"] > HISTORY_TTL]:
            del _history[k]
        entry = _history.get(numero)
        return list(entry["turns"]) if entry else []


def save_turn(numero, user_text, bot_text):
    with _hist_lock:
        entry = _history.setdefault(numero, {"ts": time.time(), "turns": []})
        entry["turns"].append({"role": "user", "parts": [{"text": user_text}]})
        entry["turns"].append({"role": "model", "parts": [{"text": bot_text}]})
        entry["turns"] = entry["turns"][-HISTORY_MAX_TURNS * 2:]
        entry["ts"] = time.time()


# ---------------------------------------------------------------------------
# Rutas
# ---------------------------------------------------------------------------


@app.route("/", methods=["GET", "HEAD"])
def healthcheck():
    return "OK", 200


@app.route("/webhook", methods=["POST"])
def webhook():
    numero = ""
    try:
        data = request.get_json(silent=True) or {}
        numero = str(data.get("numero") or "").strip()
        mensaje = str(data.get("mensaje") or "").strip()

        if not mensaje:
            return jsonify({"respuesta": MSG_EMPTY, "error": "mensaje vacio"}), 400

        log(f"[WEBHOOK] {numero or 'sin-numero'}: {mensaje[:200]}")

        if is_pure_greeting(mensaje):
            return jsonify({"respuesta": MSG_GREETING}), 200

        inventory_text, count = get_inventory_text()
        if not inventory_text:
            return jsonify({
                "respuesta": "Por el momento no tengo productos cargados en el inventario. "
                             "Un asesor de Tapitel te atenderá enseguida. 🙏"
            }), 200

        system_text = build_system_prompt(inventory_text, count)
        contents = get_history(numero) + [{"role": "user", "parts": [{"text": mensaje}]}]
        respuesta = strip_markdown(call_gemini(system_text, contents))
        save_turn(numero, mensaje, respuesta)
        return jsonify({"respuesta": respuesta}), 200

    except Exception:
        log_exc(f"/webhook fallo (numero={numero})")
        return jsonify({"respuesta": MSG_FALLBACK}), 200


@app.errorhandler(Exception)
def on_error(exc):
    log_exc(f"Error no controlado: {exc}")
    return jsonify({"respuesta": MSG_FALLBACK}), 200


def _warmup():
    try:
        _, count = get_inventory_text()
        log(f"[BOOT] Inventario precargado: {count} productos")
    except Exception as exc:
        log(f"[BOOT] No se pudo precargar inventario: {exc}")


threading.Thread(target=_warmup, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
