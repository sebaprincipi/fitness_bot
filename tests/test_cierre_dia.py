import os
import json
import gc
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path

os.environ["TELEGRAM_TOKEN"] = "test-token"
os.environ["ALLOWED_CHAT_ID"] = "1"
os.environ["GEMINI_API_KEY"] = "test-key"
os.environ["METAS_PATH"] = str(Path(__file__).resolve().parents[1] / "metas.json")

import fitnessBot


class CierreDiaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_db_path = fitnessBot.DB_PATH
        fitnessBot.DB_PATH = str(Path(self.temp_dir.name) / "test.db")
        fitnessBot.init_db()

    def tearDown(self):
        fitnessBot.DB_PATH = self.original_db_path
        gc.collect()
        self.temp_dir.cleanup()

    def test_resumen_marca_comidas_faltantes_y_suma_registros(self):
        conn = sqlite3.connect(fitnessBot.DB_PATH)
        try:
            conn.executemany(
                """
                INSERT INTO logs (
                    fecha, tipo, comida_dia, kcal, prot, carbs, grasas, entreno, fuente
                )
                VALUES (?, 'comida', ?, ?, ?, ?, ?, 'sin_dato', 'texto')
                """,
                [
                    ("2026-12-27 09:00", "desayuno", 400, 30, 40, 10),
                    ("2026-12-27 21:00", "cena", 600, 40, 50, 20),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        resumen = fitnessBot.obtener_resumen_dia("2026-12-27")

        self.assertEqual(resumen["kcal"], 1000)
        self.assertEqual(resumen["prot"], 70)
        self.assertEqual(resumen["comidas_faltantes"], ["almuerzo", "merienda"])
        self.assertFalse(resumen["cumplio_objetivo"])

    def test_resumen_sin_registros_devuelve_ceros_y_todas_las_comidas(self):
        resumen = fitnessBot.obtener_resumen_dia("2026-12-27")

        self.assertEqual(resumen["kcal"], 0)
        self.assertEqual(resumen["comidas_faltantes"], list(fitnessBot.COMIDAS_DIA))

    def test_total_diario_mfp_no_pide_comidas_individuales(self):
        conn = sqlite3.connect(fitnessBot.DB_PATH)
        try:
            conn.execute(
                """
                INSERT INTO logs (
                    fecha, tipo, kcal, prot, carbs, grasas, entreno, fuente
                )
                VALUES ('2026-12-27 22:00', 'total_dia', 1800, 160, 155, 60, 'sin_dato', 'mfp_img')
                """
            )
            conn.commit()
        finally:
            conn.close()

        resumen = fitnessBot.obtener_resumen_dia("2026-12-27")

        self.assertEqual(resumen["comidas_faltantes"], [])
        self.assertEqual(resumen["kcal"], 1800)

    def test_migra_categoria_univoca_de_logs_anteriores(self):
        legacy_path = Path(self.temp_dir.name) / "legacy.db"
        conn = sqlite3.connect(legacy_path)
        try:
            conn.execute(
                """
                CREATE TABLE logs (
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
                """
            )
            conn.execute(
                """
                INSERT INTO logs (fecha, kcal, entreno, fuente, nota)
                VALUES ('2026-12-27 22:05', 331, 'sin_dato', 'mfp_img', 'Cena registrada')
                """
            )
            conn.commit()
        finally:
            conn.close()

        fitnessBot.DB_PATH = str(legacy_path)
        fitnessBot.init_db()
        conn = sqlite3.connect(legacy_path)
        try:
            categoria = conn.execute("SELECT comida_dia FROM logs").fetchone()[0]
        finally:
            conn.close()
            fitnessBot.DB_PATH = str(Path(self.temp_dir.name) / "test.db")

        self.assertEqual(categoria, "cena")

    def test_normalizar_comidas_requiere_cobertura_completa_y_valores_validos(self):
        data = {
            "comidas_pendientes": [
                {"comida_dia": "almuerzo", "kcal": 500, "prot_g": 30, "carbs_g": 55, "grasas_g": 15},
                {"comida_dia": "merienda", "kcal": 250, "prot_g": 15, "carbs_g": 25, "grasas_g": 8},
            ]
        }

        normalizadas = fitnessBot.normalizar_comidas_pendientes(data, ["almuerzo", "merienda"])

        self.assertEqual([c["comida_dia"] for c in normalizadas], ["almuerzo", "merienda"])
        self.assertIsNone(fitnessBot.normalizar_comidas_pendientes(data, ["almuerzo", "cena"]))
        data["comidas_pendientes"][0]["kcal"] = -1
        self.assertIsNone(fitnessBot.normalizar_comidas_pendientes(data, ["almuerzo", "merienda"]))

    async def test_cierre_avisa_faltantes_y_guarda_estado_pendiente(self):
        with patch.object(fitnessBot, "generar_mensaje_cierre", return_value="Resumen parcial."), patch.object(
            fitnessBot, "obtener_ultimo_peso", return_value=(None, None, None)
        ), patch.object(fitnessBot, "obtener_ultima_cintura", return_value=(None, None, None)):
            bot = AsyncMock()
            await fitnessBot._enviar_cierre_fecha(bot, "2026-12-27")

        texto = bot.send_message.await_args.kwargs["text"]
        self.assertIn("Me falta registrar: desayuno, almuerzo, merienda, cena", texto)
        self.assertIn("vuelvo a calcular el cierre", texto)
        self.assertEqual(
            fitnessBot.obtener_cierre_pendiente(),
            ("2026-12-27", ["desayuno", "almuerzo", "merienda", "cena"]),
        )

    async def test_comida_tardia_completa_pendiente_y_recalcula(self):
        conn = sqlite3.connect(fitnessBot.DB_PATH)
        try:
            conn.execute(
                "INSERT INTO cierres_pendientes (fecha, comidas_faltantes) VALUES (?, ?)",
                ("2026-12-27", json.dumps(["cena"])),
            )
            conn.commit()
        finally:
            conn.close()

        respuesta_ia = {
            "comidas_pendientes": [
                {"comida_dia": "cena", "kcal": 331, "prot_g": 37, "carbs_g": 23, "grasas_g": 13}
            ],
            "entreno": "sin_dato",
            "azucar_desayuno": "sin_dato",
            "creatina": "sin_dato",
            "resumen_corto": "Cena registrada",
        }
        mensaje = AsyncMock()
        bot = AsyncMock()
        with patch.object(fitnessBot, "analizar_con_gemini", return_value=respuesta_ia), patch.object(
            fitnessBot, "_enviar_cierre_fecha", new_callable=AsyncMock
        ) as recalcular:
            await fitnessBot.procesar_lote(mensaje, ["cena: comida"], [], bot)

        conn = sqlite3.connect(fitnessBot.DB_PATH)
        try:
            registro = conn.execute(
                "SELECT fecha, comida_dia, kcal FROM logs WHERE comida_dia = 'cena'"
            ).fetchone()
        finally:
            conn.close()

        self.assertEqual(registro[0][:10], "2026-12-27")
        self.assertEqual(registro[1:], ("cena", 331))
        recalcular.assert_awaited_once_with(bot, "2026-12-27", pedir_pantalla=False)

    async def test_registra_comida_identificada_aunque_no_tenga_macros(self):
        respuesta_ia = {
            "tipo": "comida",
            "comida_dia": "cena",
            "kcal": None,
            "prot_g": None,
            "carbs_g": None,
            "grasas_g": None,
            "entreno": "sin_dato",
            "azucar_desayuno": "sin_dato",
            "creatina": "sin_dato",
        }
        mensaje = AsyncMock()
        bot = AsyncMock()
        with patch.object(fitnessBot, "analizar_con_gemini", return_value=respuesta_ia):
            await fitnessBot.procesar_lote(mensaje, ["cena: pollo y ensalada"], [], bot)

        conn = sqlite3.connect(fitnessBot.DB_PATH)
        try:
            count = conn.execute("SELECT COUNT(*) FROM logs WHERE comida_dia = 'cena'").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
