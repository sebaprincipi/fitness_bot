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
KCAL_META = int(os.getenv("KCAL_META", "2200"))
PROT_META = int(os.getenv("PROT_META", "150"))
CARBS_META = int(os.getenv("CARBS_META", "200"))
GRASAS_META = int(os.getenv("GRASAS_META", "70"))
TZ = ZoneInfo(os.getenv("TZ", "America/Argentina/Buenos_Aires"))

DB_PATH = os.getenv("DB_PATH", "/data/nutri.db" if os.path.exists("/data") else "nutri.db")

if not GEMINI_API_KEY:
    raise RuntimeError("Falta GEMINI_API_KEY en las variables de entorno.")

client = genai.Client(api_key=GEMINI_API_KEY)

SCHEMA_PROMPT = """
Sos un acompañante de nutrición amable, cercano y lúcido (como un buen amigo que sabe del tema).
Extraé datos de un mensaje del usuario (texto copiado de MyFitnessPal, captura de MFP o relato libre).
Si hay datos de MyFitnessPal (texto o captura), leé exactamente calorías, proteínas, carbohidratos y grasas.
NO inventes números exactos si es solo una foto de un plato sin valores de MFP.

Devolvé ÚNICAMENTE un JSON válido con este esquema:
{
  "tiene_numeros_mfp": true/false,
  "kcal": int_o_null,
  "prot_g": int_o_null,
  "carbs_g": int_o_null,
  "grasas_g": int_o_null,
  "entreno": "fuerza|run|descanso|sin_dato",
  "resumen_corto": "string",
  "feedback": "1 o 2 oraciones amables, claras y prácticas, sin sermones ni optimismo vacío"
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
                fuente TEXT NOT NULL,
                nota TEXT
            )
        """)
        # Migración automática si la tabla ya existía sin carbs/grasas
        cols = {row[1] for row in conn.execute("PRAGMA table_info(logs)").fetchall()}
        if "carbs" not in cols:
            conn.execute("ALTER TABLE logs ADD COLUMN carbs INTEGER")
        if "grasas" not in cols:
            conn.execute("ALTER TABLE logs ADD COLUMN grasas INTEGER")


def analizar_con_gemini(texto: str | None, img_bytes: bytes | None) -> dict:
    contents = [SCHEMA_PROMPT]
    if texto:
        contents.append(f"Texto del usuario: {texto}")
    if img_bytes:
        image = Image.open(BytesIO(img_bytes))
        contents.append(image)

    resp = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=contents,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    return json.loads(resp.text)


def generar_mensaje_cierre(resumen_datos: str) -> str:
    prompt = (
        "Sos un mentor amable y realista en español rioplatense. Con estos datos reales del día, "
        "escribí un cierre breve (máximo 3 oraciones): reconocé lo que sí salió bien, marcá con "
        "naturalidad si faltaron registros o hubo desvío, y cerrá con un empujón constructivo "
        "para mañana. Sin retos ni optimismo vacío.\n\n"
        f"{resumen_datos}"
    )
    try:
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return (resp.text or "").strip()
    except Exception:
        return "Buen cierre de día; si quedó algún hueco en los registros, lo retomamos mañana sin culpa."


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
            f"No pude leerlo con la IA ahora ({e}). Si querés, pasame los números de MyFitnessPal en texto y lo anoto."
        )
        return

    ahora = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    entreno = data.get("entreno") or "sin_dato"
    kcal = data.get("kcal")
    prot = data.get("prot_g")
    carbs = data.get("carbs_g")
    grasas = data.get("grasas_g")
    fuente = "mfp_img" if (img_bytes and data.get("tiene_numeros_mfp")) else ("foto_sin_mfp" if img_bytes else "texto")

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO logs (fecha, kcal, prot, carbs, grasas, entreno, fuente, nota) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (ahora, kcal, prot, carbs, grasas, entreno, fuente, data.get("resumen_corto", "")),
        )

    lineas = [f"Listo, anotado ({entreno} · {fuente}):"]
    if kcal is not None:
        lineas.append(f"• Kcal: {kcal}")
    if prot is not None or carbs is not None or grasas is not None:
        lineas.append(
            f"• Macros: Prot {prot if prot is not None else '-'}g | "
            f"Carbs {carbs if carbs is not None else '-'}g | "
            f"Grasas {grasas if grasas is not None else '-'}g"
        )
    if data.get("feedback"):
        lineas.append(f"• {data['feedback']}")

    await msg.reply_text("\n".join(lineas))


async def prompt_recordatorio(context: ContextTypes.DEFAULT_TYPE):
    await context.bot.send_message(chat_id=ALLOWED_ID, text=context.job.data)


async def resumen_diario(context: ContextTypes.DEFAULT_TYPE):
    hoy = datetime.now(TZ).strftime("%Y-%m-%d")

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
            (f"{hoy}%",),
        ).fetchone()

        entrenos = conn.execute(
            "SELECT DISTINCT entreno FROM logs WHERE fecha LIKE ? AND entreno NOT IN ('sin_dato', '')",
            (f"{hoy}%",),
        ).fetchall()

    cant_logs, sum_kcal, sum_prot, sum_carbs, sum_grasas = row
    entrenos_str = ", ".join(e[0] for e in entrenos) if entrenos else "sin registro"

    datos_texto = (
        f"Fecha: {hoy}\n"
        f"Registros cargados: {cant_logs}\n"
        f"Calorías: {sum_kcal} / {KCAL_META} kcal ({sum_kcal - KCAL_META:+d})\n"
        f"Proteína: {sum_prot} / {PROT_META} g ({sum_prot - PROT_META:+d} g)\n"
        f"Carbohidratos: {sum_carbs} / {CARBS_META} g ({sum_carbs - CARBS_META:+d} g)\n"
        f"Grasas: {sum_grasas} / {GRASAS_META} g ({sum_grasas - GRASAS_META:+d} g)\n"
        f"Entreno: {entrenos_str}"
    )

    mensaje_ai = generar_mensaje_cierre(datos_texto)

    await context.bot.send_message(
        chat_id=ALLOWED_ID,
        text=(
            f"📊 Cierre del día ({hoy})\n"
            f"• Registros: {cant_logs}\n"
            f"• Kcal: {sum_kcal} / {KCAL_META} ({sum_kcal - KCAL_META:+d})\n"
            f"• Prot: {sum_prot}g / {PROT_META}g ({sum_prot - PROT_META:+d}g)\n"
            f"• Carbs: {sum_carbs}g / {CARBS_META}g ({sum_carbs - CARBS_META:+d}g)\n"
            f"• Grasas: {sum_grasas}g / {GRASAS_META}g ({sum_grasas - GRASAS_META:+d}g)\n"
            f"• Entreno: {entrenos_str}\n\n"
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
        f"• Promedio Kcal: {avg_kcal:.0f} (meta {KCAL_META})\n"
        f"• Prot: {(avg_prot or 0):.0f}g | Carbs: {(avg_carbs or 0):.0f}g | Grasas: {(avg_grasas or 0):.0f}g"
    )


if __name__ == "__main__":
    init_db()
    app = ApplicationBuilder().token(TOKEN).build()

    jq = app.job_queue

    # Recordatorios fijos y amables (hora Argentina, sin consumir cuota extra de IA)
    agenda = [
        (time(8, 0, tzinfo=TZ), "Buen día. Acordate de arrancar el desayuno sin azúcares agregados; el primer paso marca el ritmo."),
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
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, handle_message))

    app.run_polling()