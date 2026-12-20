import json, os, shutil, sys, tempfile
from datetime import datetime, timedelta
AQUI = os.path.dirname(os.path.abspath(__file__))
RAIZ = AQUI if os.path.exists(os.path.join(AQUI, "avisos.py")) else os.path.dirname(AQUI)     # el test puede estar en la raíz o en tests/
sys.path.insert(0, RAIZ)
import avisos as av
av.descargar_previsiones = lambda puntos, **k: {}          # sin red en las pruebas

# Se trabaja en una carpeta temporal: el test escribe datos/ y docs/data/ y NO debe tocar los del repositorio.
_tmp = tempfile.mkdtemp()
os.makedirs(_tmp + "/datos"); os.makedirs(_tmp + "/docs/data")
_ruta_umbrales = next(p for p in (os.path.join(RAIZ, "docs", "data", "umbrales_avisos.json"), os.path.join(RAIZ, "umbrales_avisos.json")) if os.path.exists(p))
shutil.copy(_ruta_umbrales, _tmp + "/docs/data/umbrales_avisos.json")
os.chdir(_tmp)

ahora = datetime(2026, 12, 6, 10, 0, tzinfo=av.ZONA)       # domingo 10:00 local; última lectura publicada: 09:40-09:50
hoy, ayer = ahora.date(), ahora.date() - timedelta(days=1)

# ---------- lluvia sintética: 288 lecturas de 10 min (ayer y hoy hasta las 09:50)
def lecturas(base, rafaga=None, extra=None):
    ini = datetime.combine(ayer, datetime.min.time())
    v = [base] * 288
    for i, x in (rafaga or {}).items(): v[i] = x
    return v
