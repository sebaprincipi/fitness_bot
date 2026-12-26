import asyncio
import json
import os
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, time, timedelta
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

load_dotenv()

TOKEN = os.getenv("TELEGRAM_TOKEN")
ALLOWED_ID = int(os.getenv("ALLOWED_CHAT_ID"))
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
MODO_RECORDATORIOS = os.getenv("MODO_RECORDATORIOS", "completo").lower()  # "completo" | "noche"
TZ = ZoneInfo(os.getenv("TZ", "America/Argentina/Buenos_Aires"))
DB_PATH = os.getenv("DB_PATH", "/data/nutri.db" if os.path.exists("/data") else "nutri.db")

METAS_PATH = Path(
    os.getenv("METAS_PATH")
    or ("/data/metas.json" if Path("/data/metas.json").exists() else "metas.json")
)


def cargar_metas(path: Path) -> dict:
    if not path.exists():
        raise RuntimeError(
            f"No encontré el archivo de metas en '{path}'. "
            "Creá metas.json o configurá METAS_PATH."
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    requeridas = (
        "kcal_meta",
        "kcal_tol",
        "prot_meta",
        "prot_tol",
        "grasas_meta",
        "grasas_tol",
        "carbs_meta",
        "carbs_tol",
    )
    faltantes = [k for k in requeridas if k not in data]
    if faltantes:
        raise RuntimeError(f"Faltan claves en {path}: {', '.join(faltantes)}")

    kcal_meta = int(data["kcal_meta"])
    kcal_tol = int(data["kcal_tol"])
    grasas_meta = int(data["grasas_meta"])
    grasas_tol = int(data["grasas_tol"])

    return {
        "kcal_meta": kcal_meta,
        "kcal_tol": kcal_tol,
        "kcal_min": kcal_meta - kcal_tol,
        "kcal_max": kcal_meta + kcal_tol,
        "prot_meta": int(data["prot_meta"]),
        "prot_tol": int(data["prot_tol"]),
        "grasas_meta": grasas_meta,
        "grasas_tol": grasas_tol,
        "grasas_min": grasas_meta - grasas_tol,
        "grasas_max": grasas_meta + grasas_tol,
        "carbs_meta": int(data["carbs_meta"]),
        "carbs_tol": int(data["carbs_tol"]),
        "pantalla_meta_h": float(data.get("pantalla_meta_h", 1.5)),
        "pantalla_ok_h": float(data.get("pantalla_ok_h", 2.5)),
    }


METAS = cargar_metas(METAS_PATH)

if not GEMINI_API_KEY:
    raise RuntimeError("Falta GEMINI_API_KEY en las variables de entorno.")

client = genai.Client(api_key=GEMINI_API_KEY)

MEDIA_GROUPS: dict[str, dict] = defaultdict(lambda: {"fotos": [], "textos": [], "task": None, "msg": None})
ESPERANDO_PANTALLA_CHAT_IDS: set[int] = set()

SCHEMA_PROMPT = """
Sos un mentor y amigo cercano de coaching integral: cálido, claro, firme en los hechos y sin sermones.
Extraé datos de un mensaje del usuario (puede ser un volcado "todo junto" del día, texto libre,
captura(s) de MyFitnessPal o una mezcla de foto + caption).

Reglas importantes para MyFitnessPal y volcados:
- Si hay un resumen total del día (ej. "Calorías: X / Meta" + barra de macros, o el usuario aclara "todo el día" / "cierre"), "tipo" es "total_dia".
- Si solo hay una comida puntual (ej. Desayuno, Almuerzo, Cena, Merienda), "tipo" es "comida".
- Si llegan varias imágenes juntas y una es el total diario y otras son comidas, priorizá los valores del total diario para no duplicar.
- Si los macros están en PORCENTAJES (%) y no en gramos, calculá los gramos usando las kcal:
  - Carbohidratos (C): round((kcal * %C / 100) / 4)
  - Proteínas (P): round((kcal * %P / 100) / 4)
  - Grasas (G o a veces "V" por error de traducción en MFP): round((kcal * %G / 100) / 9)
- NO inventes números exactos si es solo una foto de un plato sin valores de MFP.
- Si el usuario menciona su peso corporal en kg (ej. "peso 76.5" o "76.8 hoy"), devolvelo en "peso_kg". Si no, null.
- Si menciona que tomó creatina (o suplementos que incluyen creatina), poné "creatina": "si"; si dice que no la tomó, "no"; si no dice nada, "sin_dato".

Devolvé ÚNICAMENTE un JSON válido con este esquema:
{
  "tipo": "comida|total_dia",
  "tiene_numeros_mfp": true/false,
  "kcal": int_o_null,
  "prot_g": int_o_null,
  "carbs_g": int_o_null,
  "grasas_g": int_o_null,
  "peso_kg": float_o_null,
  "entreno": "fuerza|run|descanso|sin_dato",
  "azucar_desayuno": "sin_azucar|con_azucar|sin_dato",
  "creatina": "si|no|sin_dato",
  "resumen_corto": "string",
  "feedback": "1 o 2 oraciones amables, prácticas y realistas, sin optimismo vacío"
}
"""


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha TEXT NOT NULL,
                tipo TEXT DEFAULT 'comida',
                kcal INTEGER,
                prot INTEGER,
                carbs INTEGER,
                grasas INTEGER,
                entreno TEXT NOT NULL,
                azucar_desayuno TEXT DEFAULT 'sin_dato',
                creatina TEXT DEFAULT 'sin_dato',
                fuente TEXT NOT NULL,
                nota TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pesos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha TEXT NOT NULL,
                peso_kg REAL NOT NULL,
                nota TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pantalla (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha TEXT NOT NULL,
                horas REAL NOT NULL,
                nota TEXT
            )
        """)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(logs)").fetchall()}
        if "tipo" not in cols:
            conn.execute("ALTER TABLE logs ADD COLUMN tipo TEXT DEFAULT 'comida'")
        if "carbs" not in cols:
            conn.execute("ALTER TABLE logs ADD COLUMN carbs INTEGER")
        if "grasas" not in cols:
            conn.execute("ALTER TABLE logs ADD COLUMN grasas INTEGER")
        if "azucar_desayuno" not in cols:
            conn.execute("ALTER TABLE logs ADD COLUMN azucar_desayuno TEXT DEFAULT 'sin_dato'")
        if "creatina" not in cols:
            conn.execute("ALTER TABLE logs ADD COLUMN creatina TEXT DEFAULT 'sin_dato'")


def parsear_horas_pantalla(texto: str, esperando: bool) -> float | None:
    t = texto.lower().strip().replace(",", ".")
    # Evitar confundir con peso corporal explícito
    if "kg" in t or "peso" in t:
        return None

    m_expl = re.search(
        r"(?:pantalla|celu|celular|telefono|teléfono|screen|uso|estuve)\s*(?:de\s*)?(\d+(?:\.\d+)?)\s*(?:h|hs|horas|hora)?",
        t,
    )
    if m_expl:
        val = float(m_expl.group(1))
        return val if 0 <= val <= 24 else None

    m_hs = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:h|hs|horas|hora)\b", t)
    if m_hs and any(k in t for k in ("pantalla", "celu", "celular", "screen", "uso", "hoy")):
        val = float(m_hs.group(1))
        return val if 0 <= val <= 24 else None

    if esperando:
        m_num = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:h|hs|horas|hora)?", t)
        if m_num:
            val = float(m_num.group(1))
            return val if 0 <= val <= 24 else None

    return None


def feedback_pantalla(horas: float) -> str:
    meta = METAS["pantalla_meta_h"]
    ok = METAS["pantalla_ok_h"]
    if horas < meta:
        return (
            f"Tremendo: {horas:.1f} h de celu (debajo de {meta:.1f} h). "
            "Así se construye criterio real, no en automático."
        )
    if horas < ok:
        return (
            f"Estuvo bien: {horas:.1f} h de celu (dentro de < {ok:.1f} h). "
            "Mañana intentá bajarlo un poco más para acercarte a tu piso de 1.5 h."
        )
    return (
        f"{horas:.1f} h de celu hoy: te pasaste de {ok:.1f} h. "
        "Acordate de tu objetivo de este año de llevar una vida más real y analógica: "
        "menos scroll, más cuerpo, calle, libros o música."
    )


def analizar_con_gemini(textos: list[str], fotos_bytes: list[bytes]) -> dict:
    contents = [SCHEMA_PROMPT]
    texto_unido = " | ".join(t.strip() for t in textos if t and t.strip())
    if texto_unido:
        contents.append(f"Texto del usuario: {texto_unido}")
    for img_bytes in fotos_bytes:
        contents.append(Image.open(BytesIO(img_bytes)))

    resp = client.models.generate_content(
        model=MODEL_NAME,
        contents=contents,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    return json.loads(resp.text)


def obtener_ultimo_peso() -> tuple[float | None, str | None, float | None]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT peso_kg, fecha FROM pesos ORDER BY id DESC LIMIT 2"
        ).fetchall()
    if not rows:
        return None, None, None
    ultimo_peso, ultima_fecha = rows[0]
    delta = (ultimo_peso - rows[1][0]) if len(rows) > 1 else None
    return ultimo_peso, ultima_fecha[:10], delta


def obtener_resumen_dia(fecha_str: str) -> dict:
    with sqlite3.connect(DB_PATH) as conn:
        cant_logs = conn.execute(
            "SELECT COUNT(*) FROM logs WHERE fecha LIKE ?",
            (f"{fecha_str}%",),
        ).fetchone()[0]

        total_dia = conn.execute(
            """
            SELECT kcal, prot, carbs, grasas
            FROM logs
            WHERE fecha LIKE ? AND tipo = 'total_dia' AND kcal IS NOT NULL
            ORDER BY id DESC LIMIT 1
            """,
            (f"{fecha_str}%",),
        ).fetchone()

        if total_dia:
            sum_kcal, sum_prot, sum_carbs, sum_grasas = (v or 0 for v in total_dia)
        else:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(kcal), 0),
                    COALESCE(SUM(prot), 0),
                    COALESCE(SUM(carbs), 0),
                    COALESCE(SUM(grasas), 0)
                FROM logs
                WHERE fecha LIKE ? AND COALESCE(tipo, 'comida') != 'total_dia'
                """,
                (f"{fecha_str}%",),
            ).fetchone()
            sum_kcal, sum_prot, sum_carbs, sum_grasas = row

        entrenos = conn.execute(
            "SELECT DISTINCT entreno FROM logs WHERE fecha LIKE ? AND entreno NOT IN ('sin_dato', '')",
            (f"{fecha_str}%",),
        ).fetchall()

        azucares = conn.execute(
            "SELECT DISTINCT azucar_desayuno FROM logs WHERE fecha LIKE ? AND azucar_desayuno NOT IN ('sin_dato', '')",
            (f"{fecha_str}%",),
        ).fetchall()

        creatinas = conn.execute(
            "SELECT DISTINCT creatina FROM logs WHERE fecha LIKE ? AND creatina NOT IN ('sin_dato', '')",
            (f"{fecha_str}%",),
        ).fetchall()

        pantalla_row = conn.execute(
            "SELECT horas FROM pantalla WHERE fecha LIKE ? ORDER BY id DESC LIMIT 1",
            (f"{fecha_str}%",),
        ).fetchone()

    lista_az = [a[0] for a in azucares]
    if "con_azucar" in lista_az:
        estado_azucar = "con_azucar"
    elif "sin_azucar" in lista_az:
        estado_azucar = "sin_azucar"
    else:
        estado_azucar = "sin_dato"

    lista_cr = [c[0] for c in creatinas]
    if "si" in lista_cr:
        estado_creatina = "si"
    elif "no" in lista_cr:
        estado_creatina = "no"
    else:
        estado_creatina = "sin_dato"

    cumplio_kcal = cant_logs > 0 and (METAS["kcal_min"] <= sum_kcal <= METAS["kcal_max"])
    cumplio_prot = cant_logs > 0 and (sum_prot >= METAS["prot_meta"] - METAS["prot_tol"])
    cumplio_grasas = cant_logs > 0 and (METAS["grasas_min"] <= sum_grasas <= METAS["grasas_max"])
    cumplio_objetivo = cumplio_kcal and cumplio_prot and estado_azucar != "con_azucar"

    return {
        "fecha": fecha_str,
        "cant_logs": cant_logs,
        "uso_total_dia": bool(total_dia),
        "kcal": sum_kcal,
        "prot": sum_prot,
        "carbs": sum_carbs,
        "grasas": sum_grasas,
        "entrenos": ", ".join(e[0] for e in entrenos) if entrenos else "sin registro",
        "estado_azucar": estado_azucar,
        "estado_creatina": estado_creatina,
        "pantalla_h": pantalla_row[0] if pantalla_row else None,
        "cumplio_kcal": cumplio_kcal,
        "cumplio_prot": cumplio_prot,
        "cumplio_grasas": cumplio_grasas,
        "cumplio_objetivo": cumplio_objetivo,
    }


