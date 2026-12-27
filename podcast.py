"""Guion de Muse (Drive o Gmail) -> voz (Google Cloud) -> MP3 + RSS (GitHub Pages)."""
import base64, email, email.policy, hashlib, html, imaplib, json, os, re, shutil, subprocess, sys, time, wave
import io, urllib.error, urllib.parse, urllib.request, zipfile
from datetime import datetime, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr
from zoneinfo import ZoneInfo

CFG = json.loads(Path("config.json").read_text("utf-8"))
ZONA = ZoneInfo("Europe/Madrid")
USO = {"caracteres": 0, "segundos_gemini": 0}
HISTORIAL, WEB = Path("episodios.json"), Path("web")


def drive(ruta, **parametros):
    pet = urllib.request.Request(
        f"https://www.googleapis.com/drive/v3/files{ruta}?{urllib.parse.urlencode(parametros)}",
        headers={"X-Goog-Api-Key": os.environ["GOOGLE_TTS_KEY"]})
    try:
        with urllib.request.urlopen(pet, timeout=60) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        sys.exit(f"Google Drive respondió {e.code}: {e.read().decode()[:500]}")


def listar(carpeta, nivel=0):
    """Archivos de la carpeta y de sus subcarpetas (año, mes...)."""
    elementos = json.loads(drive("", q=f"'{carpeta}' in parents and trashed = false",
                                 orderBy="modifiedTime desc", pageSize=200,
                                 fields="files(id,name,mimeType,createdTime,modifiedTime)"))["files"]
    archivos = []
    for e in elementos:
        if e["mimeType"] != "application/vnd.google-apps.folder":
            archivos.append(e)
        elif nivel < 4:
            archivos += listar(e["id"], nivel + 1)
    return archivos


def leer_drive(hoy):
    """Devuelve el guion más reciente de la carpeta, si se ha creado o cambiado hoy."""
    # admite tanto el identificador como el enlace completo de la carpeta
    raiz = re.search(r"[-\w]{20,}", os.environ["DRIVE_FOLDER"]).group()
    # al subir un archivo, Drive conserva su fecha antigua: vale la más reciente de las dos
    reciente = lambda a: max(a["createdTime"], a["modifiedTime"])
    archivos = sorted(listar(raiz), key=reciente, reverse=True)
    incompletos = []
    if not archivos:
        sys.exit("No veo archivos en la carpeta de Drive: está vacía o no se comparte con «Cualquier persona con el enlace».")
    for a in archivos:
        fecha = datetime.fromisoformat(reciente(a).replace("Z", "+00:00")).astimezone(ZONA)
        if fecha.date() != hoy:
            continue
        tipo, ident = a["mimeType"], "/" + a["id"]
        if tipo == "application/vnd.google-apps.document":
            t = drive(ident + "/export", mimeType="text/plain").decode("utf-8-sig")
        elif tipo.startswith("text/"):
            t = drive(ident, alt="media").decode("utf-8-sig")
        elif a["name"].lower().endswith(".docx"):
            xml = zipfile.ZipFile(io.BytesIO(drive(ident, alt="media"))).read("word/document.xml").decode()
            t = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"</w:p>|<w:br[^>]*>", "\n\n", xml)))
        else:
            print(f"Ignoro «{a['name']}»: formato no compatible ({tipo}).")
            continue
        t = t.replace("\r", "")
        falta = faltan(apartados(t))
        if falta:
            incompletos.append(f"«{a['name']}» (falta {', '.join(falta)})")
            continue
        print(f"Guion encontrado: {a['name']}")
        return t
    if incompletos:
        sys.exit("Hay guiones de hoy, pero sin el formato correcto: " + "; ".join(incompletos))
    return None


