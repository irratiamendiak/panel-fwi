#!/usr/bin/env python3
"""
Informe PDF diario del panel de riesgo de incendios de Gipuzkoa (para adjuntarlo al correo y a Telegram).

Contenido (A4, euskera, 2 hojas):
  Hoja 1. Basugix y GBSI: 4 mapas por índice (dato del día + 3 días de previsión), con la media ponderada de
          GIPUZKOA encima de cada mapa; DC e ISI estación por estación con las barras coloreadas por nivel.
  Hoja 2. Eguraldia (temperatura, humedad, viento y lluvia: dato del día + 3 días de previsión) y metodología.
Los mapas se interpolan entre las estaciones y se recortan con el contorno de Gipuzkoa (docs/data/gipuzkoa.geojson).

Uso:  from informe_pdf import generar;  generar(datos_fwi_json, "GBSI_AAAA-MM-DD.pdf")
"""
import json, math
from datetime import date, timedelta
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, KeepTogether, Image as RLImage)
import io
import numpy as np
from PIL import Image as PILImage, ImageDraw, ImageFont, ImageFilter
from reportlab.graphics.shapes import Drawing, Polygon, Rect, String, Circle, Group, Line
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

# ---------------------------------------------------------------- tipografía y estilos
for nom, fich in (("DV", "DejaVuSans.ttf"), ("DVB", "DejaVuSans-Bold.ttf")):
    for carpeta in ("/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/dejavu/", ""):
        try:
            pdfmetrics.registerFont(TTFont(nom, carpeta + fich)); break
        except Exception:
            continue
from reportlab.lib.fonts import addMapping
if not {"DV", "DVB"} <= set(pdfmetrics.getRegisteredFontNames()):
    raise RuntimeError("Falta la tipografía DejaVu (paquete fonts-dejavu-core)")
addMapping("DV", 0, 0, "DV"); addMapping("DV", 1, 0, "DVB")

VERDE = colors.HexColor("#1f5f46"); GRIS = colors.HexColor("#56636b"); TINTA = colors.HexColor("#14231c")
ST = {
    "t": ParagraphStyle("t", fontName="DVB", fontSize=16, leading=20, textColor=TINTA),
    "sub": ParagraphStyle("sub", fontName="DV", fontSize=9, leading=12, textColor=GRIS, spaceAfter=6),
    "h": ParagraphStyle("h", fontName="DVB", fontSize=13, leading=16, textColor=VERDE, spaceBefore=4, spaceAfter=4),
    "p": ParagraphStyle("p", fontName="DV", fontSize=8.5, leading=11.5, spaceAfter=4),
    "n": ParagraphStyle("n", fontName="DV", fontSize=7.5, leading=10, textColor=GRIS),
    "c": ParagraphStyle("c", fontName="DV", fontSize=7.5, leading=9.5, alignment=1),
    "cl": ParagraphStyle("cl", fontName="DV", fontSize=7.5, leading=9.5),
    "ch": ParagraphStyle("ch", fontName="DVB", fontSize=7.5, leading=9.5, alignment=1, textColor=colors.white),
}
P = lambda t, s="p": Paragraph(t, ST[s])

# ---------------------------------------------------------------- niveles de los índices
COL = ["#2f8f5b", "#8fbf3f", "#f0c53b", "#ee8a2e", "#d9382b", "#7a1f4d"]
FG = ["#ffffff", "#14231c", "#14231c", "#14231c", "#ffffff", "#ffffff"]
NIV = ["Oso baxua", "Baxua", "Ertaina", "Handia", "Oso handia", "Muturrekoa"]
NIV_ICO = ["Hutsa", "Baxua", "Ertaina", "Handia", "", "Muturrekoa"]   # nombres de los niveles del GBSI


def bgx(d):
    i = d.get("ifg")
    return None if i is None else max(0.0, 20 + 10 * math.log2(max(i, 1e-6)))


def idx_bgx(v):
    return None if v is None else sum(v >= t for t in (10, 20, 30, 40, 50))


def idx_ico(v):
    if v is None:
        return None
    v = round(v)
    return 0 if v <= 0 else 1 if v <= 4 else 2 if v <= 8 else 3 if v <= 12 else 5


INDICES = {   # nombre: (valor, índice de nivel, formato, leyenda)
    "Basugix": (bgx, idx_bgx, lambda v: f"{v:.1f}".replace(".", ","),
                [(0, "< 10"), (1, "10–20"), (2, "20–30"), (3, "30–40"), (4, "40–50"), (5, "≥ 50")]),
    "GBSI": (lambda d: d.get("icona"), idx_ico, lambda v: str(int(round(v))),
             [(0, "0"), (1, "1–4"), (2, "5–8"), (3, "9–12"), (5, "≥ 13")]),
}

# ---------------------------------------------------------------- escalas meteorológicas (las de la web)
RAMPAS = {
    "T": [[0, (59, 111, 182)], [10, (127, 183, 217)], [17, (242, 230, 160)], [24, (240, 160, 75)], [32, (217, 56, 43)]],
    "H": [[20, (217, 96, 43)], [45, (242, 196, 107)], [70, (207, 227, 239)], [100, (59, 120, 182)]],
    "W": [[0, (244, 246, 248)], [10, (215, 234, 223)], [20, (159, 208, 176)], [35, (240, 192, 64)], [55, (217, 56, 43)]],
    "R": [[0, (244, 246, 248)], [0.5, (207, 227, 245)], [3, (134, 184, 232)], [8, (63, 134, 214)], [15, (31, 79, 158)], [25, (122, 63, 176)]],
}
TRAMOS = {"T": [0, 4, 8, 12, 16, 20, 24, 28, 32], "H": [20, 30, 40, 50, 60, 70, 80, 90, 100],
          "W": [0, 5, 10, 15, 20, 25, 30, 35, 45, 55], "R": [0, 0.2, 0.5, 1, 2, 3, 5, 8, 12, 15, 20, 25]}
METEO = {"T": ("Tenperatura<br/><font size='5'>(eguzki-eguerdian)</font>", "°C"), "H": ("Hezetasuna<br/><font size='5'>(eguzki-eguerdian)</font>", "%"),
         "W": ("Haizea<br/><font size='5'>(abiadura: ordu horretako neurketa; ez eguneko batezbestekoa edo bolada maximoa)</font>", "km/h"), "R": ("Euria<br/><font size='5'>(aurreko 24 orduak)</font>", "mm")}


def rampa(r, v):
    if v <= r[0][0]:
        return r[0][1]
    for i in range(1, len(r)):
        if v <= r[i][0]:
            (a, ca), (b, cb) = r[i - 1], r[i]; t = (v - a) / (b - a)
            return tuple(x + t * (y - x) for x, y in zip(ca, cb))
    return r[-1][1]


def color_tramo(var, v):
    t = TRAMOS[var]; i = len(t) - 2
    for k in range(1, len(t)):
        if v < t[k]:
            i = k - 1; break
    c = rampa(RAMPAS[var], (t[i] + t[i + 1]) / 2)
    return colors.Color(*(x / 255 for x in c))


