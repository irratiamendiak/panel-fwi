#!/usr/bin/env python3
"""
Avisos automáticos (NO OFICIALES) de lluvia y viento a partir de las redes de Euskalmet que ya descarga actualizar_fwi.py.

Los umbrales son los del procedimiento PE-005 (V-14, 16/12/2025) de Euskalmet / DAEM y están en
docs/data/umbrales_avisos.json:
  lluvia: acumulado en 24 h y en 1 h (l/m²)       viento: racha máxima (km/h), zona expuesta o no expuesta
Nivel 0 = verde, 1 = amarillo (aviso), 2 = naranja (alerta), 3 = rojo (alarma).

Fase 1: solo datos medidos.
  - lluvia: se calcula con las lecturas de 10 minutos de datos/lluvia_red.json (hoy y ayer): máximo de 1 h seguida
    y acumulado de las últimas 24 h hasta la última lectura publicada.
  - viento: las lecturas de 10 minutos solo se guardan unas horas, así que registrar_rachas() anota cada vez la racha
    máxima de cada día y estación en datos/racha_max.json.
Salida: docs/data/avisos.json (para la web, el informe y las notificaciones).
"""
import json
import math
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ZONA = ZoneInfo("Europe/Madrid")
UMBRALES = Path("docs/data/umbrales_avisos.json")
RED_LLUVIA_ESTADO = Path("datos/lluvia_red.json")      # {"dias": {fecha: {cod: {hora: [6 lecturas de 10 min en mm]}}}}
RED_LLUVIA_WEB = Path("docs/data/lluvia_red.json")     # nombres y coordenadas de los pluviómetros
RED_VIENTO_WEB = Path("docs/data/viento_red.json")     # nombres y coordenadas de los anemómetros
RACHAS = Path("datos/racha_max.json")                  # {fecha: {cod: [racha km/h, "HH:MM", dirección en grados]}}
SALIDA = Path("docs/data/avisos.json")
FWI_JSON = Path("docs/data/fwi.json")                 # índices y previsión por zona (lo escribe actualizar_fwi.py)
ZONAS = Path("docs/data/zonas.geojson")               # coordenadas de las 11 zonas
ESTADO_FUEGO = Path("datos/avisos_fuego.json")        # niveles de ayer y de hoy, para la histéresis
SECTORES = ["I", "IE", "E", "HE", "H", "HM", "M", "IM"]     # ipar, ipar-ekialde, ekialde, hego-ekialde, hego, hego-mendebalde, mendebalde, ipar-mendebalde
NIVELES = ["verde", "amarillo", "naranja", "rojo"]
NIVELES_EU = ["berdea", "horia", "laranja", "gorria"]


