import json
import os
import sqlite3
from datetime import datetime, time, timedelta
from io import BytesIO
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

# Metas diarias actualizadas
KCAL_MIN = int(os.getenv("KCAL_MIN", "1800"))
KCAL_MAX = int(os.getenv("KCAL_MAX", "1850"))
KCAL_META = int(os.getenv("KCAL_META", "1825"))
PROT_META = int(os.getenv("PROT_META", "160"))
GRASAS_MIN = int(os.getenv("GRASAS_MIN", "55"))
GRASAS_MAX = int(os.getenv("GRASAS_MAX", "65"))
GRASAS_META = int(os.getenv("GRASAS_META", "60"))
CARBS_META = int(os.getenv("CARBS_META", "155"))

TZ = ZoneInfo(os.getenv("TZ", "America/Argentina/Buenos_Aires"))
DB_PATH = os.getenv("DB_PATH", "/data/nutri.db" if os.path.exists("/data") else "nutri.db")

if not GEMINI_API_KEY:
    raise RuntimeError("Falta GEMINI_API_KEY en las variables de entorno.")

client = genai.Client(api_key=GEMINI_API_KEY)

SCHEMA_PROMPT = """
Sos un mentor y amigo cercano de nutrición: cálido, claro, firme en los hechos y sin sermones.
Extraé datos de un mensaje del usuario (texto copiado de MyFitnessPal, captura de MFP o relato libre).
Si hay datos de MyFitnessPal (texto o captura), leé exactamente calorías, proteínas, carbohidratos y grasas.
NO inventes números exactos si es solo una foto sin valores de MFP.
Si el usuario menciona su peso corporal en kg (ej. "peso 76.5" o "77 kg"), devolvelo en "peso_kg". Si no lo menciona, devolvé null.

Devolvé ÚNICAMENTE un JSON válido con este esquema:
{
  "tiene_numeros_mfp": true/false,
  "kcal": int_o_null,
  "prot_g": int_o_null,
  "carbs_g": int_o_null,
  "grasas_g": int_o_null,
  "peso_kg": float_o_null,
  "entreno": "fuerza|run|descanso|sin_dato",
  "azucar_desayuno": "sin_azucar|con_azucar|sin_dato",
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
                kcal INTEGER,
                prot INTEGER,
                carbs INTEGER,
                grasas INTEGER,
                entreno TEXT NOT NULL,
                azucar_desayuno TEXT DEFAULT 'sin_dato',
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
        # Migración automática si la tabla logs ya existía sin columnas nuevas
        cols = {row[1] for row in conn.execute("PRAGMA table_info(logs)").fetchall()}
        if "carbs" not in cols:
            conn.execute("ALTER TABLE logs ADD COLUMN carbs INTEGER")
        if "grasas" not in cols:
            conn.execute("ALTER TABLE logs ADD COLUMN grasas INTEGER")
        if "azucar_desayuno" not in cols:
            conn.execute("ALTER TABLE logs ADD COLUMN azucar_desayuno TEXT DEFAULT 'sin_dato'")


def analizar_con_gemini(texto: str | None, img_bytes: bytes | None) -> dict:
    contents = [SCHEMA_PROMPT]
    if texto:
        contents.append(f"Texto del usuario: {texto}")
    if img_bytes:
        image = Image.open(BytesIO(img_bytes))
        contents.append(image)

    resp = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=contents,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    return json.loads(resp.text)


def obtener_ultimo_peso() -> tuple[float | None, str | None, float | None]:
    """Devuelve (ultimo_peso, fecha_ultimo, delta_vs_anterior)."""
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
        row = conn.execute(
            """
            SELECT
                COUNT(*),
                COALESCE(SUM(kcal), 0),
                COALESCE(SUM(prot), 0),
                COALESCE(SUM(carbs), 0),
                COALESCE(SUM(grasas), 0)
            FROM logs
            WHERE fecha LIKE ?
            """,
            (f"{fecha_str}%",),
        ).fetchone()

        entrenos = conn.execute(
            "SELECT DISTINCT entreno FROM logs WHERE fecha LIKE ? AND entreno NOT IN ('sin_dato', '')",
            (f"{fecha_str}%",),
        ).fetchall()

        azucares = conn.execute(
            "SELECT DISTINCT azucar_desayuno FROM logs WHERE fecha LIKE ? AND azucar_desayuno NOT IN ('sin_dato', '')",
            (f"{fecha_str}%",),
        ).fetchall()

    cant_logs, sum_kcal, sum_prot, sum_carbs, sum_grasas = row
    lista_az = [a[0] for a in azucares]

    if "con_azucar" in lista_az:
        estado_azucar = "con_azucar"
    elif "sin_azucar" in lista_az:
        estado_azucar = "sin_azucar"
    else:
        estado_azucar = "sin_dato"

    # Evaluación usando tus bandas objetivo (el peso NO penaliza)
    cumplio_kcal = cant_logs > 0 and (KCAL_MIN <= sum_kcal <= KCAL_MAX)
    cumplio_prot = cant_logs > 0 and (sum_prot >= PROT_META - 10)
    cumplio_grasas = cant_logs > 0 and (GRASAS_MIN <= sum_grasas <= GRASAS_MAX)
    cumplio_objetivo = cumplio_kcal and cumplio_prot and estado_azucar != "con_azucar"

    return {
        "fecha": fecha_str,
        "cant_logs": cant_logs,
        "kcal": sum_kcal,
        "prot": sum_prot,
        "carbs": sum_carbs,
        "grasas": sum_grasas,
        "entrenos": ", ".join(e[0] for e in entrenos) if entrenos else "sin registro",
        "estado_azucar": estado_azucar,
        "cumplio_kcal": cumplio_kcal,
        "cumplio_prot": cumplio_prot,
        "cumplio_grasas": cumplio_grasas,
        "cumplio_objetivo": cumplio_objetivo,
    }


def generar_mensaje_cierre(hoy_data: dict, ayer_data: dict, es_finde: bool) -> str:
    contexto = (
        f"HOY ({hoy_data['fecha']}): logs={hoy_data['cant_logs']}, "
        f"kcal={hoy_data['kcal']} (meta {KCAL_MIN}-{KCAL_MAX}), "
        f"prot={hoy_data['prot']}/{PROT_META}g, "
        f"carbs={hoy_data['carbs']}/{CARBS_META}g, "
        f"grasas={hoy_data['grasas']}g (meta {GRASAS_MIN}-{GRASAS_MAX}g), "
        f"entreno={hoy_data['entrenos']}, desayuno_azucar={hoy_data['estado_azucar']}, "
        f"cumplio_objetivo={hoy_data['cumplio_objetivo']}\n"
        f"AYER ({ayer_data['fecha']}): logs={ayer_data['cant_logs']}, "
        f"kcal={ayer_data['kcal']} (meta {KCAL_MIN}-{KCAL_MAX}), "
        f"prot={ayer_data['prot']}/{PROT_META}g, "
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
            model="gemini-3.5-flash-lite",
            contents=prompt,
        )
        return (resp.text or "").strip()
    except Exception:
        if hoy_data["cumplio_objetivo"]:
            return "Muy buen día: sostuviste el rumbo y cumpliste tus números. Mañana seguimos sobre esta base."
        return "Día imperfecto, y está bien: lo importante es no soltar el hilo y volver a tu plan mañana."


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ALLOWED_ID:
        return

    msg = update.message
    texto = (msg.caption or msg.text or "").strip() or None
    img_bytes = None

    if msg.photo:
        photo_file = await msg.photo[-1].get_file()
        buf = BytesIO()
        await photo_file.download_to_memory(out=buf)
        img_bytes = buf.getvalue()

    if not texto and not img_bytes:
        return

    try:
        data = analizar_con_gemini(texto, img_bytes)
    except Exception as e:
        await msg.reply_text(
            f"No pude leerlo con la IA ahora ({e}). Si querés, pasame los números de MyFitnessPal en texto."
        )
        return

    ahora = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    entreno = data.get("entreno") or "sin_dato"
    azucar = data.get("azucar_desayuno") or "sin_dato"
    kcal = data.get("kcal")
    prot = data.get("prot_g")
    carbs = data.get("carbs_g")
    grasas = data.get("grasas_g")
    peso_kg = data.get("peso_kg")
    tiene_comida = any(v is not None for v in (kcal, prot, carbs, grasas)) or entreno != "sin_dato" or azucar != "sin_dato"
    fuente = "mfp_img" if (img_bytes and data.get("tiene_numeros_mfp")) else ("foto_sin_mfp" if img_bytes else "texto")

    with sqlite3.connect(DB_PATH) as conn:
        if tiene_comida or img_bytes:
            conn.execute(
                """
                INSERT INTO logs (fecha, kcal, prot, carbs, grasas, entreno, azucar_desayuno, fuente, nota)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ahora, kcal, prot, carbs, grasas, entreno, azucar, fuente, data.get("resumen_corto", "")),
            )
        if peso_kg is not None and 40 <= float(peso_kg) <= 200:
            conn.execute(
                "INSERT INTO pesos (fecha, peso_kg, nota) VALUES (?, ?, ?)",
                (ahora, float(peso_kg), data.get("resumen_corto", "")),
            )

    lineas = []
    if tiene_comida or img_bytes:
        lineas.append(f"Listo, anotado ({entreno} · {fuente}):")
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
    if peso_kg is not None and 40 <= float(peso_kg) <= 200:
        lineas.append(f"• Peso anotado: {float(peso_kg):.1f} kg")
    if data.get("feedback"):
        lineas.append(f"• {data['feedback']}")

    await msg.reply_text("\n".join(lineas) if lineas else "Anotado.")