n_ult = 144                                             # últimas 24 h: lecturas 288-... hasta las 09:50 de hoy
fin = int((datetime(2026, 12, 6, 9, 50) - datetime.combine(ayer, datetime.min.time())).total_seconds() // 600)   # índice del último tramo publicado
rafaga = {i: 5.5 for i in range(fin - 12, fin - 6)}     # 6 lecturas seguidas de 5,5 mm = 33 mm en 1 h
ESTACIONES = [  # cod, nombre, lat, lon, serie
    ("A", "Mojada-fuerte", 43.10, -2.00, lecturas(0.4, rafaga)),
    ("B", "Mojada-media", 43.11, -2.01, lecturas(0.45)),
    ("F", "Mojada-vecina", 43.12, -2.02, lecturas(0.5)),
    ("C1", "Seca1", 43.30, -2.30, lecturas(0.0)), ("C2", "Seca2", 43.31, -2.31, lecturas(0.0)), ("C3", "Seca3", 43.32, -2.29, lecturas(0.0)),
    ("D", "Espuria", 43.31, -2.30, lecturas(0.5)),
    ("E", "Averiada", 43.00, -2.40, lecturas(0.0, {fin - 3: 55.0})),
]
dias = {ayer.isoformat(): {}, hoy.isoformat(): {}}
for cod, _, _, _, ser in ESTACIONES:
    for k, dia in enumerate((ayer, hoy)):
        dias[dia.isoformat()][cod] = {str(h): [ser[k * 144 + h * 6 + j] if k * 144 + h * 6 + j <= fin else None for j in range(6)] for h in range(24)}
json.dump({"dias": dias}, open("datos/lluvia_red.json", "w"))
json.dump({"estaciones": [{"cod": c, "nombre": n, "lat": la, "lon": lo} for c, n, la, lo, _ in ESTACIONES]}, open("docs/data/lluvia_red.json", "w"))

# ---------- viento sintético (horas UTC; local = UTC+1)
def hora(cod_r):   # {cod: {"v","d","r"}} con 6 rachas
    return {c: {"v": [10] * 6, "d": [200] * 6, "r": r} for c, r in cod_r.items()}
guardado = {
    "2026-12-05T10": hora({"B096": [142.0, 90, 90, 90, 90, 90]}),                         # ayer 11:00 local: 142 -> rojo (expuesta)
    "2026-12-06T07": hora({"B096": [60, 105.0, 60, 60, 60, 60], "W2": [125.0] + [50] * 5, "W3": [95.0] + [40] * 5,
                          "W4": [79.9] + [30] * 5, "W5": [210.0] + [50] * 5}),
    "2026-12-06T08": hora({"W2": [70] * 6}),
}
av.registrar_rachas(guardado, ahora)
json.dump({"estaciones": [{"cod": c, "nombre": n, "lat": 43.2, "lon": -2.0} for c, n in
                          [("B096", "Puerto de Pasaia"), ("W2", "Ventosa-rojo"), ("W3", "Ventosa-amarillo"), ("W4", "Casi"), ("W5", "Glitch")]]},
          open("docs/data/viento_red.json", "w"))

out = av.actualizar(ahora)
ll = {f["cod"]: f for f in out["lluvia"]}; vi = {f["cod"]: f for f in out["viento"]}
print({c: (f["acum_24h"], f["max_1h"], f["nivel_24h"], f["nivel_1h"], f["dudoso"]) for c, f in ll.items()})
print({c: (f["racha_hoy"], f["hora_hoy"], f["racha_ayer"], f["zona"], f["nivel_hoy"], f["nivel_ayer"], f["dudoso"]) for c, f in vi.items()})
print(out["resumen"])
# ---------- comprobaciones
assert (ll["A"]["nivel_24h"], ll["A"]["nivel_1h"], ll["A"]["nivel"]) == (2, 2, 2)
assert (ll["B"]["nivel_24h"], ll["B"]["nivel_1h"]) == (1, 0) and ll["F"]["nivel"] == 1
assert ll["C1"]["nivel"] == 0 and ll["D"]["dudoso"] and ll["D"]["nivel"] == 0 and ll["E"]["dudoso"] and ll["E"]["nivel"] == 0
assert (vi["B096"]["racha_hoy"], vi["B096"]["nivel_hoy"], vi["B096"]["nivel_ayer"], vi["B096"]["zona"]) == (105.0, 1, 3, "expuesta")
assert av.zona_viento("C028", av.cargar(av.UMBRALES, None))[0] == "expuesta" and av.zona_viento("C023", av.cargar(av.UMBRALES, None))[0] == "no_expuesta"   # Zegama 520 m / Arrasate 318 m
assert (vi["B096"]["dir_hoy"], vi["B096"]["sector_hoy"]) == (200, "H")                  # dirección del tramo de la racha máxima
assert [av.sector(x) for x in (0, 22, 23, 90, 135, 180, 225, 270, 315, 337, 359)] == ["I", "I", "IE", "E", "HE", "H", "HM", "M", "IM", "IM", "I"]
assert vi["B096"]["hora_hoy"] == "08:10"       # 07 UTC + 10 min = 08:10 local
assert vi["W2"]["nivel_hoy"] == 3 and vi["W3"]["nivel_hoy"] == 1 and vi["W4"]["nivel_hoy"] == 0 and vi["W5"]["dudoso"] and vi["W5"]["nivel_hoy"] == 0
# límites del PE-005: [60-80) amarillo, [80-120) naranja, >=120 rojo
assert [av.nivel(x, [60, 80, 120]) for x in (59.9, 60, 79.9, 80, 119.9, 120)] == [0, 1, 1, 2, 2, 3]
assert av.nivel(None, [1, 2, 3]) == 0

# ---------- incendios (Basugix por zona): umbrales 50-60-65, histéresis de 5 puntos y previsión «probable» desde 2 días
import math
def ifg(b): return 2 ** ((b - 20) / 10)
def est(nombre, hoy_b, prev_b, calentando=False):
    return {"nombre": nombre, "codigo": "X", "resumen": False,
            "dias": [{"fecha": "2026-12-06", "ifg": ifg(hoy_b), "calentando": calentando}],
            "prevision": [{"fecha": f"2026-12-0{7 + i}", "ifg": ifg(b)} for i, b in enumerate(prev_b)]}
fwi = {"estaciones": [{"nombre": "Gipuzkoa", "resumen": True, "dias": [{"fecha": "2026-12-06", "ifg": 1}], "prevision": []},
                      est("A", 52, [47, 44, 66]),     # hoy amarillo; mañana 47 se mantiene (>=45); pasado 44 baja; en 3 días rojo (probable)
                      est("B", 46, [46, 61, 49]),     # hoy 46: sigue amarillo solo si ayer lo estaba
                      est("C", 49, [49, 49, 49]),
                      est("D", 70, [], calentando=True)]}
cfg = av.cargar(av.UMBRALES, None)
out_f, st = av.avisos_fuego(fwi, cfg, {"fecha": "2026-12-05", "niveles": {"A": 0, "B": 1}}, {})
zf = {z["nombre"]: z for z in out_f["zonas"]}
assert [zf[x]["nivel"] for x in "ABC"] == [1, 1, 0] and zf["D"]["nivel"] is None            # B se mantiene por histéresis; D en calentamiento: sin aviso
assert [p["nivel"] for p in zf["A"]["prevision"]] == [1, 0, 3]
assert [p["probable"] for p in zf["A"]["prevision"]] == [False, True, True]                  # «probable» desde 2 días de adelanto
assert [p["nivel"] for p in zf["B"]["prevision"]] == [1, 2, 1]                               # 46 mantiene 1; 61 -> naranja; 49 baja a amarillo (>=45 desde naranja no, >=55: no)
assert out_f["resumen"]["nivel"] == 1 and out_f["resumen"]["zonas"] == ["A", "B"] and out_f["resumen"]["prevision"][2]["nivel"] == 3
assert st == {"fecha": "2026-12-06", "previo": {"A": 0, "B": 1}, "niveles": {"A": 1, "B": 1, "C": 0}}
# repetir en el mismo día no cambia el resultado (la histéresis parte de «ayer»)
out_f2, st2 = av.avisos_fuego(fwi, cfg, st, {})
assert [z["nivel"] for z in out_f2["zonas"]] == [z["nivel"] for z in out_f["zonas"]] and st2 == st
print("pruebas de incendios ok")

# ---------- previsión a 3 días de lluvia y viento (series horarias simuladas con el formato de Open-Meteo)
def idx(dia, hora): return (dia + 1) * 24 + hora                      # dia 0 = hoy; la serie empieza ayer a las 00:00 (past_days=1)
def serie(base_r, base_w, picos_r=None, picos_w=None):
    d0 = datetime(2026, 12, 5); T = [(d0 + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in range(5 * 24)]
    P = [base_r] * len(T); R = [base_w] * len(T)
    for (d, h), v in (picos_r or {}).items(): P[idx(d, h)] = v
    for (d, h), v in (picos_w or {}).items(): R[idx(d, h)] = v
    return {"time": T, "precip": P, "racha": R}
S = {}
for cod in ("B096", "W2", "W3", "W4", "W5"): S["v:" + cod] = serie(0, 30)
S["v:B096"] = serie(0, 30, picos_w={(2, 15): 105.0})                              # +2 días: 105 km/h en zona expuesta -> amarillo, probable
S["v:W2"] = serie(0, 30, picos_w={(1, 12): 125.0})                                 # +1 día: 125 km/h en zona no expuesta -> rojo
S["v:W3"] = serie(0, 30, picos_w={(0, 8): 150.0, (0, 18): 90.0})                   # hoy: el pico de las 8:00 ya pasó (son las 10:00); queda 90 a las 18:00 -> amarillo
for cod in ("A", "B", "F", "C1", "C2", "C3", "D", "E"): S["l:" + cod] = serie(0.5, 20)
S["l:A"] = serie(0.5, 20, picos_r={(1, h): 12.0 for h in range(6, 12)})            # 6 h seguidas de 12 mm: 24 h = 81 mm -> naranja
S["l:B"] = serie(0.5, 20, picos_r={(2, 9): 16.0})                                  # 16 mm en una hora -> amarillo por 1 h
av.descargar_previsiones = lambda puntos, **k: {c: S[c] for c in puntos if c in S}
out2 = av.actualizar(ahora)
if os.environ.get("AVISOS_COPIA"):
    shutil.copy("docs/data/avisos.json", os.environ["AVISOS_COPIA"])      # para probar el banner con este JSON
vf = {f["cod"]: {p["adelanto"]: p for p in f["prevision"]} for f in out2["viento"]}
lf = {f["cod"]: {p["adelanto"]: p for p in f["prevision"]} for f in out2["lluvia"]}
assert out2["prevision_ok"] and len(vf["B096"]) == 4
assert (vf["B096"][2]["racha"], vf["B096"][2]["hora"], vf["B096"][2]["nivel"], vf["B096"][2]["probable"]) == (105.0, "15:00", 1, True)
assert (vf["W2"][1]["nivel"], vf["W2"][1]["probable"]) == (3, False)
assert (vf["W3"][0]["racha"], vf["W3"][0]["nivel"]) == (90.0, 1)                    # solo cuentan las horas que faltan de hoy
assert lf["A"][1]["acum_24h"] == 81.0 and lf["A"][1]["nivel_24h"] == 2 and lf["A"][1]["max_1h"] == 12.0 and lf["A"][1]["nivel_1h"] == 0
assert lf["B"][2]["max_1h"] == 16.0 and lf["B"][2]["nivel_1h"] == 1 and lf["B"][2]["nivel_24h"] == 0
rvp = {p["adelanto"]: p for p in out2["resumen"]["viento"]["prevision"]}
assert rvp[1]["nivel"] == 3 and rvp[1]["estaciones"] == ["Ventosa-rojo"] and rvp[2]["nivel"] == 1 and "Puerto de Pasaia" in rvp[2]["estaciones"]
rlp = {p["adelanto"]: p for p in out2["resumen"]["lluvia"]["prevision"]}
assert rlp[1]["nivel"] == 2 and rlp[1]["estaciones"] == ["Mojada-fuerte"] and rlp[1]["probable"] is False
# un fallo de Open-Meteo deja los avisos medidos y marca prevision_ok = False
def falla(puntos, **k): raise OSError("sin red")
av.descargar_previsiones = falla
out3 = av.actualizar(ahora)
assert out3["prevision_ok"] is False and out3["resumen"]["viento"]["nivel"] == 3 and out3["resumen"]["viento"]["prevision"] == []
print("pruebas de previsión ok")
print("todas las pruebas ok")
