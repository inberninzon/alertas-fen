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


URL_LISTA_CORTA = "https://www.senamhi.gob.pe/?p=aviso-meteorologico"
# Códigos de fenómeno (cod_fen) del GeoServer: 1 precipitaciones costa norte/sierra, 2 lluvia en la selva, 3 llovizna
FEN_LLUVIA = {"1": "Precipitaciones en la costa norte y sierra", "2": "Lluvia en la selva"}
FEN_LLOVIZNA = {"3": "Llovizna"}
URL_SONDEO = ("https://idesep.senamhi.gob.pe/geoserver/g_aviso/ows?service=WFS&version=1.0.0&request=GetFeature"
              "&typeName=g_aviso:view_aviso&outputFormat=application/json&maxFeatures=1&propertyName=nro_aviso,cod_fen,"
              "fecha_emi,fech_ini,fech_fin&viewparams=qry:{nro}_1_{anio}")


def leer_avisos(previo):
    """Devuelve (avisos, modo). Primero intenta la web de SENAMHI (trae títulos); si no responde
    (bloquea IPs fuera del Perú), recorre los números de aviso directamente en el GeoServer."""
    try:
        return leer_avisos_web(), "web"
    except Exception as e:  # noqa: BLE001
        print(f"Web de SENAMHI no disponible ({e}); se usa el GeoServer.")
        return leer_avisos_geoserver(previo), "geoserver"


def leer_avisos_geoserver(previo):
    hoy = dt.datetime.now(LIMA)
    anio = hoy.year
    base = previo.get("ultimo_nro") if previo.get("anio") == anio else None
    fenes = dict(FEN_LLUVIA, **(FEN_LLOVIZNA if INCLUIR_LLOVIZNA else {}))

    def sondear(n):
        d = json.loads(descargar(URL_SONDEO.format(nro=n, anio=anio), intentos=2, timeout=60))
        f = d.get("features") or []
        return f[0]["properties"] if f else None

    if base is None:  # sin referencia: búsqueda del último número publicado
        lo, hi = 0, 1500
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if sondear(mid):
                lo = mid
            else:
                hi = mid - 1
        base = lo
    hallados, vacios, n = {}, 0, max(1, base - 15)
    while vacios < 6:
        pr = sondear(n)
        if pr:
            hallados[n] = pr
            vacios = 0
        elif n > base:
            vacios += 1
        n += 1
    avisos = []
    for nro, pr in sorted(hallados.items()):
        if str(pr.get("cod_fen")) not in fenes:
            continue
        emi = str(pr.get("fecha_emi", ""))[:10]
        avisos.append({
            "id": "", "anio": anio, "nro": nro, "titulo": fenes[str(pr["cod_fen"])].upper(),
            "estado": "Emitido", "emision": emi, "inicio": fecha_lima(pr["fech_ini"]), "fin": "",
            "nivel_max": 0, "url": URL_LISTA_CORTA, "_ultimo": max(hallados),
        })
    return avisos


def leer_avisos_web():
    html = descargar(URL_LISTA, intentos=1, timeout=25)
    m = re.search(r"AVMET_FILAS\s*=\s*(\[.*?\]);", html, re.S)
    if not m:
        raise RuntimeError("No se encontró AVMET_FILAS en la página de avisos de SENAMHI (¿cambió la página?)")
    filas = json.loads(m.group(1))
    ultimo = max((int(f[4]) for f in filas if str(f[2]) == str(dt.datetime.now(LIMA).year)), default=0)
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
            "url": URL_AVISO.format(anio=anio, id=id_), "_ultimo": ultimo,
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


# ---------------------------------------------------------------- pronóstico en mm (referencial)
URL_PRONOSTICO = ("https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
                  "&daily=precipitation_sum,precipitation_probability_max&timezone=America%2FLima&forecast_days={dias}")


def pronostico_mm(ciudades, fechas):
    """Lluvia acumulada pronosticada (mm/día) y probabilidad máxima (%) por ciudad. Fuente: Open-Meteo (no oficial)."""
    url = URL_PRONOSTICO.format(lat=",".join(str(c["lat"]) for c in ciudades),
                                lon=",".join(str(c["lon"]) for c in ciudades), dias=len(fechas) + 1)
    datos = json.loads(descargar(url, timeout=60))
    if isinstance(datos, dict):
        datos = [datos]
    salida = {}
    for c, d in zip(ciudades, datos):
        dia = d["daily"]
        salida[c["id"]] = {
            t: {"mm": mm, "prob": pr}
            for t, mm, pr in zip(dia["time"], dia["precipitation_sum"], dia["precipitation_probability_max"])
        }
    return salida


