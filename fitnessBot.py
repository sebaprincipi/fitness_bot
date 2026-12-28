import asyncio
import json
import os
import re
import sqlite3
import time as pytime
from collections import defaultdict
from datetime import datetime, time, timedelta
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import matplotlib  # type: ignore[reportMissingModuleSource]
from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # type: ignore[reportMissingModuleSource]  # noqa: E402

load_dotenv()

TOKEN = os.getenv("TELEGRAM_TOKEN")
ALLOWED_ID = int(os.getenv("ALLOWED_CHAT_ID"))
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "")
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
COMIDAS_DIA = ("desayuno", "almuerzo", "merienda", "cena")

if not GEMINI_API_KEY:
    raise RuntimeError("Falta GEMINI_API_KEY en las variables de entorno.")

client = genai.Client(api_key=GEMINI_API_KEY)

MEDIA_GROUPS: dict[str, dict] = defaultdict(
    lambda: {"fotos": [], "textos": [], "task": None, "msg": None, "bot": None}
)
ESPERANDO_PANTALLA_CHAT_IDS: set[int] = set()

SCHEMA_PROMPT = """
Sos un mentor y amigo cercano de coaching integral: cálido, claro, firme en los hechos y sin sermones.
Extraé datos de un mensaje del usuario (puede ser un volcado "todo junto" del día, texto libre,
captura(s) de MyFitnessPal o una mezcla de foto + caption).

Reglas importantes para MyFitnessPal y volcados:
- Si hay un resumen total del día (ej. "Calorías: X / Meta" + barra de macros, o el usuario aclara "todo el día" / "cierre"), "tipo" es "total_dia".
- Si solo hay una comida puntual (ej. Desayuno, Almuerzo, Cena, Merienda), "tipo" es "comida".
- En "comida_dia", indicá cuál de esas cuatro comidas es; usá "sin_dato" si no se puede determinar.
- Si llegan varias imágenes juntas y una es el total diario y otras son comidas, priorizá los valores del total diario para no duplicar.
- Si los macros están en PORCENTAJES (%) y no en gramos, calculá los gramos usando las kcal:
  - Carbohidratos (C): round((kcal * %C / 100) / 4)
  - Proteínas (P): round((kcal * %P / 100) / 4)
  - Grasas (G o a veces "V" por error de traducción en MFP): round((kcal * %G / 100) / 9)
- NO inventes números exactos si es solo una foto de un plato sin valores de MFP.
- Si el usuario menciona su peso corporal en kg (ej. "peso 76.5" o "76.8 hoy"), devolvelo en "peso_kg". Si no, null.
- Si el usuario menciona su cintura en cm (ej. "cintura 84", "83.5 cm"), devolvelo en "cintura_cm". Si no, null.
- Si menciona que tomó creatina (o suplementos que incluyen creatina), poné "creatina": "si"; si dice que no la tomó, "no"; si no dice nada, "sin_dato".

Devolvé ÚNICAMENTE un JSON válido con este esquema:
{
  "tipo": "comida|total_dia",
  "comida_dia": "desayuno|almuerzo|merienda|cena|sin_dato",
  "comidas_pendientes": [
    {"comida_dia": "desayuno|almuerzo|merienda|cena", "kcal": int_o_null,
     "prot_g": int_o_null, "carbs_g": int_o_null, "grasas_g": int_o_null}
  ],
  "tiene_numeros_mfp": true/false,
  "kcal": int_o_null,
  "prot_g": int_o_null,
  "carbs_g": int_o_null,
  "grasas_g": int_o_null,
  "peso_kg": float_o_null,
  "cintura_cm": float_o_null,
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
                comida_dia TEXT,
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
            CREATE TABLE IF NOT EXISTS medidas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha TEXT NOT NULL,
                peso_kg REAL,
                cintura_cm REAL,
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
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cierres_pendientes (
                fecha TEXT PRIMARY KEY,
                comidas_faltantes TEXT NOT NULL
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
        if "comida_dia" not in cols:
            conn.execute("ALTER TABLE logs ADD COLUMN comida_dia TEXT")
        logs_sin_categoria = conn.execute(
            """
            SELECT id, nota FROM logs
            WHERE comida_dia IS NULL AND COALESCE(tipo, 'comida') != 'total_dia'
            """
        ).fetchall()
        for log_id, nota in logs_sin_categoria:
            coincidencias = [
                comida
                for comida in COMIDAS_DIA
                if re.search(rf"\b{re.escape(comida)}\b", nota or "", re.IGNORECASE)
            ]
            if len(coincidencias) == 1:
                conn.execute(
                    "UPDATE logs SET comida_dia = ? WHERE id = ?",
                    (coincidencias[0], log_id),
                )

        cnt_medidas = conn.execute("SELECT COUNT(*) FROM medidas").fetchone()[0]
        if cnt_medidas == 0:
            rows_pesos = conn.execute("SELECT fecha, peso_kg, nota FROM pesos ORDER BY id ASC").fetchall()
            for fecha, peso_kg, nota in rows_pesos:
                conn.execute(
                    "INSERT INTO medidas (fecha, peso_kg, cintura_cm, nota) VALUES (?, ?, NULL, ?)",
                    (fecha, peso_kg, nota or "migrado_pesos"),
                )


def _preparar_imagen(img_bytes: bytes, max_lado: int = 1280) -> Image.Image:
    img = Image.open(BytesIO(img_bytes)).convert("RGB")
    if max(img.size) > max_lado:
        img.thumbnail((max_lado, max_lado))
    return img


def analizar_con_gemini(
    textos: list[str],
    fotos_bytes: list[bytes],
    comidas_faltantes: list[str] | None = None,
) -> dict:
    base_contents = [SCHEMA_PROMPT]
    texto_unido = " | ".join(t.strip() for t in textos if t and t.strip())
    if texto_unido:
        base_contents.append(f"Texto del usuario: {texto_unido}")
    for img_bytes in fotos_bytes:
        base_contents.append(_preparar_imagen(img_bytes))
    if comidas_faltantes is not None:
        base_contents.append(
            "MODO COMPLETAR CIERRE: el cierre de este día quedó pendiente de estas comidas: "
            f"{', '.join(comidas_faltantes)}. Analizá todo el texto y las imágenes juntas. "
            "Devolvé en el JSON una clave 'comidas_pendientes' con un array que tenga exactamente "
            "un objeto por cada comida faltante que puedas identificar, con las claves "
            "'comida_dia', 'kcal', 'prot_g', 'carbs_g' y 'grasas_g'. "
            "Usá solo las categorías faltantes indicadas y no adivines qué comida es una imagen sin contexto. "
            "No inventes valores nutricionales que no estén en los datos."
        )

    modelos = [m for m in (MODEL_NAME, FALLBACK_MODEL) if m]
    ultimo_err = None

    for modelo in modelos:
        for intento in range(3):
            try:
                resp = client.models.generate_content(
                    model=modelo,
                    contents=base_contents,
                    config=types.GenerateContentConfig(response_mime_type="application/json"),
                )
                return json.loads(resp.text)
            except Exception as e:
                ultimo_err = e
                msg = str(e)
                es_transitorio = any(
                    code in msg for code in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED")
                )
                if not es_transitorio or intento == 2:
                    break
                pytime.sleep(1.5 * (2**intento))

    raise ultimo_err


def normalizar_comidas_pendientes(data: dict, faltantes: list[str]) -> list[dict] | None:
    comidas = data.get("comidas_pendientes")
    if not isinstance(comidas, list):
        return None

    normalizadas = []
    registradas = set()
    for item in comidas:
        if not isinstance(item, dict):
            return None
        categoria = item.get("comida_dia")
        if categoria not in faltantes or categoria in registradas:
            return None

        valores = {}
        for clave in ("kcal", "prot_g", "carbs_g", "grasas_g"):
            valor = item.get(clave)
            if valor is not None and (
                isinstance(valor, bool) or not isinstance(valor, (int, float)) or valor < 0
            ):
                return None
            valores[clave] = int(valor) if valor is not None else None

        normalizadas.append({"comida_dia": categoria, **valores})
        registradas.add(categoria)

    return normalizadas if registradas == set(faltantes) else None


def pide_grafico_texto(texto: str) -> bool:
    t = texto.lower()
    return any(
        k in t
        for k in (
            "grafico",
            "gráfico",
            "graficos",
            "gráficos",
            "curva de peso",
            "curva de cintura",
            "evolucion de peso",
            "evolución de peso",
            "evolucion de cintura",
            "evolución de cintura",
        )
    )


def pide_rehacer_cierre_texto(texto: str) -> bool:
    t = texto.lower().strip()
    return bool(
        re.search(
            r"\b(cierre|resumen)\b.*\b(nuevo|otra vez|rehacer|de nuevo|todo)\b",
            t,
        )
    )


def menciona_comida_dia(texto: str) -> bool:
    return bool(re.search(r"\b(desayun\w*|almuerz\w*|meriend\w*|cen\w*)\b", texto, re.IGNORECASE))


def parsear_horas_pantalla(texto: str, esperando: bool) -> float | None:
    t = texto.lower().strip().replace(",", ".")
    if any(k in t for k in ("kg", "peso", "cintura", "cm")):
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


def obtener_ultimo_peso() -> tuple[float | None, str | None, float | None]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT peso_kg, fecha FROM medidas WHERE peso_kg IS NOT NULL ORDER BY id DESC LIMIT 2"
        ).fetchall()
    if not rows:
        return None, None, None
    ultimo_peso, ultima_fecha = rows[0]
    delta = (ultimo_peso - rows[1][0]) if len(rows) > 1 else None
    return ultimo_peso, ultima_fecha[:10], delta


def obtener_ultima_cintura() -> tuple[float | None, str | None, float | None]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT cintura_cm, fecha FROM medidas WHERE cintura_cm IS NOT NULL ORDER BY id DESC LIMIT 2"
        ).fetchall()
    if not rows:
        return None, None, None
    ultima_c, ultima_fecha = rows[0]
    delta = (ultima_c - rows[1][0]) if len(rows) > 1 else None
    return ultima_c, ultima_fecha[:10], delta


def generar_grafico_medidas_png() -> BytesIO | None:
    with sqlite3.connect(DB_PATH) as conn:
        pesos_rows = conn.execute(
            "SELECT fecha, peso_kg FROM medidas WHERE peso_kg IS NOT NULL ORDER BY fecha ASC, id ASC"
        ).fetchall()
        cintura_rows = conn.execute(
            "SELECT fecha, cintura_cm FROM medidas WHERE cintura_cm IS NOT NULL ORDER BY fecha ASC, id ASC"
        ).fetchall()

    if not pesos_rows and not cintura_rows:
        return None

    fig, axes = plt.subplots(2, 1, figsize=(8, 6), sharex=False)
    fig.patch.set_facecolor("#111318")

    ax_p = axes[0]
    ax_p.set_facecolor("#181b22")
    if pesos_rows:
        fechas_p = [datetime.fromisoformat(r[0][:16]) for r in pesos_rows]
        vals_p = [r[1] for r in pesos_rows]
        ax_p.plot(fechas_p, vals_p, marker="o", linewidth=2, color="#4da3ff")
        ax_p.set_ylabel("Peso (kg)", color="#e6e9ef")
        ax_p.set_title("Evolución de peso corporal", color="#ffffff", fontsize=11)
    else:
        ax_p.text(0.5, 0.5, "Sin datos de peso aún", ha="center", va="center", color="#9aa4b2")
        ax_p.set_title("Evolución de peso corporal", color="#ffffff", fontsize=11)
    ax_p.tick_params(colors="#c7d0dc")
    ax_p.grid(True, linestyle="--", alpha=0.25)

    ax_c = axes[1]
    ax_c.set_facecolor("#181b22")
    if cintura_rows:
        fechas_c = [datetime.fromisoformat(r[0][:16]) for r in cintura_rows]
        vals_c = [r[1] for r in cintura_rows]
        ax_c.plot(fechas_c, vals_c, marker="o", linewidth=2, color="#f5a623")
        ax_c.set_ylabel("Cintura (cm)", color="#e6e9ef")
        ax_c.set_title("Evolución de cintura", color="#ffffff", fontsize=11)
    else:
        ax_c.text(0.5, 0.5, "Sin datos de cintura aún", ha="center", va="center", color="#9aa4b2")
        ax_c.set_title("Evolución de cintura", color="#ffffff", fontsize=11)
    ax_c.tick_params(colors="#c7d0dc")
    ax_c.grid(True, linestyle="--", alpha=0.25)

    fig.autofmt_xdate()
    plt.tight_layout()

    buf = BytesIO()
    plt.savefig(buf, format="png", dpi=150, facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf


def obtener_resumen_dia(fecha_str: str) -> dict:
    with sqlite3.connect(DB_PATH) as conn:
        cant_logs = conn.execute(
            "SELECT COUNT(*) FROM logs WHERE fecha LIKE ?",
            (f"{fecha_str}%",),
        ).fetchone()[0]

        total_dia = conn.execute(
            """
            SELECT id, kcal, prot, carbs, grasas
            FROM logs
            WHERE fecha LIKE ? AND tipo = 'total_dia' AND kcal IS NOT NULL
            ORDER BY id DESC LIMIT 1
            """,
            (f"{fecha_str}%",),
        ).fetchone()

        if total_dia:
            id_total, t_kcal, t_prot, t_carbs, t_grasas = total_dia
            extra = conn.execute(
                """
                SELECT
                    COALESCE(SUM(kcal), 0),
                    COALESCE(SUM(prot), 0),
                    COALESCE(SUM(carbs), 0),
                    COALESCE(SUM(grasas), 0)
                FROM logs
                WHERE fecha LIKE ? AND COALESCE(tipo, 'comida') != 'total_dia' AND id > ?
                """,
                (f"{fecha_str}%", id_total),
            ).fetchone()
            sum_kcal = (t_kcal or 0) + extra[0]
            sum_prot = (t_prot or 0) + extra[1]
            sum_carbs = (t_carbs or 0) + extra[2]
            sum_grasas = (t_grasas or 0) + extra[3]
        else:
            sum_kcal, sum_prot, sum_carbs, sum_grasas = conn.execute(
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

        comidas_registradas = {
            row[0]
            for row in conn.execute(
                """
                SELECT DISTINCT comida_dia
                FROM logs
                WHERE fecha LIKE ? AND comida_dia IN ('desayuno', 'almuerzo', 'merienda', 'cena')
                """,
                (f"{fecha_str}%",),
            ).fetchall()
        }
        comidas_faltantes = [] if total_dia else [c for c in COMIDAS_DIA if c not in comidas_registradas]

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
    cumplio_objetivo = (
        cumplio_kcal
        and cumplio_prot
        and estado_azucar != "con_azucar"
        and not comidas_faltantes
    )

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
        "comidas_faltantes": comidas_faltantes,
        "pantalla_h": pantalla_row[0] if pantalla_row else None,
        "cumplio_kcal": cumplio_kcal,
        "cumplio_prot": cumplio_prot,
        "cumplio_grasas": cumplio_grasas,
        "cumplio_objetivo": cumplio_objetivo,
    }


def obtener_cierre_pendiente() -> tuple[str, list[str]] | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT fecha, comidas_faltantes FROM cierres_pendientes ORDER BY fecha DESC LIMIT 1"
        ).fetchone()
    if not row:
        return None

    faltantes = json.loads(row[1])
    if not isinstance(faltantes, list) or any(c not in COMIDAS_DIA for c in faltantes):
        raise RuntimeError(f"Estado de cierre pendiente inválido para {row[0]}.")
    return row[0], faltantes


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
        f"comidas_faltantes={', '.join(hoy_data['comidas_faltantes']) or 'ninguna'}, "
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
        "5. Nunca penalices ni reproches si no registró peso o cintura.\n\n"
        "6. Si faltan comidas, no presentes los números como un cierre completo ni felicites por objetivos cumplidos; "
        "mencioná que el cálculo es parcial.\n\n"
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


async def _enviar_cierre_fecha(bot, fecha_str: str, pedir_pantalla: bool = False):
    fecha_dt = datetime.strptime(fecha_str, "%Y-%m-%d").replace(tzinfo=TZ)
    ayer_str = (fecha_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    es_finde = fecha_dt.weekday() in (4, 5, 6)

    hoy_data = obtener_resumen_dia(fecha_str)
    ayer_data = obtener_resumen_dia(ayer_str)
    ultimo_peso, fecha_peso, delta_peso = obtener_ultimo_peso()
    ultima_cintura, fecha_cintura, delta_cintura = obtener_ultima_cintura()
    mensaje_ai = generar_mensaje_cierre(hoy_data, ayer_data, es_finde)

    peso_linea = ""
    if ultimo_peso is not None:
        delta_txt = f" ({delta_peso:+.1f} kg vs. anterior)" if delta_peso is not None else ""
        peso_linea = f"\n• Último peso: {ultimo_peso:.1f} kg ({fecha_peso}){delta_txt}"

    cintura_linea = ""
    if ultima_cintura is not None:
        delta_c_txt = f" ({delta_cintura:+.1f} cm vs. anterior)" if delta_cintura is not None else ""
        cintura_linea = f"\n• Última cintura: {ultima_cintura:.1f} cm ({fecha_cintura}){delta_c_txt}"

    pantalla_linea = ""
    if hoy_data["pantalla_h"] is not None:
        pantalla_linea = f"\n• Pantalla registrada hoy: {hoy_data['pantalla_h']:.1f} h"

    fuente_txt = "total_dia MFP" if hoy_data["uso_total_dia"] else "suma de comidas"

    if hoy_data["estado_creatina"] == "si":
        creatina_linea = "\n💊 Creatina: tomada hoy."
    else:
        creatina_linea = "\n💊 Recordatorio: si hoy todavía no tomaste creatina, tomala ahora (si ya la tomaste, avisame)."

    extra_pantalla = ""
    if pedir_pantalla:
        ESPERANDO_PANTALLA_CHAT_IDS.add(ALLOWED_ID)
        extra_pantalla = (
            "\n\n📱 ¿Cuántas horas usaste el celular hoy? Respondeme con el número (ej: 1.4).\n"
            "🌙 Dejá el celu lejos esta noche para no tentarte."
        )

    faltantes = hoy_data["comidas_faltantes"]
    faltantes_linea = ""
    if faltantes:
        faltantes_txt = ", ".join(faltantes)
        faltantes_linea = (
            f"\n\n⚠️ Me falta registrar: {faltantes_txt}. Este cierre es parcial. "
            "Si querés, mandame todo junto lo que falta, indicando cada comida, "
            "y vuelvo a calcular el cierre."
        )

    await bot.send_message(
        chat_id=ALLOWED_ID,
        text=(
            f"📊 Cierre del día ({fecha_str} · {fuente_txt})\n"
            f"• Registros: {hoy_data['cant_logs']}\n"
            f"• Kcal: {hoy_data['kcal']} (meta {METAS['kcal_min']}–{METAS['kcal_max']})\n"
            f"• Prot: {hoy_data['prot']}g / {METAS['prot_meta']}g ({hoy_data['prot'] - METAS['prot_meta']:+d}g)\n"
            f"• Carbs: {hoy_data['carbs']}g / {METAS['carbs_meta']}g ({hoy_data['carbs'] - METAS['carbs_meta']:+d}g)\n"
            f"• Grasas: {hoy_data['grasas']}g (meta {METAS['grasas_min']}–{METAS['grasas_max']}g)\n"
            f"• Entreno: {hoy_data['entrenos']} | Azúcar desayuno: {hoy_data['estado_azucar']}"
            f"{peso_linea}"
            f"{cintura_linea}"
            f"{pantalla_linea}\n\n"
            f"{mensaje_ai}"
            f"{faltantes_linea}"
            f"{creatina_linea}"
            f"{extra_pantalla}"
        ),
    )
    with sqlite3.connect(DB_PATH) as conn:
        if faltantes:
            conn.execute(
                """
                INSERT INTO cierres_pendientes (fecha, comidas_faltantes)
                VALUES (?, ?)
                ON CONFLICT(fecha) DO UPDATE SET comidas_faltantes = excluded.comidas_faltantes
                """,
                (fecha_str, json.dumps(faltantes)),
            )
        else:
            conn.execute("DELETE FROM cierres_pendientes WHERE fecha = ?", (fecha_str,))


async def procesar_lote(msg, textos: list[str], fotos_bytes: list[bytes], bot):
    cierre_pendiente = obtener_cierre_pendiente()
    texto_unido = " ".join(t for t in textos if t).strip()
    es_completar_cierre = bool(
        cierre_pendiente
        and (
            fotos_bytes
            or menciona_comida_dia(texto_unido)
        )
    )
    try:
        data = analizar_con_gemini(
            textos,
            fotos_bytes,
            cierre_pendiente[1] if es_completar_cierre and cierre_pendiente else None,
        )
    except Exception as e:
        await msg.reply_text(
            f"No pude leerlo con la IA ahora ({e}). Si querés, pasame los números de MyFitnessPal en texto."
        )
        return

    if es_completar_cierre and cierre_pendiente:
        comidas = normalizar_comidas_pendientes(data, cierre_pendiente[1])
        if comidas is None:
            faltantes_txt = ", ".join(cierre_pendiente[1])
            await msg.reply_text(
                f"No pude asociar todo a las comidas que faltan ({faltantes_txt}), así que no guardé cambios. "
                "Mandame en un mismo mensaje o grupo las comidas pendientes, indicando cuál es cada una, "
                "y vuelvo a calcular el cierre."
            )
            return

        ahora = datetime.now(TZ).strftime("%H:%M")
        fecha_log = f"{cierre_pendiente[0]} {ahora}"
        fuente = (
            "mfp_img"
            if (fotos_bytes and data.get("tiene_numeros_mfp"))
            else ("foto_sin_mfp" if fotos_bytes else "texto")
        )
        entreno = data.get("entreno")
        if entreno not in ("fuerza", "run", "descanso"):
            entreno = "sin_dato"
        azucar = data.get("azucar_desayuno")
        if azucar not in ("sin_azucar", "con_azucar"):
            azucar = "sin_dato"
        creatina = data.get("creatina")
        if creatina not in ("si", "no"):
            creatina = "sin_dato"
        with sqlite3.connect(DB_PATH) as conn:
            for indice, comida in enumerate(comidas):
                conn.execute(
                    """
                    INSERT INTO logs (
                        fecha, tipo, comida_dia, kcal, prot, carbs, grasas, entreno,
                        azucar_desayuno, creatina, fuente, nota
                    )
                    VALUES (?, 'comida', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        fecha_log,
                        comida["comida_dia"],
                        comida["kcal"],
                        comida["prot_g"],
                        comida["carbs_g"],
                        comida["grasas_g"],
                        entreno if indice == 0 else "sin_dato",
                        azucar if indice == 0 else "sin_dato",
                        creatina if indice == 0 else "sin_dato",
                        fuente,
                        data.get("resumen_corto", ""),
                    ),
                )

        comidas_txt = ", ".join(comida["comida_dia"] for comida in comidas)
        await msg.reply_text(
            f"Listo, registré {comidas_txt} para el {cierre_pendiente[0]}. Ahora recalculo el cierre."
        )
        await _enviar_cierre_fecha(bot, cierre_pendiente[0], pedir_pantalla=False)
        return

    ahora = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    tipo = data.get("tipo") if data.get("tipo") in ("comida", "total_dia") else "comida"
    comida_dia = data.get("comida_dia") if data.get("comida_dia") in COMIDAS_DIA else None
    entreno = data.get("entreno") or "sin_dato"
    azucar = data.get("azucar_desayuno") or "sin_dato"
    creatina = data.get("creatina") if data.get("creatina") in ("si", "no") else "sin_dato"
    kcal = data.get("kcal")
    prot = data.get("prot_g")
    carbs = data.get("carbs_g")
    grasas = data.get("grasas_g")
    peso_kg = data.get("peso_kg")
    cintura_cm = data.get("cintura_cm")

    peso_val = float(peso_kg) if (peso_kg is not None and 40 <= float(peso_kg) <= 200) else None
    cintura_val = float(cintura_cm) if (cintura_cm is not None and 45 <= float(cintura_cm) <= 180) else None

    horas_pantalla = parsear_horas_pantalla(texto_unido, esperando=False) if texto_unido else None

    tiene_comida = (
        any(v is not None for v in (kcal, prot, carbs, grasas))
        or comida_dia is not None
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
                INSERT INTO logs (
                    fecha, tipo, comida_dia, kcal, prot, carbs, grasas, entreno,
                    azucar_desayuno, creatina, fuente, nota
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ahora,
                    tipo,
                    comida_dia,
                    kcal,
                    prot,
                    carbs,
                    grasas,
                    entreno,
                    azucar,
                    creatina,
                    fuente,
                    data.get("resumen_corto", ""),
                ),
            )
        if peso_val is not None or cintura_val is not None:
            conn.execute(
                "INSERT INTO medidas (fecha, peso_kg, cintura_cm, nota) VALUES (?, ?, ?, ?)",
                (ahora, peso_val, cintura_val, data.get("resumen_corto", "")),
            )
            if peso_val is not None:
                conn.execute(
                    "INSERT INTO pesos (fecha, peso_kg, nota) VALUES (?, ?, ?)",
                    (ahora, peso_val, data.get("resumen_corto", "")),
                )
        if horas_pantalla is not None:
            conn.execute(
                "INSERT INTO pantalla (fecha, horas, nota) VALUES (?, ?, ?)",
                (ahora, horas_pantalla, texto_unido),
            )
            ESPERANDO_PANTALLA_CHAT_IDS.discard(ALLOWED_ID)

    lineas = []
    if tiene_comida or fotos_bytes:
        n_fotos = f" · {len(fotos_bytes)} foto(s)" if fotos_bytes else ""
        lineas.append(f"Listo, anotado ({tipo} · {entreno} · {fuente}{n_fotos}):")
        if comida_dia:
            lineas.append(f"• Comida: {comida_dia}")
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
    if peso_val is not None:
        lineas.append(f"• Peso anotado: {peso_val:.1f} kg")
    if cintura_val is not None:
        lineas.append(f"• Cintura anotada: {cintura_val:.1f} cm")
    if horas_pantalla is not None:
        lineas.append(f"• {feedback_pantalla(horas_pantalla)}")
    if data.get("feedback"):
        lineas.append(f"• {data['feedback']}")

    lineas.append(f"📱 Recordatorio: tratá de usar el celu menos de {METAS['pantalla_meta_h']:.1f} h hoy.")

    await msg.reply_text("\n".join(lineas) if lineas else "Anotado.")


