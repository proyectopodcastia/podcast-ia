"""Guion de Muse (Drive o Gmail) -> voz (Google Cloud) -> MP3 + RSS (GitHub Pages)."""
import base64, email, email.policy, html, imaplib, json, os, re, subprocess, sys, wave
import io, urllib.error, urllib.parse, urllib.request, zipfile
from datetime import datetime, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr
from zoneinfo import ZoneInfo

CFG = json.loads(Path("config.json").read_text("utf-8"))
ZONA = ZoneInfo("Europe/Madrid")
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
                                 fields="files(id,name,mimeType,modifiedTime)"))["files"]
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
    archivos = sorted(listar(raiz), key=lambda a: a["modifiedTime"], reverse=True)
    if not archivos:
        sys.exit("No veo archivos en la carpeta de Drive: está vacía o no se comparte con «Cualquier persona con el enlace».")
    for a in archivos:
        fecha = datetime.fromisoformat(a["modifiedTime"].replace("Z", "+00:00")).astimezone(ZONA)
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
        print(f"Guion encontrado: {a['name']}")
        return t.replace("\r", "")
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


def separar(t):
    """Divide el guion en TITULO, DESCRIPCION, GUION y FUENTES."""
    trozos = re.split(r"(?mi)^[\s*#]*(T[ÍI]TULO|DESCRIPCI[ÓO]N|GUI[ÓO]N|FUENTES)[ \t*]*(?::|$)[\s*]*", t)
    quitar = str.maketrans("ÍÓ", "IO")
    d = {k.upper().translate(quitar): v.strip() for k, v in zip(trozos[1::2], trozos[2::2])}
    falta = [k for k in ("TITULO", "DESCRIPCION", "GUION") if not d.get(k)]
    if falta:
        sys.exit(f"Al guion le faltan apartados: {', '.join(falta)}")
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
            return base64.b64decode(json.load(r)["audioContent"])
    except urllib.error.HTTPError as e:
        sys.exit(f"Google TTS respondió {e.code}: {e.read().decode()[:500]}")


def grabar_voz(guion):
    """Locuta el guion en voz.wav. Cada [PAUSA] deja un hueco donde sube la música."""
    partes = [p.strip() for p in re.split(r"\[\s*PAUSA\s*\]", guion, flags=re.I) if p.strip()]
    lista = []
    with wave.open("hueco.wav", "wb") as w:
        w.setparams((1, 2, 24000, 0, "NONE", ""))
        w.writeframes(bytes(int(24000 * CFG["segundos_pausa"]) * 2))
    for parte in partes:
        if lista:
            lista.append("file 'hueco.wav'")
        for trozo in trocear(parte):
            nombre = f"trozo{len(lista)}.wav"
            Path(nombre).write_bytes(locutar(trozo))
            lista.append(f"file '{nombre}'")
    Path("lista.txt").write_text("\n".join(lista))
    ffmpeg("-f", "concat", "-i", "lista.txt", "voz.wav")


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)


def duracion(archivo):
    return float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(archivo)]))


def montar(guion, destino):
    """Une voz y música. Sin archivo musica.* en la carpeta, sale solo la voz."""
    grabar_voz(guion)
    salida = ["-ar", "44100", "-ac", "1", "-b:a", "96k", str(destino)]
    musica = next(iter(sorted(Path(".").glob("musica.*"))), None)
    if musica is None:
        ffmpeg("-i", "voz.wav", "-af", "loudnorm=I=-16:TP=-1.5", *salida)
    else:
        intro, cierre = CFG["segundos_intro"], CFG["segundos_cierre"]
        total = intro + duracion("voz.wav") + cierre
        filtro = (
            f"[0:a]aresample=44100,aformat=channel_layouts=mono,loudnorm=I=-16:TP=-1.5,aresample=44100,"
            f"adelay={int(intro * 1000)}:all=1,apad=pad_dur={cierre},asplit[voz][llave];"
            f"[1:a]aresample=44100,aformat=channel_layouts=mono,volume={CFG['volumen_musica']},"
            f"atrim=0:{total},afade=t=in:d=1,afade=t=out:st={total - cierre}:d={cierre}[fondo];"
            # la voz comprime la música: baja al hablar y sube en los huecos
            "[fondo][llave]sidechaincompress=threshold=0.01:ratio=2:attack=80:release=500[baja];"
            "[voz][baja]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.84:level=0")
        ffmpeg("-i", "voz.wav", "-stream_loop", "-1", "-i", str(musica),
               "-filter_complex", filtro, "-t", str(total), *salida)
    return round(duracion(destino))


def crear_rss(episodios):
    base = CFG["url"].rstrip("/")
    items = "".join(f"""
<item><title>{escape(e['titulo'])}</title>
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
<itunes:image href={quoteattr(base + '/portada.jpg')}/>
<itunes:category text="News"><itunes:category text="Tech News"/></itunes:category>{items}
</channel></rss>
"""


def main():
    ahora = datetime.now(ZONA)
    fecha = ahora.date().isoformat()
    episodios = json.loads(HISTORIAL.read_text("utf-8")) if HISTORIAL.exists() else []
    if os.environ.get("REPETIR") == "true":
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
    archivo = f"{fecha}.mp3"
    segundos = montar(d["GUION"], WEB / archivo)
    descripcion = d["DESCRIPCION"] + "\n\n" + CFG["aviso_ia"]
    if d.get("FUENTES"):
        descripcion += "\n\nFuentes:\n" + d["FUENTES"]
    episodios.insert(0, {"fecha": fecha, "titulo": d["TITULO"], "descripcion": descripcion,
                         "archivo": archivo, "bytes": (WEB / archivo).stat().st_size,
                         "segundos": segundos, "publicado": format_datetime(ahora)})
    episodios = episodios[:CFG["max_episodios"]]
    HISTORIAL.write_text(json.dumps(episodios, ensure_ascii=False, indent=1), "utf-8")
    (WEB / "feed.xml").write_text(crear_rss(episodios), "utf-8")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"nuevo={archivo}\n")
    print(f"Creado {archivo}: {segundos} s")


if __name__ == "__main__":
    main()
