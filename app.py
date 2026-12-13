import contextlib
import csv
import hashlib
import html
import ipaddress
import io
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from functools import wraps
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.parse import urlencode, urlparse

import requests
from flask import Flask, Response, abort, g, jsonify, redirect, render_template_string, request, send_file, send_from_directory, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
import buscador_ingenieria as bi
import backup_utils

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = backup_utils.MAX_ARCHIVE_BYTES + 1024 * 1024
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("BUSCADOR_DATA_DIR", BASE_DIR / "data")).expanduser()
DATABASE_PATH = DATA_DIR / "buscador.sqlite3"
FUENTES_PATH = DATA_DIR / "fuentes.json"
BACKUP_DIR = DATA_DIR / "backups"
MAX_BACKUPS = 12
CASE_STATUSES = ("Iniciada", "En trámite", "Finalizada", "Descartada")
CASE_PRIORITIES = ("Normal", "Alta", "Urgente")
try:
    BACKUP_TIMEZONE = ZoneInfo("America/Argentina/Buenos_Aires")
except ZoneInfoNotFoundError:
    BACKUP_TIMEZONE = timezone(
        -timedelta(hours=3), "America/Argentina/Buenos_Aires"
    )
ADMIN_USER = os.environ.get("BUSCADOR_ADMIN_USER", os.environ.get("BUSCADOR_USER", "admin")).strip()
ADMIN_PASSWORD = os.environ.get("BUSCADOR_ADMIN_PASSWORD") or os.environ.get("BUSCADOR_PASS")
GOOGLE_SCRIPT_URL = os.environ.get(
    "BUSCADOR_GOOGLE_SCRIPT_URL",
    "https://script.google.com/macros/s/AKfycbx58QBvcksMK0_i7J3rEHPYHMpORWMV8-naspTjaS2xyQ4ZgGeQBhzEbSCqGeXKPcyl-Q/exec",
)

_lock = threading.Lock()
_fuentes_lock = threading.RLock()
_running = False

PWA_HEAD = (
    '<meta name="theme-color" content="#14484a">'
    '<link rel="manifest" href="/manifest.webmanifest">'
    '<link rel="icon" href="/static/pwa-icon.svg" type="image/svg+xml">'
    '<link rel="stylesheet" href="/static/pwa.css">'
    '<script defer src="/static/pwa.js"></script>'
).encode("utf-8")


@app.after_request
def agregar_soporte_pwa(response):
    if response.status_code == 200 and response.mimetype == "text/html":
        contenido = response.get_data()
        if b"</head>" in contenido and b"/manifest.webmanifest" not in contenido:
            response.set_data(contenido.replace(b"</head>", PWA_HEAD + b"</head>", 1))
    return response


@app.route("/manifest.webmanifest")
def manifiesto_pwa():
    return send_from_directory(
        app.static_folder,
        "manifest.webmanifest",
        mimetype="application/manifest+json",
    )


@app.route("/service-worker.js")
def service_worker_pwa():
    response = send_from_directory(
        app.static_folder,
        "service-worker.js",
        mimetype="application/javascript",
    )
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@contextlib.contextmanager
def database():
    connection = sqlite3.connect(DATABASE_PATH, timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_database():
    data_dir_existed = DATA_DIR.exists()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if os.name != "nt" and not data_dir_existed:
        DATA_DIR.chmod(0o700)
    with database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin', 'analista', 'lector')),
                active INTEGER NOT NULL DEFAULT 1,
                auth_version INTEGER NOT NULL DEFAULT 0,
                is_master INTEGER NOT NULL DEFAULT 0 CHECK (is_master IN (0, 1)),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(users)").fetchall()
        }
        if "auth_version" not in columns:
            connection.execute(
                "ALTER TABLE users ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 0"
            )
        if "is_master" not in columns:
            connection.execute(
                "ALTER TABLE users ADD COLUMN is_master INTEGER NOT NULL DEFAULT 0"
            )
        master_count = connection.execute(
            "SELECT COUNT(*) FROM users WHERE is_master = 1"
        ).fetchone()[0]
        if master_count == 0:
            initial_admin = connection.execute(
                "SELECT id FROM users WHERE role = 'admin' "
                "ORDER BY active DESC, id LIMIT 1"
            ).fetchone()
            if initial_admin:
                connection.execute(
                    "UPDATE users SET is_master = 1 WHERE id = ?",
                    (initial_admin["id"],),
                )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS settings (
                name TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS backup_schedule (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                completed_week TEXT,
                last_backup_at TEXT,
                last_backup_name TEXT,
                lock_token TEXT,
                lock_until TEXT
            )"""
        )
        connection.execute(
            "INSERT OR IGNORE INTO backup_schedule (id) VALUES (1)"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS fiscalizacion_cases (
                case_id TEXT PRIMARY KEY,
                source_type TEXT NOT NULL DEFAULT 'detectado'
                    CHECK (source_type IN ('detectado', 'manual')),
                expediente TEXT NOT NULL DEFAULT '',
                partido TEXT NOT NULL,
                aviso TEXT NOT NULL,
                palabras TEXT NOT NULL DEFAULT '',
                enlace TEXT NOT NULL DEFAULT '',
                ubicacion TEXT NOT NULL DEFAULT '',
                place_id TEXT NOT NULL DEFAULT '',
                fecha_deteccion TEXT NOT NULL DEFAULT '',
                estado TEXT NOT NULL DEFAULT 'Iniciada',
                prioridad TEXT NOT NULL DEFAULT 'Normal',
                responsable TEXT NOT NULL DEFAULT '',
                proxima_accion TEXT NOT NULL DEFAULT '',
                fecha_proxima_accion TEXT NOT NULL DEFAULT '',
                ultimo_seguimiento TEXT NOT NULL DEFAULT '',
                creado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                actualizado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CHECK (estado IN ('Iniciada', 'En trámite', 'Finalizada', 'Descartada')),
                CHECK (prioridad IN ('Normal', 'Alta', 'Urgente'))
            )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_fiscalizacion_estado "
            "ON fiscalizacion_cases (estado, prioridad)"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS fiscalizacion_historial (
                id INTEGER PRIMARY KEY,
                case_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                usuario TEXT NOT NULL,
                estado TEXT NOT NULL,
                prioridad TEXT NOT NULL,
                nota TEXT NOT NULL,
                proxima_accion TEXT NOT NULL DEFAULT '',
                fecha_proxima_accion TEXT NOT NULL DEFAULT '',
                creado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_fiscalizacion_historial "
            "ON fiscalizacion_historial (case_id, id DESC)"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS fiscalizacion_sync_files (
                nombre TEXT PRIMARY KEY,
                mtime_ns INTEGER NOT NULL,
                size_bytes INTEGER NOT NULL
            )"""
        )
        secret_key = os.environ.get("BUSCADOR_SECRET_KEY")
        if secret_key:
            connection.execute(
                "INSERT INTO settings (name, value) VALUES ('session_secret', ?) "
                "ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                (secret_key,),
            )
        else:
            row = connection.execute(
                "SELECT value FROM settings WHERE name = 'session_secret'"
            ).fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO settings (name, value) VALUES ('session_secret', ?)",
                    (secrets.token_urlsafe(48),),
                )

        user_count = connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if user_count == 0:
            if not ADMIN_PASSWORD or len(ADMIN_PASSWORD) < 14:
                raise RuntimeError(
                    "Para el primer inicio configurá BUSCADOR_ADMIN_PASSWORD "
                    "con al menos 14 caracteres. No se crea una contraseña por defecto."
                )
            if not re.fullmatch(r"[A-Za-z0-9._-]{3,40}", ADMIN_USER):
                raise RuntimeError(
                    "BUSCADOR_ADMIN_USER debe tener entre 3 y 40 caracteres "
                    "y usar letras, números, punto, guion o guion bajo."
                )
            connection.execute(
                "INSERT INTO users (username, password_hash, role, is_master) "
                "VALUES (?, ?, 'admin', 1)",
                (ADMIN_USER, generate_password_hash(ADMIN_PASSWORD)),
            )

    app.config.update(
        SECRET_KEY=load_session_secret(),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get(
            "BUSCADOR_COOKIE_SECURE", "true" if os.environ.get("RENDER") else "false"
        ).lower() == "true",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    )
    if os.name != "nt":
        DATABASE_PATH.chmod(0o600)


def load_session_secret():
    with database() as connection:
        row = connection.execute(
            "SELECT value FROM settings WHERE name = 'session_secret'"
        ).fetchone()
    if row is None:
        raise RuntimeError("No se pudo inicializar la clave de sesión.")
    return row["value"]