def leer_correo(hoy):
    """Busca en Enviados el guion de hoy. Solo tu cuenta puede escribir ahí."""
    imap = imaplib.IMAP4_SSL("imap.gmail.com")
    imap.login(os.environ["GMAIL_USER"], os.environ["GMAIL_APP_PASSWORD"].replace(" ", ""))
    try:
        carpetas = [c.decode() for c in imap.list()[1]]
        enviados = next(c for c in carpetas if "\\Sent" in c).split(' "/" ')[-1]
        imap.select(enviados, readonly=True)
        ingles = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        ayer = hoy - timedelta(days=1)
        desde = f"{ayer.day:02d}-{ingles[ayer.month - 1]}-{ayer.year}"
        ids = imap.search(None, "SINCE", desde, "SUBJECT", '"GUION PODCAST"')[1][0].split()
        for i in reversed(ids):
            msg = email.message_from_bytes(imap.fetch(i, "(RFC822)")[1][0][1], policy=email.policy.default)
            if parsedate_to_datetime(msg["Date"]).astimezone(ZONA).date() == hoy:
                return texto(msg)
    finally:
        imap.logout()
    return None


def texto(msg):
    parte = msg.get_body(preferencelist=("plain", "html"))
    t = parte.get_content()
    if parte.get_content_type() == "text/html":
        t = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d)>", "\n", t)))
    return t.replace("\r", "")


def apartados(t):
    """Divide el guion en TITULO, DESCRIPCION, GUION y FUENTES."""
    trozos = re.split(r"(?mi)^[\s*#]*(T[ÍI]TULO|DESCRIPCI[ÓO]N|GUI[ÓO]N|FUENTES)[ \t*]*(?::|$)[\s*]*", t)
    quitar = str.maketrans("ÍÓ", "IO")
    return {k.upper().translate(quitar): v.strip() for k, v in zip(trozos[1::2], trozos[2::2])}


def faltan(d):
    return [k for k in ("TITULO", "DESCRIPCION", "GUION") if not d.get(k)]


def separar(t):
    """Comprueba y limpia el guion antes de locutarlo."""
    d = apartados(t)
    if faltan(d):
        sys.exit(f"Al guion le faltan apartados: {', '.join(faltan(d))}")
    d["TITULO"], d["DESCRIPCION"] = sin_marcas(d["TITULO"]), sin_marcas(d["DESCRIPCION"])
    d["TITULO"] = " ".join(d["TITULO"].replace("*", "").split())
    guion = re.sub(r"https?://\S+|[*#_`]", "", d["GUION"])
    d["GUION"] = "\n".join(" ".join(p.split()) for p in re.split(r"\n\s*\n", guion) if p.strip())
    if not 500 <= len(d["GUION"]) <= CFG["max_caracteres"]:
        sys.exit(f"Guion de {len(d['GUION'])} caracteres, fuera de lo previsto. No se publica.")
    return d


def trocear(guion, limite=3500):
    """Google admite 5000 bytes por petición: cortamos por frases."""
    trozos, actual = [], ""
    for frase in re.split(r"(?<=[.!?…])\s+", guion):
        if actual and len((actual + " " + frase).encode()) > limite:
            trozos.append(actual)
            actual = ""
        actual = (actual + " " + frase).strip()
    return trozos + [actual]


def locutar(trozo):
    cuerpo = {"input": {"text": trozo},
              "voice": {"languageCode": CFG["voz"][:5], "name": CFG["voz"]},
              "audioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": 24000}}
    pet = urllib.request.Request(
        "https://texttospeech.googleapis.com/v1/text:synthesize", json.dumps(cuerpo).encode(),
        {"Content-Type": "application/json", "X-Goog-Api-Key": os.environ["GOOGLE_TTS_KEY"]})
    try:
        with urllib.request.urlopen(pet, timeout=180) as r:
            audio = base64.b64decode(json.load(r)["audioContent"])
            USO["caracteres"] += len(trozo)
            return audio
    except urllib.error.HTTPError as e:
        sys.exit(f"Google TTS respondió {e.code}: {e.read().decode()[:500]}")


ESTILO = "cercano y despierto, ritmo ágil y natural, como quien se lo cuenta a un amigo, sin sobreactuar"
# gestos que Gemini sabe interpretar y encajan en un informativo
GESTOS = {"short pause", "long pause", "breath", "exhales", "sigh", "chuckle", "laugh", "gasp", "phew",
          "throat-clearing"}
