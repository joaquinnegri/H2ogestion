import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
import uuid
import zipfile


BACKUP_FORMAT = "observatorio-oportunidades"
BACKUP_VERSION = 1
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 128 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_SOURCES_BYTES = 16 * 1024 * 1024
MAX_DATABASE_BYTES = 64 * 1024 * 1024
MAX_REPORT_CSV_BYTES = 16 * 1024 * 1024
MAX_REPORT_HTML_BYTES = 64 * 1024 * 1024
BACKUP_NAME_RE = re.compile(
    r"^respaldo_(?:semanal|manual|preimportar)_\d{8}-\d{6}(?:-[0-9a-f]{6})?\.zip$"
)
REPORT_CSV_RE = re.compile(r"^resultados_\d{4}-\d{2}-\d{2}\.csv$")
REPORT_HTML_RE = re.compile(r"^reporte_ingenieria_\d{4}-\d{2}-\d{2}\.html$")


def listar_respaldos(directorio: Path) -> list[Path]:
    if not directorio.exists():
        return []
    return sorted(
        (
            archivo
            for archivo in directorio.iterdir()
            if archivo.is_file() and BACKUP_NAME_RE.fullmatch(archivo.name)
        ),
        key=lambda archivo: archivo.stat().st_mtime,
        reverse=True,
    )