# ---------------------------------------------------------------- activación de quebradas (SENAMHI, próximas 24 h)
URL_QUEBRADAS = ("https://idesep.senamhi.gob.pe/geoserver/g_acti_quebrada/ows?service=WFS&version=1.0.0&request=GetFeature"
                 "&typeName=g_acti_quebrada:view_av_activ_qdra&outputFormat=application/json&cql_filter={filtro}")
URL_QUEBRADAS_WEB = "https://www.senamhi.gob.pe/?p=aviso-activacion-quebrada"
RADIO_QUEBRADA_KM = 10


def _sin_tilde(t):
    return (str(t).upper().replace("Á", "A").replace("É", "E").replace("Í", "I").replace("Ó", "O")
            .replace("Ú", "U").replace("Ü", "U"))


def _km(lat1, lon1, lat2, lon2):
    import math
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(a))


def quebradas(ciudades, hoy):
    """Nivel de activación de quebradas por ciudad: el más alto entre las quebradas a <= RADIO_QUEBRADA_KM
    del centro de la ciudad, más el conteo por nivel en toda la provincia."""
    deps = sorted({_sin_tilde(c["departamento"]) for c in ciudades})
    filtro = urllib.parse.quote("nombdep IN (" + ",".join(f"'{d}'" for d in deps) + ")")
    datos = json.loads(descargar(URL_QUEBRADAS.format(filtro=filtro), timeout=120))
    feats = [f for f in (datos.get("features") or []) if f.get("geometry")]
    fechas = sorted({str(f["properties"].get("fecha", ""))[:10] for f in feats})
    fecha = fechas[-1] if fechas else None
    vigente = bool(fecha) and fecha >= hoy.isoformat()
    if not vigente:
        feats = []
    margen = RADIO_QUEBRADA_KM / 100  # ~grados, para descartar rápido
    textos, puntos = {}, []
    res = {c["id"]: {"nivel": 0, "cerca": 0, "distritos": [], "provincia": {"2": 0, "3": 0, "4": 0}} for c in ciudades}
    provs = {c["id"]: _sin_tilde(c["provincia"]) for c in ciudades}
    for ft in feats:
        pr, geom = ft["properties"], ft["geometry"]
        n = nivel_num(pr.get("nivel"))
        textos.setdefault(str(n), {"descripcion": pr.get("descripcion", ""), "recomendacion": pr.get("recomendacion", "")})
        bb = bbox_de(geom)
        prov = _sin_tilde(pr.get("nombprov", ""))
        en_prov = False
        for c in ciudades:
            r = res[c["id"]]
            if prov == provs[c["id"]] and str(n) in r["provincia"]:
                r["provincia"][str(n)] += 1
                en_prov = True
            if not (bb[0] - margen <= c["lon"] <= bb[2] + margen and bb[1] - margen <= c["lat"] <= bb[3] + margen):
                continue
            dentro = contiene(geom, c["lon"], c["lat"])
            dist = 0 if dentro else min(_km(c["lat"], c["lon"], y, x) for poly in poligonos(geom) for x, y in poly[0])
            if dist <= RADIO_QUEBRADA_KM:
                r["nivel"] = max(r["nivel"], n)
                r["cerca"] += 1
                dist_nom = str(pr.get("nombdist", "")).title()
                if dist_nom and dist_nom not in r["distritos"]:
                    r["distritos"].append(dist_nom)
        if en_prov:
            puntos.append([round((bb[1] + bb[3]) / 2, 4), round((bb[0] + bb[2]) / 2, 4), n])
    for r in res.values():
        r["distritos"].sort()
    return {"fecha": fecha, "vigente": vigente, "radio_km": RADIO_QUEBRADA_KM, "ciudades": res,
            "textos": textos, "puntos": puntos, "url": URL_QUEBRADAS_WEB}