async def _flush_media_group(group_id: str, delay: float = 1.5):
    await asyncio.sleep(delay)
    grupo = MEDIA_GROUPS.pop(group_id, None)
    if not grupo or not grupo["msg"]:
        return
    await procesar_lote(grupo["msg"], grupo["textos"], grupo["fotos"], grupo["bot"])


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

    if texto and not img_bytes and not msg.media_group_id and pide_grafico_texto(texto):
        await grafico_cmd(update, context)
        return

    if texto and not img_bytes and not msg.media_group_id and pide_rehacer_cierre_texto(texto):
        cierre_pendiente = obtener_cierre_pendiente()
        if not (cierre_pendiente and menciona_comida_dia(texto)):
            hoy_str = datetime.now(TZ).strftime("%Y-%m-%d")
            await _enviar_cierre_fecha(context.bot, hoy_str, pedir_pantalla=False)
            return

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
        grupo["bot"] = context.bot
        if texto:
            grupo["textos"].append(texto)
        if img_bytes:
            grupo["fotos"].append(img_bytes)
        if grupo["task"] and not grupo["task"].done():
            grupo["task"].cancel()
        grupo["task"] = asyncio.create_task(_flush_media_group(gid))
        return

    await procesar_lote(msg, [texto] if texto else [], [img_bytes] if img_bytes else [], context.bot)


