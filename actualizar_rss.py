#!/usr/bin/env python3
"""Actualiza el RSS de Bolsamanía conservando hasta 1.000 noticias."""
import copy
import hashlib
import os
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path

FUENTE = "https://www.bolsamania.com/rss/generarRss2.php"
ARCHIVO = Path(__file__).resolve().with_name("rss.xml")
MAX_NOTICIAS = 1000
ESPERAS = (15, 30, 60, 120)
TIMEOUT = 60
MAX_BYTES = 20 * 1024 * 1024
REINTENTABLES = {408, 429, 500, 502, 503, 504}

for prefijo, uri in {
    "atom": "http://www.w3.org/2005/Atom",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "media": "http://search.yahoo.com/mrss/",
}.items():
    ET.register_namespace(prefijo, uri)


def validar_rss(contenido, exigir_noticias=True):
    raiz = ET.fromstring(contenido)
    canal = raiz.find("channel")
    if raiz.tag != "rss" or canal is None:
        raise ValueError("La respuesta no es un RSS válido.")
    if exigir_noticias and not canal.findall("item"):
        raise ValueError("El RSS de origen está vacío.")
    return raiz


def espera_reintento(error, segundos):
    if isinstance(error, urllib.error.HTTPError):
        valor = error.headers.get("Retry-After") if error.headers else None
        if valor:
            try:
                espera = int(valor)
            except ValueError:
                try:
                    fecha = parsedate_to_datetime(valor)
                    if fecha.tzinfo is None:
                        fecha = fecha.replace(tzinfo=timezone.utc)
                    espera = (fecha - datetime.now(timezone.utc)).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    espera = 0
            # Si el servidor pide una pausa larga, no insistir en esta ejecución.
            if espera > 300:
                raise RuntimeError("Retry-After superior a 300 s; se conserva el RSS.")
            segundos = max(segundos, espera)
    return segundos


def descargar_rss():
    peticion = urllib.request.Request(
        FUENTE,
        headers={
            "User-Agent": "Bolsamania-RSS-Reader/1.0",
            "Accept": "application/rss+xml, application/xml, text/xml, */*;q=0.1",
        },
    )
    for intento in range(1, 6):
        try:
            print(f"Descargando RSS: intento {intento}/5", flush=True)
            with urllib.request.urlopen(peticion, timeout=TIMEOUT) as respuesta:
                contenido = respuesta.read(MAX_BYTES + 1)
            if len(contenido) > MAX_BYTES:
                raise ValueError("Respuesta demasiado grande.")
            validar_rss(contenido)
            return contenido
        except (OSError, ValueError, ET.ParseError) as error:
            print(f"Intento {intento}/5 fallido: {error}", flush=True)
            if isinstance(error, urllib.error.HTTPError):
                if error.code not in REINTENTABLES:
                    raise
            if intento == 5:
                raise
            segundos = espera_reintento(error, ESPERAS[intento - 1])
            print(f"Nuevo intento en {segundos:.0f} segundos.", flush=True)
            time.sleep(segundos)


def texto(item, etiqueta):
    return (item.findtext(etiqueta) or "").strip()


def claves(item):
    resultado = []
    guid = texto(item, "guid")
    enlace = texto(item, "link")
    if guid:
        resultado.append(("guid", guid))
    if enlace:
        resultado.append(("link", enlace))
    if not resultado:
        identificador = texto(item, "title") + "|" + texto(item, "pubDate")
        resultado.append(("fallback", identificador))
    return resultado


def fecha_item(item):
    valor = texto(item, "pubDate")
    try:
        fecha = parsedate_to_datetime(valor)
        if fecha.tzinfo is None:
            fecha = fecha.replace(tzinfo=timezone.utc)
        return fecha.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError, AttributeError):
        return None


