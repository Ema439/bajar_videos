"""API para obtener enlaces .mp4 de tweets de X/Twitter. No guarda nada en disco."""
import re
from urllib.parse import urlparse

import httpx
import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

app = FastAPI(title="Descargador de videos de X")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# Acepta x.com y twitter.com (con www. o mobile.) y captura el ID del tweet
PATRON_TWEET = re.compile(
    r"^(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter)\.com/(?:i/web|[^/]+)/status/(\d+)(?:[/?#].*)?$",
    re.IGNORECASE,
)


class Peticion(BaseModel):
    url: str


def traducir_error(error: str) -> tuple[int, str]:
    """Convierte los errores de yt-dlp en mensajes claros."""
    e = error.lower()
    casos = [
        (("no video",), 404, "Este tweet no contiene ningún video."),
        (("protected", "private", "not authorized"), 403, "La cuenta es privada o protegida."),
        (("nsfw", "log in", "login", "authentication", "age"), 403,
         "X exige iniciar sesión para ver este tweet (contenido restringido)."),
        (("suspended",), 404, "La cuenta está suspendida."),
        (("not found", "404", "deleted", "unavailable"), 404, "El tweet no existe o fue eliminado."),
        (("429", "rate limit", "rate-limit"), 429, "X está limitando las consultas. Espera unos minutos."),
    ]
    for claves, codigo, mensaje in casos:
        # \b evita que "age" coincida dentro de "webpage"
        if any(re.search(rf"\b{re.escape(c)}\b", e) for c in claves):
            return codigo, mensaje
    return 502, "No se pudo leer el tweet. Inténtalo de nuevo o actualiza yt-dlp en el servidor."


@app.get("/")
def estado():
    return {"estado": "ok"}


# "def" normal (no async): FastAPI lo ejecuta en un hilo y yt-dlp no bloquea el servidor
@app.post("/obtener-video")
def obtener_video(peticion: Peticion):
    coincidencia = PATRON_TWEET.match(peticion.url.strip())
    if not coincidencia:
        raise HTTPException(400, "URL no válida. Ejemplo: https://x.com/usuario/status/123456789")

    opciones = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": 20,
        "allowed_extractors": ["twitter.*"],  # no seguir enlaces externos del tweet
    }
    try:
        with yt_dlp.YoutubeDL(opciones) as ydl:
            info = ydl.extract_info(f"https://x.com/i/status/{coincidencia[1]}", download=False)
    except yt_dlp.utils.DownloadError as error:
        raise HTTPException(*traducir_error(str(error)))
    except Exception:
        raise HTTPException(500, "Error inesperado al consultar el tweet.")

    # Un tweet con varios videos llega como lista en "entries"
    videos = [v for v in (info.get("entries") or [info]) if v]
    formatos = []
    for numero, video in enumerate(videos, start=1):
        vistos = set()
        ordenados = sorted(video.get("formats") or [],
                           key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
        for f in ordenados:
            url = f.get("url", "")
            # Solo MP4 directos: se descartan las listas HLS (.m3u8)
            if f.get("ext") != "mp4" or f.get("protocol") not in ("http", "https") or url in vistos:
                continue
            vistos.add(url)
            ancho, alto = f.get("width"), f.get("height")
            formatos.append({
                "video": numero,
                "calidad": f"{min(ancho, alto)}p" if ancho and alto else "MP4",
                "resolucion": f"{ancho}x{alto}" if ancho and alto else None,
                "url": url,
            })

    if not formatos:
        raise HTTPException(404, "Este tweet no contiene ningún video en MP4.")

    return {
        "titulo": info.get("description") or info.get("title") or "Video de X",
        "miniatura": info.get("thumbnail") or videos[0].get("thumbnail"),
        "formatos": formatos,
    }


@app.get("/descargar")
async def descargar(url: str):
    """Retransmite el video como adjunto para que el celular lo guarde (sin tocar el disco)."""
    partes = urlparse(url)
    # Solo se permite el servidor de videos de X, para no crear un proxy abierto
    if partes.scheme != "https" or partes.netloc != "video.twimg.com":
        raise HTTPException(400, "Enlace de descarga no permitido.")

    cliente = httpx.AsyncClient(timeout=30)
    try:
        respuesta = await cliente.send(cliente.build_request("GET", url), stream=True)
    except httpx.HTTPError:
        await cliente.aclose()
        raise HTTPException(502, "No se pudo conectar con X.")

    async def cerrar():
        await respuesta.aclose()
        await cliente.aclose()

    if respuesta.status_code != 200:
        await cerrar()
        raise HTTPException(502, "El enlace caducó. Busca el video otra vez.")

    cabeceras = {"Content-Disposition": 'attachment; filename="video_x.mp4"'}
    if "content-length" in respuesta.headers:
        cabeceras["Content-Length"] = respuesta.headers["content-length"]
    return StreamingResponse(respuesta.aiter_raw(), media_type="video/mp4",
                             headers=cabeceras, background=BackgroundTask(cerrar))
