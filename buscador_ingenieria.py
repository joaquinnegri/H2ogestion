#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Buscador de avisos con trabajo para ingenieros en boletines oficiales:
Provincia de Buenos Aires + 15 partidos del Distrito 2 (CIOS).

Genera:  reporte_ingenieria_AAAA-MM-DD.html  y  resultados_AAAA-MM-DD.csv
Uso:     python buscador_ingenieria.py
Requiere: pip install requests beautifulsoup4 pypdf

IMPORTANTE: el campo "url" de cada fuente municipal está vacío porque
no tengo confirmado el sitio exacto de cada partido. Completalo con la
URL del boletín oficial o del portal de compras/licitaciones de cada uno.
Las fuentes sin URL se saltean y quedan indicadas en el reporte. Desde la
aplicación web también se pueden agregar fuentes con localidad y coordenadas.
"""

import csv
import datetime as dt
import html
import io
import os
from pathlib import Path
import re
import sys
from typing import Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None  # Sin pypdf igual funciona, pero no lee el texto de PDFs.

# ---------------------------------------------------------------------------
# 1) FUENTES
# ---------------------------------------------------------------------------
FUENTES = [
    {"partido": "Provincia de Buenos Aires", "url": "https://www.boletinoficial.gba.gob.ar"},
    {"partido": "General Guido", "url": ""},
    {"partido": "Maipú", "url": ""},
    {"partido": "General Lavalle", "url": ""},
    {"partido": "General Madariaga", "url": "https://www.madariaga.gob.ar"},
    {"partido": "Pinamar", "url": "https://sibom.slyt.gba.gov.ar/"},
    {"partido": "Villa Gesell", "url": "https://www.gesell.gob.ar"},
    {"partido": "Mar Chiquita", "url": "https://sibom.slyt.gba.gov.ar/"},
    {"partido": "Ayacucho", "url": "https://www.ayacucho.gob.ar"},
    {"partido": "Balcarce", "url": "https://sibom.slyt.gba.gov.ar/"},
    {"partido": "Lobería", "url": "https://sibom.slyt.gba.gov.ar/"},
    {"partido": "General Alvarado", "url": ""},
    {"partido": "General Pueyrredón (Mar del Plata)", "url": "https://sibom.slyt.gba.gov.ar/"},
    {"partido": "Tordillo", "url": ""},
    {"partido": "Dolores", "url": "https://sibom.slyt.gba.gov.ar/"},
    {"partido": "Partido de la Costa", "url": "https://partidodelacosta.ar"},
    {"partido": "Balcarce", "url": "https://www.informeseprimero.com.ar", "tipo": "medio"},
    {"partido": "Balcarce", "url": "https://www.eldiariobalcarce.com.ar", "tipo": "medio"},
    {"partido": "Castelli", "url": "https://www.castellidiario.com.ar", "tipo": "medio"},
    {"partido": "Dolores", "url": "https://www.compromisodiario.com.ar", "tipo": "medio"},
    {"partido": "Dolores", "url": "https://www.criterioonline.com", "tipo": "medio"},
    {"partido": "General Madariaga", "url": "https://www.centraldenoticiasmadariaga.com", "tipo": "medio"},
    {"partido": "General Pueyrredón (Mar del Plata)", "url": "https://www.0223.com.ar", "tipo": "medio"},
    {"partido": "Mar Chiquita", "url": "https://www.ahoramarchiquita.com.ar", "tipo": "medio"},
    {"partido": "Pinamar", "url": "https://www.laradiodepinamar.com", "tipo": "medio"},
    {"partido": "Villa Gesell", "url": "https://www.sectorinformativo.com", "tipo": "medio"},
    {"partido": "Partido de la Costa", "url": "https://www.opiniondelacosta.com.ar", "tipo": "medio"},
]

# ---------------------------------------------------------------------------
# 2) PALABRAS CLAVE
# ---------------------------------------------------------------------------
# Un aviso se marca si contiene alguna de estas palabras (sin distinguir mayúsculas
# ni tildes).
PALABRAS_CLAVE = [
    "ingenier", "ingeniero", "ingenieril", "obra pública", "obra publica",
    "obra", "proyecto ejecutivo", "dirección de obra", "direccion de obra",
    "representante técnico", "representante tecnico", "director de obra",
    "relevamiento", "inspección de obra", "inspeccion de obra", "mensura",
    "infraestructura", "pliego", "licitación", "licitacion", "concurso de precios",
    "contratación de servicios", "contratacion de servicios", "estudio técnico",
    "arquitect", "agrimensor", "topograf", "hidráulica", "hidraulica",
    "vial", "pavimento", "cloacas", "red de agua", "electrificación", "electrificacion",
    "construcción", "construccion", "remodelación", "remodelacion", "refacción", "refaccion",
]

# Si el texto contiene alguna de estas, se descarta (ruido típico).
EXCLUIR = [
    "fe de erratas", "rectificación de publicación", "rectificacion de publicacion",
    "designación de personal", "designacion de personal", "licencia",
    "jubilación", "jubilacion", "asueto", "feriado",
]

# ---------------------------------------------------------------------------
# 3) CONFIGURACIÓN
# ---------------------------------------------------------------------------
TIMEOUT = 30
PROFUNDIDAD_PDF_MAX_CHARS = 20000   # cuánto texto de cada PDF se analiza
HEADERS = {"User-Agent": "Mozilla/5.0 (buscador-ingenieria/1.0)"}
PAUSA_ENTRE_SITIOS = 2  # segundos, para no saturar los servidores


def normalizar(txt: str) -> str:
    """Minúsculas y sin tildes, para comparar palabras."""
    txt = txt.lower()
    reemplazos = {"á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u", "ü": "u", "ñ": "n"}
    for k, v in reemplazos.items():
        txt = txt.replace(k, v)
    return txt


KW_NORM = [normalizar(k) for k in PALABRAS_CLAVE]
EX_NORM = [normalizar(k) for k in EXCLUIR]


def palabras_encontradas(texto: str):
    t = normalizar(texto)
    if any(e in t for e in EX_NORM):
        return []
    return sorted({k for k, kn in zip(PALABRAS_CLAVE, KW_NORM) if kn in t})


def extraer_ubicacion(texto: str, partido: str = "") -> str:
    """Extrae una ubicación explícita del proyecto, nunca el centro del partido."""
    patrones = (
        r"\b(?:lugar\s+de\s+ejecuci[oó]n(?:\s+de\s+(?:la\s+)?obra|\s+de\s+los\s+trabajos)?|"
        r"ubicaci[oó]n(?:\s+de\s+(?:la\s+)?(?:obra|proyecto|servicio))?|"
        r"domicilio\s+de\s+(?:la\s+)?obra|emplazamiento|"
        r"lugar\s+de\s+prestaci[oó]n(?:\s+del\s+servicio)?)\s*[:\-]\s*([^.;]{5,180})",
        r"\b(?:en|sobre)\s+(?:(?:la|el|los|las)\s+)?"
        r"(calle|avenida|av\.|ruta|camino|barrio|intersecci[oó]n|tramo)"
        r"\s+([^.;]{3,140})",
    )
    for indice, patron in enumerate(patrones):
        coincidencia = re.search(patron, texto, re.IGNORECASE)
        if not coincidencia:
            continue
        ubicacion = " ".join(coincidencia.group(1 if indice == 0 else 2).split()).strip(" ,:-")
        if indice == 1:
            ubicacion = f"{coincidencia.group(1)} {ubicacion}"
        ubicacion = re.split(
            r"\b(?:pliego|presupuesto oficial|fecha de apertura|plazo de ejecuci[oó]n)\b",
            ubicacion,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" ,:-")
        if len(ubicacion) < 5:
            continue
        if normalizar(ubicacion).strip(" .,-") == normalizar(partido).strip(" .,-"):
            continue
        if not re.search(
            r"\b(?:calle|avenida|av\.|ruta|camino|barrio|intersecci[oó]n|esquina|tramo|"
            r"km|kil[oó]metro|paraje|predio|puente|escuela|hospital|plaza|estaci[oó]n|"
            r"terminal|lote|manzana|circunscripci[oó]n|centro\s+de\s+salud)\b|\d",
            ubicacion,
            re.IGNORECASE,
        ):
            continue
        return ubicacion
    return ""


def descargar(url: str):
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    return r


def texto_pdf(contenido: bytes) -> str:
    if PdfReader is None:
        return ""
    try:
        lector = PdfReader(io.BytesIO(contenido))
        partes = []
        for pagina in lector.pages:
            partes.append(pagina.extract_text() or "")
            if sum(len(p) for p in partes) > PROFUNDIDAD_PDF_MAX_CHARS:
                break
        return "\n".join(partes)[:PROFUNDIDAD_PDF_MAX_CHARS]
    except Exception:
        return ""  # PDF escaneado o dañado: no hay texto para analizar


def texto_detalle(url: str) -> str:
    """Lee texto visible de la página del aviso o de un PDF enlazado."""
    respuesta = descargar(url)
    tipo = respuesta.headers.get("Content-Type", "").lower()
    if "pdf" in tipo or urlparse(url).path.lower().endswith(".pdf"):
        return texto_pdf(respuesta.content)
    detalle = BeautifulSoup(respuesta.text, "html.parser")
    for elemento in detalle(["script", "style", "nav", "footer", "header"]):
        elemento.decompose()
    return detalle.get_text(" ", strip=True)[:PROFUNDIDAD_PDF_MAX_CHARS]


def buscar_web_brave(query: str, api_key: str, cantidad: int = 20) -> list[dict]:
    """Busca páginas web con Brave y devuelve solo resultados web utilizables."""
    respuesta = requests.get(
        "https://api.search.brave.com/res/v1/web/search",
        headers={
            "Accept": "application/json",
            "X-Subscription-Token": api_key,
            "User-Agent": HEADERS["User-Agent"],
        },
        params={
            "q": query,
            "count": min(max(cantidad, 1), 20),
            "country": "AR",
            "search_lang": "es",
            "text_decorations": "false",
            "safesearch": "moderate",
        },
        timeout=TIMEOUT,
    )
    respuesta.raise_for_status()
    payload = respuesta.json()
    if not isinstance(payload, dict):
        raise ValueError("Brave devolvió una respuesta inesperada.")
    web = payload.get("web")
    resultados = web.get("results", []) if isinstance(web, dict) else []
    limpios = []
    for resultado in resultados:
        if not isinstance(resultado, dict):
            continue
        url = resultado.get("url", "")
        if not isinstance(url, str):
            continue
        parsed = urlparse(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            continue
        fragmentos = [resultado.get("description", "")]
        adicionales = resultado.get("extra_snippets", [])
        if isinstance(adicionales, list):
            fragmentos.extend(str(fragmento) for fragmento in adicionales)
        descripcion = " ".join(
            BeautifulSoup(str(fragmento), "html.parser").get_text(" ", strip=True)
            for fragmento in fragmentos
            if fragmento
        )
        limpios.append({
            "titulo": BeautifulSoup(
                str(resultado.get("title", "")), "html.parser"
            ).get_text(" ", strip=True),
            "url": url,
            "descripcion": descripcion,
            "dominio": parsed.hostname.lower(),
        })
    return limpios


def geocodificar_ubicacion(
    ubicacion: str,
    partido: str,
    api_key: str,
) -> Optional[str]:
    """Devuelve solo el place_id de un resultado de precisión suficiente."""
    consulta = ", ".join(
        parte for parte in (ubicacion, partido, "Buenos Aires", "Argentina") if parte
    )
    try:
        respuesta = requests.get(
            "https://maps.googleapis.com/maps/api/geocode/json",
            params={
                "address": consulta,
                "components": "country:AR",
                "language": "es",
                "region": "ar",
                "key": api_key,
            },
            timeout=TIMEOUT,
        )
        respuesta.raise_for_status()
        payload = respuesta.json()
    except (requests.RequestException, ValueError):
        raise RuntimeError("No se pudo consultar Google Geocoding.") from None
    if not isinstance(payload, dict):
        raise RuntimeError("Google Geocoding devolvió una respuesta inesperada.")
    estado = payload.get("status")
    if estado == "ZERO_RESULTS":
        return None
    if estado != "OK":
        raise RuntimeError(f"Google Geocoding devolvió el estado {estado!r}.")
    resultados = payload.get("results", [])
    if not isinstance(resultados, list):
        raise RuntimeError("Google Geocoding devolvió resultados inesperados.")
    for resultado in resultados:
        if not isinstance(resultado, dict):
            continue
        geometria = resultado.get("geometry", {})
        tipo = geometria.get("location_type") if isinstance(geometria, dict) else None
        place_id = resultado.get("place_id")
        tipos = resultado.get("types", [])
        if not isinstance(tipos, list):
            continue
        if (
            place_id
            and tipo in {"ROOFTOP", "RANGE_INTERPOLATED", "GEOMETRIC_CENTER"}
            and not set(tipos).intersection(
                {"locality", "administrative_area_level_1", "administrative_area_level_2", "country"}
            )
        ):
            return str(place_id)
    return None


def revisar_fuente(fuente: dict, fecha: str):
    """Devuelve lista de avisos encontrados en una fuente."""
    resultados = []
    url_base = fuente["url"]
    try:
        r = descargar(url_base)
    except Exception as e:
        return [], f"No se pudo acceder: {e}"

    sopa = BeautifulSoup(r.text, "html.parser")

    # Analizamos cada enlace: el texto del enlace + el contexto cercano (padre).
    vistos = set()
    for a in sopa.find_all("a", href=True):
        href = urljoin(url_base, a["href"])
        if urlparse(href).scheme not in {"http", "https"}:
            continue
        if href in vistos:
            continue
        vistos.add(href)

        titulo = a.get_text(" ", strip=True)
        contexto = a.parent.get_text(" ", strip=True) if a.parent else titulo
        encontradas = palabras_encontradas(titulo + " " + contexto)
        detalle = ""
        es_pdf = urlparse(href).path.lower().endswith(".pdf")
        if encontradas or es_pdf:
            try:
                detalle = texto_detalle(href)
                encontradas = sorted(set(encontradas) | set(palabras_encontradas(detalle)))
            except requests.RequestException:
                detalle = ""

        if encontradas:
            ubicacion = extraer_ubicacion(
                f"{titulo} {contexto} {detalle}",
                fuente["partido"],
            )
            resultados.append({
                "fecha_consulta": fecha,
                "partido": fuente["partido"],
                "titulo": titulo or href,
                "palabras_clave": ", ".join(encontradas),
                "link": href,
                "ubicacion_texto": ubicacion,
                "lat": None,
                "lng": None,
            })
    return resultados, "OK"

def guardar_csv(filas, ruta):
    """Escribe las filas de avisos en un CSV con cabecera estándar."""
    columnas = [
        "fecha_consulta", "partido", "aviso", "palabras", "enlace",
        "ubicacion_obra_servicio", "google_maps_place_id", "latitud", "longitud",
    ]
    with open(ruta, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(columnas)
        for f in filas:
            if isinstance(f, dict):
                aviso = f.get("aviso") or f.get("titulo") or ""
                enlace = f.get("enlace") or f.get("link") or ""
                palabras = f.get("palabras") or f.get("palabras_clave") or ""
                if isinstance(palabras, list):
                    palabras = ", ".join(palabras)
                w.writerow([
                    f.get("fecha_consulta", ""),
                    f.get("partido", ""),
                    aviso,
                    palabras,
                    enlace,
                    f.get("ubicacion_texto", ""),
                    f.get("place_id", ""),
                    f.get("lat", ""),
                    f.get("lng", ""),
                ])
            elif isinstance(f, (tuple, list)):
                w.writerow(list(f) + [""] * (len(columnas) - len(f)))
            else:
                w.writerow(["", "", str(f), "", "", "", "", "", ""])

def guardar_html(filas, estados, ruta, fecha):
    import hashlib

    def _norm_fila(f):
        if isinstance(f, dict):
            aviso = f.get("aviso") or f.get("titulo") or ""
            enlace = f.get("enlace") or f.get("link") or ""
            palabras = f.get("palabras") or f.get("palabras_clave") or []
            if isinstance(palabras, str):
                palabras = [p.strip() for p in palabras.split(",") if p.strip()]
            return {
                "partido": str(f.get("partido", "")),
                "aviso": str(aviso),
                "enlace": str(enlace),
                "palabras": list(palabras),
                "ubicacion_texto": str(f.get("ubicacion_texto", "")),
                "place_id": str(f.get("place_id", "")),
                "lat": f.get("lat"),
                "lng": f.get("lng"),
            }
        if isinstance(f, (tuple, list)):
            v = list(f) + [""] * (4 - len(f))
            p = v[3] if len(v) > 3 else []
            if isinstance(p, str):
                p = [x.strip() for x in p.split(",") if x.strip()]
            return {"partido": str(v[0]), "aviso": str(v[1]),
                    "enlace": str(v[2] or ""), "palabras": list(p),
                    "ubicacion_texto": "", "place_id": "", "lat": None, "lng": None}
        return {"partido": "", "aviso": str(f), "enlace": "", "palabras": [],
                "ubicacion_texto": "", "place_id": "", "lat": None, "lng": None}
    def _norm_estado(e):
        if isinstance(e, dict):
            return e.get("partido", ""), e.get("estado", ""), e.get("tipo", "boletin")
        if isinstance(e, (tuple, list)):
            if len(e) >= 3:
                return e[0], e[1], e[2]
            if len(e) == 2:
                return e[0], e[1], "boletin"
        return str(e), "", "boletin"

    filas_norm = [_norm_fila(f) for f in filas]

    logo_url = "/static/logo_cipba_d2.png"

    # IDs únicos por aviso (para guardar estado de fiscalización)
    def _id_aviso(f):
        raw = f"{f['partido']}|{f['aviso'][:80]}".encode("utf-8")
        return hashlib.md5(raw).hexdigest()[:12]

    # JSON embebido para el JS (filtros + mapa + estados)
    datos_js = []
    for f in filas_norm:
        datos_js.append({
            "id": _id_aviso(f),
            "partido": f["partido"],
            "aviso": f["aviso"],
            "enlace": f["enlace"],
            "palabras": f["palabras"],
            "ubicacion_texto": f["ubicacion_texto"],
            "place_id": f["place_id"],
            "lat": f["lat"],
            "lng": f["lng"],
        })

    estados_html = ""
    exitos = 0
    for e in estados:
        nombre_raw, estado_raw, tipo = _norm_estado(e)
        nombre = html.escape(str(nombre_raw))
        estado = html.escape(str(estado_raw))
        etiqueta = "Boletín" if tipo == "boletin" else "Medio"
        if "Sin URL" in estado:
            clase, txt = "", f'<span class="sin-url-txt">{estado}</span>'
        elif "OK" in estado or "200" in estado:
            clase, txt = "ok", f'<span class="ok-txt">{estado}</span>'
            exitos += 1
        else:
            clase, txt = "fallo", f'<span class="fallo-txt">{estado}</span>'
        estados_html += f'<div class="estado {clase}"><span><span class="badge">{etiqueta}</span> {nombre}</span>{txt}</div>\n'

    import json as _json
    datos_json = _json.dumps(datos_js, ensure_ascii=False).replace("<", "\\u003c")
    fecha_json = _json.dumps(fecha)

    css = """
    @import url('https://fonts.googleapis.com/css2?family=Encode+Sans+SemiCondensed:wght@600;700&family=Open+Sans:wght@400;600&display=swap');
    :root{--verde-oscuro:#14484A;--verde:#00A48A;--verde-claro:#C0E2CA;--fondo:#E8F5F1;--gris:#373D3E;--gris-medio:#607A7C;--blanco:#FFFFFF;--ft:'Encode Sans SemiCondensed',sans-serif;--fc:'Open Sans',sans-serif;}
    *{box-sizing:border-box;margin:0;padding:0;}
    body{font-family:var(--fc);background:var(--fondo);color:var(--gris);line-height:1.6;}
    header{background:var(--verde-oscuro);padding:1rem 2rem;display:flex;align-items:center;gap:1.2rem;flex-wrap:wrap;border-bottom:4px solid var(--verde);}
    header img{height:56px;width:auto;background:#fff;padding:6px 10px;border-radius:6px;}
    header h1{font-family:var(--ft);font-size:1.4rem;color:var(--blanco);font-weight:700;letter-spacing:.5px;}
    header .fecha{margin-left:auto;color:var(--verde-claro);font-size:.9rem;}
    main{max-width:1200px;margin:2rem auto;padding:0 1.5rem 3rem;}
    .resumen{display:flex;gap:1.2rem;flex-wrap:wrap;margin-bottom:1.5rem;}
    .tarjeta{background:var(--blanco);border-left:5px solid var(--verde);border-radius:8px;padding:1rem 1.6rem;flex:1;min-width:160px;box-shadow:0 2px 6px rgba(20,72,74,.08);}
    .tarjeta .numero{font-family:var(--ft);font-size:2.2rem;font-weight:700;color:var(--verde-oscuro);display:block;}
    .tarjeta .etiqueta{font-size:.78rem;text-transform:uppercase;letter-spacing:1px;color:var(--gris-medio);}
    h2{font-family:var(--ft);font-size:1.1rem;color:var(--verde-oscuro);margin:2rem 0 .8rem;padding-bottom:.4rem;border-bottom:2px solid var(--verde-claro);text-transform:uppercase;letter-spacing:1px;}
    .filtros{background:var(--blanco);border-radius:8px;padding:1rem 1.2rem;display:flex;gap:.8rem;flex-wrap:wrap;align-items:flex-end;margin-bottom:1rem;box-shadow:0 2px 6px rgba(20,72,74,.08);}
    .filtros label{display:flex;flex-direction:column;font-size:.8rem;color:var(--gris-medio);font-weight:600;}
    .filtros select,.filtros input{border:1px solid var(--verde-claro);border-radius:6px;padding:.45rem .7rem;font-family:var(--fc);font-size:.9rem;background:var(--blanco);color:var(--gris);}
    .filtros button{background:var(--verde);color:#fff;border:none;border-radius:6px;padding:.55rem 1.2rem;font-weight:600;cursor:pointer;font-family:var(--fc);}
    .filtros button:hover{background:var(--verde-oscuro);}
    .mapa{width:100%;height:360px;border-radius:8px;overflow:hidden;border:2px solid var(--verde-claro);margin-bottom:1.5rem;}
    .mapa iframe{width:100%;height:100%;border:0;}
    .mapa-vacio{padding:2rem;color:var(--gris-medio);text-align:center;}
    .tabla{width:100%;border-collapse:collapse;background:var(--blanco);border-radius:8px;overflow:hidden;font-size:.92rem;box-shadow:0 2px 6px rgba(20,72,74,.06);}
    .tabla th{background:var(--verde-oscuro);color:var(--blanco);text-align:left;padding:.8rem .9rem;font-family:var(--ft);font-size:.78rem;text-transform:uppercase;letter-spacing:1px;}
    .tabla td{padding:.8rem .9rem;border-bottom:1px solid var(--verde-claro);vertical-align:top;}
    .tabla tr:last-child td{border-bottom:none;}
    .tabla tr:hover td{background:#f4fbf8;}
    .tabla a{color:var(--verde);text-decoration:none;font-weight:600;}
    .tabla a:hover{text-decoration:underline;}
    .badge{display:inline-block;font-size:.7rem;padding:.15rem .55rem;border-radius:10px;background:var(--fondo);color:var(--verde-oscuro);border:1px solid var(--verde-claro);margin:.1rem .2rem .1rem 0;}
    .estado-select{border:1px solid var(--verde-claro);border-radius:6px;padding:.3rem .5rem;font-family:var(--fc);font-size:.85rem;background:var(--blanco);}
    .estado-select.iniciada{border-left:4px solid #f39c12;}
    .estado-select.en-tramite{border-left:4px solid #3498db;}
    .estado-select.finalizada{border-left:4px solid #27ae60;}
    .estado{background:var(--blanco);border-radius:6px;padding:.7rem 1rem;margin-bottom:.5rem;font-size:.85rem;display:flex;justify-content:space-between;align-items:center;border-left:4px solid var(--verde-claro);}
    .estado.ok{border-left-color:var(--verde);}
    .estado.fallo{border-left-color:#c0392b;}
    .estado .ok-txt{color:var(--verde);font-weight:600;}
    .estado .fallo-txt{color:#c0392b;font-weight:600;}
    .estado .sin-url-txt{color:var(--gris-medio);font-style:italic;}
    footer{text-align:center;color:var(--gris-medio);font-size:.8rem;margin-top:3rem;padding-top:1.5rem;border-top:1px solid var(--verde-claro);}
    @media(max-width:700px){header{flex-direction:column;align-items:flex-start;gap:.5rem;}header .fecha{margin-left:0;}.tabla th,.tabla td{padding:.5rem .4rem;font-size:.8rem;}.filtros{flex-direction:column;align-items:stretch;}}
    """

    doc = f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Observatorio de Ingeniería en Territorio - {fecha}</title>
<style>{css}</style>
</head>
<body>
<header>
    <img src="{logo_url}" alt="CIPBA Distrito II">
    <h1>Observatorio de Ingeniería en Territorio</h1>
    <span class="fecha">{fecha}</span>
</header>
<main>
    <div class="resumen">
        <div class="tarjeta"><span class="numero" id="contador">{len(filas_norm)}</span><span class="etiqueta">Avisos</span></div>
        <div class="tarjeta"><span class="numero">{exitos}</span><span class="etiqueta">Fuentes con éxito</span></div>
    </div>

    <h2>Filtros</h2>
    <div class="filtros">
        <label>Localidad
            <select id="f-partido"><option value="">Todas</option></select>
        </label>
        <label>Estado de fiscalización
            <select id="f-estado">
                <option value="">Todos</option>
                <option value="iniciada">Iniciada</option>
                <option value="en-tramite">En trámite</option>
                <option value="finalizada">Finalizada</option>
            </select>
        </label>
        <label>Desde
            <input type="date" id="f-desde">
        </label>
        <label>Hasta
            <input type="date" id="f-hasta">
        </label>
        <button id="btn-reset">Limpiar</button>
    </div>

    <h2>Mapa</h2>
    <div class="mapa" id="mapa">
        <p class="mapa-vacio" id="mapa-vacio">El mapa aparecerá cuando el aviso indique una ubicación específica de la obra o servicio.</p>
        <iframe id="mapa-frame" title="Ubicación del proyecto" loading="lazy" hidden></iframe>
    </div>

    <h2>Avisos</h2>
    <table class="tabla">
        <thead><tr><th>Partido</th><th>Aviso</th><th>Palabras</th><th>Fiscalización</th><th>Ubicación de la obra / servicio</th></tr></thead>
        <tbody id="cuerpo"></tbody>
    </table>

    <h2>Estado de las fuentes</h2>
    {estados_html}

    <footer>
        Revisá siempre el documento original antes de presentarte a una licitación.<br>
        Colegio de Ingenieros de la Provincia de Buenos Aires – Distrito II
    </footer>
</main>

<script>
const DATOS = {datos_json};
const FECHA_REPORTE = {fecha_json};
const API_URL = "/api/estados";
const CSRF_TOKEN = "";
const PUEDE_EDITAR_ESTADOS = false;

let ESTADOS = {{}};
async function cargarEstadosDesdeSheet() {{
    try {{
        const resp = await fetch(API_URL + "?t=" + Date.now(), {{ credentials: "same-origin" }});
        const json = await resp.json();
        if (json.ok && json.estados) {{
            ESTADOS = json.estados;
            render();
        }} else {{
            console.warn("Respuesta inesperada de la API:", json);
        }}
    }} catch (err) {{
        console.error("Error cargando estados desde Google Sheets:", err);
    }}
}}

async function guardarEstadoEnSheet(id, partido, estado) {{
    ESTADOS[id] = {{ partido: partido, estado: estado, actualizado: new Date().toISOString() }};
    try {{
        const body = new URLSearchParams();
        body.append("id", id);
        body.append("partido", partido);
        body.append("estado", estado);
        const resp = await fetch(API_URL, {{
            method: "POST",
            credentials: "same-origin",
            headers: {{
                "Content-Type": "application/x-www-form-urlencoded",
                "X-CSRF-Token": CSRF_TOKEN
            }},
            body: body.toString()
        }});
        const json = await resp.json();
        if (!resp.ok || !json.ok) {{
            console.error("Error al guardar en Sheet:", json.error);
        }}
    }} catch (err) {{
        console.error("Error de red al guardar en Sheet:", err);
    }}
}}

function estadoDe(id) {{
    const e = ESTADOS[id];
    return e ? e.estado : "iniciada";
}}

// Llenar el dropdown de partidos
const selPartido = document.getElementById("f-partido");
const partidos = [...new Set(DATOS.map(d => d.partido))].sort();
partidos.forEach(p => {{
    const opt = document.createElement("option");
    opt.value = p; opt.textContent = p;
    selPartido.appendChild(opt);
}});

// Render de la tabla
function render() {{
    const fPartido = selPartido.value;
    const fEstado = document.getElementById("f-estado").value;
    const fDesde = document.getElementById("f-desde").value;
    const fHasta = document.getElementById("f-hasta").value;
    const tbody = document.getElementById("cuerpo");
    tbody.innerHTML = "";
    let visibles = 0;

    DATOS.forEach(d => {{
        if (fPartido && d.partido !== fPartido) return;
        if (fDesde && FECHA_REPORTE < fDesde) return;
        if (fHasta && FECHA_REPORTE > fHasta) return;
        const est = estadoDe(d.id);
        if (fEstado && est !== fEstado) return;
        visibles++;

        const tr = document.createElement("tr");
        const partidoCell = tr.insertCell();
        partidoCell.textContent = d.partido;

        const avisoCell = tr.insertCell();
        if (d.enlace) {{
            const enlace = document.createElement("a");
            enlace.href = d.enlace;
            enlace.target = "_blank";
            enlace.rel = "noopener noreferrer";
            enlace.textContent = d.aviso;
            avisoCell.appendChild(enlace);
        }} else {{
            avisoCell.textContent = d.aviso;
        }}

        const palabrasCell = tr.insertCell();
        (d.palabras || []).forEach(p => {{
            const badge = document.createElement("span");
            badge.className = "badge";
            badge.textContent = p;
            palabrasCell.appendChild(badge);
        }});

        const estadoCell = tr.insertCell();
        const estadoSelect = document.createElement("select");
        estadoSelect.className = "estado-select " + est;
        estadoSelect.dataset.id = d.id;
        estadoSelect.disabled = !PUEDE_EDITAR_ESTADOS;
        [["iniciada", "Iniciada"], ["en-tramite", "En trámite"], ["finalizada", "Finalizada"]]
            .forEach(([value, label]) => {{
                const option = document.createElement("option");
                option.value = value;
                option.textContent = label;
                estadoSelect.appendChild(option);
            }});
        estadoCell.appendChild(estadoSelect);

        const mapaCell = tr.insertCell();
        mapaCell.textContent = d.ubicacion_texto || "Ubicación pendiente de identificar en el aviso";
        if (d.ubicacion_texto) {{
            const mapaLink = document.createElement("a");
            const consultaMapa = `${{d.ubicacion_texto}}, ${{d.partido}}, Buenos Aires, Argentina`;
            const parametrosMapa = new URLSearchParams({{api: "1", query: consultaMapa}});
            if (d.place_id) parametrosMapa.set("query_place_id", d.place_id);
            mapaLink.href = `https://www.google.com/maps/search/?${{parametrosMapa.toString()}}`;
            mapaLink.target = "_blank";
            mapaLink.rel = "noopener noreferrer";
            mapaLink.textContent = " · Ver en mapa";
            mapaCell.appendChild(mapaLink);
        }}
        tbody.appendChild(tr);

        estadoSelect.value = est;
        if (PUEDE_EDITAR_ESTADOS) {{
            estadoSelect.addEventListener("change", () => {{
                ESTADOS[d.id] = {{ partido: d.partido, estado: estadoSelect.value }};
                guardarEstadoEnSheet(d.id, d.partido, estadoSelect.value);
                estadoSelect.className = "estado-select " + estadoSelect.value;
                render();
            }});
        }}
    }});

    if (visibles === 0) {{
        tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:#607A7C;">No hay avisos con esos filtros.</td></tr>';
    }}
    document.getElementById("contador").textContent = visibles;

    const frame = document.getElementById("mapa-frame");
    const ubicacion = DATOS.find(d =>
        (!fPartido || d.partido === fPartido) && d.ubicacion_texto
    );
    if (ubicacion) {{
        const consultaMapa = ubicacion.place_id
            ? `place_id:${{encodeURIComponent(ubicacion.place_id)}}`
            : `${{ubicacion.ubicacion_texto}}, ${{ubicacion.partido}}, Buenos Aires, Argentina`;
        frame.src = `https://maps.google.com/maps?q=${{encodeURIComponent(consultaMapa)}}&output=embed`;
        frame.hidden = false;
        document.getElementById("mapa-vacio").hidden = true;
    }} else {{
        frame.removeAttribute("src");
        frame.hidden = true;
        document.getElementById("mapa-vacio").hidden = false;
    }}
}}

selPartido.addEventListener("change", render);
document.getElementById("f-estado").addEventListener("change", render);
document.getElementById("f-desde").addEventListener("change", render);
document.getElementById("f-hasta").addEventListener("change", render);
document.getElementById("btn-reset").addEventListener("click", () => {{
    selPartido.value = "";
    document.getElementById("f-estado").value = "";
    document.getElementById("f-desde").value = "";
    document.getElementById("f-hasta").value = "";
    render();
}});
cargarEstadosDesdeSheet();
render();
</script>
</body>
</html>"""

    with open(ruta, "w", encoding="utf-8") as fh:
        fh.write(doc)

def main(fuentes=None, output_dir=None):
    fecha = dt.date.today().isoformat()
    todos, estados = [], []
    fuentes_a_revisar = FUENTES if fuentes is None else fuentes
    ruta_salida = Path(output_dir) if output_dir is not None else Path(".")
    ruta_salida.mkdir(parents=True, exist_ok=True)

    for fuente in fuentes_a_revisar:
        nombre = fuente["partido"]
        if not fuente["url"]:
            estados.append((nombre, "Sin URL configurada (completar en FUENTES)"))
            continue
        print(f"Revisando {nombre}...")
        avisos, estado = revisar_fuente(fuente, fecha)
        todos.extend(avisos)
        estados.append((nombre, f"{estado} - {len(avisos)} avisos"))
        import time; time.sleep(PAUSA_ENTRE_SITIOS)

    api_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    limite_geocodificaciones = max(
        0, int(os.environ.get("BUSCADOR_MAX_GEOCODIFICACIONES", "1"))
    )
    if not api_key and any(f.get("ubicacion_texto") for f in todos):
        print("GOOGLE_MAPS_API_KEY no está configurada; se omite la geocodificación.")
    elif api_key:
        intentos_geocodificacion = 0
        for aviso in todos:
            if not aviso.get("ubicacion_texto"):
                continue
            if intentos_geocodificacion >= limite_geocodificaciones:
                break
            intentos_geocodificacion += 1
            try:
                aviso["place_id"] = geocodificar_ubicacion(
                    aviso["ubicacion_texto"],
                    aviso["partido"],
                    api_key,
                ) or ""
            except RuntimeError as exc:
                print(f"No se pudo validar la ubicación de un aviso: {exc}")

    csv_ruta = ruta_salida / f"resultados_{fecha}.csv"
    html_ruta = ruta_salida / f"reporte_ingenieria_{fecha}.html"
    guardar_csv(todos, csv_ruta)
    guardar_html(todos, estados, html_ruta, fecha)
    print(f"\nListo: {len(todos)} avisos.")
    print(f"Reporte: {html_ruta}\nCSV: {csv_ruta}")


if __name__ == "__main__":
    sys.exit(main())
