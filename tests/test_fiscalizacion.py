import csv
import io
import os
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile

test_data = tempfile.TemporaryDirectory(prefix="observatorio-fiscalizacion-")
os.environ["BUSCADOR_DATA_DIR"] = test_data.name
os.environ["BUSCADOR_ADMIN_USER"] = "test_admin"
os.environ["BUSCADOR_ADMIN_PASSWORD"] = "Testing-password-Strong1"

import app as observatorio
import backup_utils
from werkzeug.security import generate_password_hash


class FiscalizacionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        observatorio.app.config["TESTING"] = True

    def setUp(self):
        for ruta in observatorio.DATA_DIR.glob("resultados_*.csv"):
            ruta.unlink()
        with observatorio.database() as connection:
            connection.execute("DELETE FROM fiscalizacion_historial")
            connection.execute("DELETE FROM fiscalizacion_cases")
            connection.execute("DELETE FROM fiscalizacion_sync_files")
            connection.execute("DELETE FROM users WHERE username = 'test_reader'")
        self.client = observatorio.app.test_client()
        pagina = self.client.get("/login")
        token = re.search(
            rb'name="csrf_token" value="([^"]+)"', pagina.data
        ).group(1).decode()
        respuesta = self.client.post(
            "/login",
            data={
                "csrf_token": token,
                "username": "test_admin",
                "password": "Testing-password-Strong1",
            },
            follow_redirects=True,
        )
        self.assertEqual(respuesta.status_code, 200)

    def csrf_token(self):
        with self.client.session_transaction() as state:
            return state["_csrf_token"]

    def test_detected_cases_filter_map_and_xlsx_export(self):
        ruta = observatorio.DATA_DIR / "resultados_2026-03-15.csv"
        with ruta.open("w", encoding="utf-8", newline="") as archivo:
            escritor = csv.DictWriter(
                archivo,
                fieldnames=[
                    "fecha_consulta",
                    "partido",
                    "aviso",
                    "palabras",
                    "enlace",
                    "ubicacion_obra_servicio",
                    "google_maps_place_id",
                    "latitud",
                    "longitud",
                ],
            )
            escritor.writeheader()
            escritor.writerow(
                {
                    "fecha_consulta": "2026-03-15",
                    "partido": "Balcarce",
                    "aviso": "Reparación de puente",
                    "palabras": "obra, puente",
                    "enlace": "https://example.com/puente",
                    "ubicacion_obra_servicio": "Ruta 55 km 10",
                    "google_maps_place_id": "place-123",
                }
            )

        respuesta = self.client.get("/fiscalizacion")
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn(b"Reparaci", respuesta.data)
        self.assertIn(b"Google Maps", respuesta.data)

        exportacion = self.client.get("/fiscalizacion/exportar.xlsx")
        self.assertEqual(exportacion.status_code, 200)
        self.assertEqual(
            exportacion.mimetype,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        with zipfile.ZipFile(io.BytesIO(exportacion.data)) as archivo:
            self.assertIsNone(archivo.testzip())
            hoja = ET.fromstring(archivo.read("xl/worksheets/sheet1.xml"))
        valores = [
            celda.text or ""
            for celda in hoja.iter(
                "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t"
            )
        ]
        self.assertIn("Reparación de puente", valores)
        self.assertTrue(any("query_place_id=place-123" in valor for valor in valores))

    def test_case_followup_and_reader_is_read_only(self):
        creado = self.client.post(
            "/fiscalizacion/nuevo",
            data={
                "csrf_token": self.csrf_token(),
                "partido": "Olavarría",
                "expediente": "EXP-5",
                "aviso": "Escuela técnica",
                "ubicacion": "Centro",
                "enlace": "https://example.com/escuela",
            },
        )
        self.assertEqual(creado.status_code, 302)
        ruta_caso = creado.headers["Location"]
        actualizado = self.client.post(
            ruta_caso,
            data={
                "csrf_token": self.csrf_token(),
                "expediente": "EXP-5",
                "estado": "En trámite",
                "prioridad": "Urgente",
                "responsable": "test_admin",
                "proxima_accion": "Visita técnica",
                "fecha_proxima_accion": "2026-03-20",
                "nota": "Coordinar inspección",
            },
        )
        self.assertEqual(actualizado.status_code, 302)
        with observatorio.database() as connection:
            caso = connection.execute(
                "SELECT estado, prioridad, ultimo_seguimiento "
                "FROM fiscalizacion_cases"
            ).fetchone()
            movimientos = connection.execute(
                "SELECT COUNT(*) FROM fiscalizacion_historial"
            ).fetchone()[0]
            reader_id = connection.execute(
                "INSERT INTO users (username, password_hash, role) "
                "VALUES (?, ?, 'lector')",
                (
                    "test_reader",
                    generate_password_hash("Reader-password-Strong1"),
                ),
            ).lastrowid
        self.assertEqual(caso["estado"], "En trámite")
        self.assertEqual(caso["prioridad"], "Urgente")
        self.assertEqual(caso["ultimo_seguimiento"], "Coordinar inspección")
        self.assertEqual(movimientos, 2)

        with self.client.session_transaction() as state:
            state["user_id"] = reader_id
            state["auth_version"] = 0
        self.assertEqual(self.client.get("/fiscalizacion").status_code, 200)
        prohibido = self.client.post(
            ruta_caso,
            data={
                "csrf_token": self.csrf_token(),
                "expediente": "EXP-5",
                "estado": "Finalizada",
                "prioridad": "Normal",
                "responsable": "",
                "proxima_accion": "",
                "fecha_proxima_accion": "",
                "nota": "No autorizado",
            },
        )
        self.assertEqual(prohibido.status_code, 403)

    def test_backup_merge_restores_cases_and_followups(self):
        with observatorio.database() as connection:
            connection.execute(
                """INSERT INTO fiscalizacion_cases (
                    case_id, source_type, expediente, partido, aviso, estado,
                    prioridad, ultimo_seguimiento
                ) VALUES ('m-0123456789abcdef', 'manual', 'EXP-7', 'Dolores',
                          'Red de agua', 'En trámite', 'Alta', 'Inspección agendada')"""
            )
            connection.execute(
                """INSERT INTO fiscalizacion_historial (
                    case_id, user_id, usuario, estado, prioridad, nota
                ) VALUES ('m-0123456789abcdef', 1, 'test_admin', 'En trámite',
                          'Alta', 'Inspección agendada')"""
            )
        respaldo = backup_utils.crear_respaldo(
            observatorio.DATA_DIR,
            observatorio.BACKUP_DIR,
            [],
            "manual",
            observatorio.MAX_BACKUPS,
        )
        entradas = backup_utils.leer_respaldo(respaldo.read_bytes())
        casos, historial = observatorio._casos_desde_respaldo(
            entradas["buscador.sqlite3"]
        )
        with observatorio.database() as connection:
            connection.execute("DELETE FROM fiscalizacion_historial")
            connection.execute("DELETE FROM fiscalizacion_cases")
        self.assertEqual(
            observatorio._fusionar_casos_respaldo(casos, historial),
            (1, 1),
        )
        with observatorio.database() as connection:
            restaurado = connection.execute(
                "SELECT estado, ultimo_seguimiento FROM fiscalizacion_cases"
            ).fetchone()
        self.assertEqual(restaurado["estado"], "En trámite")
        self.assertEqual(restaurado["ultimo_seguimiento"], "Inspección agendada")


if __name__ == "__main__":
    unittest.main()
