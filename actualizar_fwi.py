#!/usr/bin/env python3
"""
Actualización diaria del panel FWI. Pensado para GitHub Actions, pero también se
puede ejecutar a mano.

Qué hace:
  1. Lee datos/historial.csv (columnas: fecha,estacion,temperatura,humedad,viento,lluvia).
  2. Descarga de Euskalmet los días que faltan hasta hoy: valores de las 12:00 y lluvia
     de las 24 h anteriores. Reutiliza euskalmet_fwi_datos.py (debe estar al lado).
  3. Recalcula la cascada FFMC/DMC/DC y de ahí ISI, BUI y FWI de cada estación.
  4. Escribe docs/data/fwi.json (lo lee la web) y actualiza datos/historial.csv.

Uso a mano:
  py actualizar_fwi.py --clave privateKey.pem --email TU_EMAIL

Opciones:
  --hasta AAAA-MM-DD   último día a descargar (por defecto, hoy si ya pasó la hora del dato
                       más una hora; si no, ayer)
  --desde AAAA-MM-DD   primer día si una estación no tiene histórico todavía
  --hora 12            hora del dato
  --ffmc 85 --dmc 6 --dc 15   códigos antes del primer día del histórico

El email también puede darse con la variable de entorno EUSKALMET_EMAIL.
"""
import argparse
import csv
import json
import math
import os
import sys
import time
from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import euskalmet_fwi_datos as ew
try:
    import avisos as av            # avisos automáticos de lluvia y viento (fase 1); si el módulo falta, no se calculan
except ImportError:
    av = None
import icona as ico          # índice sintético de peligro del ICONA (peligro meteorológico diario)

try:
    import prevision as pv
except ImportError:      # la previsión es opcional
    pv = None
try:
    import zarautz as zr
except ImportError:      # el punto híbrido Zarautz + Inurritza es opcional
    zr = None
try:
    import altzola as az
except ImportError:      # el punto híbrido Altzola + viento de Open-Meteo es opcional
    az = None

ZONA = ZoneInfo("Europe/Madrid")


def hora_solar(fecha):
    """Hora civil aproximada del mediodía solar en Gipuzkoa (~2° O): 13:00 en invierno, 14:00 en
    verano (el desfase real es de unos 8 minutos, despreciable a la resolución horaria de los datos)."""
    return 14 if datetime(fecha.year, fecha.month, fecha.day, 12, tzinfo=ZONA).dst() else 13
HISTORIAL = Path("datos/historial.csv")
SENSORES = Path("datos/sensores.json")
SALIDA = Path("docs/data/fwi.json")
CAMPOS = ["fecha", "estacion", "temperatura", "humedad", "viento", "lluvia", "direccion", "origen"]
# 'origen': qué dato se rellenó y de dónde (vacío = todo medido por la estación). Regla general, en
# euskalmet_fwi_datos.rellenar(): lluvia de la estación vecina más cercana y, si ninguna, Open-Meteo;
# temperatura, humedad y viento: el valor más desfavorable de la propia estación en ±50 min y, si no hay,
# Open-Meteo. Se aplica en cuanto pasa MARGEN_PUBLICACION tras la hora del dato (antes, lo que falta puede
# estar aún por publicarse y se reintenta).
# Factores de duración del día por mes (Van Wagner y Pickett, 1985; hemisferio norte)
DMC_L = [6.5, 7.5, 9.0, 12.8, 13.9, 13.9, 12.4, 10.9, 9.4, 8.0, 7.0, 6.0]
DC_L = [-1.6, -1.6, -1.6, 0.9, 3.8, 5.8, 6.4, 5.0, 2.4, 0.4, -1.6, -1.6]
# Tras la hora del dato (14:00 en verano, 13:00 en invierno) se espera hasta 60 minutos a que Euskalmet
# publique todo. A partir de ahí (15:00 / 14:00) el día se cierra SIEMPRE con el dato de la hora del dato:
# lo que falte se completa con la regla (ventana de ±50 min de la propia estación, estación vecina para
# la lluvia y, en último caso, Open-Meteo). Nunca se usan lecturas de horas posteriores.
MARGEN_PUBLICACION = timedelta(minutes=60)
REGISTRO_PREVISIONES = Path("datos/previsiones.csv")
HISTORICO_WEB = Path("docs/data/historico.json")   # historial completo para consultar cualquier día en la web
HUECO_MAX = 14       # días: con un hueco mayor entre dos lecturas se reinician los códigos
CALENTAMIENTO = 45   # días tras un reinicio (o el inicio del histórico) con valores aún poco fiables
# Coordenadas y altitudes oficiales de las fichas de Euskalmet (euskadi.eus), revisadas el 26/09/2026.
COORD = {   # nombre: (latitud, longitud, altitud)
    "Arrasate": (43.0695849, -2.493080, 318), "Miramon": (43.2868, -1.97121, 113),
    "Bidania": (43.146, -2.15502, 592), "Berastegi": (43.1248, -1.9817, 379),
    "Zegama": (42.9588, -2.29852, 520),
    "Mutriku": (43.3072, -2.3850, 20),   # sin estación física: estimación de Open-Meteo (ver MODELO_ESTACIONES)
    "Zarautz": (43.293, -2.14542, 80),   # C064 (temperatura/humedad/viento) + C086 Inurritza (lluvia)
    "Ordizia": (43.0484, -2.17755, 243),
    "Zizurkil": (43.1901, -2.06181, 149),
    "Pasaia": (43.3370283, -1.92752, 0),     # plataforma en la bocana de la bahía, no en tierra
    "Altzola": (43.2419, -2.39784, 17),   # C078 (temperatura/humedad/lluvia) + viento de Open-Meteo
}
# Puntos sin sensor real detrás: el dato "de hoy" también es una estimación de modelo (Open-Meteo),
# sin nada local con que corregirla ni contrastarla, a diferencia de las estaciones de Euskalmet.
MODELO_ESTACIONES = {"Mutriku"}
# Estaciones reales pero que combinan dos sensores distintos de Euskalmet (ver el módulo zarautz.py).
NOTAS_ESTACIONES = {"Zarautz": "Puntu honetako euria Inurritzako estaziotik (C086) hartzen da, udalerri "
                                "berean: Zarautzek (C064) ez du euri-neurgailurik.",
                     "Gipuzkoa": "Ez da estazio bat: puntu guztien batez besteko haztatua da, bakoitzaren "
                                 "eragin-eremuaren azaleraren arabera (mapako Thiessen poligonoak). "
                                 "Haizea ez da batez besteratzen (norabide bat batez besteratzeak ez du zentzurik)."}
if az is not None:
    NOTAS_ESTACIONES[az.NOMBRE] = az.NOTA
# Estaciones cuyos índices usarían la lluvia de otra estación cercana, p. ej. {"Pasaia": "Miramon"} (el
# dato en bruto se guarda igual en historial.csv). Desactivado: cada estación usa su propio pluviómetro.
# Nota: el de Pasaia (plataforma del puerto) recoge ~60 % de la lluvia de Miramon (2023-2025).
LLUVIA_DE = {}
# "Gipuzkoa" tiene nota (arriba), pero no es una estación real: no cuenta para el histórico ni
# para la lista de estaciones que se recorre en cada ejecución (eso lo decide media_ponderada()).
NOMBRES_EXTRA = set(NOTAS_ESTACIONES) - {"Gipuzkoa"}
# nombre -> código Euskalmet de los puntos híbridos (para el JSON y para mezclar la lluvia ya medida)
CODIGO_HIBRIDO = {}
if zr is not None:
    CODIGO_HIBRIDO[zr.NOMBRE] = zr.ESTACION
if az is not None:
    CODIGO_HIBRIDO[az.NOMBRE] = az.ESTACION
IDENTIDAD = {"T": ("id", 0), "H": ("id", 0), "W": ("id", 0)}   # sin corrección: no hay estación con la que calibrarla
DIAS_JSON = 60       # días recientes que se publican en fwi.json (los anteriores, en historico.json)
# Multiplicador de la tasa de incendios con viento del cuadrante sur (SE-S-SO, 120-240°) de al menos
# VIENTO_SUR_MIN km/h a la hora del dato. Calibrado con el registro EGIF de Gipuzkoa 2010-2025 (497
# incendios, 63.831 días-estación, histórico al mediodía solar): a igualdad de FWI, con viento sur hubo
# 2,7 veces más incendios (intervalo 95 %: unos 2,3-3,3). El umbral de 3 km/h fue el que mejor ajustaba;
# los valores por rango de FWI (x2,8 con FWI < 11,2; x2,4 entre 11,2 y 38) no difieren significativamente,
# así que se usa un único multiplicador. Es una estimación orientativa, no un factor exacto.
MULT_VIENTO_SUR = 1.6   # una vez descontado el efecto de la época (ver IFG); sin descontarlo salía x2,7
VIENTO_SUR_MIN = 3.0   # km/h

# ---- Índice adaptado a Gipuzkoa (IFG): cuántas veces más probable es un incendio ese día que en un
# día medio, según el FWI, la época del año y el viento sur. Regresión de Poisson calibrada con el EGIF
# 2010-2025 (497 incendios, 63.837 días-estación, histórico al mediodía solar) y validada con 2020-2025:
#   tasa = exp(B0 + B1*ln(1+FWI) + B_EPOCA*[diciembre-abril] + B_SUR*[viento SE-S-SO >= 3 km/h])
#   IFG  = tasa / TASA_MEDIA
# Con el mismo FWI, de diciembre a abril hay 3,2 veces más incendios (x2,6-3,9) y con viento sur 1,6 veces
# más (x1,3-2,0). Los niveles son múltiplos de un día medio: <0,5 / 0,5-1 / 1-2 / 2-4 / 4-8 / >=8.
IFG_B0, IFG_B1, IFG_B_EPOCA, IFG_B_SUR = -7.335, 1.122, 1.156, 0.479
IFG_TASA_MEDIA = 497 / 63837
IFG_MESES_ALTOS = (12, 1, 2, 3, 4)
IFG_CLASES = [("Muy bajo", 0.5), ("Bajo", 1.0), ("Moderado", 2.0), ("Alto", 4.0), ("Muy alto", 8.0), ("Extremo", math.inf)]


def hay_viento_sur(sur, W):
    return sur is not None and sur >= 0.5 and (W is None or W >= VIENTO_SUR_MIN)


def ifg_calc(fwi, fecha, sur, W):
    """Índice adaptado a Gipuzkoa: múltiplo de la tasa de incendios de un día medio."""
    mes = int(str(fecha)[5:7])
    x = IFG_B0 + IFG_B1 * math.log1p(max(fwi, 0.0)) + (IFG_B_EPOCA if mes in IFG_MESES_ALTOS else 0.0) \
        + (IFG_B_SUR if hay_viento_sur(sur, W) else 0.0)
    return math.exp(x) / IFG_TASA_MEDIA


def clase_ifg(v):
    for nombre, tope in IFG_CLASES:
        if v < tope:
            return nombre
    return IFG_CLASES[-1][0]
CLASES = [("Muy bajo", 5.2), ("Bajo", 11.2), ("Moderado", 21.3),
          ("Alto", 38.0), ("Muy alto", 50.0), ("Extremo", math.inf)]


# ---------------------------------------------------------------- fórmulas FWI
def limitar_hr(h):
    """La humedad relativa física está entre 0 y 100 %: algunos sensores marcan algo más de 100."""
    return min(100.0, max(0.0, h))


def ffmc_step(T, H, W, r, F0):
    H = limitar_hr(H)
    W = max(0.0, W)
    mo = 147.2 * (101 - F0) / (59.5 + F0)
    if r > 0.5:
        rf = r - 0.5
        mr = mo + 42.5 * rf * math.exp(-100 / (251 - mo)) * (1 - math.exp(-6.93 / rf))
        if mo > 150:
            mr += 0.0015 * (mo - 150) ** 2 * math.sqrt(rf)
        mo = min(mr, 250)
    Ed = 0.942 * H ** 0.679 + 11 * math.exp((H - 100) / 10) + 0.18 * (21.1 - T) * (1 - math.exp(-0.115 * H))
    if mo > Ed:
        ko = 0.424 * (1 - (H / 100) ** 1.7) + 0.0694 * math.sqrt(W) * (1 - (H / 100) ** 8)
        kd = ko * 0.581 * math.exp(0.0365 * T)
        m = Ed + (mo - Ed) * 10 ** (-kd)
    else:
        Ew = 0.618 * H ** 0.753 + 10 * math.exp((H - 100) / 10) + 0.18 * (21.1 - T) * (1 - math.exp(-0.115 * H))
        if mo < Ew:
            k1 = 0.424 * (1 - ((100 - H) / 100) ** 1.7) + 0.0694 * math.sqrt(W) * (1 - ((100 - H) / 100) ** 8)
            kw = k1 * 0.581 * math.exp(0.0365 * T)
            m = Ew - (Ew - mo) * 10 ** (-kw)
        else:
            m = mo
    F = 59.5 * (250 - m) / (147.2 + m)
    return min(101.0, max(0.0, F))