def sector8(g):
    return None if g is None else ["N", "NE", "E", "SE", "S", "SO", "O", "NO"][int(((g % 360) + 22.5) // 45) % 8]


DIAS_EU = ["al.", "ar.", "az.", "og.", "or.", "lr.", "ig."]
DIAS_ES = ["lun.", "mar.", "mié.", "jue.", "vie.", "sáb.", "dom."]
MES_EU = ["urt.", "ots.", "mar.", "api.", "mai.", "eka.", "uzt.", "abu.", "ira.", "urr.", "aza.", "abe."]
MES_ES = ["ene.", "feb.", "mar.", "abr.", "may.", "jun.", "jul.", "ago.", "sep.", "oct.", "nov.", "dic."]


def ffecha(f):
    d = date.fromisoformat(f)
    return f"{DIAS_EU[d.weekday()]}, {MES_EU[d.month-1]} {d.day}"


def fnum(v, dec=1):
    return "—" if v is None else (f"{v:.{dec}f}".replace(".", ","))


# ---------------------------------------------------------------- mapas
DESPLAZA = {"Pasaia": (9, -1), "Miramon": (-4, -1), "Zizurkil": (6, 1)}   # (derecha, arriba) en puntos


class Mapa:
    def __init__(self, zonas, contorno=None):
        self.zonas = zonas; self.contorno = contorno
        pts = [p for f in zonas["features"] for r in self._anillos(f["geometry"]) for p in r]
        self.x0 = min(p[0] for p in pts); self.x1 = max(p[0] for p in pts)
        self.y0 = min(p[1] for p in pts); self.y1 = max(p[1] for p in pts)
        self.kx = math.cos(math.radians((self.y0 + self.y1) / 2))

    @staticmethod
    def _anillos(g):
        return [g["coordinates"][0]] if g["type"] == "Polygon" else [p[0] for p in g["coordinates"]]

    def continuo(self, ancho, valores, color_de, etiquetas=None, flechas=None, letra=6.3, dpi=220, nombres=True):
        """Mapa continuo: interpolación por distancia inversa (peso 1/d^4) entre las estaciones con valor,
        coloreada con color_de(v) -> (r, g, b), recortada con el contorno de Gipuzkoa. Devuelve una imagen."""
        W = int(ancho / 72 * dpi); esc = W / ((self.x1 - self.x0) * self.kx); H = int((self.y1 - self.y0) * esc) + 1
        P_ = lambda x, y: ((x - self.x0) * self.kx * esc, (self.y1 - y) * esc)
        est = [(f["properties"]["lon"], f["properties"]["lat"], valores[f["properties"]["estacion"]])
               for f in self.zonas["features"] if f["properties"].get("lat") is not None and valores.get(f["properties"]["estacion"]) is not None]
        img = PILImage.new("RGBA", (W, H), (255, 255, 255, 0))
        # máscara de Gipuzkoa (contorno, o la unión de las zonas si no hay contorno)
        mask = PILImage.new("L", (W, H), 0); dm = ImageDraw.Draw(mask)
        for f in (self.contorno or self.zonas)["features"]:
            for r in self._anillos(f["geometry"]):
                dm.polygon([P_(*p[:2]) for p in r], fill=255)
        if est:
            xs = (np.arange(W) + 0.5) / esc / self.kx + self.x0
            ys = self.y1 - (np.arange(H) + 0.5) / esc
            X, Y = np.meshgrid(xs, ys)
            num = np.zeros((H, W)); den = np.zeros((H, W))
            for lo, la, v in est:
                d2 = ((X - lo) * self.kx) ** 2 + (Y - la) ** 2 + 1e-12
                w = 1.0 / (d2 * d2); num += w * v; den += w
            campo = num / den
            # colores por valor (se agrupan valores redondeados para no llamar mil veces a color_de)
            q = np.round(campo, 2); unicos, inv = np.unique(q, return_inverse=True)
            pal = np.array([color_de(float(u)) for u in unicos], dtype=np.uint8)
            rgb = pal[inv.reshape(q.shape)]
            capa = PILImage.fromarray(np.dstack([rgb, np.full((H, W), 240, np.uint8)]).astype(np.uint8), "RGBA")
            img.paste(capa, (0, 0), mask)
        # contorno
        borde = mask.filter(ImageFilter.FIND_EDGES).point(lambda v: 255 if v > 40 else 0)
        img.paste(PILImage.new("RGBA", (W, H), (20, 35, 28, 255)), (0, 0), borde)
        dr = ImageDraw.Draw(img)
        k = dpi / 72
        def ft(nombre_fich, tam):
            for c in ("", "/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/dejavu/"):
                try:
                    return ImageFont.truetype(c + nombre_fich, int(tam * k))
                except OSError:
                    continue
            return ImageFont.load_default()
        fuente = ft("DejaVuSans-Bold.ttf", letra)
        fuente_n = ft("DejaVuSans.ttf", letra * 0.78)
        for f in self.zonas["features"]:
            pr = f["properties"]
            if pr.get("lat") is None:
                continue
            x, y = P_(pr["lon"], pr["lat"])
            dxl, dyl = DESPLAZA.get(pr["estacion"], (0, 0))     # etiquetas que se pisan con la vecina
            if flechas and pr["estacion"] in flechas and flechas[pr["estacion"]][0] is not None:
                g, roja = flechas[pr["estacion"]]
                a = math.radians(g + 180); ux, uy = math.sin(a), -math.cos(a); s_ = 6.5 * k
                pts = [(0, s_), (s_ * .45, -s_ * .5), (0, -s_ * .15), (-s_ * .45, -s_ * .5)]
                rot = [(x + py * ux + px * uy, y + py * uy - px * ux) for px, py in pts]
                dr.polygon(rot, fill=(217, 56, 43) if roja else (20, 35, 28), outline=(255, 255, 255))
                y += 9 * k
            if etiquetas and pr["estacion"] in etiquetas:
                x += dxl * k; y -= dyl * k
                t = etiquetas[pr["estacion"]]
                bb = dr.textbbox((0, 0), t, font=fuente); tw, th = bb[2] - bb[0], bb[3] - bb[1]
                nm = pr["estacion"] if nombres else ""
                bn = dr.textbbox((0, 0), nm, font=fuente_n) if nm else (0, 0, 0, 0); nw, nh = bn[2] - bn[0], bn[3] - bn[1]
                caja_w = max(tw, nw) + 3 * k; alto_n = (nh + 1.2 * k) if nm else 0
                dr.rounded_rectangle([x - caja_w / 2, y - th - alto_n - 2.4 * k, x + caja_w / 2, y + 1.2 * k], radius=1.8 * k, fill=(255, 255, 255, 225))
                if nm:
                    dr.text((x - nw / 2, y - th - alto_n - 1.6 * k - bn[1]), nm, font=fuente_n, fill=(70, 84, 90))
                dr.text((x - tw / 2, y - th - 1.6 * k - bb[1]), t, font=fuente, fill=(20, 35, 28))
        buf = io.BytesIO(); img.save(buf, "PNG"); buf.seek(0)
        return RLImage(buf, width=ancho, height=ancho * H / W)

    def dibujo(self, ancho, colores, etiquetas=None, flechas=None, titulo=None, letra=6.3):
        """colores: {estación: Color}; etiquetas: {estación: texto}; flechas: {estación: (dirección, rojo?)}."""
        tit_h = 11 if titulo else 0
        esc = ancho / ((self.x1 - self.x0) * self.kx)
        alto = (self.y1 - self.y0) * esc
        d = Drawing(ancho, alto + tit_h)
        P_ = lambda x, y: ((x - self.x0) * self.kx * esc, (y - self.y0) * esc)
        for f in self.zonas["features"]:
            c = colores.get(f["properties"]["estacion"]) or colors.HexColor("#c9d0cc")
            for r in self._anillos(f["geometry"]):
                d.add(Polygon([v for p in r for v in P_(*p[:2])], fillColor=c, strokeColor=colors.white, strokeWidth=0.5))
        if self.contorno:
            for f in self.contorno["features"]:
                for r in self._anillos(f["geometry"]):
                    d.add(Polygon([v for p in r for v in P_(*p[:2])], fillColor=None, strokeColor=TINTA, strokeWidth=0.8))
        for f in self.zonas["features"]:
            pr = f["properties"]
            if pr.get("lat") is None:
                continue
            x, y = P_(pr["lon"], pr["lat"])
            if flechas and pr["estacion"] in flechas and flechas[pr["estacion"]][0] is not None:
                g, roja = flechas[pr["estacion"]]
                a = math.radians(g + 180)                       # hacia dónde va el viento
                ux, uy = math.sin(a), math.cos(a); s = 6.5
                pts = [(0, s), (s * .45, -s * .5), (0, -s * .15), (-s * .45, -s * .5)]
                rot = [(x + px * uy + py * ux, y - px * ux + py * uy) for px, py in pts]
                d.add(Polygon([v for p in rot for v in p], fillColor=colors.HexColor("#d9382b") if roja else TINTA,
                              strokeColor=colors.white, strokeWidth=0.4))
                y -= 9
            if etiquetas and pr["estacion"] in etiquetas:
                t = etiquetas[pr["estacion"]]
                w = pdfmetrics.stringWidth(t, "DVB", letra) + 3
                d.add(Rect(x - w / 2, y - 2, w, letra + 2.5, rx=1.5, ry=1.5, fillColor=colors.Color(1, 1, 1, 0.85), strokeColor=None))
                d.add(String(x, y, t, fontName="DVB", fontSize=letra, fillColor=TINTA, textAnchor="middle"))
        if titulo:
            d.add(String(0, alto + 2, titulo, fontName="DVB", fontSize=8, fillColor=TINTA))
        return d


def rgb_hex(h):
    h = h.lstrip("#"); return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def color_indice(nombre):
    idxf = INDICES[nombre][1]
    return lambda v: rgb_hex(COL[idxf(v)])


def color_meteo(var):
    return lambda v: tuple(int(round(c * 255)) for c in color_tramo(var, v).rgb())


def leyenda_niveles(nombre):
    items = INDICES[nombre][3]
    celdas = [[Paragraph(f'<font color="{FG[i]}"><b>{r}</b></font><br/><font size="6" color="{FG[i]}">'
                         f'{(NIV_ICO if nombre == "GBSI" else NIV)[i]}</font>', ST["c"]) for i, r in items]]
    t = Table(celdas, colWidths=[174 * mm / len(items)] * len(items))
    t.setStyle(TableStyle([*[("BACKGROUND", (k, 0), (k, 0), colors.HexColor(COL[i])) for k, (i, _) in enumerate(items)],
                           ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
    return t


def leyenda_tramos(var, ancho=84 * mm):
    t = TRAMOS[var]; n = len(t) - 1
    d = Drawing(ancho, 20)
    w = (ancho - 22) / n
    for i in range(n):
        d.add(Rect(i * w, 9, w, 7, fillColor=color_tramo(var, (t[i] + t[i + 1]) / 2), strokeColor=colors.white, strokeWidth=0.4))
    paso = 1 if ancho >= 70 * mm else (2 if ancho >= 40 * mm else 3)   # leyendas pequeñas: menos valores
    for i, v in enumerate(t):
        if paso > 1 and i != n and (i % paso or i > n - paso):  # sin pisar el último valor
            continue
        d.add(String(i * w, 1, fnum(v, 0 if float(v).is_integer() else 1), fontName="DV", fontSize=5.5, fillColor=TINTA,
                     textAnchor="start" if i == 0 else ("end" if i == n else "middle")))
    d.add(String(ancho, 9, METEO[var][1], fontName="DV", fontSize=6, fillColor=GRIS, textAnchor="end"))
    return d


# ---------------------------------------------------------------- datos
def dias_informe(d):
    """[(fecha, {estación: datos})]: último dato medido y los 3 días siguientes de previsión."""
    ests = d["estaciones"]
    ult = max((e["dias"][-1]["fecha"] for e in ests if e.get("dias")), default=None)
    salida = [(ult, {nombre(e): next((x for x in reversed(e["dias"]) if x["fecha"] == ult), None) for e in ests})]
    fechas = sorted({p["fecha"] for e in ests for p in e.get("prevision", []) if p["fecha"] > ult})[:3]
    for f in fechas:
        salida.append((f, {nombre(e): next((p for p in e.get("prevision", []) if p["fecha"] == f), None) for e in ests}))
    return salida


def nombre(e):
    return "GIPUZKOA" if e.get("resumen") else e["nombre"]


# ---------------------------------------------------------------- informe (2 páginas)
def leyenda_niveles_compacta(nombre, ancho):
    items = INDICES[nombre][3]
    d = Drawing(ancho, 11)
    w = ancho / len(items)
    for k, (i, r) in enumerate(items):
        d.add(Rect(k * w, 0, w - 1, 10, fillColor=colors.HexColor(COL[i]), strokeColor=None))
        d.add(String(k * w + w / 2 - 0.5, 3, r + "  " + (NIV_ICO if nombre == "GBSI" else NIV)[i],
                     fontName="DV", fontSize=5.3, fillColor=colors.HexColor(FG[i]), textAnchor="middle"))
    return d


# ---------------------------------------------------------------- diseño técnico (cabecera, secciones, gráficos por nivel)
NAVY = colors.HexColor("#0f2a3d"); ACC = colors.HexColor("#1f6f54")
SOFT = colors.HexColor("#f3f6f8"); LINEA = colors.HexColor("#d5dde3")
ST["sec"] = ParagraphStyle("sec", fontName="DVB", fontSize=10, leading=12, textColor=NAVY)
ST["cd"] = ParagraphStyle("cd", fontName="DVB", fontSize=7.4, leading=9, alignment=1, textColor=NAVY)
ST["cs"] = ParagraphStyle("cs", fontName="DV", fontSize=6, leading=7.5, alignment=1, textColor=GRIS)
ST["gz"] = ParagraphStyle("gz", fontName="DVB", fontSize=6.6, leading=8, textColor=NAVY)

# Niveles de DC e ISI: clasificación canadiense (CFFDRS). Orientativos, no calibrados para Gipuzkoa.
NIV5 = {"dc": [(0, 0), (145, 2), (255, 3), (335, 4), (430, 5)],      # (umbral, índice en COL)
        "isi": [(0, 0), (2, 2), (5, 3), (9, 4), (18, 5)]}
NOM5 = {0: "Baxua", 2: "Ertaina", 3: "Handia", 4: "Oso handia", 5: "Muturrekoa"}


def tinte(h, a=0.14):
    r, g, b = rgb_hex(h)
    return colors.Color(*(1 - a + a * v / 255 for v in (r, g, b)))


def nivel5(v, niv):
    idx = niv[0][1]
    for u, i in niv:
        if v >= u:
            idx = i
    return idx


def seccion(texto):
    t = Table([["", P(texto, "sec")]], colWidths=[1.3 * mm, 184 * mm])
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (0, 0), ACC), ("LINEBELOW", (0, 0), (-1, 0), 0.4, LINEA),
                           ("LEFTPADDING", (0, 0), (-1, -1), 0), ("LEFTPADDING", (1, 0), (1, 0), 5),
                           ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
    return t


def grafico_niveles(dias, var, titulo, ancho, vmax, dec, ticks):
    """Barras horizontales: una estación por bloque y 4 barras (dato del día + 3 días de previsión).
    El color de cada barra es su nivel; el fondo marca las bandas de nivel."""
    niv = NIV5[var]
    nombres = sorted({n for _, datos in dias for n, x in datos.items() if n != "GIPUZKOA" and x and x.get(var) is not None})
    bloque, bh, paso = 18.4, 3.4, 4.2
    alto_g = bloque * len(nombres); alto = alto_g + 30
    px0, px1 = 47, ancho - 20; sc = (px1 - px0) / vmax; top = alto - 20
    d = Drawing(ancho, alto)
    d.add(String(0, alto - 8, titulo, fontName="DVB", fontSize=7.2, fillColor=ACC))
    for k, (u, ci) in enumerate(niv):
        hi = niv[k + 1][0] if k + 1 < len(niv) else vmax
        if u >= vmax:
            continue
        hi = min(hi, vmax)
        d.add(Rect(px0 + u * sc, top - alto_g, (hi - u) * sc, alto_g, fillColor=tinte(COL[ci]), strokeColor=None))
        d.add(Rect(px0 + u * sc, top + 1.5, (hi - u) * sc - 1, 9, fillColor=colors.HexColor(COL[ci]), strokeColor=None))
        d.add(String(px0 + (u + hi) / 2 * sc, top + 4.2, NOM5[ci], fontName="DVB", fontSize=4.8,
                     fillColor=colors.HexColor(FG[ci]), textAnchor="middle"))
    for t in ticks:
        d.add(Line(px0 + t * sc, top, px0 + t * sc, top - alto_g, strokeColor=LINEA, strokeWidth=0.3))
        d.add(String(px0 + t * sc, top - alto_g - 7, fnum(t, 0), fontName="DV", fontSize=5.4, fillColor=GRIS, textAnchor="middle"))
    d.add(Line(px0, top, px0, top - alto_g, strokeColor=NAVY, strokeWidth=0.6))
    for r, n in enumerate(nombres):
        yt = top - r * bloque
        if r % 2:
            d.add(Rect(0, yt - bloque, px0, bloque, fillColor=SOFT, strokeColor=None))
        d.add(String(2, yt - bloque / 2 - 2, n, fontName="DVB", fontSize=5.8, fillColor=NAVY))
        for k, (f, datos) in enumerate(dias):
            v = (datos.get(n) or {}).get(var)
            if v is None:
                continue
            yb = yt - 1.3 - k * paso - bh
            w = max(min(v, vmax) * sc, 0.8)
            d.add(Rect(px0, yb, w, bh, fillColor=colors.HexColor(COL[nivel5(v, niv)]),
                       strokeColor=NAVY if k == 0 else None, strokeWidth=0.35))
            d.add(String(px0 - 2, yb + 0.5, ("0", "+1", "+2", "+3")[k], fontName="DV", fontSize=3.6, fillColor=GRIS, textAnchor="end"))
            d.add(String(px0 + w + 2, yb + 0.5, fnum(v, dec), fontName="DV", fontSize=3.9, fillColor=NAVY))
    return d


def tarjeta(k, f, datos, nombre_ind, mapa, ancho_m):
    """Una celda: día, media ponderada de GIPUZKOA (con el color de su nivel) y el mapa."""
    val, idxf, fmtf, _ = INDICES[nombre_ind]
    vals, etq = {}, {}
    for n, x in datos.items():
        v = val(x) if x else None
        if v is not None and n != "GIPUZKOA":
            vals[n] = v; etq[n] = fmtf(v)
    g = datos.get("GIPUZKOA"); vg = val(g) if g else None
    if vg is None:
        chip = Table([[P("Gipuzkoa", "gz"), P("—", "c")]], colWidths=[17 * mm, 15 * mm])
    else:
        i = idxf(vg)
        chip = Table([[P("Gipuzkoa", "gz"), Paragraph(f'<font color="{FG[i]}"><b>{fmtf(vg)}</b></font>', ParagraphStyle(
            "v", fontName="DVB", fontSize=8.6, leading=10, alignment=1))]], colWidths=[17 * mm, 15 * mm])
        chip.setStyle(TableStyle([("BACKGROUND", (1, 0), (1, 0), colors.HexColor(COL[i]))]))
    chip.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 1.5),
                              ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5), ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2)]))
    return [P(ffecha(f), "cd"), P("Gaurko datua" if k == 0 else "Iragarpena", "cs"), Spacer(1, 2), chip, Spacer(1, 3),
            mapa.continuo(ancho_m, vals, color_indice(nombre_ind), etq, letra=4.8)]