# ---------------------------------------------------------------- proceso
def procesar():
    ciudades = json.loads((RAIZ / "ubicaciones.json").read_text(encoding="utf-8"))
    hoy = dt.datetime.now(LIMA).date()
    fechas = [(hoy + dt.timedelta(days=i)).isoformat() for i in range(DIAS_A_MOSTRAR)]

    try:
        previo = json.loads((RAIZ / "data" / "alertas.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        previo = {}
    avisos, modo = leer_avisos(previo)
    ultimo_nro = max([a.get("_ultimo", 0) for a in avisos] + [previo.get("ultimo_nro", 0) if previo.get("anio") == hoy.year else 0])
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
                n = nivel_num(pr.get("nivel"))
                av["_fin"] = max(av.get("_fin", ""), fecha_lima(pr["fech_fin"]))
                av["_nivel"] = max(av.get("_nivel", 0), n)
                if f not in poligonos_mapa:
                    continue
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

    # Pronóstico referencial en mm (si falla, el tablero sigue con los niveles de SENAMHI)
    try:
        pron = pronostico_mm(ciudades, fechas)
        for c in ciudades:
            for f in fechas:
                p = pron.get(c["id"], {}).get(f, {})
                resultado[c["id"]][f]["mm"] = p.get("mm")
                resultado[c["id"]][f]["prob"] = p.get("prob")
    except Exception as e:  # noqa: BLE001
        errores.append(f"Pronóstico en mm no disponible: {e}")

    # Activación de quebradas (si falla, el tablero sigue con la lluvia)
    try:
        qb = quebradas(ciudades, hoy)
    except Exception as e:  # noqa: BLE001
        errores.append(f"Quebradas no disponible: {e}")
        qb = None

    # Completar vigencia y descartar avisos ya vencidos
    vigentes = []
    for av in avisos:
        if modo == "geoserver":
            av["fin"] = av.get("_fin", "")
            av["nivel_max"] = av.get("_nivel", 0)
        if av.get("mapas", 0) and av["fin"] and av["fin"] < hoy.isoformat():
            continue
        if modo == "geoserver":
            av["estado"] = "Vigente" if av["inicio"] <= hoy.isoformat() <= av["fin"] else "Emitido"
        vigentes.append({k: v for k, v in av.items() if not k.startswith("_")})
    avisos = vigentes

    ahora = dt.datetime.now(LIMA)
    salida = {
        "anio": hoy.year,
        "ultimo_nro": ultimo_nro,
        "modo": modo,
        "actualizado": ahora.isoformat(timespec="minutes"),
        "fechas": fechas,
        "niveles": {str(k): {"nombre": v[0], "color": v[1]} for k, v in NIVELES.items()},
        "ciudades": [dict(c, dias=resultado[c["id"]]) for c in ciudades],
        "avisos": avisos,
        "poligonos": poligonos_mapa,
        "quebradas": qb,
        "errores": errores,
        "fuente": URL_LISTA,
    }
    return salida


def escribir(salida):
    sin_poligonos = {k: v for k, v in salida.items() if k != "poligonos"}
    if sin_poligonos.get("quebradas"):
        sin_poligonos["quebradas"] = {k: v for k, v in sin_poligonos["quebradas"].items() if k != "puntos"}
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


def mm_txt(d):
    if d.get("mm") is None:
        return "s/d"
    return f"{d['mm']:.0f} mm" + (f" ({d['prob']}%)" if d.get("prob") is not None else "")


def quebradas_criticas(salida, umbral=3):
    qb = salida.get("quebradas") or {}
    if not qb.get("vigente"):
        return []
    return [(c, qb["ciudades"][c["id"]]) for c in salida["ciudades"] if qb["ciudades"][c["id"]]["nivel"] >= umbral]


def enviar_correo(salida, forzar=False):
    filas = criticas(salida)
    qfilas = quebradas_criticas(salida)
    if not filas and not qfilas and not forzar:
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
    q_rojo = len([1 for _, q in qfilas if q["nivel"] == 4])
    asunto = (f"Alertas FEN · Norte · Lluvia: {n_rojo} ciudad(es) en rojo, {n_nar} en naranja"
              f" · Quebradas: {len(qfilas)} en naranja/rojo" + (f" ({q_rojo} rojo)" if q_rojo else "")) \
        if (filas or qfilas) else "Alertas FEN · Prueba de correo"
    td = "padding:6px 10px;border-bottom:1px solid #e5e7eb"
    q_html = "".join(
        f"<tr><td style='{td}'><b>{c['ciudad']}</b> <span style='color:#64748b'>({c['departamento']})</span></td>"
        f"<td style='{td}'><span style='background:{NIVELES[q['nivel']][1]};color:#fff;border-radius:4px;padding:2px 8px;"
        f"font-weight:600'>{NIVELES[q['nivel']][0]}</span></td><td style='{td}'>{q['cerca']}</td>"
        f"<td style='{td};color:#475569'>{', '.join(q['distritos'][:6])}</td></tr>" for c, q in qfilas)
    q_bloque = (f"""<h3 style="margin:22px 0 6px">Activación de quebradas (próximas 24 h)</h3>
<table style="border-collapse:collapse;width:100%;font-size:14px"><tr style="background:#f1f5f9;text-align:left">
<th style="padding:6px 10px">Ciudad</th><th style="padding:6px 10px">Nivel</th><th style="padding:6px 10px">Quebradas a ≤{RADIO_QUEBRADA_KM} km</th>
<th style="padding:6px 10px">Distritos</th></tr>{q_html}</table>""") if qfilas else ""

    filas_html = "".join(
        f"<tr><td style='padding:6px 10px;border-bottom:1px solid #e5e7eb'><b>{c['ciudad']}</b> "
        f"<span style='color:#64748b'>({c['departamento']})</span></td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #e5e7eb'>{fmt(f)}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #e5e7eb'><span style='background:{NIVELES[d['nivel']][1]};"
        f"color:#fff;border-radius:4px;padding:2px 8px;font-weight:600'>{NIVELES[d['nivel']][0]}</span></td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #e5e7eb'>{mm_txt(d)}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #e5e7eb;color:#475569'>"
        f"{'; '.join('N° %s %s' % (n, titulos.get(n, '')) for n in d['avisos'])}</td></tr>"
        for c, f, d in filas
    ) or "<tr><td colspan=5 style='padding:8px'>Sin ciudades en naranja o rojo (correo de prueba).</td></tr>"

    html = f"""<div style="font-family:Arial,Helvetica,sans-serif;color:#0f172a;max-width:720px">
<h2 style="margin:0 0 4px">Alertas FEN · Lluvias y quebradas en el norte</h2>
<p style="margin:0 0 14px;color:#475569">Actualizado {salida['actualizado'].replace('T', ' ')} (hora Lima). Fuente: SENAMHI.</p>
<table style="border-collapse:collapse;width:100%;font-size:14px">
<tr style="background:#f1f5f9;text-align:left"><th style="padding:6px 10px">Ciudad</th><th style="padding:6px 10px">Día</th>
<th style="padding:6px 10px">Nivel SENAMHI</th><th style="padding:6px 10px">Lluvia pronosticada*</th>
<th style="padding:6px 10px">Aviso SENAMHI</th></tr>{filas_html}</table>
{q_bloque}
<p style="margin-top:10px;font-size:12px;color:#64748b">Naranja = peligro importante, prepararse y activar medidas preventivas. Rojo = peligro extremo, actuar y seguir las indicaciones de las autoridades.<br>
* Lluvia acumulada pronosticada en el día (mm) y probabilidad máxima. Dato referencial de Open-Meteo, no oficial; prevalece el aviso de SENAMHI.</p>
{f'<p style="margin-top:16px"><a href="{url}">Ver el tablero completo</a></p>' if url else ''}
</div>"""
    texto = "\n".join(f"- {c['ciudad']} ({c['departamento']}) {fmt(f)}: {NIVELES[d['nivel']][0]} · {mm_txt(d)}"
                      for c, f, d in filas)
    if qfilas:
        texto += "\n\nQuebradas (próximas 24 h):\n" + "\n".join(
            f"- {c['ciudad']}: {NIVELES[q['nivel']][0]} ({q['cerca']} quebradas a <= {RADIO_QUEBRADA_KM} km)" for c, q in qfilas)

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
            f"{f[5:]}:{NIVELES[c['dias'][f]['nivel']][0]:<9}{mm_txt(c['dias'][f]):>12}" for f in salida["fechas"]))
    qb = salida.get("quebradas")
    if qb:
        print(f"Quebradas ({qb['fecha']}, {'vigente' if qb['vigente'] else 'sin aviso vigente'}):")
        for c in salida["ciudades"]:
            q = qb["ciudades"][c["id"]]
            print(f"  {c['ciudad']:<10} {NIVELES[q['nivel']][0]:<9} cerca={q['cerca']:<3} provincia={q['provincia']}")
    for e in salida["errores"]:
        print("  ERROR:", e)

    if args.correo or args.forzar_correo:
        enviar_correo(salida, forzar=args.forzar_correo)


if __name__ == "__main__":
    main()
