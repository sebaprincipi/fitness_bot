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
TZ = ZoneInfo(os.getenv("TZ", "America/Argentina/Buenos_Aires"))

DB_PATH = "/opt/nutri-bot/nutri.db" if os.path.exists("/opt/nutri-bot") else "nutri.db"

client = genai.Client(api_key=GEMINI_API_KEY)

SCHEMA_PROMPT = """
Sos un auditor de nutrición directo, firme y sin chamuyo (tono mentor).
Tu tarea es extraer datos de un mensaje del usuario (texto de MyFitnessPal, captura de MFP o relato).
Si hay captura de MyFitnessPal, leé calorías y proteína reales; NO inventes calorías si es solo una foto de un plato sin números.

Devolvé ÚNICAMENTE un JSON válido con este esquema:
{
  "tiene_numeros_mfp": true/false,
  "kcal": int_o_null,
  "prot_g": int_o_null,
  "entreno": "fuerza|run|descanso|sin_dato",
  "resumen_corto": "string",
  "feedback": "máximo 2 oraciones firmes y prácticas"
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
                entreno TEXT NOT NULL,
                fuente TEXT NOT NULL,
                nota TEXT
            )
        """)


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
        await msg.reply_text(f"Falló el parseo con IA ({e}). Mandá los números a mano si querés.")
        return

    ahora = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    entreno = data.get("entreno") or "sin_dato"
    kcal = data.get("kcal")
    prot = data.get("prot_g")
    fuente = "mfp_img" if (img_bytes and data.get("tiene_numeros_mfp")) else ("foto_sin_mfp" if img_bytes else "texto")

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO logs (fecha, kcal, prot, entreno, fuente, nota) VALUES (?, ?, ?, ?, ?, ?)",
            (ahora, kcal, prot, entreno, fuente, data.get("resumen_corto", "")),
        )

    lineas = [f"Registro ({entreno} · {fuente}):"]
    if kcal is not None:
        lineas.append(f"• Kcal: {kcal} ({kcal - KCAL_META:+d} vs meta)")
    if prot is not None:
        lineas.append(f"• Prot: {prot}g ({prot - PROT_META:+d}g vs meta)")
    if data.get("feedback"):
        lineas.append(f"• {data['feedback']}")

    await msg.reply_text("\n".join(lineas))


async def prompt_checkin(context: ContextTypes.DEFAULT_TYPE):
    slot = context.job.data
    await context.bot.send_message(
        chat_id=ALLOWED_ID,
        text=(
            f"Check-in {slot}. ¿Qué comiste? Pegá lo de MyFitnessPal, mandá captura "
            f"o foto + qué entrenaste hoy. Sin excusas."
        ),
    )


async def auditoria_nocturna(context: ContextTypes.DEFAULT_TYPE):
    hoy = datetime.now(TZ).strftime("%Y-%m-%d")
    ayer = (datetime.now(TZ) - timedelta(days=1)).strftime("%Y-%m-%d")

    with sqlite3.connect(DB_PATH) as conn:
        logs_hoy = conn.execute("SELECT COUNT(*) FROM logs WHERE fecha LIKE ?", (f"{hoy}%",)).fetchone()[0]
        logs_ayer = conn.execute("SELECT COUNT(*) FROM logs WHERE fecha LIKE ?", (f"{ayer}%",)).fetchone()[0]

    if logs_hoy == 0 or logs_ayer == 0:
        await context.bot.send_message(
            chat_id=ALLOWED_ID,
            text=(
                f"Corte de auditoría: hoy tenés {logs_hoy} log(s) y ayer {logs_ayer}. "
                f"Si skipeás el registro, perdés el control del déficit/recomposición. "
                f"Meta: {KCAL_META} kcal / {PROT_META}g prot. Cerrá el día aunque sea con aproximación."
            ),
        )


async def semana(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ALLOWED_ID:
        return
    with sqlite3.connect(DB_PATH) as conn:
        count, avg_kcal, avg_prot = conn.execute("""
            SELECT COUNT(*), AVG(kcal), AVG(prot)
            FROM logs
            WHERE kcal IS NOT NULL AND fecha >= datetime('now', '-7 days')
        """).fetchone()

    if not count:
        await update.message.reply_text("Sin registros numéricos en los últimos 7 días.")
        return

    await update.message.reply_text(
        f"7 días ({count} logs con kcal):\n"
        f"• Promedio Kcal: {avg_kcal:.0f} (meta {KCAL_META})\n"
        f"• Promedio Prot: {avg_prot:.0f}g (meta {PROT_META}g)"
    )


if __name__ == "__main__":
    init_db()
    app = ApplicationBuilder().token(TOKEN).build()

    jq = app.job_queue
    for hora, etiqueta in [
        (time(12, 30, tzinfo=TZ), "mediodía"),
        (time(17, 0, tzinfo=TZ), "merienda"),
        (time(21, 30, tzinfo=TZ), "cena"),
        (time(23, 15, tzinfo=TZ), "cierre"),
    ]:
        jq.run_daily(prompt_checkin, time=hora, data=etiqueta)

    jq.run_daily(auditoria_nocturna, time=time(23, 30, tzinfo=TZ))

    app.add_handler(CommandHandler("semana", semana))
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, handle_message))

    app.run_polling()