TONO = r"\[\s*TONO\s*:\s*([^\]]*)\]"


def filtrar_gestos(t):
    """Deja solo las etiquetas <...> conocidas, para que ninguna otra se lea en voz alta."""
    return re.sub(r"<\s*/?\s*([^<>]{1,30}?)\s*>",
                  lambda m: f"<{m[1].lower()}>" if m[1].lower() in GESTOS else "", t)


def sin_marcas(t):
    """Texto limpio para la voz de reserva, sin [TONO: ...] ni etiquetas <...>."""
    return " ".join(re.sub(r"<[^<>]{1,30}>", " ", re.sub(TONO, " ", t, flags=re.I)).split())


def gemini(ruta, cuerpo=None):
    pet = urllib.request.Request(
        "https://generativelanguage.googleapis.com/v1beta/" + ruta, json.dumps(cuerpo).encode() if cuerpo else None,
        {"Content-Type": "application/json", "x-goog-api-key": os.environ.get("GEMINI_API_KEY", "")})
    for espera in (15, 30, 60, None):
        try:
            with urllib.request.urlopen(pet, timeout=300) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            detalle = e.read().decode()[:400]
            if espera is None or e.code not in (429, 500, 502, 503, 504):
                raise RuntimeError(f"Gemini respondió {e.code}: {detalle}")
        except OSError as e:
            if espera is None:
                raise RuntimeError(f"Sin conexión con Gemini: {e}")
        time.sleep(espera)


def buscar_audio(x):
    if isinstance(x, dict):
        if x.get("type") == "audio" and x.get("data"):
            return x["data"]
        x = list(x.values())
    if isinstance(x, list):
        return next((a for y in x if (a := buscar_audio(y))), None)


def voces_gemini(nombres):
    """Traduce los nombres de voz a los identificadores que pide la API."""
    voces, pagina = {}, ""
    while True:
        consulta = {"language_code": "es-ES", "page_size": 1000} | ({"page_token": pagina} if pagina else {})
        r = gemini("voices?" + urllib.parse.urlencode(consulta))
        voces |= {str(v.get("display_name")).lower(): v["id"] for v in r.get("voices", [])}
        pagina = r.get("next_page_token")
        if not pagina:
            break
    faltan_voces = [n for n in nombres if n.lower() not in voces]
    if faltan_voces:
        raise RuntimeError(f"No encuentro estas voces de España: {', '.join(faltan_voces)}")
    return [voces[n.lower()] for n in nombres]