def generar_mensaje_cierre(hoy_data: dict, ayer_data: dict, es_finde: bool) -> str:
    pantalla_txt = f"{hoy_data['pantalla_h']:.1f}h" if hoy_data["pantalla_h"] is not None else "sin_dato"
    contexto = (
        f"HOY ({hoy_data['fecha']}): logs={hoy_data['cant_logs']}, "
        f"fuente_total={'total_dia_mfp' if hoy_data['uso_total_dia'] else 'suma_comidas'}, "
        f"kcal={hoy_data['kcal']} (meta {METAS['kcal_min']}-{METAS['kcal_max']}), "
        f"prot={hoy_data['prot']}/{METAS['prot_meta']}g, "
        f"carbs={hoy_data['carbs']}/{METAS['carbs_meta']}g, "
        f"grasas={hoy_data['grasas']}g (meta {METAS['grasas_min']}-{METAS['grasas_max']}g), "
        f"entreno={hoy_data['entrenos']}, desayuno_azucar={hoy_data['estado_azucar']}, "
        f"creatina={hoy_data['estado_creatina']}, pantalla={pantalla_txt}, "
        f"cumplio_objetivo={hoy_data['cumplio_objetivo']}\n"
        f"AYER ({ayer_data['fecha']}): logs={ayer_data['cant_logs']}, "
        f"kcal={ayer_data['kcal']} (meta {METAS['kcal_min']}-{METAS['kcal_max']}), "
        f"prot={ayer_data['prot']}/{METAS['prot_meta']}g, "
        f"desayuno_azucar={ayer_data['estado_azucar']}, cumplio_objetivo={ayer_data['cumplio_objetivo']}\n"
        f"Es viernes/fin de semana: {es_finde}"
    )

    prompt = (
        "Sos un mentor amable, cercano y realista en español rioplatense. Escribí un cierre de 3 a 4 oraciones "
        "siguiendo estas reglas:\n"
        "1. Si cumplió el objetivo o desayunó sin azúcar, felicitalo con calidez.\n"
        "2. Si no cumplió o faltaron registros, dale un mensaje motivacional y práctico (sin culpa ni retos).\n"
        "3. Conectá explícitamente con AYER: celebrá la racha si ayer cumplió, o marcá el rebote/aprendizaje si ayer no cumplió.\n"
        "4. Si es viernes o fin de semana, sumá una frase corta recordando reservar margen en macros/calorías si sale a la noche.\n"
        "5. Nunca penalices ni reproches si no registró peso.\n\n"
        f"{contexto}"
    )

    try:
        resp = client.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
        )
        return (resp.text or "").strip()
    except Exception:
        if hoy_data["cumplio_objetivo"]:
            return "Muy buen día: sostuviste el rumbo y cumpliste tus números. Mañana seguimos sobre esta base."
        return "Día imperfecto, y está bien: lo importante es no soltar el hilo y volver a tu plan mañana."