def bloque_indice(dias, nombre_ind, mapa):
    ancho_m = 40 * mm
    t = Table([[tarjeta(k, f, datos, nombre_ind, mapa, ancho_m) for k, (f, datos) in enumerate(dias)]], colWidths=[46.5 * mm] * 4)
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#eef1f3")), ("BOX", (0, 0), (-1, -1), 0.4, LINEA),
                           ("INNERGRID", (0, 0), (-1, -1), 0.4, LINEA), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                           ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
    return t


METODO_BASUGIX = ("<b>Basugix.</b> Gipuzkoarako egokitutako indizea. Egun ertainarekiko sute-probabilitatea adierazten du, EGIF 2010-2025 "
                  "sute-erregistroarekin kalibratua (FWI, abendutik apirilera bitarteko garaia eta hego haizea). 20 = egun ertaina; "
                  "10 puntu gehiago = probabilitatea bikoitza. Egun ertainarekiko, mailaz maila: ×0,2 · ×0,7 · ×1,7 · ×3,1 · ×5,3 · ×8,8.")
METODO_GBSI = ("<b>GBSI.</b> ICONAren indize sintetiko aldatua (1968). Lehortea, euria, hezetasuna eta haizea taulen bidez konbinatzen ditu "
               "(oinarria 0-16), eta lehorte luzearen eta hego haize lehorraren zuzenketak gehitzen zaizkio. Urtaroko taulak "
               "Gipuzkoara egokituta daude (larriena udazken-neguan). 13 edo gehiago = muturrekoa.")