def locutar_gemini(parte, voz, destino):
    """Una noticia por petición. Cada [TONO: ...] cambia la interpretación desde ese punto."""
    piezas = re.split(TONO, parte, flags=re.I)
    textos = [("", piezas[0])] + list(zip(piezas[1::2], piezas[2::2]))
    contenido = []
    for tono, t in textos:
        if t.strip():
            estilo = CFG.get("estilo_voz", ESTILO) + (f". En este fragmento: {tono.strip()}" if tono.strip() else "")
            contenido.append({"type": "text", "text": " ".join(filtrar_gestos(t).split()),
                              "annotations": [{"type": "speech_metadata", "style": estilo.strip()}]})
    audio = buscar_audio(gemini("interactions", {
        "model": CFG.get("modelo_gemini", "gemini-3.8-flash-tts"),
        "input": [{"type": "user_input", "content": contenido}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": voz}]}}))
    if not audio:
        raise RuntimeError("Gemini ha respondido sin audio")
    Path("gemini.wav").write_bytes(base64.b64decode(audio))
    # mismo volumen para todos los presentadores
    ffmpeg("-i", "gemini.wav", "-af", "loudnorm=I=-18:TP=-2", "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", destino)
    segundos = duracion(destino)
    letras = len(sin_marcas(parte))
    if not letras / 40 < segundos < letras / 6 + 5:
        raise RuntimeError(f"Audio de {segundos:.0f} s para {letras} caracteres: parece cortado o repetido")
    USO["segundos_gemini"] += segundos


def grabar_partes(partes, nombres):
    """Graba parte0.wav, parte1.wav... Con varias voces, se turnan; la primera abre y cierra."""
    if nombres:
        try:
            voces = voces_gemini(nombres)
            for i, parte in enumerate(partes):
                turno = 0 if i in (0, len(partes) - 1) else (i - 1) % len(voces)
                locutar_gemini(parte, voces[turno], f"parte{i}.wav")
                print(f"Parte {i + 1} de {len(partes)}: {nombres[turno]}")
            return
        except RuntimeError as e:
            if os.environ.get("PRUEBA"):
                sys.exit(str(e))
            print(f"AVISO: {e}. Uso la voz de reserva, {CFG['voz']}, en todo el episodio.")
    for i, parte in enumerate(partes):
        trozos = trocear(sin_marcas(parte))
        for n, trozo in enumerate(trozos):
            Path(f"trozo{n}.wav").write_bytes(locutar(trozo))
        Path("trozos.txt").write_text("\n".join(f"file 'trozo{n}.wav'" for n in range(len(trozos))))
        ffmpeg("-f", "concat", "-i", "trozos.txt", "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", f"parte{i}.wav")


def grabar_voz(guion):
    """Locuta el guion en voz.wav. Devuelve la duración de cada parte entre [PAUSA]."""
    partes = [p.strip() for p in re.split(r"\[\s*PAUSA\s*\]", guion, flags=re.I)
              if sin_marcas(p)]
    grabar_partes(partes, CFG.get("voces_gemini", []))
    with wave.open("hueco.wav", "wb") as w:
        w.setparams((1, 2, 24000, 0, "NONE", ""))
        w.writeframes(bytes(int(24000 * CFG["segundos_pausa"]) * 2))
    Path("lista.txt").write_text("\nfile 'hueco.wav'\n".join(f"file 'parte{i}.wav'" for i in range(len(partes))))
    ffmpeg("-f", "concat", "-i", "lista.txt", "voz.wav")
    return [duracion(f"parte{i}.wav") for i in range(len(partes))]


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)


def duracion(archivo):
    return float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(archivo)]))


def coste_gemini():
    """Estimación: 25 tokens por segundo; 9 $ por millón en 2026 y 18 $ desde 2027."""
    precio = 9 if datetime.now(ZONA).year < 2027 else 18
    return USO["segundos_gemini"] * 25 * precio / 1_000_000


def tramos_musica(duraciones, total):
    """Momentos (inicio, fin) en que suena la música: entrada, transiciones y cierre."""
    if CFG.get("modo_musica") == "continua":
        return [(0, total)]
    intro, pausa, cola = CFG["segundos_intro"], CFG["segundos_pausa"], 3
    pausas, t = [], intro
    for d in duraciones[:-1]:
        t += d
        pausas.append(t)
        t += pausa
    fin_voz = total - CFG["segundos_cierre"]
    # la entrada acompaña al saludo si es corto; el cierre, a la despedida
    con_saludo = bool(pausas) and duraciones[0] <= 40
    entrada = (0, pausas.pop(0) + pausa + cola if con_saludo else intro + 8)
    con_despedida = bool(pausas) and duraciones[-1] <= 40
    cierre = (pausas.pop() if con_despedida else max(entrada[1], fin_voz - 4), total)
    return [entrada] + [(p, p + pausa + cola) for p in pausas] + [cierre]