async def procesar_lote(msg, textos: list[str], fotos_bytes: list[bytes]):
    try:
        data = analizar_con_gemini(textos, fotos_bytes)
    except Exception as e:
        await msg.reply_text(
            f"No pude leerlo con la IA ahora ({e}). Si querés, pasame los números de MyFitnessPal en texto."
        )
        return

    ahora = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    tipo = data.get("tipo") if data.get("tipo") in ("comida", "total_dia") else "comida"
    entreno = data.get("entreno") or "sin_dato"
    azucar = data.get("azucar_desayuno") or "sin_dato"
    creatina = data.get("creatina") if data.get("creatina") in ("si", "no") else "sin_dato"
    kcal = data.get("kcal")
    prot = data.get("prot_g")
    carbs = data.get("carbs_g")
    grasas = data.get("grasas_g")
    peso_kg = data.get("peso_kg")
    tiene_comida = (
        any(v is not None for v in (kcal, prot, carbs, grasas))
        or entreno != "sin_dato"
        or azucar != "sin_dato"
        or creatina != "sin_dato"
    )
    fuente = (
        "mfp_img"
        if (fotos_bytes and data.get("tiene_numeros_mfp"))
        else ("foto_sin_mfp" if fotos_bytes else "texto")
    )

    with sqlite3.connect(DB_PATH) as conn:
        if tiene_comida or fotos_bytes:
            conn.execute(
                """
                INSERT INTO logs (fecha, tipo, kcal, prot, carbs, grasas, entreno, azucar_desayuno, creatina, fuente, nota)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ahora, tipo, kcal, prot, carbs, grasas, entreno, azucar, creatina, fuente, data.get("resumen_corto", "")),
            )
        if peso_kg is not None and 40 <= float(peso_kg) <= 200:
            conn.execute(
                "INSERT INTO pesos (fecha, peso_kg, nota) VALUES (?, ?, ?)",
                (ahora, float(peso_kg), data.get("resumen_corto", "")),
            )

    lineas = []
    if tiene_comida or fotos_bytes:
        n_fotos = f" · {len(fotos_bytes)} foto(s)" if fotos_bytes else ""
        lineas.append(f"Listo, anotado ({tipo} · {entreno} · {fuente}{n_fotos}):")
        if kcal is not None:
            lineas.append(f"• Kcal: {kcal}")
        if prot is not None or carbs is not None or grasas is not None:
            lineas.append(
                f"• Macros: Prot {prot if prot is not None else '-'}g | "
                f"Carbs {carbs if carbs is not None else '-'}g | "
                f"Grasas {grasas if grasas is not None else '-'}g"
            )
        if azucar == "sin_azucar":
            lineas.append("• Desayuno sin azúcar: bien ahí.")
        elif azucar == "con_azucar":
            lineas.append("• Desayuno con azúcar registrado.")
        if creatina == "si":
            lineas.append("• Creatina marcada como tomada.")
    if peso_kg is not None and 40 <= float(peso_kg) <= 200:
        lineas.append(f"• Peso anotado: {float(peso_kg):.1f} kg")
    if data.get("feedback"):
        lineas.append(f"• {data['feedback']}")

    lineas.append(f"📱 Recordatorio: tratá de usar el celu menos de {METAS['pantalla_meta_h']:.1f} h hoy.")

    await msg.reply_text("\n".join(lineas) if lineas else "Anotado.")


async def _flush_media_group(group_id: str, delay: float = 1.5):
    await asyncio.sleep(delay)
    grupo = MEDIA_GROUPS.pop(group_id, None)
    if not grupo or not grupo["msg"]:
        return
    await procesar_lote(grupo["msg"], grupo["textos"], grupo["fotos"])


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ALLOWED_ID:
        return

    msg = update.message
    texto = (msg.caption or msg.text or "").strip()
    img_bytes = None

    if msg.photo:
        photo_file = await msg.photo[-1].get_file()
        buf = BytesIO()
        await photo_file.download_to_memory(out=buf)
        img_bytes = buf.getvalue()

    if not texto and not img_bytes:
        return

    # Interceptar reporte de horas de pantalla cuando no hay foto
    if texto and not img_bytes and not msg.media_group_id:
        esperando = ALLOWED_ID in ESPERANDO_PANTALLA_CHAT_IDS
        horas = parsear_horas_pantalla(texto, esperando)
        if horas is not None:
            ahora = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    "INSERT INTO pantalla (fecha, horas, nota) VALUES (?, ?, ?)",
                    (ahora, horas, texto),
                )
            ESPERANDO_PANTALLA_CHAT_IDS.discard(ALLOWED_ID)
            await msg.reply_text(feedback_pantalla(horas))
            return

    if msg.media_group_id:
        gid = msg.media_group_id
        grupo = MEDIA_GROUPS[gid]
        grupo["msg"] = msg
        if texto:
            grupo["textos"].append(texto)
        if img_bytes:
            grupo["fotos"].append(img_bytes)
        if grupo["task"] and not grupo["task"].done():
            grupo["task"].cancel()
        grupo["task"] = asyncio.create_task(_flush_media_group(gid))
        return

    await procesar_lote(msg, [texto] if texto else [], [img_bytes] if img_bytes else [])


async def prompt_recordatorio(context: ContextTypes.DEFAULT_TYPE):
    mensaje_base = context.job.data
    ahora = datetime.now(TZ)
    if ahora.hour == 20 and ahora.weekday() in (4, 5, 6):
        mensaje_base = (
            f"{mensaje_base}\n"
            "Tip de finde: si hoy o este fin de semana salís a la noche, guardate margen en calorías y macros "
            "para disfrutar sin perder el plan de todo el día."
        )
    await context.bot.send_message(chat_id=ALLOWED_ID, text=mensaje_base)


async def resumen_diario(context: ContextTypes.DEFAULT_TYPE):
    ahora = datetime.now(TZ)
    hoy_str = ahora.strftime("%Y-%m-%d")
    ayer_str = (ahora - timedelta(days=1)).strftime("%Y-%m-%d")
    es_finde = ahora.weekday() in (4, 5, 6)

    hoy_data = obtener_resumen_dia(hoy_str)
    ayer_data = obtener_resumen_dia(ayer_str)
    ultimo_peso, fecha_peso, delta_peso = obtener_ultimo_peso()
    mensaje_ai = generar_mensaje_cierre(hoy_data, ayer_data, es_finde)

    peso_linea = ""
    if ultimo_peso is not None:
        delta_txt = f" ({delta_peso:+.1f} kg vs. anterior)" if delta_peso is not None else ""
        peso_linea = f"\n• Último peso: {ultimo_peso:.1f} kg ({fecha_peso}){delta_txt}"

    pantalla_linea = ""
    if hoy_data["pantalla_h"] is not None:
        pantalla_linea = f"\n• Pantalla registrada hoy: {hoy_data['pantalla_h']:.1f} h"

    fuente_txt = "total_dia MFP" if hoy_data["uso_total_dia"] else "suma de comidas"

    if hoy_data["estado_creatina"] == "si":
        creatina_linea = "\n💊 Creatina: tomada hoy."
    else:
        creatina_linea = "\n💊 Recordatorio: si hoy todavía no tomaste creatina, tomala ahora (si ya la tomaste, avisame)."

    ESPERANDO_PANTALLA_CHAT_IDS.add(ALLOWED_ID)

    await context.bot.send_message(
        chat_id=ALLOWED_ID,
        text=(
            f"📊 Cierre del día ({hoy_str} · {fuente_txt})\n"
            f"• Registros: {hoy_data['cant_logs']}\n"
            f"• Kcal: {hoy_data['kcal']} (meta {METAS['kcal_min']}–{METAS['kcal_max']})\n"
            f"• Prot: {hoy_data['prot']}g / {METAS['prot_meta']}g ({hoy_data['prot'] - METAS['prot_meta']:+d}g)\n"
            f"• Carbs: {hoy_data['carbs']}g / {METAS['carbs_meta']}g ({hoy_data['carbs'] - METAS['carbs_meta']:+d}g)\n"
            f"• Grasas: {hoy_data['grasas']}g (meta {METAS['grasas_min']}–{METAS['grasas_max']}g)\n"
            f"• Entreno: {hoy_data['entrenos']} | Azúcar desayuno: {hoy_data['estado_azucar']}"
            f"{peso_linea}"
            f"{pantalla_linea}\n\n"
            f"{mensaje_ai}"
            f"{creatina_linea}\n\n"
            f"📱 ¿Cuántas horas usaste el celular hoy? Respondeme con el número (ej: 1.4).\n"
            "🌙 Dejá el celu lejos esta noche para no tentarte."
        ),
    )


async def semana(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ALLOWED_ID:
        return
    desde = (datetime.now(TZ) - timedelta(days=7)).strftime("%Y-%m-%d")
    with sqlite3.connect(DB_PATH) as conn:
        count, avg_kcal, avg_prot, avg_carbs, avg_grasas = conn.execute(
            """
            SELECT COUNT(*), AVG(kcal), AVG(prot), AVG(carbs), AVG(grasas)
            FROM logs
            WHERE kcal IS NOT NULL AND COALESCE(tipo, 'comida') != 'total_dia' AND fecha >= ?
            """,
            (desde,),
        ).fetchone()
        avg_pantalla = conn.execute(
            "SELECT AVG(horas) FROM pantalla WHERE fecha >= ?",
            (desde,),
        ).fetchone()[0]

    if not count:
        await update.message.reply_text("Todavía no hay registros numéricos de comidas en los últimos 7 días.")
        return

    pantalla_txt = f"\n• Promedio pantalla: {avg_pantalla:.1f} h" if avg_pantalla is not None else ""
    await update.message.reply_text(
        f"Últimos 7 días ({count} registros con kcal):\n"
        f"• Promedio Kcal: {avg_kcal:.0f} (meta {METAS['kcal_min']}–{METAS['kcal_max']})\n"
        f"• Prot: {(avg_prot or 0):.0f}g | Carbs: {(avg_carbs or 0):.0f}g | Grasas: {(avg_grasas or 0):.0f}g"
        f"{pantalla_txt}"
    )


async def peso_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ALLOWED_ID:
        return
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT fecha, peso_kg FROM pesos ORDER BY id DESC LIMIT 10"
        ).fetchall()

    if not rows:
        await update.message.reply_text("Todavía no hay pesos registrados. Cuando quieras mandame algo como 'peso 76.5' y lo voy guardando.")
        return

    lineas = ["Últimos pesos registrados:"]
    for fecha, p in rows:
        lineas.append(f"• {fecha[:10]}: {p:.1f} kg")
    await update.message.reply_text("\n".join(lineas))


async def borrar_ultimo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ALLOWED_ID:
        return
    objetivo = (context.args[0].lower() if context.args else "log")
    with sqlite3.connect(DB_PATH) as conn:
        if objetivo == "peso":
            row = conn.execute("SELECT id, fecha, peso_kg FROM pesos ORDER BY id DESC LIMIT 1").fetchone()
            if not row:
                await update.message.reply_text("No hay pesos para borrar.")
                return
            conn.execute("DELETE FROM pesos WHERE id = ?", (row[0],))
            await update.message.reply_text(f"Borré el último peso ({row[2]:.1f} kg · {row[1][:10]}).")
        elif objetivo == "pantalla":
            row = conn.execute("SELECT id, fecha, horas FROM pantalla ORDER BY id DESC LIMIT 1").fetchone()
            if not row:
                await update.message.reply_text("No hay registros de pantalla para borrar.")
                return
            conn.execute("DELETE FROM pantalla WHERE id = ?", (row[0],))
            await update.message.reply_text(f"Borré el último registro de pantalla ({row[2]:.1f} h · {row[1][:10]}).")
        else:
            row = conn.execute("SELECT id, fecha, tipo, kcal, nota FROM logs ORDER BY id DESC LIMIT 1").fetchone()
            if not row:
                await update.message.reply_text("No hay registros en logs para borrar.")
                return
            conn.execute("DELETE FROM logs WHERE id = ?", (row[0],))
            await update.message.reply_text(f"Borré el último registro ({row[2]} · {row[3]} kcal · {row[1][:10]}).")


if __name__ == "__main__":
    init_db()
    app = ApplicationBuilder().token(TOKEN).build()

    jq = app.job_queue

    if MODO_RECORDATORIOS == "noche":
        agenda = [
            (time(20, 0, tzinfo=TZ), "Hora del volcado: pasame la captura final de MFP o todo junto (peso, entreno, azúcar y creatina)."),
        ]
    else:
        agenda = [
            (time(8, 0, tzinfo=TZ), "Buen día. Acordate de arrancar el desayuno sin azúcares agregados; si hoy te pesaste, podés pasarme el número (cero drama si no)."),
            (time(11, 0, tzinfo=TZ), "¿Cómo salió ese desayuno? Cuando puedas pasame la captura o los datos de MyFitnessPal."),
            (time(13, 0, tzinfo=TZ), "¿Qué almorzaste hoy? Si tenés a mano lo de MyFitnessPal, sumalo por acá."),
            (time(18, 0, tzinfo=TZ), "¿Cómo va la merienda? Contame también si hoy entrenaste."),
            (time(20, 0, tzinfo=TZ), "¿Qué hay de cena? Pasame la captura o todo junto así armamos el cierre."),
        ]

    for hora, mensaje in agenda:
        jq.run_daily(prompt_recordatorio, time=hora, data=mensaje)

    jq.run_daily(resumen_diario, time=time(20, 30, tzinfo=TZ))

    app.add_handler(CommandHandler("semana", semana))
    app.add_handler(CommandHandler("peso", peso_cmd))
    app.add_handler(CommandHandler("borrar_ultimo", borrar_ultimo))
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, handle_message))

    app.run_polling()