async def prompt_recordatorio(context: ContextTypes.DEFAULT_TYPE):
    mensaje_base = context.job.data
    ahora = datetime.now(TZ)
    if ahora.hour == 8:
        if ahora.weekday() in (5, 6):
            mensaje_base = (
                f"{mensaje_base}\n"
                "📸 Finde: acordate también de sacar y guardar tu foto de avance para comparar más adelante."
            )
    elif ahora.hour == 22 and ahora.weekday() in (4, 5, 6):
        mensaje_base = (
            f"{mensaje_base}\n"
            "Tip de finde: si hoy o este fin de semana salís a la noche, guardate margen en calorías y macros "
            "para disfrutar sin perder el plan de todo el día."
        )
    await context.bot.send_message(chat_id=ALLOWED_ID, text=mensaje_base)


async def resumen_diario(context: ContextTypes.DEFAULT_TYPE):
    hoy_str = datetime.now(TZ).strftime("%Y-%m-%d")
    await _enviar_cierre_fecha(context.bot, hoy_str, pedir_pantalla=True)


async def cierre_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ALLOWED_ID:
        return
    fecha_str = context.args[0] if context.args else datetime.now(TZ).strftime("%Y-%m-%d")
    await _enviar_cierre_fecha(context.bot, fecha_str, pedir_pantalla=False)