def crear_respaldo(
    data_dir: Path,
    backup_dir: Path,
    fuentes: list[dict],
    etiqueta: str,
    retencion: int = 12,
) -> Path:
    if etiqueta not in {"semanal", "manual", "preimportar"}:
        raise ValueError("Tipo de respaldo no permitido.")
    if not isinstance(fuentes, list) or len(fuentes) > 5000:
        raise ValueError("La lista de fuentes supera el límite de respaldos.")
    base_datos = data_dir / "buscador.sqlite3"
    if not base_datos.is_file():
        raise FileNotFoundError("No existe la base de datos que se debe respaldar.")
    backup_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        backup_dir.chmod(0o700)

    marca_tiempo = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    nombre = f"respaldo_{etiqueta}_{marca_tiempo}"
    destino = backup_dir / f"{nombre}.zip"
    if destino.exists():
        nombre += f"-{uuid.uuid4().hex[:6]}"
        destino = backup_dir / f"{nombre}.zip"

    temporal_zip = backup_dir / f".{nombre}-{uuid.uuid4().hex}.tmp"
    try:
        with tempfile.TemporaryDirectory(prefix=".armando-respaldo-", dir=backup_dir) as temporal:
            staging = Path(temporal)
            copia_db = staging / "buscador.sqlite3"
            origen = sqlite3.connect(base_datos)
            copia = sqlite3.connect(copia_db)
            try:
                origen.backup(copia)
            finally:
                copia.close()
                origen.close()

            (staging / "fuentes.json").write_text(
                json.dumps(fuentes, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            nombres = ["buscador.sqlite3", "fuentes.json"]
            for patron in ("reporte_ingenieria_*.html", "resultados_*.csv"):
                for archivo in data_dir.glob(patron):
                    if archivo.is_file() and (
                        REPORT_HTML_RE.fullmatch(archivo.name)
                        or REPORT_CSV_RE.fullmatch(archivo.name)
                    ):
                        shutil.copyfile(archivo, staging / archivo.name)
                        nombres.append(archivo.name)

            total_bytes = sum((staging / nombre).stat().st_size for nombre in nombres)
            if total_bytes > MAX_UNCOMPRESSED_BYTES:
                raise ValueError("Los datos superan el límite descomprimido de 128 MB.")
            limites = {
                "buscador.sqlite3": MAX_DATABASE_BYTES,
                "fuentes.json": MAX_SOURCES_BYTES,
            }
            for nombre in nombres:
                limite = (
                    limites.get(nombre)
                    or (
                        MAX_REPORT_CSV_BYTES
                        if REPORT_CSV_RE.fullmatch(nombre)
                        else MAX_REPORT_HTML_BYTES
                    )
                )
                if (staging / nombre).stat().st_size > limite:
                    raise ValueError(f"El archivo {nombre} supera el límite de tamaño.")

            hashes = {
                nombre_archivo: hashlib.sha256(
                    (staging / nombre_archivo).read_bytes()
                ).hexdigest()
                for nombre_archivo in nombres
            }
            manifest = {
                "format": BACKUP_FORMAT,
                "version": BACKUP_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "files": hashes,
            }
            (staging / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            if (staging / "manifest.json").stat().st_size > MAX_MANIFEST_BYTES:
                raise ValueError("El manifiesto del respaldo supera el tamaño permitido.")
            with zipfile.ZipFile(
                temporal_zip,
                mode="w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=6,
            ) as archivo_zip:
                archivo_zip.write(staging / "manifest.json", "manifest.json")
                for nombre_archivo in nombres:
                    archivo_zip.write(staging / nombre_archivo, nombre_archivo)
            if temporal_zip.stat().st_size > MAX_ARCHIVE_BYTES:
                raise ValueError("El respaldo supera el límite de 64 MB.")

        os.replace(temporal_zip, destino)
    finally:
        temporal_zip.unlink(missing_ok=True)
    if os.name != "nt":
        destino.chmod(0o600)
    respaldos = listar_respaldos(backup_dir)
    for antiguo in respaldos[max(retencion, 1):]:
        antiguo.unlink()
    return destino


def leer_respaldo(contenido: bytes) -> dict[str, bytes]:
    if not contenido or len(contenido) > MAX_ARCHIVE_BYTES:
        raise ValueError("El archivo está vacío o supera el límite de 64 MB.")
    try:
        archivo_zip = zipfile.ZipFile(io.BytesIO(contenido))
    except zipfile.BadZipFile as exc:
        raise ValueError("El archivo no es un respaldo ZIP válido.") from exc

    with archivo_zip:
        infos = archivo_zip.infolist()
        if not infos or len(infos) > 5000:
            raise ValueError("El respaldo contiene una cantidad de archivos no permitida.")
        entradas: dict[str, bytes] = {}
        total_descomprimido = 0
        for info in infos:
            nombre = info.filename
            if (
                info.is_dir()
                or "\\" in nombre
                or "/" in nombre
                or Path(nombre).name != nombre
                or nombre in entradas
            ):
                raise ValueError("El respaldo contiene rutas o nombres duplicados no permitidos.")
            if (
                nombre not in {"manifest.json", "buscador.sqlite3", "fuentes.json"}
                and not REPORT_CSV_RE.fullmatch(nombre)
                and not REPORT_HTML_RE.fullmatch(nombre)
            ):
                raise ValueError("El respaldo contiene un archivo no reconocido.")
            if info.file_size > MAX_UNCOMPRESSED_BYTES:
                raise ValueError("Un archivo del respaldo supera el tamaño permitido.")
            limite = (
                MAX_MANIFEST_BYTES
                if nombre == "manifest.json"
                else MAX_DATABASE_BYTES
                if nombre == "buscador.sqlite3"
                else MAX_SOURCES_BYTES
                if nombre == "fuentes.json"
                else MAX_REPORT_CSV_BYTES
                if REPORT_CSV_RE.fullmatch(nombre)
                else MAX_REPORT_HTML_BYTES
            )
            if info.file_size > limite:
                raise ValueError(f"El archivo {nombre} supera el límite de tamaño.")
            total_descomprimido += info.file_size
            if total_descomprimido > MAX_UNCOMPRESSED_BYTES:
                raise ValueError("El contenido descomprimido supera el límite permitido.")
            modo = (info.external_attr >> 16) & 0o170000
            if modo == 0o120000:
                raise ValueError("El respaldo no puede contener enlaces simbólicos.")
            entradas[nombre] = archivo_zip.read(info)

        if archivo_zip.testzip() is not None:
            raise ValueError("El respaldo está dañado.")

    try:
        manifest = json.loads(entradas["manifest.json"])
    except (KeyError, json.JSONDecodeError) as exc:
        raise ValueError("El respaldo no contiene un manifiesto válido.") from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("format") != BACKUP_FORMAT
        or manifest.get("version") != BACKUP_VERSION
        or not isinstance(manifest.get("files"), dict)
    ):
        raise ValueError("El formato o la versión del respaldo no son compatibles.")
    hashes = manifest["files"]
    nombres_esperados = set(entradas) - {"manifest.json"}
    if set(hashes) != nombres_esperados:
        raise ValueError("El manifiesto no coincide con los archivos del respaldo.")
    for nombre, hash_esperado in hashes.items():
        hash_real = hashlib.sha256(entradas[nombre]).hexdigest()
        if not isinstance(hash_esperado, str) or not hmac.compare_digest(
            hash_real, hash_esperado
        ):
            raise ValueError(f"El archivo {nombre} no superó la verificación de integridad.")
    if "buscador.sqlite3" not in entradas or "fuentes.json" not in entradas:
        raise ValueError("El respaldo debe incluir la base de datos y las fuentes.")
    if not entradas["buscador.sqlite3"].startswith(b"SQLite format 3\x00"):
        raise ValueError("La base de datos del respaldo no es válida.")
    return entradas
