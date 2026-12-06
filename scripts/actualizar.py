"""Alertas FEN — cruza los avisos de lluvia de SENAMHI con las ciudades de ubicaciones.json.

Uso:
  python3 scripts/actualizar.py                 # actualiza datos e index.html (sin correo)
  python3 scripts/actualizar.py --correo        # además envía correo si hay naranja/rojo
  python3 scripts/actualizar.py --forzar-correo # envía correo aunque no haya naranja/rojo (prueba)

Solo usa la librería estándar de Python. Variables de entorno para el correo:
  SMTP_USER, SMTP_PASS, MAIL_TO (separados por coma), opcional SMTP_HOST (smtp.gmail.com), SMTP_PORT (465), PAGINA_URL
"""
import argparse
import datetime as dt
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
LIMA = dt.timezone(dt.timedelta(hours=-5))
# En macOS, el Python de python.org no trae certificados: se suman los del sistema.
SSL_CTX = ssl.create_default_context()
if sys.platform == "darwin" and Path("/etc/ssl/cert.pem").exists():
    SSL_CTX.load_verify_locations("/etc/ssl/cert.pem")
UA = {"User-Agent": "Mozilla/5.0 (alertas-fen; +https://github.com)"}

URL_LISTA = "https://www.senamhi.gob.pe/?p=aviso-meteorologico"
URL_WFS = ("https://idesep.senamhi.gob.pe/geoserver/g_aviso/ows?service=WFS&version=1.0.0&request=GetFeature"
           "&typeName=g_aviso:view_aviso&outputFormat=application/json&viewparams=qry:{nro}_{dia}_{anio}"
           "&cql_filter=" + urllib.parse.quote("cod_even<>13"))
URL_AVISO = "https://www.senamhi.gob.pe/?p=aviso-meteorologico-vigente&a={anio}&b={id}&c=00&d=SENA"

# Avisos que cuentan como "lluvia"
PATRON_LLUVIA = re.compile(r"PRECIPITACI|LLUVIA", re.I)
INCLUIR_LLOVIZNA = False
PATRON_LLOVIZNA = re.compile(r"LLOVIZNA", re.I)

DIAS_A_MOSTRAR = 3
MAX_MAPAS_POR_AVISO = 7
# Recorte del mapa (norte del Perú) para no publicar polígonos de todo el país
BBOX_NORTE = (-82.0, -11.2, -75.5, -3.0)  # lon_min, lat_min, lon_max, lat_max

NIVELES = {
    0: ("Sin aviso", "#94a3b8"),
    1: ("Verde", "#22a06b"),
    2: ("Amarillo", "#f5c400"),
    3: ("Naranja", "#f07c00"),
    4: ("Rojo", "#e01e1e"),
}


# ---------------------------------------------------------------- red
def descargar(url, intentos=3, timeout=90):
    ultimo = None
    for i in range(intentos):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            ultimo = e
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"No se pudo descargar {url[:90]}…: {ultimo}")


def leer_avisos():
    html = descargar(URL_LISTA)
    m = re.search(r"AVMET_FILAS\s*=\s*(\[.*?\]);", html, re.S)
    if not m:
        raise RuntimeError("No se encontró AVMET_FILAS en la página de avisos de SENAMHI (¿cambió la página?)")
    filas = json.loads(m.group(1))
    avisos = []
    for f in filas:
        flag, id_, anio, titulo, nro, emision, inicio, fin, horas, nivel = f[:10]
        if flag not in ("v", "e"):
            continue
        es_lluvia = PATRON_LLUVIA.search(titulo) or (INCLUIR_LLOVIZNA and PATRON_LLOVIZNA.search(titulo))
        if not es_lluvia:
            continue
        avisos.append({
            "id": str(id_), "anio": int(anio), "nro": int(nro), "titulo": titulo.strip(),
            "estado": "Vigente" if flag == "v" else "Emitido",
            "emision": emision, "inicio": inicio, "fin": fin, "nivel_max": int(nivel),
            "url": URL_AVISO.format(anio=anio, id=id_),
        })
    return avisos


# ---------------------------------------------------------------- geometría
def bbox_de(geom):
    xs, ys = [], []
    for poly in poligonos(geom):
        for x, y in poly[0]:
            xs.append(x)
            ys.append(y)
    return min(xs), min(ys), max(xs), max(ys)


def poligonos(geom):
    if geom["type"] == "Polygon":
        return [geom["coordinates"]]
    if geom["type"] == "MultiPolygon":
        return geom["coordinates"]
    return []