async def grafico_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ALLOWED_ID:
        return
    buf = generar_grafico_medidas_png()
    if buf is None:
        await update.message.reply_text("Todavía no hay registros de peso ni cintura para graficar.")
        return
    await update.message.reply_photo(photo=buf, caption="Evolución de peso y cintura.")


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
            """
            SELECT fecha, peso_kg, cintura_cm
            FROM medidas
            WHERE peso_kg IS NOT NULL OR cintura_cm IS NOT NULL
            ORDER BY id DESC LIMIT 10
            """
        ).fetchall()

    if not rows:
        await update.message.reply_text("Todavía no hay medidas registradas. Mandame algo como 'peso 76.5, cintura 83'.")
        return

    lineas = ["Últimas medidas registradas:"]
    for fecha, p, c in rows:
        partes = []
        if p is not None:
            partes.append(f"{p:.1f} kg")
        if c is not None:
            partes.append(f"cintura {c:.1f} cm")
        lineas.append(f"• {fecha[:10]}: " + " · ".join(partes))
    await update.message.reply_text("\n".join(lineas))


async def borrar_ultimo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ALLOWED_ID:
        return
    objetivo = (context.args[0].lower() if context.args else "log")
    with sqlite3.connect(DB_PATH) as conn:
        if objetivo in ("peso", "medida", "cintura"):
            row = conn.execute("SELECT id, fecha, peso_kg, cintura_cm FROM medidas ORDER BY id DESC LIMIT 1").fetchone()
            if not row:
                await update.message.reply_text("No hay medidas para borrar.")
                return
            conn.execute("DELETE FROM medidas WHERE id = ?", (row[0],))
            await update.message.reply_text(
                f"Borré la última medida ({row[2]} kg · {row[3]} cm · {row[1][:10]})."
            )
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


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    print(f"[ERROR] {context.error}")