def dmc_step(T, H, r, Do, Le):
    H = limitar_hr(H)
    if T < -1.1:
        T = -1.1
    rk = 1.894 * (T + 1.1) * (100 - H) * Le * 0.0001
    P = Do
    if r > 1.5:
        re = 0.92 * r - 1.27
        mo = 20 + math.exp(5.6348 - Do / 43.43)
        if Do <= 33:
            b = 100 / (0.5 + 0.3 * Do)
        elif Do <= 65:
            b = 14 - 1.3 * math.log(Do)
        else:
            b = 6.2 * math.log(Do) - 17.2
        mr = mo + 1000 * re / (48.77 + b * re)
        P = max(0.0, 244.72 - 43.43 * math.log(mr - 20))
    return P + rk


def dc_step(T, r, Do, Lf):
    if T < -2.8:
        T = -2.8
    pe = max(0.0, (0.36 * (T + 2.8) + Lf) / 2)
    P = Do
    if r > 2.8:
        rd = 0.83 * r - 1.27
        Qo = 800 * math.exp(-Do / 400)
        Qr = Qo + 3.937 * rd
        P = max(0.0, 400 * math.log(800 / Qr))
    return P + pe


def isi_calc(F, W):
    fW = math.exp(0.05039 * W)
    m = 147.2 * (101 - F) / (59.5 + F)
    fF = 91.9 * math.exp(-0.1386 * m) * (1 + m ** 5.31 / 4.93e7)
    return 0.208 * fW * fF


def bui_calc(P, D):
    if P + 0.4 * D == 0:
        return 0.0
    if P <= 0.4 * D:
        U = 0.8 * P * D / (P + 0.4 * D)
    else:
        U = P - (1 - 0.8 * D / (P + 0.4 * D)) * (0.92 + (0.0114 * P) ** 1.7)
    return max(0.0, U)


def fwi_calc(isi, bui):
    fD = 0.626 * bui ** 0.809 + 2 if bui <= 80 else 1000 / (25 + 108.64 * math.exp(-0.023 * bui))
    B = 0.1 * isi * fD
    return math.exp(2.72 * (0.434 * math.log(B)) ** 0.647) if B > 1 else B


def clase(f):
    for nombre, tope in CLASES:
        if f <= tope:
            return nombre
    return CLASES[-1][0]


def componente_sur(direccion_grados):
    if direccion_grados is None:
        return None
    return max(0.0, -math.cos(math.radians(direccion_grados)))


def mult_viento(fwi, sur, W=None):
    """Multiplicador orientativo de riesgo de ignición si el viento sopla del cuadrante sur
    (componente sur >= 0,5, es decir, entre 120 y 240°) con al menos VIENTO_SUR_MIN km/h."""
    if sur is None:
        return None
    if sur < 0.5 or (W is not None and W < VIENTO_SUR_MIN):
        return 1.0
    return MULT_VIENTO_SUR


ICONA_HUECO = 3        # días sin dato a partir de los cuales el ICONA vuelve a empezar desde 0


def cascada(filas, inicial, estado=None):
    """filas: lista de dicts de UNA estación ordenados por fecha.

    Si entre dos lecturas hay más de HUECO_MAX días, los códigos se reinician con los valores
    iniciales, porque la humedad del combustible ya no se puede seguir. Los CALENTAMIENTO días
    siguientes se marcan como "calentando": el resultado es orientativo y no cuenta para la
    climatología.
    """
    F, M, D = inicial
    EI = ico.estado_inicial()   # ICONA: estado del día anterior (sequía, peligro base, días secos o de lluvia)
    prev = None
    inicio = None
    salida = []
    for f in filas:
        d = date.fromisoformat(f["fecha"])
        if prev is None:
            inicio = d
        elif (d - prev).days > HUECO_MAX:
            F, M, D = inicial
            inicio = d
        if prev is not None and (d - prev).days > ICONA_HUECO:   # ICONA: tras un hueco de más de 3 días, se reinicia
            EI = ico.estado_inicial()
        hueco = prev is not None and (d - prev).days != 1
        prev = d
        T, H, W, R = f["temperatura"], limitar_hr(f["humedad"]), f["viento"], f["lluvia"]
        F = ffmc_step(T, H, W, R, F)
        M = dmc_step(T, H, R, M, DMC_L[d.month - 1])
        D = dc_step(T, R, D, DC_L[d.month - 1])
        isi = isi_calc(F, W)
        bui = bui_calc(M, D)
        fwi = fwi_calc(isi, bui)
        IC = ico.paso_completo(EI, R, H, W, f.get("direccion"), d)
        sur = componente_sur(f.get("direccion"))
        salida.append({
            "fecha": f["fecha"], "T": T, "H": H, "W": W, "R": R, "dir": f.get("direccion"), "sur": sur,
            "ffmc": round(F, 1), "dmc": round(M, 1), "dc": round(D, 1),
            "isi": round(isi, 1), "bui": round(bui, 1), "fwi": round(fwi, 1),
            "clase": clase(fwi), "hueco": hueco, "mult_viento": mult_viento(fwi, sur, W),
            "ifg": round(ifg_calc(fwi, f["fecha"], sur, W), 2),
            "clase_ifg": clase_ifg(ifg_calc(fwi, f["fecha"], sur, W)),
            "calentando": (d - inicio).days < CALENTAMIENTO,
            "origen": f.get("origen") or "",
            **IC, "clase_icona": ico.nivel(IC["icona"]),
        })
    if estado is not None and prev is not None:      # último estado real, sin redondear, para la previsión
        estado.update(fecha=prev, F=F, M=M, D=D, ICO=dict(EI), calentando=(prev - inicio).days < CALENTAMIENTO)
    return salida


ZONAS = Path("docs/data/zonas.geojson")


def cargar_pesos():
    """{nombre: área en km2 de su zona de influencia}, o {} si aún no se ha generado el mapa."""
    if not ZONAS.exists():
        return {}
    try:
        datos = json.loads(ZONAS.read_text(encoding="utf-8"))
        return {f["properties"]["estacion"]: f["properties"]["area_km2"] for f in datos["features"]}
    except (ValueError, KeyError, OSError):
        return {}


def media_ponderada(cascadas, pesos, cobertura_minima=0.30):
    """Serie diaria 'Gipuzkoa': cada variable, ponderada por el área de la zona de cada estación
    (docs/data/zonas.geojson), usando solo los días y estaciones con código fiable (sin calentar).
    No incluye viento (no tiene sentido promediar una dirección entre estaciones): las tarjetas y
    la tabla simplemente no lo muestran para este punto. Si un día no llega a la cobertura mínima
    del territorio (por ejemplo, en 2010-2023, antes de que existieran varias de estas estaciones),
    ese día no se calcula."""
    total = sum(pesos.get(n, 0) for n in cascadas if n in pesos)
    if not total:
        return []
    por_fecha = {}
    for nombre, filas in cascadas.items():
        peso = pesos.get(nombre)
        if not peso:
            continue
        for d in filas:
            if d["calentando"]:
                continue
            por_fecha.setdefault(d["fecha"], {})[nombre] = d
    VARS = ("ffmc", "dmc", "dc", "isi", "bui", "fwi", "ifg", "icona")   # solo índices: no se promedian T, HR ni lluvia
    salida = []
    for fecha in sorted(por_fecha):
        dias = por_fecha[fecha]
        peso_dia = sum(pesos[n] for n in dias)
        if peso_dia < total * cobertura_minima:
            continue
        prom = {v: sum(pesos[n] * dias[n][v] for n in dias) / peso_dia for v in VARS}
        salida.append({
            "fecha": fecha, "T": None, "H": None, "R": None,
            "W": None, "dir": None, "mult_viento": None,
            "ffmc": round(prom["ffmc"], 1), "dmc": round(prom["dmc"], 1), "dc": round(prom["dc"], 1),
            "isi": round(prom["isi"], 1), "bui": round(prom["bui"], 1), "fwi": round(prom["fwi"], 1),
            "clase": clase(prom["fwi"]), "hueco": False, "calentando": False,
            "ifg": round(prom["ifg"], 2), "clase_ifg": clase_ifg(prom["ifg"]),
            "icona": int(round(prom["icona"])), "clase_icona": ico.nivel(prom["icona"]),   # entero, como el de las estaciones
            "cobertura": round(100 * peso_dia / total),
        })
    return salida


def prevision_media(previsiones, pesos, ref, cobertura_minima=0.30):
    """Previsión de GIPUZKOA: para cada día, media ponderada por área de la previsión de cada estación
    (FWI, sus componentes y el tramo min-max), sin las estaciones que aún están calentando. Igual que
    en media_ponderada(), solo índices: ni temperatura, ni humedad, ni lluvia, ni viento.
    El tramo min-max es la media de los tramos de cada estación: orientativo."""
    total = sum(p for n, p in pesos.items() if n != "Gipuzkoa")
    if not total:
        return []
    por_fecha = {}
    for nombre, filas in previsiones.items():
        peso = pesos.get(nombre)
        if not peso or nombre == "Gipuzkoa":
            continue
        for f in filas:
            if not f.get("calentando"):
                if f.get("ifg") is None and f.get("fwi") is not None:   # previsiones antiguas sin Basugix
                    f["ifg"] = round(ifg_calc(f["fwi"], f["fecha"], componente_sur(f.get("dir")), f.get("W")), 2)
                por_fecha.setdefault(f["fecha"], {})[nombre] = f
    VARS = ("ffmc", "dmc", "dc", "isi", "bui", "fwi", "min", "max", "ifg")
    salida = []
    for fecha in sorted(por_fecha):
        dias = por_fecha[fecha]
        peso_dia = sum(pesos[n] for n in dias)
        if peso_dia < total * cobertura_minima:
            continue
        prom = {v: sum(pesos[n] * dias[n][v] for n in dias) / peso_dia for v in VARS}
        fwi = prom["fwi"]
        con_ico = [n for n in dias if dias[n].get("icona") is not None]
        p_ico = sum(pesos[n] * dias[n]["icona"] for n in con_ico) / sum(pesos[n] for n in con_ico) if con_ico else None
        v = ref.get(("Gipuzkoa", int(fecha[5:7])))
        salida.append({
            "fecha": fecha, "k": min(d["k"] for d in dias.values()),
            "T": None, "H": None, "W": None, "R": None, "dir": None, "sur": None, "mult_viento": None,
            **{k: round(prom[k], 1) for k in VARS},
            "clase": clase(fwi), "pct": rango_percentil(v, fwi) if (v and len(v) >= 30) else None,
            "clase_ifg": clase_ifg(prom["ifg"]),
            "icona": int(round(p_ico)) if p_ico is not None else None, "clase_icona": ico.nivel(p_ico) if p_ico is not None else None,
            "calentando": False, "lluvia_medida_h": None, "cobertura": round(100 * peso_dia / total),
        })
    return salida


def referencia(cascadas):
    """(estación, mes) -> lista ordenada de FWI históricos, sin los días de calentamiento."""
    ref = {}
    for nombre, dias in cascadas.items():
        for d in dias:
            if not d["calentando"]:
                ref.setdefault((nombre, int(d["fecha"][5:7])), []).append(d["fwi"])
    for v in ref.values():
        v.sort()
    return ref


def percentil_valor(v, q):
    return v[min(len(v) - 1, max(0, math.ceil(q * len(v)) - 1))]


def rango_percentil(v, x):
    """Percentil (0-100) de x dentro de la lista ordenada v, con rango medio para los empates."""
    return round(100 * (bisect_left(v, x) + bisect_right(v, x)) / 2 / len(v))