METODO_DC_ISI = ("<b>DC (lehorte-kodea).</b> Lur-geruza sakonen lehortea (10-20 cm inguru): aste eta hilabeteetako euririk ezak metatzen du, "
                 "eta geldo aldatzen da. <b>ISI (hasierako hedapen-indizea).</b> Suaren hasierako hedapen-abiadura: erregai finaren "
                 "hezetasunaren eta haizearen araberakoa; egunetik egunera asko aldatzen da (haizearen 13 km/h-ko igoerak ia bikoizten du). "
                 "Barren mailak Kanadako CFFDRS sailkapenekoak dira (DC: 145 · 255 · 335 · 430; ISI: 2 · 5 · 9 · 18) eta ez daude "
                 "Gipuzkoarako kalibratuta.")
METODO_GIPUZKOA = ("<b>Gipuzkoa.</b> Mapen gaineko balioa estazioen indizeen batez besteko haztatua da, eragin-eremuen azalerarekin "
                   "(webeko GIPUZKOA txartelaren berbera).")
METODO_EGURALDIA = [
    "<b>Neurketak.</b> Euskalmeten estazioak, eguzki-eguerdian (13:00 neguan, 14:00 udan): tenperatura, hezetasuna eta haizea ordu "
    "horretakoak dira (ez eguneko batezbestekoa edo bolada maximoa); euria, aurreko 24 orduetan metatutakoa. Mutriku: Open-Meteo eredua; "
    "Altzola: haizea eredutik; Zarautz: euria Inurritzatik.",
    "<b>Iragarpena.</b> Open-Meteo eredua (CC BY 4.0), egun bakoitzeko eguzki-eguerdirako, estazio bakoitzaren portaerarekin zuzendua. "
    "Gaurko estimazioan, dagoeneko neurtutako euria benetakoa da.",
    "<b>Mapak.</b> Estazioen arteko interpolazioa (distantziaren alderantzizkoa), Gipuzkoako mugarekin moztua. Haizea: geziek haizeak "
    "nora jotzen duen adierazten dute (gorriz, hegoaldekoa). Joera orokorrak erakusten dituzte, ez haran bakoitzeko xehetasuna. "
    "<b>Euririk gabeko egunak eta hego haizea.</b> Jarraian, datuaren egunera arte (barne): euririk gabe = 24 orduko euria 1 mm baino gutxiago; "
    "H = SE, S edo SO haizea, 3 km/h gutxienez. \"≥\" ikurra: datu-hutsunea. <b>Efemeridea.</b> EGIF erregistroko suteak urteko egun berean.",
]


# ---------------------------------------------------------------- rachas, iruzkina eta efemeridea
from reportlab.platypus import Flowable
EURI_MIN = 1.0   # mm: día "de lluvia" (igual que la web)
DIAS_SEM = ["astelehena", "asteartea", "asteazkena", "osteguna", "ostirala", "larunbata", "igandea"]
DIAS_SEM_LOK = ["astelehenean", "asteartean", "asteazkenean", "ostegunean", "ostiralean", "larunbatean", "igandean"]
MES_GEN = ["urtarrilaren", "otsailaren", "martxoaren", "apirilaren", "maiatzaren", "ekainaren", "uztailaren",
           "abuztuaren", "irailaren", "urriaren", "azaroaren", "abenduaren"]
MAILA_TXT = ["oso baxua", "baxua", "ertaina", "handia", "oso handia", "muturrekoa"]


def es_sur(x):
    """Hego haizea: SE, S edo SO eta 3 km/h gutxienez (misma regla que la web)."""
    return bool(x) and x.get("dir") is not None and x.get("W") is not None and x["W"] >= 3 and sector8(x["dir"]) in ("SE", "S", "SO")