def en_anillo(x, y, anillo):
    dentro = False
    j = len(anillo) - 1
    for i in range(len(anillo)):
        xi, yi = anillo[i][0], anillo[i][1]
        xj, yj = anillo[j][0], anillo[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            dentro = not dentro
        j = i
    return dentro


def contiene(geom, x, y):
    for poly in poligonos(geom):
        if en_anillo(x, y, poly[0]) and not any(en_anillo(x, y, h) for h in poly[1:]):
            return True
    return False


def cruza_bbox(a, b):
    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])


def simplificar(geom, paso=0.01):
    """Reduce vértices (redondeo a ~1 km) para que el mapa pese poco."""
    salida = []
    for poly in poligonos(geom):
        anillos = []
        for anillo in poly:
            pts, ult = [], None
            for x, y in anillo:
                p = (round(round(x / paso) * paso, 3), round(round(y / paso) * paso, 3))
                if p != ult:
                    pts.append(p)
                    ult = p
            if len(pts) >= 4:
                anillos.append(pts)
        if anillos:
            salida.append(anillos)
    return {"type": "MultiPolygon", "coordinates": salida}


def fecha_lima(iso_utc):
    t = dt.datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
    return t.astimezone(LIMA).date().isoformat()


def nivel_num(txt):
    m = re.search(r"\d", str(txt))
    return int(m.group()) if m else 0


# ---------------------------------------------------------------- proceso
def procesar():
    ciudades = json.loads((RAIZ / "ubicaciones.json").read_text(encoding="utf-8"))
    hoy = dt.datetime.now(LIMA).date()
    fechas = [(hoy + dt.timedelta(days=i)).isoformat() for i in range(DIAS_A_MOSTRAR)]

    avisos = leer_avisos()
    errores = []
    # resultado[ciudad_id][fecha] = {"nivel": n, "avisos": [nro, ...]}
    resultado = {c["id"]: {f: {"nivel": 0, "avisos": []} for f in fechas} for c in ciudades}
    poligonos_mapa = {f: [] for f in fechas}

    for av in avisos:
        av["mapas"] = 0
        for dia in range(1, MAX_MAPAS_POR_AVISO + 1):
            url = URL_WFS.format(nro=av["nro"], dia=dia, anio=av["anio"])
            try:
                datos = json.loads(descargar(url))
            except Exception as e:  # noqa: BLE001
                errores.append(f"Aviso {av['nro']} mapa {dia}: {e}")
                break
            feats = datos.get("features") or []
            if not feats:
                break
            av["mapas"] += 1
            for ft in feats:
                pr, geom = ft["properties"], ft["geometry"]
                if not geom:
                    continue
                f = fecha_lima(pr["fech_ini"])
                if f not in poligonos_mapa:
                    continue
                n = nivel_num(pr.get("nivel"))
                bb = bbox_de(geom)
                for c in ciudades:
                    if bb[0] <= c["lon"] <= bb[2] and bb[1] <= c["lat"] <= bb[3] and contiene(geom, c["lon"], c["lat"]):
                        celda = resultado[c["id"]][f]
                        if n > celda["nivel"]:
                            celda["nivel"] = n
                        if n >= 2 and av["nro"] not in celda["avisos"]:
                            celda["avisos"].append(av["nro"])
                if n >= 2 and cruza_bbox(bb, BBOX_NORTE):
                    poligonos_mapa[f].append({"nivel": n, "aviso": av["nro"], "geom": simplificar(geom)})

    ahora = dt.datetime.now(LIMA)
    salida = {
        "actualizado": ahora.isoformat(timespec="minutes"),
        "fechas": fechas,
        "niveles": {str(k): {"nombre": v[0], "color": v[1]} for k, v in NIVELES.items()},
        "ciudades": [dict(c, dias=resultado[c["id"]]) for c in ciudades],
        "avisos": [{k: v for k, v in a.items()} for a in avisos],
        "poligonos": poligonos_mapa,
        "errores": errores,
        "fuente": URL_LISTA,
    }
    return salida