def montar(guion, destino):
    """Une voz y música. Sin archivo musica.* en la carpeta, sale solo la voz."""
    duraciones = grabar_voz(guion)
    salida = ["-ar", "44100", "-ac", "1", "-b:a", "96k", str(destino)]
    musica = next(iter(sorted(Path(".").glob("musica.*"))), None)
    if musica is None:
        ffmpeg("-i", "voz.wav", "-af", "loudnorm=I=-16:TP=-1.5", *salida)
    else:
        intro, cierre = CFG["segundos_intro"], CFG["segundos_cierre"]
        total = intro + duracion("voz.wav") + cierre
        tramos = tramos_musica(duraciones, total)
        largo = duracion(musica)
        filtro = (
            f"[0:a]aresample=44100,aformat=channel_layouts=mono,loudnorm=I=-16:TP=-1.5,aresample=44100,"
            f"adelay={int(intro * 1000)}:all=1,apad=pad_dur={cierre},asplit[voz][llave];"
            f"[1:a]aresample=44100,aformat=channel_layouts=mono,volume={CFG['volumen_musica']},"
            f"asplit={len(tramos)}" + "".join(f"[c{i}]" for i in range(len(tramos))) + ";")
        for i, (ini, fin) in enumerate(tramos):
            # cada tramo entra por un punto distinto de la pieza, para que no suene siempre igual
            desde, dura = i * 10.909 % largo, fin - ini
            salida_suave = min(cierre if fin >= total else 4, dura / 2)
            filtro += (f"[c{i}]atrim={desde}:{desde + dura},asetpts=PTS-STARTPTS,afade=t=in:d=0.3,"
                       f"afade=t=out:st={dura - salida_suave}:d={salida_suave},"
                       f"adelay={int(ini * 1000)}:all=1[m{i}];")
        filtro += (
            "".join(f"[m{i}]" for i in range(len(tramos))) +
            f"amix=inputs={len(tramos)}:duration=longest:normalize=0,apad=whole_dur={total}[fondo];"
            # la voz comprime la música: baja al hablar y sube en los huecos
            "[fondo][llave]sidechaincompress=threshold=0.01:ratio=2:attack=80:release=500[baja];"
            "[voz][baja]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.84:level=0")
        ffmpeg("-i", "voz.wav", "-stream_loop", "-1", "-i", str(musica),
               "-filter_complex", filtro, "-t", str(total), *salida)
    return round(duracion(destino))


def titulo_feed(e):
    """Título público: NOMBRE (27-12-2026): Titular"""
    formato = CFG.get("formato_titulo", CFG["nombre"].upper() + " ({fecha}): {titular}")
    fecha = "-".join(reversed(e["fecha"].split("-")))
    # por si Muse repite el nombre del podcast delante del titular
    titular = re.sub(rf"^(?:{re.escape(CFG['nombre'])}|IA al día)\s*(\([^)]*\))?\s*[,:.|–—-]*\s*", "", e["titulo"], flags=re.I) or e["titulo"]
    return formato.replace("{fecha}", fecha).replace("{titular}", titular)


def nombre_portada():
    """El nombre cambia con la imagen, para que Spotify detecte una portada nueva."""
    return f"portada-{hashlib.sha256(Path('portada.jpg').read_bytes()).hexdigest()[:8]}.jpg"


def crear_rss(episodios):
    base = CFG["url"].rstrip("/")
    items = "".join(f"""
<item><title>{escape(titulo_feed(e))}</title>
<description>{escape(e['descripcion'])}</description>
<enclosure url={quoteattr(f"{base}/{e['archivo']}")} length="{e['bytes']}" type="audio/mpeg"/>
<guid isPermaLink="false">{e['fecha']}</guid><pubDate>{e['publicado']}</pubDate>
<itunes:duration>{e['segundos']}</itunes:duration><itunes:explicit>false</itunes:explicit></item>"""
                    for e in episodios)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:atom="http://www.w3.org/2005/Atom">