# ---------------------------------------------------------------- histórico
def leer_historial():
    datos = {n: {} for n in list(ew.ESTACIONES) + list(NOMBRES_EXTRA) + list(MODELO_ESTACIONES)}
    # (NOTAS_ESTACIONES ya incluye Zarautz y, si está disponible, Altzola)
    if HISTORIAL.exists():
        with open(HISTORIAL, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                n = r.get("estacion")
                if n not in datos:
                    continue
                try:
                    date.fromisoformat(r["fecha"])
                    dir_txt = (r.get("direccion") or "").strip()
                    datos[n][r["fecha"]] = {
                        "fecha": r["fecha"],
                        "temperatura": float(r["temperatura"]),
                        "humedad": limitar_hr(float(r["humedad"])),
                        "viento": float(r["viento"]),
                        "lluvia": float(r["lluvia"]),
                        "direccion": float(dir_txt) if dir_txt else None,
                        "origen": ew.origen_de_fila(r),
                    }
                except (ValueError, KeyError):
                    continue
    return datos


def dato_publicado(dia, hora):
    """True si ya pasó MARGEN_PUBLICACION desde la hora del dato de ese día: lo que falte ya no va a
    llegar, así que se puede aplicar la regla de relleno (estación vecina / Open-Meteo) sin esperar."""
    return datetime.now(ZONA) >= datetime.combine(dia, datetime.min.time()).replace(hour=hora, tzinfo=ZONA) + MARGEN_PUBLICACION


def obtener_dia(cli, alm, sensores, cod, dia, dia_fin, hora):
    """Devuelve (fila, mensaje). fila es None si no se puede guardar todavía."""
    # Lluvia de 24 h: en los últimos días se exige completa (144 lecturas) mientras Euskalmet puede
    # estar publicando todavía, es decir, durante MARGEN_PUBLICACION tras la hora del dato. Pasado ese
    # margen, las lecturas que faltan ya no van a llegar: se acepta con hasta 6 perdidas (una hora), como
    # en los históricos. En días más antiguos se admite hasta un 10 % de huecos (MIN_LLUVIA).
    publicado = dato_publicado(dia, hora)
    if dia >= dia_fin - timedelta(days=2):
        minimo = ew.LECTURAS_POR_DIA - 6 if publicado else ew.LECTURAS_POR_DIA
    else:
        minimo = ew.MIN_LLUVIA
    # Pasado el margen de publicación se aplica ya la regla de relleno (antes solo con 3 días de antigüedad)
    datos, n, motivo = ew.obtener_dia(cli, alm, sensores, cod, dia, hora, minimo,
                                      rellenar_huecos=publicado)
    if datos is None:
        return None, motivo + ("; se reintentará" if dia >= dia_fin - timedelta(days=6) else "")
    t, h, w, ll, dv, origen = datos
    if origen:
        aviso = f" (rellenado: {origen})"
    else:
        aviso = "" if n >= ew.LECTURAS_POR_DIA else f" (lluvia: {n}/{ew.LECTURAS_POR_DIA} lecturas)"
    fila = {"fecha": dia.isoformat(), "temperatura": round(t, 1), "humedad": round(limitar_hr(h), 1),
            "viento": round(w * 3.6, 1), "lluvia": ll, "direccion": round(dv, 0) if dv is not None else None,
            "origen": origen}
    return fila, aviso


def descargar(cli, sensores, datos, dia_fin, primera, hora, max_dias, alm=None, limite=None):
    alm = alm or ew.Almacen(cli)
    nuevas = 0
    for nombre, cod in ew.ESTACIONES.items():
        sens = sensores.get(cod)
        if not sens:
            print(f"{nombre}: sin sensores detectados, se omite.")
            continue
        fechas = datos[nombre]
        desde = date.fromisoformat(max(fechas)) + timedelta(days=1) if fechas else primera
        desde = min(desde, dia_fin - timedelta(days=6))      # reintenta huecos de la última semana
        desde = max(desde, dia_fin - timedelta(days=max_dias))  # tope de seguridad
        dia = desde
        while dia <= dia_fin:
            if (limite is not None and time.monotonic() > limite) or cli.limite_agotado >= 2 or cli.errores_conexion >= 3:
                motivo = ("tiempo máximo alcanzado" if (limite is not None and time.monotonic() > limite)
                          else "la API sigue limitando las consultas" if cli.limite_agotado >= 2 else "Euskalmet no responde")
                print(f"\nSe detiene la descarga ({motivo}). Se continúa con lo ya descargado; el resto se reintentará en la próxima ejecución.", flush=True)
                return nuevas
            if dia.isoformat() not in fechas:
                try:
                    fila, msg = obtener_dia(cli, alm, sensores, cod, dia, dia_fin, hora)
                except RuntimeError as e:
                    fila, msg = None, str(e)[:120]
                if fila:
                    fechas[fila["fecha"]] = fila
                    nuevas += 1
                    print(f"{dia} {nombre}: T={fila['temperatura']} HR={fila['humedad']} "
                          f"V={fila['viento']} km/h lluvia={fila['lluvia']} mm{msg}")
                else:
                    print(f"{dia} {nombre}: omitido ({msg})")
            dia += timedelta(days=1)
    return nuevas


# ---------------------------------------------------------------- salida
def lluvia_con_observada(alm, cod, sens, horas):
    """Lluvia de la ventana de 24 h de una estimación, mezclando lo ya medido con la previsión.

    Cada hora completa (6 lecturas de 10 minutos) usa lo medido por la estación; las horas aún sin
    medir usan la previsión. Las horas que todavía no han terminado (con 10 min de margen para que
    Euskalmet publique) no se piden a la API. Devuelve (mm, horas_medidas)."""
    total, medidas = 0.0, 0
    limite = datetime.now(ZONA).replace(tzinfo=None) - timedelta(minutes=10)
    for ts, prev_mm in horas:
        fin = datetime.strptime(ts, "%Y-%m-%dT%H:%M")                     # fin de la hora (hora oficial)
        if fin > limite:                                                   # aún no ha terminado: previsión
            total += prev_mm
            continue
        b = fin - timedelta(hours=1)
        du, hu, _ = ew.a_utc(b.date(), b.hour)                              # Euskalmet va en UTC
        d = alm.hora(cod, "lluvia", sens, du, hu)
        trozos = [d.get((hu, m)) for m in range(0, 60, 10)]
        if all(x is not None for x in trozos):
            total += sum(float(x) for x in trozos)
            medidas += 1
        else:
            total += prev_mm
    return round(total, 2), medidas


def descargar_mutriku(datos, dia_fin, hora, dias_atras=3):
    """Rellena los últimos días de Mutriku con la estimación de Open-Meteo (sin estación física).

    Solo cubre un margen corto (por defecto 3 días): para el histórico largo se usa
    mutriku_historico.py, ejecutado aparte, igual que con el resto de estaciones y Euskalmet.
    """
    if pv is None:
        return 0
    nombre = "Mutriku"
    existentes = datos.setdefault(nombre, {})
    faltan = [dia_fin - timedelta(days=k) for k in range(dias_atras)
              if (dia_fin - timedelta(days=k)).isoformat() not in existentes]
    if not faltan:
        return 0
    try:
        tabla = pv.descargar_horario(*COORD[nombre])
    except RuntimeError as e:
        print(f"{nombre}: no se ha podido descargar de Open-Meteo ({type(e).__name__}: {str(e)[:150]})")
        return 0
    nuevas = 0
    for dia in sorted(faltan):
        e = pv.entradas_dia(tabla, dia, hora)
        if not e:
            continue
        T, H, W, DV, P, _ = e
        existentes[dia.isoformat()] = {"fecha": dia.isoformat(), "temperatura": round(T, 1), "humedad": round(limitar_hr(H), 1),
                                       "viento": round(W, 1), "lluvia": round(P, 1),
                                       "direccion": round(DV) if DV is not None else None}
        nuevas += 1
        print(f"{dia} {nombre} (Open-Meteo, sin estación): T={T:.1f} HR={H:.0f} viento={W:.1f} km/h lluvia={P:.1f} mm")
    return nuevas


def descargar_zarautz(cli, alm, sensores, datos, dia_fin, hora, max_dias):
    """Rellena los días que falten de Zarautz (C064 + C086 Inurritza, ver zarautz.py)."""
    if zr is None:
        return 0
    nombre = zr.NOMBRE
    existentes = datos.setdefault(nombre, {})
    sens = sensores.setdefault(nombre, {})
    if not zr.asegurar_sensores(cli, sens, dia_fin, alm, hora):
        print(f"{nombre}: sensores incompletos (Zarautz C064 / Inurritza C086), se omite esta ejecución.")
        return 0
    desde = date.fromisoformat(max(existentes)) + timedelta(days=1) if existentes else dia_fin - timedelta(days=max_dias)
    desde = min(desde, dia_fin - timedelta(days=6))        # reintenta huecos de la última semana
    desde = max(desde, dia_fin - timedelta(days=max_dias))
    nuevas = 0
    dia = desde
    while dia <= dia_fin:
        if dia.isoformat() not in existentes:
            fila, motivo = zr.leer_dia(cli, alm, sens, dia, hora,
                                       rellenar_huecos=dato_publicado(dia, hora))
            if fila:
                existentes[fila["fecha"]] = fila
                nuevas += 1
                print(f"{dia} {nombre}: T={fila['temperatura']} HR={fila['humedad']} "
                      f"viento={fila['viento']} km/h lluvia={fila['lluvia']} mm dir={fila['direccion']}"
                      + (f" ({motivo})" if motivo else ""))
            else:
                print(f"{dia} {nombre}: {motivo}")
        dia += timedelta(days=1)
    return nuevas


def descargar_altzola(cli, alm, sensores, datos, dia_fin, hora, max_dias):
    """Rellena los días que falten de Altzola: C078 (temperatura/humedad/lluvia) + viento de
    Open-Meteo en sus coordenadas (ver altzola.py)."""
    if az is None or pv is None:
        return 0
    nombre = az.NOMBRE
    existentes = datos.setdefault(nombre, {})
    sens = sensores.setdefault(nombre, {})
    if not az.asegurar_sensores(cli, sens, dia_fin):
        print(f"{nombre}: sensores incompletos (Altzola C078), se omite esta ejecución.")
        return 0
    desde = date.fromisoformat(max(existentes)) + timedelta(days=1) if existentes else dia_fin - timedelta(days=max_dias)
    desde = min(desde, dia_fin - timedelta(days=6))        # reintenta huecos de la última semana
    desde = max(desde, dia_fin - timedelta(days=max_dias))
    faltan = [desde + timedelta(days=k) for k in range((dia_fin - desde).days + 1)
              if (desde + timedelta(days=k)).isoformat() not in existentes]
    if not faltan:
        return 0
    try:
        tabla = pv.descargar_horario(*az.COORD)
    except RuntimeError as e:
        print(f"{nombre}: no se ha podido descargar el viento de Open-Meteo ({type(e).__name__}: {str(e)[:150]})")
        return 0
    nuevas = 0
    for dia in faltan:
        e = pv.entradas_dia(tabla, dia, hora)
        viento = (e[2], e[3]) if e else None
        fila, motivo = az.leer_dia(cli, alm, sens, dia, hora, viento,
                                   rellenar_huecos=dato_publicado(dia, hora))
        if fila:
            existentes[fila["fecha"]] = fila
            nuevas += 1
            print(f"{dia} {nombre}: T={fila['temperatura']} HR={fila['humedad']} "
                  f"viento={fila['viento']} km/h (Open-Meteo) lluvia={fila['lluvia']} mm dir={fila['direccion']}"
                  + (f" ({motivo})" if motivo else ""))
        else:
            print(f"{dia} {nombre}: {motivo}")
    return nuevas


def crear_previsor(alm, sensores, hora):
    """Devuelve una función que calcula la previsión a 0-3 días de cada estación (o None si no está disponible)."""
    if pv is None:
        return None

    def previsor(estados, ref, ahora):
        corr = pv.cargar_json("datos/correcciones_prevision.json")
        inc = pv.cargar_json("datos/incertidumbre_prevision.json")
        if not corr or not inc or pv.MODELO not in corr or pv.MODELO not in inc:
            raise RuntimeError("faltan datos/correcciones_prevision.json o datos/incertidumbre_prevision.json")
        corr, inc = corr[pv.MODELO], inc[pv.MODELO]
        hoy = ahora.date()
        resultado = {}
        for nombre, (lat, lon, alt) in COORD.items():
            est = estados.get(nombre)
            if not est or "fecha" not in est or est["fecha"] < hoy - timedelta(days=3):
                print(f"Previsión {nombre}: sin estado reciente, se omite.")
                continue
            tabla = pv.descargar_horario(lat, lon, alt)
            F, M, D = est["F"], est["M"], est["D"]
            EI = dict(est.get("ICO") or ico.estado_inicial())
            filas, dia = [], est["fecha"] + timedelta(days=1)
            while dia <= hoy + timedelta(days=3):
                j = (dia - hoy).days
                e = pv.entradas_dia(tabla, dia, hora)
                if e is None:
                    break
                T, H, W, DV, P, horas = e
                T, H, W = pv.corregir(corr.get(f"{nombre}|{min(3, max(0, j))}", IDENTIDAD), T, H, W)
                H = limitar_hr(H)
                medidas = 0
                cod_est = ew.ESTACIONES.get(nombre)
                if nombre in LLUVIA_DE and ew.ESTACIONES.get(LLUVIA_DE[nombre]):   # Pasaia: lluvia real de Miramon
                    cod_lluvia = ew.ESTACIONES[LLUVIA_DE[nombre]]
                    sens_lluvia = sensores.get(cod_lluvia)
                elif cod_est:
                    cod_lluvia, sens_lluvia = cod_est, sensores.get(cod_est)
                elif zr and nombre == zr.NOMBRE:      # Zarautz: la lluvia es de Inurritza (otra estación)
                    cod_lluvia, sens_lluvia = zr.ESTACION_LLUVIA, sensores.get(nombre)
                elif nombre in CODIGO_HIBRIDO:         # Altzola: la lluvia es de la misma estación que T/HR
                    cod_lluvia, sens_lluvia = CODIGO_HIBRIDO[nombre], sensores.get(nombre)
                else:                                  # Mutriku u otro punto sin estación real: no hay nada que mezclar
                    cod_lluvia, sens_lluvia = None, None
                # Primera estimación pendiente: la de hoy (por la mañana) o, si el dato de hoy ya está cerrado,
                # la de mañana (por la tarde y la noche). Su ventana de lluvia ya ha empezado (desde la hora del
                # último dato), así que la lluvia caída en las horas completas se toma de la estación y el resto,
                # de la previsión. Los días siguientes, solo previsión.
                primera = dia == est["fecha"] + timedelta(days=1)
                if primera and j <= 1 and cod_lluvia and sens_lluvia and alm.cli.errores_conexion == 0 and alm.cli.limite_agotado < 2:
                    try:
                        P, medidas = lluvia_con_observada(alm, cod_lluvia, sens_lluvia, horas)
                    except (RuntimeError, KeyError):
                        pass
                F = ffmc_step(T, H, W, P, F)
                M = dmc_step(T, H, P, M, DMC_L[dia.month - 1])
                D = dc_step(T, P, D, DC_L[dia.month - 1])
                isi, bui = isi_calc(F, W), bui_calc(M, D)
                fwi = fwi_calc(isi, bui)
                IC = ico.paso_completo(EI, P, H, W, DV, dia)
                if j >= 0:
                    lo, hi = pv.rango(inc, j, fwi)
                    v = ref.get((nombre, dia.month))
                    sur = componente_sur(DV)
                    filas.append({
                        "fecha": dia.isoformat(), "k": j, "T": round(T, 1), "H": round(H, 1), "W": round(W, 1), "R": round(P, 1),
                        "dir": round(DV, 0) if DV is not None else None, "sur": sur,
                        "ffmc": round(F, 1), "dmc": round(M, 1), "dc": round(D, 1), "isi": round(isi, 1), "bui": round(bui, 1),
                        "fwi": round(fwi, 1), "min": round(lo, 1), "max": round(hi, 1), "clase": clase(fwi),
                        "mult_viento": mult_viento(fwi, sur, W),
                        "ifg": round(ifg_calc(fwi, dia.isoformat(), sur, W), 2),
                        "clase_ifg": clase_ifg(ifg_calc(fwi, dia.isoformat(), sur, W)),
                        "pct": rango_percentil(v, fwi) if (v and len(v) >= 30 and not est["calentando"]) else None,
                        **IC, "clase_icona": ico.nivel(IC["icona"]),
                        "calentando": est["calentando"], "lluvia_medida_h": medidas})
                dia += timedelta(days=1)
            resultado[nombre] = filas
            print(f"Previsión {nombre}: " + ", ".join(f"{f['fecha'][5:]} {f['fwi']} ({f['min']}-{f['max']})" for f in filas))
        info = {"modelo": pv.MODELO, "generada": ahora.isoformat(timespec="minutes"), "estado": "ok", "atribucion": pv.ATRIBUCION}
        return resultado, info

    return previsor


def registrar_previsiones(previsiones, ahora):
    """Guarda en datos/previsiones.csv la previsión emitida hoy, para poder compararla después con el
    FWI medido (fiabilidad a 1, 2 y 3 días). Una fila por (día de emisión, estación, día previsto):
    si el proceso corre varias veces el mismo día, se queda la última previsión de ese día."""
    campos = ["emitida", "estacion", "fecha", "adelanto", "fwi", "min", "max", "clase", "calculado", "ifg", "clase_ifg", "icona"]
    hoy = ahora.date()
    filas = {}
    if REGISTRO_PREVISIONES.exists():
        with open(REGISTRO_PREVISIONES, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                filas[(r["emitida"], r["estacion"], r["fecha"])] = r
    for nombre, lista in previsiones.items():
        for pr in lista:
            try:
                adelanto = (date.fromisoformat(pr["fecha"]) - hoy).days
            except (KeyError, ValueError):
                continue
            if adelanto < 0:
                continue
            filas[(hoy.isoformat(), nombre, pr["fecha"])] = {
                "emitida": hoy.isoformat(), "estacion": nombre, "fecha": pr["fecha"], "adelanto": adelanto,
                "fwi": pr.get("fwi"), "min": pr.get("min"), "max": pr.get("max"), "clase": pr.get("clase"),
                "calculado": 1 if pr.get("k") == 0 else 0, "ifg": pr.get("ifg"), "clase_ifg": pr.get("clase_ifg"),
                "icona": pr.get("icona")}
    REGISTRO_PREVISIONES.parent.mkdir(parents=True, exist_ok=True)
    with open(REGISTRO_PREVISIONES, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=campos, lineterminator="\n")
        w.writeheader()
        for k in sorted(filas):
            w.writerow({c: filas[k].get(c, "") for c in campos})


def escribir_historico(cascadas, ref, orden_json):
    """docs/data/historico.json: todos los días de cada estación (y GIPUZKOA) desde el principio, en
    columnas compactas, para que la web pueda enseñar la situación de cualquier fecha (mapa, tarjetas
    e informe). La web solo lo descarga si se elige una fecha anterior a las que trae fwi.json."""
    salida = {"version": 1, "estaciones": {}}
    for nombre in orden_json:
        dias = cascadas.get(nombre) or []
        if not dias:
            continue
        ini = date.fromisoformat(dias[0]["fecha"])
        n = (date.fromisoformat(dias[-1]["fecha"]) - ini).days + 1
        cols = {k: [None] * n for k in ("fwi", "pct", "T", "H", "W", "R", "dir", "ffmc", "dmc", "dc", "isi", "bui",
                                         "cal", "cob", "ifg", "org", "ico")}
        for d in dias:
            i = (date.fromisoformat(d["fecha"]) - ini).days
            v = ref.get((nombre, int(d["fecha"][5:7])))
            cols["fwi"][i] = d["fwi"]
            cols["pct"][i] = rango_percentil(v, d["fwi"]) if (v and len(v) >= 30 and not d.get("calentando")) else None
            cols["ifg"][i] = d.get("ifg")
            cols["ico"][i] = d.get("icona")
            cols["org"][i] = d.get("origen") or None   # datos rellenados y de dónde (vacío = todo medido)
            for k in ("T", "H", "W", "R", "ffmc", "dmc", "dc", "isi", "bui"):
                x = d.get(k)
                cols[k][i] = round(x, 1) if isinstance(x, (int, float)) else None
            cols["dir"][i] = round(d["dir"]) if isinstance(d.get("dir"), (int, float)) else None
            cols["cal"][i] = 1 if d.get("calentando") else 0
            cols["cob"][i] = d.get("cobertura")
        # columnas que no tienen ningún dato (p. ej. viento en GIPUZKOA) no se publican
        salida["estaciones"][nombre] = {"inicio": ini.isoformat(),
                                        **{k: v for k, v in cols.items() if any(x is not None for x in v)}}
    HISTORICO_WEB.parent.mkdir(parents=True, exist_ok=True)
    HISTORICO_WEB.write_text(json.dumps(salida, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def bgx_de_ifg(v):
    """Basugix a partir del multiplicador IFG: 20 = día medio; +10 puntos = probabilidad doble."""
    return max(0.0, 20 + 10 * math.log2(max(v, 1e-6)))


def clase_bgx(v):
    for nombre, tope in (("Muy bajo", 10), ("Bajo", 20), ("Moderado", 30), ("Alto", 40), ("Muy alto", 50)):
        if round(v, 1) < tope:
            return nombre
    return "Extremo"


def verificar_previsiones(cascadas, hoy, dias=365):
    """Compara las previsiones guardadas en datos/previsiones.csv con lo medido después.

    Para 1, 2 y 3 días de antelación, por separado para el conjunto de estaciones y para GIPUZKOA:
    número de casos, error medio absoluto, tendencia (media de previsto - medido), % de veces que el
    valor medido cayó dentro del tramo mín-máx y % de nivel acertado. Para el FWI y para Basugix."""
    if not REGISTRO_PREVISIONES.exists():
        return None
    medido = {(n, d["fecha"]): d for n, dd in cascadas.items() for d in dd if not d.get("calentando")}
    desde = (hoy - timedelta(days=dias)).isoformat()
    acum = {}
    emisiones = set()
    with open(REGISTRO_PREVISIONES, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                ad = int(r["adelanto"])
                pf = float(r["fwi"])
            except (KeyError, ValueError):
                continue
            if ad not in (1, 2, 3) or r["emitida"] < desde:
                continue
            o = medido.get((r["estacion"], r["fecha"]))
            if not o:
                continue
            emisiones.add(r["emitida"])
            grupo = "Gipuzkoa" if r["estacion"] == "Gipuzkoa" else "estaciones"
            a = acum.setdefault((grupo, ad), {"n": 0, "fwi": [0, 0, 0, 0, 0], "bgx": [0, 0, 0, 0, 0], "ico": [0, 0, 0, 0, 0]})
            a["n"] += 1
            # FWI: |error|, error, dentro del tramo, casos con tramo, nivel acertado
            e = pf - o["fwi"]
            a["fwi"][0] += abs(e); a["fwi"][1] += e
            try:
                mn, mx = float(r["min"]), float(r["max"])
                a["fwi"][3] += 1
                a["fwi"][2] += 1 if mn <= o["fwi"] <= mx else 0
            except (KeyError, ValueError):
                mn = mx = None
            a["fwi"][4] += 1 if clase(pf) == o.get("clase", clase(o["fwi"])) else 0
            # Basugix (si la previsión guardó su IFG)
            try:
                pi = float(r["ifg"])
            except (KeyError, ValueError, TypeError):
                pi = None
            if pi and o.get("ifg"):
                pb, ob = bgx_de_ifg(pi), bgx_de_ifg(o["ifg"])
                eb = pb - ob
                a.setdefault("nb", 0); a["nb"] += 1
                a["bgx"][0] += abs(eb); a["bgx"][1] += eb
                if mn is not None:
                    # el tramo de FWI se traslada a Basugix con la misma época y viento que la previsión
                    bmn = pb + 10 * IFG_B1 * math.log2((1 + mn) / (1 + pf))
                    bmx = pb + 10 * IFG_B1 * math.log2((1 + mx) / (1 + pf))
                    a["bgx"][3] += 1
                    a["bgx"][2] += 1 if bmn - 0.05 <= ob <= bmx + 0.05 else 0
                a["bgx"][4] += 1 if clase_bgx(pb) == clase_bgx(ob) else 0
            # ICONA (si la previsión lo guardó): sin tramo mín-máx
            try:
                pc = float(r.get("icona") or "")
            except ValueError:
                pc = None
            if pc is not None and o.get("icona") is not None:
                ec = pc - o["icona"]
                a.setdefault("nc", 0); a["nc"] += 1
                a["ico"][0] += abs(ec); a["ico"][1] += ec
                a["ico"][4] += 1 if ico.nivel(pc) == ico.nivel(o["icona"]) else 0
    if not acum:
        return {"emisiones": 0, "grupos": {}}
    grupos = {}
    for (g, ad), a in sorted(acum.items()):
        res = {"n": a["n"]}
        for k, n in (("fwi", a["n"]), ("bgx", a.get("nb", 0)), ("ico", a.get("nc", 0))):
            v = a[k]
            if n:
                res[k] = {"mae": round(v[0] / n, 1), "sesgo": round(v[1] / n, 1),
                          "en_tramo": round(100 * v[2] / v[3]) if v[3] else None,
                          "nivel": round(100 * v[4] / n), "n": n}
        grupos.setdefault(g, {})[str(ad)] = res
    return {"emisiones": len(emisiones), "desde": min(emisiones), "hasta": max(emisiones), "grupos": grupos}


# ---------------------------------------------------------------- cierre del día (00:00-24:00)
LABURPENA = Path("datos/eguneko_laburpena.csv")          # resumen de cada día natural, por estación
LABURPENA_WEB = Path("docs/data/laburpena.json")          # lo mismo, para la web
LAB_CAMPOS = ["fecha", "estacion", "T_media", "T_max", "T_min", "HR_media", "viento_media_kmh",
              "direccion_media", "lluvia_dia_mm", "lecturas_T", "lecturas_lluvia", "origen"]
LAB_DIAS_ATRAS = 3        # si una mañana no se ejecutó, se recuperan hasta 3 días


def _lecturas_dia(alm, cod, sens, var, dia):
    """Las 144 lecturas de 10 minutos del día natural (hora oficial) de una variable: {(fecha_utc, h, m): valor}."""
    if not sens or var not in sens:
        return {}
    du, hu, _ = ew.a_utc(dia, 0)
    ini = datetime.combine(du, datetime.min.time()).replace(hour=hu)
    out = {}
    for h in range(24):
        t = ini + timedelta(hours=h)
        try:
            d = alm.hora(cod, var, sens, t.date(), t.hour)
        except RuntimeError:
            continue
        for m in range(0, 60, 10):
            v = d.get((t.hour, m))
            if v is not None:
                out[(t.date(), t.hour, m)] = float(v)
    return out


def resumen_dia(alm, fuentes, dia):
    """Cierre de un día natural. fuentes: {variable: (código de estación, sensores)}.
    Medias, máximo y mínimo de temperatura, dirección media vectorial (ponderada por la velocidad) y
    lluvia total. Un valor solo se da si hay suficientes lecturas (lluvia: 138 de 144; el resto: 100)."""
    lec = {v: _lecturas_dia(alm, cod, sens, v, dia) for v, (cod, sens) in fuentes.items()}
    r = {"lecturas_T": len(lec.get("temperatura", {})), "lecturas_lluvia": len(lec.get("lluvia", {}))}
    T = list(lec.get("temperatura", {}).values())
    if len(T) >= 100:
        r.update(T_media=round(sum(T) / len(T), 1), T_max=round(max(T), 1), T_min=round(min(T), 1))
    H = list(lec.get("humedad", {}).values())
    if len(H) >= 100:
        r["HR_media"] = round(sum(H) / len(H), 0)
    W = lec.get("viento", {})
    if len(W) >= 100:
        r["viento_media_kmh"] = round(sum(W.values()) / len(W) * ew.VIENTO_FACTOR, 1)
        D = lec.get("direccion", {})
        comunes = [k for k in W if k in D]
        if len(comunes) >= 100:
            u = sum(-W[k] * math.sin(math.radians(D[k])) for k in comunes)
            v = sum(-W[k] * math.cos(math.radians(D[k])) for k in comunes)
            if abs(u) + abs(v) > 1e-9:
                r["direccion_media"] = round(math.degrees(math.atan2(-u, -v))) % 360
    R = list(lec.get("lluvia", {}).values())
    if len(R) >= ew.LECTURAS_POR_DIA - 6:
        r["lluvia_dia_mm"] = round(sum(R), 1)
    return r


def resumen_modelo(tabla, dia):
    """Cierre de un día natural con los datos horarios de Open-Meteo (pv.descargar_horario):
    {'AAAA-MM-DDTHH:MM': (T, HR, viento_kmh, dirección, lluvia de la hora previa)}."""
    horas = [tabla.get(f"{dia.isoformat()}T{h:02d}:00") for h in range(24)]
    if any(x is None or None in x[:4] for x in horas):
        return {}
    T = [x[0] for x in horas]; H = [x[1] for x in horas]; W = [x[2] for x in horas]; D = [x[3] for x in horas]
    u = sum(-w * math.sin(math.radians(d)) for w, d in zip(W, D))
    v = sum(-w * math.cos(math.radians(d)) for w, d in zip(W, D))
    r = {"T_media": round(sum(T) / 24, 1), "T_max": round(max(T), 1), "T_min": round(min(T), 1),
         "HR_media": round(sum(H) / 24, 0), "viento_media_kmh": round(sum(W) / 24, 1)}
    if abs(u) + abs(v) > 1e-9:
        r["direccion_media"] = round(math.degrees(math.atan2(-u, -v))) % 360
    # la lluvia de cada marca horaria es la de la hora anterior: el día va de la 01:00 a las 24:00 (00:00 del día siguiente)
    lluvias = [tabla.get(f"{dia.isoformat()}T{h:02d}:00") for h in range(1, 24)] + [tabla.get(f"{(dia + timedelta(days=1)).isoformat()}T00:00")]
    if all(x is not None and x[4] is not None for x in lluvias):
        r["lluvia_dia_mm"] = round(sum(x[4] for x in lluvias), 1)
    return r


def actualizar_laburpena(alm, sensores, ahora, limite=None):
    """Calcula el cierre de los días naturales ya terminados que falten (hasta LAB_DIAS_ATRAS atrás),
    lo añade a datos/eguneko_laburpena.csv y publica docs/data/laburpena.json."""
    filas = {}
    if LABURPENA.exists():
        with open(LABURPENA, newline="", encoding="utf-8") as f:
            for x in csv.DictReader(f):
                filas[(x["fecha"], x["estacion"])] = x
    fuentes = {n: {v: (c, sensores.get(c)) for v in ("temperatura", "humedad", "viento", "direccion", "lluvia")}
               for n, c in ew.ESTACIONES.items()}
    if zr is not None and sensores.get(zr.NOMBRE):
        sz = sensores[zr.NOMBRE]
        fuentes[zr.NOMBRE] = {v: (zr.ESTACION_LLUVIA if v == "lluvia" else zr.ESTACION, sz) for v in ("temperatura", "humedad", "viento", "direccion", "lluvia")}
    if az is not None and sensores.get(az.NOMBRE):
        fuentes[az.NOMBRE] = {v: (az.ESTACION, sensores[az.NOMBRE]) for v in ("temperatura", "humedad", "lluvia")}   # sin anemómetro
    ayer = ahora.date() - timedelta(days=1)
    nuevos = 0
    for k in range(LAB_DIAS_ATRAS, 0, -1):
        dia = ahora.date() - timedelta(days=k)
        for nombre, fu in fuentes.items():
            if (dia.isoformat(), nombre) in filas:
                continue
            if limite and time.monotonic() > limite:
                print("Cierre del día: sin tiempo; se completará en la siguiente ejecución.")
                break
            r = resumen_dia(alm, fu, dia)
            if "T_media" not in r and "lluvia_dia_mm" not in r:
                if dia < ayer:
                    print(f"Cierre {dia} {nombre}: sin lecturas suficientes.")
                continue          # ayer: puede que aún no esté todo publicado; se reintenta
            filas[(dia.isoformat(), nombre)] = dict(r, fecha=dia.isoformat(), estacion=nombre)
            nuevos += 1
    # Puntos sin medición (o sin una variable): datos horarios de Open-Meteo en sus coordenadas.
    # Mutriku: todo el cierre (no hay estación); Altzola: solo el viento (no tiene anemómetro).
    if pv is not None:
        for nombre, solo_viento in (("Mutriku", False), ("Altzola", True)):
            pendientes = [ahora.date() - timedelta(days=k) for k in range(LAB_DIAS_ATRAS, 0, -1)]
            pendientes = [d for d in pendientes if (solo_viento and (d.isoformat(), nombre) in filas and not filas[(d.isoformat(), nombre)].get("viento_media_kmh"))
                          or (not solo_viento and (d.isoformat(), nombre) not in filas)]
            if not pendientes or nombre not in COORD:
                continue
            try:
                tabla = pv.descargar_horario(*COORD[nombre])
            except Exception as e:
                print(f"Cierre del día {nombre} (Open-Meteo): {e}")
                continue
            for d in pendientes:
                r = resumen_modelo(tabla, d)
                if not r:
                    continue
                k = (d.isoformat(), nombre)
                if solo_viento:
                    filas[k].update({c: r[c] for c in ("viento_media_kmh", "direccion_media") if c in r})
                    filas[k]["origen"] = "viento:Open-Meteo"
                else:
                    filas[k] = dict(r, fecha=d.isoformat(), estacion=nombre, origen="Open-Meteo")
                nuevos += 1
    if nuevos:
        LABURPENA.parent.mkdir(parents=True, exist_ok=True)
        with open(LABURPENA, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=LAB_CAMPOS, lineterminator="\n")
            w.writeheader()
            for k in sorted(filas):
                w.writerow({c: filas[k].get(c, "") for c in LAB_CAMPOS})
        print(f"Cierre del día: {nuevos} resúmenes nuevos.")
    # para la web: {estación: {fecha: [Tmedia, Tmax, Tmin, HRmedia, viento, dirección, lluvia]}}
    web = {}
    num = lambda v: None if v in ("", None) else float(v)
    for (f_, n), x in sorted(filas.items()):
        web.setdefault(n, {})[f_] = [num(x.get(c)) for c in ("T_media", "T_max", "T_min", "HR_media", "viento_media_kmh", "direccion_media", "lluvia_dia_mm")]
    LABURPENA_WEB.parent.mkdir(parents=True, exist_ok=True)
    LABURPENA_WEB.write_text(json.dumps({"campos": ["T_media", "T_max", "T_min", "HR_media", "viento_media_kmh", "direccion_media", "lluvia_dia_mm"],
                                         "estaciones": web}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


# ---------------------------------------------------------------- red de pluviómetros (lluvia medida)
RED_LLUVIA = [   # (código, nombre, latitud, longitud): pluviómetros de Euskalmet en Gipuzkoa (Eskas, en la muga navarra)
    ('B096', 'Puerto de Pasaia', 43.33703, -1.92752),
    ('C017', 'Miramon', 43.2868, -1.97121),
    ('C023', 'Arrasate', 43.06958, -2.49308),
    ('C026', 'Berastegi', 43.1248, -1.98168),
    ('C028', 'Zegama', 42.9588, -2.29852),
    ('C029', 'Zizurkil', 43.1901, -2.06181),
    ('C043', 'Ordizia', 43.0484, -2.17755),
    ('C052', 'Ameraun', 43.1417, -1.95085),
    ('C058', 'Bidania', 43.146, -2.15502),
    ('C077', 'Andoain', 43.2109, -2.01559),
    ('C078', 'Altzola', 43.2419, -2.39784),
    ('C080', 'Añarbe', 43.2276, -1.84981),
    ('C084', 'Behobia', 43.346, -1.76117),
    ('C086', 'Inurritza', 43.27798, -2.16936),
    ('C0D0', 'Urkulu', 43.013, -2.47239),
    ('C0D1', 'Oñati', 43.0621, -2.43755),
    ('C0D2', 'San Prudentzio', 43.0835, -2.44745),
    ('C0D3', 'Aixola', 43.1547, -2.50123),
    ('C0DB', 'Aitzu', 43.1141, -2.323),
    ('C0DC', 'Ibai Eder', 43.1751, -2.25601),
    ('C0DD', 'Aizarnazabal', 43.2553, -2.24219),
    ('C0DE', 'Matxinbenta', 43.1135, -2.23513),
    ('C0E1', 'Amundarain', 43.0335, -2.15086),
    ('C0E5', 'Agauntza', 43.0179, -2.17748),
    ('C0E7', 'Estanda', 43.052, -2.21877),
    ('C0E8', 'Araxes', 43.1148, -2.04772),
    ('C0E9', 'Alegia', 43.1018, -2.10488),
    ('C0EA', 'Belauntza', 43.1424, -2.04845),
    ('C0EC', 'Lasarte', 43.2527, -2.02109),
    ('C0F0', 'Ereñozu', 43.242, -1.93922),
    ('C0F1', 'Eskas', 43.23939, -1.80332),
    ('C0F4', 'Oiartzun', 43.3087, -1.88459),
]
RED_ESTADO = Path("datos/lluvia_red.json")     # lluvia por hora (hora oficial) de hoy y ayer, por estación
RED_WEB = Path("docs/data/lluvia_red.json")     # resumen para el mapa de la web
RED_SENSORES = Path("datos/sensores_lluvia.json")
RED_QC_VECINAS, RED_QC_MIN_MM, RED_QC_FRAC = 4, 3.0, 0.1   # control de calidad (ver qc_red)


def _sensor_red(alm, sensores_red, cod, dia):
    if cod in sensores_red:
        return sensores_red[cod]
    r = alm.cli.get(f"/euskalmet/readings/aggregated/summarized/byDay/forStation/{cod}/at/{dia:%Y}/{dia:%m}/{dia:%d}")
    if r.status_code != 200:
        return None
    for it in r.json().get("items", []):
        k = it.get("key") or ""
        if k.endswith("/" + ew.MEDIDAS["lluvia"]):
            s_, t_, m_ = k.split("/")
            sensores_red[cod] = {"sensor": s_, "tipo": t_, "medida": m_}
            return sensores_red[cod]
    return None


def _lluvia_hora(alm, cod, sens, dia, h):
    """Las seis lecturas de 10 minutos (mm, o None si no están) de la hora oficial h..h+1 del día."""
    du, hu, _ = ew.a_utc(dia, 0)
    t = datetime.combine(du, datetime.min.time()).replace(hour=hu) + timedelta(hours=h)
    d = alm.hora(cod, "lluvia", {"lluvia": sens}, t.date(), t.hour)
    return [None if d.get((t.hour, m)) is None else round(float(d.get((t.hour, m))), 2) for m in range(0, 60, 10)]


def qc_red(valores):
    """Control de calidad: una estación con casi nada de lluvia mientras sus vecinas más cercanas tienen
    lluvia clara (mediana >= 3 mm) se considera sospechosa (pluviómetro atascado, mantenimiento...).
    valores: {cod: mm}. Devuelve el conjunto de códigos sospechosos."""
    pos = {c: (la, lo) for c, _, la, lo in RED_LLUVIA}
    kx = math.cos(math.radians(43.15))
    malos = set()
    for c, v in valores.items():
        if v is None or c not in pos:
            continue
        otros = sorted((((pos[o][0] - pos[c][0]) ** 2 + ((pos[o][1] - pos[c][1]) * kx) ** 2), w)
                       for o, w in valores.items() if o != c and w is not None and o in pos)[:RED_QC_VECINAS]
        if len(otros) < 3:
            continue
        ws = sorted(w for _, w in otros)
        med = (ws[len(ws) // 2] + ws[(len(ws) - 1) // 2]) / 2
        if med >= RED_QC_MIN_MM and v <= RED_QC_FRAC * med:
            malos.add(c)
    return malos


def actualizar_red_lluvia(alm, ahora, limite=None):
    """Descarga las lecturas de 10 minutos nuevas de los pluviómetros de la red (hoy y, si falta algo, ayer)
    y publica la lluvia de los últimos 60 minutos, de hoy desde las 00:00 hasta la última lectura publicada
    y de ayer completo. Se guardan las lecturas por hora oficial; una hora incompleta se vuelve a pedir en
    las ejecuciones siguientes (durante 3 horas) hasta tener sus seis lecturas."""
    hoy, ayer = ahora.date(), ahora.date() - timedelta(days=1)
    try:
        est = json.loads(RED_ESTADO.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        est = {}
    dias = {k: v for k, v in est.get("dias", {}).items() if k in (hoy.isoformat(), ayer.isoformat())}
    try:
        sensores_red = json.loads(RED_SENSORES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        sensores_red = {}
    tope = ahora.replace(tzinfo=None) - timedelta(minutes=10)      # lecturas ya publicadas (margen de 10 min)
    llamadas = 0
    for dia in (ayer, hoy):
        reg = dias.setdefault(dia.isoformat(), {})
        base = datetime.combine(dia, datetime.min.time())
        for cod, nombre, _, _ in RED_LLUVIA:
            if limite and time.monotonic() > limite:
                break
            horas = reg.setdefault(cod, {})
            for h in range(24):
                ini_h = base + timedelta(hours=h)
                if ini_h + timedelta(minutes=10) > tope:          # ni una lectura de esa hora publicada aún
                    break
                prev = horas.get(str(h))
                completa = prev is not None and all(v is not None for v in prev)
                vieja = ini_h + timedelta(hours=4) < tope           # tras 3 h, se acepta lo que haya
                if completa or (prev is not None and vieja):
                    continue
                sens = _sensor_red(alm, sensores_red, cod, dia)
                if not sens:
                    break
                try:
                    horas[str(h)] = _lluvia_hora(alm, cod, sens, dia, h); llamadas += 1
                except RuntimeError:
                    break
    RED_ESTADO.parent.mkdir(parents=True, exist_ok=True)
    RED_ESTADO.write_text(json.dumps({"dias": dias}, separators=(",", ":")), encoding="utf-8")
    RED_SENSORES.write_text(json.dumps(sensores_red, ensure_ascii=False, indent=1), encoding="utf-8")

    def lecturas(dia, cod):
        """[(inicio de la lectura, mm o None)] del día, en orden."""
        base = datetime.combine(dia, datetime.min.time())
        hs = dias.get(dia.isoformat(), {}).get(cod, {})
        return [(base + timedelta(hours=h, minutes=10 * k), (hs.get(str(h)) or [None] * 6)[k]) for h in range(24) for k in range(6)]
    filas = []
    ultimo_ok = None
    for cod, nombre, la, lo in RED_LLUVIA:
        hoy_l = [(t, v) for t, v in lecturas(hoy, cod) if t + timedelta(minutes=10) <= tope]
        ayer_l = lecturas(ayer, cod)
        vh = [v for _, v in hoy_l if v is not None]
        va = [v for _, v in ayer_l if v is not None]
        ult = (ayer_l + hoy_l)
        ult = [x for x in ult if x[0] + timedelta(minutes=10) <= tope][-6:]
        vu = [v for _, v in ult if v is not None]
        if hoy_l:
            ultimo_ok = max(ultimo_ok or hoy_l[-1][0], hoy_l[-1][0])
        filas.append({"cod": cod, "nombre": nombre, "lat": la, "lon": lo,
                      "hoy": round(sum(vh), 1) if hoy_l and len(vh) >= 0.8 * len(hoy_l) else None, "hoy_lecturas": len(vh),
                      "ayer": round(sum(va), 1) if len(va) >= 138 else None, "ayer_lecturas": len(va),
                      "ultima": round(sum(vu), 1) if len(vu) >= 5 else None})
    for campo in ("ultima", "hoy", "ayer"):
        malos = qc_red({f["cod"]: f[campo] for f in filas})
        for f in filas:
            f[campo + "_sospechoso"] = f["cod"] in malos
    hasta = (ultimo_ok + timedelta(minutes=10)).strftime("%H:%M") if ultimo_ok else "00:00"
    RED_WEB.parent.mkdir(parents=True, exist_ok=True)
    RED_WEB.write_text(json.dumps({"actualizado": ahora.isoformat(timespec="minutes"), "hoy": hoy.isoformat(),
                                   "ayer": ayer.isoformat(), "hasta": hasta, "estaciones": filas},
                                  ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"Red de pluviómetros: {llamadas} horas descargadas; hoy hasta las {hasta}.")


# ---------------------------------------------------------------- red de anemómetros (viento medido)
# Mapa "Haize neurtua" de la web: velocidad y dirección del viento cada 10 minutos de las últimas horas.
# Se prueban todas las estaciones de la red de lluvia más Zarautz (C064, cuya lluvia viene de Inurritza):
# las que no tienen anemómetro (p. ej. Altzola) se descartan una vez y se recuerda en VIENTO_SENSORES.
RED_VIENTO = RED_LLUVIA + [('C064', 'Zarautz', 43.293, -2.14542)]
VIENTO_ESTADO = Path("datos/viento_red.json")      # lecturas de 10 minutos por hora UTC (solo se guardan unas horas)
VIENTO_WEB = Path("docs/data/viento_red.json")      # lo que lee el mapa de la web
VIENTO_SENSORES = Path("datos/sensores_viento.json")
VIENTO_HORAS = 3                                    # ventana del mapa, en horas (19 pasos de 10 minutos)
RACHA_NOMBRES = ("max_speed", "max_gust", "gust_speed", "max_wind_speed")                  # nombres posibles de la racha máxima
RACHA_SUFIJOS = tuple("measuresForWind/" + n for n in RACHA_NOMBRES)
VIENTO_MAX_KMH = 200.0                              # por encima de esto la lectura es un error del sensor
VIENTO_LISTA = Path("datos/estaciones_euskalmet.json")   # listado de estaciones de Euskalmet (se descarga una vez)
# Zona del mapa: (lat mín, lat máx, lon mín, lon máx) = Gipuzkoa más ~10 km de margen, para que las estaciones de
# alrededor mejoren la interpolación en los bordes. Con None se usan todas las estaciones de Euskadi con anemómetro
# (más llamadas a la API, y las de fuera de Gipuzkoa no se ven en el mapa).
VIENTO_CAJA = (42.82, 43.45, -2.65, -1.65)


def _utm30_a_wgs84(x, y):
    """ETRS89 / UTM huso 30N (las coordenadas oficiales de Euskadi) -> (latitud, longitud)."""
    a, f, k0 = 6378137.0, 1 / 298.257222101, 0.9996
    e2 = f * (2 - f); ep2 = e2 / (1 - e2)
    x -= 500000.0
    mu = (y / k0) / (a * (1 - e2 / 4 - 3 * e2 ** 2 / 64 - 5 * e2 ** 3 / 256))
    e1 = (1 - math.sqrt(1 - e2)) / (1 + math.sqrt(1 - e2))
    fi = (mu + (3 * e1 / 2 - 27 * e1 ** 3 / 32) * math.sin(2 * mu) + (21 * e1 ** 2 / 16 - 55 * e1 ** 4 / 32) * math.sin(4 * mu)
          + (151 * e1 ** 3 / 96) * math.sin(6 * mu) + (1097 * e1 ** 4 / 512) * math.sin(8 * mu))
    N1 = a / math.sqrt(1 - e2 * math.sin(fi) ** 2); T1 = math.tan(fi) ** 2; C1 = ep2 * math.cos(fi) ** 2
    R1 = a * (1 - e2) / (1 - e2 * math.sin(fi) ** 2) ** 1.5; D = x / (N1 * k0)
    lat = fi - (N1 * math.tan(fi) / R1) * (D ** 2 / 2 - (5 + 3 * T1 + 10 * C1 - 4 * C1 ** 2 - 9 * ep2) * D ** 4 / 24
                                           + (61 + 90 * T1 + 298 * C1 + 45 * T1 ** 2 - 252 * ep2 - 3 * C1 ** 2) * D ** 6 / 720)
    lon = math.radians(-3.0) + (D - (1 + 2 * T1 + C1) * D ** 3 / 6
                                + (5 - 2 * C1 + 28 * T1 - 3 * C1 ** 2 + 8 * ep2 + 24 * T1 ** 2) * D ** 5 / 120) / math.cos(fi)
    return math.degrees(lat), math.degrees(lon)


def _listar_estaciones_euskalmet(alm):
    """[(cod, nombre, lat, lon)] de todas las estaciones que publica Euskalmet, o None si no se puede leer el listado.
    Se guarda en VIENTO_LISTA (borra ese fichero para volver a descargarlo). El formato exacto de la respuesta no se
    conoce con seguridad, así que se aceptan varios nombres de campo, y se imprime el primer registro para poder
    ajustarlo si hiciera falta."""
    try:
        return [tuple(x) for x in json.loads(VIENTO_LISTA.read_text(encoding="utf-8"))]
    except (OSError, ValueError, TypeError):
        pass
    r = alm.cli.get("/euskalmet/stations")
    if r.status_code != 200:
        print(f"Listado de estaciones de Euskalmet: HTTP {r.status_code}; se usa la lista fija.")
        return None
    datos = r.json()
    items = datos if isinstance(datos, list) else next((datos[k] for k in ("stations", "items", "data", "results")
                                                        if isinstance(datos.get(k), list)), [])
    if not items:
        print("Listado de estaciones de Euskalmet: respuesta vacía; se usa la lista fija.")
        return None
    print("Listado de estaciones de Euskalmet: ejemplo de registro:", json.dumps(items[0], ensure_ascii=False)[:300])

    def campo(it, *claves):
        for k in claves:
            if it.get(k) is not None:
                return it[k]
        return None
    res = []
    for it in items:
        if not isinstance(it, dict):
            continue
        cod = campo(it, "id", "stationId", "code", "codigo")
        nombre = campo(it, "name", "stationName", "nombre", "title")
        if isinstance(nombre, dict):
            nombre = next(iter(nombre.values()), None)
        la = campo(it, "latitude", "lat", "latitud"); lo = campo(it, "longitude", "lon", "lng", "longitud")
        try:
            if la is None or lo is None:
                x, y = campo(it, "x", "utmX", "xUtm"), campo(it, "y", "utmY", "yUtm")
                la, lo = _utm30_a_wgs84(float(x), float(y))
            la, lo = float(la), float(lo)
            if abs(la) > 90 or abs(lo) > 180:                         # vienen en UTM aunque se llamen lat/lon
                la, lo = _utm30_a_wgs84(lo, la) if la > lo else _utm30_a_wgs84(la, lo)
        except (TypeError, ValueError):
            continue
        if cod and 41.5 < la < 44.5 and -4.0 < lo < -0.5:             # solo Euskadi y alrededores (descarta errores)
            res.append((str(cod), str(nombre or cod), round(la, 5), round(lo, 5)))
    if not res:
        print("Listado de estaciones de Euskalmet: no se han podido leer coordenadas; se usa la lista fija.")
        return None
    VIENTO_LISTA.parent.mkdir(parents=True, exist_ok=True)
    VIENTO_LISTA.write_text(json.dumps(res, ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"Listado de estaciones de Euskalmet: {len(res)} estaciones.")
    return res


def _estaciones_viento(alm):
    """Estaciones donde buscar anemómetro: las de la lista fija (coordenadas oficiales) más todas las de Euskalmet
    que caigan dentro de VIENTO_CAJA. Si no se puede leer el listado, solo la lista fija."""
    fijas = {c: (c, n, la, lo) for c, n, la, lo in RED_VIENTO}
    try:
        todas = _listar_estaciones_euskalmet(alm)
    except Exception as e:
        print("Listado de estaciones de Euskalmet:", type(e).__name__, str(e)[:150])
        todas = None
    for c, n, la, lo in todas or []:
        if c in fijas:
            continue
        if VIENTO_CAJA is None or (VIENTO_CAJA[0] <= la <= VIENTO_CAJA[1] and VIENTO_CAJA[2] <= lo <= VIENTO_CAJA[3]):
            fijas[c] = (c, n, la, lo)
    return list(fijas.values())


def _sensor_viento(alm, sensores_viento, cod, dia):
    """{'viento': sensor, 'direccion': sensor} de la estación, o None si no tiene anemómetro (o no se sabe aún)."""
    if cod in sensores_viento:
        s_cache = sensores_viento[cod]
        if not s_cache or "racha" in s_cache:          # {} = ya sabemos que no tiene anemómetro
            return s_cache or None
        # entrada antigua (sin "racha"): se vuelve a resolver una vez para buscar el sensor de racha
    r = alm.cli.get(f"/euskalmet/readings/aggregated/summarized/byDay/forStation/{cod}/at/{dia:%Y}/{dia:%m}/{dia:%d}")
    if r.status_code != 200:
        return None
    claves = [it.get("key") or "" for it in r.json().get("items", [])]
    if not claves:
        return None                                    # catálogo vacío: no se concluye nada, se reintenta otro día

    def buscar(sufijo):
        for k in claves:
            if k.endswith("/" + sufijo):
                s_, t_, m_ = k.split("/")
                return {"sensor": s_, "tipo": t_, "medida": m_}
        return None
    v = buscar(ew.MEDIDAS["viento"])
    if not v:
        sensores_viento[cod] = {}
        return None
    # la dirección no suele aparecer en el catálogo: se prueba con la veleta del mismo sensor
    d = buscar(ew.MEDIDAS_OPCIONALES["direccion"]) or dict(v, medida="mean_direction")
    # racha máxima: se prueban los nombres habituales y, si no, cualquier medida de viento "max_*" que no sea dirección
    rch = None
    for suf in RACHA_SUFIJOS:
        rch = buscar(suf)
        if rch:
            break
    if not rch:
        for k in claves:
            partes = k.split("/")
            if len(partes) == 3 and partes[1] == "measuresForWind" and "max" in partes[2] and "dir" not in partes[2]:
                rch = {"sensor": partes[0], "tipo": partes[1], "medida": partes[2]}
                break
    print(f"{cod}: medidas de viento en el catálogo: {sorted(k for k in claves if '/measuresForWind/' in k)}; "
          f"racha: {rch['medida'] if rch else 'no está en el catálogo (se probará al leer)'}")
    # "racha_ok": la medida figura en el catálogo; si no, se comprueba al leer las lecturas (_racha_hora)
    sensores_viento[cod] = {"viento": v, "direccion": d, "racha": rch or dict(v, medida=RACHA_NOMBRES[0]), "racha_ok": bool(rch)}
    return sensores_viento[cod]


def _racha_hora(alm, cod, sens, hora_utc, hay_viento):
    """Lecturas de racha máxima de la hora. Si la medida guardada no devuelve nada pero el anemómetro sí midió
    viento, se prueban los otros nombres posibles y se guarda el que funcione (sens['racha'], 'racha_ok')."""
    base = sens.get("racha") or dict(sens["viento"], medida=RACHA_NOMBRES[0])
    candidatos = [base] + [dict(sens["viento"], medida=m) for m in RACHA_NOMBRES if m != base["medida"]]
    if sens.get("racha_ok") or not hay_viento:
        candidatos = candidatos[:1]                     # ya comprobada, o no hay viento con el que comprobarla
    for c in candidatos:
        var = "racha:" + c["medida"]
        try:
            dr = alm.hora(cod, var, {var: c}, hora_utc.date(), hora_utc.hour)
        except RuntimeError:
            return {}
        if any(dr.get((hora_utc.hour, m)) is not None for m in range(0, 60, 10)):
            if not sens.get("racha_ok"):
                print(f"{cod}: racha = {c['medida']}")
            sens["racha"], sens["racha_ok"] = c, True
            return dr
    return {}


def _viento_hora(alm, cod, sens, hora_utc):
    """([km/h], [grados], [racha km/h]) de los seis tramos de 10 minutos de la hora UTC dada (None donde no hay lectura)."""
    dv = alm.hora(cod, "viento", sens, hora_utc.date(), hora_utc.hour)
    try:
        dd = alm.hora(cod, "direccion", sens, hora_utc.date(), hora_utc.hour)
    except RuntimeError:
        dd = {}                                        # sin dirección se sigue mostrando la velocidad
    hay_viento = any(dv.get((hora_utc.hour, m)) is not None for m in range(0, 60, 10))
    dr = _racha_hora(alm, cod, sens, hora_utc, hay_viento)
    vel, dirs, rach = [], [], []
    for m in range(0, 60, 10):
        x, y, z = dv.get((hora_utc.hour, m)), dd.get((hora_utc.hour, m)), dr.get((hora_utc.hour, m))
        x = None if x is None else float(x) * ew.VIENTO_FACTOR
        vel.append(round(x, 1) if x is not None and 0 <= x <= VIENTO_MAX_KMH else None)
        y = None if y is None else float(y)
        dirs.append(int(round(y)) % 360 if y is not None and 0 <= y <= 360 else None)
        z = None if z is None else float(z) * ew.VIENTO_FACTOR
        rach.append(round(z, 1) if z is not None and 0 <= z <= VIENTO_MAX_KMH else None)
    return vel, dirs, rach


def actualizar_red_viento(alm, ahora, limite=None):
    """Descarga las lecturas de 10 minutos de viento (velocidad y dirección) de los anemómetros de la red y
    publica las últimas VIENTO_HORAS horas. Se guardan las lecturas por hora UTC (como Euskalmet las sirve); una
    hora incompleta se vuelve a pedir en las ejecuciones siguientes (durante 4 horas)."""
    ahora_utc = ahora.astimezone(timezone.utc)
    tope = ahora_utc - timedelta(minutes=10)                       # igual que la lluvia: margen de 10 min
    ultimo = ahora_utc - timedelta(minutes=20)                     # último tramo de 10 min ya publicado
    ultimo = ultimo.replace(minute=ultimo.minute // 10 * 10, second=0, microsecond=0)
    n = VIENTO_HORAS * 6 + 1
    tramos = [ultimo - timedelta(minutes=10 * k) for k in range(n - 1, -1, -1)]
    horas = sorted({t.replace(minute=0) for t in tramos})
    clave_h = lambda h: h.strftime("%Y-%m-%dT%H")
    try:
        est = json.loads(VIENTO_ESTADO.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        est = {}
    guardado = {k: v for k, v in est.get("horas", {}).items() if k >= clave_h(horas[0])}
    try:
        sensores_viento = json.loads(VIENTO_SENSORES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        sensores_viento = {}
    ayer = ahora.date() - timedelta(days=1)
    hoy_iso = ahora.date().isoformat()
    llamadas = 0
    estaciones = _estaciones_viento(alm)
    for cod, nombre, _, _ in estaciones:
        if limite and time.monotonic() > limite:
            break
        pendientes = []
        cache_cod = sensores_viento.get(cod) or {}
        # racha aún sin encontrar en esta estación: se reintenta una vez al día con todas las horas de la ventana
        reprobar = bool(cache_cod) and not cache_cod.get("racha_ok") and cache_cod.get("racha_probada") != hoy_iso
        for h in horas:
            prev = guardado.get(clave_h(h), {}).get(cod)
            # las horas guardadas antes de existir la racha (sin "r") se piden otra vez una vez
            completa = prev is not None and "r" in prev and all(x is not None for x in prev["v"] + prev["d"])
            vieja = h + timedelta(hours=4) < tope                   # tras 4 h se acepta lo que haya
            if reprobar or not (completa or (prev is not None and vieja)):
                pendientes.append(h)
        if not pendientes:
            continue
        try:
            sens = _sensor_viento(alm, sensores_viento, cod, ayer)
        except RuntimeError:
            continue
        if not sens:
            continue
        for h in pendientes:
            try:
                v, d, r = _viento_hora(alm, cod, sens, h); llamadas += 3
            except RuntimeError:
                break
            guardado.setdefault(clave_h(h), {})[cod] = {"v": v, "d": d, "r": r}
        if reprobar and not sens.get("racha_ok"):
            sens["racha_probada"] = hoy_iso            # no se vuelve a probar hasta mañana
    if av is not None:
        try:
            av.registrar_rachas(guardado, ahora)        # racha máxima de cada día y estación (datos/racha_max.json)
        except Exception as e:
            print("No se han podido registrar las rachas máximas:", type(e).__name__, e)
    VIENTO_ESTADO.parent.mkdir(parents=True, exist_ok=True)
    VIENTO_ESTADO.write_text(json.dumps({"horas": guardado}, separators=(",", ":")), encoding="utf-8")
    VIENTO_SENSORES.write_text(json.dumps(sensores_viento, ensure_ascii=False, indent=1), encoding="utf-8")

    filas = []
    for cod, nombre, la, lo in estaciones:
        if not sensores_viento.get(cod):
            continue
        v, d, r = [], [], []
        for t in tramos:
            reg = guardado.get(clave_h(t.replace(minute=0)), {}).get(cod)
            i = t.minute // 10
            v.append(reg["v"][i] if reg else None)
            d.append(reg["d"][i] if reg else None)
            r.append(reg["r"][i] if reg and reg.get("r") else None)
        filas.append({"cod": cod, "nombre": nombre, "lat": la, "lon": lo, "v": v, "d": d, "r": r})
    loc = [t.astimezone(ew.ZONA) for t in tramos]
    VIENTO_WEB.parent.mkdir(parents=True, exist_ok=True)
    VIENTO_WEB.write_text(json.dumps({"actualizado": ahora.isoformat(timespec="minutes"), "fecha": loc[-1].date().isoformat(),
                                      "hasta": loc[-1].strftime("%H:%M"), "paso_min": 10,
                                      "pasos": [t.strftime("%H:%M") for t in loc], "estaciones": filas},
                                     ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    con = sum(1 for f in filas if any(x is not None for x in f["v"]))
    con_r = sum(1 for f in filas if any(x is not None for x in f["r"]))
    print(f"Red de anemómetros: {llamadas} llamadas; {con} de {len(filas)} estaciones con datos ({con_r} con racha); último tramo {loc[-1]:%H:%M}.")


def escribir(datos, inicial, hora, ahora, dias_json, previsor=None):
    orden = list(ew.ESTACIONES) + list(NOMBRES_EXTRA) + list(MODELO_ESTACIONES)
    filas_csv = []
    cascadas, estados = {}, {}
    for nombre in orden:
        filas = [datos[nombre][k] for k in sorted(datos[nombre])]
        filas_csv += [[f["fecha"], nombre, f["temperatura"], f["humedad"], f["viento"], f["lluvia"],
                       f.get("direccion") if f.get("direccion") is not None else "",
                       f.get("origen", "")] for f in filas]
        fuente = LLUVIA_DE.get(nombre)
        if fuente and fuente in datos:          # índices con la lluvia de la estación vecina (ver LLUVIA_DE)
            otra = datos[fuente]
            filas = [dict(f, lluvia=otra[f["fecha"]]["lluvia"]) if f["fecha"] in otra and otra[f["fecha"]].get("lluvia") is not None
                     else f for f in filas]
        estados[nombre] = {}
        cascadas[nombre] = cascada(filas, inicial, estados[nombre])
    filas_csv.sort(key=lambda r: (r[0], orden.index(r[1])))

    HISTORIAL.parent.mkdir(parents=True, exist_ok=True)
    with open(HISTORIAL, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(CAMPOS)
        w.writerows(filas_csv)

    # Gipuzkoa: media ponderada por área de todas las estaciones (después de escribir el CSV:
    # no es un dato medido, no debe mezclarse con las filas reales del histórico).
    pesos = cargar_pesos()
    orden_json = sorted(orden)   # estaciones en orden alfabético en la web
    if pesos:
        cascadas["Gipuzkoa"] = media_ponderada(cascadas, pesos)
        orden_json = ["Gipuzkoa"] + orden_json   # Gipuzkoa siempre la primera, delante del alfabeto

    ref = referencia(cascadas)
    try:
        escribir_historico(cascadas, ref, orden_json)
    except (OSError, ValueError, KeyError) as e:   # nunca debe impedir publicar el panel
        print("No se ha podido escribir el histórico de la web:", e)
    clim = {}
    for (nombre, mes), v in ref.items():
        if len(v) >= 30:
            clim.setdefault(nombre, {})[str(mes)] = {
                "n": len(v), "p50": percentil_valor(v, 0.50), "p75": percentil_valor(v, 0.75),
                "p90": percentil_valor(v, 0.90), "p95": percentil_valor(v, 0.95),
                "p98": percentil_valor(v, 0.98)}

    # ---- previsión (opcional): si falla, se conserva la anterior marcada como obsoleta
    previsiones, info = None, None
    if previsor:
        try:
            previsiones, info = previsor(estados, ref, ahora)
        except Exception as e:     # un fallo de la previsión no debe impedir la actualización diaria
            print(f"Previsión no disponible: {type(e).__name__}: {str(e)[:200]}")
            info = {"estado": "error", "mensaje": str(e)[:200]}
    if previsiones is not None and pesos:
        previsiones["Gipuzkoa"] = prevision_media(previsiones, pesos, ref)
    if previsiones is not None and info and info.get("estado") == "ok":
        try:
            registrar_previsiones(previsiones, ahora)
        except (OSError, ValueError) as e:   # el registro nunca debe impedir publicar el panel
            print("No se ha podido guardar el registro de previsiones:", e)
    if previsiones is None and SALIDA.exists():
        try:
            viejo = json.loads(SALIDA.read_text(encoding="utf-8"))
            previsiones = {e["nombre"]: [x for x in e.get("prevision", []) if x["fecha"] >= ahora.date().isoformat()]
                           for e in viejo.get("estaciones", [])}
            vi = viejo.get("prevision_info") or {}
            info = dict(info or {}, estado="obsoleta", generada=vi.get("generada"), modelo=vi.get("modelo"), atribucion=vi.get("atribucion"))
        except (ValueError, KeyError, OSError):
            previsiones = None

    estaciones = []
    for nombre in orden_json:
        recientes = cascadas[nombre][-dias_json:]
        for d in recientes:
            v = ref.get((nombre, int(d["fecha"][5:7])))
            d["pct"] = rango_percentil(v, d["fwi"]) if (v and len(v) >= 30 and not d["calentando"]) else None
        codigo = ew.ESTACIONES.get(nombre) or CODIGO_HIBRIDO.get(nombre)
        estaciones.append({"nombre": nombre, "codigo": codigo, "n_total": len(cascadas[nombre]),
                           "modelo": nombre in MODELO_ESTACIONES, "nota": NOTAS_ESTACIONES.get(nombre),
                           "resumen": nombre == "Gipuzkoa",
                           "dias": recientes, "prevision": (previsiones or {}).get(nombre, [])})

    SALIDA.parent.mkdir(parents=True, exist_ok=True)
    try:
        verificacion = verificar_previsiones(cascadas, ahora.date())
    except (OSError, ValueError, KeyError) as e:   # nunca debe impedir publicar el panel
        print("No se ha podido verificar la previsión:", e)
        verificacion = None
    paquete = {
        "actualizado": ahora.isoformat(timespec="minutes"),
        "hora_dato": hora,
        "inicial": {"ffmc": inicial[0], "dmc": inicial[1], "dc": inicial[2]},
        "parametros": {"hueco_max": HUECO_MAX, "calentamiento": CALENTAMIENTO},
        "climatologia": clim,
        "prevision_info": info,
        "verificacion": verificacion,
        "estaciones": estaciones,
    }
    SALIDA.write_text(json.dumps(paquete, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def main() -> int:
    p = argparse.ArgumentParser(description="Actualiza el histórico y el JSON del panel FWI")
    p.add_argument("--clave", required=True, help="Ruta al fichero con la clave PRIVADA (PEM)")
    p.add_argument("--email", default=os.environ.get("EUSKALMET_EMAIL"), help="Email de la solicitud de clave")
    p.add_argument("--emisor", default="panel-fwi")
    p.add_argument("--hasta", default=None)
    p.add_argument("--desde", default=None)
    p.add_argument("--hora", type=int, default=None,
                   help="Hora del dato (por defecto, la del mediodía solar: 13 en invierno, 14 en verano)")
    p.add_argument("--max-dias", type=int, default=45, help="Tope de días a recuperar hacia atrás")
    p.add_argument("--dias-json", type=int, default=DIAS_JSON, help="Días recientes que se publican en la web")
    p.add_argument("--sin-prevision", action="store_true", help="No calcula la previsión a 0-3 días")
    p.add_argument("--tiempo-max", type=float, default=12.0, help="Minutos máximos de descarga de Euskalmet antes de seguir con lo que haya")
    p.add_argument("--solo-avisos", action="store_true", help="Solo actualiza las redes de pluviómetros y anemómetros y recalcula los avisos (ciclo ligero, cada hora)")
    p.add_argument("--ffmc", type=float, default=85.0)
    p.add_argument("--dmc", type=float, default=6.0)
    p.add_argument("--dc", type=float, default=15.0)
    a = p.parse_args()

    if not a.email:
        print("Falta el email (--email o variable EUSKALMET_EMAIL).")
        return 1
    ahora = datetime.now(ZONA)
    hora = a.hora if a.hora is not None else hora_solar(ahora.date())
    if a.hasta:
        dia_fin = date.fromisoformat(a.hasta)
    else:
        # el dato del mediodía solar (tramo HH:00-HH:09) está disponible poco después de HH:10
        limite = ahora.replace(hour=hora, minute=10, second=0, microsecond=0)   # desde HH:10 se intenta ya el dato de hoy
        dia_fin = ahora.date() if ahora >= limite else ahora.date() - timedelta(days=1)
    primera = date.fromisoformat(a.desde) if a.desde else dia_fin
    print(f"Hora del dato: {hora:02d}:00 ({'verano' if hora == 14 else 'invierno'}, mediodía solar aproximado).")

    try:
        ew.crear_token(a.clave, a.email, a.emisor)  # solo para validar la clave pronto
    except FileNotFoundError:
        print(f"No encuentro el fichero de la clave: {a.clave}")
        return 1
    except Exception as e:
        print("No he podido firmar el token con esa clave:", type(e).__name__, str(e)[:200])
        return 1

    cli = ew.Cliente(lambda: ew.crear_token(a.clave, a.email, a.emisor))
    cli.max_esperas = 3          # en la ejecución diaria no se espera una eternidad: lo pendiente se reintenta después
    cli.max_fallos = 2
    limite = time.monotonic() + a.tiempo_max*60
    ew.FICHERO_SENSORES = SENSORES
    SENSORES.parent.mkdir(parents=True, exist_ok=True)
    if a.solo_avisos:
        # ciclo ligero de avisos: lecturas de 10 minutos de lluvia y viento + avisos. No toca el FWI ni el histórico.
        alm = ew.Almacen(cli)
        for etiqueta, f in (("pluviómetros", actualizar_red_lluvia), ("anemómetros", actualizar_red_viento)):
            try:
                f(alm, ahora, limite)
            except Exception as e:
                print(f"No se ha podido actualizar la red de {etiqueta}:", type(e).__name__, e)
        if av is None:
            print("Falta avisos.py: no se calculan avisos.")
            return 1
        try:
            av.actualizar(ahora)
        except Exception as e:
            print("No se han podido calcular los avisos:", type(e).__name__, e)
            return 1
        print(f"\nListo (solo avisos): {cli.llamadas} llamadas a la API.")
        return 0
    try:
        sensores = ew.cargar_sensores(cli, dia_fin - timedelta(days=1))
    except RuntimeError as e:
        print(e)
        return 1
    if not sensores:
        print("No se ha podido detectar ningún sensor. Revisa la clave y el email.")
        return 1

    sensores_inicio = json.loads(json.dumps(sensores))
    datos = leer_historial()
    print(f"Histórico: {sum(len(v) for v in datos.values())} filas. Descargando hasta {dia_fin}...")
    alm = ew.Almacen(cli)
    # La dirección del viento no aparece en el catálogo de resúmenes diarios, así que si no se descarga
    # ningún día nuevo (caso habitual día a día) no habría ocasión de intentarlo. Se prueba aquí una vez
    # por ejecución para cada estación a la que todavía le falte, sin depender de si hay días pendientes.
    for nombre, cod in ew.ESTACIONES.items():
        if ew.intentar_direccion(cli, alm, sensores, cod, dia_fin - timedelta(days=1), hora):
            if "direccion" not in sensores_inicio.get(cod, {}):
                print(f"{nombre}: sensor de dirección del viento encontrado ({sensores[cod]['direccion']['sensor']}).")
    nuevas = descargar(cli, sensores, datos, dia_fin, primera, hora, a.max_dias, alm, limite)
    nuevas += descargar_mutriku(datos, dia_fin, hora)
    nuevas += descargar_zarautz(cli, alm, sensores, datos, dia_fin, hora, a.max_dias)
    nuevas += descargar_altzola(cli, alm, sensores, datos, dia_fin, hora, a.max_dias)
    if sensores != sensores_inicio:
        SENSORES.write_text(json.dumps(sensores, ensure_ascii=False, indent=2), encoding="utf-8")
    # cierre del día natural (00:00-24:00) de los días ya terminados que falten; normalmente lo hace la
    # primera ejecución de la mañana. Si falla, no impide nada más.
    try:
        actualizar_laburpena(alm, sensores, ahora, limite)
    except Exception as e:
        print("No se ha podido calcular el cierre del día:", type(e).__name__, e)
    # lluvia medida en la red de pluviómetros de Gipuzkoa (mapa de la web); si falla, no impide nada más
    try:
        actualizar_red_lluvia(alm, ahora, limite)
    except Exception as e:
        print("No se ha podido actualizar la red de pluviómetros:", type(e).__name__, e)
    # viento medido en la red de anemómetros (mapa "Haize neurtua" de la web); si falla, no impide nada más
    try:
        actualizar_red_viento(alm, ahora, limite)
    except Exception as e:
        print("No se ha podido actualizar la red de anemómetros:", type(e).__name__, e)
    previsor = None if a.sin_prevision else crear_previsor(alm, sensores, hora)
    escribir(datos, (a.ffmc, a.dmc, a.dc), hora, ahora, a.dias_json, previsor)
    # avisos automáticos de lluvia, viento e incendios (no oficiales): después de escribir fwi.json, que usan los de incendios;
    # si fallan, no impiden nada más
    if av is not None:
        try:
            av.actualizar(ahora)
        except Exception as e:
            print("No se han podido calcular los avisos:", type(e).__name__, e)
    print(f"\nListo: {nuevas} filas nuevas, {cli.llamadas} llamadas a la API. "
          f"Escrito {SALIDA} y {HISTORIAL}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