def escribir(salida):
    sin_poligonos = {k: v for k, v in salida.items() if k != "poligonos"}
    (RAIZ / "data").mkdir(exist_ok=True)
    (RAIZ / "data" / "historico").mkdir(exist_ok=True)
    texto = json.dumps(sin_poligonos, ensure_ascii=False, indent=1)
    (RAIZ / "data" / "alertas.json").write_text(texto + "\n", encoding="utf-8")
    (RAIZ / "data" / "historico" / f"{salida['fechas'][0]}.json").write_text(texto + "\n", encoding="utf-8")

    plantilla = (RAIZ / "plantilla" / "index.template.html").read_text(encoding="utf-8")
    datos = json.dumps(salida, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = plantilla.replace("/*__DATOS__*/null", datos)
    (RAIZ / "index.html").write_text(html, encoding="utf-8")


# ---------------------------------------------------------------- correo
def criticas(salida, umbral=3):
    filas = []
    for c in salida["ciudades"]:
        for f in salida["fechas"]:
            d = c["dias"][f]
            if d["nivel"] >= umbral:
                filas.append((c, f, d))
    return filas


def enviar_correo(salida, forzar=False):
    filas = criticas(salida)
    if not filas and not forzar:
        print("Correo: no hay ciudades en naranja/rojo, no se envía.")
        return
    user, pwd, to = os.getenv("SMTP_USER"), os.getenv("SMTP_PASS"), os.getenv("MAIL_TO")
    if not (user and pwd and to):
        print("Correo: faltan SMTP_USER / SMTP_PASS / MAIL_TO, se omite el envío.")
        return
    url = os.getenv("PAGINA_URL", "")
    titulos = {a["nro"]: a["titulo"].title() for a in salida["avisos"]}
    dias_es = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]

    def fmt(f):
        d = dt.date.fromisoformat(f)
        return f"{dias_es[d.weekday()]} {d.day:02d}/{d.month:02d}"

    n_rojo = len({c["id"] for c, _, d in filas if d["nivel"] == 4})
    n_nar = len({c["id"] for c, _, d in filas if d["nivel"] == 3})
    asunto = f"Alertas FEN · Lluvias norte · {n_rojo} ciudad(es) en rojo, {n_nar} en naranja" if filas \
        else "Alertas FEN · Prueba de correo"

    filas_html = "".join(
        f"<tr><td style='padding:6px 10px;border-bottom:1px solid #e5e7eb'><b>{c['ciudad']}</b> "
        f"<span style='color:#64748b'>({c['departamento']})</span></td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #e5e7eb'>{fmt(f)}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #e5e7eb'><span style='background:{NIVELES[d['nivel']][1]};"
        f"color:#fff;border-radius:4px;padding:2px 8px;font-weight:600'>{NIVELES[d['nivel']][0]}</span></td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #e5e7eb;color:#475569'>"
        f"{'; '.join('N° %s %s' % (n, titulos.get(n, '')) for n in d['avisos'])}</td></tr>"
        for c, f, d in filas
    ) or "<tr><td colspan=4 style='padding:8px'>Sin ciudades en naranja o rojo (correo de prueba).</td></tr>"

    html = f"""<div style="font-family:Arial,Helvetica,sans-serif;color:#0f172a;max-width:720px">
<h2 style="margin:0 0 4px">Alertas FEN · Lluvias en el norte</h2>
<p style="margin:0 0 14px;color:#475569">Actualizado {salida['actualizado'].replace('T', ' ')} (hora Lima). Fuente: SENAMHI.</p>
<table style="border-collapse:collapse;width:100%;font-size:14px">
<tr style="background:#f1f5f9;text-align:left"><th style="padding:6px 10px">Ciudad</th><th style="padding:6px 10px">Día</th>
<th style="padding:6px 10px">Nivel</th><th style="padding:6px 10px">Aviso SENAMHI</th></tr>{filas_html}</table>
{f'<p style="margin-top:16px"><a href="{url}">Ver el tablero completo</a></p>' if url else ''}
</div>"""
    texto = "\n".join(f"- {c['ciudad']} ({c['departamento']}) {fmt(f)}: {NIVELES[d['nivel']][0]}" for c, f, d in filas)

    msg = EmailMessage()
    msg["Subject"] = asunto
    msg["From"] = f"Alertas FEN <{user}>"
    destinatarios = [x.strip() for x in to.split(",") if x.strip()]
    msg["To"] = user
    msg["Bcc"] = ", ".join(destinatarios)
    msg.set_content(f"Alertas FEN · Lluvias en el norte\n\n{texto or 'Correo de prueba.'}\n\n{url}")
    msg.add_alternative(html, subtype="html")
    host, port = os.getenv("SMTP_HOST", "smtp.gmail.com"), int(os.getenv("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context()) as s:
        s.login(user, pwd)
        s.send_message(msg)
    print(f"Correo enviado a {len(destinatarios)} destinatario(s).")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--correo", action="store_true", help="enviar correo si hay naranja/rojo")
    ap.add_argument("--forzar-correo", action="store_true", help="enviar correo de prueba siempre")
    args = ap.parse_args()

    try:
        salida = procesar()
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)  # se conserva la última página buena
    escribir(salida)

    print(f"Actualizado {salida['actualizado']} · avisos de lluvia: {len(salida['avisos'])}")
    for c in salida["ciudades"]:
        print(f"  {c['ciudad']:<10} " + "  ".join(
            f"{f[5:]}:{NIVELES[c['dias'][f]['nivel']][0]:<9}" for f in salida["fechas"]))
    for e in salida["errores"]:
        print("  ERROR:", e)

    if args.correo or args.forzar_correo:
        enviar_correo(salida, forzar=args.forzar_correo)


if __name__ == "__main__":
    main()