if __name__ == "__main__":
    init_db()
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_error_handler(error_handler)

    jq = app.job_queue

    if MODO_RECORDATORIOS == "noche":
        agenda = [
            (time(22, 0, tzinfo=TZ), "Hora del volcado: pasame la captura final de MFP o todo junto (peso, cintura, entreno, azúcar y creatina)."),
        ]
    else:
        agenda = [
            (
                time(8, 0, tzinfo=TZ),
                "Buen día. Acordate de arrancar el desayuno sin azúcares agregados; pasame peso y cintura si te mediste hoy (cero drama si no).",
            ),
            (time(11, 0, tzinfo=TZ), "¿Cómo salió ese desayuno? Cuando puedas pasame la captura o los datos de MyFitnessPal."),
            (time(13, 0, tzinfo=TZ), "¿Qué almorzaste hoy? Si tenés a mano lo de MyFitnessPal, sumalo por acá."),
            (time(18, 0, tzinfo=TZ), "¿Cómo va la merienda? Contame también si hoy entrenaste."),
            (time(22, 0, tzinfo=TZ), "¿Qué hay de cena? Pasame la captura o todo junto así armamos el cierre."),
        ]

    for hora, mensaje in agenda:
        jq.run_daily(prompt_recordatorio, time=hora, data=mensaje)

    jq.run_daily(resumen_diario, time=time(22, 0, tzinfo=TZ))

    app.add_handler(CommandHandler("cierre", cierre_cmd))
    app.add_handler(CommandHandler("resumen", cierre_cmd))
    app.add_handler(CommandHandler("semana", semana))
    app.add_handler(CommandHandler("peso", peso_cmd))
    app.add_handler(CommandHandler("grafico", grafico_cmd))
    app.add_handler(CommandHandler("borrar_ultimo", borrar_ultimo))
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, handle_message))

    app.run_polling()