def rachas(d, hoy):
    """{estación: (días sin lluvia, hueco?, días con viento sur, hueco?)} hasta el día `hoy` (incluido),
    con el historial de fwi.json. Mismas reglas que diasSinLluvia() y diasVientoSur() de la web."""
    res = {}
    f0 = date.fromisoformat(hoy)
    for e in d["estaciones"]:
        if e.get("resumen"):
            continue
        por_fecha = {x["fecha"]: x for x in e.get("dias", [])}
        u = por_fecha.get(hoy)
        # días sin lluvia
        sl = None
        if u and u.get("R") is not None:
            if u["R"] >= EURI_MIN:
                sl = (0, False)
            else:
                n, hueco = 1, True
                for k in range(1, 400):
                    x = por_fecha.get((f0 - timedelta(days=k)).isoformat())
                    if x is None or x.get("R") is None:
                        hueco = True; break
                    if x["R"] >= EURI_MIN:
                        hueco = False; break
                    n += 1
                sl = (n, hueco)
        # días seguidos con viento sur
        su = None
        if u and u.get("dir") is not None and u.get("W") is not None:
            if not es_sur(u):
                su = (0, False)
            else:
                n, hueco = 1, True
                for k in range(1, 400):
                    x = por_fecha.get((f0 - timedelta(days=k)).isoformat())
                    if x is None or x.get("dir") is None or x.get("W") is None:
                        hueco = True; break
                    if not es_sur(x):
                        hueco = False; break
                    n += 1
                su = (n, hueco)
        res[nombre(e)] = (sl[0] if sl else None, sl[1] if sl else False, su[0] if su else None, su[1] if su else False)
    return res


def _ft(fich, tam):
    for c in ("", "/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/dejavu/"):
        try:
            return ImageFont.truetype(c + fich, max(1, int(tam)))
        except OSError:
            continue
    return ImageFont.load_default()


def _col_racha(v):
    return (228, 233, 236) if not v else (247, 227, 163) if v <= 2 else (242, 184, 92) if v <= 5 else (226, 96, 58)


def mapa_rachas(self, ancho, datos, dpi=220):
    """Silueta de Gipuzkoa con, en cada estación, dos contadores: días seguidos sin lluvia (sol) y con viento sur (H)."""
    W = int(ancho / 72 * dpi); esc = W / ((self.x1 - self.x0) * self.kx); H = int((self.y1 - self.y0) * esc) + 1
    P_ = lambda x, y: ((x - self.x0) * self.kx * esc, (self.y1 - y) * esc)
    img = PILImage.new("RGBA", (W, H), (255, 255, 255, 0))
    mask = PILImage.new("L", (W, H), 0); dm = ImageDraw.Draw(mask)
    for f in (self.contorno or self.zonas)["features"]:
        for r in self._anillos(f["geometry"]):
            dm.polygon([P_(*p[:2]) for p in r], fill=255)
    img.paste(PILImage.new("RGBA", (W, H), (236, 241, 244, 255)), (0, 0), mask)
    borde = mask.filter(ImageFilter.FIND_EDGES).point(lambda v: 255 if v > 40 else 0)
    img.paste(PILImage.new("RGBA", (W, H), (107, 122, 133, 255)), (0, 0), borde)
    dr = ImageDraw.Draw(img); k = dpi / 72
    fb = _ft("DejaVuSans-Bold.ttf", 5.6 * k); fn = _ft("DejaVuSans.ttf", 4.6 * k)
    for f in self.zonas["features"]:
        pr = f["properties"]
        if pr.get("lat") is None or pr["estacion"] not in datos:
            continue
        sl, hs, su, hu = datos[pr["estacion"]]
        x, y = P_(pr["lon"], pr["lat"]); dxl, dyl = DESPLAZA.get(pr["estacion"], (0, 0)); x += dxl * k; y -= dyl * k
        chips = [("sol", sl, hs), ("H", su, hu)]
        txts = [(("≥" if h else "") + (str(v) if v is not None else "–")) for _, v, h in chips]
        ws = [max(9.5 * k, dr.textbbox((0, 0), t, font=fb)[2] + 7.5 * k) for t in txts]
        bw = sum(ws) + 3 * k; bh = 9.5 * k; x0 = x - bw / 2; y0 = y - bh / 2
        nm = pr["estacion"]; bn = dr.textbbox((0, 0), nm, font=fn)
        dr.text((x - (bn[2] - bn[0]) / 2, y0 - (bn[3] - bn[1]) - 1.8 * k - bn[1]), nm, font=fn, fill=(60, 70, 78))
        dr.rounded_rectangle([x0, y0, x0 + bw, y0 + bh], radius=2.2 * k, fill=(255, 255, 255, 235), outline=(150, 160, 168), width=1)
        cx = x0 + 1.5 * k
        for (tipo, v, h), t, w in zip(chips, txts, ws):
            dr.rounded_rectangle([cx, y0 + 1.2 * k, cx + w, y0 + bh - 1.2 * k], radius=1.6 * k, fill=_col_racha(v))
            if tipo == "sol":
                sx, sy = cx + 3.0 * k, y0 + bh / 2
                dr.ellipse([sx - 1.3 * k, sy - 1.3 * k, sx + 1.3 * k, sy + 1.3 * k], fill=(70, 60, 20))
                for q in range(8):
                    a = q * math.pi / 4
                    dr.line([sx + 1.9 * k * math.cos(a), sy + 1.9 * k * math.sin(a), sx + 2.8 * k * math.cos(a), sy + 2.8 * k * math.sin(a)], fill=(70, 60, 20), width=max(1, int(0.55 * k)))
            else:
                bb = dr.textbbox((0, 0), "H", font=fb)
                dr.text((cx + 1.2 * k - bb[0], y0 + bh / 2 - (bb[3] - bb[1]) / 2 - bb[1]), "H", font=fb, fill=(70, 40, 30))
            bt = dr.textbbox((0, 0), t, font=fb)
            dr.text((cx + w - 1.3 * k - (bt[2] - bt[0]) - bt[0], y0 + bh / 2 - (bt[3] - bt[1]) / 2 - bt[1]), t, font=fb, fill=(25, 35, 45))
            cx += w
    buf = io.BytesIO(); img.save(buf, "PNG"); buf.seek(0)
    return RLImage(buf, width=ancho, height=ancho * H / W)


Mapa.rachas = mapa_rachas


def lista_eu(xs):
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " eta " + xs[-1]