def normalizar(item, anterior=None):
    item = copy.deepcopy(item)
    # Mantener el GUID histórico cuando la misma noticia cambia de identificador.
    previo = anterior.find("guid") if anterior is not None else None
    if previo is not None and (previo.text or "").strip():
        actual = item.find("guid")
        if actual is not None:
            item.remove(actual)
        item.append(copy.deepcopy(previo))
    elif not texto(item, "guid"):
        guid = item.find("guid")
        if guid is None:
            guid = ET.SubElement(item, "guid")
        enlace = texto(item, "link")
        if enlace:
            guid.text = enlace
            guid.set("isPermaLink", "true")
        else:
            identificador = repr(claves(item))
            guid.text = hashlib.sha256(identificador.encode("utf-8")).hexdigest()
            guid.set("isPermaLink", "false")
    fecha = fecha_item(item)
    if fecha is not None:
        item.find("pubDate").text = format_datetime(fecha, usegmt=True)
    return item


def firma(items):
    # Ignorar la indentación exterior de cada elemento.
    resultado = []
    for item in items:
        elemento = copy.deepcopy(item)
        elemento.tail = None
        ET.indent(elemento, space="  ")
        resultado.append(ET.tostring(elemento, encoding="utf-8"))
    return resultado


def combinar(nuevo, anterior=None):
    canal_nuevo = nuevo.find("channel")
    antiguos = anterior.find("channel").findall("item") if anterior is not None else []
    indice_antiguos = {}
    for item in antiguos:
        for clave in claves(item):
            indice_antiguos.setdefault(clave, item)

    resultado = []
    vistas = set()
    for item in canal_nuevo.findall("item") + antiguos:
        originales = claves(item)
        previo = next((indice_antiguos[c] for c in originales if c in indice_antiguos), None)
        limpio = normalizar(item, previo)
        aliases = set(originales + claves(limpio))
        if previo is not None:
            aliases.update(claves(previo))
        if aliases & vistas:
            continue
        if not texto(limpio, "title") and not texto(limpio, "link"):
            continue
        vistas.update(aliases)
        resultado.append(limpio)

    if not resultado:
        raise ValueError("No hay noticias válidas para publicar.")

    resultado.sort(
        key=lambda item: fecha_item(item) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    resultado = resultado[:MAX_NOTICIAS]

    if anterior is not None and firma(antiguos) == firma(resultado):
        return None, len(resultado)

    # Preservar el título, descripción y metadatos del canal ya usado por Feedly.
    raiz = copy.deepcopy(anterior if anterior is not None else nuevo)
    canal = raiz.find("channel")
    for item in canal.findall("item"):
        canal.remove(item)
    marca = canal.find("lastBuildDate")
    if marca is None:
        marca = ET.SubElement(canal, "lastBuildDate")
    marca.text = format_datetime(datetime.now(timezone.utc), usegmt=True)
    canal.extend(resultado)
    ET.indent(raiz, space="  ")
    return raiz, len(resultado)


def guardar_atomico(raiz):
    contenido = ET.tostring(raiz, encoding="utf-8", xml_declaration=True)
    validar_rss(contenido)
    temporal = None
    try:
        with tempfile.NamedTemporaryFile(dir=ARCHIVO.parent, delete=False) as fichero:
            temporal = Path(fichero.name)
            fichero.write(contenido)
            fichero.flush()
            os.fsync(fichero.fileno())
        os.chmod(temporal, 0o644)
        os.replace(temporal, ARCHIVO)
    finally:
        if temporal is not None and temporal.exists():
            temporal.unlink()


def main():
    try:
        anterior = validar_rss(ARCHIVO.read_bytes(), exigir_noticias=False) if ARCHIVO.exists() else None
        nuevo = validar_rss(descargar_rss())
        raiz, total = combinar(nuevo, anterior)
        if raiz is None:
            print(f"Sin novedades. Se mantienen {total} noticias.")
        else:
            guardar_atomico(raiz)
            print(f"RSS actualizado correctamente: {total} noticias.")
    except (OSError, ValueError, ET.ParseError, RuntimeError) as error:
        print(f"::error::No se ha podido actualizar el RSS: {error}")
        print("El archivo rss.xml anterior no se ha modificado.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