<channel><title>{escape(CFG['nombre'])}</title><link>{escape(base)}/</link>
<atom:link href={quoteattr(base + '/feed.xml')} rel="self" type="application/rss+xml"/>
<description>{escape(CFG['descripcion'])}</description><language>es-es</language>
<itunes:author>{escape(CFG['autor'])}</itunes:author><itunes:explicit>false</itunes:explicit>
<itunes:owner><itunes:name>{escape(CFG['autor'])}</itunes:name><itunes:email>{escape(CFG['correo_publico'])}</itunes:email></itunes:owner>
<itunes:image href={quoteattr(base + '/' + nombre_portada())}/>
<itunes:category text="News"><itunes:category text="Tech News"/></itunes:category>{items}
</channel></rss>
"""


def prueba():
    """Montaje corto (saludo, dos noticias y despedida) sin publicar nada."""
    CFG["voces_gemini"] = [v.strip() for v in os.environ["PRUEBA"].split(",") if v.strip()]
    t = (leer_drive(datetime.now(ZONA).date()) if os.environ.get("DRIVE_FOLDER") else None) \
        or Path("guion-de-prueba.txt").read_text("utf-8")
    partes = re.split(r"\[\s*PAUSA\s*\]", separar(t)["GUION"], flags=re.I)
    corto = partes[:3] + partes[-1:] if len(partes) > 4 else partes
    print(f"Duración: {montar('[PAUSA]'.join(corto), 'prueba.mp3')} s, unos {coste_gemini():.2f} $")


def main():
    ahora = datetime.now(ZONA)
    fecha = ahora.date().isoformat()
    episodios = json.loads(HISTORIAL.read_text("utf-8")) if HISTORIAL.exists() else []
    gastado = 0  # caracteres de intentos anteriores del mismo día
    if os.environ.get("REPETIR") == "true":
        gastado = sum(e.get("caracteres", 0) for e in episodios if e["fecha"] == fecha)
        episodios = [e for e in episodios if e["fecha"] != fecha]
    if any(e["fecha"] == fecha for e in episodios):
        return print("El episodio de hoy ya está publicado.")
    recibido = (leer_drive if os.environ.get("DRIVE_FOLDER") else leer_correo)(ahora.date())
    if not recibido:
        if ahora.hour >= CFG["hora_limite"]:
            sys.exit("No ha llegado el guion de hoy. Revisa la tarea de Muse.")
        return print("Aún no hay guion; se reintentará en la próxima ejecución.")
    d = separar(recibido)
    WEB.mkdir(exist_ok=True)
    # al rehacer un episodio, el audio cambia de nombre para que las plataformas lo vuelvan a descargar
    repetido = os.environ.get("REPETIR") == "true"
    archivo = f"{fecha}-{ahora:%H%M}.mp3" if repetido else f"{fecha}.mp3"
    shutil.copy("portada.jpg", WEB / nombre_portada())
    segundos = montar(d["GUION"], WEB / archivo)
    descripcion = d["DESCRIPCION"] + "\n\n" + CFG["aviso_ia"]
    if d.get("FUENTES"):
        descripcion += "\n\nFuentes:\n" + d["FUENTES"]
    episodios.insert(0, {"fecha": fecha, "titulo": d["TITULO"], "descripcion": descripcion,
                         "archivo": archivo, "bytes": (WEB / archivo).stat().st_size,
                         "segundos": segundos,
                         "caracteres": gastado + USO["caracteres"], "publicado": format_datetime(ahora)})
    episodios = episodios[:CFG["max_episodios"]]
    HISTORIAL.write_text(json.dumps(episodios, ensure_ascii=False, indent=1), "utf-8")
    (WEB / "feed.xml").write_text(crear_rss(episodios), "utf-8")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"nuevo={archivo}\n")
    if USO["segundos_gemini"]:
        print(f"Voz de Gemini: {USO['segundos_gemini'] / 60:.1f} min, unos {coste_gemini():.2f} $ de tu saldo")
    mes = sum(e.get("caracteres", 0) for e in episodios if e["fecha"][:7] == fecha[:7])
    print(f"Creado {archivo}: {segundos // 60} min {segundos % 60} s")
    print(f"Voz de Google: {USO['caracteres']:,} caracteres en este audio; {mes:,} anotados este mes "
          f"({mes / 10_000:.1f} % del millón gratuito)")


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)  # registro en orden
    prueba() if os.environ.get("PRUEBA") else main()