def comentario(dias, rch):
    """Texto (HTML de ReportLab) del 'Eguneko iruzkina', generado por reglas a partir de los datos del día."""
    f0, d0 = dias[0]
    vb = lambda x: bgx(x) if x else None
    g0 = d0.get("GIPUZKOA")
    b0, i0 = vb(g0), (g0 or {}).get("icona")
    est0 = {n: x for n, x in d0.items() if n != "GIPUZKOA" and x}
    frases = []
    # 1) hoy
    if b0 is not None:
        lv = idx_bgx(b0)
        frases.append(f"<b>Gaur arriskua {MAILA_TXT[lv]} da</b> (Basugix {fnum(b0)} · GBSI {i0 if i0 is not None else '—'})")
    # lluvia / sequía
    rs = [x["R"] for x in est0.values() if x.get("R") is not None]
    if rs:
        con = sum(r >= EURI_MIN for r in rs)
        sl = sorted(v[0] for n, v in rch.items() if v[0] is not None)
        if con >= max(1, len(rs) // 2 + 1):
            frases[-1:] = [frases[-1] + f": azken 24 orduetan euria egin du {con} estaziotan ({fnum(min(rs))}–{fnum(max(rs))} mm)"]
        elif sl:
            frases[-1:] = [frases[-1] + f": estazioek {sl[0]}–{sl[-1]} egun daramatzate euririk gabe (erdiko balioa {sl[len(sl) // 2]})"]
    frases[-1] += "." if frases else ""
    # 2) previsión: día de mayor Basugix en Gipuzkoa
    fut = [(f, d) for f, d in dias[1:] if d.get("GIPUZKOA")]
    if fut and b0 is not None:
        pico_f, pico_d = max(fut, key=lambda t: vb(t[1]["GIPUZKOA"]) or 0)
        bp, ip = vb(pico_d["GIPUZKOA"]), pico_d["GIPUZKOA"].get("icona")
        wd = DIAS_SEM_LOK[date.fromisoformat(pico_f).weekday()]
        llueve = [f for f, d in fut if any((x or {}).get("R") is not None and x["R"] >= EURI_MIN for n, x in d.items() if n != "GIPUZKOA")]
        pre = "Euririk iragartzen ez denez, " if not llueve else ""
        top = sorted(((vb(x), x.get("icona"), n) for n, x in pico_d.items() if n != "GIPUZKOA" and x and vb(x) is not None), reverse=True)[:3]
        zon = lista_eu([f"{n} (Basugix {fnum(b)} · GBSI {i if i is not None else '—'})" for b, i, n in top])
        if bp >= b0 + 3 or idx_bgx(bp) > idx_bgx(b0):
            frases.append(f"{pre}arriskua igoko da: <b>{wd}</b> Basugix {fnum(bp)} ({MAILA_TXT[idx_bgx(bp)]}) eta GBSI {ip if ip is not None else '—'} Gipuzkoan; arriskutsuenak: {zon}.")
        elif bp <= b0 - 3:
            frases.append(f"Arriskua jaitsiko da (Basugix {fnum(bp)} {wd}); zonalderik arriskutsuenak: {zon}.")
        else:
            frases.append(f"Arriskua antzekoa izango da hurrengo egunetan (Basugix {fnum(min(vb(d['GIPUZKOA']) for _, d in fut))}–{fnum(bp)}); zonalderik arriskutsuenak {wd}: {zon}.")
        if llueve:
            frases[-1] += f" Euria iragartzen da {lista_eu([DIAS_SEM_LOK[date.fromisoformat(f).weekday()] for f in llueve])}."
    # 3) viento sur
    hoy_sur = sorted(n for n, v in rch.items() if v[2])
    tx = "<b>Hego haizea</b> "
    tx += f"gaur {len(hoy_sur)} estaziotan ({lista_eu(hoy_sur)})" if hoy_sur else "gaur ez dago estazioetan"
    cuentas = [(sum(es_sur(x) for n, x in d.items() if n != "GIPUZKOA"), f) for f, d in dias[1:]]
    if cuentas:
        mx, fmx = max(cuentas)
        tx += f"; {DIAS_SEM_LOK[date.fromisoformat(fmx).weekday()]} {mx} estaziotan izango da" if mx else "; hurrengo egunetan ez da espero"
    frases.append(tx + " (sute-probabilitatea ×1,6 handitzen duen faktorea).")
    lg = max(((v[2], v[3], n) for n, v in rch.items() if v[2] is not None), default=None)
    if lg and lg[0] >= 3:
        frases[-1] += f" Luzeena: {lg[2]} ({'≥' if lg[1] else ''}{lg[0]} egun jarraian)."
    return " ".join(frases)


def efemeride(inc, hoy):
    """(titulo, filas, total_sutes, total_ha, periodo) con los incendios EGIF de ese mismo día del año."""
    md = hoy[5:]
    ls = [s for s in inc.get("suteak", []) if s["f"][5:] == md]
    ls.sort(key=lambda s: -(s.get("ha") or 0))
    f = date.fromisoformat(hoy)
    tit = f"Efemeridea · {MES_GEN[f.month - 1]} {f.day}"
    return tit, ls, len(ls), sum(s.get("ha") or 0 for s in ls), f"{inc.get('desde', '')}–{inc.get('hasta', '')}"


def _ha(v):
    return (f"{v:.2f}" if v < 1 else f"{v:.1f}").replace(".", ",") + " ha"


class BloqueRacha(Flowable):
    """Mapa de días sin lluvia / hego haizea (izquierda) + iruzkina eta efemeridea (derecha, bata bestearen azpian)."""
    PH = 55.0

    def __init__(self, ancho, mapa, rch, html, ef, dia):
        super().__init__(); self.ancho = ancho; self.mapa = mapa; self.rch = rch; self.html = html; self.ef = ef; self.dia = dia

    def wrap(self, aw, ah):
        return self.ancho, self.PH * mm

    def _t(self, x, ytop, s, font="DV", size=7, col=None, anchor="l"):
        c = self.canv; c.setFont(font, size); c.setFillColor(col or TINTA)
        {"l": c.drawString, "r": c.drawRightString, "c": c.drawCentredString}[anchor](x, (self.PH - ytop) * mm, s)

    def _caja(self, x, ytop, w, h, titulo):
        c = self.canv
        c.setFillColor(SOFT); c.setStrokeColor(LINEA); c.setLineWidth(0.4)
        c.roundRect(x, (self.PH - ytop - h) * mm, w, h * mm, 1.5 * mm, fill=1, stroke=1)
        c.setFillColor(ACC); c.rect(x, (self.PH - ytop - h) * mm, 1.3 * mm, h * mm, fill=1, stroke=0)
        self._t(x + 4.5 * mm, ytop + 5.2, titulo, "DVB", 8, NAVY)

    def draw(self):
        c = self.canv; PH = self.PH
        MW = 54.0
        img = self.mapa.rachas(MW * mm, self.rch)
        if img.drawHeight > (PH - 12.5) * mm:               # silueta más alta que ancha: se reduce
            img = self.mapa.rachas(MW * mm * (PH - 12.5) * mm / img.drawHeight, self.rch)
        c.setFillColor(SOFT); c.setStrokeColor(LINEA); c.setLineWidth(0.4)
        c.roundRect(0, 0, (MW + 1) * mm, PH * mm, 1.2 * mm, fill=1, stroke=1)
        self._t(2.5 * mm, 4.8, "Euririk gabe eta hego haizea", "DVB", 6.6, NAVY)
        for lab, col, dx in (("euririk gabe (egunak)", "#f2b85c", 2.5), ("hego haizea (H)", "#f7e3a3", 27)):
            c.setFillColor(colors.HexColor(col)); c.roundRect(dx * mm, (PH - 10.2) * mm, 3.2 * mm, 2.6 * mm, 0.6 * mm, fill=1, stroke=0)
            self._t((dx + 4.5) * mm, 9.8, lab, "DV", 5.2, NAVY)
        img.drawOn(c, (MW - img.drawWidth / mm) / 2 * mm + 0.5 * mm, (PH - 11.5) * mm - img.drawHeight)
        xr = (MW + 4) * mm; wr = self.ancho - xr; hc = 29.5
        self._caja(xr, 0, wr, hc, f"Eguneko iruzkina · {ffecha(self.dia)}")
        for tam in (6.6, 6.3, 6.0, 5.7, 5.4):                  # el texto se ajusta a la caja
            p = Paragraph(self.html, ParagraphStyle("c", fontName="DV", fontSize=tam, leading=tam * 1.25, textColor=TINTA))
            _, h = p.wrap(wr - 8 * mm, 1000)
            if h <= (hc - 9.5) * mm:
                break
        p.drawOn(c, xr + 4.5 * mm, (PH - 8.2) * mm - h)
        y2 = hc + 2; he = PH - y2
        tit, filas, n, ha, per = self.ef
        self._caja(xr, y2, wr, he, tit)
        self._t(xr + wr - 3 * mm, y2 + 5.2, f"EGIF {per}", "DV", 5.6, GRIS, "r")
        if not filas:
            self._t(xr + 4.5 * mm, y2 + 12.5, "Ez da suterik erregistratu egun honetan.", "DV", 6.6, NAVY)
            return
        self._t(xr + 4.5 * mm, y2 + 9.4, f"Guztira {n} sute · {_ha(ha)}" + (f" (azalera handienak: {min(n, 3)})" if n > 3 else ""), "DVB", 5.8, ACC)
        cx = [xr + 4.5 * mm, xr + 15.5 * mm, xr + wr - 40 * mm, xr + wr - 36 * mm]
        c.setStrokeColor(LINEA); c.setLineWidth(0.4); c.line(xr + 4.5 * mm, (PH - y2 - 10.6) * mm, xr + wr - 3 * mm, (PH - y2 - 10.6) * mm)
        for r, s in enumerate(filas[:3]):
            yy = y2 + 14.2 + r * 3.7
            self._t(cx[0], yy, s["f"][:4], "DVB", 6.2, NAVY)
            self._t(cx[1], yy, (s.get("m") or "") + (f" ({s['p']})" if s.get("p") else ""), "DV", 6.2, NAVY)
            self._t(cx[2], yy, _ha(s.get("ha") or 0), "DV", 6.2, NAVY, "r")
            self._t(cx[3], yy, s.get("c") or "", "DV", 6.0, NAVY)


# ---------------------------------------------------------------- franja de avisos (automáticos, no oficiales)
AV_COL = ["#3a9462", "#f2c744", "#ee8a2c", "#d83a2e"]
AV_TXT = ["Berdea", "Abisu horia", "Alerta laranja", "Alarma gorria"]
AV_FG = ["#ffffff", "#0f2a3d", "#0f2a3d", "#ffffff"]


def _detalle_av(av, clave):
    """(nivel, líneas) de lluvia o viento: el nivel más alto entre lo medido hoy y la previsión a 3 días, con el día en que ocurre."""
    filas = [f for f in av.get(clave, []) if not f.get("dudoso")]
    r = av["resumen"][clave]; mx, ad, fecha, prob, tipo = r["nivel"], 0, None, False, "med"
    for p in r.get("prevision", []):
        if p["nivel"] > mx:
            mx, ad, fecha, prob, tipo = p["nivel"], p["adelanto"], p["fecha"], p.get("probable", False), "prev"
    if mx == 0:
        return 0, ["Abisurik ez"]
    if tipo == "med":
        top = sorted((f for f in filas if f["nivel"] == mx), key=lambda f: -max(f.get("racha_hoy") or 0, f.get("acum_24h") or 0, (f.get("max_1h") or 0) * 4))
        if clave == "viento":
            txt = [f"{f['nombre']} · {fnum(f['racha_hoy'], 0)} km/h" + (f" {f['sector_hoy']}" if f.get("sector_hoy") else "") for f in top[:2]]
        else:
            txt = [f"{f['nombre']} · " + (f"{fnum(f['acum_24h'], 0)} l/m² 24 orduan" if f["nivel_24h"] >= f["nivel_1h"] else f"{fnum(f['max_1h'], 0)} l/m² ordu 1ean") for f in top[:2]]
        txt.append("Gaur")
    else:
        cand = []
        for f in filas:
            for q in f.get("prevision", []):
                if q["adelanto"] == ad and q["nivel"] == mx:
                    cand.append((f, q))
        if clave == "viento":
            cand.sort(key=lambda x: -(x[1].get("racha") or 0))
            txt = [f"{f['nombre']} · {fnum(q['racha'], 0)} km/h" for f, q in cand[:2]]
        else:
            cand.sort(key=lambda x: -max(x[1].get("acum_24h") or 0, (x[1].get("max_1h") or 0) * 4))
            txt = [f"{f['nombre']} · " + (f"{fnum(q['acum_24h'], 0)} l/m² 24 orduan" if q["nivel_24h"] >= q["nivel_1h"] else f"{fnum(q['max_1h'], 0)} l/m² ordu 1ean") for f, q in cand[:2]]
        txt.append(("Gaur" if ad == 0 else ffecha(fecha)) + (" (probablea)" if prob else ""))
    if len(top if tipo == "med" else cand) > 2:
        txt.insert(2, f"+{len(top if tipo == 'med' else cand) - 2} estazio gehiago")
    return mx, txt


def franja_avisos(av, ancho=186 * mm):
    """Banda de avisos (viento, lluvia, incendios) para la primera hoja. Incendios: sistema aún sin calibrar."""
    cel = []
    for etq, clave in (("Haizea", "viento"), ("Euria", "lluvia")):
        mx, txt = _detalle_av(av, clave)
        cel.append((etq, AV_TXT[mx], AV_COL[mx], AV_FG[mx], txt))
    fu = av.get("fuego")
    if fu:
        r = fu["resumen"]; mx, ad, fecha, prob, zonas, tipo = r["nivel"], 0, None, False, r["zonas"], "med"
        for q in r.get("prevision", []):                         # el nivel más alto entre hoy y la previsión a 3 días
            if q["nivel"] > mx:
                mx, ad, fecha, prob, zonas, tipo = q["nivel"], q["adelanto"], q["fecha"], q.get("probable", False), q.get("zonas", []), "prev"
        txt = ([", ".join(zonas[:3]) + (f" +{len(zonas) - 3}" if len(zonas) > 3 else "")] if mx else ["Abisurik ez"])
        if mx:
            txt.append(("Gaur" if tipo == "med" else ffecha(fecha)) + (" (probablea)" if prob else ""))
        if fu.get("provisional"):
            txt.append("Behin-behineko kalibrazioa")
        cel.append(("Sute-arriskua", AV_TXT[mx], AV_COL[mx], AV_FG[mx], txt))
    else:
        cel.append(("Sute-arriskua", "Garatzen", "#e4e9ec", "#5b6b78", ["Kalibrazioaren zain"]))
    est_e = ParagraphStyle("ae", fontName="DV", fontSize=6, leading=7.2, textColor=GRIS)
    datos = [[Paragraph(f'<font size="6.2" color="{fg}"><b>{e.upper()}</b></font><br/><font size="9" color="{fg}"><b>{t}</b></font><br/>'
                        + "<br/>".join(f'<font size="6" color="{fg}">{x}</font>' for x in d), ParagraphStyle("av", fontName="DV", fontSize=9, leading=9.6, textColor=colors.HexColor(fg)))
              for e, t, c_, fg, d in cel]]
    t = Table(datos, colWidths=[ancho / 3] * 3)
    est = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
           ("LEFTPADDING", (0, 0), (-1, -1), 6), ("LINEAFTER", (0, 0), (1, 0), 1.5, colors.white)]
    for i, (_, _, c_, _, _) in enumerate(cel):
        est.append(("BACKGROUND", (i, 0), (i, 0), colors.HexColor(c_)))
    t.setStyle(TableStyle(est))
    nota = Paragraph("<b>Abisu automatikoak</b>, Euskalmeten neurtutako datuekin kalkulatuak (haizea: haize bolada maximoa; euria: 1 eta 24 orduko metatua; Euskalmeten PE-005 mugak; "
                     "gaurko datuak eta 3 eguneko iragarpena, Open-Meteo; sute-arriskua: Basugix indizea, EGIF 2010-2025 kalibrazioarekin). <b>Ez dira ofizialak</b>: ofizialak Eusko Jaurlaritzak ematen ditu (euskalmet.euskadi.eus).", est_e)
    return [t, Spacer(1, 1.5), nota]