def cargar(ruta, defecto):
    try:
        return json.loads(Path(ruta).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return defecto


def sector(grados):
    """Sector de 45° de donde sopla el viento (I, IE, E, HE, H, HM, M, IM) o None."""
    return None if grados is None else SECTORES[int((grados + 22.5) // 45) % 8]


def nivel(v, limites):
    """0-3 según [amarillo, naranja, rojo]; el valor igual al límite cuenta en el nivel superior ([a-b) del PE-005)."""
    return 0 if v is None else sum(v >= x for x in limites)


# ---------------------------------------------------------------- viento: racha máxima diaria
def registrar_rachas(guardado, ahora=None, ruta=RACHAS):
    """Anota la racha máxima de cada día local y estación a partir de las horas UTC de la red de anemómetros
    ({'2026-12-05T10': {cod: {'v': [...], 'd': [...], 'r': [6 rachas km/h]}}}). Guarda 7 días."""
    est = cargar(ruta, {})
    for clave, porcod in guardado.items():
        try:
            h0 = datetime.strptime(clave, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        for cod, reg in porcod.items():
            dirs = (reg or {}).get("d") or []
            for i, z in enumerate((reg or {}).get("r") or []):
                if z is None:
                    continue
                t = (h0 + timedelta(minutes=10 * i)).astimezone(ZONA)
                dia = est.setdefault(t.date().isoformat(), {})
                if cod not in dia or z > dia[cod][0]:
                    g = dirs[i] if i < len(dirs) else None                    # dirección media de ese mismo tramo de 10 min
                    dia[cod] = [round(float(z), 1), t.strftime("%H:%M"), (int(round(g)) % 360) if g is not None else None]
    for k in sorted(est)[:-7]:
        del est[k]
    Path(ruta).parent.mkdir(parents=True, exist_ok=True)
    Path(ruta).write_text(json.dumps(est, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    return est


def zona_viento(cod, cfg):
    """('expuesta' | 'no_expuesta', altitud o None): costa o montaña por encima de la altitud mínima del criterio.
    Una estación sin altitud conocida y que no es costera se trata como no expuesta (ver pendiente_altitud)."""
    v = cfg["viento"]; cr = v.get("criterio_expuesta", {})
    alt = (cr.get("altitudes_m") or {}).get(cod)
    if cod in v.get("zona_por_estacion", {}):
        return v["zona_por_estacion"][cod], alt
    if cod in (cr.get("costeras") or []) or (alt is not None and alt > cr.get("altitud_min_m", 500)):
        return "expuesta", alt
    return v.get("zona_por_defecto", "no_expuesta"), alt


def avisos_viento(rachas, hoy, estaciones, cfg):
    lim = cfg["viento"]["racha_max_kmh"]; zdef = cfg["viento"]["zona_por_defecto"]
    tope = cfg["calidad"]["racha_max_kmh"]
    ayer = (hoy - timedelta(days=1)).isoformat(); hoy = hoy.isoformat()
    filas = []
    for e in estaciones:
        cod = e["cod"]; zona, alt = zona_viento(cod, cfg)
        rh = (rachas.get(hoy) or {}).get(cod); ra = (rachas.get(ayer) or {}).get(cod)
        f = {"cod": cod, "nombre": e["nombre"], "lat": e["lat"], "lon": e["lon"], "zona": zona, "altitud": alt,
             "racha_hoy": rh[0] if rh else None, "hora_hoy": rh[1] if rh else None,
             "dir_hoy": rh[2] if rh and len(rh) > 2 else None, "sector_hoy": sector(rh[2]) if rh and len(rh) > 2 else None,
             "racha_ayer": ra[0] if ra else None, "hora_ayer": ra[1] if ra else None,
             "dir_ayer": ra[2] if ra and len(ra) > 2 else None, "sector_ayer": sector(ra[2]) if ra and len(ra) > 2 else None}
        f["dudoso"] = any(x is not None and x > tope for x in (f["racha_hoy"], f["racha_ayer"]))
        f["nivel_hoy"] = 0 if f["dudoso"] else nivel(f["racha_hoy"], lim[zona])
        f["nivel_ayer"] = 0 if f["dudoso"] else nivel(f["racha_ayer"], lim[zona])
        f["nivel"] = f["nivel_hoy"]
        filas.append(f)
    return filas


# ---------------------------------------------------------------- lluvia: 1 h y 24 h a partir de lecturas de 10 minutos
def serie_lluvia(dias, cod, hasta):
    """[(inicio, mm|None)] de ayer y hoy, en orden, solo lecturas ya publicadas (inicio + 10 min <= hasta)."""
    out = []
    for dia in sorted(dias):
        base = datetime.combine(datetime.fromisoformat(dia).date(), datetime.min.time())
        horas = dias[dia].get(cod, {})
        for h in range(24):
            lect = horas.get(str(h)) or [None] * 6
            for k in range(6):
                t = base + timedelta(hours=h, minutes=10 * k)
                if t + timedelta(minutes=10) <= hasta:
                    out.append((t, lect[k] if k < len(lect) else None))
    return out


def lluvia_estacion(serie, q):
    """(acumulado 24 h, máximo de 1 h seguida, hora del máximo, lecturas) sobre las últimas 24 h (144 lecturas)."""
    ult = serie[-144:]
    vs = [v for _, v in ult]
    n = sum(v is not None for v in vs)
    acum = round(sum(v for v in vs if v is not None), 1) if n >= 0.8 * 144 else None
    mx, cuando = None, None
    for i in range(len(vs) - 5):
        w = vs[i:i + 6]
        if all(x is not None for x in w):
            s = sum(w)
            if mx is None or s > mx:
                mx, cuando = s, ult[i + 5][0] + timedelta(minutes=10)
    mx1 = max((v for v in vs if v is not None), default=None)
    return acum, (round(mx, 1) if mx is not None else None), cuando, n, mx1


def avisos_lluvia(dias, estaciones, ahora, cfg, qc=None):
    lim24 = cfg["lluvia"]["acum_24h_lm2"]; lim1 = cfg["lluvia"]["acum_1h_lm2"]; q = cfg["calidad"]
    hasta = ahora.replace(tzinfo=None) - timedelta(minutes=10)
    filas = []
    for e in estaciones:
        serie = serie_lluvia(dias, e["cod"], hasta)
        acum, mx1h, cuando, n, mx10 = lluvia_estacion(serie, q) if serie else (None, None, None, 0, None)
        f = {"cod": e["cod"], "nombre": e["nombre"], "lat": e["lat"], "lon": e["lon"], "acum_24h": acum, "max_1h": mx1h,
             "hora_max_1h": cuando.strftime("%H:%M") if cuando else None, "lecturas_24h": n}
        # plausibilidad: lecturas imposibles (sensor averiado) no generan aviso
        f["dudoso"] = bool((mx10 is not None and mx10 > q["lluvia_10min_max_mm"]) or (mx1h is not None and mx1h > q["lluvia_1h_max_mm"])
                           or (acum is not None and acum > q["lluvia_24h_max_mm"]))
        f["nivel_24h"], f["nivel_1h"] = nivel(acum, lim24), nivel(mx1h, lim1)
        filas.append(f)
    # coherencia espacial del acumulado de 24 h (la lluvia persistente es extensa): un valor alto sin vecinas
    # con lluvia parecida se marca como dudoso y no genera aviso
    for f in filas:
        if f["acum_24h"] is None or f["acum_24h"] < q["lluvia_24h_min_mm"] or f["dudoso"]:
            continue
        veci = sorted(((g["lat"] - f["lat"]) ** 2 + ((g["lon"] - f["lon"]) * 0.73) ** 2, g["acum_24h"])
                      for g in filas if g is not f and g["acum_24h"] is not None and not g["dudoso"])[:q["lluvia_24h_vecinas"]]
        if len(veci) >= 3:
            ws = sorted(w for _, w in veci)
            med = (ws[len(ws) // 2] + ws[(len(ws) - 1) // 2]) / 2
            if med <= q["lluvia_24h_frac_vecinas"] * f["acum_24h"]:
                f["dudoso"] = True
    for f in filas:
        if f["dudoso"]:
            f["nivel_24h"] = f["nivel_1h"] = 0
        f["nivel"] = max(f["nivel_24h"], f["nivel_1h"])
    return filas



# ---------------------------------------------------------------- incendios: Basugix por zona (calibración provisional)
def basugix(ifg):
    return None if ifg is None else max(0.0, 20 + 10 * math.log2(max(ifg, 1e-6)))


def nivel_histeresis(v, previo, lim, h):
    """Nivel 0-3 con histéresis: un nivel ya activo se mantiene mientras el valor no baje h puntos de su umbral."""
    return max(nivel(v, lim), min(previo, nivel(v + h, lim)))


def avisos_fuego(fwi, cfg, estado, coords):
    """Aviso de incendios por zona con Basugix (umbrales 50, 60, 65 en cfg['fuego']). Datos medidos del último día y
    previsión de 1 a 3 días; los avisos a 2 y 3 días van marcados como 'probables'. Sin persistencia añadida: en el
    análisis 2010-2025 no mejoraba el aviso y los episodios típicos duran un día."""
    f = cfg["fuego"]; lim = f["umbrales"]; h = f["histeresis"]; pdes = f["probable_desde_adelanto"]
    ests = [e for e in fwi.get("estaciones", []) if not e.get("resumen") and e.get("dias")]
    if not ests:
        return None, estado
    hoy = max(e["dias"][-1]["fecha"] for e in ests); d_hoy = date.fromisoformat(hoy)
    if estado.get("fecha") == hoy:
        previo = estado.get("previo", {})
    elif estado.get("fecha") and (d_hoy - date.fromisoformat(estado["fecha"])).days <= 1:
        previo = estado.get("niveles", {})
    else:
        previo = {}
    zonas, niveles = [], {}
    for e in ests:
        u = e["dias"][-1]
        v = basugix(u.get("ifg")) if u["fecha"] == hoy and not u.get("calentando") else None
        z = {"nombre": e["nombre"], "codigo": e.get("codigo"), **coords.get(e["nombre"], {}), "bgx": None, "nivel": None, "prevision": []}
        cadena = 0
        if v is not None:
            n0 = nivel_histeresis(v, previo.get(e["nombre"], 0), lim, h)
            z["bgx"], z["nivel"], niveles[e["nombre"]], cadena = round(v, 1), n0, n0, n0
        for p in sorted(e.get("prevision", []), key=lambda p: p["fecha"]):
            ad = (date.fromisoformat(p["fecha"]) - d_hoy).days
            if not 1 <= ad <= 3 or p.get("ifg") is None:
                continue
            vp = basugix(p["ifg"]); n = nivel_histeresis(vp, cadena, lim, h); cadena = n
            z["prevision"].append({"fecha": p["fecha"], "adelanto": ad, "bgx": round(vp, 1), "nivel": n, "probable": ad >= pdes})
        zonas.append(z)
    mx = max((z["nivel"] or 0 for z in zonas), default=0)
    prev = []
    for ad in (1, 2, 3):
        l = [(z["nombre"], p["nivel"]) for z in zonas for p in z["prevision"] if p["adelanto"] == ad]
        if l:
            m = max(n for _, n in l)
            prev.append({"adelanto": ad, "fecha": (d_hoy + timedelta(days=ad)).isoformat(), "nivel": m, "nombre": NIVELES[m],
                         "zonas": [a for a, n in l if n == m and m > 0], "probable": ad >= pdes})
    out = {"indice": "basugix", "provisional": bool(f.get("provisional")), "fecha": hoy, "umbrales": lim, "zonas": zonas,
           "resumen": {"nivel": mx, "nombre": NIVELES[mx], "zonas": [z["nombre"] for z in zonas if (z["nivel"] or 0) == mx and mx > 0],
                       "prevision": prev}}
    return out, {"fecha": hoy, "previo": previo, "niveles": niveles}


def coordenadas_zonas(ruta=ZONAS):
    c = {}
    for ft in cargar(ruta, {}).get("features", []):
        p = ft.get("properties", {})
        if p.get("estacion") and p.get("lat") is not None:
            c[p["estacion"]] = {"lat": p["lat"], "lon": p["lon"]}
    return c


# ---------------------------------------------------------------- previsión a 3 días de lluvia y viento (Open-Meteo, cada hora)
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"


def _json_url(url, timeout=30, intentos=3):
    import time
    ultimo = None
    for i in range(intentos):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "panel-fwi-avisos"}), timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            ultimo = e; time.sleep(2 * (i + 1))
    raise ultimo


def descargar_previsiones(puntos, dias=3, trozo=40):
    """puntos: {clave: (lat, lon)} -> {clave: {'time': [...], 'precip': [...], 'racha': [...]}}. Una sola llamada
    por cada 40 puntos; horas locales de Madrid; racha = máximo de la hora anterior (km/h); precipitación en mm/h."""
    out, claves = {}, list(puntos)
    for i in range(0, len(claves), trozo):
        ch = claves[i:i + trozo]
        q = {"latitude": ",".join(f"{puntos[c][0]:.4f}" for c in ch), "longitude": ",".join(f"{puntos[c][1]:.4f}" for c in ch),
             "hourly": "precipitation,wind_gusts_10m", "timezone": "Europe/Madrid", "wind_speed_unit": "kmh",
             "past_days": 1, "forecast_days": dias + 1}
        datos = _json_url(OPEN_METEO + "?" + urllib.parse.urlencode(q, safe=","))
        datos = datos if isinstance(datos, list) else [datos]
        for c, d in zip(ch, datos):
            h = d.get("hourly") or {}
            out[c] = {"time": h.get("time", []), "precip": h.get("precipitation", []), "racha": h.get("wind_gusts_10m", [])}
    return out


def resumir_dias(serie, ahora, dias=3):
    """Por día local (hoy = solo las horas que faltan, y los 3 siguientes completos): racha máxima y su hora,
    máximo de 1 hora y acumulado máximo de 24 h seguidas de lluvia."""
    t, p, r = serie.get("time", []), serie.get("precip", []), serie.get("racha", [])
    hoy = ahora.date(); res = []
    for ad in range(dias + 1):
        dia = (hoy + timedelta(days=ad)).isoformat()
        idx = [i for i, x in enumerate(t) if x[:10] == dia and (ad > 0 or int(x[11:13]) >= ahora.hour)]
        if not idx:
            continue
        item = {"fecha": dia, "adelanto": ad}
        ra = [(r[i], i) for i in idx if i < len(r) and r[i] is not None]
        if ra:
            m, i = max(ra); item["racha"] = round(m, 1); item["hora_racha"] = t[i][11:16]
        pr = [p[i] for i in idx if i < len(p) and p[i] is not None]
        if pr:
            item["max_1h"] = round(max(pr), 1)
        sumas = [sum(p[i - 23:i + 1]) for i in idx if i >= 23 and i < len(p) and all(v is not None for v in p[i - 23:i + 1])]
        if sumas:
            item["acum_24h"] = round(max(sumas), 1)
        res.append(item)
    return res


def anadir_prevision(filas, previsiones, prefijo, ahora, cfg, tipo):
    """Añade a cada fila (lluvia o viento) su previsión a 3 días con el nivel de cada día. Los avisos a 2 o más días vista se
    marcan «probables»."""
    pdes = cfg.get("prevision", {}).get("probable_desde_adelanto", 2)
    for f in filas:
        serie = previsiones.get(prefijo + f["cod"])
        f["prevision"] = []
        if not serie:
            continue
        for d in resumir_dias(serie, ahora):
            if tipo == "viento":
                if d.get("racha") is None:
                    continue
                n = nivel(d["racha"], cfg["viento"]["racha_max_kmh"][f["zona"]])
                f["prevision"].append({"fecha": d["fecha"], "adelanto": d["adelanto"], "racha": d["racha"], "hora": d.get("hora_racha"),
                                       "nivel": n, "probable": d["adelanto"] >= pdes})
            else:
                n24, n1 = nivel(d.get("acum_24h"), cfg["lluvia"]["acum_24h_lm2"]), nivel(d.get("max_1h"), cfg["lluvia"]["acum_1h_lm2"])
                f["prevision"].append({"fecha": d["fecha"], "adelanto": d["adelanto"], "acum_24h": d.get("acum_24h"), "max_1h": d.get("max_1h"),
                                       "nivel_24h": n24, "nivel_1h": n1, "nivel": max(n24, n1), "probable": d["adelanto"] >= pdes})


def resumen_prevision(filas, ahora, cfg, valor):
    """Por día (0 a 3): nivel más alto previsto y las estaciones que lo alcanzan (las 3 con más valor)."""
    pdes = cfg.get("prevision", {}).get("probable_desde_adelanto", 2); out = []
    for ad in range(4):
        l = [(f["nombre"], p["nivel"], valor(p), p) for f in filas if not f.get("dudoso") for p in f.get("prevision", []) if p["adelanto"] == ad]
        if not l:
            continue
        m = max(n for _, n, _, _ in l)
        top = sorted((x for x in l if x[1] == m and m > 0), key=lambda x: -(x[2] or 0))[:3]
        out.append({"adelanto": ad, "fecha": l[0][3]["fecha"], "nivel": m, "nombre": NIVELES[m], "estaciones": [x[0] for x in top], "probable": ad >= pdes})
    return out


def resumen(filas, campo="nivel"):
    mx = max((f[campo] for f in filas), default=0)
    return {"nivel": mx, "nombre": NIVELES[mx], "estaciones": [f["nombre"] for f in filas if f[campo] == mx and mx > 0],
            "n": [sum(f[campo] == k for f in filas) for k in (1, 2, 3)]}


def actualizar(ahora, ruta_salida=SALIDA, cfg=None):
    """Calcula los avisos medidos de lluvia y viento y escribe docs/data/avisos.json. `ahora` con zona horaria."""
    cfg = cfg or cargar(UMBRALES, None)
    if cfg is None:
        raise FileNotFoundError(f"falta {UMBRALES}")
    ahora = ahora.astimezone(ZONA)
    est_ll = cargar(RED_LLUVIA_ESTADO, {}).get("dias", {})
    web_ll = cargar(RED_LLUVIA_WEB, {}).get("estaciones", [])
    web_v = cargar(RED_VIENTO_WEB, {}).get("estaciones", [])
    ll = avisos_lluvia(est_ll, [{k: e[k] for k in ("cod", "nombre", "lat", "lon")} for e in web_ll], ahora.replace(tzinfo=None), cfg)
    vi = avisos_viento(cargar(RACHAS, {}), ahora.date(), [{k: e[k] for k in ("cod", "nombre", "lat", "lon")} for e in web_v], cfg)
    prev, prev_ok = {}, False
    try:                                                        # previsión de lluvia y racha (Open-Meteo); si falla, quedan los avisos medidos
        puntos = {"l:" + e["cod"]: (e["lat"], e["lon"]) for e in web_ll}
        puntos.update({"v:" + e["cod"]: (e["lat"], e["lon"]) for e in web_v})
        prev = descargar_previsiones(puntos); prev_ok = bool(prev)
    except Exception as e:
        print("No se ha podido descargar la previsión de Open-Meteo:", type(e).__name__, str(e)[:150])
    anadir_prevision(ll, prev, "l:", ahora, cfg, "lluvia"); anadir_prevision(vi, prev, "v:", ahora, cfg, "viento")
    rl, rv = resumen(ll), resumen(vi)
    rl["prevision"] = resumen_prevision(ll, ahora, cfg, lambda p: max(p.get("acum_24h") or 0, (p.get("max_1h") or 0) * 4))
    rv["prevision"] = resumen_prevision(vi, ahora, cfg, lambda p: p.get("racha"))
    fu = None
    try:
        fu, est_f = avisos_fuego(cargar(FWI_JSON, {}), cfg, cargar(ESTADO_FUEGO, {}), coordenadas_zonas())
        if fu is not None:
            ESTADO_FUEGO.parent.mkdir(parents=True, exist_ok=True)
            ESTADO_FUEGO.write_text(json.dumps(est_f, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    except Exception as e:                                           # un fallo en incendios no debe tumbar lluvia y viento
        print("No se han podido calcular los avisos de incendios:", type(e).__name__, e)
    rf = fu["resumen"] if fu else {"nivel": 0, "nombre": NIVELES[0], "zonas": [], "prevision": []}
    out = {"actualizado": ahora.isoformat(timespec="minutes"), "oficial": False, "version": 1,
           "fuente_umbrales": cfg["fuente"], "niveles": NIVELES, "niveles_eu": NIVELES_EU, "prevision_ok": prev_ok,
           "resumen": {"lluvia": rl, "viento": rv, "fuego": rf, "nivel": max(rl["nivel"], rv["nivel"], rf["nivel"])},
           "lluvia": ll, "viento": vi, "fuego": fu,
           "umbrales": {"lluvia": cfg["lluvia"], "viento": cfg["viento"]["racha_max_kmh"], "fuego": cfg["fuego"]["umbrales"]},
           "aviso": "Avisos automáticos calculados con datos medidos de Euskalmet. No son avisos oficiales: los oficiales los emite el Gobierno Vasco (euskalmet.euskadi.eus)."}
    Path(ruta_salida).parent.mkdir(parents=True, exist_ok=True)
    Path(ruta_salida).write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"Avisos: lluvia {rl['nombre']} ({len(ll)} pluviómetros), viento {rv['nombre']} ({len(vi)} anemómetros), incendios {rf['nombre']}.")
    return out


if __name__ == "__main__":
    actualizar(datetime.now(ZONA))