async def prompt_recordatorio(context: ContextTypes.DEFAULT_TYPE):
    mensaje_base = context.job.data
    ahora = datetime.now(TZ)
    # Recordatorio extra de finde en el mensaje de las 20:00 (viernes=4, sábado=5, domingo=6)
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

    await context.bot.send_message(
        chat_id=ALLOWED_ID,
        text=(
            f"📊 Cierre del día ({hoy_str})\n"
            f"• Registros: {hoy_data['cant_logs']}\n"
            f"• Kcal: {hoy_data['kcal']} (meta {KCAL_MIN}–{KCAL_MAX})\n"
            f"• Prot: {hoy_data['prot']}g / {PROT_META}g ({hoy_data['prot'] - PROT_META:+d}g)\n"
            f"• Carbs: {hoy_data['carbs']}g / {CARBS_META}g ({hoy_data['carbs'] - CARBS_META:+d}g)\n"
            f"• Grasas: {hoy_data['grasas']}g (meta {GRASAS_MIN}–{GRASAS_MAX}g)\n"
            f"• Entreno: {hoy_data['entrenos']} | Azúcar desayuno: {hoy_data['estado_azucar']}"
            f"{peso_linea}\n\n"
            f"{mensaje_ai}"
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
            WHERE kcal IS NOT NULL AND fecha >= ?
            """,
            (desde,),
        ).fetchone()

    if not count:
        await update.message.reply_text("Todavía no hay registros numéricos en los últimos 7 días.")
        return

    await update.message.reply_text(
        f"Últimos 7 días ({count} registros con kcal):\n"
        f"• Promedio Kcal: {avg_kcal:.0f} (meta {KCAL_MIN}–{KCAL_MAX})\n"
        f"• Prot: {(avg_prot or 0):.0f}g | Carbs: {(avg_carbs or 0):.0f}g | Grasas: {(avg_grasas or 0):.0f}g"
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


if __name__ == "__main__":
    init_db()
    app = ApplicationBuilder().token(TOKEN).build()

    jq = app.job_queue

    # Recordatorios fijos y amables (hora Argentina, sin consumir cuota extra de IA)
    agenda = [
        (time(8, 0, tzinfo=TZ), "Buen día. Acordate de arrancar el desayuno sin azúcares agregados; si hoy te pesaste, podés pasarme el número (cero drama si no)."),
        (time(11, 0, tzinfo=TZ), "¿Cómo salió ese desayuno? Cuando puedas pasame la captura o los datos de MyFitnessPal."),
        (time(13, 0, tzinfo=TZ), "¿Qué almorzaste hoy? Si tenés a mano lo de MyFitnessPal, sumalo por acá."),
        (time(18, 0, tzinfo=TZ), "¿Cómo va la merienda? Contame también si hoy entrenaste."),
        (time(20, 0, tzinfo=TZ), "¿Qué hay de cena? Pasame la captura o los valores de MyFitnessPal así armamos el cierre."),
    ]
    for hora, mensaje in agenda:
        jq.run_daily(prompt_recordatorio, time=hora, data=mensaje)

    # Cierre con IA a las 20:30
    jq.run_daily(resumen_diario, time=time(20, 30, tzinfo=TZ))

    app.add_handler(CommandHandler("semana", semana))
    app.add_handler(CommandHandler("peso", peso_cmd))
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, handle_message))

    app.run_polling()