def get_user(user_id):
    if not user_id:
        return None
    with database() as connection:
        row = connection.execute(
            "SELECT id, username, role, active, auth_version, is_master "
            "FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    return dict(row) if row else None


def csrf_token():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return session["_csrf_token"]


def validar_csrf():
    recibido = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
    esperado = session.get("_csrf_token", "")
    if not esperado or not secrets.compare_digest(recibido, esperado):
        abort(400, description="Token de formulario inválido. Recargá la página e intentá otra vez.")


def require_roles(*roles):
    def decorador(f):
        @wraps(f)
        def protegido(*args, **kwargs):
            usuario = get_user(session.get("user_id"))
            if (
                not usuario
                or not usuario["active"]
                or usuario["auth_version"] != session.get("auth_version")
            ):
                session.clear()
                if request.path.startswith("/api/"):
                    return jsonify({"ok": False, "error": "Iniciá sesión."}), 401
                return redirect(url_for("login"))
            g.user = usuario
            if usuario["role"] not in roles:
                abort(403)
            return f(*args, **kwargs)
        return protegido
    return decorador


initialize_database()


def ultimo_reporte():
    archivos = sorted(DATA_DIR.glob("reporte_ingenieria_*.html"), reverse=True)
    if not archivos:
        archivos = sorted(BASE_DIR.glob("reporte_ingenieria_*.html"), reverse=True)
    return archivos[0] if archivos else None


@app.route("/login", methods=["GET", "POST"])
def login():
    current_user = get_user(session.get("user_id"))
    if current_user and current_user["active"]:
        return redirect(url_for("index"))
    error = ""
    csrf_token()
    if request.method == "POST":
        validar_csrf()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        with database() as connection:
            row = connection.execute(
                "SELECT id, password_hash, active, auth_version FROM users WHERE username = ?",
                (username,),
            ).fetchone()
        if row and row["active"] and check_password_hash(row["password_hash"], password):
            session.clear()
            session.permanent = True
            session["user_id"] = row["id"]
            session["auth_version"] = row["auth_version"]
            csrf_token()
            return redirect(url_for("index"))
        error = "Usuario o contraseña incorrectos."

    return render_template_string(
        """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><title>Acceso · Observatorio de Ingeniería en Territorio</title>
<style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#eaf5f1;color:#193f42;font:16px Arial,sans-serif}
main{width:min(390px,calc(100% - 32px));background:white;padding:30px;border-radius:14px;box-shadow:0 12px 40px #193f421c}
h1{font-size:23px;margin:0 0 7px}.muted{color:#6b7c7b;font-size:13px;margin:0 0 20px}
label{display:block;font-weight:700;font-size:13px;margin:14px 0 6px}
input{width:100%;box-sizing:border-box;border:1px solid #cbd9d4;border-radius:8px;padding:11px;font-size:15px}
button{width:100%;margin-top:20px;border:0;border-radius:8px;background:#087f72;color:white;padding:12px;font-weight:700;font-size:15px;cursor:pointer}
.error{color:#a22;background:#fff0ee;border-radius:7px;padding:10px;font-size:13px}
</style></head><body><main><h1>Observatorio de Ingeniería en Territorio</h1>
<p class="muted">Iniciá sesión con tu cuenta institucional.</p>
{% if error %}<p class="error" role="alert">{{ error }}</p>{% endif %}
<form method="post"><input type="hidden" name="csrf_token" value="{{ token }}">
<label for="username">Usuario</label><input id="username" name="username" autocomplete="username" required autofocus>
<label for="password">Contraseña</label><input id="password" name="password" type="password" autocomplete="current-password" required>
<button type="submit">Ingresar</button></form></main></body></html>""",
        error=error,
        token=csrf_token(),
    )


@app.route("/logout", methods=["POST"])
@require_roles("admin", "analista", "lector")
def logout():
    validar_csrf()
    session.clear()
    return redirect(url_for("login"))


@app.route("/usuarios", methods=["GET", "POST"])
@require_roles("admin")
def administrar_usuarios():
    error = ""
    if request.method == "POST":
        validar_csrf()
        accion = request.form.get("accion")
        try:
            with database() as connection:
                if accion == "crear":
                    username = request.form.get("username", "").strip()
                    password = request.form.get("password", "")
                    role = request.form.get("role", "")
                    if not re.fullmatch(r"[A-Za-z0-9._-]{3,40}", username):
                        raise ValueError("El usuario debe tener entre 3 y 40 caracteres válidos.")
                    if len(password) < 14:
                        raise ValueError("La contraseña inicial debe tener al menos 14 caracteres.")
                    if role not in {"admin", "analista", "lector"}:
                        raise ValueError("Seleccioná un rol válido.")
                    connection.execute(
                        "INSERT INTO users (username, password_hash, role, is_master) "
                        "VALUES (?, ?, ?, 0)",
                        (username, generate_password_hash(password), role),
                    )
                else:
                    try:
                        user_id = int(request.form.get("user_id", ""))
                    except ValueError as exc:
                        raise ValueError("La cuenta seleccionada no es válida.") from exc
                    target = connection.execute(
                        "SELECT id, username, role, active, is_master "
                        "FROM users WHERE id = ?",
                        (user_id,),
                    ).fetchone()
                    if target is None:
                        raise ValueError("No se encontró esa cuenta.")

                    if accion == "actualizar":
                        role = request.form.get("role", "")
                        active = int(request.form.get("active") == "1")
                        if role not in {"admin", "analista", "lector"}:
                            raise ValueError("Seleccioná un rol válido.")
                        if target["is_master"] and not g.user["is_master"]:
                            raise ValueError("Solo un administrador master puede modificar esa cuenta.")
                        is_master = target["is_master"]
                        if g.user["is_master"]:
                            is_master = int(
                                request.form.get("is_master", str(target["is_master"])) == "1"
                            )
                        if role != "admin":
                            is_master = 0
                        if target["is_master"] and not (
                            role == "admin" and active and is_master
                        ):
                            masters = connection.execute(
                                "SELECT COUNT(*) FROM users WHERE role = 'admin' "
                                "AND active = 1 AND is_master = 1 AND id != ?",
                                (user_id,),
                            ).fetchone()[0]
                            if masters == 0:
                                raise ValueError(
                                    "Debe quedar al menos un administrador master activo."
                                )
                        if target["role"] == "admin" and target["active"] and (
                            role != "admin" or not active
                        ):
                            admins = connection.execute(
                                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND active = 1"
                            ).fetchone()[0]
                            if admins <= 1:
                                raise ValueError("Debe quedar al menos un administrador activo.")
                        connection.execute(
                            "UPDATE users SET role = ?, active = ?, is_master = ? WHERE id = ?",
                            (role, active, is_master, user_id),
                        )
                    elif accion == "clave":
                        if target["is_master"] and not g.user["is_master"]:
                            raise ValueError("Solo un administrador master puede cambiar esa clave.")
                        password = request.form.get("password", "")
                        if len(password) < 14:
                            raise ValueError("La nueva contraseña debe tener al menos 14 caracteres.")
                        connection.execute(
                            "UPDATE users SET password_hash = ?, auth_version = auth_version + 1 WHERE id = ?",
                            (generate_password_hash(password), user_id),
                        )
                    elif accion == "eliminar":
                        if user_id == g.user["id"]:
                            raise ValueError("No podés eliminar tu propia cuenta.")
                        if target["is_master"] and not g.user["is_master"]:
                            raise ValueError("Solo un administrador master puede eliminar esa cuenta.")
                        if target["is_master"]:
                            masters = connection.execute(
                                "SELECT COUNT(*) FROM users WHERE role = 'admin' "
                                "AND active = 1 AND is_master = 1 AND id != ?",
                                (user_id,),
                            ).fetchone()[0]
                            if masters == 0:
                                raise ValueError(
                                    "Debe quedar al menos un administrador master activo."
                                )
                        if target["role"] == "admin" and target["active"]:
                            admins = connection.execute(
                                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND active = 1"
                            ).fetchone()[0]
                            if admins <= 1:
                                raise ValueError("Debe quedar al menos un administrador activo.")
                        connection.execute("DELETE FROM users WHERE id = ?", (user_id,))
                    else:
                        raise ValueError("La acción solicitada no es válida.")
        except sqlite3.IntegrityError:
            error = "Ese nombre de usuario ya está registrado."
        except ValueError as exc:
            error = str(exc)
        else:
            return redirect(url_for("administrar_usuarios"))

    with database() as connection:
        usuarios = [
            dict(row)
            for row in connection.execute(
                "SELECT id, username, role, active, is_master, created_at "
                "FROM users ORDER BY username"
            ).fetchall()
        ]
    return render_template_string(
        """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><title>Usuarios y permisos</title>
<style>
body{font:15px Arial,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#293d3d}
a{color:#087f72}.card{background:#f2f8f6;padding:1rem;border-radius:10px;margin:1rem 0}
input,select,button{padding:.55rem;border:1px solid #cbd9d4;border-radius:6px;font:inherit}
input[type=text],input[type=password]{width:100%;max-width:260px}button{cursor:pointer;background:white}
table{width:100%;border-collapse:collapse;background:white}td,th{text-align:left;padding:.7rem;border-bottom:1px solid #dce8e3}
th{font-size:12px;color:#607a7c}.actions{display:flex;gap:.4rem;flex-wrap:wrap}.error{color:#a22}
.inline{display:inline-flex;gap:.35rem;align-items:center;margin:0}
</style></head><body>
<h1>Usuarios y permisos</h1><p><a href="/">Volver a los avisos</a></p>
<p>Administrador: gestiona cuentas, fuentes y avisos. El administrador general master puede importar respaldos y asignar otros master. Analista: ejecuta búsquedas y gestiona fuentes/estados. Lector: solo consulta.</p>
{% if error %}<p class="error" role="alert">{{ error }}</p>{% endif %}
<section class="card"><h2>Crear cuenta</h2>
<form method="post"><input type="hidden" name="csrf_token" value="{{ token }}"><input type="hidden" name="accion" value="crear">
<label>Usuario <input type="text" name="username" minlength="3" maxlength="40" required></label>
<label>Contraseña inicial (mínimo 14 caracteres) <input type="password" name="password" minlength="14" autocomplete="new-password" required></label>
<label>Rol <select name="role"><option value="analista">Analista</option><option value="lector">Lector</option><option value="admin">Administrador</option></select></label>
<p>Las cuentas nuevas no reciben privilegios master. Un master puede asignarlos luego a una cuenta administradora.</p>
<button type="submit">Crear cuenta</button></form></section>
<h2>Cuentas existentes ({{ usuarios|length }})</h2>
<table><thead><tr><th>Usuario</th><th>Permisos / estado</th><th>Restablecer contraseña</th><th>Eliminar</th></tr></thead><tbody>
{% for usuario in usuarios %}<tr><td><strong>{{ usuario.username }}</strong>{% if usuario.id == user_id %}<br><small>Tu cuenta</small>{% endif %}</td>
<td><form class="inline" method="post"><input type="hidden" name="csrf_token" value="{{ token }}"><input type="hidden" name="accion" value="actualizar"><input type="hidden" name="user_id" value="{{ usuario.id }}">
<select name="role"><option value="admin" {{ "selected" if usuario.role == "admin" else "" }}>Administrador</option><option value="analista" {{ "selected" if usuario.role == "analista" else "" }}>Analista</option><option value="lector" {{ "selected" if usuario.role == "lector" else "" }}>Lector</option></select>
<select name="active"><option value="1" {{ "selected" if usuario.active else "" }}>Activo</option><option value="0" {{ "selected" if not usuario.active else "" }}>Desactivado</option></select>
{% if puede_gestionar_master %}<select name="is_master" aria-label="Permiso de administrador master"><option value="0" {{ "selected" if not usuario.is_master else "" }}>No master</option><option value="1" {{ "selected" if usuario.is_master else "" }}>Master</option></select>{% elif usuario.is_master %}<small>Administrador master</small>{% endif %}
<button type="submit">Guardar</button></form></td>
<td><form class="inline" method="post"><input type="hidden" name="csrf_token" value="{{ token }}"><input type="hidden" name="accion" value="clave"><input type="hidden" name="user_id" value="{{ usuario.id }}">
<input type="password" name="password" minlength="14" autocomplete="new-password" placeholder="Nueva contraseña" required><button type="submit">Restablecer</button></form></td>
<td><form method="post" onsubmit="return confirm('¿Eliminar esta cuenta?')"><input type="hidden" name="csrf_token" value="{{ token }}"><input type="hidden" name="accion" value="eliminar"><input type="hidden" name="user_id" value="{{ usuario.id }}"><button type="submit">Eliminar</button></form></td>
</tr>{% endfor %}</tbody></table>
</body></html>""",
        error=error,
        usuarios=usuarios,
        token=csrf_token(),
        user_id=g.user["id"],
        puede_gestionar_master=bool(g.user["is_master"]),
    )


def cargar_fuentes():
    with _fuentes_lock:
        if not FUENTES_PATH.exists():
            return [dict(fuente) for fuente in bi.FUENTES]
        with FUENTES_PATH.open(encoding="utf-8") as archivo:
            fuentes = json.load(archivo)
        if not isinstance(fuentes, list) or any(
            not isinstance(fuente, dict)
            or not isinstance(fuente.get("partido"), str)
            or not isinstance(fuente.get("url"), str)
            for fuente in fuentes
        ):
            raise ValueError("El archivo fuentes.json tiene un formato inválido.")
        return fuentes


def guardar_fuentes(fuentes):
    with _fuentes_lock:
        temporal = FUENTES_PATH.with_suffix(".tmp")
        with temporal.open("w", encoding="utf-8") as archivo:
            json.dump(fuentes, archivo, ensure_ascii=False, indent=2)
        os.replace(temporal, FUENTES_PATH)


def validar_url(url):
    if len(url) > 2048:
        raise ValueError("La URL no puede superar los 2048 caracteres.")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Ingresá una URL completa que empiece con http:// o https://.")
    if parsed.username or parsed.password:
        raise ValueError("La URL no puede incluir usuario ni contraseña.")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("No se permiten direcciones locales.")
    try:
        direccion = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not direccion.is_global:
            raise ValueError("La dirección IP debe ser pública.")
    return url


@app.route("/")
@require_roles("admin", "analista", "lector")
def index():
    ruta = ultimo_reporte()
    estado = ""
    if _running:
        estado = "<p style='color:#c60'><b>Búsqueda en curso…</b> refrescá en unos segundos.</p>"
    nav_links = [
        "<a href='/'>Avisos</a>",
        "<a href='/fiscalizacion'>Fiscalización</a>",
    ]
    if g.user["role"] in {"admin", "analista"}:
        nav_links.append("<a href='/buscar'>Ejecutar búsqueda</a>")
        nav_links.append("<a href='/buscar-web'>Buscar en toda la web</a>")
        nav_links.append("<a href='/fuentes'>Fuentes</a>")
    if g.user["role"] == "admin":
        nav_links.append("<a href='/usuarios'>Usuarios y permisos</a>")
        nav_links.append("<a href='/respaldos'>Respaldos</a>")
    navigation = (
        "<nav style='display:flex;gap:14px;align-items:center;flex-wrap:wrap;"
        "padding:12px 20px;background:#f2f8f6;border-bottom:1px solid #dce8e3;"
        "font:14px Arial,sans-serif'>"
        + " · ".join(nav_links)
        + f"<span style='margin-left:auto'>Sesión: {html.escape(g.user['username'])} "
        f"({html.escape(g.user['role'])})</span>"
        f"<form method='post' action='/logout' style='margin:0'><input type='hidden' "
        f"name='csrf_token' value='{csrf_token()}'><button type='submit'>Salir</button></form></nav>"
    )
    if ruta:
        with open(ruta, encoding="utf-8") as f:
            contenido = f.read()
        contenido = contenido.replace(
            "https://colegioingenieros2.org.ar/wp2026/wp-content/uploads/2026/09/CIPBA_Logo_RGB_HD2_C.svg",
            "/static/logo_cipba_d2.png",
        )
        contenido = contenido.replace(
            "Observatorio de oportunidades", "Observatorio de Ingeniería en Territorio"
        ).replace("Avisos para ingenieros", "Observatorio de Ingeniería en Territorio")
        contenido = contenido.replace(
            "const FECHA_REPORTE =",
            'if (DATOS.length && !Object.prototype.hasOwnProperty.call(DATOS[0], "ubicacion_texto")) '
            "{ DATOS.forEach(d => { d.lat = null; d.lng = null; }); }\nconst FECHA_REPORTE =",
            1,
        )
        token = json.dumps(csrf_token())
        puede_editar = g.user["role"] in {"admin", "analista"}
        if 'const CSRF_TOKEN = "";' in contenido:
            contenido = contenido.replace('const CSRF_TOKEN = "";', f"const CSRF_TOKEN = {token};")
            contenido = contenido.replace(
                "const PUEDE_EDITAR_ESTADOS = false;",
                f"const PUEDE_EDITAR_ESTADOS = {str(puede_editar).lower()};",
            )
        else:
            contenido = re.sub(
                r'const API_URL = "[^"]+";[^\r\n]*',
                "const API_URL = \"/api/estados\";\n"
                f"const CSRF_TOKEN = {token};\n"
                f"const PUEDE_EDITAR_ESTADOS = {str(puede_editar).lower()};",
                contenido,
                count=1,
            )
            contenido = contenido.replace(
                'headers: { "Content-Type": "application/x-www-form-urlencoded" },',
                'headers: { "Content-Type": "application/x-www-form-urlencoded", '
                f'"X-CSRF-Token": {token} }},',
            )
            if 'const estadoSelect = document.createElement("select");' in contenido:
                contenido = contenido.replace(
                    'const estadoSelect = document.createElement("select");',
                    'const estadoSelect = document.createElement("select");\n'
                    "        estadoSelect.disabled = !PUEDE_EDITAR_ESTADOS;",
                )
                contenido = contenido.replace(
                    'estadoSelect.addEventListener("change", () => {',
                    'if (PUEDE_EDITAR_ESTADOS) estadoSelect.addEventListener("change", () => {',
                )
            else:
                contenido = contenido.replace(
                    'const sel = tr.querySelector("select");',
                    'const sel = tr.querySelector("select");\n'
                    "        sel.disabled = !PUEDE_EDITAR_ESTADOS;",
                )
                contenido = contenido.replace(
                    'sel.addEventListener("change", () => {',
                    'if (PUEDE_EDITAR_ESTADOS) sel.addEventListener("change", () => {',
                )
        contenido = contenido.replace("</header>", "</header>" + navigation, 1)
        return estado + contenido

    return navigation + render_template_string(
        """<!doctype html><html lang="es"><meta charset="utf-8"><title>Observatorio de Ingeniería en Territorio</title>
<body style="font:16px Arial,sans-serif;max-width:900px;margin:3rem auto;padding:0 1rem;color:#193f42">
<h1>Sin reportes todavía</h1>{{ estado|safe }}
{% if user.role in ["admin", "analista"] %}<p><a href="/buscar">Ejecutar primera búsqueda</a></p>
<p><a href="/fuentes">Administrar fuentes</a></p>{% endif %}</body></html>""",
        estado=estado,
        user=g.user,
    )


@app.route("/fuentes", methods=["GET", "POST"])
@require_roles("admin", "analista")
def administrar_fuentes():
    error = ""
    try:
        fuentes = cargar_fuentes()
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return Response(f"No se pudieron cargar las fuentes: {exc}", 500)

    if request.method == "POST":
        validar_csrf()
        accion = request.form.get("accion")
        if accion == "eliminar":
            try:
                indice = int(request.form.get("indice", ""))
                if indice < 0 or indice >= len(fuentes):
                    raise ValueError
            except ValueError:
                error = "La fuente seleccionada no es válida."
            else:
                fuentes.pop(indice)
                try:
                    guardar_fuentes(fuentes)
                except OSError as exc:
                    return Response(f"No se pudieron guardar las fuentes: {exc}", 500)
                return redirect(url_for("administrar_fuentes"))
        elif accion == "agregar":
            partido = request.form.get("partido", "").strip()
            url = request.form.get("url", "").strip()
            tipo = request.form.get("tipo", "boletin")
            try:
                if not partido:
                    raise ValueError("Ingresá el nombre de la localidad o partido.")
                if len(partido) > 120:
                    raise ValueError("El nombre no puede superar los 120 caracteres.")
                if tipo not in {"boletin", "medio"}:
                    raise ValueError("Elegí un tipo de fuente válido.")
                url = validar_url(url)
            except ValueError as exc:
                error = str(exc)
            else:
                nueva = {"partido": partido, "url": url, "tipo": tipo}
                if any(
                    fuente.get("partido", "").casefold() == partido.casefold()
                    and fuente.get("url", "").rstrip("/").casefold() == url.rstrip("/").casefold()
                    for fuente in fuentes
                ):
                    error = "Esa URL ya está registrada para esta localidad."
                else:
                    fuentes.append(nueva)
                    try:
                        guardar_fuentes(fuentes)
                    except OSError as exc:
                        return Response(f"No se pudieron guardar las fuentes: {exc}", 500)
                    return redirect(url_for("administrar_fuentes"))
        else:
            error = "La acción solicitada no es válida."

    return render_template_string(
        """<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Administrar fuentes</title>
<style>
body{font:16px Arial,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;color:#373d3e}
form,.fuente{padding:1rem;margin:1rem 0;background:#f2f8f6;border-radius:8px}
label{display:block;margin:.7rem 0}input,select,button{padding:.55rem;font:inherit}
input{max-width:100%;width:30rem}button{cursor:pointer} .error{color:#a22}
</style></head><body>
<h1>Administrar fuentes</h1><p><a href="/">Volver al reporte</a></p>
{% if error %}<p class="error" role="alert">{{ error }}</p>{% endif %}
<h2>Agregar boletín o página web</h2>
<form method="post">
<input type="hidden" name="csrf_token" value="{{ token }}">
<input type="hidden" name="accion" value="agregar">
<label>Localidad o partido <input name="partido" maxlength="120" required></label>
<label>URL <input name="url" type="url" maxlength="2048" placeholder="https://ejemplo.gob.ar" required></label>
<label>Tipo <select name="tipo"><option value="boletin">Boletín / sitio oficial</option><option value="medio">Medio de noticias</option></select></label>
<p>La ubicación que se mostrará se extrae del aviso del proyecto, no del centro de la localidad.</p>
<p>Al guardar, la fuente queda en el almacenamiento persistente del servidor y se incluye en las próximas búsquedas. En Render, conservá el disco configurado en <code>/var/data</code>.</p>
<button type="submit">Agregar fuente</button></form>
<h2>Fuentes configuradas ({{ fuentes|length }})</h2>
{% for fuente in fuentes %}
<div class="fuente"><strong>{{ fuente.get("partido", "") }}</strong> · {{ "Medio" if fuente.get("tipo") == "medio" else "Boletín" }}<br>
{% if fuente.get("url") %}<a href="{{ fuente.get('url') }}" target="_blank" rel="noopener noreferrer">{{ fuente.get("url") }}</a>{% else %}<em>Sin URL configurada</em>{% endif %}
<form method="post"><input type="hidden" name="csrf_token" value="{{ token }}"><input type="hidden" name="accion" value="eliminar"><input type="hidden" name="indice" value="{{ loop.index0 }}"><button type="submit">Eliminar</button></form></div>
{% else %}<p>No hay fuentes configuradas.</p>{% endfor %}
</body></html>""",
        fuentes=fuentes,
        error=error,
        token=csrf_token(),
    )


@app.route("/buscar-web", methods=["GET", "POST"])
@require_roles("admin", "analista")
def buscar_web():
    resultados = []
    error = ""
    consulta = ""
    if request.method == "POST":
        validar_csrf()
        consulta = request.form.get("consulta", "").strip()
        api_key = os.environ.get("BRAVE_SEARCH_API_KEY", "").strip()
        if not api_key:
            error = "Falta configurar BRAVE_SEARCH_API_KEY en las variables de entorno de Render."
        elif not consulta:
            error = "Ingresá palabras clave para buscar."
        elif len(consulta) > 300:
            error = "La búsqueda no puede superar los 300 caracteres."
        else:
            try:
                resultados = bi.buscar_web_brave(consulta, api_key)
            except (requests.RequestException, ValueError):
                app.logger.exception("Falló la búsqueda en Brave")
                error = "Brave no pudo completar la búsqueda. Revisá la clave, la cuota y la conexión."

            if not error:
                try:
                    fuentes = cargar_fuentes()
                except (OSError, json.JSONDecodeError, ValueError) as exc:
                    return Response(f"No se pudieron cargar las fuentes: {exc}", 500)
                dominios_medios = {
                    parsed.hostname.rstrip(".").lower()
                    for fuente in fuentes
                    if fuente.get("tipo") == "medio"
                    and (parsed := urlparse(fuente.get("url", ""))).hostname
                }
                dominios_oficiales = {
                    parsed.hostname.rstrip(".").lower()
                    for fuente in fuentes
                    if fuente.get("tipo") != "medio"
                    and (parsed := urlparse(fuente.get("url", ""))).hostname
                }
                google_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
                try:
                    limite_geo = max(
                        0, int(os.environ.get("BUSCADOR_MAX_GEOCODIFICACIONES", "1"))
                    )
                except ValueError:
                    return Response(
                        "BUSCADOR_MAX_GEOCODIFICACIONES debe ser un entero no negativo.",
                        500,
                    )
                geocodificaciones = 0
                for resultado in resultados:
                    host = resultado["dominio"].removeprefix("www.")
                    if (
                        host == "argentina.gob.ar"
                        or host.endswith(".gob.ar")
                        or host.endswith(".gov.ar")
                        or any(
                            host == dominio.removeprefix("www.")
                            or host.endswith("." + dominio.removeprefix("www."))
                            for dominio in dominios_oficiales
                        )
                    ):
                        resultado["tipo_fuente"] = "Fuente oficial"
                    elif any(
                        host == dominio.removeprefix("www.")
                        or host.endswith("." + dominio.removeprefix("www."))
                        for dominio in dominios_medios
                    ):
                        resultado["tipo_fuente"] = "Medio configurado"
                    else:
                        resultado["tipo_fuente"] = "Web sin clasificar"

                    texto = f"{resultado['titulo']} {resultado['descripcion']}"
                    resultado["palabras_clave"] = bi.palabras_encontradas(texto)
                    es_fuente_revisable = resultado["tipo_fuente"] != "Web sin clasificar"
                    resultado["estado"] = (
                        "Posible fiscalización"
                        if es_fuente_revisable and resultado["palabras_clave"]
                        else "Pendiente de revisión"
                    )
                    resultado["ubicacion"] = bi.extraer_ubicacion(texto)
                    resultado["place_id"] = ""
                    resultado["nota_geocodificacion"] = ""
                    if (
                        google_key
                        and resultado["ubicacion"]
                        and es_fuente_revisable
                        and geocodificaciones < limite_geo
                    ):
                        geocodificaciones += 1
                        try:
                            resultado["place_id"] = bi.geocodificar_ubicacion(
                                resultado["ubicacion"], "", google_key
                            ) or ""
                            if not resultado["place_id"]:
                                resultado["nota_geocodificacion"] = (
                                    "Google no confirmó un punto preciso; verificá la búsqueda textual en el mapa."
                                )
                        except RuntimeError as exc:
                            app.logger.warning("%s", exc)
                            resultado["nota_geocodificacion"] = (
                                "No se pudo validar el pin con Google Geocoding."
                            )
                    elif resultado["ubicacion"] and not google_key:
                        resultado["nota_geocodificacion"] = (
                            "Google Geocoding no está configurado; verificá el pin manualmente."
                        )
                    elif (
                        resultado["ubicacion"]
                        and es_fuente_revisable
                        and geocodificaciones >= limite_geo
                    ):
                        resultado["nota_geocodificacion"] = (
                            "Se alcanzó el límite de geocodificaciones de esta búsqueda."
                        )
                    elif resultado["ubicacion"] and not es_fuente_revisable:
                        resultado["nota_geocodificacion"] = (
                            "Fuente sin clasificar; verificá la ubicación y el origen manualmente."
                        )

                    if resultado["ubicacion"]:
                        mapa_query = ", ".join(
                            parte
                            for parte in (
                                resultado["ubicacion"],
                                "Provincia de Buenos Aires",
                                "Argentina",
                            )
                            if parte
                        )
                        parametros = {"api": "1", "query": mapa_query}
                        if resultado["place_id"]:
                            parametros["query_place_id"] = resultado["place_id"]
                        resultado["mapa_url"] = (
                            "https://www.google.com/maps/search/?"
                            + urlencode(parametros)
                        )
                    else:
                        resultado["mapa_url"] = ""

    return render_template_string(
        """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><title>Búsqueda web · Observatorio de Ingeniería en Territorio</title>
<style>body{font:15px/1.5 Arial,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#263c3c}
a{color:#087f72}form,.resultado{background:#f2f8f6;padding:1rem;margin:1rem 0;border-radius:8px}
input{width:min(650px,95%);padding:.7rem;font:inherit}button{padding:.7rem 1rem;font:inherit;background:#087f72;color:white;border:0;border-radius:6px;cursor:pointer}
.error{color:#a22}.muted{color:#607a7c;font-size:.9rem}.resultado h2{font-size:1.05rem;margin:.2rem 0}.meta{font-size:.86rem;color:#526664}
</style></head><body>
<p><a href="/">← Volver al observatorio</a></p><h1>Buscar en toda la web</h1>
<p class="muted">Busca páginas indexadas por Brave en Argentina. Los resultados son indicios: verificá siempre el aviso original.</p>
<form method="post"><input type="hidden" name="csrf_token" value="{{ token }}">
<label for="consulta">Palabras clave</label><br>
<input id="consulta" name="consulta" maxlength="300" required value="{{ consulta }}"
placeholder="Ej.: licitación obra pública ingeniería">
<button type="submit">Buscar</button></form>
{% if error %}<p class="error" role="alert">{{ error }}</p>{% endif %}
{% if resultados %}<h2>{{ resultados|length }} resultados</h2>
{% for item in resultados %}<article class="resultado">
<h2><a href="{{ item.url }}" target="_blank" rel="noopener noreferrer">{{ item.titulo or item.url }}</a></h2>
<p>{{ item.descripcion }}</p><p class="meta">{{ item.dominio }} · {{ item.tipo_fuente }} · {{ item.estado }}</p>
{% if item.palabras_clave %}<p class="meta">Coincidencias: {{ item.palabras_clave|join(", ") }}</p>{% endif %}
{% if item.ubicacion %}<p><strong>Ubicación detectada:</strong> {{ item.ubicacion }}
{% if item.mapa_url %} · <a href="{{ item.mapa_url }}" target="_blank" rel="noopener noreferrer">Abrir en Google Maps</a>{% endif %}
</p>{% if item.nota_geocodificacion %}<p class="meta">{{ item.nota_geocodificacion }}</p>{% endif %}
{% else %}<p class="meta">Ubicación precisa pendiente de identificar en la publicación.</p>{% endif %}
</article>{% endfor %}
{% elif busqueda_realizada and not error %}<p>No se encontraron resultados.</p>
{% endif %}
</body></html>""",
        token=csrf_token(),
        consulta=consulta,
        error=error,
        resultados=resultados,
        busqueda_realizada=request.method == "POST",
    )


@app.route("/buscar")
@require_roles("admin", "analista")
def buscar():
    global _running
    with _lock:
        if _running:
            return "<p>Ya hay una búsqueda en curso. <a href='/'>Volver</a></p>"
        _running = True

    try:
        fuentes = cargar_fuentes()
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        with _lock:
            _running = False
        return Response(f"No se pudieron cargar las fuentes: {exc}", 500)

    def correr():
        global _running
        try:
            bi.main(fuentes=fuentes, output_dir=DATA_DIR)
        except Exception as e:
            print("ERROR en main():", e, flush=True)
        finally:
            with _lock:
                _running = False

    threading.Thread(target=correr, daemon=True).start()
    return (
        "<h1>Buscando…</h1>"
        "<meta http-equiv='refresh' content='8; url=/'>"
        "<p>Esto puede tardar uno o dos minutos. La página se actualiza sola. "
        "<a href='/'>Refrescar ahora</a></p>"
    )


@app.route("/api/estados", methods=["GET", "POST"])
@require_roles("admin", "analista", "lector")
def estados_api():
    if request.method == "POST":
        if g.user["role"] not in {"admin", "analista"}:
            return jsonify({"ok": False, "error": "Tu rol solo permite consultar."}), 403
        validar_csrf()
        try:
            respuesta = requests.post(
                GOOGLE_SCRIPT_URL,
                data=request.form.to_dict(),
                timeout=20,
            )
        except requests.RequestException as exc:
            app.logger.exception("No se pudo contactar Google Apps Script")
            return jsonify({"ok": False, "error": str(exc)}), 502
    else:
        try:
            respuesta = requests.get(
                GOOGLE_SCRIPT_URL,
                params=request.args,
                timeout=20,
            )
        except requests.RequestException as exc:
            app.logger.exception("No se pudo consultar Google Apps Script")
            return jsonify({"ok": False, "error": str(exc)}), 502

    try:
        respuesta.raise_for_status()
        payload = respuesta.json()
    except (requests.RequestException, ValueError) as exc:
        app.logger.error("Respuesta inválida de Google Apps Script: %s", exc)
        return jsonify({"ok": False, "error": "Google Apps Script devolvió una respuesta inválida."}), 502
    return jsonify(payload)


def _sincronizar_casos_detectados():
    if _running:
        return
    rutas = sorted(DATA_DIR.glob("resultados_*.csv"))
    if not rutas:
        return
    with database() as connection:
        sincronizados = {
            fila["nombre"]: (fila["mtime_ns"], fila["size_bytes"])
            for fila in connection.execute(
                "SELECT nombre, mtime_ns, size_bytes FROM fiscalizacion_sync_files"
            ).fetchall()
        }
        for ruta in rutas:
            if not backup_utils.REPORT_CSV_RE.fullmatch(ruta.name):
                continue
            stat_antes = ruta.stat()
            if sincronizados.get(ruta.name) == (stat_antes.st_mtime_ns, stat_antes.st_size):
                continue
            if stat_antes.st_size > 16 * 1024 * 1024:
                raise ValueError(f"El reporte {ruta.name} supera el tamaño permitido.")
            contenido = ruta.read_bytes()
            stat_despues = ruta.stat()
            if (
                len(contenido) != stat_antes.st_size
                or stat_despues.st_mtime_ns != stat_antes.st_mtime_ns
                or stat_despues.st_size != stat_antes.st_size
            ):
                continue
            texto = contenido.decode("utf-8-sig")
            lector = csv.DictReader(io.StringIO(texto, newline=""))
            requeridas = {
                "fecha_consulta",
                "partido",
                "aviso",
                "palabras",
                "enlace",
            }
            if not requeridas.issubset(lector.fieldnames or []):
                raise ValueError(f"El reporte {ruta.name} tiene columnas inválidas.")
            for fila in lector:
                partido = (fila.get("partido") or "").strip()
                aviso = (fila.get("aviso") or "").strip()
                if not partido or not aviso:
                    continue
                fecha = (fila.get("fecha_consulta") or "").strip()
                if fecha:
                    date.fromisoformat(fecha[:10])
                enlace = (fila.get("enlace") or "").strip()
                if enlace:
                    enlace = validar_url(enlace)
                case_id = hashlib.md5(
                    f"{partido}|{aviso[:80]}".encode("utf-8")
                ).hexdigest()[:12]
                connection.execute(
                    """INSERT INTO fiscalizacion_cases (
                        case_id, partido, aviso, palabras, enlace, ubicacion,
                        place_id, fecha_deteccion
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(case_id) DO UPDATE SET
                        partido = excluded.partido,
                        aviso = excluded.aviso,
                        palabras = excluded.palabras,
                        enlace = excluded.enlace,
                        ubicacion = excluded.ubicacion,
                        place_id = excluded.place_id,
                        fecha_deteccion = excluded.fecha_deteccion""",
                    (
                        case_id,
                        partido[:120],
                        aviso[:2000],
                        (fila.get("palabras") or "").strip()[:1000],
                        enlace[:2048],
                        (fila.get("ubicacion_obra_servicio") or "").strip()[:500],
                        (fila.get("google_maps_place_id") or "").strip()[:256],
                        fecha[:10],
                    ),
                )
            connection.execute(
                """INSERT INTO fiscalizacion_sync_files (nombre, mtime_ns, size_bytes)
                   VALUES (?, ?, ?)
                   ON CONFLICT(nombre) DO UPDATE SET
                       mtime_ns = excluded.mtime_ns,
                       size_bytes = excluded.size_bytes""",
                (ruta.name, stat_antes.st_mtime_ns, stat_antes.st_size),
            )


def _url_mapa_caso(caso):
    if not caso["ubicacion"] and not caso["place_id"]:
        return ""
    consulta = (
        f"{caso['ubicacion']}, {caso['partido']}, Buenos Aires, Argentina"
        if caso["ubicacion"]
        else f"place_id:{caso['place_id']}"
    )
    parametros = {"api": "1", "query": consulta}
    if caso["place_id"]:
        parametros["query_place_id"] = caso["place_id"]
    return "https://www.google.com/maps/search/?" + urlencode(parametros)


def _casos_filtrados(args):
    estado = args.get("estado", "").strip()
    prioridad = args.get("prioridad", "").strip()
    consulta = args.get("q", "").strip()[:200].casefold()
    if estado and estado not in CASE_STATUSES:
        abort(400, description="El estado de fiscalización no es válido.")
    if prioridad and prioridad not in CASE_PRIORITIES:
        abort(400, description="La prioridad de fiscalización no es válida.")
    with database() as connection:
        casos = [
            dict(fila)
            for fila in connection.execute(
                """SELECT * FROM fiscalizacion_cases
                   ORDER BY CASE prioridad
                       WHEN 'Urgente' THEN 0 WHEN 'Alta' THEN 1 ELSE 2 END,
                       actualizado_en DESC, partido COLLATE NOCASE"""
            ).fetchall()
        ]
    filtrados = [
        caso
        for caso in casos
        if (not estado or caso["estado"] == estado)
        and (not prioridad or caso["prioridad"] == prioridad)
        and (
            not consulta
            or consulta
            in " ".join(
                str(caso[campo] or "")
                for campo in (
                    "expediente",
                    "partido",
                    "aviso",
                    "ubicacion",
                    "responsable",
                )
            ).casefold()
        )
    ]
    for caso in filtrados:
        caso["mapa_url"] = _url_mapa_caso(caso)
    return filtrados


def _excel_columna(numero):
    columna = ""
    while numero:
        numero, resto = divmod(numero - 1, 26)
        columna = chr(65 + resto) + columna
    return columna


def _crear_xlsx(casos):
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package_rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    content_ns = "http://schemas.openxmlformats.org/package/2006/content-types"
    ET.register_namespace("", ns)
    ET.register_namespace("r", rel_ns)

    columnas = (
        ("Expediente", "expediente"),
        ("Fecha de detección", "fecha_deteccion"),
        ("Partido", "partido"),
        ("Obra / servicio detectado", "aviso"),
        ("Palabras clave", "palabras"),
        ("Estado", "estado"),
        ("Prioridad", "prioridad"),
        ("Responsable", "responsable"),
        ("Próxima acción", "proxima_accion"),
        ("Fecha próxima acción", "fecha_proxima_accion"),
        ("Ubicación de la obra / servicio", "ubicacion"),
        ("Mapa de la obra / servicio", "mapa_url"),
        ("URL de origen", "enlace"),
        ("Último seguimiento", "ultimo_seguimiento"),
        ("Actualizado", "actualizado_en"),
    )
    hoja = ET.Element(f"{{{ns}}}worksheet")
    datos = ET.SubElement(hoja, f"{{{ns}}}sheetData")
    filas = [[etiqueta for etiqueta, _ in columnas]]
    filas.extend(
        [[str(caso.get(campo, "") or "") for _, campo in columnas] for caso in casos]
    )
    for numero_fila, valores in enumerate(filas, start=1):
        fila_xml = ET.SubElement(
            datos, f"{{{ns}}}row", {"r": str(numero_fila)}
        )
        for numero_columna, valor in enumerate(valores, start=1):
            celda = ET.SubElement(
                fila_xml,
                f"{{{ns}}}c",
                {"r": f"{_excel_columna(numero_columna)}{numero_fila}", "t": "inlineStr"},
            )
            texto = ET.SubElement(
                ET.SubElement(celda, f"{{{ns}}}is"), f"{{{ns}}}t"
            )
            valor_texto = str(valor)
            if valor_texto != valor_texto.strip():
                texto.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            texto.text = valor_texto

    libro = ET.Element(f"{{{ns}}}workbook")
    hojas = ET.SubElement(libro, f"{{{ns}}}sheets")
    ET.SubElement(
        hojas,
        f"{{{ns}}}sheet",
        {"name": "Fiscalización", "sheetId": "1", f"{{{rel_ns}}}id": "rId1"},
    )
    package_rels = ET.Element(f"{{{package_rel_ns}}}Relationships")
    ET.SubElement(
        package_rels,
        f"{{{package_rel_ns}}}Relationship",
        {
            "Id": "rId1",
            "Type": f"{rel_ns}/officeDocument",
            "Target": "xl/workbook.xml",
        },
    )
    libro_rels = ET.Element(f"{{{package_rel_ns}}}Relationships")
    ET.SubElement(
        libro_rels,
        f"{{{package_rel_ns}}}Relationship",
        {
            "Id": "rId1",
            "Type": f"{rel_ns}/worksheet",
            "Target": "worksheets/sheet1.xml",
        },
    )
    tipos = ET.Element(f"{{{content_ns}}}Types")
    ET.SubElement(
        tipos,
        f"{{{content_ns}}}Default",
        {
            "Extension": "rels",
            "ContentType": "application/vnd.openxmlformats-package.relationships+xml",
        },
    )
    ET.SubElement(
        tipos,
        f"{{{content_ns}}}Default",
        {"Extension": "xml", "ContentType": "application/xml"},
    )
    for parte, tipo in (
        (
            "/xl/workbook.xml",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
        ),
        (
            "/xl/worksheets/sheet1.xml",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml",
        ),
    ):
        ET.SubElement(
            tipos,
            f"{{{content_ns}}}Override",
            {"PartName": parte, "ContentType": tipo},
        )

    salida = io.BytesIO()
    with zipfile.ZipFile(salida, "w", compression=zipfile.ZIP_DEFLATED) as archivo:
        archivo.writestr(
            "[Content_Types].xml",
            ET.tostring(tipos, encoding="utf-8", xml_declaration=True),
        )
        archivo.writestr(
            "_rels/.rels",
            ET.tostring(package_rels, encoding="utf-8", xml_declaration=True),
        )
        archivo.writestr(
            "xl/workbook.xml",
            ET.tostring(libro, encoding="utf-8", xml_declaration=True),
        )
        archivo.writestr(
            "xl/_rels/workbook.xml.rels",
            ET.tostring(libro_rels, encoding="utf-8", xml_declaration=True),
        )
        archivo.writestr(
            "xl/worksheets/sheet1.xml",
            ET.tostring(hoja, encoding="utf-8", xml_declaration=True),
        )
    return salida.getvalue()


FISCALIZACION_LISTA = """<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fiscalización · Observatorio</title><style>
body{margin:0;background:#f4f8f6;color:#243537;font:15px Arial,sans-serif}
header{background:#193f42;color:#fff;padding:14px 24px;border-bottom:4px solid #12a68d;display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
header a{color:#d8f3eb}main{max-width:1400px;margin:24px auto;padding:0 20px}
a{color:#087f72}h1{margin:0}p{color:#607270}.panel{background:#fff;border:1px solid #dce8e3;border-radius:12px;padding:18px;margin:16px 0}
.row{display:flex;gap:10px;align-items:end;flex-wrap:wrap}.row label{display:grid;gap:5px;font-size:12px;font-weight:700}
input,select,textarea,button{font:inherit;border:1px solid #cbd9d4;border-radius:7px;padding:9px 11px;background:#fff}
button{background:#087f72;color:#fff;border:0;font-weight:700;cursor:pointer}button.secondary{background:#fff;color:#193f42;border:1px solid #cbd9d4}
table{width:100%;border-collapse:collapse;min-width:950px}th,td{text-align:left;padding:11px 12px;border-bottom:1px solid #e8efeb;vertical-align:top}
th{font-size:11px;text-transform:uppercase;color:#71817e;background:#f7faf8}td small{display:block;color:#637572;margin-top:4px}
.table{overflow:auto}.badge{display:inline-block;padding:4px 8px;border-radius:20px;background:#e7f5eb;color:#24704d;font-size:12px;font-weight:700}
.urgent{background:#fff2d6;color:#9a5a08}.muted{color:#6b7c7b;font-size:12px}.add{margin-left:auto}
details summary{cursor:pointer;color:#087f72;font-weight:700}details form{margin-top:16px}.form-grid{display:grid;grid-template-columns:repeat(2,minmax(180px,1fr));gap:12px}
.form-grid label{display:grid;gap:5px;font-size:12px;font-weight:700}.form-grid .wide{grid-column:1/-1}
.account{display:flex;align-items:center;gap:10px;font-size:12px}.account form{margin:0}.account button{padding:6px 9px}
@media(max-width:600px){header{padding:15px}main{padding:0 12px}.form-grid{grid-template-columns:1fr}}
</style></head><body>
<header><div><strong>Observatorio de Ingeniería en Territorio</strong> · <a href="/">Avisos</a> · Fiscalización</div>
<div class="account">{{ usuario.username }} ({{ usuario.role }})<form method="post" action="{{ url_for('logout') }}"><input type="hidden" name="csrf_token" value="{{ token }}"><button class="secondary" type="submit">Salir</button></form></div></header>
<main><div class="row"><div><h1>Fiscalización</h1><p>Casos detectados y cargados manualmente; seguimiento compartido entre usuarios.</p></div>
<a class="add" href="{{ url_for('fiscalizacion_exportar', q=q, estado=estado_filtro, prioridad=prioridad_filtro) }}"><button type="button">Exportar a Excel (.xlsx)</button></a></div>
<section class="panel"><form method="get" class="row">
<label>Buscar<input name="q" value="{{ q }}" placeholder="Obra, expediente, partido o responsable"></label>
<label>Estado<select name="estado"><option value="">Todos</option>{% for opcion in estados %}<option value="{{ opcion }}" {{ "selected" if estado_filtro == opcion else "" }}>{{ opcion }}</option>{% endfor %}</select></label>
<label>Prioridad<select name="prioridad"><option value="">Todas</option>{% for opcion in prioridades %}<option value="{{ opcion }}" {{ "selected" if prioridad_filtro == opcion else "" }}>{{ opcion }}</option>{% endfor %}</select></label>
<button type="submit">Filtrar</button><a href="{{ url_for('fiscalizacion') }}"><button class="secondary" type="button">Limpiar</button></a>
</form></section>
{% if puede_editar %}<section class="panel"><details><summary>+ Agregar caso manual</summary>
<form method="post" action="{{ url_for('fiscalizacion_nuevo') }}" class="form-grid">
<input type="hidden" name="csrf_token" value="{{ token }}">
<label>Partido / localidad<input name="partido" maxlength="120" required></label>
<label>Expediente<input name="expediente" maxlength="120"></label>
<label class="wide">Obra, servicio o contrato<input name="aviso" maxlength="2000" required></label>
<label>Ubicación de la obra o servicio<input name="ubicacion" maxlength="500"></label>
<label>URL de origen<input name="enlace" type="url" maxlength="2048" placeholder="https://..."></label>
<div class="wide"><button type="submit">Crear caso</button></div></form></details></section>{% endif %}
<section class="panel"><p><strong>{{ casos|length }}</strong> caso(s) encontrados. {% if not puede_editar %}<span class="muted">Tu perfil permite consultar; solo administradores y analistas pueden modificar.</span>{% endif %}</p>
<div class="table"><table><thead><tr><th>Expediente</th><th>Obra / servicio</th><th>Localidad</th><th>Estado</th><th>Prioridad</th><th>Responsable</th><th>Próxima acción</th><th>Seguimiento</th></tr></thead><tbody>
{% for caso in casos %}<tr><td>{{ caso.expediente or "Sin asignar" }}<small>Detectado: {{ caso.fecha_deteccion or "manual" }}</small></td>
<td><a href="{{ url_for('fiscalizacion_detalle', case_id=caso.case_id) }}">{{ caso.aviso }}</a>{% if caso.enlace %}<small><a href="{{ caso.enlace }}" target="_blank" rel="noopener noreferrer">Abrir publicación original ↗</a></small>{% endif %}</td>
<td>{{ caso.ubicacion or caso.partido }}<small>{{ caso.partido }}</small>{% if caso.mapa_url %}<small><a href="{{ caso.mapa_url }}" target="_blank" rel="noopener noreferrer">Abrir en Google Maps ↗</a></small>{% endif %}</td><td>{{ caso.estado }}</td>
<td><span class="badge {{ 'urgent' if caso.prioridad == 'Urgente' else '' }}">{{ caso.prioridad }}</span></td>
<td>{{ caso.responsable or "Sin asignar" }}</td><td>{{ caso.proxima_accion or "—" }}{% if caso.fecha_proxima_accion %}<small>{{ caso.fecha_proxima_accion }}</small>{% endif %}</td>
<td>{{ caso.ultimo_seguimiento or "Sin notas" }}<small>Actualizado: {{ caso.actualizado_en }}</small></td></tr>
{% else %}<tr><td colspan="8">Todavía no hay casos. Ejecutá una búsqueda o agregá uno manualmente.</td></tr>{% endfor %}
</tbody></table></div></section></main></body></html>"""


@app.route("/fiscalizacion")
@require_roles("admin", "analista", "lector")
def fiscalizacion():
    try:
        _sincronizar_casos_detectados()
    except (OSError, ValueError, csv.Error) as exc:
        app.logger.exception("No se pudieron sincronizar los casos detectados")
        return Response(
            "<p>No se pudieron cargar los casos de fiscalización: "
            f"{html.escape(str(exc))}</p>",
            status=500,
            mimetype="text/html",
        )
    casos = _casos_filtrados(request.args)
    return render_template_string(
        FISCALIZACION_LISTA,
        casos=casos,
        estados=CASE_STATUSES,
        prioridades=CASE_PRIORITIES,
        estado_filtro=request.args.get("estado", ""),
        prioridad_filtro=request.args.get("prioridad", ""),
        q=request.args.get("q", ""),
        puede_editar=g.user["role"] in {"admin", "analista"},
        token=csrf_token(),
        usuario=g.user,
    )


@app.route("/fiscalizacion/exportar.xlsx")
@require_roles("admin", "analista", "lector")
def fiscalizacion_exportar():
    try:
        _sincronizar_casos_detectados()
    except (OSError, ValueError, csv.Error) as exc:
        app.logger.exception("No se pudieron sincronizar los casos para exportar")
        return Response(
            "<p>No se pudo generar el Excel: "
            f"{html.escape(str(exc))}</p>",
            status=500,
            mimetype="text/html",
        )
    contenido = _crear_xlsx(_casos_filtrados(request.args))
    archivo = io.BytesIO(contenido)
    nombre = f"fiscalizacion_{date.today().isoformat()}.xlsx"
    return send_file(
        archivo,
        as_attachment=True,
        download_name=nombre,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


FISCALIZACION_NUEVO = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Agregar caso</title></head>
<body><main><h1>Agregar caso manual</h1>{% if error %}<p role="alert">{{ error }}</p>{% endif %}
<form method="post"><input type="hidden" name="csrf_token" value="{{ token }}">
<label>Partido / localidad <input name="partido" maxlength="120" required value="{{ datos.get('partido','') }}"></label><br>
<label>Expediente <input name="expediente" maxlength="120" value="{{ datos.get('expediente','') }}"></label><br>
<label>Obra / servicio <input name="aviso" maxlength="2000" required value="{{ datos.get('aviso','') }}"></label><br>
<label>Ubicación de la obra / servicio <input name="ubicacion" maxlength="500" value="{{ datos.get('ubicacion','') }}"></label><br>
<label>URL de origen <input name="enlace" type="url" maxlength="2048" value="{{ datos.get('enlace','') }}"></label><br>
<button type="submit">Crear caso</button> <a href="{{ url_for('fiscalizacion') }}">Cancelar</a></form></main></body></html>"""


@app.route("/fiscalizacion/nuevo", methods=["POST"])
@require_roles("admin", "analista")
def fiscalizacion_nuevo():
    validar_csrf()
    datos = {
        campo: request.form.get(campo, "").strip()
        for campo in ("partido", "expediente", "aviso", "ubicacion", "enlace")
    }
    try:
        if not datos["partido"] or len(datos["partido"]) > 120:
            raise ValueError("Indicá un partido o localidad de hasta 120 caracteres.")
        if not datos["aviso"] or len(datos["aviso"]) > 2000:
            raise ValueError("Indicá una obra o servicio de hasta 2000 caracteres.")
        if len(datos["expediente"]) > 120 or len(datos["ubicacion"]) > 500:
            raise ValueError("El expediente o la ubicación superan el largo permitido.")
        if datos["enlace"]:
            datos["enlace"] = validar_url(datos["enlace"])
        case_id = f"m-{secrets.token_hex(8)}"
        with database() as connection:
            connection.execute(
                """INSERT INTO fiscalizacion_cases (
                    case_id, source_type, expediente, partido, aviso, enlace, ubicacion
                ) VALUES (?, 'manual', ?, ?, ?, ?, ?)""",
                (
                    case_id,
                    datos["expediente"],
                    datos["partido"],
                    datos["aviso"],
                    datos["enlace"],
                    datos["ubicacion"],
                ),
            )
            connection.execute(
                """INSERT INTO fiscalizacion_historial (
                    case_id, user_id, usuario, estado, prioridad, nota
                ) VALUES (?, ?, ?, 'Iniciada', 'Normal', ?)""",
                (
                    case_id,
                    g.user["id"],
                    g.user["username"],
                    "Caso manual creado.",
                ),
            )
    except ValueError as exc:
        return (
            render_template_string(
                FISCALIZACION_NUEVO,
                error=str(exc),
                datos=datos,
                token=csrf_token(),
            ),
            400,
        )
    return redirect(url_for("fiscalizacion_detalle", case_id=case_id))


FISCALIZACION_DETALLE = """<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Seguimiento de caso</title><style>
body{margin:0;background:#f4f8f6;color:#243537;font:15px Arial,sans-serif}main{max-width:980px;margin:24px auto;padding:0 18px}
header{background:#193f42;color:#fff;padding:14px 24px;border-bottom:4px solid #12a68d;display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
header a{color:#d8f3eb}.account{display:flex;align-items:center;gap:10px;font-size:12px}.account form{margin:0}
.panel{background:#fff;border:1px solid #dce8e3;border-radius:12px;padding:20px;margin:16px 0}
label{display:grid;gap:5px;font-size:12px;font-weight:700}input,select,textarea,button{font:inherit;border:1px solid #cbd9d4;border-radius:7px;padding:9px 11px;background:#fff}
button{background:#087f72;color:#fff;border:0;font-weight:700;cursor:pointer}.account button{padding:6px 9px}.grid{display:grid;grid-template-columns:repeat(2,minmax(180px,1fr));gap:14px}.wide{grid-column:1/-1}
small,.muted{color:#637572}.log{border-top:1px solid #e8efeb;padding:12px 0}.error{color:#a12727}
@media(max-width:600px){.grid{grid-template-columns:1fr}.wide{grid-column:auto}}
</style></head><body><header><div><strong>Observatorio de Ingeniería en Territorio</strong> · <a href="{{ url_for('fiscalizacion') }}">Fiscalización</a></div>
<div class="account">{{ usuario.username }} ({{ usuario.role }})<form method="post" action="{{ url_for('logout') }}"><input type="hidden" name="csrf_token" value="{{ token }}"><button type="submit">Salir</button></form></div></header>
<main><p><a href="{{ url_for('fiscalizacion') }}">← Volver a Fiscalización</a></p>
<h1>{{ caso.aviso }}</h1><p>{{ caso.partido }}{% if caso.ubicacion %} · {{ caso.ubicacion }}{% endif %}</p>
{% if caso.enlace %}<p><a href="{{ caso.enlace }}" target="_blank" rel="noopener noreferrer">Abrir publicación original ↗</a></p>{% endif %}
{% if caso.mapa_url %}<p><a href="{{ caso.mapa_url }}" target="_blank" rel="noopener noreferrer">Buscar ubicación de la obra en Google Maps ↗</a></p>{% endif %}
{% if error %}<p class="error" role="alert">{{ error }}</p>{% endif %}
<section class="panel"><h2>Datos y seguimiento</h2>
{% if puede_editar %}<form method="post"><input type="hidden" name="csrf_token" value="{{ token }}"><div class="grid">
<label>Expediente<input name="expediente" maxlength="120" value="{{ caso.expediente }}"></label>
<label>Estado<select name="estado">{% for opcion in estados %}<option {{ "selected" if caso.estado == opcion else "" }}>{{ opcion }}</option>{% endfor %}</select></label>
<label>Prioridad<select name="prioridad">{% for opcion in prioridades %}<option {{ "selected" if caso.prioridad == opcion else "" }}>{{ opcion }}</option>{% endfor %}</select></label>
<label>Responsable<select name="responsable"><option value="">Sin asignar</option>{% for usuario in usuarios %}<option value="{{ usuario.username }}" {{ "selected" if caso.responsable == usuario.username else "" }}>{{ usuario.username }}</option>{% endfor %}</select></label>
<label class="wide">Próxima acción<input name="proxima_accion" maxlength="500" value="{{ caso.proxima_accion }}"></label>
<label>Fecha próxima acción<input name="fecha_proxima_accion" type="date" value="{{ caso.fecha_proxima_accion }}"></label>
<label class="wide">Nota de seguimiento<textarea name="nota" maxlength="2000" rows="4" placeholder="Registrá avances, gestiones o documentación pendiente."></textarea></label>
<div class="wide"><button type="submit">Guardar seguimiento</button></div></div></form>
{% else %}<p><strong>Expediente:</strong> {{ caso.expediente or "Sin asignar" }}</p><p><strong>Estado:</strong> {{ caso.estado }} · <strong>Prioridad:</strong> {{ caso.prioridad }}</p>
<p><strong>Responsable:</strong> {{ caso.responsable or "Sin asignar" }}</p><p><strong>Próxima acción:</strong> {{ caso.proxima_accion or "—" }}</p>
{% endif %}</section>
<section class="panel"><h2>Historial de seguimiento</h2>{% for entrada in historial %}
<div class="log"><strong>{{ entrada.usuario }}</strong> · {{ entrada.creado_en }}<p>{{ entrada.nota }}</p>
{% if entrada.proxima_accion %}<small>Próxima acción: {{ entrada.proxima_accion }}{% if entrada.fecha_proxima_accion %} · {{ entrada.fecha_proxima_accion }}{% endif %}</small>{% endif %}
<small>{{ entrada.estado }} · Prioridad {{ entrada.prioridad }}</small></div>
{% else %}<p class="muted">Sin movimientos registrados.</p>{% endfor %}</section></main></body></html>"""


@app.route("/fiscalizacion/<case_id>", methods=["GET", "POST"])
@require_roles("admin", "analista", "lector")
def fiscalizacion_detalle(case_id):
    error = ""
    if request.method == "POST":
        if g.user["role"] not in {"admin", "analista"}:
            abort(403)
        validar_csrf()
    with database() as connection:
        caso_row = connection.execute(
            "SELECT * FROM fiscalizacion_cases WHERE case_id = ?", (case_id,)
        ).fetchone()
        if caso_row is None:
            abort(404)
        caso = dict(caso_row)
        caso["mapa_url"] = _url_mapa_caso(caso)
        if request.method == "POST":
            estado = request.form.get("estado", "")
            prioridad = request.form.get("prioridad", "")
            expediente = request.form.get("expediente", "").strip()
            responsable = request.form.get("responsable", "").strip()
            proxima_accion = request.form.get("proxima_accion", "").strip()
            fecha_proxima = request.form.get("fecha_proxima_accion", "").strip()
            nota = request.form.get("nota", "").strip()
            usuarios = {
                row["username"]
                for row in connection.execute(
                    "SELECT username FROM users WHERE active = 1"
                ).fetchall()
            }
            if estado not in CASE_STATUSES or prioridad not in CASE_PRIORITIES:
                error = "El estado o la prioridad seleccionados no son válidos."
            elif responsable and responsable not in usuarios:
                error = "El responsable seleccionado no está activo."
            elif len(expediente) > 120 or len(proxima_accion) > 500 or len(nota) > 2000:
                error = "Uno de los campos supera el largo permitido."
            elif fecha_proxima:
                try:
                    date.fromisoformat(fecha_proxima)
                except ValueError:
                    error = "La fecha de próxima acción no es válida."
            if not error:
                if not nota:
                    nota = (
                        f"Seguimiento actualizado: estado {estado}, "
                        f"prioridad {prioridad}."
                    )
                connection.execute(
                    """UPDATE fiscalizacion_cases SET expediente = ?, estado = ?,
                        prioridad = ?, responsable = ?, proxima_accion = ?,
                        fecha_proxima_accion = ?, ultimo_seguimiento = ?,
                        actualizado_en = CURRENT_TIMESTAMP
                        WHERE case_id = ?""",
                    (
                        expediente,
                        estado,
                        prioridad,
                        responsable,
                        proxima_accion,
                        fecha_proxima,
                        nota,
                        case_id,
                    ),
                )
                connection.execute(
                    """INSERT INTO fiscalizacion_historial (
                        case_id, user_id, usuario, estado, prioridad, nota,
                        proxima_accion, fecha_proxima_accion
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        case_id,
                        g.user["id"],
                        g.user["username"],
                        estado,
                        prioridad,
                        nota,
                        proxima_accion,
                        fecha_proxima,
                    ),
                )
                return redirect(url_for("fiscalizacion_detalle", case_id=case_id))
            caso.update(
                {
                    "estado": estado,
                    "prioridad": prioridad,
                    "expediente": expediente,
                    "responsable": responsable,
                    "proxima_accion": proxima_accion,
                    "fecha_proxima_accion": fecha_proxima,
                }
            )
        usuarios = connection.execute(
            "SELECT username FROM users WHERE active = 1 ORDER BY username COLLATE NOCASE"
        ).fetchall()
        historial = connection.execute(
            """SELECT usuario, estado, prioridad, nota, proxima_accion,
                      fecha_proxima_accion, creado_en
               FROM fiscalizacion_historial WHERE case_id = ?
               ORDER BY id DESC LIMIT 100""",
            (case_id,),
        ).fetchall()
    return render_template_string(
        FISCALIZACION_DETALLE,
        caso=caso,
        historial=historial,
        usuarios=usuarios,
        estados=CASE_STATUSES,
        prioridades=CASE_PRIORITIES,
        puede_editar=g.user["role"] in {"admin", "analista"},
        token=csrf_token(),
        error=error,
        usuario=g.user,
    )


def _fuentes_desde_respaldo(contenido):
    if len(contenido) > backup_utils.MAX_SOURCES_BYTES:
        raise ValueError("El archivo de fuentes supera el tamaño permitido.")
    try:
        fuentes = json.loads(contenido)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("El respaldo contiene fuentes.json inválido.") from exc
    if not isinstance(fuentes, list) or len(fuentes) > 5000:
        raise ValueError("El respaldo contiene una lista de fuentes inválida.")
    fuentes_limpias = []
    for fuente in fuentes:
        if not isinstance(fuente, dict):
            raise ValueError("Una fuente del respaldo tiene un formato inválido.")
        partido = fuente.get("partido")
        url = fuente.get("url")
        tipo = fuente.get("tipo", "boletin")
        if not isinstance(partido, str) or not partido.strip() or len(partido) > 120:
            raise ValueError("Una fuente del respaldo tiene un nombre inválido.")
        if (
            not isinstance(url, str)
            or not isinstance(tipo, str)
            or tipo not in {"boletin", "medio"}
        ):
            raise ValueError("Una fuente del respaldo tiene una URL o tipo inválido.")
        fuentes_limpias.append(
            {
                "partido": partido.strip(),
                "url": validar_url(url) if url else "",
                "tipo": tipo,
            }
        )
    return fuentes_limpias


def _filas_csv_respaldo(nombre, contenido):
    coincidencia = backup_utils.REPORT_CSV_RE.fullmatch(nombre)
    if not coincidencia or len(contenido) > 16 * 1024 * 1024:
        raise ValueError(f"El archivo {nombre} no es un CSV de reportes válido.")
    fecha = nombre.removeprefix("resultados_").removesuffix(".csv")
    try:
        date.fromisoformat(fecha)
        texto = contenido.decode("utf-8-sig")
        lector = csv.DictReader(io.StringIO(texto, newline=""))
        columnas = lector.fieldnames or []
        obligatorias = {"fecha_consulta", "partido", "aviso", "palabras", "enlace"}
        opcionales = {
            "ubicacion_obra_servicio",
            "google_maps_place_id",
            "latitud",
            "longitud",
        }
        if (
            len(columnas) != len(set(columnas))
            or not obligatorias.issubset(columnas)
            or set(columnas) - obligatorias - opcionales
        ):
            raise ValueError(f"El archivo {nombre} tiene columnas inesperadas.")

        filas = []
        for numero, fila in enumerate(lector, start=1):
            if numero > 20000 or None in fila:
                raise ValueError(f"El archivo {nombre} tiene demasiadas filas o columnas.")
            partido = fila.get("partido") or ""
            aviso = fila.get("aviso") or ""
            palabras = fila.get("palabras") or ""
            enlace = fila.get("enlace") or ""
            ubicacion = fila.get("ubicacion_obra_servicio") or ""
            place_id = fila.get("google_maps_place_id") or ""
            if (
                len(partido) > 120
                or len(aviso) > 4000
                or len(palabras) > 2000
                or len(ubicacion) > 500
                or len(place_id) > 200
            ):
                raise ValueError(f"El archivo {nombre} contiene un campo demasiado largo.")
            if enlace:
                enlace = validar_url(enlace)
            filas.append(
                {
                    "fecha_consulta": fecha,
                    "partido": partido,
                    "aviso": aviso,
                    "palabras": [palabra.strip() for palabra in palabras.split(",") if palabra.strip()],
                    "enlace": enlace,
                    "ubicacion_texto": ubicacion,
                    "place_id": place_id,
                    "lat": None,
                    "lng": None,
                }
            )
        return filas
    except (UnicodeDecodeError, csv.Error) as exc:
        raise ValueError(f"No se pudo leer el archivo {nombre}.") from exc


def _casos_desde_respaldo(contenido_db):
    with tempfile.TemporaryDirectory(
        prefix=".leer-casos-respaldo-", dir=DATA_DIR
    ) as temporal:
        ruta_db = Path(temporal) / "respaldo.sqlite3"
        ruta_db.write_bytes(contenido_db)
        uri = f"{ruta_db.resolve().as_uri()}?mode=ro"
        try:
            origen = sqlite3.connect(uri, uri=True)
            origen.row_factory = sqlite3.Row
            tablas = {
                fila["name"]
                for fila in origen.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if "fiscalizacion_cases" not in tablas:
                origen.close()
                return [], []
            campos_casos = {
                fila["name"]
                for fila in origen.execute("PRAGMA table_info(fiscalizacion_cases)")
            }
            requeridos_casos = {
                "case_id",
                "source_type",
                "expediente",
                "partido",
                "aviso",
                "palabras",
                "enlace",
                "ubicacion",
                "place_id",
                "fecha_deteccion",
                "estado",
                "prioridad",
                "responsable",
                "proxima_accion",
                "fecha_proxima_accion",
                "ultimo_seguimiento",
                "creado_en",
                "actualizado_en",
            }
            if not requeridos_casos.issubset(campos_casos):
                raise ValueError("El respaldo contiene casos de fiscalización incompletos.")
            casos = []
            for fila in origen.execute(
                """SELECT case_id, source_type, expediente, partido, aviso, palabras,
                          enlace, ubicacion, place_id, fecha_deteccion, estado,
                          prioridad, responsable, proxima_accion, fecha_proxima_accion,
                          ultimo_seguimiento, creado_en, actualizado_en
                   FROM fiscalizacion_cases"""
            ):
                caso = dict(fila)
                for campo in (
                    "case_id",
                    "source_type",
                    "expediente",
                    "partido",
                    "aviso",
                    "palabras",
                    "enlace",
                    "ubicacion",
                    "place_id",
                    "fecha_deteccion",
                    "estado",
                    "prioridad",
                    "responsable",
                    "proxima_accion",
                    "fecha_proxima_accion",
                    "ultimo_seguimiento",
                    "creado_en",
                    "actualizado_en",
                ):
                    if caso[campo] is None:
                        caso[campo] = ""
                    elif not isinstance(caso[campo], str):
                        caso[campo] = str(caso[campo])
                if not re.fullmatch(r"(?:[a-f0-9]{12}|m-[a-f0-9]{16})", caso["case_id"] or ""):
                    raise ValueError("El respaldo contiene un identificador de caso inválido.")
                if (
                    caso["source_type"] not in {"detectado", "manual"}
                    or caso["estado"] not in CASE_STATUSES
                    or caso["prioridad"] not in CASE_PRIORITIES
                    or not caso["partido"]
                    or not caso["aviso"]
                    or len(caso["partido"]) > 120
                    or len(caso["aviso"]) > 2000
                    or len(caso["expediente"]) > 120
                    or len(caso["palabras"]) > 1000
                    or len(caso["enlace"]) > 2048
                    or len(caso["ubicacion"]) > 500
                    or len(caso["place_id"]) > 256
                    or len(caso["responsable"]) > 40
                    or len(caso["proxima_accion"]) > 500
                    or len(caso["fecha_deteccion"]) > 10
                    or len(caso["fecha_proxima_accion"]) > 10
                    or len(caso["ultimo_seguimiento"]) > 2000
                ):
                    raise ValueError("El respaldo contiene datos de un caso inválidos.")
                if caso["enlace"]:
                    caso["enlace"] = validar_url(caso["enlace"])
                for campo_fecha in ("fecha_deteccion", "fecha_proxima_accion"):
                    if caso[campo_fecha]:
                        date.fromisoformat(caso[campo_fecha])
                casos.append(caso)
            historial = []
            if "fiscalizacion_historial" in tablas:
                campos_historial = {
                    fila["name"]
                    for fila in origen.execute("PRAGMA table_info(fiscalizacion_historial)")
                }
                requeridos_historial = {
                    "case_id",
                    "user_id",
                    "usuario",
                    "estado",
                    "prioridad",
                    "nota",
                    "proxima_accion",
                    "fecha_proxima_accion",
                    "creado_en",
                }
                if not requeridos_historial.issubset(campos_historial):
                    raise ValueError("El respaldo contiene un historial incompleto.")
                ids_casos = {caso["case_id"] for caso in casos}
                for fila in origen.execute(
                    """SELECT case_id, user_id, usuario, estado, prioridad, nota,
                              proxima_accion, fecha_proxima_accion, creado_en
                       FROM fiscalizacion_historial"""
                ):
                    entrada = dict(fila)
                    for campo in (
                        "case_id",
                        "usuario",
                        "estado",
                        "prioridad",
                        "nota",
                        "proxima_accion",
                        "fecha_proxima_accion",
                        "creado_en",
                    ):
                        if entrada[campo] is None:
                            entrada[campo] = ""
                        elif not isinstance(entrada[campo], str):
                            entrada[campo] = str(entrada[campo])
                    if (
                        entrada["case_id"] not in ids_casos
                        or entrada["estado"] not in CASE_STATUSES
                        or entrada["prioridad"] not in CASE_PRIORITIES
                        or len(entrada["usuario"]) > 40
                        or len(entrada["nota"]) > 2000
                        or len(entrada["proxima_accion"]) > 500
                        or len(entrada["fecha_proxima_accion"]) > 10
                    ):
                        raise ValueError("El respaldo contiene un seguimiento inválido.")
                    historial.append(entrada)
            origen.close()
            return casos, historial
        except sqlite3.Error as exc:
            origen.close()
            raise ValueError("No se pudo leer la base de datos del respaldo.") from exc
        except Exception:
            origen.close()
            raise


def _fusionar_casos_respaldo(casos, historial):
    casos_agregados = 0
    seguimientos_agregados = 0
    with database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        for caso in casos:
            actual = connection.execute(
                "SELECT actualizado_en FROM fiscalizacion_cases WHERE case_id = ?",
                (caso["case_id"],),
            ).fetchone()
            if actual is None:
                connection.execute(
                    """INSERT INTO fiscalizacion_cases (
                        case_id, source_type, expediente, partido, aviso, palabras,
                        enlace, ubicacion, place_id, fecha_deteccion, estado, prioridad,
                        responsable, proxima_accion, fecha_proxima_accion,
                        ultimo_seguimiento, creado_en, actualizado_en
                    ) VALUES (
                        :case_id, :source_type, :expediente, :partido, :aviso, :palabras,
                        :enlace, :ubicacion, :place_id, :fecha_deteccion, :estado, :prioridad,
                        :responsable, :proxima_accion, :fecha_proxima_accion,
                        :ultimo_seguimiento, :creado_en, :actualizado_en
                    )""",
                    caso,
                )
                casos_agregados += 1
            elif caso["actualizado_en"] > actual["actualizado_en"]:
                connection.execute(
                    """UPDATE fiscalizacion_cases SET
                        source_type = :source_type, expediente = :expediente,
                        partido = :partido, aviso = :aviso, palabras = :palabras,
                        enlace = :enlace, ubicacion = :ubicacion, place_id = :place_id,
                        fecha_deteccion = :fecha_deteccion, estado = :estado,
                        prioridad = :prioridad, responsable = :responsable,
                        proxima_accion = :proxima_accion,
                        fecha_proxima_accion = :fecha_proxima_accion,
                        ultimo_seguimiento = :ultimo_seguimiento,
                        actualizado_en = :actualizado_en
                        WHERE case_id = :case_id""",
                    caso,
                )
        for entrada in historial:
            existente = connection.execute(
                """SELECT 1 FROM fiscalizacion_historial
                   WHERE case_id = ? AND usuario = ? AND creado_en = ? AND nota = ?""",
                (
                    entrada["case_id"],
                    entrada["usuario"],
                    entrada["creado_en"],
                    entrada["nota"],
                ),
            ).fetchone()
            if existente is None:
                connection.execute(
                    """INSERT INTO fiscalizacion_historial (
                        case_id, user_id, usuario, estado, prioridad, nota,
                        proxima_accion, fecha_proxima_accion, creado_en
                    ) VALUES (
                        :case_id, :user_id, :usuario, :estado, :prioridad, :nota,
                        :proxima_accion, :fecha_proxima_accion, :creado_en
                    )""",
                    entrada,
                )
                seguimientos_agregados += 1
    return casos_agregados, seguimientos_agregados


def _aplicar_importacion_respaldo(contenido):
    if _running:
        raise ValueError("Esperá a que termine la búsqueda antes de importar un respaldo.")
    entradas = backup_utils.leer_respaldo(contenido)
    fuentes_importadas = _fuentes_desde_respaldo(entradas["fuentes.json"])
    casos_importados, historial_importado = _casos_desde_respaldo(
        entradas["buscador.sqlite3"]
    )
    reportes = {}
    for nombre, datos in entradas.items():
        if backup_utils.REPORT_CSV_RE.fullmatch(nombre):
            fecha_archivo = nombre.removeprefix("resultados_").removesuffix(".csv")
            date.fromisoformat(fecha_archivo)
            reportes[fecha_archivo] = _filas_csv_respaldo(nombre, datos)

    with _fuentes_lock:
        fuentes_anteriores = cargar_fuentes()
        fuentes_nuevas = list(fuentes_anteriores)
        claves = {
            (
                fuente.get("partido", "").casefold(),
                fuente.get("url", "").rstrip("/").casefold(),
            )
            for fuente in fuentes_nuevas
        }
        for fuente in fuentes_importadas:
            clave = (fuente["partido"].casefold(), fuente["url"].rstrip("/").casefold())
            if clave not in claves:
                claves.add(clave)
                fuentes_nuevas.append(fuente)

        reportes_a_importar = {}
        for fecha, filas in reportes.items():
            nombre_csv = f"resultados_{fecha}.csv"
            nombre_html = f"reporte_ingenieria_{fecha}.html"
            if (
                filas
                and not (DATA_DIR / nombre_csv).exists()
                and not (DATA_DIR / nombre_html).exists()
                and not (BASE_DIR / nombre_csv).exists()
                and not (BASE_DIR / nombre_html).exists()
            ):
                reportes_a_importar[fecha] = filas

        respaldo_seguridad = backup_utils.crear_respaldo(
            DATA_DIR,
            BACKUP_DIR,
            fuentes_anteriores,
            "preimportar",
            MAX_BACKUPS,
        )
        with tempfile.TemporaryDirectory(prefix=".importar-respaldo-", dir=DATA_DIR) as temporal:
            staging = Path(temporal)
            staged_reportes = []
            for fecha, filas in reportes_a_importar.items():
                csv_temporal = staging / f"resultados_{fecha}.csv"
                html_temporal = staging / f"reporte_ingenieria_{fecha}.html"
                bi.guardar_csv(filas, csv_temporal)
                bi.guardar_html(filas, [], html_temporal, fecha)
                staged_reportes.append(
                    (csv_temporal, html_temporal, DATA_DIR / csv_temporal.name, DATA_DIR / html_temporal.name)
                )

            fuentes_actualizadas = len(fuentes_nuevas) != len(fuentes_anteriores)
            fuentes_guardadas = False
            archivos_creados = []
            try:
                if fuentes_actualizadas:
                    guardar_fuentes(fuentes_nuevas)
                    fuentes_guardadas = True
                for csv_temporal, html_temporal, destino_csv, destino_html in staged_reportes:
                    if destino_csv.exists() or destino_html.exists():
                        continue
                    par_creado = []
                    try:
                        os.link(csv_temporal, destino_csv)
                        par_creado.append(destino_csv)
                        os.link(html_temporal, destino_html)
                        par_creado.append(destino_html)
                    except FileExistsError:
                        for archivo in par_creado:
                            archivo.unlink(missing_ok=True)
                    except Exception:
                        for archivo in par_creado:
                            archivo.unlink(missing_ok=True)
                        raise
                    else:
                        archivos_creados.extend(par_creado)
                casos_agregados, seguimientos_agregados = _fusionar_casos_respaldo(
                    casos_importados, historial_importado
                )
            except Exception:
                for archivo in archivos_creados:
                    archivo.unlink(missing_ok=True)
                if fuentes_guardadas:
                    try:
                        guardar_fuentes(fuentes_anteriores)
                    except OSError:
                        app.logger.exception("No se pudieron revertir las fuentes tras fallar la importación.")
                raise

    return {
        "backup_name": respaldo_seguridad.name,
        "sources_added": len(fuentes_nuevas) - len(fuentes_anteriores),
        "reports_added": len(archivos_creados) // 2,
        "cases_added": casos_agregados,
        "followups_added": seguimientos_agregados,
    }


def _obtener_semana_vencida(ahora=None):
    ahora = ahora or datetime.now(BACKUP_TIMEZONE)
    with database() as connection:
        row = connection.execute(
            "SELECT completed_week FROM backup_schedule WHERE id = 1"
        ).fetchone()
    completada = row["completed_week"] if row else None
    if completada:
        dias_desde_domingo = (ahora.weekday() - 6) % 7
        domingo = ahora.date() - timedelta(days=dias_desde_domingo)
        programada = datetime.combine(domingo, datetime_time(3), tzinfo=BACKUP_TIMEZONE)
        if ahora >= programada and domingo.isoformat() > completada:
            return domingo.isoformat()
        return None

    dias_hasta_domingo = (6 - ahora.weekday()) % 7
    domingo = ahora.date() + timedelta(days=dias_hasta_domingo)
    programada = datetime.combine(domingo, datetime_time(3), tzinfo=BACKUP_TIMEZONE)
    return domingo.isoformat() if ahora >= programada else None


def _tomar_concesion_respaldo(semana):
    ahora = datetime.now(timezone.utc)
    token = secrets.token_urlsafe(24)
    with database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT completed_week, lock_until FROM backup_schedule WHERE id = 1"
        ).fetchone()
        if row["completed_week"] and row["completed_week"] >= semana:
            return None
        if row["lock_until"]:
            try:
                if datetime.fromisoformat(row["lock_until"]) > ahora:
                    return None
            except ValueError:
                app.logger.warning("La concesión de respaldo guardada tiene una fecha inválida.")
        connection.execute(
            "UPDATE backup_schedule SET lock_token = ?, lock_until = ? WHERE id = 1",
            (token, (ahora + timedelta(hours=1)).isoformat()),
        )
    return token


def _finalizar_respaldo_programado(token, semana, nombre=None):
    with database() as connection:
        if nombre:
            connection.execute(
                """UPDATE backup_schedule
                   SET completed_week = ?, last_backup_at = ?, last_backup_name = ?,
                       lock_token = NULL, lock_until = NULL
                   WHERE id = 1 AND lock_token = ?""",
                (semana, datetime.now(timezone.utc).isoformat(), nombre, token),
            )
        else:
            connection.execute(
                """UPDATE backup_schedule SET lock_token = NULL, lock_until = NULL
                   WHERE id = 1 AND lock_token = ?""",
                (token,),
            )


def _programador_respaldos():
    while True:
        try:
            semana = _obtener_semana_vencida()
            if semana and not _running:
                token = _tomar_concesion_respaldo(semana)
                if token:
                    try:
                        ruta = backup_utils.crear_respaldo(
                            DATA_DIR, BACKUP_DIR, cargar_fuentes(), "semanal", MAX_BACKUPS
                        )
                    except Exception:
                        _finalizar_respaldo_programado(token, semana)
                        app.logger.exception("No se pudo crear el respaldo semanal.")
                    else:
                        _finalizar_respaldo_programado(token, semana, ruta.name)
        except Exception:
            app.logger.exception("Falló el programador de respaldos.")
        time.sleep(60)


@app.route("/respaldos", methods=["GET", "POST"])
@require_roles("admin")
def administrar_respaldos():
    error = ""
    mensaje = ""
    if request.method == "POST":
        validar_csrf()
        accion = request.form.get("accion")
        if accion in {"importar_guardado", "importar_subido"} and not g.user["is_master"]:
            abort(403)
        try:
            if accion == "crear":
                if _running:
                    raise ValueError("Esperá a que termine la búsqueda antes de crear un respaldo.")
                ruta = backup_utils.crear_respaldo(
                    DATA_DIR, BACKUP_DIR, cargar_fuentes(), "manual", MAX_BACKUPS
                )
                mensaje = f"Respaldo creado: {ruta.name}"
            elif accion in {"importar_guardado", "importar_subido"}:
                if accion == "importar_guardado":
                    nombre = request.form.get("nombre", "")
                    respaldos = {
                        ruta.name: ruta for ruta in backup_utils.listar_respaldos(BACKUP_DIR)
                    }
                    if nombre not in respaldos:
                        raise ValueError("Seleccioná un respaldo disponible.")
                    contenido = respaldos[nombre].read_bytes()
                else:
                    archivo = request.files.get("archivo")
                    if not archivo or not archivo.filename:
                        raise ValueError("Seleccioná un archivo ZIP para importar.")
                    contenido = archivo.stream.read(backup_utils.MAX_ARCHIVE_BYTES + 1)
                resultado = _aplicar_importacion_respaldo(contenido)
                mensaje = (
                    "Importación completada. "
                    f"Se agregaron {resultado['sources_added']} fuentes y "
                    f"{resultado['reports_added']} reportes, "
                    f"{resultado['cases_added']} casos y "
                    f"{resultado['followups_added']} seguimientos. "
                    f"Se creó el respaldo de seguridad {resultado['backup_name']}."
                )
            else:
                raise ValueError("La acción solicitada no es válida.")
        except (ValueError, OSError, sqlite3.Error, zipfile.BadZipFile) as exc:
            error = str(exc)
        except Exception:
            app.logger.exception("Falló la administración de respaldos.")
            error = "No se pudo completar la operación. Revisá el registro del servidor."

    with database() as connection:
        estado = connection.execute(
            "SELECT completed_week, last_backup_at, last_backup_name "
            "FROM backup_schedule WHERE id = 1"
        ).fetchone()
    respaldos = [
        {
            "name": ruta.name,
            "size_mb": round(ruta.stat().st_size / (1024 * 1024), 2),
            "modified": datetime.fromtimestamp(
                ruta.stat().st_mtime, BACKUP_TIMEZONE
            ).strftime("%d/%m/%Y %H:%M"),
        }
        for ruta in backup_utils.listar_respaldos(BACKUP_DIR)
    ]
    return render_template_string(
        """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><title>Respaldos · Observatorio de Ingeniería en Territorio</title>
<style>
body{font:15px/1.5 Arial,sans-serif;max-width:1000px;margin:2rem auto;padding:0 1rem;color:#263c3c}
a{color:#087f72}section{background:#f2f8f6;padding:1rem 1.2rem;margin:1rem 0;border-radius:9px}
button,input,select{font:inherit;padding:.6rem;border:1px solid #cbd9d4;border-radius:6px}
button{cursor:pointer;background:#087f72;color:#fff;border:0}table{width:100%;border-collapse:collapse}
td,th{text-align:left;padding:.65rem;border-bottom:1px solid #dce8e3}.error{color:#a22}
.success{color:#075b4c}.warning{background:#fff5da;padding:.8rem;border-radius:7px}
</style></head><body>
<p><a href="/">← Volver al observatorio</a></p><h1>Respaldos</h1>
{% if error %}<p class="error" role="alert">{{ error }}</p>{% endif %}
{% if mensaje %}<p class="success" role="status">{{ mensaje }}</p>{% endif %}
<p>Se genera un respaldo automático cada domingo a las 03:00 (hora de Buenos Aires).
Se conservan los últimos {{ retencion }} respaldos. Si el servicio estuvo detenido,
la copia pendiente se crea cuando vuelve a estar activo.</p>
{% if estado.last_backup_at %}<p>Último respaldo semanal: {{ estado.last_backup_at }} ({{ estado.last_backup_name }})</p>
{% else %}<p>Aún no se completó el primer respaldo semanal.</p>{% endif %}
<section><h2>Crear respaldo ahora</h2><form method="post">
<input type="hidden" name="csrf_token" value="{{ token }}"><input type="hidden" name="accion" value="crear">
<button type="submit">Crear respaldo manual</button></form></section>
{% if puede_importar %}
<section><h2>Importar un respaldo guardado</h2>
<p>Se combinan fuentes, reportes y casos de fiscalización. Se conservan las cuentas y permisos actuales;
los reportes con una fecha ya existente no se sobrescriben.</p>
{% if respaldos %}<form method="post">
<input type="hidden" name="csrf_token" value="{{ token }}"><input type="hidden" name="accion" value="importar_guardado">
<select name="nombre" required>{% for respaldo in respaldos %}
<option value="{{ respaldo.name }}">{{ respaldo.name }} · {{ respaldo.size_mb }} MB · {{ respaldo.modified }}</option>
{% endfor %}</select> <button type="submit" onclick="return confirm('Se creará un respaldo de seguridad antes de importar. ¿Continuar?')">Importar</button></form>
{% else %}<p>No hay respaldos guardados en el servidor.</p>{% endif %}</section>
<section><h2>Importar desde este dispositivo</h2><form method="post" enctype="multipart/form-data">
<input type="hidden" name="csrf_token" value="{{ token }}"><input type="hidden" name="accion" value="importar_subido">
<input type="file" name="archivo" accept=".zip,application/zip" required>
<button type="submit" onclick="return confirm('Se creará un respaldo de seguridad antes de importar. ¿Continuar?')">Subir e importar</button></form></section>
{% else %}<section><h2>Importar respaldo</h2>
<p>Solo un administrador general master puede importar o restaurar respaldos.</p></section>{% endif %}
<p class="warning"><strong>Privacidad:</strong> estos ZIP contienen la base de datos de usuarios,
hashes de contraseñas y clave de sesión. Descargalos y guardalos solo en un lugar seguro.
Las copias en el disco del servidor no protegen contra la pérdida de ese disco.</p>
<h2>Respaldos disponibles ({{ respaldos|length }})</h2>
<table><thead><tr><th>Archivo</th><th>Tamaño</th><th>Fecha</th><th></th></tr></thead><tbody>
{% for respaldo in respaldos %}<tr><td>{{ respaldo.name }}</td><td>{{ respaldo.size_mb }} MB</td>
<td>{{ respaldo.modified }}</td><td><a href="{{ url_for('descargar_respaldo', nombre=respaldo.name) }}">Descargar</a></td></tr>
{% else %}<tr><td colspan="4">Todavía no hay respaldos.</td></tr>{% endfor %}
</tbody></table></body></html>""",
        error=error,
        mensaje=mensaje,
        estado=estado,
        respaldos=respaldos,
        retencion=MAX_BACKUPS,
        token=csrf_token(),
        puede_importar=bool(g.user["is_master"]),
    )


@app.route("/respaldos/descargar/<nombre>")
@require_roles("admin")
def descargar_respaldo(nombre):
    rutas = {ruta.name: ruta for ruta in backup_utils.listar_respaldos(BACKUP_DIR)}
    ruta = rutas.get(nombre)
    if ruta is None:
        abort(404)
    from flask import send_file

    return send_file(ruta, as_attachment=True, download_name=ruta.name, mimetype="application/zip")


if os.environ.get("BUSCADOR_DISABLE_BACKUP_SCHEDULER") != "1":
    threading.Thread(
        target=_programador_respaldos,
        name="programador-respaldos",
        daemon=True,
    ).start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