def generar(d, ruta, zonas_path="docs/data/zonas.geojson", contorno_path="docs/data/gipuzkoa.geojson",
            incendios_path="docs/data/incendios.json", avisos_path="docs/data/avisos.json"):
    zonas = json.loads(Path(zonas_path).read_text(encoding="utf-8"))
    contorno = json.loads(Path(contorno_path).read_text(encoding="utf-8")) if Path(contorno_path).exists() else None
    mapa = Mapa(zonas, contorno)
    dias = dias_informe(d)
    hoy = dias[0][0]
    inc = json.loads(Path(incendios_path).read_text(encoding="utf-8")) if Path(incendios_path).exists() else {"suteak": []}
    rch = rachas(d, hoy)
    W_, H_ = A4
    doc = SimpleDocTemplate(str(ruta), pagesize=A4, leftMargin=12 * mm, rightMargin=12 * mm, topMargin=11 * mm, bottomMargin=12 * mm,
                            title=f"GBSI · Gipuzkoako baso sute indizeak · {hoy}", author="panel-fwi · Euskalmet, Open-Meteo")

    def pie(c, doc_):
        c.setFont("DV", 6.5); c.setFillColor(GRIS)
        c.drawString(12 * mm, 6.5 * mm, f"GBSI · Gipuzkoako baso sute indizeak · {hoy} · Datuak: Euskalmet, Open-Meteo")
        c.drawRightString(W_ - 12 * mm, 6.5 * mm, f"{doc_.page}/2")

    def primera(c, doc_):
        c.saveState()
        c.setFillColor(NAVY); c.rect(0, H_ - 26 * mm, W_, 26 * mm, fill=1, stroke=0)
        c.setFillColor(ACC); c.rect(0, H_ - 27.2 * mm, W_, 1.2 * mm, fill=1, stroke=0)
        c.roundRect(12 * mm, H_ - 20 * mm, 17 * mm, 11 * mm, 1.5 * mm, fill=1, stroke=0)
        c.setFillColor(colors.white); c.setFont("DVB", 10); c.drawCentredString(20.5 * mm, H_ - 16.3 * mm, "GBSI")
        c.setFont("DVB", 14); c.drawString(33 * mm, H_ - 13 * mm, "Gipuzkoako baso sute indizeak")
        c.setFont("DV", 7); c.setFillColor(colors.HexColor("#b9c7d3"))
        c.drawString(33 * mm, H_ - 19 * mm, "Eguneko txostena · Basugix eta GBSI · Euskalmet eta Open-Meteo datuak")
        c.setFillColor(colors.white); c.setFont("DVB", 14); c.drawRightString(W_ - 12 * mm, H_ - 13 * mm, hoy)
        c.setFont("DV", 6.8); c.setFillColor(colors.HexColor("#b9c7d3"))
        c.drawRightString(W_ - 12 * mm, H_ - 19 * mm, f"Azken datua: {ffecha(hoy)} · eguzki-eguerdia")
        pie(c, doc_); c.restoreState()

    def resto(c, doc_):
        c.saveState()
        c.setFillColor(NAVY); c.rect(0, H_ - 14 * mm, W_, 14 * mm, fill=1, stroke=0)
        c.setFillColor(ACC); c.rect(0, H_ - 15 * mm, W_, 1 * mm, fill=1, stroke=0)
        c.roundRect(12 * mm, H_ - 11 * mm, 13 * mm, 7 * mm, 1.2 * mm, fill=1, stroke=0)
        c.setFillColor(colors.white); c.setFont("DVB", 7.5); c.drawCentredString(18.5 * mm, H_ - 8.6 * mm, "GBSI")
        c.setFont("DVB", 9.5); c.drawString(30 * mm, H_ - 9 * mm, "Eguraldia eta metodologia")
        c.drawRightString(W_ - 12 * mm, H_ - 9 * mm, hoy)
        pie(c, doc_); c.restoreState()

    est_m = ParagraphStyle("m", fontName="DV", fontSize=6.5, leading=8.0, textColor=TINTA, spaceAfter=1.8)
    GRIS_HOY = colors.HexColor("#eef1f3")
    s = []
    # ---------- hoja 1: Basugix, GBSI, DC eta ISI
    s.append(Spacer(1, 18 * mm))
    try:
        av_ = json.loads(Path(avisos_path).read_text(encoding="utf-8")) if Path(avisos_path).exists() else None
    except ValueError:
        av_ = None
    if av_:
        s += franja_avisos(av_); s.append(Spacer(1, 3 * mm))
    for nombre_ind, titulo in (("Basugix", "Basugix: sute-probabilitatea egun ertainarekiko"),
                               ("GBSI", "GBSI: Gipuzkoako Baso Sute Indizea (0–16)")):
        s.append(seccion(titulo)); s.append(Spacer(1, 3))
        s.append(bloque_indice(dias, nombre_ind, mapa)); s.append(Spacer(1, 2))
        s.append(leyenda_niveles_compacta(nombre_ind, 186 * mm)); s.append(Spacer(1, 5))
    s.append(seccion("DC eta ISI: osagai nagusiak")); s.append(Spacer(1, 2))
    gt = Table([[grafico_niveles(dias, "dc", "DC · lehorte-kodea (Drought Code)", 91 * mm, 300, 0, [0, 100, 200, 300]),
                 grafico_niveles(dias, "isi", "ISI · hasierako hedapen-indizea (Initial Spread Index)", 91 * mm, 6, 1, [0, 2, 4, 6])]],
               colWidths=[93 * mm, 93 * mm])
    gt.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 2), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                            ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
    s.append(gt)
    s.append(Paragraph("Barra bakoitza egun bat da: " + " · ".join(f"{('0', '+1', '+2', '+3')[k]} = {ffecha(f)}" for k, (f, _) in enumerate(dias))
                       + " (0 = gaurko datua, ertz iluna; gainerakoak, iragarpena).",
                       ParagraphStyle("n2", fontName="DV", fontSize=6, leading=7.5, textColor=GRIS)))

    # ---------- hoja 2: eguraldia eta metodologia
    s.append(PageBreak())
    s.append(Spacer(1, 2 * mm))
    s.append(seccion("Eguraldia: eguzki-eguerdiko neurketa eta 3 eguneko iragarpena")); s.append(Spacer(1, 3))

    def cab(primera_):
        c = [""] + [P((f"<b>{primera_}</b>" if k == 0 else "<b>Iragarpena</b>") + "<br/>" + ffecha(f), "c") for k, (f, _) in enumerate(dias)]
        return c[:2] + ["", ""] + c[2:]
    con_hueco = lambda fila: fila[:2] + ["", ""] + fila[2:]
    ancho_p = 31 * mm
    filas, estilo = [cab("Neurketa") + [""]], [("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                               ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                                               ("LEFTPADDING", (0, 0), (0, -1), 1), ("RIGHTPADDING", (0, 0), (0, -1), 1)]
    for var in ("T", "H", "W", "R"):
        fila = [P(f"<font size='6.5'><b>{METEO[var][0]}</b></font>", "cl")]
        for f, datos in dias:
            vals, etq, fl = {}, {}, {}
            for n, x in datos.items():
                if not x or n == "GIPUZKOA" or x.get(var) is None:
                    continue
                v = x[var]; vals[n] = v; etq[n] = fnum(v, 0 if var in ("H", "W") else 1)
                if var == "W":
                    fl[n] = (x.get("dir"), sector8(x.get("dir")) in ("SE", "S", "SO") and v >= 3)
            fila.append(mapa.continuo(ancho_p, vals, color_meteo(var), etq, flechas=fl if var == "W" else None, letra=4.4))
        fila += [""] * (5 - len(fila))
        fila = con_hueco(fila)
        fila.append(leyenda_tramos(var, ancho=22 * mm))
        filas.append(fila)
    for r in [0] + list(range(1, len(filas))):
        estilo += [("BACKGROUND", (1, r), (1, r), GRIS_HOY), ("LINEAFTER", (2, r), (2, r), 1.2, colors.HexColor("#8a969c"))]
    estilo += [("LEFTPADDING", (1, 0), (-1, -1), 2), ("RIGHTPADDING", (1, 0), (-1, -1), 2)]
    t = Table(filas, colWidths=[22 * mm, 33 * mm, 2 * mm, 2 * mm, 33 * mm, 33 * mm, 33 * mm, 24 * mm])
    t.setStyle(TableStyle(estilo))
    s.append(t); s.append(Spacer(1, 5))
    s.append(BloqueRacha(186 * mm, mapa, rch, comentario(dias, rch), efemeride(inc, hoy), hoy)); s.append(Spacer(1, 5))
    s.append(seccion("Metodologia")); s.append(Spacer(1, 3))
    s.append(Paragraph(METODO_BASUGIX, est_m)); s.append(leyenda_niveles_compacta("Basugix", 186 * mm)); s.append(Spacer(1, 3))
    s.append(Paragraph(METODO_GBSI, est_m)); s.append(leyenda_niveles_compacta("GBSI", 186 * mm)); s.append(Spacer(1, 3))
    s.append(Paragraph(METODO_GIPUZKOA, est_m))
    s.append(Paragraph(METODO_DC_ISI, est_m))
    s += [Paragraph(x, est_m) for x in METODO_EGURALDIA]
    doc.build(s, onFirstPage=primera, onLaterPages=resto)
    return ruta
