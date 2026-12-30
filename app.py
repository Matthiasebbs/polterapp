import math
import io
import json
import html
import logging
import zipfile
import re
import time
import base64
import hashlib
import functools
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pdfplumber

log = logging.getLogger("hoizplotz")


def esc(value):
    """Text sicher in HTML (Popups, Tooltips, Legenden) einsetzen."""
    if value is None:
        return ""
    try:
        if isinstance(value, float) and math.isnan(value):
            return ""
    except Exception:
        pass
    return html.escape(str(value), quote=True)


def now_iso():
    """Einheitlicher Zeitstempel in UTC (ohne Zeitzonen-Suffix, wie bisher gespeichert)."""
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")

def n(v):
    if v is None:
        return None
    s = str(v).strip()
    if not s or s in {"-", "–"}:
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except Exception:
        return None

def pages_from_bytes(data):
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return [p.extract_text(x_tolerance=2, y_tolerance=2) or "" for p in pdf.pages]

def empty(filename):
    return {
        "quelle_datei": filename, "bereitstellung": "", "lieferant": "", "fraechter": "",
        "vertragsnummer": "", "datum": "", "holzliste": "", "hab": "", "los": "",
        "polter_nr": "", "holzart": "", "sortiment": "", "laenge_m": None,
        "stueck": None, "menge_rm_original": None, "menge_rm_aktuell": None,
        "kubatur_fm_original": None, "kubatur_fm_aktuell": None, "einheit": "",
        "lat": None, "lon": None, "waldort": "", "lagerort": "", "bemerkung": "",
        "ansprechpartner": "", "zertifikat": "", "map_link": ""
    }

def qty(r, rm=None, fm=None):
    """
    Es wird aus jeder Bereitstellung nur EINE Mengenbasis übernommen:
    - Wenn Raummeter (RM) vorhanden sind, sind RM der Ausgangswert.
      FM werden mit RM / 1,5 berechnet.
    - Wenn keine RM vorhanden sind, aber FM/EFm/FmoR vorhanden sind,
      sind diese der Ausgangswert.
      RM werden mit FM * 1,5 berechnet.

    Dadurch werden niemals gleichzeitig RM und FM unverändert aus dem PDF übernommen.
    """
    UMR_FACTOR = 1.5

    if rm is not None:
        rm_val = round(float(rm), 3)
        fm_val = round(rm_val / UMR_FACTOR, 3)
    elif fm is not None:
        fm_val = round(float(fm), 3)
        rm_val = round(fm_val * UMR_FACTOR, 3)
    else:
        rm_val = None
        fm_val = None

    r["menge_rm_original"] = rm_val
    r["menge_rm_aktuell"] = rm_val
    r["kubatur_fm_original"] = fm_val
    r["kubatur_fm_aktuell"] = fm_val
    return r

def line_value(text, label):
    m = re.search(rf"(?mi)^{re.escape(label)}:\s*(.+)$", text)
    return m.group(1).strip() if m else ""

def parse_wbv_wasserburg(pages, filename):
    """
    Robuster Parser für Bereitstellungen der WBV Holzhandels GmbH / Wasserburg.

    Unterstützt insbesondere unterschiedliche Sortimentsschreibweisen wie:
      FI IS 3,00 m
      FI IS N 3,00 m
      FI IS N 4,00 m

    Jeder Eintrag aus Holzliste / Los / Polter bleibt ein eigener Polter.
    """
    text = "\n".join(pages)
    if "WBV Holzhandels GmbH" not in text:
        return []

    nr = re.search(r"Bereitstellung\s+Nr\.\s*([A-Z0-9\-]+)", text, re.I)
    if not nr:
        return []

    date = re.search(
        r"(?:Lief/Leist-Dat|Belegdatum)\s+(\d{2}\.\d{2}\.\d{4})",
        text
    )
    contract = re.search(r"Vertr\.-Nr\.\s*(.+)", text)

    # Beispiel:
    # 2605170/1/1 FI IS N 3,00 m 30,528 RM 21,370 FM
    #
    # Nach der Holzart dürfen ein oder mehrere Sortimentsbestandteile stehen.
    # Die Länge ist der eindeutige Abschluss des Sortimentsblocks.
    # Unterstützt sowohl die bisherigen Nadelholz-Zeilen
    #   2605170/1/1 FI IS N 3,00 m 30,528 RM 21,370 FM
    # als auch neue Laubholz-/Einzelstamm-Zeilen wie
    #   2615024/1/1 ES FL 3,92 m 13 Stk 5,418 FM
    #
    # Bei neuen WBV-Belegen kann der RM-Wert im sichtbaren PDF stehen,
    # aber in der extrahierten Textebene fehlen. Dann wird FM als
    # Mengenbasis verwendet und RM nach der App-Regel 1,5 RM = 1 FM berechnet.
    pat = re.compile(
        r"(?m)^"
        r"(?P<key>\d{6,9}/\d+/\d+)\s+"
        r"(?P<holzart>[A-Za-zÄÖÜäöüß]+)\s+"
        r"(?P<sortiment>.+?)\s+"
        # Länge ist optional: neuere WBV-Belege (z. B. 26-BE2-172-1)
        # enthalten Zeilen ganz ohne Längenangabe:
        #   2613101/1/4 ES IL 32,000 RM 22,400 FM
        r"(?:(?P<laenge>[\d,]+)\s*m\s+)?"
        r"(?:(?P<stueck>\d+)\s*Stk\s+)?"
        # UF/RF: rein technische Zwischenwerte, nicht speichern.
        r"(?:(?:\d+[.,]\d+)\s+(?:\d+[.,]\d+)\s+)?"
        r"(?:(?P<rm>[\d,]+)\s*RM\s+)?"
        r"(?P<fm>[\d,]+)\s*FM\s*$"
    )

    mm = list(pat.finditer(text))
    rows = []

    for i, m in enumerate(mm):
        seg = text[
            m.start():
            (mm[i + 1].start() if i + 1 < len(mm) else len(text))
        ]

        gps = re.search(
            r"(\d{1,2}\.\d{4,8})°?\s*N,\s*"
            r"(\d{1,3}\.\d{4,8})°?\s*E",
            seg
        )

        key_parts = m.group("key").split("/")
        holzliste_nr, los_nr, polter_nr = key_parts

        sortiment = re.sub(r"\s+", " ", m.group("sortiment")).strip()

        r = empty(filename)
        r.update(
            bereitstellung=nr.group(1),
            lieferant="WBV Holzhandels GmbH",
            vertragsnummer=contract.group(1).strip() if contract else "",
            datum=date.group(1) if date else "",

            # Für eindeutige Polterzuordnung separat speichern.
            holzliste=holzliste_nr,
            los=los_nr,
            polter_nr=polter_nr,

            holzart=m.group("holzart").strip(),
            sortiment=sortiment,
            laenge_m=n(m.group("laenge")) if m.group("laenge") else None,
            stueck=int(m.group("stueck")) if m.group("stueck") else None,
            einheit="RM / FM",

            lat=float(gps.group(1)) if gps else None,
            lon=float(gps.group(2)) if gps else None,

            waldort=line_value(seg, "Waldort"),
            lagerort=line_value(seg, "Lagerort"),
            bemerkung=line_value(seg, "Bemerkung"),
            ansprechpartner=line_value(seg, "Ansprechpartner"),
            zertifikat=line_value(seg, "Zertifikat")
        )

        # Wenn RM aus der PDF-Textebene lesbar ist, bleibt RM die Mengenbasis.
        # Fehlt RM (wie bei manchen neuen WBV-Einzelstammbelegen), wird FM
        # übernommen und RM mit Faktor 1,5 berechnet.
        rm_value = n(m.group("rm")) if m.group("rm") else None
        fm_value = n(m.group("fm")) if m.group("fm") else None
        qty(r, rm=rm_value, fm=fm_value)
        rows.append(r)

    return rows

def parse_muenchen(pages, filename):
    first = pages[0] if pages else ""
    if "Bereitstellungsanzeige Nr." not in first or "Polterinformation:" not in first:
        return []
    nr = re.search(r"Bereitstellungsanzeige\s+Nr\.\s*([A-Z0-9\-]+)", first)
    if not nr:
        return []

    date = re.search(r"Bereitstellungsdatum:\s*(\d{2}\.\d{2}\.\d{4})", first)
    contract = re.search(r"Vertragsnummer:\s*([A-Za-z0-9_\-]+)", first)

    # Lieferant ist der Text direkt vor "Kaindl Boards GmbH" in der ersten Datenzeile.
    supplier = "München / Forst"
    for ln in first.splitlines():
        if "Kaindl Boards GmbH" in ln and "Bereitstellungsmeldung" not in ln:
            left = ln.split("Kaindl Boards GmbH", 1)[0].strip()
            if left:
                supplier = left
                break

    ap = ""
    m_ap = re.search(r"(?m)^(Hr\.\s+.+?\(HAB-Nr\.:.*?\))$", first)
    if m_ap:
        ap = m_ap.group(1).strip()

    rows = []
    in_table = False
    for ln in first.splitlines():
        s = ln.strip()
        if s.startswith("HAB Los PNr."):
            in_table = True
            continue
        if in_table and s.startswith("Summe"):
            break
        if not in_table or not re.match(r"^\d+\s+\d+\s+\d+\s+", s):
            continue

        t = s.split()
        # HAB Los PNr HA HS GKL Länge [Stck] Menge Einh Kubatur Lat Lon Lagerort...
        try:
            hab, los, pnr, ha, hs, gkl = t[:6]
            length = n(t[6])
            ui = next(i for i, x in enumerate(t) if x.lower() in {"rm","fmor","fm","efm"})
            amount = n(t[ui-1])
            between = t[7:ui-1]
            stck = n(between[0]) if between else None
            kub = n(t[ui+1])
            lat = n(t[ui+2])
            lon = n(t[ui+3])
            tail = " ".join(t[ui+4:]).strip()
        except Exception:
            continue

        lager = tail
        info = ""
        for marker in ("Sackgasse ohne Wende", "Sackgasse mit Wende"):
            pos = tail.lower().find(marker.lower())
            if pos >= 0:
                lager = tail[:pos].strip()
                info = tail[pos:].strip()
                break

        r = empty(filename)
        r.update(
            bereitstellung=nr.group(1), lieferant=supplier,
            vertragsnummer=contract.group(1) if contract else "",
            datum=date.group(1) if date else "",
            holzliste=hab, los=los, polter_nr=pnr, holzart=ha,
            sortiment=f"{hs} {gkl}", laenge_m=length, stueck=stck,
            einheit=t[ui], lat=lat, lon=lon, lagerort=lager,
            bemerkung=info, ansprechpartner=ap
        )
        qty(r, amount, kub)
        rows.append(r)
    return rows



def parse_wbv_ebersberg(pages, filename):
    """
    Parser für Bereitstellungsanzeigen der WBV Ebersberg-München/Ost e. V.

    Beispiel BM26-0287:
      4419  1  Fi  IS  FK  2.00  10,500 Rm  48,066058  12,049967 ...

    Besonderheiten:
    - Die Stückzahl kann fehlen und bleibt dann leer/None.
    - Die Reihenfolge von X/Y ist bei Ebersberg NICHT einheitlich
      (BM26-0287: X = Breite; BM26-0506: X = Länge). Der Parser liest die
      Spalten wie bisher; parse_pdf_bytes tauscht vertauschte Paare zentral.
    - RM ist die Mengenbasis; FM wird nach der App-Regel 1,5 RM = 1 FM berechnet.
    """
    first = pages[0] if pages else ""
    if "WBV Ebersberg" not in first or "Polterinformation:" not in first:
        return []

    nr = re.search(
        r"(?:Bereitstellungsanzeige\s*)?Nr\.[ \t]*([A-Z]{1,4}\d{2}-\d+)",
        first,
        re.I
    )
    if not nr:
        return []

    date = re.search(r"Bereitstellungsdatum:[ \t]*(\d{2}\.\d{2}\.\d{4})", first, re.I)
    contract = re.search(r"Kaufvertragsnummer:[ \t]*([^\n]+)", first, re.I)

    # Für die Tabellenzeilen reicht Seite 1. Seite 2 enthält dieselbe
    # Polterinformation nochmals und würde sonst Duplikate erzeugen.
    lines = [re.sub(r"\s+", " ", ln.strip()) for ln in first.splitlines() if ln.strip()]

    row_re = re.compile(
        r"^(?P<liste>\d+)\s+"
        r"(?:(?P<los>\d+)\s+)?"
        r"(?P<pnr>\d+)\s+"
        r"(?P<ha>[A-Za-zÄÖÜäöüß]+)\s+"
        r"(?P<hs>[A-Za-zÄÖÜäöüß0-9.-]+)\s+"
        r"(?P<gkl>[A-Za-zÄÖÜäöüß0-9.-]+)\s+"
        r"(?P<laenge>\d+(?:[.,]\d+)?)\s+"
        r"(?:(?P<stueck>\d+)\s+)?"
        r"(?P<menge>\d+(?:[.,]\d+)?)\s+"
        r"(?P<einheit>Rm|RM|FmoR|FM|EFm)\s+"
        r"(?P<lat>\d{1,2}[.,]\d{4,8})\s+"
        r"(?P<lon>\d{1,3}[.,]\d{4,8})"
        r"(?:\s+(?P<lagerort>.*))?$",
        re.I
    )

    rows = []
    for line in lines:
        m = row_re.match(line)
        if not m:
            continue

        d = m.groupdict()
        amount = n(d["menge"])
        unit = d["einheit"]

        r = empty(filename)
        r.update(
            bereitstellung=nr.group(1).strip(),
            lieferant="WBV Ebersberg-München/Ost",
            vertragsnummer=contract.group(1).strip() if contract else "",
            datum=date.group(1) if date else "",
            holzliste=d["liste"],
            los=d.get("los") or "",
            polter_nr=d["pnr"],
            holzart=d["ha"],
            sortiment=f'{d["hs"]} {d["gkl"]}'.strip(),
            laenge_m=n(d["laenge"]),
            stueck=int(d["stueck"]) if d.get("stueck") else None,
            einheit=unit,
            lat=n(d["lat"]),
            lon=n(d["lon"]),
            lagerort=(d.get("lagerort") or "").strip()
        )

        if unit.lower() == "rm":
            qty(r, rm=amount, fm=None)
        else:
            qty(r, rm=None, fm=amount)

        rows.append(r)

    return rows


def parse_wbv_reisbach(pages, filename):
    """WBV Reisbach: HAB ist die Listen-Nr.; Seite 2 wiederholt die Positionen."""
    first = pages[0] if pages else ""
    if "Waldbauernvereinigung Reisbach" not in first or "Polterinformation:" not in first:
        return []
    nr = re.search(r"(?m)^\s*(BM\d{5,9}(?:[ \t]+[A-Za-zÄÖÜäöüß0-9&.-]+)?)\s*$", first)
    if not nr:
        nr = re.search(r"Bereitstellungsanzeige\s+Nr\.\s*(BM\d{5,9}(?:[ \t]+[A-Za-zÄÖÜäöüß0-9&.-]+)?)", first, re.I)
    if not nr:
        return []
    date = re.search(r"Datum:\s*(\d{2}\.\d{2}\.\d{4})", first)
    contract = re.search(r"Kaufvertragsnr\.:\s*([^\n]*)", first)
    contract = None  # Kein Vertragswert im Beleg angegeben.
    # Tabelle: HAB Los PNr. HA HS GKL Länge Kubatur Koord X Koord Y Lagerort Waldbesitzer
    # In diesem Format ist Koord X der Längengrad, Koord Y der Breitengrad.
    row_re = re.compile(
        r"^\s*(?P<liste>\d{5,9})\s+(?P<los>\d+)\s+(?P<polter>\d+)\s+"
        r"(?P<ha>[A-Za-zÄÖÜäöüß]+)\s+(?P<hs>[A-Za-zÄÖÜäöüß0-9.-]+)\s+"
        r"(?P<gkl>[A-Za-zÄÖÜäöüß0-9.-]+)\s+"
        r"(?P<laenge>\d+(?:[.,]\d+)?)\s+(?P<kubatur>\d+(?:[.,]\d+)?)\s+"
        r"(?P<lon>\d{1,3}[.,]\d{4,8})\s+(?P<lat>\d{1,2}[.,]\d{4,8})"
        r"(?:\s+(?P<rest>.*))?$", re.I
    )
    # Seite 1 ist die verbindliche Hauptseite. Seite 2 wird AUSSCHLIESSLICH
    # für die fehlende Menge einer bereits auf Seite 1 gefundenen Position gelesen.
    row_without_qty = re.compile(
        r"^\s*(?P<liste>\d{5,9})\s+(?P<los>\d+)\s+(?P<polter>\d+)\s+"
        r"(?P<ha>[A-Za-zÄÖÜäöüß]+)\s+(?P<hs>[A-Za-zÄÖÜäöüß0-9.-]+)\s+"
        r"(?P<gkl>[A-Za-zÄÖÜäöüß0-9.-]+)\s+(?P<laenge>\d+(?:[.,]\d+)?)\s+"
        r"(?P<lon>\d{1,3}[.,]\d{4,8})\s+(?P<lat>\d{1,2}[.,]\d{4,8})"
        r"(?:\s+(?P<rest>.*))?$", re.I
    )

    def extract(page, allow_missing):
        found = {}
        for line in page.splitlines():
            line = re.sub(r"\s+", " ", line.strip())
            m = row_re.match(line)
            if m:
                d = m.groupdict()
            elif allow_missing and (m := row_without_qty.match(line)):
                d = dict(m.groupdict(), kubatur=None)
            else:
                continue
            key = (d["liste"], d["los"], d["polter"])
            tail = (d.get("rest") or "").strip()
            owner = re.search(r"(?:^|\s)([A-ZÄÖÜß-]+\s+[A-ZÄÖÜß-]+\s*\(\d+\))\s*$", tail)
            d["lagerort"] = tail[:owner.start()].strip() if owner else tail
            d["owner"] = owner.group(1).strip() if owner else ""
            # Innerhalb derselben Seite vollständige Datensätze bevorzugen.
            if key not in found or (not found[key].get("kubatur") and d.get("kubatur")):
                found[key] = d
        return found

    positions = extract(first, allow_missing=True)
    missing = {key for key, d in positions.items() if not d.get("kubatur")}
    if missing:
        for page in pages[1:]:
            supplemental = extract(page, allow_missing=False)
            for key in list(missing):
                candidate = supplemental.get(key)
                if candidate and candidate.get("kubatur"):
                    # NUR Menge ergänzen: alle anderen Daten bleiben von Seite 1.
                    positions[key]["kubatur"] = candidate["kubatur"]
                    missing.remove(key)
            if not missing:
                break

    rows = []
    for d in positions.values():
        if not d.get("kubatur"):
            # Unvollständige Menge darf nicht stillschweigend als 0 gespeichert werden.
            continue
        r = empty(filename)
        r.update(
            bereitstellung=nr.group(1).strip(), lieferant="WBV Reisbach",
            vertragsnummer="", datum=date.group(1) if date else "",
            holzliste=d["liste"], los=d["los"], polter_nr=d["polter"],
            holzart=d["ha"], sortiment=f'{d["hs"]} {d["gkl"]}',
            laenge_m=n(d["laenge"]), einheit="FmoR", stueck=None,
            lat=n(d["lat"]), lon=n(d["lon"]), lagerort=d["lagerort"],
            bemerkung=f'Waldbesitzer: {d["owner"]}' if d.get("owner") else ""
        )
        qty(r, fm=n(d["kubatur"]))
        rows.append(r)
    return rows


def parse_wbv_traunstein(pages, filename):
    """
    Parser für Bereitstellungen der WBV Traunstein.

    Beispiel:
      BM-26-0422_Kaindl
      12345 86281 BAh IL 3.00 1 54,000 FmoR
             12,497086 47,812653 ...

    Koord X = Längengrad, Koord Y = Breitengrad.
    FmoR wird als FM-Mengenbasis behandelt; RM wird nach der
    App-Regel 1 FM = 1,5 RM berechnet.
    Stück wird nur gespeichert, wenn es im Beleg tatsächlich steht.
    """
    first = pages[0] if pages else ""
    if "WBV Traunstein" not in first or "Polterinformation:" not in first:
        return []

    nr = (
        re.search(r"Bereitstellungsnummer:[ \t]*([A-Z0-9_\-]+)", first, re.I)
        or re.search(r"(?m)^\s*(BM-\d{2}-\d{4}(?:_[A-Za-z0-9&.-]+)*)\s*$", first, re.I)
        or re.search(r"\b(BM-\d{2}-\d{4})\b", first, re.I)
    )
    if not nr:
        return []

    date = re.search(r"Bereitstellungsdatum:\s*(\d{2}\.\d{2}\.\d{4})", first, re.I)
    contract = re.search(r"Vertrag:[ \t]*([^\n]*)", first, re.I)

    # Frächter aus dem Kopf der WBV-Traunstein-Bereitstellung.
    # Unterstützt z. B.:
    #   B_Hunglinger_50038 -> Hunglinger
    #   G&H_50039          -> G&H
    carrier = ""
    cm = (
        re.search(r"\bB_([A-Za-zÄÖÜäöüß&.'-]+)_\d+\b", first)
        or re.search(
            r"(?m)^\s*\S+_\d+\s+([A-Za-zÄÖÜäöüß][A-Za-zÄÖÜäöüß&.' -]*?)_\d+\s+[^\n]*Bereitstellungsdatum:",
            first
        )
    )
    if cm:
        carrier = cm.group(1).strip()

    lines = [re.sub(r"\s+", " ", ln.strip()) for ln in first.splitlines() if ln.strip()]

    # Stück ist optional. So werden zukünftige Belege ohne Stückzahl ebenfalls
    # korrekt eingelesen, ohne eine künstliche 0 zu erzeugen.
    row_re = re.compile(
        r"^(?P<polter>\d+)\s+"
        r"(?P<hab>\d+)\s+"
        r"(?P<holzart>[A-Za-zÄÖÜäöüß]+)\s+"
        r"(?P<sorte>[A-Za-zÄÖÜäöüß0-9.-]+)\s+"
        r"(?P<laenge>\d+(?:[.,]\d+)?)\s+"
        r"(?:(?P<stueck>\d+)\s+)?"
        r"(?P<menge>\d+(?:[.,]\d+)?)\s+"
        r"(?P<einheit>FmoR|FM|EFm|RM)\s+"
        r"(?P<lon>\d{1,3}[.,]\d{4,8})\s+"
        r"(?P<lat>\d{1,2}[.,]\d{4,8})"
        r"(?:\s+(?P<rest>.*))?$",
        re.I
    )

    rows = []
    for idx, line in enumerate(lines):
        m = row_re.match(line)
        if not m:
            continue

        d = m.groupdict()
        note_parts = []
        if d.get("rest"):
            note_parts.append(d["rest"].strip())

        # Fortsetzungszeilen des Lagerplatz-/Wegezustand-Textes bis zur
        # nächsten Polterzeile, Summe oder Seitenangabe übernehmen.
        for nxt in lines[idx + 1:]:
            if row_re.match(nxt) or nxt.startswith("Summe ") or nxt.startswith("Seite "):
                break
            if nxt == "Polter Gesamtübersicht":
                break
            note_parts.append(nxt)

        amount = n(d["menge"])
        unit = d["einheit"]

        r = empty(filename)
        r.update(
            bereitstellung=nr.group(1).strip(),
            lieferant="WBV Traunstein",
            fraechter=carrier,
            vertragsnummer=contract.group(1).strip() if contract else "",
            datum=date.group(1) if date else "",
            holzliste=d["hab"],
            polter_nr=d["polter"],
            holzart=d["holzart"],
            sortiment=d["sorte"],
            laenge_m=n(d["laenge"]),
            stueck=int(d["stueck"]) if d.get("stueck") else None,
            einheit=unit,
            lat=n(d["lat"]),
            lon=n(d["lon"]),
            lagerort=" ".join(note_parts).strip()
        )

        if unit.lower() == "rm":
            qty(r, rm=amount, fm=None)
        else:
            qty(r, rm=None, fm=amount)

        rows.append(r)

    return rows


def parse_wbv_altoetting(pages, filename):
    first = pages[0] if pages else ""
    if "WBV Altötting-Burghausen e.V." not in first:
        return []
    nr = re.search(r"Nr\.\s*(BM[A-Z0-9\-]+)", first)
    if not nr:
        return []
    date = re.search(r"Bereitstellungsdatum:\s*(\d{2}\.\d{2}\.\d{4})", first)
    contract = re.search(r"Kaufvertragsnummer:\s*([^\n]+)", first)

    notes = []
    for ln in first.splitlines():
        if ln.startswith("Die vier Posten") or ln.startswith("Bei 66127"):
            notes.append(ln.strip())

    rows = []
    table = False
    for ln in first.splitlines():
        s = ln.strip()
        if s.startswith("Liste Los PNr."):
            table = True
            continue
        if table and s.startswith("Summe"):
            break
        if not table or not re.match(r"^\d{5,6}\s+\d+\s+\d+\s+", s):
            continue
        t = s.split()
        try:
            liste, los, pnr, ha, hs, gkl = t[:6]
            length = n(t[6])
            ui = next(i for i,x in enumerate(t) if x.lower() in {"rm","fmor","fm","efm"})
            amount = n(t[ui-1])
            between = t[7:ui-1]
            stck = n(between[0]) if between else None
            lat = n(t[ui+1]); lon = n(t[ui+2])
            lager = " ".join(t[ui+3:]).strip()
        except Exception:
            continue
        r = empty(filename)
        r.update(
            bereitstellung=nr.group(1), lieferant="WBV Altötting-Burghausen e.V.",
            vertragsnummer=contract.group(1).strip() if contract else "",
            datum=date.group(1) if date else "", holzliste=liste, los=los,
            polter_nr=pnr, holzart=ha, sortiment=f"{hs} {gkl}",
            laenge_m=length, stueck=stck, einheit=t[ui],
            lat=lat, lon=lon, lagerort=lager, bemerkung=" ".join(notes)
        )
        if t[ui].lower() == "rm":
            qty(r, amount, None)
        else:
            qty(r, None, amount)
        rows.append(r)
    return rows

def parse_fbg_isar_lech(pages, filename):
    """
    Robuster Parser für FBG Isar-Lech / Bereitstellung BA-...

    Unterstützt verschiedene FBG-Ausgaben, u. a.:
      - 18,700 Rm m.R. 9,350
      - 9,4 Rm m.R. 6,11 Fm
      - reine FM-Zeilen
      - GPS in eigener Zeile direkt VOR oder NACH der Polterzeile
      - Polternummern mit Punkt
      - mehrere Positionen desselben Polters

    Zusammengefasst wird NUR bei identischer Kombination:
    Liste + Los + Polternummer.
    """
    first = pages[0] if pages else ""
    if "Bereitstellung BA-" not in first:
        return []

    nr = re.search(r"Bereitstellung\s+(BA-\d+(?:-\d+)*)", first, re.I)
    if not nr:
        return []

    # Neue und ältere FBG-Layouts unterstützen.
    date = (
        re.search(r"ausgegeben am:\s*([^\n]+)", first, re.I)
        or re.search(r"Datum:\s*(\d{2}\.\d{2}\.\d{4})", first, re.I)
    )

    # Vertrag kann im PDF durch die Textextraktion auf zwei Zeilen getrennt sein.
    contract = re.search(r"Vertrag:\s*([^\n]+)", first, re.I)
    if contract and not contract.group(1).strip():
        contract = None

    ap = (
        re.search(r"Ihr Ansprechpartner:\s*([^\n]+)", first, re.I)
        or re.search(r"Ansprechpartner:\s*([^\n]+)", first, re.I)
    )
    revier = re.search(r"Revier:\s*([^\n]+)", first, re.I)

    lines = [re.sub(r"\s+", " ", x.strip()) for x in first.splitlines() if x.strip()]

    # Beispiele:
    # 260751 861 1.062 Er-IL-K-4.0 18,700 Rm m.R. 9,350
    # 260403 521 308 Bu-L-B-3.4-41.0 1 0,427 Fm o.R. 0,427
    # 263251 166 808 Fi-XK-FK-2.0 0 9,4 Rm m.R. 6,11 Fm
    #
    # Der zweite Mengenwert kann am Ende optional nochmals "Fm" tragen.
    row_re = re.compile(
        r"^(?P<liste>\d+)\s+"
        r"(?P<los>\d+)\s+"
        r"(?P<polter>\d+(?:\.\d+)?)\s*"
        r"(?P<sort>[A-Za-zÄÖÜäöüß]+(?:-[A-Za-zÄÖÜäöüß0-9.]+)+)\s+"
        r"(?:(?P<stck>\d+)\s+)?"
        r"(?P<menge>\d+(?:,\d+)?)\s+"
        r"(?P<unit>Rm|Fm)\s*"
        r"(?:(?:m\.R\.|o\.R\.)\s*)?"
        # Ältere FBG-Ausgaben enden direkt nach "Rm m.R.".
        # Neuere Ausgaben enthalten zusätzlich z. B. "6,11 Fm".
        r"(?:(?P<kubatur>\d+(?:,\d+)?)(?:\s*Fm)?)?"
        r"(?:\s+(?P<lat>\d{1,2},\d{5,8}))?"
        r"(?:\s+(?P<lon>\d{1,3},\d{5,8}))?"
        r"$",
        re.I
    )

    gps_pair_re = re.compile(
        r"^(?P<lat>\d{1,2},\d{5,8})\s+(?P<lon>\d{1,3},\d{5,8})$"
    )

    # Neues FBG-Tabellenlayout (z. B. BA-27-68):
    # Mengen und Koordinaten stehen in der PDF-Textschicht VOR der
    # zugehörigen Polterzeile; die Einheit m.R. folgt DANACH.
    # Der bisherige Parser bleibt für ältere Layouts erhalten.
    pre_amount_re = re.compile(
        r"^(?P<rm>\d+(?:[.,]\d+)?)\s+Rm\s+"
        r"(?P<fm>\d+(?:[.,]\d+)?)\s+"
        r"(?P<lat>\d{1,2}[.,]\d{4,8})\s+"
        r"(?P<lon>\d{1,3}[.,]\d{4,8})(?:\s|$)", re.I
    )
    bare_polter_re = re.compile(
        r"^(?P<liste>\d+)\s+(?P<los>\d+)\s+"
        r"(?P<polter>\d+(?:\.\d+)?)\s+"
        r"(?P<sort>[A-Za-zÄÖÜäöüß]+(?:-[A-Za-zÄÖÜäöüß0-9.]+)+)\s+"
        r"(?P<stck>\d+)\s*$"
    )
    prefixed_rows = []
    for idx in range(len(lines) - 1):
        amount_match = pre_amount_re.match(lines[idx])
        polter_match = bare_polter_re.match(lines[idx + 1])
        if not amount_match or not polter_match:
            continue
        d = polter_match.groupdict()
        amt = amount_match.groupdict()
        parts = d["sort"].split("-")
        length = None
        for token in reversed(parts):
            try:
                value = float(token)
                if 1 <= value <= 12:
                    length = value
                    break
            except ValueError:
                pass
        prefixed_rows.append({
            "liste": d["liste"], "los": d["los"], "polter": d["polter"],
            "sortiment": d["sort"], "holzart": parts[0],
            "laenge": length, "stueck": int(d["stck"]),
            "rm": n(amt["rm"]),
            "fm": round(n(amt["rm"]) / 1.5, 3),
            "lat": n(amt["lat"]), "lon": n(amt["lon"]),
        })
    if prefixed_rows:
        # Bewusst dieselbe Mengenregel und dieselbe Datensatzstruktur
        # wie im bisherigen FBG-Parser verwenden.
        result = []
        for rr in prefixed_rows:
            pnr = rr["polter"]
            note_match = re.search(rf"(?mi)^P{re.escape(str(pnr))}:\s*(.+)$", first)
            r = empty(filename)
            r.update(
                bereitstellung=nr.group(1), lieferant="FBG Isar-Lech",
                vertragsnummer=contract.group(1).strip() if contract else "",
                datum=date.group(1).strip() if date else "",
                holzliste=rr["liste"], los=rr["los"], polter_nr=pnr,
                holzart=rr["holzart"], sortiment=rr["sortiment"],
                laenge_m=rr["laenge"], stueck=rr["stueck"],
                einheit="RM / FM", lat=rr["lat"], lon=rr["lon"],
                waldort=revier.group(1).strip() if revier else "",
                bemerkung=note_match.group(1).strip() if note_match else "",
                ansprechpartner=ap.group(1).strip() if ap else "",
            )
            qty(r, rm=rr["rm"])
            result.append(r)
        return result

    raw_rows = []
    pending_gps = None

    for idx, s in enumerate(lines):
        gps_pair = gps_pair_re.match(s)
        if gps_pair:
            pending_gps = (n(gps_pair.group("lat")), n(gps_pair.group("lon")))
            continue

        m = row_re.match(s)
        if not m:
            continue

        d = m.groupdict()

        lat = n(d.get("lat"))
        lon = n(d.get("lon"))

        # GPS-Zeile direkt vor der Polterzeile.
        if (lat is None or lon is None) and pending_gps is not None:
            lat = pending_gps[0] if lat is None else lat
            lon = pending_gps[1] if lon is None else lon

        # Fallback: GPS-Zeile unmittelbar nach der Polterzeile.
        if lat is None or lon is None:
            for nxt in lines[idx + 1: idx + 5]:
                gp = gps_pair_re.match(nxt)
                if gp:
                    lat = n(gp.group("lat")) if lat is None else lat
                    lon = n(gp.group("lon")) if lon is None else lon
                    break

        pending_gps = None

        amount = n(d["menge"])
        unit = d["unit"].lower()

        # App-Regel: nur EINE Mengenbasis aus dem PDF verwenden.
        # 1,5 RM = 1 FM.
        if unit == "rm":
            rm_val = amount
            fm_val = round(float(amount) / 1.5, 3) if amount is not None else None
        else:
            fm_val = amount
            rm_val = round(float(amount) * 1.5, 3) if amount is not None else None

        sortiment = d["sort"]
        parts = sortiment.split("-")

        laenge = None
        for token in reversed(parts):
            try:
                val = float(token)
                if 1.0 <= val <= 12.0:
                    laenge = val
                    break
            except Exception:
                pass

        raw_rows.append({
            "liste": d["liste"],
            "los": d["los"],
            "polter": d["polter"],
            "sortiment": sortiment,
            "holzart": parts[0] if parts else "",
            "laenge": laenge,
            "stueck": n(d.get("stck")),
            "rm": rm_val,
            "fm": fm_val,
            "lat": lat,
            "lon": lon,
        })

    grouped = {}
    for rr in raw_rows:
        # NUR vollständig identische Polter zusammenfassen.
        key = (str(rr["liste"]), str(rr["los"]), str(rr["polter"]))

        if key not in grouped:
            grouped[key] = {
                **rr,
                "sortimente": [rr["sortiment"]],
            }
            continue

        g = grouped[key]
        g["rm"] = round(float(g.get("rm") or 0) + float(rr.get("rm") or 0), 3)
        g["fm"] = round(float(g.get("fm") or 0) + float(rr.get("fm") or 0), 3)
        # Stück nur weiterführen, wenn es im Beleg tatsächlich angegeben ist.
        # Fehlt die Stückzahl in allen Zeilen, bleibt der Wert None statt 0.
        if g.get("stueck") is None and rr.get("stueck") is None:
            g["stueck"] = None
        else:
            g["stueck"] = float(g.get("stueck") or 0) + float(rr.get("stueck") or 0)

        if rr["sortiment"] not in g["sortimente"]:
            g["sortimente"].append(rr["sortiment"])

        if g.get("lat") is None and rr.get("lat") is not None:
            g["lat"] = rr["lat"]
        if g.get("lon") is None and rr.get("lon") is not None:
            g["lon"] = rr["lon"]
        if g.get("laenge") is None and rr.get("laenge") is not None:
            g["laenge"] = rr["laenge"]

    rows = []
    for (liste, los, pnr), g in grouped.items():
        note = ""
        nm = re.search(rf"(?mi)^P{re.escape(str(pnr))}:\s*(.+)$", first)
        if nm:
            note = nm.group(1).strip()

        r = empty(filename)
        r.update(
            bereitstellung=nr.group(1),
            lieferant="FBG Isar-Lech",
            vertragsnummer=contract.group(1).strip() if contract else "",
            datum=date.group(1).strip() if date else "",
            holzliste=liste,
            los=los,
            polter_nr=pnr,
            holzart=g.get("holzart", ""),
            sortiment=" / ".join(g.get("sortimente", [])),
            laenge_m=g.get("laenge"),
            stueck=g.get("stueck"),
            einheit="RM / FM",
            lat=g.get("lat"),
            lon=g.get("lon"),
            waldort=revier.group(1).strip() if revier else "",
            bemerkung=note,
            ansprechpartner=ap.group(1).strip() if ap else ""
        )

        r["menge_rm_original"] = g.get("rm")
        r["menge_rm_aktuell"] = g.get("rm")
        r["kubatur_fm_original"] = g.get("fm")
        r["kubatur_fm_aktuell"] = g.get("fm")
        rows.append(r)

    return rows

def parse_toerring(pages, filename):
    """
    Parser für Unternehmensgruppe Toerring-Jettenbach / Fulcrum Holzverwaltung.

    Interner Bereitstellungsname bleibt eindeutig:
      64.4, Kaindl_Ndh_26_01

    Für die kurze Anzeige in "Polter bearbeiten" werden zusätzlich gespeichert:
      hab = laufende Poltererfassungs-Nr. (z. B. 1)
      los = verkürzte Losnummer ohne "Kaindl_" (z. B. Ndh_26_01)
      bemerkung enthält die originale EFm-Menge dieses Polters.

    Beispiel-Anzeige:
      Törring 64,4, Ndh_26_01 - 1.1,23.8
    """
    text = "\n".join(pages)
    if "Unternehmensgruppe Toerring-Jettenbach" not in text or "Poltererfassung" not in text:
        return []

    los = re.search(r"Losnummer\s+([^\n]+)", text)
    los_efm = re.search(r"Menge Los \[EFm\]\s+([\d.,]+)", text)
    datum = re.search(r"Datum Aufnahme\s+([^\n]+)", text)
    revier = re.search(r"Revier\s+([^\n]+)", text)
    distrikt = re.search(r"Distrikt\s+([^\n]+)", text)
    baum = re.search(r"Baumart\s+([^\n]+)", text)
    sort = re.search(r"Sortiment\s+([^\n]+)", text)
    length = re.search(r"Länge\s+([\d.,]+)\s*m", text)
    zert = re.search(r"PEFC Zertifikat Eigentümer ITJ-BY:\s*([^\n]+)", text)

    losnr = los.group(1).strip() if los else Path(filename).stem
    short_los = re.sub(r"^Kaindl_", "", losnr, flags=re.I)
    menge_los_efm_raw = los_efm.group(1).strip() if los_efm else ""
    menge_los_efm_dot = menge_los_efm_raw.replace(",", ".")

    bereitstellungsname = (
        f"{menge_los_efm_dot}, {losnr}"
        if menge_los_efm_dot
        else losnr
    )

    # Die Überschrift jeder Poltererfassung enthält:
    # Poltererfassung - <laufend>. <Polternummer>, <EFm>
    heads = list(re.finditer(
        r"Poltererfassung\s*-\s*(\d+)\.\s*(\d+),\s*([\d.,]+)",
        text,
        re.I
    ))

    rows = []
    for i, h in enumerate(heads):
        seg = text[h.start():(heads[i+1].start() if i+1 < len(heads) else len(text))]
        item_no = h.group(1)
        heading_polter = h.group(2)
        heading_efm = h.group(3).replace(",", ".")

        polter_m = re.search(r"Polternummer\s+(\d+)", seg)
        efm = re.search(r"Menge \[EFm\]\s+([\d.,]+)", seg)
        rm = re.search(r"Menge \[Rm\]\s+([\d.,]+)", seg)

        polter_nr = polter_m.group(1) if polter_m else heading_polter
        efm_original = n(efm.group(1)) if efm else n(heading_efm)
        rm_original = n(rm.group(1)) if rm else None

        r = empty(filename)
        r.update(
            bereitstellung=bereitstellungsname,
            lieferant="Unternehmensgruppe Toerring-Jettenbach",
            datum=datum.group(1).strip() if datum else "",
            holzliste=losnr,
            hab=item_no,
            los=short_los,
            polter_nr=polter_nr,
            holzart=baum.group(1).strip() if baum else "",
            sortiment=sort.group(1).strip() if sort else "",
            laenge_m=n(length.group(1)) if length else None,
            einheit="RM / FM",
            lat=None,
            lon=None,
            waldort=" / ".join(
                x.group(1).strip() for x in (revier, distrikt) if x
            ),
            lagerort="Frei Waldstraße",
            bemerkung=(
                f"Toerring_EFm_original={efm_original if efm_original is not None else heading_efm}; "
                "Keine numerischen GPS-Koordinaten im PDF."
            ),
            zertifikat=zert.group(1).strip() if zert else ""
        )

        # Mengenregel der App bleibt unverändert: RM bevorzugt, FM daraus mit Faktor 1,5.
        qty(r, rm_original, efm_original)
        rows.append(r)

    return rows

def parse_bayernatlas(pages, filename):
    text = "\n".join(pages)
    if "WBV Pfarrkirchen" not in text or "v.bayern.de/" not in text:
        return []
    owner = re.search(r"Waldbesitzer:\s*\n?(.+?)\s*\(([\d,]+)\s*rm;\s*([\d,]+)m\s*lang\)", text, re.I|re.S)
    link = re.search(r"(https://v\.bayern\.de/[A-Za-z0-9]+)", text)
    date = re.search(r"Erstellt am\s+([0-9.]+\s+[0-9:]+)", text)
    r = empty(filename)
    name = owner.group(1).strip() if owner else "Lagerort"
    r.update(
        bereitstellung=Path(filename).stem,
        lieferant="WBV Pfarrkirchen",
        datum=date.group(1).strip() if date else "",
        holzliste=name, polter_nr="1",
        sortiment="3 m", laenge_m=n(owner.group(3)) if owner else None,
        einheit="Rm", lagerort=name,
        bemerkung="Lagerort ist in der PDF-Karte markiert; keine numerischen GPS-Koordinaten sind im PDF-Text enthalten.",
        map_link=link.group(1) if link else ""
    )
    qty(r, n(owner.group(2)) if owner else None, None)
    return [r]


def extract_fraechter_from_filename(filename):
    """
    Frächter aus dem Dateinamen ableiten.

    Unterstützt auch automatisch erzeugte Kopie-Suffixe wie:
      "... Hunglinger (1).pdf" -> Hunglinger
      "... Hunglinger (2).pdf" -> Hunglinger
    """
    stem = Path(filename).stem.strip()
    stem = re.sub(r"\s+", " ", stem)

    # Windows/Browser-Kopie-Suffix am Dateiende entfernen.
    # z. B. "Hunglinger (1)" -> "Hunglinger"
    stem = re.sub(r"\s*\(\d+\)\s*$", "", stem).strip()

    # Name nach dem letzten Leerzeichen:
    # Kunde_26-0182 Astner -> Astner
    # Lieferschein_... Hunglinger -> Hunglinger
    m = re.search(r"\s+([A-Za-zÄÖÜäöüß][A-Za-zÄÖÜäöüß&.'-]*)$", stem)
    if m:
        carrier = m.group(1).strip()
        if carrier:
            return carrier

    # Name nach letztem Bindestrich:
    # ...-Soller / ...-Ammer / ...-G&H
    m = re.search(r"-([A-Za-zÄÖÜäöüß][A-Za-zÄÖÜäöüß&.'-]*)$", stem)
    if m:
        carrier = m.group(1).strip()
        if carrier:
            return carrier

    # Name nach letztem Unterstrich:
    # 26-BE2-172-1_Soller -> Soller
    # "Kaindl" ist der Käufer, kein Frächter, und wird daher ignoriert.
    m = re.search(r"_([A-Za-zÄÖÜäöüß][A-Za-zÄÖÜäöüß&.'-]*)$", stem)
    if m:
        carrier = m.group(1).strip()
        if carrier and carrier.casefold() != "kaindl":
            return carrier

    return ""

# ============================================================
# KOORDINATEN-PLAUSIBILITÄT
# ============================================================
# Arbeitsgebiet (Bayern / Österreich mit großzügigem Rand).
# Manche Lieferanten schreiben X = Längengrad / Y = Breitengrad, andere
# umgekehrt – teils sogar derselbe Lieferant in verschiedenen Belegen.
# Statt jedem Parser eine feste Reihenfolge vorzuschreiben, wird jedes
# Koordinatenpaar zentral geprüft und bei Bedarf getauscht.
LAT_RANGE = (45.0, 56.0)
LON_RANGE = (5.0, 18.0)


def _in_range(value, rng):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and rng[0] <= v <= rng[1]


def koordinaten_vertauscht(lat, lon):
    """True, wenn Breiten- und Längengrad offensichtlich vertauscht sind."""
    return (
        not (_in_range(lat, LAT_RANGE) and _in_range(lon, LON_RANGE))
        and _in_range(lat, LON_RANGE)
        and _in_range(lon, LAT_RANGE)
    )


def korrigiere_koordinaten(lat, lon):
    """Gibt (lat, lon) zurück – vertauschte Werte werden automatisch getauscht."""
    if lat is None or lon is None:
        return lat, lon
    if koordinaten_vertauscht(lat, lon):
        return float(lon), float(lat)
    return lat, lon


def koordinaten_plausibel(lat, lon):
    return _in_range(lat, LAT_RANGE) and _in_range(lon, LON_RANGE)


PARSERS = [
    ("WBV Wasserburg", parse_wbv_wasserburg),
    ("München / Stadtwerke", parse_muenchen),
    ("WBV Ebersberg-München/Ost", parse_wbv_ebersberg),
    ("WBV Traunstein", parse_wbv_traunstein),
    ("WBV Reisbach", parse_wbv_reisbach),
    ("WBV Altötting-Burghausen", parse_wbv_altoetting),
    ("FBG Isar-Lech", parse_fbg_isar_lech),
    ("Toerring-Jettenbach", parse_toerring),
    ("WBV Pfarrkirchen / BayernAtlas", parse_bayernatlas),
]

def parse_pdf_bytes(data, filename, pages=None):
    pages = pages_from_bytes(data) if pages is None else list(pages)
    attempts = []
    best = []
    best_name = ""
    for name, parser in PARSERS:
        try:
            rows = parser(pages, filename)
            attempts.append((name, len(rows), ""))
            if len(rows) > len(best):
                best = rows
                best_name = name
        except Exception as e:
            attempts.append((name, 0, str(e)))
    fraechter = extract_fraechter_from_filename(filename)
    for row in best:
        if not str(row.get("fraechter", "") or "").strip():
            row["fraechter"] = fraechter or "Nicht angegeben"
        # Vertauschte Koordinaten (Pin in Afrika) automatisch richtigstellen.
        row["lat"], row["lon"] = korrigiere_koordinaten(row.get("lat"), row.get("lon"))
    return best, best_name, attempts




def pruefe_pdf_vollstaendigkeit(data, filename, rows, fmt, pages=None):
    """Unabhängiger Positionsabgleich VOR dem Speichern.

    Für jedes unterstützte Format werden sichtbare Positionskennungen
    aus dem PDF mit den tatsächlich erzeugten Datensätzen verglichen.
    Unbekannte Layouts erhalten ausdrücklich KEINE grüne Vollständigkeitsmeldung.
    """
    pages = pages_from_bytes(data) if pages is None else list(pages)
    text = "\n".join(pages)
    first = pages[0] if pages else ""
    expected = set()
    found = set()
    mode = "unknown"

    if fmt == "WBV Wasserburg":
        expected = set(re.findall(r"(?m)^\s*(\d{6,9}/\d+/\d+)\b", text))
        found = {"/".join(str(r.get(k) or "") for k in ("holzliste", "los", "polter_nr")) for r in rows}
        mode = "positions"
    elif fmt == "FBG Isar-Lech":
        # FBG: eine Position kann mehrfach als Sortiment vorkommen; der
        # gespeicherte Datensatz wird nach Liste/Los/Polter gruppiert.
        expected = set()
        for line in first.splitlines():
            m = re.match(r"^\s*(\d{5,8})\s+(\d{1,5})\s+(\d+(?:\.\d+)?)\s+([A-Za-zÄÖÜäöüß]+(?:-[A-Za-zÄÖÜäöüß0-9.]+)+)\b",line)
            if m:
                expected.add("/".join(m.group(i) for i in (1,2,3)))
        found = {"/".join(str(r.get(k) or "") for k in ("holzliste", "los", "polter_nr")) for r in rows}
        mode = "positions"
    elif fmt == "WBV Reisbach":
        # Nur Seite 1 zählt: die Folgeseite zeigt dieselben Polter nochmals.
        expected = set()
        for line in first.splitlines():
            m = re.match(r"^\s*(\d{5,9})\s+(\d+)\s+(\d+)\s+[A-Za-zÄÖÜäöüß]{1,4}\s+", line)
            if m:
                expected.add("/".join(m.group(i) for i in (1, 2, 3)))
        found = {"/".join(str(r.get(k) or "") for k in ("holzliste", "los", "polter_nr")) for r in rows}
        mode = "positions"
    elif fmt == "WBV Traunstein":
        expected = {m.group(1) for line in first.splitlines() if (m:=re.match(r"^\s*(\d{3,7})\s+\d{3,7}\s+[A-Za-zÄÖÜäöüß]{1,4}\s+",line))}
        found = {str(r.get("polter_nr") or "") for r in rows}
        mode = "positions"
    elif fmt == "WBV Ebersberg-München/Ost":
        # Bei manchen Ebersberg-PDFs fehlt die PNr.-Spalte vollständig;
        # die Kombination Liste/Los ist dann die unabhängige Position.
        expected = set()
        for line in first.splitlines():
            m = re.match(r"^\s*(\d{3,9})\s+(\d+)\s+(?:\d+\s+)?[A-Za-zÄÖÜäöüß]{1,4}\s+",line)
            if m:
                expected.add(f"{m.group(1)}/{m.group(2)}")
        found = {f'{r.get("holzliste")}/{r.get("los") or r.get("polter_nr")}' for r in rows}
        mode = "positions"
    elif fmt in ("WBV Altötting-Burghausen", "München / Stadtwerke"):
        expected = set()
        for line in first.splitlines():
            m = re.match(r"^\s*(\d{4,9})\s+(\d+)\s+(\d+)\s+[A-Za-zÄÖÜäöüß]{1,4}\s+",line)
            if m:
                expected.add("/".join(m.group(i) for i in (1,2,3)))
        found = {"/".join(str(r.get(k) or "") for k in ("holzliste", "los", "polter_nr")) for r in rows}
        mode = "positions"
    elif fmt == "Toerring-Jettenbach":
        expected = {f"{m.group(1)}/{m.group(2)}" for m in re.finditer(r"Poltererfassung\s*-\s*(\d+)\.\s*(\d+),",text,re.I)}
        found = {f'{r.get("hab")}/{r.get("polter_nr")}' for r in rows}
        mode = "positions"
    elif fmt == "WBV Pfarrkirchen / BayernAtlas":
        expected = {"1"} if "Waldbesitzer:" in text else set()
        found = {str(r.get("polter_nr") or "") for r in rows}
        mode = "positions"

    if not rows:
        return {"state":"error", "expected":len(expected),"found":0,
                "message":"Keine Polter erkannt – nichts gespeichert."}
    if mode != "positions" or not expected:
        return {"state":"unverified", "expected":len(expected),"found":len(rows),
                "message":"Vollständigkeit dieses PDF-Layouts nicht sicher prüfbar."}
    missing = expected - found
    unexpected = found - expected
    if missing or unexpected:
        detail = "; ".join(filter(None, [
            "Fehlende Positionen: " + ", ".join(sorted(missing)[:12]) if missing else "",
            "Unklare Positionen: " + ", ".join(sorted(unexpected)[:12]) if unexpected else ""
        ]))
        return {"state":"partial", "expected":len(expected),"found":len(found),
                "message":f"Nur {len(found)} von {len(expected)} Positionen erkannt. {detail}"}
    return {"state":"complete", "expected":len(expected),"found":len(found),
            "message":f"Vollständigkeitsprüfung bestanden: {len(found)} von {len(expected)} Positionen."}

# ================= APP =================

import sqlite3

import folium
from branca.element import MacroElement
from jinja2 import Template
import pandas as pd
import streamlit as st
from streamlit_folium import st_folium

try:
    import extra_streamlit_components as stx
    from cryptography.fernet import Fernet
except Exception:
    stx = None
    Fernet = None

try:
    from supabase import create_client
except Exception:
    create_client = None

APP_DIR = Path(__file__).parent
DB_PATH = APP_DIR / "polter.db"

st.set_page_config(page_title="Digitaler Hoizplotz", page_icon="🪵", layout="wide")

st.markdown("""
<style>
/* ==========================================================
   FORST-DESIGN
   Ruhig, robust und professionell:
   Tannengrün + Moosgrün + warme Holz-/Sandtöne
   ========================================================== */

:root {
    --forest-900: #173426;
    --forest-800: #214735;
    --forest-700: #2f5a43;
    --moss-500: #708b61;
    --moss-100: #e8eee5;
    --wood-500: #9a7550;
    --sand-100: #f4f1e9;
    --paper: #fbfcf9;
    --ink: #1f2d25;
    --muted: #6b776f;
    --line: rgba(36, 73, 53, .14);
}

/* Hauptfläche */
.stApp {
    background:
        linear-gradient(rgba(251,252,249,.965), rgba(251,252,249,.965)),
        repeating-linear-gradient(
            90deg,
            rgba(47,90,67,.018) 0px,
            rgba(47,90,67,.018) 1px,
            transparent 1px,
            transparent 32px
        );
    color: var(--ink);
}

/* Überschriften */
h1, h2, h3 {
    color: var(--forest-900);
    letter-spacing: -0.025em;
}
h1 {
    font-weight: 760 !important;
}
h2, h3 {
    font-weight: 700 !important;
}

/* Sidebar */
section[data-testid="stSidebar"] {
    background:
        linear-gradient(180deg, #edf2eb 0%, #f5f6f0 48%, #eee9df 100%);
    border-right: 1px solid var(--line);
}
section[data-testid="stSidebar"] > div {
    padding-top: 1rem;
}
section[data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"] {
    background: rgba(255,255,255,.76);
    border: 1px solid var(--line);
    border-radius: 12px;
    box-shadow: 0 3px 12px rgba(23,52,38,.035);
}
section[data-testid="stSidebar"] .stMultiSelect [data-baseweb="select"] > div,
section[data-testid="stSidebar"] .stTextInput input {
    border-radius: 9px;
    border-color: rgba(47,90,67,.18);
}
section[data-testid="stSidebar"] .stButton > button {
    width: 100%;
}

/* Buttons: Forstgrün, nicht knallig */
.stButton > button[kind="primary"],
button[data-testid="stBaseButton-primary"] {
    background: var(--forest-700) !important;
    border-color: var(--forest-700) !important;
    color: white !important;
    border-radius: 9px !important;
}
.stButton > button {
    border-radius: 9px !important;
    font-weight: 650 !important;
}
.stButton > button:hover {
    border-color: var(--forest-700) !important;
}

/* Eingabefelder */
.stTextInput input,
.stNumberInput input,
.stTextArea textarea,
div[data-baseweb="select"] > div {
    border-radius: 9px !important;
}

/* Kennzahlen wie kleine Bestandskarten */
div[data-testid="stMetric"] {
    background: rgba(255,255,255,.78);
    border: 1px solid var(--line);
    border-left: 4px solid var(--moss-500);
    border-radius: 11px;
    padding: .72rem .85rem;
    box-shadow: 0 2px 8px rgba(23,52,38,.025);
}
div[data-testid="stMetricLabel"] {
    color: var(--muted);
}
div[data-testid="stMetricValue"] {
    color: var(--forest-900);
}

/* Tabellen / Dataframes */
div[data-testid="stDataFrame"] {
    border: 1px solid var(--line);
    border-radius: 11px;
    overflow: hidden;
}

/* Expander */
details {
    border-radius: 10px !important;
}

/* Tabs */
button[data-baseweb="tab"] {
    font-weight: 650;
}

/* Sidebar Branding */
.filter-kicker {
    display: inline-block;
    font-size: .72rem;
    font-weight: 800;
    color: #f7f5ee;
    background: var(--forest-800);
    text-transform: uppercase;
    letter-spacing: .11em;
    padding: .3rem .52rem;
    border-radius: 6px;
    margin-bottom: .55rem;
}
.filter-title {
    font-size: 1.42rem;
    font-weight: 780;
    color: var(--forest-900);
    line-height: 1.1;
    margin-bottom: .15rem;
}
.filter-subtitle {
    color: var(--muted);
    font-size: .84rem;
    line-height: 1.35;
    margin-bottom: .8rem;
}
.filter-summary {
    background: var(--moss-100);
    color: var(--forest-800);
    border: 1px solid rgba(47,90,67,.16);
    border-left: 4px solid var(--moss-500);
    border-radius: 9px;
    padding: .58rem .72rem;
    font-size: .84rem;
    font-weight: 600;
    margin: .4rem 0 .7rem 0;
}

/* Kleine Forst-Kopfleiste */
.forest-header {
    display: flex;
    align-items: center;
    gap: .8rem;
    background: linear-gradient(105deg, #173426 0%, #2f5a43 72%, #607a56 100%);
    color: white;
    padding: .9rem 1.1rem;
    border-radius: 13px;
    margin: .1rem 0 1rem 0;
    box-shadow: 0 4px 14px rgba(23,52,38,.10);
}
.forest-header-icon {
    font-size: 1.65rem;
    line-height: 1;
}
.forest-header-title {
    font-size: 1.03rem;
    font-weight: 750;
    letter-spacing: .01em;
}
.forest-header-sub {
    font-size: .78rem;
    opacity: .80;
    margin-top: .08rem;
}

/* Kompakte Dropdowns statt Chip-Wolken */
section[data-testid="stSidebar"] div[data-baseweb="select"] > div {
    min-height: 42px !important;
    background: rgba(255,255,255,.92) !important;
    border: 1px solid rgba(47,90,67,.17) !important;
    box-shadow: none !important;
}
section[data-testid="stSidebar"] div[data-baseweb="select"] > div:hover {
    border-color: rgba(47,90,67,.35) !important;
}
section[data-testid="stSidebar"] label {
    color: #31483a !important;
    font-weight: 600 !important;
}

/* Listen: dieselbe grüne Forstlinie wie im Rest der App */
div[data-testid="stDataFrame"] {
    border: 1px solid rgba(49,92,70,.15) !important;
    border-top: 3px solid #315C46 !important;
    border-radius: 10px !important;
    overflow: hidden;
    box-shadow: 0 2px 8px rgba(23,52,38,.025);
}

/* Polter bearbeiten: dezente grüne Eingabefelder */
div[data-testid="stNumberInput"] input,
div[data-testid="stTextInput"] input,
div[data-testid="stTextArea"] textarea {
    background: #F3F7F1 !important;
    border: 1px solid rgba(49,92,70,.18) !important;
    color: #20382A !important;
}
div[data-testid="stNumberInput"] input:focus,
div[data-testid="stTextInput"] input:focus,
div[data-testid="stTextArea"] textarea:focus {
    border-color: #6F8A72 !important;
    box-shadow: 0 0 0 1px rgba(49,92,70,.12) !important;
}
div[data-testid="stNumberInput"] button {
    background: #E8F0E5 !important;
    color: #315C46 !important;
    border-color: rgba(49,92,70,.12) !important;
}

/* Polter auswählen: identische dezente Forst-Optik wie die Eingabefelder */
div[data-testid="stSelectbox"] div[data-baseweb="select"] > div {
    background: #F3F7F1 !important;
    border: 1px solid rgba(49,92,70,.18) !important;
    color: #20382A !important;
    border-radius: 9px !important;
}
div[data-testid="stSelectbox"] div[data-baseweb="select"] > div:hover {
    border-color: #6F8A72 !important;
}
div[data-testid="stSelectbox"] div[data-baseweb="select"] > div:focus-within {
    border-color: #6F8A72 !important;
    box-shadow: 0 0 0 1px rgba(49,92,70,.12) !important;
}

/* 4. Bereitstellungen – optisch wie die übrigen Tabellenüberschriften */
div[data-testid="stExpander"]:has(.bereitstellungen-marker) {
    border: 1px solid rgba(49,92,70,.15) !important;
    border-top: 3px solid #315C46 !important;
    border-radius: 10px !important;
    background: #FAFCF8 !important;
    box-shadow: 0 2px 8px rgba(23,52,38,.025);
    overflow: hidden;
}
div[data-testid="stExpander"]:has(.bereitstellungen-marker) summary {
    min-height: 58px !important;
    padding: .75rem 1rem !important;
}
div[data-testid="stExpander"]:has(.bereitstellungen-marker) summary p {
    color: #173426 !important;
    font-size: 1.5rem !important;
    line-height: 1.25 !important;
    font-weight: 700 !important;
    letter-spacing: -0.025em !important;
}
div[data-testid="stExpander"]:has(.bereitstellungen-marker) summary svg {
    color: #315C46 !important;
}

/* Private Bauernpartie – Dialog im bestehenden Forststil */
div[role="dialog"] {
    border-radius: 14px !important;
}
div[role="dialog"] div[data-testid="stTextInput"] input,
div[role="dialog"] div[data-testid="stNumberInput"] input,
div[role="dialog"] div[data-testid="stTextArea"] textarea {
    background: #F3F7F1 !important;
    border-color: rgba(49,92,70,.20) !important;
}

/* Backup-Schaltfläche rechts oben */
button[kind="secondary"]:has(div p:nth-child(1)) {
    border-radius: 10px;
}
</style>
""", unsafe_allow_html=True)

FIELDS = [
    "quelle_datei","bereitstellung","lieferant","fraechter","vertragsnummer","datum","holzliste",
    "hab","los","polter_nr","holzart","sortiment","laenge_m","stueck",
    "menge_rm_original","menge_rm_aktuell","kubatur_fm_original","kubatur_fm_aktuell",
    "einheit","lat","lon","waldort","lagerort","bemerkung","ansprechpartner",
    "zertifikat","status","interne_notiz","map_link","importiert_am","geaendert_am"
]

class PolterDivIcon(MacroElement):
    """
    Eigener Kartenpin, der sein setIcon selbst mitbringt.

    Hintergrund: Ab folium 0.20 erzeugt folium.DivIcon den Befehl
    "marker.setIcon(...)" in einem separaten Element, das streamlit-folium
    nicht mehr an die Karte überträgt. Ergebnis: Statt der eigenen Holzstapel-
    Pins erscheinen nur die blauen Standard-Marker. Dieses Element funktioniert
    mit alten und neuen folium-Versionen gleich.
    """
    _template = Template("""
        {% macro script(this, kwargs) %}
            {{ this._parent.get_name() }}.setIcon(L.divIcon({{ this.options|tojson }}));
        {% endmacro %}
    """)

    def __init__(self, html, icon_size, icon_anchor, class_name="polter-div-icon"):
        super().__init__()
        self._name = "PolterDivIcon"
        self.options = {
            "html": html,
            "iconSize": [int(icon_size[0]), int(icon_size[1])],
            "iconAnchor": [int(icon_anchor[0]), int(icon_anchor[1])],
            "className": class_name,
        }


def polter_marker(location, icon_html, icon_size, icon_anchor, tooltip=None, popup=None):
    """folium.Marker mit eigenem Pin (versionsunabhängig)."""
    kwargs = {}
    if tooltip is not None:
        kwargs["tooltip"] = tooltip
    if popup is not None:
        kwargs["popup"] = popup
    marker = folium.Marker(location=location, **kwargs)
    marker.add_child(PolterDivIcon(icon_html, icon_size, icon_anchor))
    return marker


def secret(name):
    try:
        return st.secrets.get(name, "")
    except Exception:
        return ""

def auth_cloud():
    """Supabase-Client für Anmeldung UND Datenzugriff mit RLS (Publishable Key)."""
    url = secret("SUPABASE_URL")
    key = secret("SUPABASE_PUBLISHABLE_KEY") or secret("SUPABASE_ANON_KEY")
    if create_client and url and key:
        return create_client(url, key)
    return None


def get_session_client():
    """
    Genau EIN Supabase-Client pro Browser-Sitzung.

    Früher wurde bei jedem Klick (jedem Streamlit-Rerun) ein neuer Client
    erzeugt und die Sitzung neu gesetzt. Jetzt lebt der Client im
    Session-State. Bewusst NICHT st.cache_resource: das würde die Anmeldung
    zwischen verschiedenen Benutzern teilen.
    """
    if "_sb_client" not in st.session_state:
        st.session_state["_sb_client"] = auth_cloud()
    return st.session_state["_sb_client"]


# WICHTIG: Ein gemeinsamer Supabase-Client für Auth und Datenzugriff.
# Nach sign_in_with_password / set_session trägt dieser Client das JWT des
# angemeldeten Benutzers. Dadurch greifen die RLS-Policies in Supabase.
# Der SUPABASE_SECRET_KEY wird für den normalen App-Betrieb NICHT verwendet.
AUTH_SB = get_session_client()
SB = AUTH_SB

# Dauerhafte Anmeldung im Browser.
# Gespeichert wird ausschließlich der verschlüsselte Supabase-Refresh-Token.
COOKIE_PASSWORD = secret("COOKIE_PASSWORD")
AUTH_COOKIE_NAME = "polter_zentrale_session_v3"
AUTH_COOKIES = stx.CookieManager(key="polter_cookie_manager_v3") if stx else None

def _cookie_cipher():
    if not COOKIE_PASSWORD or Fernet is None:
        return None
    key = base64.urlsafe_b64encode(hashlib.sha256(COOKIE_PASSWORD.encode("utf-8")).digest())
    return Fernet(key)

def _encrypt_refresh_token(token):
    cipher = _cookie_cipher()
    if not cipher or not token:
        return ""
    return cipher.encrypt(token.encode("utf-8")).decode("utf-8")

def _decrypt_refresh_token(value):
    cipher = _cookie_cipher()
    if not cipher or not value:
        return ""
    try:
        return cipher.decrypt(value.encode("utf-8")).decode("utf-8")
    except Exception:
        return ""

def save_auth_cookie(refresh_token):
    if not AUTH_COOKIES or not refresh_token:
        return
    if st.session_state.get("_cookie_saved_refresh_token") == refresh_token:
        return
    encrypted = _encrypt_refresh_token(refresh_token)
    if encrypted:
        AUTH_COOKIES.set(
            AUTH_COOKIE_NAME,
            encrypted,
            expires_at=datetime.now() + timedelta(days=180),
            key="set_polter_auth_cookie",
        )
        st.session_state["_cookie_saved_refresh_token"] = refresh_token

def clear_auth_cookie():
    st.session_state.pop("_cookie_saved_refresh_token", None)
    if not AUTH_COOKIES:
        return
    try:
        AUTH_COOKIES.delete(AUTH_COOKIE_NAME, key="delete_polter_auth_cookie")
    except Exception:
        pass

def current_user_id():
    return st.session_state.get("auth_user_id", "")

def current_user_email():
    return st.session_state.get("auth_user_email", "")

def _store_auth_response(res, persist_cookie=True):
    session = getattr(res, "session", None)
    user = getattr(res, "user", None)
    if not session or not user:
        return False
    st.session_state["auth_access_token"] = session.access_token
    st.session_state["auth_refresh_token"] = session.refresh_token
    st.session_state["auth_user_id"] = str(user.id)
    st.session_state["auth_user_email"] = str(user.email or "")
    st.session_state["auth_expires_at"] = _token_expiry(session)
    if persist_cookie:
        save_auth_cookie(session.refresh_token)
    return True


def _token_expiry(session):
    """Ablaufzeit (Unix-Sekunden) des Access-Tokens ermitteln."""
    exp = getattr(session, "expires_at", None)
    if exp:
        try:
            return int(exp)
        except Exception:
            pass
    # Fallback: "exp" direkt aus dem JWT lesen.
    try:
        payload = session.access_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
    except Exception:
        return 0


def restore_auth_session():
    """Stellt die Supabase-Sitzung aus Session-State oder dauerhaftem Browser-Cookie wieder her."""
    if not AUTH_SB:
        return False

    access = st.session_state.get("auth_access_token", "")
    refresh = st.session_state.get("auth_refresh_token", "")

    # Schnellweg: Der Client dieser Sitzung trägt bereits ein gültiges Token.
    # Dann ist KEIN Netzwerkaufruf nötig – das spart bei jedem Klick Zeit.
    expires_at = int(st.session_state.get("auth_expires_at") or 0)
    if access and refresh and current_user_id() and expires_at - 90 > time.time():
        return True

    # Token läuft bald ab oder Client ist neu: Sitzung erneuern.
    if access and refresh:
        try:
            if expires_at and expires_at - 90 <= time.time():
                res = AUTH_SB.auth.refresh_session(refresh)
            else:
                res = AUTH_SB.auth.set_session(access, refresh)
            if _store_auth_response(res, persist_cookie=True):
                return True
        except Exception:
            log.info("Sitzung konnte nicht erneuert werden – versuche Cookie.", exc_info=True)

    # Nach Browser/App-Schließen ist session_state leer. Dann reicht der
    # langlebige Refresh-Token aus dem Browser-Cookie.
    if AUTH_COOKIES:
        try:
            encrypted = AUTH_COOKIES.get(AUTH_COOKIE_NAME)
        except Exception:
            encrypted = None
        refresh = _decrypt_refresh_token(encrypted)
        if refresh:
            try:
                res = AUTH_SB.auth.refresh_session(refresh)
                return _store_auth_response(res, persist_cookie=True)
            except Exception:
                clear_auth_cookie()

    for k in ["auth_access_token", "auth_refresh_token", "auth_user_id", "auth_user_email", "auth_expires_at"]:
        st.session_state.pop(k, None)
    return False

def sign_out_user():
    if AUTH_SB:
        try:
            AUTH_SB.auth.sign_out()
        except Exception:
            pass
    for k in ["auth_access_token", "auth_refresh_token", "auth_user_id", "auth_user_email", "auth_expires_at"]:
        st.session_state.pop(k, None)
    clear_auth_cookie()


@st.cache_resource(show_spinner=False)
def local_db():
    """Lokale SQLite-Datenbank – einmal pro Serverprozess statt bei jedem Klick öffnen."""
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.execute("""
    CREATE TABLE IF NOT EXISTS polter (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        quelle_datei TEXT, bereitstellung TEXT, lieferant TEXT, fraechter TEXT, vertragsnummer TEXT,
        datum TEXT, holzliste TEXT, hab TEXT, los TEXT, polter_nr TEXT,
        holzart TEXT, sortiment TEXT, laenge_m REAL, stueck REAL,
        menge_rm_original REAL, menge_rm_aktuell REAL,
        kubatur_fm_original REAL, kubatur_fm_aktuell REAL,
        einheit TEXT, lat REAL, lon REAL, waldort TEXT, lagerort TEXT,
        bemerkung TEXT, ansprechpartner TEXT, zertifikat TEXT,
        status TEXT DEFAULT 'Offen', interne_notiz TEXT DEFAULT '',
        map_link TEXT DEFAULT '', importiert_am TEXT, geaendert_am TEXT
    )
    """)
    con.execute("""
    CREATE TABLE IF NOT EXISTS warenbelege (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        beleg_key TEXT UNIQUE,
        belegnummer TEXT,
        fraechter TEXT,
        belegdatum TEXT,
        belegtext TEXT,
        verbucht_am TEXT
    )
    """)
    con.execute("""
    CREATE TABLE IF NOT EXISTS abfuhren (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        polter_id INTEGER NOT NULL,
        abgefahren_rm REAL NOT NULL,
        abgefahren_fm REAL NOT NULL,
        rest_rm REAL,
        rest_fm REAL,
        gebucht_am TEXT NOT NULL
    )
    """)
    con.execute(
        "CREATE TABLE IF NOT EXISTS lieferantenfarben "
        "(lieferant TEXT PRIMARY KEY, farbe TEXT NOT NULL UNIQUE)"
    )
    cols = {row[1] for row in con.execute("PRAGMA table_info(polter)").fetchall()}
    if "fraechter" not in cols:
        con.execute("ALTER TABLE polter ADD COLUMN fraechter TEXT DEFAULT ''")
    con.commit()
    return con

CON = local_db() if SB is None else None


# ============================================================
# DATEN-CACHE
# ============================================================
# Früher wurde bei Supabase bei JEDEM Aufruf von df_all() die komplette
# Poltertabelle seitenweise übers Netz geladen – oft mehrmals pro Klick.
# Jetzt wird einmal geladen und zwischengespeichert. Nach jedem Schreibvorgang
# wird eine Versionsnummer pro Benutzer erhöht; dadurch laden ALLE offenen
# Sitzungen dieses Benutzers beim nächsten Klick automatisch frische Daten.
DATA_TTL_SECONDS = 60


@st.cache_resource(show_spinner=False)
def _data_versions():
    """Prozessweiter Zähler {user_id: version} – geteilt von allen Sitzungen."""
    return {}


def _cache_uid():
    return str(current_user_id() or "") if SB else "local"


def data_version():
    return _data_versions().get(_cache_uid(), 0)


def bump_data_version():
    """Nach jedem Schreiben aufrufen: Cache dieses Benutzers wird ungültig."""
    versions = _data_versions()
    uid = _cache_uid()
    versions[uid] = versions.get(uid, 0) + 1


def _fetch_all_pages(query_factory, page_size=1000):
    """Benutzerspezifische Abfragen vollständig laden, ohne API-Zeilenlimit."""
    result = []
    offset = 0
    while True:
        batch = query_factory().range(offset, offset + page_size - 1).execute().data or []
        if not batch:
            return result
        result.extend(batch)
        offset += len(batch)
        if len(batch) < page_size:
            return result


@st.cache_data(ttl=DATA_TTL_SECONDS, show_spinner=False)
def _load_polter(uid, version):
    if SB:
        data = _fetch_all_pages(
            lambda: SB.table("polter").select("*").eq("user_id", uid).order("id", desc=True)
        )
        df = pd.DataFrame(data) if data else pd.DataFrame(columns=["id"] + FIELDS)
    else:
        df = pd.read_sql_query("SELECT * FROM polter ORDER BY id DESC", CON)
    for c in ["lieferant","fraechter","holzart","status","map_link","interne_notiz","quelle_datei"]:
        if c not in df:
            df[c] = ""
    for c in ["menge_rm_original","menge_rm_aktuell","kubatur_fm_original",
              "kubatur_fm_aktuell","lat","lon","laenge_m","stueck"]:
        if c in df:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def df_all():
    # st.cache_data liefert automatisch eine eigene Kopie zurück.
    return _load_polter(_cache_uid(), data_version())


@st.cache_data(ttl=DATA_TTL_SECONDS, show_spinner=False)
def _load_abfuhren(uid, version, pid, limit):
    cols = ["id","polter_id","abgefahren_rm","abgefahren_fm","rest_rm","rest_fm","gebucht_am"]
    if SB:
        def query():
            q = (SB.table("abfuhren").select("*").eq("user_id", uid)
                 .order("gebucht_am", desc=True).order("id", desc=True))
            return q.eq("polter_id", int(pid)) if pid is not None else q
        if limit is not None:
            data = query().limit(int(limit)).execute().data or []
        else:
            data = _fetch_all_pages(query)
        return pd.DataFrame(data) if data else pd.DataFrame(columns=cols)

    sql = "SELECT * FROM abfuhren"
    params = ()
    if pid is not None:
        sql += " WHERE polter_id=?"
        params = (int(pid),)
    sql += " ORDER BY gebucht_am DESC, id DESC"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return pd.read_sql_query(sql, CON, params=params)


def df_abfuhren(pid=None, limit=None):
    """Abfuhrhistorie laden (zwischengespeichert)."""
    return _load_abfuhren(
        _cache_uid(), data_version(),
        None if pid is None else int(pid),
        None if limit is None else int(limit)
    )


# Dauerhafte, pro Benutzer eindeutige Lieferantenfarben.
# Die Farben werden in Supabase (mit RLS) bzw. lokal in SQLite gespeichert.
def _color_for(seed, attempt):
    """Gedämpfte Wald-, Salbei-, Oliv-, Schiefer-, Erd- und Taupetöne."""
    import colorsys
    families = (
        (112, 148),  # Waldgrün / Salbei
        (75, 108),   # Oliv / Moos
        (155, 194),  # gedecktes Petrol
        (27, 48),    # Erde / Ocker
        (10, 24),    # gedämpftes Terrakotta
        (202, 226),  # Schieferblau
        (250, 278),  # Taupe / Pflaumengrau
    )
    family = (seed + attempt) % len(families)
    lo, hi = families[family]
    # Goldener-Winkel-Verteilung verhindert identische Farben.
    fraction = ((seed % 100000) / 100000 + attempt * 0.618033988749895) % 1
    hue = (lo + (hi - lo) * fraction) / 360
    saturation = 0.24 + ((seed // 31 + attempt * 7) % 16) / 100
    lightness = 0.34 + ((seed // 79 + attempt * 11) % 19) / 100
    rgb = colorsys.hls_to_rgb(hue, lightness, saturation)
    return "#" + "".join(f"{round(c * 255):02X}" for c in rgb)


def _read_supplier_colors(uid):
    if SB:
        rows = _fetch_all_pages(
            lambda: SB.table("lieferantenfarben").select("lieferant,farbe").eq("user_id", uid).order("lieferant")
        )
    else:
        rows = [{"lieferant": a, "farbe": b}
                for a, b in CON.execute("SELECT lieferant,farbe FROM lieferantenfarben").fetchall()]
    return {str(x["lieferant"]): str(x["farbe"]) for x in rows}


def fixed_supplier_colors(names):
    """
    Dauerhafte, einzigartige Farben in der gedeckten Hoizplotz-Naturpalette.

    Die Zuordnung wird einmal pro Sitzung aus der Datenbank gelesen und dann
    im Session-State gehalten (früher: bei jedem Klick eine Datenbankabfrage).
    """
    names = sorted({str(x).strip() for x in names if str(x).strip()}, key=str.casefold)
    if not names:
        return {}

    uid = _cache_uid()
    state_key = f"_supplier_colors_{uid}"
    mapping = st.session_state.get(state_key)
    if mapping is None:
        try:
            mapping = _read_supplier_colors(uid)
        except Exception:
            log.exception("Lieferantenfarben konnten nicht gelesen werden")
            st.error(
                "Die Lieferantenfarben-Tabelle ist nicht eingerichtet. "
                "Bitte die beigefügte SQL-Datei in Supabase ausführen."
            )
            st.stop()
        st.session_state[state_key] = mapping

    missing = [name for name in names if name not in mapping]
    for name in missing:
        seed = int.from_bytes(hashlib.sha256(name.casefold().encode("utf-8")).digest()[:8], "big")
        color = None
        # Bis zu 3 Versuche: Eine andere Sitzung könnte inzwischen dieselbe
        # Farbe oder denselben Lieferanten gespeichert haben.
        for _retry in range(3):
            used = set(mapping.values())
            for attempt in range(100000):
                candidate = _color_for(seed, attempt)
                if candidate not in used:
                    break
            else:
                raise RuntimeError("Keine eindeutige Lieferantenfarbe verfügbar.")
            try:
                if SB:
                    SB.table("lieferantenfarben").insert({
                        "user_id": uid, "lieferant": name, "farbe": candidate
                    }).execute()
                else:
                    CON.execute("INSERT INTO lieferantenfarben(lieferant,farbe) VALUES (?,?)", (name, candidate))
                    CON.commit()
                color = candidate
                break
            except Exception:
                # Aktuellen Stand neu lesen und erneut versuchen.
                try:
                    mapping.update(_read_supplier_colors(uid))
                except Exception:
                    log.exception("Lieferantenfarben konnten nicht neu gelesen werden")
                if name in mapping:
                    color = mapping[name]
                    break
        if color is None:
            # Notfall: Farbe nur für diese Sitzung verwenden, App läuft weiter.
            color = _color_for(seed, 0)
            log.warning("Lieferantenfarbe für %s konnte nicht gespeichert werden", name)
        mapping[name] = color

    st.session_state[state_key] = mapping
    return {name: mapping[name] for name in names}


def record_abfuhr(pid, abgefahren_rm, abgefahren_fm, rest_rm, rest_fm):
    """
    Eine tatsächlich gespeicherte Mengenreduktion als Abfuhr protokollieren.
    """
    if float(abgefahren_rm or 0) <= 0.0005:
        return

    rec = {
        "user_id": current_user_id(),
        "polter_id": int(pid),
        "abgefahren_rm": round(float(abgefahren_rm), 3),
        "abgefahren_fm": round(float(abgefahren_fm), 3),
        "rest_rm": round(float(rest_rm), 3),
        "rest_fm": round(float(rest_fm), 3),
        "gebucht_am": now_iso()
    }

    if SB:
        SB.table("abfuhren").insert(rec).execute()
    else:
        CON.execute(
            """
            INSERT INTO abfuhren
            (polter_id, abgefahren_rm, abgefahren_fm, rest_rm, rest_fm, gebucht_am)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                rec["polter_id"], rec["abgefahren_rm"], rec["abgefahren_fm"],
                rec["rest_rm"], rec["rest_fm"], rec["gebucht_am"]
            )
        )
        CON.commit()
    bump_data_version()


# Eindeutiger Schlüssel eines Polters. Der Dateiname gehört bewusst NICHT
# dazu: Sonst würde "... Hunglinger (1).pdf" (dieselbe Datei nochmals
# heruntergeladen) alle Polter doppelt anlegen. Der Lieferant gehört dazu,
# weil verschiedene WBVs gleiche Bereitstellungsnummern verwenden können.
DUP_KEYCOLS = ["lieferant", "bereitstellung", "holzliste", "hab", "los", "polter_nr"]


def _dup_key(rec):
    vals = []
    for c in DUP_KEYCOLS:
        v = rec.get(c)
        if v is None or (isinstance(v, float) and math.isnan(v)):
            v = ""
        v = str(v).strip()
        if c == "lieferant":
            v = normalize_supplier_name(v).casefold()
        vals.append(v)
    return tuple(vals)


def _existing_keys(df):
    if df.empty:
        return set()
    frame = df.reindex(columns=DUP_KEYCOLS)
    return {_dup_key(rec) for rec in frame.to_dict(orient="records")}


def duplicate(row):
    return _dup_key(row) in _existing_keys(df_all())


def save_rows(rows):
    """
    Neue Polter effizient speichern.
    Bestand wird nur einmal gelesen, neue Zeilen werden gesammelt eingefügt.
    """
    if not rows:
        return 0

    now = now_iso()
    existing_keys = _existing_keys(df_all())

    new_rows = []
    for row in rows:
        r = dict(row)
        r["lieferant"] = normalize_supplier_name(r.get("lieferant", ""))
        key = _dup_key(r)

        if key in existing_keys:
            continue

        if not str(r.get("fraechter", "") or "").strip():
            r["fraechter"] = "Nicht angegeben"

        r["lat"], r["lon"] = korrigiere_koordinaten(r.get("lat"), r.get("lon"))
        r["status"] = "Offen"
        r["interne_notiz"] = ""
        r["importiert_am"] = now
        r["geaendert_am"] = now
        r["user_id"] = current_user_id()

        # Nur bekannte DB-Felder senden (+ Benutzerzuordnung).
        r = {c: r.get(c) for c in FIELDS} | {"user_id": r.get("user_id")}
        new_rows.append(r)
        existing_keys.add(key)

    if not new_rows:
        return 0

    if SB:
        for i in range(0, len(new_rows), 500):
            SB.table("polter").insert(new_rows[i:i + 500]).execute()
    else:
        vals = [[r.get(c) for c in FIELDS] for r in new_rows]
        CON.executemany(
            f"INSERT INTO polter ({','.join(FIELDS)}) VALUES ({','.join(['?']*len(FIELDS))})",
            vals
        )
        CON.commit()

    bump_data_version()
    return len(new_rows)


def update_polter(pid, rm, fm, status, note, lat, lon, expected_rm="__skip__"):
    """
    Polter aktualisieren.

    expected_rm: Restmenge, die beim Öffnen des Editors angezeigt wurde.
    Wurde der Polter inzwischen (z. B. in einem anderen Tab oder von einem
    Kollegen) geändert, wird NICHT überschrieben und False zurückgegeben.
    """
    values = {
        "menge_rm_aktuell": rm, "kubatur_fm_aktuell": fm, "status": status,
        "interne_notiz": note, "lat": lat, "lon": lon,
        "geaendert_am": now_iso()
    }
    check = expected_rm != "__skip__"
    expected_is_null = check and (
        expected_rm is None or (isinstance(expected_rm, float) and math.isnan(expected_rm))
    )

    if SB:
        q = SB.table("polter").update(values).eq("id", int(pid)).eq("user_id", current_user_id())
        if check:
            q = q.is_("menge_rm_aktuell", "null") if expected_is_null else q.eq("menge_rm_aktuell", float(expected_rm))
        res = q.execute()
        ok = bool(res.data) if check else True
    else:
        sql = """
        UPDATE polter SET menge_rm_aktuell=?, kubatur_fm_aktuell=?, status=?,
        interne_notiz=?, lat=?, lon=?, geaendert_am=? WHERE id=?
        """
        params = [rm, fm, status, note, lat, lon, values["geaendert_am"], int(pid)]
        if check:
            if expected_is_null:
                sql += " AND menge_rm_aktuell IS NULL"
            else:
                sql += " AND abs(menge_rm_aktuell - ?) < 0.0000001"
                params.append(float(expected_rm))
        cur = CON.execute(sql, params)
        CON.commit()
        ok = cur.rowcount > 0 if check else True

    bump_data_version()
    return ok


def update_polter_coordinates(pid, lat, lon):
    """Nur GPS-Koordinaten eines Polters aktualisieren."""
    values = {
        "lat": float(lat),
        "lon": float(lon),
        "geaendert_am": now_iso()
    }
    if SB:
        SB.table("polter").update(values).eq("id", int(pid)).eq("user_id", current_user_id()).execute()
    else:
        CON.execute(
            "UPDATE polter SET lat=?, lon=?, geaendert_am=? WHERE id=?",
            (values["lat"], values["lon"], values["geaendert_am"], int(pid))
        )
        CON.commit()
    bump_data_version()


def _delete_ids(ids, with_abfuhren=True):
    """Polter (und deren Abfuhrhistorie) gezielt über ihre IDs löschen."""
    ids = [int(x) for x in ids]
    if not ids:
        return
    if SB:
        uid = current_user_id()
        for i in range(0, len(ids), 200):
            chunk = ids[i:i + 200]
            if with_abfuhren:
                SB.table("abfuhren").delete().in_("polter_id", chunk).eq("user_id", uid).execute()
            SB.table("polter").delete().in_("id", chunk).eq("user_id", uid).execute()
    else:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            placeholders = ",".join(["?"] * len(chunk))
            if with_abfuhren:
                CON.execute(f"DELETE FROM abfuhren WHERE polter_id IN ({placeholders})", chunk)
            CON.execute(f"DELETE FROM polter WHERE id IN ({placeholders})", chunk)
        CON.commit()
    bump_data_version()


def delete_group(ids):
    """
    Eine Bereitstellung löschen.

    Früher wurde nur nach dem Bereitstellungsnamen gelöscht – hatten zwei
    Lieferanten dieselbe Nummer, waren beide weg. Jetzt werden exakt die
    Polter-IDs der gewählten Zeile (Lieferant · Frächter · Bereitstellung) gelöscht.
    """
    _delete_ids(ids)


def delete_one(pid):
    _delete_ids([pid])

def normalize_name(value):
    """Für robustes Matching von Lieferantennamen."""
    s = (value or "").lower()
    s = s.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s


def detect_supplier_from_text(text):
    """
    Sucht einen Lieferanten des Warenbelegs gegen die bereits in der App
    vorhandenen Lieferantennamen. Dadurch werden unterschiedliche Schreibweisen
    wie 'WBV ALTÖTTING-BURGHAUSEN e.V.' und 'WBV Altötting-Burghausen e.V.'
    zusammengeführt.
    """
    df = df_all()
    suppliers = sorted([x for x in df["lieferant"].fillna("").unique().tolist() if x])
    norm_text = normalize_name(text)

    # Erst exakte normalisierte Namensprüfung.
    for supplier in sorted(suppliers, key=len, reverse=True):
        if normalize_name(supplier) and normalize_name(supplier) in norm_text:
            return supplier

    # Einige typische Aliasformen.
    aliases = {
        "wbvaltoettingburghausen": "WBV Altötting-Burghausen e.V.",
        "stadtwerkemuenchenwasser": "Stadtwerke München Wasser",
        "landeshauptstadtmuenchengemeindewald": "Landeshauptstadt München - Gemeindewald",
        "wbvholzhandelsgmbh": "WBV Holzhandels GmbH",
        "fbgisarlech": "FBG Isar-Lech",
        "unternehmensgruppetoerringjettenbach": "Unternehmensgruppe Toerring-Jettenbach",
        "wbvpfarrkirchen": "WBV Pfarrkirchen",
    }
    for alias, canonical in aliases.items():
        if alias in norm_text and canonical in suppliers:
            return canonical

    return ""


def normalize_supplier_name(name):
    """
    Vereinheitlicht Lieferantennamen, die betrieblich als derselbe Lieferant
    behandelt werden sollen.
    """
    value = (name or "").strip()

    aliases = {
        "Stadtwerke München EW": "Stadtwerke München Wasser",
        "Stadtwerke München Wasser": "Stadtwerke München Wasser",
    }

    return aliases.get(value, value)


def berechne_abfuhrstatus(row):
    """
    Automatischer Abfuhrstatus (Einzelzeile):
    - Abgefahren: Restmenge = 0 RM
    - Teilweise abgefahren: Restmenge kleiner als Originalmenge, aber > 0 RM
    - Nicht abgefahren: Restmenge entspricht noch der Originalmenge
      (oder es ist gar keine Menge bekannt)
    """
    def num(v):
        try:
            x = float(v)
            return x if math.isfinite(x) else None
        except (TypeError, ValueError):
            return None
    original = num(row.get("menge_rm_original")) or 0.0
    aktuell = num(row.get("menge_rm_aktuell"))
    if aktuell is None:
        return "Nicht abgefahren"
    if aktuell <= 0.0005:
        return "Abgefahren"
    if original > 0 and aktuell < original - 0.0005:
        return "Teilweise abgefahren"
    return "Nicht abgefahren"


def abfuhrstatus_series(df):
    """Dieselbe Regel wie berechne_abfuhrstatus – aber für alle Zeilen auf einmal (schnell)."""
    if df.empty:
        return pd.Series([], index=df.index, dtype=object)
    orig = pd.to_numeric(df.get("menge_rm_original"), errors="coerce").fillna(0)
    akt = pd.to_numeric(df.get("menge_rm_aktuell"), errors="coerce")
    known = akt.notna()
    akt0 = akt.fillna(0)
    return pd.Series(
        np.select(
            [known & (akt0 <= 0.0005), known & (orig > 0) & (akt0 < orig - 0.0005)],
            ["Abgefahren", "Teilweise abgefahren"],
            "Nicht abgefahren"
        ),
        index=df.index
    )


def ist_abgefahren(df):
    """Einheitliche Regel für Karte, Kennzahlen und Listen."""
    if df.empty:
        return pd.Series([], index=df.index, dtype=bool)
    status_done = df.get("status", pd.Series("", index=df.index)).fillna("").isin(["Abgefahren", "Erledigt"])
    return (abfuhrstatus_series(df) == "Abgefahren") | status_done


# ============================================================
# PRIVATE BAUERNPARTIEN / MANUELLE BEREITSTELLUNG
# ============================================================

PRIVATE_SOURCE = "Manuell erstellt · Private Bauernpartie"


def private_supplier_code(supplier):
    """
    Erste 4 Buchstaben des Lieferanten, in Großbuchstaben.
    Leerzeichen, Zahlen und Sonderzeichen werden für den Code ignoriert.
    Beispiel: "Huber Franz" -> HUBE
    """
    clean = "".join(ch for ch in str(supplier).strip() if ch.isalpha())
    return clean[:4].upper()


def next_private_polter_number(supplier):
    """
    Je Lieferant eigener Nummernkreis:
      HUBE1, HUBE2, HUBE3 ...
      MAIE1, MAIE2 ...
    """
    code = private_supplier_code(supplier)
    if len(code) < 4:
        return ""

    existing = df_all()
    highest = 0

    if not existing.empty:
        mask = (
            existing["lieferant"].fillna("").astype(str).str.strip().str.casefold()
            == str(supplier).strip().casefold()
        )
        if "quelle_datei" in existing.columns:
            mask &= (
                existing["quelle_datei"]
                .fillna("")
                .astype(str)
                .eq(PRIVATE_SOURCE)
            )

        for value in existing.loc[mask, "polter_nr"].fillna("").astype(str):
            m = re.fullmatch(rf"{re.escape(code)}(\d+)", value.strip(), re.I)
            if m:
                highest = max(highest, int(m.group(1)))

    return f"{code}{highest + 1}"


def private_map_center():
    """Fester Kartenstart Rosenheim."""
    return [47.8564, 12.1286], 9


def clear_private_dialog_state():
    keys = [
        "private_supplier", "private_carrier", "private_rm", "private_fm",
        "private_note", "private_lat", "private_lon", "private_polter_nr",
        "_private_polter_auto", "_private_polter_supplier",
        "_private_last_map_click"
    ]
    for key in keys:
        st.session_state.pop(key, None)


@st.dialog("Private Bereitstellung erstellen", width="large")
def private_bereitstellung_dialog():
    st.markdown(
        """
        <div style="
            background:#EEF4EA;
            border-left:4px solid #315C46;
            border-radius:9px;
            padding:.7rem .85rem;
            margin-bottom:.8rem;
            color:#294735;
        ">
            <b>Private Bauernpartie</b><br>
            Lieferant und Mengen eingeben, anschließend den Lagerplatz direkt auf der Karte markieren.
        </div>
        """,
        unsafe_allow_html=True
    )

    # ---------------- Lieferant mit Vorschlägen ----------------
    # Genau wie beim Frächter: vorhandene Lieferanten werden beim Tippen
    # vorgeschlagen, neue Lieferanten können weiterhin frei eingegeben werden.
    try:
        supplier_df = df_all()
        known_suppliers = sorted(
            {
                str(x).strip()
                for x in supplier_df.get("lieferant", pd.Series(dtype=str)).fillna("").tolist()
                if str(x).strip()
                and str(x).strip().casefold() != "nicht angegeben"
            },
            key=str.casefold
        )
    except Exception:
        known_suppliers = []

    supplier = st.selectbox(
        "Lieferant",
        options=known_suppliers,
        index=None,
        key="private_supplier",
        placeholder="Lieferant eingeben oder auswählen",
        accept_new_options=True,
        help=(
            "Tippe einen Teil des Namens ein. Die App durchsucht die bereits "
            "gespeicherten Lieferanten. Neue Namen können ebenfalls eingegeben werden."
        )
    )
    supplier = str(supplier or "").strip()

    auto_polter_nr = next_private_polter_number(supplier) if supplier.strip() else ""
    if supplier.strip() and len(private_supplier_code(supplier)) < 4:
        st.warning("Der Lieferantenname muss mindestens 4 Buchstaben enthalten.")

    # Standardmäßig wird die Polternummer automatisch vorgeschlagen.
    # Sie kann aber jederzeit manuell überschrieben werden.
    supplier_key = supplier.strip().casefold()
    previous_supplier = st.session_state.get("_private_polter_supplier", "")
    previous_auto = st.session_state.get("_private_polter_auto", "")

    if "private_polter_nr" not in st.session_state:
        st.session_state["private_polter_nr"] = auto_polter_nr
    elif supplier_key != previous_supplier:
        # Beim Wechsel des Lieferanten nur dann automatisch neu setzen,
        # wenn bisher noch der alte automatische Vorschlag verwendet wurde
        # oder das Feld leer ist. Eine bewusst manuell eingegebene Nummer
        # bleibt damit erhalten.
        current_value = str(st.session_state.get("private_polter_nr", "") or "").strip()
        if not current_value or current_value == previous_auto:
            st.session_state["private_polter_nr"] = auto_polter_nr

    st.session_state["_private_polter_supplier"] = supplier_key
    st.session_state["_private_polter_auto"] = auto_polter_nr

    polter_nr = st.text_input(
        "Polternummer",
        key="private_polter_nr",
        help=(
            "Die App schlägt automatisch eine Polternummer vor. "
            "Bei Bedarf kannst du diesen Vorschlag hier manuell überschreiben."
        )
    ).strip()

    if auto_polter_nr and polter_nr != auto_polter_nr:
        st.caption(f"Automatischer Vorschlag wäre: **{auto_polter_nr}**")

    # ---------------- Frächter mit Vorschlägen ----------------
    # Bereits im System vorhandene Frächter als Vorschläge verwenden.
    # Das Feld bleibt frei beschreibbar: Neue Frächter können weiterhin
    # einfach eingegeben werden. Beim Tippen filtert Streamlit die Vorschläge
    # nach dem eingegebenen Text (z. B. "win" -> alle passenden Namen).
    try:
        carrier_df = df_all()
        known_carriers = sorted(
            {
                str(x).strip()
                for x in carrier_df.get("fraechter", pd.Series(dtype=str)).fillna("").tolist()
                if str(x).strip()
                and str(x).strip().casefold() != "nicht angegeben"
            },
            key=str.casefold
        )
    except Exception:
        known_carriers = []

    carrier = st.selectbox(
        "Frächter",
        options=known_carriers,
        index=None,
        key="private_carrier",
        placeholder="Frächter eingeben oder auswählen",
        accept_new_options=True,
        help=(
            "Tippe einen Teil des Namens ein. Die App durchsucht die bereits "
            "gespeicherten Frächter. Neue Namen können ebenfalls eingegeben werden."
        )
    )
    carrier = str(carrier or "").strip()

    # ---------------- Mengen ----------------
    if "private_rm" not in st.session_state:
        st.session_state["private_rm"] = 0.0
    if "private_fm" not in st.session_state:
        st.session_state["private_fm"] = 0.0

    def private_rm_changed():
        rm = float(st.session_state.get("private_rm", 0.0) or 0.0)
        st.session_state["private_fm"] = round(rm / 1.5, 3)

    def private_fm_changed():
        fm = float(st.session_state.get("private_fm", 0.0) or 0.0)
        st.session_state["private_rm"] = round(fm * 1.5, 3)

    c1, c2 = st.columns(2)
    with c1:
        st.number_input(
            "Menge RM",
            min_value=0.0,
            step=0.1,
            format="%.3f",
            key="private_rm",
            on_change=private_rm_changed
        )
    with c2:
        st.number_input(
            "Menge FM",
            min_value=0.0,
            step=0.1,
            format="%.3f",
            key="private_fm",
            on_change=private_fm_changed
        )

    st.caption("Umrechnung wie in der gesamten App: **1,5 RM = 1 FM**.")

    note = st.text_area(
        "Notiz",
        key="private_note",
        placeholder="Optionale Notiz zur Bauernpartie …"
    )

    # ---------------- Standort ----------------
    st.markdown("#### 📍 Standort")
    st.caption("Klicke einmal auf den Lagerplatz in der Karte.")

    center, zoom = private_map_center()

    selected_lat = st.session_state.get("private_lat")
    selected_lon = st.session_state.get("private_lon")

    # Wenn bereits ein Punkt gewählt wurde, Karte dort zentrieren.
    if selected_lat is not None and selected_lon is not None:
        center = [float(selected_lat), float(selected_lon)]
        zoom = 14

    private_map = folium.Map(
        location=center,
        zoom_start=zoom,
        tiles="OpenStreetMap"
    )

    if selected_lat is not None and selected_lon is not None:
        polter_marker(
            [float(selected_lat), float(selected_lon)],
            polter_pin_html("#315C46", size=42),
            icon_size=(42, 51),
            icon_anchor=(21, 51),
            tooltip="Gewählter Standort",
        ).add_to(private_map)

    private_map_state = st_folium(
        private_map,
        use_container_width=True,
        height=390,
        key="private_bauernpartie_map",
        returned_objects=["last_clicked"]
    )

    if isinstance(private_map_state, dict):
        click = private_map_state.get("last_clicked")
        if isinstance(click, dict):
            lat = click.get("lat")
            lng = click.get("lng")
            if lat is not None and lng is not None:
                signature = f"{float(lat):.7f}|{float(lng):.7f}"
                if signature != st.session_state.get("_private_last_map_click"):
                    st.session_state["_private_last_map_click"] = signature
                    st.session_state["private_lat"] = float(lat)
                    st.session_state["private_lon"] = float(lng)
                    # Dialog neu zeichnen, damit der Marker sofort sichtbar wird.
                    st.rerun(scope="fragment")

    selected_lat = st.session_state.get("private_lat")
    selected_lon = st.session_state.get("private_lon")

    if selected_lat is not None and selected_lon is not None:
        st.success(
            f"Standort gewählt: {float(selected_lat):.6f}, {float(selected_lon):.6f}"
        )
    else:
        st.info("Noch kein Standort gewählt.")

    # ---------------- Speichern ----------------
    st.markdown("---")
    can_save = (
        len(private_supplier_code(supplier)) >= 4
        and bool(polter_nr)
        and float(st.session_state.get("private_rm", 0.0) or 0.0) > 0
        and selected_lat is not None
        and selected_lon is not None
    )

    if st.button(
        "🌲 Private Bereitstellung speichern",
        type="primary",
        width="stretch",
        disabled=not can_save
    ):
        # Die aktuell im Eingabefeld stehende Nummer speichern.
        # Damit kann der automatische Vorschlag bei Bedarf manuell überschrieben werden.
        final_polter_nr = str(st.session_state.get("private_polter_nr", "") or "").strip()

        rm_value = float(st.session_state.get("private_rm", 0.0) or 0.0)
        fm_value = round(rm_value / 1.5, 3)

        row = empty(PRIVATE_SOURCE)
        row.update(
            bereitstellung=f"Privat · {supplier.strip()}",
            lieferant=supplier.strip(),
            fraechter=carrier.strip() or "Nicht angegeben",
            holzliste="Privat",
            hab="",
            los="",
            polter_nr=final_polter_nr,
            einheit="RM / FM",
            lat=float(selected_lat),
            lon=float(selected_lon),
            bemerkung=note.strip(),
            lagerort="Manuell gesetzter Standort"
        )

        # RM ist die gemeinsame Mengenbasis; FM wird mit Faktor 1,5 berechnet.
        qty(row, rm=rm_value, fm=None)

        added = save_rows([row])

        if added == 1:
            st.success(f"Polter {final_polter_nr} wurde gespeichert.")
            clear_private_dialog_state()
            st.session_state["app_page"] = "Start"
            st.session_state["_private_page_opened"] = False
            st.rerun()
        else:
            st.error(
                "Der Polter konnte nicht gespeichert werden. "
                "Bitte die Eingaben prüfen und erneut versuchen."
            )



# ============================================================
# BACKUP-CENTER
# ============================================================
@st.dialog("💾 Backup-Center", width="large")
def backup_center():
    st.markdown(
        """
        <div style="
            background:#EEF4EA;
            border-left:4px solid #315C46;
            border-radius:10px;
            padding:.8rem .9rem;
            margin-bottom:.9rem;
            color:#294735;
        ">
            <b>Datensicherung der Digitaler Hoizplotz</b><br>
            Backup erstellen, herunterladen oder einen früheren Datenstand wiederherstellen.
        </div>
        """,
        unsafe_allow_html=True
    )

    st.subheader("Backup erstellen")
    st.caption(
        "Erstellt eine vollständige Sicherung aller Polterdaten als ZIP-Datei "
        "mit CSV, JSON und einer Info-Datei."
    )

    if st.button(
        "💾 Backup jetzt erstellen",
        key="create_manual_backup_dialog",
        type="primary",
        width="stretch"
    ):
        backup = build_backup_zip()
        if backup is None:
            st.warning("Es sind derzeit keine Polterdaten vorhanden, die gesichert werden können.")
        else:
            st.session_state["_manual_backup_bytes"] = backup["bytes"]
            st.session_state["_manual_backup_name"] = backup["name"]
            st.session_state["_manual_backup_count"] = backup["count"]

    if st.session_state.get("_manual_backup_bytes"):
        st.success(
            f"✅ Backup fertig – {st.session_state.get('_manual_backup_count', 0)} "
            "Polter-Datensätze wurden gesichert."
        )
        st.download_button(
            "⬇️ Backup auf Firmenlaptop speichern",
            data=st.session_state["_manual_backup_bytes"],
            file_name=st.session_state["_manual_backup_name"],
            mime="application/zip",
            width="stretch",
            key="download_manual_backup_dialog"
        )
        st.caption(
            "Empfehlung: Speichere alle Sicherungen im gleichen Ordner, "
            "z. B. Dokumente → Digitaler Hoizplotz → Backups."
        )

    st.markdown("---")
    st.subheader("Backup wiederherstellen")
    st.caption(
        "Lade eine zuvor erstellte ZIP-Sicherung hoch. Du kannst nur fehlende "
        "Daten ergänzen oder den kompletten Datenbestand auf den Sicherungsstand zurücksetzen."
    )

    restore_file = st.file_uploader(
        "Backup-ZIP auswählen",
        type=["zip"],
        key="restore_backup_zip_dialog"
    )

    # Sicherung des Stands VOR einer vollständigen Wiederherstellung anbieten.
    if st.session_state.get("_pre_restore_backup_bytes"):
        st.info(
            "Vor der letzten vollständigen Wiederherstellung wurde der damalige "
            "Datenbestand automatisch gesichert."
        )
        st.download_button(
            "⬇️ Stand vor der Wiederherstellung herunterladen",
            data=st.session_state["_pre_restore_backup_bytes"],
            file_name=st.session_state.get("_pre_restore_backup_name", "Vor_Wiederherstellung.zip"),
            mime="application/zip",
            width="stretch",
            key="download_pre_restore_backup"
        )

    if restore_file is None:
        return

    try:
        polter_records, abfuhr_records = read_backup_zip(restore_file.getvalue())
    except zipfile.BadZipFile:
        st.error("Die hochgeladene Datei ist keine gültige ZIP-Sicherung.")
        return
    except ValueError as exc:
        st.error(str(exc))
        return
    except Exception:
        log.exception("Backup konnte nicht gelesen werden")
        st.error(
            "Das Backup konnte nicht gelesen werden. "
            "Bitte prüfe, ob es aus der Digitaler Hoizplotz stammt."
        )
        return

    st.success(
        f"✅ Backup erkannt – {len(polter_records)} Polter-Datensätze"
        + (f" und {len(abfuhr_records)} Abfuhren" if abfuhr_records else "")
        + " enthalten."
    )

    mode = st.radio(
        "Wiederherstellungsmodus",
        [
            "Nur fehlende Daten ergänzen",
            "Kompletten Datenbestand durch Backup ersetzen"
        ],
        key="restore_mode_dialog"
    )

    if mode == "Nur fehlende Daten ergänzen":
        st.info(
            "Sicherer Modus: Bereits vorhandene Datensätze bleiben unverändert. "
            "Nur fehlende Polter werden ergänzt."
        )

        confirm = st.checkbox(
            "Ich möchte die fehlenden Daten aus diesem Backup ergänzen.",
            key="restore_confirm_merge_dialog"
        )

        if st.button(
            "♻️ Fehlende Daten wiederherstellen",
            disabled=not confirm,
            key="restore_merge_button_dialog",
            width="stretch"
        ):
            try:
                added = save_rows(polter_records)
                st.success(
                    f"✅ Wiederherstellung abgeschlossen – "
                    f"{added} fehlende Polter wurden ergänzt."
                )
            except Exception as exc:
                log.exception("Ergänzende Wiederherstellung fehlgeschlagen")
                st.error(f"Wiederherstellung fehlgeschlagen: {exc}")

    else:
        st.error(
            "Achtung: Der aktuelle Polter-Datenbestand wird vollständig "
            "durch den Stand aus diesem Backup ersetzt. Vorher wird der aktuelle "
            "Stand automatisch gesichert und zum Download angeboten."
        )

        confirm_text = st.text_input(
            'Zur Bestätigung exakt "WIEDERHERSTELLEN" eingeben:',
            key="restore_replace_confirm_text_dialog"
        )

        if st.button(
            "⚠️ Kompletten Datenbestand wiederherstellen",
            type="primary",
            disabled=(confirm_text.strip() != "WIEDERHERSTELLEN"),
            key="restore_replace_button_dialog",
            width="stretch"
        ):
            # 1) Aktuellen Stand sichern, bevor irgendetwas verändert wird.
            safety = build_backup_zip(prefix="Vor_Wiederherstellung")
            if safety is not None:
                st.session_state["_pre_restore_backup_bytes"] = safety["bytes"]
                st.session_state["_pre_restore_backup_name"] = safety["name"]
            try:
                n_polter, n_abfuhr = restore_replace(polter_records, abfuhr_records)
            except Exception as exc:
                log.exception("Vollständige Wiederherstellung fehlgeschlagen")
                st.error(
                    "Wiederherstellung abgebrochen – der bisherige Datenbestand "
                    f"wurde NICHT gelöscht. Fehler: {exc}"
                )
            else:
                st.success(
                    f"✅ Vollständige Wiederherstellung abgeschlossen – "
                    f"{n_polter} Polter und {n_abfuhr} Abfuhren wurden eingespielt."
                )
                if safety is not None:
                    st.download_button(
                        "⬇️ Stand vor der Wiederherstellung herunterladen",
                        data=safety["bytes"],
                        file_name=safety["name"],
                        mime="application/zip",
                        width="stretch",
                        key="download_pre_restore_backup_now"
                    )


def build_backup_zip(prefix="Polter_Zentrale_Backup"):
    """Vollständige Sicherung (Polter + Abfuhren, je CSV + JSON) als ZIP-Bytes."""
    backup_df = df_all().copy()
    if backup_df.empty:
        return None

    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    abfuhr_df = df_abfuhren().copy()

    def to_json_bytes(frame):
        return frame.astype(object).where(pd.notna(frame), None).to_json(
            orient="records", force_ascii=False, indent=2
        ).encode("utf-8")

    info_text = (
        "Digitaler Hoizplotz Datensicherung\n"
        f"Erstellt am: {datetime.now().strftime('%d.%m.%Y %H:%M:%S')}\n"
        f"Anzahl Polter-Datensätze: {len(backup_df)}\n"
        f"Anzahl Abfuhren: {len(abfuhr_df)}\n"
        "Enthalten: Polter + Abfuhrhistorie, jeweils als CSV + JSON\n"
    ).encode("utf-8")

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"polter_backup_{timestamp}.csv", backup_df.to_csv(index=False).encode("utf-8-sig"))
        zf.writestr(f"polter_backup_{timestamp}.json", to_json_bytes(backup_df))
        zf.writestr(f"abfuhren_backup_{timestamp}.csv", abfuhr_df.to_csv(index=False).encode("utf-8-sig"))
        zf.writestr(f"abfuhren_backup_{timestamp}.json", to_json_bytes(abfuhr_df))
        zf.writestr("backup_info.txt", info_text)

    return {"bytes": zip_buffer.getvalue(), "name": f"{prefix}_{timestamp}.zip", "count": len(backup_df)}


def read_backup_zip(zip_bytes):
    """
    Polter- und Abfuhr-Datensätze aus einer Sicherung lesen.

    Die Dateien werden über ihren Namen gewählt (früher: einfach die erste
    JSON-Datei). JSON wird direkt gelesen, damit Nummern wie "001" Text bleiben.
    """
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        json_files = [name for name in zf.namelist() if name.lower().endswith(".json")]
        polter_files = [x for x in json_files if Path(x).name.lower().startswith("polter_backup")]
        abfuhr_files = [x for x in json_files if Path(x).name.lower().startswith("abfuhren_backup")]
        if not polter_files:
            polter_files = [x for x in json_files if x not in abfuhr_files]
        if not polter_files:
            raise ValueError("In dieser ZIP-Datei wurde keine Polter-Sicherung (JSON) gefunden.")
        polter_raw = json.loads(zf.read(polter_files[0]).decode("utf-8"))
        abfuhr_raw = json.loads(zf.read(abfuhr_files[0]).decode("utf-8")) if abfuhr_files else []

    if not isinstance(polter_raw, list):
        raise ValueError("Die Polter-Sicherung hat ein unbekanntes Format.")

    allowed = set(["id"] + FIELDS)
    polter_records = [{k: v for k, v in rec.items() if k in allowed}
                      for rec in polter_raw if isinstance(rec, dict)]
    abfuhr_cols = {"polter_id","abgefahren_rm","abgefahren_fm","rest_rm","rest_fm","gebucht_am"}
    abfuhr_records = [{k: v for k, v in rec.items() if k in abfuhr_cols}
                      for rec in (abfuhr_raw if isinstance(abfuhr_raw, list) else [])
                      if isinstance(rec, dict) and rec.get("polter_id") is not None]
    return polter_records, abfuhr_records


def restore_replace(polter_records, abfuhr_records):
    """
    Datenbestand sicher durch ein Backup ersetzen.

    Reihenfolge: ZUERST die Sicherung einspielen, DANN den alten Bestand
    löschen. Schlägt das Einspielen fehl, werden die halb eingespielten
    Datensätze entfernt und der alte Bestand bleibt unverändert.
    Die Abfuhrhistorie wird mit den neuen Polter-IDs mit wiederhergestellt.
    """
    now = now_iso()
    uid = current_user_id()
    current = df_all()
    old_ids = [int(x) for x in current["id"].dropna().tolist()] if not current.empty else []

    cleaned, source_ids = [], []
    for r in polter_records:
        rr = {c: r.get(c) for c in FIELDS}
        rr["importiert_am"] = rr.get("importiert_am") or now
        rr["geaendert_am"] = rr.get("geaendert_am") or now
        cleaned.append(rr)
        try:
            source_ids.append(int(r.get("id")))
        except (TypeError, ValueError):
            source_ids.append(None)

    id_map = {}

    if SB:
        inserted = []
        try:
            for i in range(0, len(cleaned), 200):
                chunk = [dict(x, user_id=uid) for x in cleaned[i:i + 200]]
                src_chunk = source_ids[i:i + 200]
                returned = SB.table("polter").insert(chunk).execute().data or []
                inserted.extend(int(x["id"]) for x in returned if x.get("id") is not None)
                # Neue IDs über den Polter-Schlüssel zuordnen (unabhängig von der Reihenfolge).
                by_key = {}
                for ret in returned:
                    by_key.setdefault(_dup_key(ret), []).append(int(ret["id"]))
                for src_rec, src_id in zip(chunk, src_chunk):
                    candidates = by_key.get(_dup_key(src_rec)) or []
                    if src_id is not None and candidates:
                        id_map[src_id] = candidates.pop(0)
        except Exception:
            if inserted:
                try:
                    _delete_ids(inserted, with_abfuhren=False)
                except Exception:
                    log.exception("Teilweise eingespielte Datensätze konnten nicht entfernt werden")
            raise

        _delete_ids(old_ids)

        abf_rows = []
        for a in abfuhr_records:
            try:
                new_pid = id_map.get(int(a["polter_id"]))
            except (TypeError, ValueError):
                new_pid = None
            if new_pid is None:
                continue
            abf_rows.append({
                "user_id": uid, "polter_id": new_pid,
                "abgefahren_rm": a.get("abgefahren_rm") or 0,
                "abgefahren_fm": a.get("abgefahren_fm") or 0,
                "rest_rm": a.get("rest_rm"), "rest_fm": a.get("rest_fm"),
                "gebucht_am": a.get("gebucht_am") or now,
            })
        for i in range(0, len(abf_rows), 500):
            SB.table("abfuhren").insert(abf_rows[i:i + 500]).execute()
        bump_data_version()
        return len(cleaned), len(abf_rows)

    # Lokal (SQLite): alles in EINER Transaktion – ganz oder gar nicht.
    try:
        cur = CON.cursor()
        for rr, src_id in zip(cleaned, source_ids):
            cur.execute(
                f"INSERT INTO polter ({','.join(FIELDS)}) VALUES ({','.join(['?'] * len(FIELDS))})",
                [rr.get(c) for c in FIELDS]
            )
            if src_id is not None:
                id_map[src_id] = cur.lastrowid
        for i in range(0, len(old_ids), 500):
            chunk = old_ids[i:i + 500]
            ph = ",".join(["?"] * len(chunk))
            cur.execute(f"DELETE FROM abfuhren WHERE polter_id IN ({ph})", chunk)
            cur.execute(f"DELETE FROM polter WHERE id IN ({ph})", chunk)
        n_abf = 0
        for a in abfuhr_records:
            try:
                new_pid = id_map.get(int(a["polter_id"]))
            except (TypeError, ValueError):
                new_pid = None
            if new_pid is None:
                continue
            cur.execute(
                "INSERT INTO abfuhren (polter_id, abgefahren_rm, abgefahren_fm, rest_rm, rest_fm, gebucht_am) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (new_pid, a.get("abgefahren_rm") or 0, a.get("abgefahren_fm") or 0,
                 a.get("rest_rm"), a.get("rest_fm"), a.get("gebucht_am") or now)
            )
            n_abf += 1
        CON.commit()
    except Exception:
        CON.rollback()
        raise
    bump_data_version()
    return len(cleaned), n_abf



# ============================================================
# BENUTZER-LOGIN
# ============================================================
if AUTH_SB and (stx is None or Fernet is None or not COOKIE_PASSWORD):
    st.error(
        "Dauerhafte Anmeldung ist noch nicht eingerichtet. "
        "Bitte requirements.txt und COOKIE_PASSWORD in den Streamlit-Secrets prüfen."
    )
    st.stop()

if AUTH_SB:
    restore_auth_session()

if AUTH_SB and not current_user_id():
    st.title("🪵 Digitaler Hoizplotz")
    st.markdown("""
    <div class="forest-header">
        <div class="forest-header-icon">🌲</div>
        <div>
            <div class="forest-header-title">Anmeldung</div>
            <div class="forest-header-sub">Persönlicher Zugang zur digitalen Polterverwaltung</div>
        </div>
    </div>
    """, unsafe_allow_html=True)

    login_col, _ = st.columns([1.05, 1.0])
    with login_col:
        with st.form("login_form", clear_on_submit=False):
            email = st.text_input("E-Mail-Adresse", placeholder="name@firma.at")
            password = st.text_input("Passwort", type="password")
            submitted = st.form_submit_button("Anmelden", type="primary", width="stretch")
        if submitted:
            if not email.strip() or not password:
                st.error("Bitte E-Mail-Adresse und Passwort eingeben.")
            else:
                try:
                    res = AUTH_SB.auth.sign_in_with_password({"email": email.strip(), "password": password})
                    if res.user and res.session:
                        st.session_state["auth_user_id"] = str(res.user.id)
                        st.session_state["auth_user_email"] = str(res.user.email or email.strip())
                        st.session_state["auth_access_token"] = res.session.access_token
                        st.session_state["auth_refresh_token"] = res.session.refresh_token
                        st.session_state["auth_expires_at"] = _token_expiry(res.session)
                        save_auth_cookie(res.session.refresh_token)
                        st.rerun()
                    else:
                        st.error("Anmeldung nicht möglich. Bitte Zugangsdaten prüfen.")
                except Exception:
                    st.error("Anmeldung fehlgeschlagen. Bitte E-Mail-Adresse und Passwort prüfen.")
    st.stop()

# Pin-Helfer und Abfuhrberechnung vor allen Kartenansichten definieren.
def polter_abfuhr_anteil(row):
    """Anteil der Abfuhr an der ursprünglichen Poltermenge, 0 bis 1."""
    def val(key):
        try:
            x = float(row.get(key))
            return x if math.isfinite(x) else None
        except (TypeError, ValueError):
            return None
    # Immer Original und Rest in derselben Einheit vergleichen.
    for original_key, aktuell_key in (
        ("menge_rm_original", "menge_rm_aktuell"),
        ("kubatur_fm_original", "kubatur_fm_aktuell"),
    ):
        original, aktuell = val(original_key), val(aktuell_key)
        if original is not None and original > 0 and aktuell is not None:
            return max(0.0, min(1.0, (original - aktuell) / original))
    return 0.0


def polter_pin_html(color, size=42, abgefahren_anteil=0.0):
    """Schlanker Kartenpin: feine weiße Außenkontur, Holzstapel und Abfuhrring."""
    # Auf 1 % runden, damit gleiche Pins aus dem Cache kommen.
    anteil = round(max(0.0, min(1.0, float(abgefahren_anteil or 0.0))), 2)
    return _polter_pin_html_cached(str(color), int(size), anteil)


@functools.lru_cache(maxsize=4096)
def _polter_pin_html_cached(color, size, abgefahren_anteil):
    w = int(size)
    h = int(size * 1.22)
    anteil = max(0.0, min(1.0, float(abgefahren_anteil or 0.0)))
    umfang = 2 * math.pi * 23.0
    fortschritt = umfang * anteil
    return f"""
    <div class="polter-marker-wrap" style="
        width:{w}px;height:{h}px;position:relative;
        transform-origin:50% 100%;
        filter:drop-shadow(0 1.5px 2px rgba(18,35,24,.25));
        transition:transform .14s ease-out;">
        <svg viewBox="0 0 64 78" width="{w}" height="{h}"
             xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
            <!-- Schmale, klare Außenlinie folgt der gesamten Pin-Kontur. -->
            <path d="M32 3 C16.2 3 6 14.1 6 29.5
                     C6 44 17.2 57.1 32 74
                     C46.8 57.1 58 44 58 29.5
                     C58 14.1 47.8 3 32 3 Z"
                  fill="{color}" stroke="#FFFFFF" stroke-width="1.7"
                  stroke-linejoin="round"/>
            <!-- Ring sitzt vollständig im Pin, mit Luft zur Außenkontur. -->
            <circle cx="32" cy="29.5" r="23" fill="none"
                    stroke="{color}" stroke-width="4.5"/>
            <circle cx="32" cy="29.5" r="23" fill="none"
                    stroke="#FF10A8" stroke-width="4.5"
                    stroke-dasharray="{fortschritt:.3f} {umfang:.3f}"
                    transform="rotate(-90 32 29.5)"/>
            <!-- Die sechs Stammenden bleiben als vertrautes Zeichen erhalten. -->
            <g stroke="#FFFFFF" stroke-width="2.15" fill="none">
                <circle cx="32" cy="22.5" r="4.0"/>
                <circle cx="26.4" cy="31.2" r="4.0"/>
                <circle cx="37.6" cy="31.2" r="4.0"/>
                <circle cx="20.8" cy="39.9" r="4.0"/>
                <circle cx="32" cy="39.9" r="4.0"/>
                <circle cx="43.2" cy="39.9" r="4.0"/>
            </g>
        </svg>
    </div>
    """


# ============================================================
# GEMEINSAME KARTEN-BAUSTEINE (Dashboard, Polter verwalten, Abfuhr)
# ============================================================
MAP_CENTER = [47.8564, 12.1286]  # Fester Kartenstart Rosenheim
MAP_ZOOM = 9


def _txt(value, default="-"):
    if value is None:
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    s = str(value).strip()
    return s if s else default


def polter_tooltip_text(r):
    """Tooltip-Text eines Polters (unescaped – zum Vergleichen beim Kartenklick)."""
    return (
        f"{_txt(r.get('lieferant'), '')} · {_txt(r.get('bereitstellung'), '')} · "
        f"Liste {_txt(r.get('holzliste'))} · Los {_txt(r.get('los'))} · Polter {_txt(r.get('polter_nr'))}"
    )


def polter_popup_html(r, detailed=True):
    rm = r.get("menge_rm_aktuell")
    fm = r.get("kubatur_fm_aktuell")
    lines = [
        f"<b>{esc(_txt(r.get('lieferant')))}</b>",
        f"Frächter: {esc(_txt(r.get('fraechter')))}",
        f"Bereitstellung: {esc(_txt(r.get('bereitstellung')))}",
        f"Liste: {esc(_txt(r.get('holzliste')))}",
        f"Los: {esc(_txt(r.get('los')))}",
        f"Polter: {esc(_txt(r.get('polter_nr')))}",
        f"Lagerort: {esc(_txt(r.get('lagerort')))}",
        f"Holzart: {esc(_txt(r.get('holzart')))} {esc(_txt(r.get('sortiment'), ''))}",
        f"RM aktuell: {esc(_txt(rm))}",
    ]
    if detailed:
        lines.append(f"FM aktuell: {esc(_txt(fm))}")
        lines.append(f"Status: {esc(_txt(r.get('status')))}")
    return "<br>".join(lines)


def valid_points(frame):
    """Nur Zeilen mit gültigen, numerischen Koordinaten."""
    if frame.empty:
        return frame.copy()
    pts = frame.copy()
    pts["lat"] = pd.to_numeric(pts["lat"], errors="coerce")
    pts["lon"] = pd.to_numeric(pts["lon"], errors="coerce")
    pts = pts.dropna(subset=["lat", "lon"])
    return pts[pts["lat"].between(-90, 90) & pts["lon"].between(-180, 180)]


MARKER_SCALE_SCRIPT = """
<script>
(function() {
    var mapObj = %s;
    function updatePolterMarkerScale() {
        var z = mapObj.getZoom();
        // Zoom 13+ ≈ 100 %%, Zoom 10 ≈ 84 %%, Zoom 8 ≈ 72 %%, Zoom 6 ≈ 60 %%
        var scale = 0.60 + Math.max(0, Math.min(7, z - 6)) * 0.057;
        scale = Math.max(0.60, Math.min(1.00, scale));
        document.querySelectorAll('.polter-marker-wrap').forEach(function(node) {
            node.style.transform = 'scale(' + scale + ')';
        });
    }
    mapObj.on('zoomend', updatePolterMarkerScale);
    mapObj.whenReady(updatePolterMarkerScale);
    setTimeout(updatePolterMarkerScale, 150);
})();
</script>
"""


def build_polter_map(pts, color_map, size=42, detailed=True, scale_markers=True):
    """Folium-Karte mit Polter-Pins bauen (eine Funktion statt dreier Kopien)."""
    mp = folium.Map(location=MAP_CENTER, zoom_start=MAP_ZOOM, tiles="OpenStreetMap")
    icon_w, icon_h = int(size), int(size * 1.22)
    if not pts.empty:
        anteile = abfuhr_anteil_series(pts)
        for rec, anteil in zip(pts.to_dict(orient="records"), anteile.tolist()):
            supplier = _txt(rec.get("lieferant"), "")
            polter_marker(
                [float(rec["lat"]), float(rec["lon"])],
                polter_pin_html(color_map.get(supplier, "#3D6B4F"), size=size, abgefahren_anteil=anteil),
                icon_size=(icon_w, icon_h),
                icon_anchor=(icon_w // 2, icon_h),
                tooltip=esc(polter_tooltip_text(rec)),
                popup=folium.Popup(polter_popup_html(rec, detailed=detailed), max_width=380),
            ).add_to(mp)
    if scale_markers:
        mp.get_root().html.add_child(folium.Element(MARKER_SCALE_SCRIPT % mp.get_name()))
    return mp


def abfuhr_anteil_series(df):
    """Vektorisierte Variante von polter_abfuhr_anteil (0 bis 1)."""
    result = pd.Series(np.nan, index=df.index, dtype=float)
    for o_key, a_key in (("menge_rm_original", "menge_rm_aktuell"),
                         ("kubatur_fm_original", "kubatur_fm_aktuell")):
        o = pd.to_numeric(df.get(o_key), errors="coerce")
        a = pd.to_numeric(df.get(a_key), errors="coerce")
        ok = result.isna() & o.notna() & (o > 0) & a.notna()
        result[ok] = ((o[ok] - a[ok]) / o[ok]).clip(0, 1)
    return result.fillna(0.0)


def supplier_legend_html(names, color_map):
    return " &nbsp; ".join(
        f'<span style="display:inline-flex;align-items:center;margin-right:12px;">'
        f'<span style="display:inline-block;width:12px;height:12px;border-radius:50%;'
        f'background:{color_map.get(name, "#666666")};margin-right:5px;"></span>'
        f'{esc(name)}</span>'
        for name in names
    )


def hoiz_icon(name, size=25):
    """Einheitliche, farblose Line-Icons für die Oberfläche."""
    icons = {
        "polter": '<path d="M12 21c4.5-5.1 7-8.5 7-12a7 7 0 1 0-14 0c0 3.5 2.5 6.9 7 12Z"/><circle cx="12" cy="9" r="2.2"/><path d="M8.2 14.2h7.6M9.4 16.6h5.2"/>',
        "tree": '<path d="m12 2-4 6h2l-4 5.5h3L5.5 19h13L15 13.5h3L14 8h2l-4-6Z"/><path d="M12 19v3"/>',
        "truck": '<path d="M3 6h11v10H3zM14 10h4l3 3v3h-7z"/><circle cx="7" cy="18" r="2"/><circle cx="18" cy="18" r="2"/>',
        "mountain": '<path d="m3 20 6.5-10 3 4 2.5-4 6 10H3Z"/><path d="m8.2 12 1.3-2 1.4 1.9M14 12l1-2 1.4 2"/>',
        "import": '<path d="M12 3v12M7.5 10.5 12 15l4.5-4.5"/><path d="M5 19h14"/>',
        "search": '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m15.5 15.5 5 5"/>',
        "home": '<path d="m3 11 9-8 9 8"/><path d="M5 10v10h14V10M9 20v-6h6v6"/>',
        "private": '<path d="m3 20 6.5-10 3 4 2.5-4 6 10H3Z"/>',
        "file": '<path d="M6 2h8l4 4v16H6z"/><path d="M14 2v5h5M9 12h6M9 16h6"/>',
    }
    body = icons.get(name, icons["polter"])
    return f'<svg class="hoiz-line-icon" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{body}</svg>'

# ============================================================
# DIGITALER HOIZPLOTZ – NAVIGATION / DASHBOARD
# ============================================================
if "app_page" not in st.session_state:
    st.session_state["app_page"] = "Start"

app_page = st.session_state["app_page"]

# Neue Karteninstanz nur beim Betreten des Dashboards.
if app_page == "Start" and st.session_state.get("_dashboard_previous_page") != "Start":
    st.session_state["_dashboard_map_epoch"] = st.session_state.get("_dashboard_map_epoch", 0) + 1
st.session_state["_dashboard_previous_page"] = app_page

def go_page(page):
    st.session_state["app_page"] = page
    st.session_state.pop("_map_selected_polter_id", None)
    st.session_state.pop("_last_map_click_signature", None)
    if page == "Bereitstellung erstellen":
        st.session_state["_private_page_opened"] = True

# Zusätzliche Designschicht. Fachlogik, Karten und Marker bleiben unverändert.
st.markdown("""
<style>
.brand-shell{background:linear-gradient(135deg,#fbfaf5 0%,#eef2e8 100%);border:1px solid rgba(36,73,53,.12);border-radius:22px;padding:18px 22px;margin:2px 0 18px;box-shadow:0 10px 28px rgba(24,52,38,.08)}
.brand-kicker{font-size:.78rem;letter-spacing:.22em;text-transform:uppercase;color:#708b61;font-weight:700;margin-bottom:2px}
.brand-title{font-size:2.15rem;line-height:1.02;font-weight:800;color:#173426;letter-spacing:-.04em;margin:0}
.brand-sub{font-size:.93rem;color:#6b776f;margin-top:7px;letter-spacing:.04em}
.dash-section{font-size:1.12rem;font-weight:750;color:#173426;margin:6px 0 10px}
.metric-card{border:1px solid rgba(36,73,53,.11);border-radius:16px;padding:16px 17px;background:#fff;min-height:112px;box-shadow:0 5px 18px rgba(24,52,38,.055)}
.metric-icon{font-size:1.45rem;margin-bottom:5px}.metric-value{font-size:1.75rem;font-weight:800;color:#173426;line-height:1}.metric-label{font-size:.88rem;color:#5f6e65;margin-top:6px}.metric-note{font-size:.72rem;color:#8a958e;margin-top:5px}
.activity-card{border:1px solid rgba(36,73,53,.11);border-radius:16px;background:#fff;padding:7px 16px;box-shadow:0 5px 18px rgba(24,52,38,.05)}
.activity-row{display:flex;align-items:center;gap:12px;padding:11px 2px;border-bottom:1px solid rgba(36,73,53,.08)}.activity-row:last-child{border-bottom:none}.activity-badge{width:34px;height:34px;border-radius:50%;display:flex;align-items:center;justify-content:center;background:#eef4ea;font-size:1rem;flex:0 0 34px}.activity-main{flex:1}.activity-title{font-weight:700;color:#25372d;font-size:.9rem}.activity-sub{font-size:.76rem;color:#7b877f;margin-top:1px}.activity-time{font-size:.73rem;color:#8b968f;white-space:nowrap}
.quick-card{border:1px solid rgba(36,73,53,.10);border-radius:16px;padding:12px 14px;background:linear-gradient(135deg,#fff,#f6f8f3);margin-bottom:8px}
div[data-testid="stButton"] > button{transition:transform .12s ease,box-shadow .12s ease}div[data-testid="stButton"] > button:hover{transform:translateY(-1px);box-shadow:0 5px 14px rgba(24,52,38,.10)}
</style>
""", unsafe_allow_html=True)

st.markdown("""
<style>
[data-testid="stSidebar"]{background:linear-gradient(180deg,#eef1eb 0%,#dfe5e0 100%);border-right:1px solid rgba(23,52,38,.10)}
[data-testid="stSidebar"] .stButton>button{justify-content:flex-start;text-align:left;border:0;background:transparent;color:#193226;box-shadow:none;padding:.62rem .72rem}
[data-testid="stSidebar"] .stButton>button[kind="primary"]{background:#376c43;color:white;border-radius:9px}.side-brand-sub{text-align:center;font-size:.68rem;letter-spacing:.19em;color:#647269;margin-top:-8px}.side-separator{height:1px;background:rgba(23,52,38,.12);margin:18px 0}.side-user{font-size:.76rem;color:#68766d;line-height:1.45;margin:14px 4px 8px}.subpage-brand{display:flex;align-items:baseline;gap:14px;padding:.35rem 0 1rem}.subpage-brand b{font-size:1.45rem;color:#173426}.subpage-brand span{font-size:.76rem;letter-spacing:.12em;color:#7a817c;text-transform:uppercase}
.hoiz-hero{height:245px;border-radius:18px;background-size:cover;background-position:center;box-shadow:0 8px 30px rgba(28,52,39,.12);position:relative;overflow:hidden;margin-bottom:14px;border:1px solid rgba(40,70,50,.08)}.hero-copy{position:absolute;left:52px;top:27px}.hero-small{font-size:2rem;line-height:1;color:#315c46;font-weight:500}.hero-title{font-size:4.5rem;line-height:.95;font-weight:800;letter-spacing:-.055em;color:#6a3218}.hero-title span{color:#174d2a}.hero-line{width:210px;height:4px;background:#4c7e3c;margin:8px 0 13px;border-radius:4px}.hero-kicker{font-size:.82rem;letter-spacing:.28em;color:#253a30;font-weight:600}
.dash-metric{min-height:126px;border-radius:15px;padding:18px;background:#fff;border:1px solid rgba(39,68,51,.10);box-shadow:0 5px 18px rgba(32,56,43,.06);position:relative}.dash-icon{position:absolute;left:17px;top:18px;width:47px;height:47px;border-radius:12px;display:flex;align-items:center;justify-content:center;background:transparent;color:#202823;border:1px solid #d9dedb;box-shadow:none}.dash-metric.green .dash-icon,.dash-metric.brown .dash-icon,.dash-metric.blue .dash-icon{color:#202823;border-color:#d9dedb;background:transparent}.hoiz-line-icon{display:block;color:inherit}.dash-number{font-size:1.85rem;font-weight:800;color:#102c20;margin-left:62px}.dash-label{font-size:.98rem;color:#27382f;margin-left:62px}.dash-note{font-size:.72rem;color:#7b857f;margin-left:62px;margin-top:8px}.panel-heading{font-size:1.05rem;color:#142d22;padding:16px 13px 10px}.activity-box{background:#fff;border:1px solid rgba(39,68,51,.11);border-radius:13px;padding:4px 13px;min-height:430px;box-shadow:0 4px 15px rgba(32,56,43,.05)}.activity-line{display:grid;grid-template-columns:46px 1fr auto;gap:10px;align-items:center;padding:13px 0;border-bottom:1px solid #edf0ed}.activity-line:last-child{border-bottom:0}.activity-circle{width:40px;height:40px;border-radius:12px;display:flex;align-items:center;justify-content:center;background:transparent;color:#202823;border:1px solid #d9dedb}.activity-circle.green,.activity-circle.brown,.activity-circle.blue{color:#202823;border-color:#d9dedb;background:transparent}.activity-text{min-width:0;display:flex;flex-direction:column}.activity-text b{font-size:.82rem;color:#1d3027;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.activity-text span{font-size:.72rem;color:#7a847e;margin-top:3px}.activity-date{font-size:.67rem;color:#8a928d;white-space:nowrap}.activity-box.empty{display:flex;align-items:center;justify-content:center;color:#7d8881}.quick-heading{font-size:1.05rem;font-weight:750;color:#173426;margin:18px 0 8px}.quick-tile{min-height:82px;border-radius:13px;padding:15px;display:flex;align-items:center;gap:12px;border:1px solid rgba(39,68,51,.08)}.quick-tile.green{background:#f0f6ec}.quick-tile.blue{background:#eef5fb}.quick-tile.brown{background:#f8f0e8}.quick-tile.slate{background:#edf3f5}.quick-icon{width:44px;height:44px;border-radius:12px;display:flex;align-items:center;justify-content:center;background:transparent;color:#202823;border:1px solid #d9dedb;box-shadow:none}.quick-tile.blue .quick-icon,.quick-tile.brown .quick-icon,.quick-tile.slate .quick-icon{color:#202823;border-color:#d9dedb;background:transparent}.quick-tile b{display:block;color:#173426;font-size:.88rem}.quick-tile span{display:block;color:#758078;font-size:.71rem;margin-top:4px}
@media(max-width:900px){.hoiz-hero{height:205px}.hero-copy{left:28px;top:28px}.hero-title{font-size:3.25rem}.hero-small{font-size:1.5rem}.activity-date{display:none}.dash-note{display:none}}
</style>
""", unsafe_allow_html=True)

logo_path = APP_DIR / "digitaler_hoizplotz_logo.png"


@st.cache_data(show_spinner=False)
def _logo_b64(path, mtime):
    """Logo nur einmal einlesen/kodieren statt bei jedem Klick."""
    return base64.b64encode(Path(path).read_bytes()).decode("ascii")
hero_path = APP_DIR / "digitaler_hoizplotz_hero_final.jpg"

# Die große Navigation erscheint nur am Dashboard.
if app_page == "Start":
    with st.sidebar:
        if logo_path.exists():
            st.image(str(logo_path), width="stretch")
        st.markdown("<div class='side-brand-sub'>RUNDHOLZ DIGITAL VERWALTEN</div>", unsafe_allow_html=True)
        nav_items = [("Start","⌂","Startseite"),("Polter verwalten","⌕","Polter verwalten"),("Bereitstellung erstellen","⛰","Private Bereitstellung"),("Bereitstellung einlesen","⇩","PDF-Import"),("Abfuhr","🚚","Abfuhr")]
        for page, icon, label in nav_items:
            if st.button(f"{icon}  {label}", key=f"side_nav_{page}", type="primary" if app_page == page else "secondary", width="stretch"):
                go_page(page); st.rerun()
        st.markdown("<div class='side-separator'></div>", unsafe_allow_html=True)
        if st.button("💾  Backup", key="side_backup", width="stretch"):
            backup_center()
        if SB:
            st.markdown(f"<div class='side-user'>Angemeldet als<br><b>{esc(current_user_email())}</b></div>", unsafe_allow_html=True)
            if st.button("↪  Abmelden", key="logout_user", width="stretch"):
                sign_out_user(); st.rerun()
else:
    # Polter verwalten und Abfuhr behalten die bestehende Filter-Sidebar.
    # Private Bereitstellung und PDF-Import nutzen dagegen die volle Breite.
    if app_page in ("Bereitstellung erstellen", "Bereitstellung einlesen"):
        st.markdown("""
        <style>
        section[data-testid="stSidebar"] {display:none !important;}
        [data-testid="stSidebarCollapsedControl"] {display:none !important;}
        .block-container {max-width:100% !important;padding-left:2rem !important;padding-right:2rem !important;padding-top:.8rem !important;}
        </style>
        """, unsafe_allow_html=True)

    st.markdown("""
    <style>
    .work-brand{display:flex;align-items:center;gap:18px;min-height:102px}
    .work-brand-logo{width:96px;height:96px;object-fit:contain;border-radius:18px}
    .work-brand-title{font-size:2.05rem;font-weight:800;color:#173426;letter-spacing:-.04em;line-height:1}
    .work-brand-sub{font-size:.76rem;color:#708b61;letter-spacing:.19em;font-weight:700;margin-top:8px}
    </style>
    """, unsafe_allow_html=True)
    top_brand, top_actions = st.columns([7.6,2.4], vertical_alignment="center")
    with top_brand:
        if logo_path.exists():
            logo_b64 = _logo_b64(str(logo_path), logo_path.stat().st_mtime)
            st.markdown(f"""<div class="work-brand"><img class="work-brand-logo" src="data:image/png;base64,{logo_b64}"><div><div class="work-brand-title">Digitaler Hoizplotz</div><div class="work-brand-sub">RUNDHOLZ DIGITAL VERWALTEN</div></div></div>""", unsafe_allow_html=True)
        else:
            st.markdown("""<div class="work-brand"><div style="font-size:2.5rem">🪵</div><div><div class="work-brand-title">Digitaler Hoizplotz</div><div class="work-brand-sub">RUNDHOLZ DIGITAL VERWALTEN</div></div></div>""", unsafe_allow_html=True)
    with top_actions:
        a1, a2 = st.columns(2)
        with a1:
            if st.button("⌂ Dashboard", key="go_home_top", type="primary", width="stretch"):
                go_page("Start"); st.rerun()
        with a2:
            if st.button("💾 Backup", key="work_backup", width="stretch"):
                backup_center()
    if SB:
        user_c, logout_c = st.columns([8.7,1.3], vertical_alignment="center")
        with user_c:
            st.caption(f"Angemeldet als {current_user_email()}")
        with logout_c:
            if st.button("↪ Abmelden", key="work_logout", width="stretch"):
                sign_out_user(); st.rerun()


# Alle Dashboard-Stile in EINEM Block (vorher 7 einzelne Aufrufe; Reihenfolge unverändert).
st.markdown("""
<style>.hoiz-hero{
    background-size:cover !important;
    background-position:center center !important;
    background-repeat:no-repeat !important;
    height:330px !important;
    border-radius:18px !important;
}
.dash-metric,
.dash-metric.green,
.dash-metric.brown,
.dash-metric.blue{
    background:linear-gradient(145deg,#f5f9f2 0%,#edf5e9 100%) !important;
    border:1px solid #d5e2d1 !important;
    box-shadow:0 5px 16px rgba(45,78,54,.07) !important;
}
.dash-metric .dash-icon,
.dash-metric.green .dash-icon,
.dash-metric.brown .dash-icon,
.dash-metric.blue .dash-icon{
    background:rgba(255,255,255,.46) !important;
    color:#26312b !important;
    border-color:#b9cdb6 !important;
}
.hoiz-hero{height:330px !important;background-size:cover !important;background-position:center center !important;}
.hoiz-hero .hero-title,
.hoiz-hero .hero-sub,
.hoiz-hero .hero-brand,
.hoiz-hero .hero-kicker{display:none !important;}
/* FINALER DASHBOARD-HEADER: Bild vollständig, unverfälscht und ohne Overlay */
.hoiz-hero{
    height:auto !important;
    min-height:0 !important;
    aspect-ratio: 2.7777778 / 1 !important;
    background-size:contain !important;
    background-position:center center !important;
    background-repeat:no-repeat !important;
    background-color:transparent !important;
    border-radius:18px !important;
    box-shadow:0 8px 24px rgba(32,56,43,.10) !important;
}
.hoiz-hero::before,
.hoiz-hero::after{
    display:none !important;
    content:none !important;
}
.hoiz-hero .hero-title,
.hoiz-hero .hero-sub,
.hoiz-hero .hero-brand,
.hoiz-hero .hero-kicker,
.hoiz-hero .hero-copy,
.hoiz-hero .hero-overlay{
    display:none !important;
}
/* Hero absolut klar und unverfälscht */
.hoiz-hero{
    opacity:1 !important;
    filter:none !important;
    -webkit-filter:none !important;
    background-blend-mode:normal !important;
}
.hoiz-hero::before,
.hoiz-hero::after{
    display:none !important;
    opacity:0 !important;
    background:none !important;
    background-image:none !important;
    content:none !important;
}
/* Dashboard näher an den oberen Rand */
[data-testid="stMainBlockContainer"]{
    padding-top:0.45rem !important;
}
.hoiz-hero{
    margin-top:0 !important;
    background-image:none;
    background-size:contain !important;
    background-position:center top !important;
    background-repeat:no-repeat !important;
    opacity:1 !important;
    filter:none !important;
    -webkit-filter:none !important;
    background-blend-mode:normal !important;
}
/* Dashboard-Hero maximal nach oben */
[data-testid="stAppViewContainer"] > .main,
[data-testid="stMain"],
.main{
    padding-top:0 !important;
    margin-top:0 !important;
}
[data-testid="stMainBlockContainer"],
.block-container{
    padding-top:0 !important;
    margin-top:0 !important;
}
.hoiz-hero{
    margin-top:-0.15rem !important;
}
.dashboard-clean-head{
    padding:.7rem 0 1rem 0;
    border-bottom:1px solid #dbe5d8;
    margin-bottom:1.15rem;
}
.dashboard-clean-title{
    font-size:2.15rem;
    line-height:1;
    font-weight:800;
    letter-spacing:-.045em;
    color:#173426;
}
.dashboard-clean-sub{
    margin-top:.55rem;
    font-size:.72rem;
    font-weight:700;
    letter-spacing:.20em;
    color:#71866f;
}
</style>
""", unsafe_allow_html=True)

if app_page == "Start":
    dash_df = df_all().copy()
    if not dash_df.empty:
        dash_df["status"] = dash_df["status"].fillna("").replace({"Erledigt":"Abgefahren", "":"Offen"})
        dash_df["lieferant"] = dash_df["lieferant"].fillna("").astype(str).map(normalize_supplier_name)
        dash_done = ist_abgefahren(dash_df)
        total_count = len(dash_df)
        completed_count = int(dash_done.sum())
        active_count = int((~dash_done).sum())
        private_count = int(dash_df["quelle_datei"].fillna("").astype(str).str.contains("Private Bauernpartie", case=False, regex=False).sum())
    else:
        dash_done = pd.Series(dtype=bool)
        total_count = active_count = completed_count = private_count = 0

    st.markdown('''
    <div class="dashboard-clean-head">
      <div class="dashboard-clean-title">Digitaler Hoizplotz</div>
      <div class="dashboard-clean-sub">RUNDHOLZ DIGITAL VERWALTEN</div>
    </div>
    ''', unsafe_allow_html=True)

    m1,m2,m3,m4=st.columns(4,gap="small")
    cards=[(m1,hoiz_icon("polter"),total_count,"Polter gesamt","Gesamter Datenbestand","brown"),(m2,hoiz_icon("tree"),active_count,"Aktuell im Bestand","Offen oder teilweise abgefahren","green"),(m3,hoiz_icon("truck"),completed_count,"Abgefahren","Vollständig abgeschlossen","brown"),(m4,hoiz_icon("mountain"),private_count,"Private Bereitstellungen","Manuell angelegte Polter","blue")]
    for col,icon,val,label,note,tone in cards:
        with col: st.markdown(f'<div class="dash-metric {tone}"><div class="dash-icon">{icon}</div><div class="dash-number">{val}</div><div class="dash-label">{label}</div><div class="dash-note">{note}</div></div>', unsafe_allow_html=True)

    map_col,act_col=st.columns([1.62,1.0],gap="medium")
    with map_col:
        st.markdown("<div class='panel-heading'>🗺️ <b>Polter auf der Karte</b></div>",unsafe_allow_html=True)
        map_pts = valid_points(dash_df[~dash_done]) if not dash_df.empty else pd.DataFrame()
        dashboard_map_key = f"dashboard_polter_map_{st.session_state.get('_dashboard_map_epoch', 0)}"
        if map_pts.empty:
            st.info("Aktuell sind keine offenen Polter mit Standort vorhanden.")
            mp = folium.Map(location=MAP_CENTER, zoom_start=MAP_ZOOM, tiles="OpenStreetMap")
        else:
            colors = fixed_supplier_colors(dash_df["lieferant"].tolist())
            mp = build_polter_map(map_pts, colors, size=38, detailed=False, scale_markers=False)
        st_folium(mp, use_container_width=True, height=430, key=dashboard_map_key, returned_objects=[])

    with act_col:
        st.markdown("<div class='panel-heading'>◷ <b>Letzte Aktivitäten</b></div>",unsafe_allow_html=True)
        activities=[]
        try:
            adf = df_abfuhren(limit=12)
        except Exception:
            log.exception("Abfuhren für Dashboard konnten nicht geladen werden")
            adf = pd.DataFrame()
        lookup = (
            dict(zip(pd.to_numeric(dash_df["id"], errors="coerce").dropna().astype(int),
                     dash_df.loc[dash_df["id"].notna(), "polter_nr"].fillna("").astype(str)))
            if not dash_df.empty else {}
        )
        if not adf.empty:
            for r in adf.head(12).to_dict(orient="records"):
                ts=pd.to_datetime(r.get("gebucht_am"),errors="coerce",utc=True)
                if pd.isna(ts): continue
                pid=int(r.get("polter_id")) if pd.notna(r.get("polter_id")) else 0; nr=lookup.get(pid,str(pid)); rest=float(r.get("rest_rm") or 0)
                activities.append((int(ts.value),ts,hoiz_icon("truck",22),f"Polter {esc(nr)} – {'Abfuhr abgeschlossen' if rest<=.0005 else 'Teilabfuhr erfasst'}",f"{float(r.get('abgefahren_rm') or 0):.1f} RM abgefahren","brown"))
        if not dash_df.empty:
            # Nur die 6 neuesten Importe betrachten statt alle Polter einzeln.
            imp = dash_df[["polter_nr","quelle_datei","lieferant"]].copy()
            imp["_ts"] = pd.to_datetime(dash_df["importiert_am"], errors="coerce", utc=True)
            imp = imp.dropna(subset=["_ts"]).nlargest(6, "_ts")
            for r in imp.to_dict(orient="records"):
                ts = r["_ts"]
                nr=str(r.get("polter_nr") or ""); private="Private Bauernpartie" in str(r.get("quelle_datei") or "")
                activities.append((int(ts.value),ts,hoiz_icon("mountain",22) if private else hoiz_icon("import",22),f"Polter {esc(nr)} – {'Privat erstellt' if private else 'Neu importiert'}",esc(r.get("lieferant") or ""),"blue" if private else "green"))
        activities=sorted(activities,key=lambda x:x[0],reverse=True)[:6]
        if activities:
            rows=[]
            for _,ts,icon,title,sub,tone in activities:
                try: when=ts.tz_convert("Europe/Vienna").strftime("%d.%m.%Y  %H:%M")
                except Exception: when=ts.strftime("%d.%m.%Y  %H:%M")
                rows.append(f'<div class="activity-line"><div class="activity-circle {tone}">{icon}</div><div class="activity-text"><b>{title}</b><span>{sub}</span></div><div class="activity-date">{when}</div></div>')
            st.markdown("<div class='activity-box'>"+"".join(rows)+"</div>",unsafe_allow_html=True)
        else: st.markdown("<div class='activity-box empty'>Noch keine Aktivitäten vorhanden.</div>",unsafe_allow_html=True)

    st.markdown("<div class='quick-heading'>Schnellzugriff</div>",unsafe_allow_html=True)
    q1,q2,q3,q4=st.columns(4,gap="small")
    quick=[(q1,hoiz_icon("mountain"),"Private Bereitstellung","Manuell erfassen","Bereitstellung erstellen","green"),(q2,hoiz_icon("import"),"PDF-Import","Bereitstellungen einlesen","Bereitstellung einlesen","blue"),(q3,hoiz_icon("truck"),"Abfuhr","Abfuhr erfassen","Abfuhr","brown"),(q4,hoiz_icon("search"),"Polter verwalten","Bestände & Karte","Polter verwalten","slate")]
    for col,icon,title,sub,page,tone in quick:
        with col:
            st.markdown(f"<div class='quick-tile {tone}'><div class='quick-icon'>{icon}</div><div><b>{title}</b><span>{sub}</span></div></div>",unsafe_allow_html=True)
            if st.button(title,key=f"dash_quick_{page}_{title}",width="stretch"): go_page(page); st.rerun()
    st.stop()

if app_page == "Bereitstellung erstellen":
    st.markdown("## Private Bereitstellung")
    st.caption("Private Bauernpartie direkt in der Digitaler Hoizplotz anlegen.")

    if st.session_state.pop("_private_page_opened", False):
        private_bereitstellung_dialog()

    with st.container(border=True):
        st.markdown("### Private Bereitstellung")
        st.caption(
            "Die Maske wird beim Öffnen dieses Bereichs automatisch angezeigt. "
            "Falls du sie geschlossen hast, kannst du sie hier erneut öffnen."
        )
        if st.button("＋ Private Bereitstellung erstellen", key="reopen_private_bereitstellung",
                     type="primary", width="stretch"):
            private_bereitstellung_dialog()

    st.stop()

if app_page == "Bereitstellung einlesen":
    st.markdown("## PDF-Import")
    st.caption("PDF-Bereitstellungen wie bisher per Drag & Drop importieren.")

    with st.container(border=True):
        uploads = st.file_uploader(
            "Bereitstellungen hier hineinziehen",
            type=["pdf"],
            accept_multiple_files=True,
            key="page_pdf_uploads"
        )

        if uploads and st.button("PDFs einlesen", type="primary", key="page_pdf_import"):
            results = []
            for f in uploads:
                try:
                    data = f.getvalue()
                    pages = pages_from_bytes(data)
                    rows, fmt, attempts = parse_pdf_bytes(data, f.name, pages=pages)
                    check = pruefe_pdf_vollstaendigkeit(data, f.name, rows, fmt, pages=pages)
                    if check["state"] in ("partial", "error"):
                        # Bei unvollständiger Erkennung NICHT teilweise speichern.
                        results.append({"filename":f.name,"state":"partial",
                                        "message":"IMPORT GESTOPPT – " + check["message"]})
                        continue
                    if check["state"] == "unverified":
                        # Keine automatische Speicherung, wenn die vollständige
                        # Erfassung nicht unabhängig verifiziert werden kann.
                        results.append({"filename":f.name,"state":"partial",
                                        "message":"IMPORT GESTOPPT – " + check["message"]})
                        continue
                    added = save_rows(rows)
                    outside = sum(
                        1 for r in rows
                        if r.get("lat") is not None and r.get("lon") is not None
                        and not koordinaten_plausibel(r.get("lat"), r.get("lon"))
                    )
                    if outside:
                        check = dict(check, message=check["message"] + (
                            f" ⚠️ {outside} Polter haben Koordinaten außerhalb von Bayern/Österreich – "
                            "bitte unter „Polter verwalten“ prüfen."
                        ))
                    if added == 0:
                        results.append({"filename":f.name,"state":"duplicate",
                                        "message":check["message"] + " Bereits vollständig vorhanden (Duplikat)."})
                    elif added < len(rows):
                        results.append({"filename":f.name,"state":"warning",
                                        "message":check["message"] + f" {added} neu gespeichert, {len(rows)-added} bereits vorhanden."})
                    else:
                        results.append({"filename":f.name,"state":"warning" if outside else "success",
                                        "message":check["message"] + f" {added} Polter gespeichert."})
                except Exception as exc:
                    results.append({"filename":f.name,"state":"error",
                                    "message":f"Importfehler – nichts bestätigt: {exc}"})
            st.session_state["_pdf_import_feedback"] = results
            st.rerun()

        feedback = st.session_state.get("_pdf_import_feedback", [])
        if feedback:
            st.caption("Importprotokoll – bleibt sichtbar, bis ein neuer Import gestartet wird.")
            for item in feedback:
                msg = f'**{item["filename"]}** – {item["message"]}'
                if item["state"] == "success":
                    st.success("✅ " + msg)
                elif item["state"] in ("partial", "warning", "duplicate"):
                    st.warning("🟠 " + msg)
                else:
                    st.error("❌ " + msg)

    st.stop()

df = df_all()

# Alte, bereits importierte Frächterwerte aus früheren Versionen in der Anzeige bereinigen.
# Beispiel: "0182 Astner" und "0183 Astner" werden beide als "Astner" behandelt.
if not df.empty and "fraechter" in df.columns:
    df["fraechter"] = (
        df["fraechter"]
        .fillna("")
        .astype(str)
        .str.replace(r"^\d{3,6}\s+", "", regex=True)
        .str.strip()
    )
    # PDFs ohne angegebenen/erkennbaren Frächter dürfen nicht aus dem
    # Frächterfilter und damit aus "Polter bearbeiten" verschwinden.
    df.loc[df["fraechter"] == "", "fraechter"] = "Nicht angegeben"

# Alte Statusbezeichnung aus früheren Versionen kompatibel übernehmen.
if not df.empty and "status" in df.columns:
    df["status"] = (
        df["status"]
        .fillna("")
        .replace({"Erledigt": "Abgefahren", "": "Offen"})
    )

# Lieferanten vereinheitlichen:
# "Stadtwerke München EW" und "Stadtwerke München Wasser"
# werden als derselbe Lieferant behandelt.
if not df.empty and "lieferant" in df.columns:
    df["lieferant"] = df["lieferant"].fillna("").astype(str).map(normalize_supplier_name)

if df.empty:
    st.info("Noch keine Polter gespeichert.")
    st.stop()

# Abfuhrstatus EINMAL für alle Polter berechnen (vektorisiert) und überall
# verwenden: Karte, Kennzahlen, Listen und "Abfuhr anlegen" sind damit
# immer gleich (früher: Karte nach Statusspalte, Listen nach Restmenge).
df["abfuhrstatus"] = abfuhrstatus_series(df)
df["_abgefahren"] = ist_abgefahren(df)

# ---------- Lieferantenfilter ----------
# ------------------------------------------------------------
# Professionelle Filterleiste – kompakte Forst-Optik
# ------------------------------------------------------------
supplier_values = sorted([x for x in df["lieferant"].fillna("").unique().tolist() if x])
fraechter_values = sorted([x for x in df["fraechter"].fillna("").unique().tolist() if x])
wood_values = sorted([x for x in df["holzart"].fillna("").unique().tolist() if x])
length_values = sorted([float(x) for x in df["laenge_m"].dropna().unique().tolist()])
status_values = ["Offen","Eingeplant","In Abfuhr","Teilweise abgefahren","Abgefahren"]

FILTER_KEYS = [
    "filter_search",
    "filter_supplier_single",
    "filter_carrier_single",
    "filter_status_single",
    "filter_wood_single",
    "filter_length_single",
]

def reset_filters():
    # Alte Multiselect-Zustände aus früheren App-Versionen ebenfalls entfernen.
    for key in FILTER_KEYS + [
        "filter_supplier","filter_carrier","filter_status","filter_wood","filter_length"
    ]:
        st.session_state.pop(key, None)

with st.sidebar:
    st.markdown('<div class="filter-title">🌲 Hoizplotzfilter</div>', unsafe_allow_html=True)
    st.markdown(
        '<div class="filter-subtitle">Polter nach Partner, Sortiment und Abfuhrstatus filtern.</div>',
        unsafe_allow_html=True
    )

    search = st.text_input(
        "Schnellsuche",
        placeholder="Bereitstellung, Polter, Lagerort …",
        key="filter_search",
        help="Durchsucht Bereitstellung, Lieferant, Frächter, Polter, Lagerort und Bemerkungen."
    )

    with st.container(border=True):
        st.markdown("**🏢 Partner & Transport**")

        supplier_single = st.selectbox(
            "Lieferant",
            ["Alle Lieferanten"] + supplier_values,
            index=0,
            key="filter_supplier_single"
        )

        fraechter_single = st.selectbox(
            "Frächter",
            ["Alle Frächter"] + fraechter_values,
            index=0,
            key="filter_carrier_single"
        )

    with st.container(border=True):
        st.markdown("**🪵 Holz & Sortiment**")

        wood_single = st.selectbox(
            "Holzart",
            ["Alle Holzarten"] + wood_values,
            index=0,
            key="filter_wood_single"
        )

        length_options = ["Alle Längen"] + length_values
        length_single = st.selectbox(
            "Länge",
            length_options,
            index=0,
            key="filter_length_single",
            format_func=lambda x: x if isinstance(x, str) else f"{x:g} m"
        )

    with st.container(border=True):
        st.markdown("**🚚 Abfuhrstatus**")

        status_single = st.selectbox(
            "Status",
            ["Alle Status"] + status_values,
            index=0,
            key="filter_status_single"
        )

    active_filter_count = (
        int(bool(search.strip()))
        + int(supplier_single != "Alle Lieferanten")
        + int(fraechter_single != "Alle Frächter")
        + int(wood_single != "Alle Holzarten")
        + int(length_single != "Alle Längen")
        + int(status_single != "Alle Status")
    )

    if active_filter_count:
        st.markdown(
            f'<div class="filter-summary">✓ {active_filter_count} Filter aktiv</div>',
            unsafe_allow_html=True
        )
        st.button(
            "↺ Alle Filter zurücksetzen",
            on_click=reset_filters,
            width="stretch"
        )
    else:
        st.caption("Alle Daten werden angezeigt.")

# Einheitliche Variablen für die bestehende Filterlogik.
supplier_choice = [] if supplier_single == "Alle Lieferanten" else [supplier_single]
fraechter_choice = [] if fraechter_single == "Alle Frächter" else [fraechter_single]
wood_choice = [] if wood_single == "Alle Holzarten" else [wood_single]
length_choice = [] if length_single == "Alle Längen" else [length_single]
status_choice = [] if status_single == "Alle Status" else [status_single]

# Dieselbe dauerhafte Farbzuordnung für alle Karten, Listen und Legenden.
supplier_color_map = fixed_supplier_colors(supplier_values)


@functools.lru_cache(maxsize=512)
def polter_list_icon_data_uri(color):
    """
    Kleine SVG-Version desselben Pins für die Tabellen.
    """
    svg = f"""
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 78">
      <path d="M32 3 C15.5 3 5 14.2 5 29.5 C5 44 17 57.2 32 75
               C47 57.2 59 44 59 29.5 C59 14.2 48.5 3 32 3 Z"
            fill="{color}" stroke="#F5F1E7" stroke-width="3"/>
      <g stroke="#F5F1E7" stroke-width="2.5" fill="none">
        <circle cx="32" cy="24" r="4.4"/>
        <circle cx="26" cy="33" r="4.4"/>
        <circle cx="38" cy="33" r="4.4"/>
        <circle cx="20" cy="42" r="4.4"/>
        <circle cx="32" cy="42" r="4.4"/>
        <circle cx="44" cy="42" r="4.4"/>
      </g>
    </svg>
    """
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


view = df.copy()

# Leere Auswahl = keine Einschränkung / alle anzeigen.
if supplier_choice:
    view = view[view["lieferant"].isin(supplier_choice)]

if fraechter_choice:
    view = view[view["fraechter"].isin(fraechter_choice)]

if status_choice:
    view = view[view["status"].isin(status_choice)]

if wood_choice:
    view = view[view["holzart"].isin(wood_choice)]

if length_choice:
    view = view[view["laenge_m"].isin(length_choice)]

if search.strip():
    q = search.lower()

    # Erst in ALLEN Daten suchen, damit bereits abgefahrene Polter erkannt werden,
    # auch wenn sie in der aktuellen Karten-/Statusansicht nicht mehr sichtbar sind.
    full_search_mask = pd.Series(False, index=df.index)
    for c in [
        "bereitstellung","lieferant","fraechter","holzliste","hab","los",
        "polter_nr","lagerort","waldort","bemerkung"
    ]:
        full_search_mask |= (
            df[c]
            .fillna("")
            .astype(str)
            .str.lower()
            .str.contains(q, regex=False)
        )

    full_search_hits = df[full_search_mask]
    if not full_search_hits.empty:
        abgefahren_hits = full_search_hits[
            full_search_hits["abfuhrstatus"] == "Abgefahren"
        ].copy()

        # Nur anzeigen, wenn die Suche tatsächlich mindestens einen abgefahrenen
        # Polter trifft. So wird der Hinweis nicht bei jeder Eingabe eingeblendet.
        if not abgefahren_hits.empty:
            # Kompakte, eindeutige Bezeichnungen für bis zu 3 Treffer.
            names = []
            for _, rr in abgefahren_hits.head(3).iterrows():
                parts = [
                    str(rr.get("bereitstellung") or "").strip(),
                    str(rr.get("holzliste") or "").strip(),
                    str(rr.get("los") or "").strip(),
                    str(rr.get("polter_nr") or "").strip(),
                ]
                parts = [p for p in parts if p]
                names.append(" / ".join(parts))

            suffix = ""
            if len(abgefahren_hits) > 3:
                suffix = f" (+{len(abgefahren_hits) - 3} weitere)"

            # Toast nur einmal pro Suchbegriff – nicht bei jedem Klick erneut.
            if st.session_state.get("_last_toast_search") != q:
                st.session_state["_last_toast_search"] = q
                st.toast(
                    "Bereits abgefahren: " + " | ".join(names) + suffix,
                    icon="✅"
                )
            st.warning(
                "Die Schnellsuche trifft auf mindestens einen Polter, der bereits "
                "vollständig abgefahren wurde."
            )

    # Danach die sichtbare Ansicht filtern (Suchmaske wird wiederverwendet).
    view = view[full_search_mask.reindex(view.index, fill_value=False)]


if app_page == "Polter verwalten":
    st.markdown("## Polter verwalten")
    # Oben getrennte Kennzahlen für aktive und bereits abgefahrene Polter.
    offen_counter = view[~view["_abgefahren"]]
    abgefahren_counter = view[view["_abgefahren"]]

    # Erste Zeile: noch nicht abgefahren
    st.markdown("### Noch nicht abgefahren")
    m1, m2, m3 = st.columns(3)
    m1.metric(
        "Polter",
        len(offen_counter),
        help="Anzahl der offenen und teilweise abgefahrenen Polter."
    )
    m2.metric(
        "RM aktuell",
        f"{offen_counter['menge_rm_aktuell'].fillna(0).sum():,.1f}"
    )
    m3.metric(
        "FM / EFm aktuell",
        f"{offen_counter['kubatur_fm_aktuell'].fillna(0).sum():,.1f}"
    )

    # Zweite Zeile: abgefahren
    st.markdown("### Abgefahren")
    m4, m5, m6 = st.columns(3)
    m4.metric(
        "Polter",
        len(abgefahren_counter),
        help="Anzahl der vollständig abgefahrenen Polter."
    )
    m5.metric(
        "RM abgefahren",
        f"{(abgefahren_counter['menge_rm_original'].fillna(0) - abgefahren_counter['menge_rm_aktuell'].fillna(0)).sum():,.1f}"
    )
    m6.metric(
        "FM / EFm abgefahren",
        f"{(abgefahren_counter['kubatur_fm_original'].fillna(0) - abgefahren_counter['kubatur_fm_aktuell'].fillna(0)).sum():,.1f}"
    )


    # Bereits gespeicherte Polter mit vertauschten Koordinaten (Pin in Afrika)
    # erkennen und auf Knopfdruck richtigstellen.
    swapped_mask = pd.Series(
        [koordinaten_vertauscht(a, b) for a, b in zip(df["lat"], df["lon"])],
        index=df.index, dtype=bool
    ) if not df.empty else pd.Series(dtype=bool)
    swapped = df[swapped_mask]
    if not swapped.empty:
        with st.container(border=True):
            st.warning(
                f"📍 {len(swapped)} gespeicherte Polter haben vertauschte Koordinaten "
                "(Breiten- und Längengrad verdreht – der Pin liegt deshalb in Afrika)."
            )
            st.caption(", ".join(
                sorted({f"{_txt(b)} ({_txt(l)})" for b, l in zip(swapped["bereitstellung"], swapped["lieferant"])})
            ))
            if st.button("Koordinaten automatisch korrigieren", type="primary", key="fix_swapped_coords"):
                for rec in swapped[["id", "lat", "lon"]].to_dict(orient="records"):
                    update_polter_coordinates(rec["id"], rec["lon"], rec["lat"])
                st.success(f"✅ {len(swapped)} Polter korrigiert.")
                st.rerun()

    with st.container(border=True):
        st.subheader("2. Karte")

        map_view = view[~view["_abgefahren"]]
        pts = valid_points(map_view)
        missing = len(map_view) - len(pts)

        visible_suppliers = sorted([x for x in map_view["lieferant"].dropna().unique() if x])
        if visible_suppliers:
            st.markdown(supplier_legend_html(visible_suppliers, supplier_color_map), unsafe_allow_html=True)

        abgefahren_count = int(view["_abgefahren"].sum())
        if abgefahren_count:
            st.caption(f"{abgefahren_count} abgefahrene Polter sind ausgeblendet.")
        if missing:
            st.caption(
                f"{missing} aktive Polter haben noch keine numerischen GPS-Koordinaten. "
                "Diese können unten unter „Bereitstellungen ohne Koordinaten“ "
                "oder im Bereich „Abfuhr“ manuell gesetzt werden."
            )

        # Reine Übersichtskarte: Klicks lösen hier keinen Neuaufbau der Seite aus.
        st_folium(
            build_polter_map(pts, supplier_color_map, size=42, detailed=True),
            use_container_width=True,
            height=610,
            key="polter_map_polter_verwalten",
            returned_objects=[]
        )


    # ----------------------------------------------------------
    # Bereitstellungen ohne Koordinaten
    # ----------------------------------------------------------
    st.markdown("### 📍 Bereitstellungen ohne Koordinaten")

    # Nur aktive (noch nicht vollständig abgefahrene) Polter berücksichtigen.
    # Vollständig abgefahrene Polter/Bereitstellungen werden hier nicht mehr angezeigt.
    no_coord = df[
        (df["lat"].isna() | df["lon"].isna()) & ~df["_abgefahren"]
    ].copy()

    if no_coord.empty:
        st.success(
            "✅ Alle noch nicht abgefahrenen Bereitstellungen haben vollständige GPS-Koordinaten."
        )
    else:
        # Leere Werte vereinheitlichen, sonst passen Auswahl und Filter nicht
        # zusammen ("nan" vs. "") und die Polterauswahl bleibt leer.
        for _c in ["lieferant", "fraechter", "bereitstellung"]:
            no_coord[_c] = no_coord[_c].fillna("").astype(str)

        no_coord_summary = (
            no_coord.groupby(
                ["lieferant", "fraechter", "bereitstellung"],
                dropna=False
            )
            .agg(
                Polter_ohne_Koordinaten=("id", "count"),
                RM_aktuell=("menge_rm_aktuell", "sum"),
                FM_aktuell=("kubatur_fm_aktuell", "sum")
            )
            .reset_index()
            .sort_values(["lieferant", "bereitstellung"], na_position="last")
        )

        st.caption(
            "Es werden nur noch nicht vollständig abgefahrene Bereitstellungen angezeigt. "
            "Bereitstellung auswählen und anschließend den fehlenden Poltern direkt auf der Karte "
            "einen Standort zuweisen."
        )

        coord_options = {}
        for _, rr in no_coord_summary.iterrows():
            label = (
                f"{rr['lieferant'] or '-'} · {rr['fraechter'] or '-'} · "
                f"{rr['bereitstellung'] or '-'} · {int(rr['Polter_ohne_Koordinaten'])} "
                f"Polter ohne Koordinaten"
            )
            coord_options[label] = (
                str(rr["lieferant"]),
                str(rr["fraechter"]),
                str(rr["bereitstellung"])
            )

        selected_coord_group = st.selectbox(
            "Bereitstellung auswählen",
            list(coord_options.keys()),
            key="manage_missing_coord_group"
        )
        sel_supplier, sel_carrier, sel_bereit = coord_options[selected_coord_group]

        group_missing = no_coord[
            no_coord["lieferant"].fillna("").astype(str).eq(sel_supplier)
            & no_coord["fraechter"].fillna("").astype(str).eq(sel_carrier)
            & no_coord["bereitstellung"].fillna("").astype(str).eq(sel_bereit)
        ].copy().sort_values("id")

        polter_options = {}
        for _, rr in group_missing.iterrows():
            rm_txt = rr["menge_rm_aktuell"]
            rm_txt = f"{float(rm_txt):.3f} RM" if pd.notna(rm_txt) else "– RM"
            polter_label = (
                f"Polter {_txt(rr['polter_nr'])}"
                f" · Liste {_txt(rr['holzliste'])}"
                f" · Los {_txt(rr['los'])}"
                f" · {rm_txt} · ID {int(rr['id'])}"
            )
            polter_options[polter_label] = int(rr["id"])

        selected_missing_polter = st.selectbox(
            "Polter ohne Koordinaten",
            list(polter_options.keys()),
            key="manage_missing_coord_polter"
        )
        missing_pid = polter_options[selected_missing_polter]

        st.markdown("#### 📍 Standort auf der Karte auswählen")
        st.caption(
            "Klicke auf den tatsächlichen Lagerplatz. Der Standort wird zuerst nur "
            "vorgemerkt und erst mit „Koordinaten speichern“ übernommen."
        )

        # Sinnvoller Kartenmittelpunkt: vorhandene Polter derselben Bereitstellung,
        # sonst alle vorhandenen Polter, sonst neutraler Startpunkt.
        same_group = df[
            df["lieferant"].fillna("").astype(str).eq(sel_supplier)
            & df["fraechter"].fillna("").astype(str).eq(sel_carrier)
            & df["bereitstellung"].fillna("").astype(str).eq(sel_bereit)
        ].dropna(subset=["lat", "lon"])

        if not same_group.empty:
            coord_center = [
                float(same_group["lat"].mean()),
                float(same_group["lon"].mean())
            ]
            coord_zoom = 13
        else:
            all_coord_pts = df.dropna(subset=["lat", "lon"])
            if not all_coord_pts.empty:
                coord_center = [
                    float(all_coord_pts["lat"].mean()),
                    float(all_coord_pts["lon"].mean())
                ]
                coord_zoom = 8
            else:
                coord_center = [47.8564, 12.1286]
                coord_zoom = 9

        pending_key = f"_manage_coord_pending_{missing_pid}"
        pending = st.session_state.get(pending_key)

        if isinstance(pending, dict):
            coord_center = [float(pending["lat"]), float(pending["lon"])]
            coord_zoom = 14

        coord_map = folium.Map(
            location=coord_center,
            zoom_start=coord_zoom,
            tiles="OpenStreetMap"
        )

        # Bereits vorhandene Standorte derselben Bereitstellung als Orientierung.
        for _, rr in same_group.iterrows():
            polter_marker(
                [float(rr["lat"]), float(rr["lon"])],
                polter_pin_html(
                    supplier_color_map.get(str(rr["lieferant"]), "#315C46"),
                    size=36,
                    abgefahren_anteil=polter_abfuhr_anteil(rr)
                ),
                icon_size=(36, 44),
                icon_anchor=(18, 44),
                tooltip=f"Bereits gesetzt: Polter {esc(_txt(rr['polter_nr']))}",
            ).add_to(coord_map)

        if isinstance(pending, dict):
            folium.Marker(
                [float(pending["lat"]), float(pending["lon"])],
                tooltip="Neuer Standort – noch nicht gespeichert",
                icon=folium.Icon(icon="map-marker")
            ).add_to(coord_map)

        coord_map_state = st_folium(
            coord_map,
            use_container_width=True,
            height=480,
            key=f"manage_missing_coord_map_{missing_pid}",
            returned_objects=["last_clicked"]
        )

        if isinstance(coord_map_state, dict):
            click = coord_map_state.get("last_clicked")
            if isinstance(click, dict):
                click_lat = click.get("lat")
                click_lon = click.get("lng")
                if click_lat is not None and click_lon is not None:
                    signature = f"{float(click_lat):.7f}|{float(click_lon):.7f}"
                    sig_key = f"_manage_coord_click_sig_{missing_pid}"
                    if signature != st.session_state.get(sig_key):
                        st.session_state[sig_key] = signature
                        st.session_state[pending_key] = {
                            "lat": float(click_lat),
                            "lon": float(click_lon)
                        }
                        st.rerun()

        pending = st.session_state.get(pending_key)
        if isinstance(pending, dict):
            st.success(
                f"📍 Vorgemerkt: {float(pending['lat']):.6f}, "
                f"{float(pending['lon']):.6f}"
            )

            if st.button(
                "Koordinaten speichern",
                type="primary",
                key=f"save_manage_coord_{missing_pid}",
                width="stretch"
            ):
                update_polter_coordinates(
                    missing_pid,
                    pending["lat"],
                    pending["lon"]
                )
                st.session_state.pop(pending_key, None)
                st.session_state.pop(f"_manage_coord_click_sig_{missing_pid}", None)
                st.success("✅ Koordinaten wurden gespeichert.")
                st.rerun()

        st.caption(
            f"Insgesamt fehlen bei {len(no_coord)} Poltern die Koordinaten "
            f"in {len(no_coord_summary)} Bereitstellungen."
        )

    # ----------------------------------------------------------
    # 4. Bereitstellungen – standardmäßig eingeklappt
    # ----------------------------------------------------------
    with st.expander("4. Bereitstellungen", expanded=False):
        st.markdown('<span class="bereitstellungen-marker"></span>', unsafe_allow_html=True)
        grp_df = df.copy()
        for _c in ["lieferant", "fraechter", "bereitstellung"]:
            grp_df[_c] = grp_df[_c].fillna("").astype(str)
        grp_df["_offen"] = ~grp_df["_abgefahren"]
        summary = (
            grp_df.groupby(["lieferant", "fraechter", "bereitstellung"], dropna=False)
            .agg(
                Polter=("id", "count"),
                Offen=("_offen", "sum"),
                RM_aktuell=("menge_rm_aktuell", "sum"),
                FM_EFm_aktuell=("kubatur_fm_aktuell", "sum"),
                _ids=("id", lambda x: [int(v) for v in x.dropna()])
            )
            .reset_index()
        )

        # Saubere deutsche Spaltenbezeichnungen.
        summary_display = summary.drop(columns=["_ids", "Offen"]).rename(
            columns={
                "lieferant": "Lieferant",
                "fraechter": "Frächter",
                "bereitstellung": "Bereitstellung",
                "RM_aktuell": "RM aktuell",
                "FM_EFm_aktuell": "FM / EFm aktuell",
            }
        )

        st.caption("Übersicht aller importierten Bereitstellungen und der aktuell vorhandenen Mengen.")
        st.dataframe(
            summary_display,
            width="stretch",
            hide_index=True
        )

        with st.expander("Vollständig abgefahrene Bereitstellung löschen", expanded=False):
            if summary.empty:
                st.info("Keine Bereitstellungen vorhanden.")
            else:
                keys = [
                    f"{r['lieferant'] or '-'} · {r['fraechter'] or '-'} · {r['bereitstellung'] or '-'}"
                    for r in summary.to_dict(orient="records")
                ]

                selected_idx = st.selectbox(
                    "Bereitstellung auswählen",
                    list(range(len(keys))),
                    format_func=lambda i: keys[i],
                    key="delete_bereitstellung_select_idx"
                )
                chosen_row = summary.iloc[int(selected_idx or 0)]
                name = str(chosen_row["bereitstellung"])
                ids = list(chosen_row["_ids"])
                offen = int(chosen_row["Offen"])

                if offen:
                    st.error(
                        f"Achtung: {offen} von {int(chosen_row['Polter'])} Poltern dieser "
                        "Bereitstellung sind noch NICHT vollständig abgefahren."
                    )
                st.warning(
                    f"{len(ids)} Polter dieser Bereitstellung "
                    f"({chosen_row['lieferant'] or '-'} · {chosen_row['fraechter'] or '-'}) "
                    "werden dauerhaft gelöscht – andere Lieferanten mit gleicher "
                    "Bereitstellungsnummer bleiben unberührt."
                )
                confirm = st.checkbox(
                    f"Ja, die Bereitstellung „{name}“ ist vollständig abgefahren.",
                    key=f"delete_bereitstellung_confirm_{selected_idx}"
                )

                if st.button(
                    "🗑️ Bereitstellung endgültig löschen",
                    disabled=not confirm,
                    key="delete_bereitstellung_button"
                ):
                    delete_group(ids)
                    st.rerun()

    st.subheader("5. Polterübersicht")

    # Abfuhrstatus wurde bereits einmal für alle Polter berechnet (Spalte abfuhrstatus).

    cols = [
        "lieferant","fraechter","bereitstellung","holzliste","hab","los","polter_nr","holzart","sortiment",
        "laenge_m","menge_rm_original","menge_rm_aktuell","kubatur_fm_original","kubatur_fm_aktuell",
        "abfuhrstatus","status","waldort","lagerort","bemerkung","ansprechpartner","lat","lon","quelle_datei"
    ]

    def make_show(frame):
        show = frame[cols].copy()
        show.columns = [
            "Lieferant","Frächter","Bereitstellung","Holzliste","HAB","Los","Polter","Holzart","Sortiment",
            "Länge m","RM Original","RM aktuell","FM Original","FM aktuell",
            "Abfuhrstatus","Status","Waldort","Lagerort","Bemerkung","Ansprechpartner","Breite","Länge","Quelldatei"
        ]
        # Exakt dieselbe Pin-Sprache wie auf der Karte.
        icons = [
            polter_list_icon_data_uri(supplier_color_map.get(str(supplier), "#3D6B4F"))
            for supplier in show["Lieferant"].tolist()
        ]
        show.insert(0, "Polterzeichen", icons)
        return show

    # Gleiche Farben wie bisher – aber als EIN Stil für die ganze Tabelle
    # statt einer Python-Funktion pro Zeile (deutlich schneller).
    def styled(show, bg, fg):
        return show.style.set_properties(**{"background-color": bg, "color": fg})

    # ----------------------------------------------------------
    # Tabelle 1: Noch nicht abgefahren
    # ----------------------------------------------------------
    nicht_abgefahren = view[(view["abfuhrstatus"] == "Nicht abgefahren") & ~view["_abgefahren"]]
    show_open = make_show(nicht_abgefahren)

    st.markdown("### Noch nicht abgefahren")
    st.caption("Hier stehen nur Polter, von denen noch keine Menge abgefahren wurde.")
    if show_open.empty:
        st.info("Keine vollständig unangetasteten Polter in der aktuellen Filterauswahl.")
    else:
        st.dataframe(
            styled(show_open, "#FAFCF8", "#20382A"),
            column_config={"Polterzeichen": st.column_config.ImageColumn("", width="small")},
            width="stretch",
            hide_index=True,
            height=360
        )

    # ----------------------------------------------------------
    # Tabelle 2: Teilweise abgefahren
    # ----------------------------------------------------------
    teilweise = view[(view["abfuhrstatus"] == "Teilweise abgefahren") & ~view["_abgefahren"]]
    show_partial = make_show(teilweise)

    st.markdown("### Teilweise abgefahren")
    st.caption(
        "Diese Polter haben bereits eine reduzierte Restmenge. "
        "Sie werden orange markiert und bekommen automatisch den Status „Teilweise abgefahren“."
    )
    if show_partial.empty:
        st.info("Keine teilweise abgefahrenen Polter in der aktuellen Filterauswahl.")
    else:
        st.dataframe(
            styled(show_partial, "#F4EFE4", "#5F503E"),
            column_config={"Polterzeichen": st.column_config.ImageColumn("", width="small")},
            width="stretch",
            hide_index=True,
            height=360
        )

    # ----------------------------------------------------------
    # Tabelle 3: Abgefahren
    # ----------------------------------------------------------
    abgefahren = view[view["_abgefahren"]]
    show_done = make_show(abgefahren)

    st.markdown("### Abgefahren")
    st.caption(
        "Diese Polter haben 0 RM Restmenge, bekommen automatisch den Status „Abgefahren“ "
        "und werden grün dargestellt. Auf der Karte erscheinen sie nicht mehr."
    )
    if show_done.empty:
        st.info("Keine vollständig abgefahrenen Polter in der aktuellen Filterauswahl.")
    else:
        st.dataframe(
            styled(show_done, "#E3ECE0", "#294735"),
            column_config={"Polterzeichen": st.column_config.ImageColumn("", width="small")},
            width="stretch",
            hide_index=True,
            height=320
        )

    # Export enthält alle drei Gruppen.
    # Ohne die Bildspalte (die wäre im CSV nur unlesbarer Base64-Text).
    export_all = make_show(view).drop(columns=["Polterzeichen"])
    st.download_button(
        "⬇️ Gesamte aktuelle Auswahl als CSV exportieren",
        export_all.to_csv(index=False).encode("utf-8-sig"),
        "polter_export.csv",
        "text/csv"
    )

if app_page == "Abfuhr":
    # Datenstand dieses Durchlaufs merken. Ändert sich der Bestand (eigener
    # Speichervorgang, anderer Tab, Kollege), lädt das Fragment die ganze
    # Seite neu – aber NUR dann (früher: pauschal alle 30 Sekunden).
    snapshot_version = data_version()

    # Schnelle Zuordnung Tooltip -> Polter-ID für Kartenklicks
    # (früher: zeilenweises Durchsuchen aller Polter bei jedem Klick).
    abfuhr_pts = valid_points(view[~view["_abgefahren"]])
    tooltip_to_ids = {}
    for _rec in abfuhr_pts[["id","lieferant","bereitstellung","holzliste","los","polter_nr"]].to_dict(orient="records"):
        _tt = polter_tooltip_text(_rec)
        tooltip_to_ids.setdefault(_tt, []).append(int(_rec["id"]))
        tooltip_to_ids.setdefault(esc(_tt), []).append(int(_rec["id"]))

    @st.fragment
    def render_abfuhr_page():
        if data_version() != snapshot_version:
            st.rerun(scope="app")
        st.markdown("## Abfuhr")
        if st.button("Bestand aktualisieren", key="refresh_abfuhr_v3"):
            bump_data_version()
            st.rerun(scope="app")
        st.caption("Polter über Filter, Auswahlfeld oder direkt über die Karte auswählen und eine Abfuhr anlegen.")
        left, right = st.columns([1.45, 1])
        with left:
            st.subheader("2. Karte")

            map_view = view[~view["_abgefahren"]]
            pts = abfuhr_pts
            missing = len(map_view) - len(pts)

            visible_suppliers = sorted([x for x in map_view["lieferant"].dropna().unique() if x])
            if visible_suppliers:
                st.markdown(supplier_legend_html(visible_suppliers, supplier_color_map), unsafe_allow_html=True)

            abgefahren_count = int(view["_abgefahren"].sum())
            if abgefahren_count:
                st.caption(f"{abgefahren_count} abgefahrene Polter sind ausgeblendet.")
            if missing:
                st.caption(
                    f"{missing} aktive Polter haben noch keine numerischen GPS-Koordinaten. "
                    "Diese können rechts über „Koordinaten manuell bearbeiten“ gesetzt werden."
                )

            # Manueller Koordinatenmodus wird im Bereich "Abfuhr anlegen" aktiviert.
            manual_pid = st.session_state.get("_coord_edit_polter_id")
            manual_key = f"coord_manual_enabled_{manual_pid}" if manual_pid is not None else None
            manual_enabled = bool(manual_key and st.session_state.get(manual_key, False))

            if manual_enabled:
                st.warning(
                    "📍 Koordinatenmodus aktiv: Klicke auf der Karte auf den Standort des ausgewählten Polters. "
                    "Der Punkt wird zunächst nur vorgemerkt und erst mit „Speichern“ übernommen."
                )

            mp = build_polter_map(pts, supplier_color_map, size=42, detailed=True)

            # Einen vorgemerkten manuellen Punkt zusätzlich sichtbar machen.
            pending_pid = st.session_state.get("_manual_coord_pending_pid")
            pending_lat = st.session_state.get("_manual_coord_pending_lat")
            pending_lon = st.session_state.get("_manual_coord_pending_lon")
            if (
                manual_enabled
                and pending_pid == manual_pid
                and pending_lat is not None
                and pending_lon is not None
            ):
                folium.Marker(
                    [float(pending_lat), float(pending_lon)],
                    tooltip="Neuer Standort – noch nicht gespeichert",
                    icon=folium.Icon(icon="map-marker")
                ).add_to(mp)

            map_state = st_folium(
                mp,
                use_container_width=True,
                height=610,
                key="polter_map_abfuhr",
                returned_objects=(
                    ["last_clicked", "last_object_clicked", "last_object_clicked_tooltip"]
                    if manual_enabled else ["last_object_clicked", "last_object_clicked_tooltip"]
                )
            )

            if isinstance(map_state, dict):
                # Den letzten freien Kartenklick immer merken. Das verhindert,
                # dass beim Einschalten des manuellen Modus ein alter Klick erneut
                # als neuer Standort übernommen wird.
                raw_click = map_state.get("last_clicked")
                raw_click_signature = None
                if isinstance(raw_click, dict):
                    raw_lat = raw_click.get("lat")
                    raw_lng = raw_click.get("lng")
                    if raw_lat is not None and raw_lng is not None:
                        raw_click_signature = f"{float(raw_lat):.7f}|{float(raw_lng):.7f}"

                # --------------------------------------------------------
                # A) Manueller Koordinatenmodus
                # --------------------------------------------------------
                if manual_enabled and manual_pid is not None:
                    if isinstance(raw_click, dict):
                        click_lat = raw_click.get("lat")
                        click_lng = raw_click.get("lng")

                        if click_lat is not None and click_lng is not None:
                            ignore_signature = st.session_state.get("_manual_ignore_click_signature")
                            accepted_signature = st.session_state.get("_manual_last_accepted_signature")

                            # Nur einen wirklich NEUEN Klick übernehmen.
                            if (
                                raw_click_signature
                                and raw_click_signature != ignore_signature
                                and raw_click_signature != accepted_signature
                            ):
                                st.session_state["_manual_last_accepted_signature"] = raw_click_signature
                                st.session_state["_manual_coord_pending_pid"] = int(manual_pid)
                                st.session_state["_manual_coord_pending_lat"] = float(click_lat)
                                st.session_state["_manual_coord_pending_lon"] = float(click_lng)
                                # Kein zusätzlicher Rerun: der Kartenklick selbst hat den
                                # aktuellen Durchlauf bereits ausgelöst.

                # --------------------------------------------------------
                # B) Normalmodus: Marker anklicken -> Polter auswählen
                # --------------------------------------------------------
                else:
                    clicked_obj = map_state.get("last_object_clicked")
                    clicked_tooltip = map_state.get("last_object_clicked_tooltip")

                    clicked_id = None
                    click_signature = None

                    if isinstance(clicked_obj, dict):
                        click_lat = clicked_obj.get("lat")
                        click_lng = clicked_obj.get("lng")

                        if click_lat is not None and click_lng is not None:
                            click_signature = f"{float(click_lat):.7f}|{float(click_lng):.7f}"

                            coord_match = pts[
                                (pts["lat"].astype(float) - float(click_lat)).abs() < 0.000001
                            ]
                            coord_match = coord_match[
                                (coord_match["lon"].astype(float) - float(click_lng)).abs() < 0.000001
                            ]

                            if len(coord_match) == 1:
                                clicked_id = int(coord_match.iloc[0]["id"])

                    if clicked_id is None and clicked_tooltip:
                        clicked = str(clicked_tooltip)
                        click_signature = clicked

                        tooltip_ids = set(tooltip_to_ids.get(clicked) or tooltip_to_ids.get(clicked.strip()) or [])
                        if len(tooltip_ids) == 1:
                            clicked_id = next(iter(tooltip_ids))

                    if clicked_id is not None and app_page == "Abfuhr":
                        old_signature = st.session_state.get("_last_map_click_signature")
                        if click_signature != old_signature:
                            st.session_state["_last_map_click_signature"] = click_signature
                            st.session_state["_map_selected_polter_id"] = clicked_id
                            # Der nachfolgende Editor übernimmt die Auswahl im selben Durchlauf.

                if raw_click_signature:
                    st.session_state["_last_seen_map_click_signature"] = raw_click_signature

        with right:
            st.subheader("Abfuhr anlegen")

            # Rückmeldung des letzten Speichervorgangs (überlebt den Neuaufbau).
            flash = st.session_state.pop("_abfuhr_flash", None)
            if flash:
                kind, msg = flash
                (st.success if kind == "success" else st.warning)(msg)
            flash_extra = st.session_state.pop("_abfuhr_flash_extra", None)
            if flash_extra:
                st.error(flash_extra)

            # Immer alle noch nicht vollständig abgefahrenen Polter anbieten.
            # Sidebar-Filter dürfen neu importierte Polter hier nicht "verstecken".
            edit_view = view[~view["_abgefahren"]].sort_values("id", ascending=False)

            if edit_view.empty:
                st.info("Keine offenen oder teilweise abgefahrenen Polter zum Bearbeiten vorhanden.")
            else:
                ohne_gps_edit = int(edit_view[["lat","lon"]].isna().any(axis=1).sum())
                if ohne_gps_edit:
                    st.caption(
                        f"{ohne_gps_edit} Polter haben noch keine GPS-Koordinaten und können "
                        "über „Koordinaten manuell bearbeiten“ positioniert werden."
                    )

                opts = {}
                for r in edit_view.to_dict(orient="records"):
                    liste = _txt(r.get("holzliste"))
                    los = _txt(r.get("los"))
                    polter = _txt(r.get("polter_nr"))

                    if str(r.get("lieferant")) == "Unternehmensgruppe Toerring-Jettenbach":
                        # Kurzes Törring-Muster:
                        # Törring 64,4, Ndh_26_01 - 1.1,23.8
                        bereit_menge = _txt(r.get("bereitstellung"), "").split(",", 1)[0].strip().replace(".", ",")
                        short_los = los if los not in ["", "-"] else re.sub(r"^Kaindl_", "", liste, flags=re.I)
                        item_no = _txt(r.get("hab"), polter)

                        bem = _txt(r.get("bemerkung"), "")
                        # Korrigiert: vorher r"[\\d.]" – das passte nie auf Ziffern,
                        # daher wurde fälschlich RM/1,5 statt der echten EFm angezeigt.
                        m_efm = re.search(r"Toerring_EFm_original=([\d.]+)", bem)
                        if m_efm:
                            efm_original = m_efm.group(1)
                        elif pd.notna(r.get("kubatur_fm_original")):
                            efm_original = f"{float(r['kubatur_fm_original']):g}"
                        else:
                            efm_original = "-"

                        label = (
                            f"Törring {bereit_menge}, {short_los} - "
                            f"{item_no}.{polter},{efm_original}"
                        )
                    else:
                        label = (
                            f"{_txt(r.get('lieferant'))} · {_txt(r.get('fraechter'))} · "
                            f"{_txt(r.get('bereitstellung'))} · Liste {liste} · Los {los} · Polter {polter}"
                        )

                    # Gleiche Bezeichnung zweimal? Dann ID anhängen, sonst würde
                    # ein Polter in der Auswahl einfach verschwinden.
                    if label in opts:
                        label = f"{label} · ID {int(r['id'])}"
                    opts[label] = int(r["id"])

                option_labels = list(opts.keys())

                # Kartenklick hat Vorrang für die Vorwahl.
                map_selected_id = st.session_state.get("_map_selected_polter_id")
                if map_selected_id is not None:
                    target_label = next(
                        (label for label in option_labels if opts[label] == int(map_selected_id)),
                        None
                    )
                    if target_label:
                        st.session_state["edit_polter_selector"] = target_label

                if (
                    "edit_polter_selector" in st.session_state
                    and st.session_state["edit_polter_selector"] not in option_labels
                ):
                    st.session_state["edit_polter_selector"] = option_labels[0]

                selected = st.selectbox(
                    "Polter auswählen",
                    option_labels,
                    key="edit_polter_selector"
                )
                pid = opts[selected]

                st.session_state["_coord_edit_polter_id"] = int(pid)
                if map_selected_id is not None and pid == int(map_selected_id):
                    st.session_state.pop("_map_selected_polter_id", None)

                row_match = df[df["id"] == pid]
                if row_match.empty:
                    st.warning("Dieser Polter ist nicht mehr verfügbar. Bitte Seite neu laden.")
                else:
                    selected_row = row_match.iloc[0]

                    @st.fragment
                    def render_polter_editor(pid, row):
                        if data_version() != snapshot_version:
                            st.rerun(scope="app")
                        def safe_num(value, default=0.0):
                            try:
                                if pd.isna(value):
                                    return float(default)
                                return float(value)
                            except Exception:
                                return float(default)

                        UMR_FACTOR = 1.5
                        EPS = 0.0005

                        old_rm = safe_num(row["menge_rm_aktuell"])
                        old_fm = safe_num(row["kubatur_fm_aktuell"])
                        original_rm = safe_num(row["menge_rm_original"])

                        selected_pid_key = "_edit_selected_pid"
                        previous_pid = st.session_state.get(selected_pid_key)

                        # Beim Wechsel wirklich alle alten Eingabewerte des Editors entfernen.
                        if previous_pid != pid:
                            for key in list(st.session_state.keys()):
                                if (
                                    str(key).startswith("edit_rm_")
                                    or str(key).startswith("edit_fm_")
                                    or str(key).startswith("edit_status_")
                                    or str(key).startswith("edit_note_")
                                    or str(key).startswith("edit_lat_")
                                    or str(key).startswith("edit_lon_")
                                ):
                                    st.session_state.pop(key, None)

                            # Auch einen eventuell offenen Koordinatenmodus des alten Polters beenden.
                            if previous_pid is not None:
                                st.session_state.pop(f"coord_manual_enabled_{previous_pid}", None)

                            st.session_state[selected_pid_key] = pid

                        rm_key = f"edit_rm_{pid}"
                        fm_key = f"edit_fm_{pid}"
                        status_key = f"edit_status_{pid}"
                        note_key = f"edit_note_{pid}"
                        lat_key = f"edit_lat_{pid}"
                        lon_key = f"edit_lon_{pid}"

                        # Immer DB-Werte als Ausgangspunkt – keine zufälligen 0-Defaults.
                        if rm_key not in st.session_state:
                            st.session_state[rm_key] = old_rm
                        if fm_key not in st.session_state:
                            st.session_state[fm_key] = old_fm
                        if status_key not in st.session_state:
                            st.session_state[status_key] = str(row["status"] or "Offen")
                        if note_key not in st.session_state:
                            st.session_state[note_key] = row["interne_notiz"] or ""
                        if lat_key not in st.session_state:
                            st.session_state[lat_key] = safe_num(row["lat"])
                        if lon_key not in st.session_state:
                            st.session_state[lon_key] = safe_num(row["lon"])

                        def automatic_status(rm_value):
                            rm_value = safe_num(rm_value)
                            if rm_value <= EPS:
                                return "Abgefahren"
                            if original_rm > 0 and rm_value < original_rm - EPS:
                                return "Teilweise abgefahren"

                            current_saved = str(row["status"] or "Offen")
                            if current_saved in ["Teilweise abgefahren", "Abgefahren", "Erledigt"]:
                                return "Offen"
                            return current_saved

                        def rm_changed():
                            rm_value = safe_num(st.session_state.get(rm_key))
                            st.session_state[fm_key] = round(rm_value / UMR_FACTOR, 3)
                            st.session_state[status_key] = automatic_status(rm_value)

                        def fm_changed():
                            fm_value = safe_num(st.session_state.get(fm_key))
                            rm_value = round(fm_value * UMR_FACTOR, 3)
                            st.session_state[rm_key] = rm_value
                            st.session_state[status_key] = automatic_status(rm_value)

                        st.caption(
                            "1,5 RM = 1 FM. Änderungen werden sofort vorgerechnet, "
                            "dauerhaft aber erst mit „Speichern“ übernommen."
                        )

                        st.number_input(
                            "Menge aktuell (RM)",
                            min_value=0.0,
                            step=0.1,
                            format="%.3f",
                            key=rm_key,
                            on_change=rm_changed
                        )

                        st.number_input(
                            "Festmeter aktuell (FM / EFm)",
                            min_value=0.0,
                            step=0.1,
                            format="%.3f",
                            key=fm_key,
                            on_change=fm_changed
                        )

                        st.text_input("Status (automatisch)", key=status_key, disabled=True)
                        st.text_area("Interne Notiz", key=note_key)

                        manual_coord_key = f"coord_manual_enabled_{pid}"
                        old_manual_state = bool(st.session_state.get(manual_coord_key, False))

                        manual_coord_enabled = st.checkbox(
                            "Koordinaten manuell bearbeiten",
                            key=manual_coord_key,
                            help=(
                                "Aktivieren, links auf der Karte einmal auf den gewünschten Standort klicken "
                                "und anschließend speichern."
                            )
                        )

                        # Aktivieren/Deaktivieren des Kartenmodus braucht genau EINEN App-Rerun,
                        # danach bleiben RM/FM-Eingaben innerhalb des Fragments schnell.
                        last_mode_key = f"_manual_mode_last_{pid}"
                        last_mode = st.session_state.get(last_mode_key, old_manual_state)

                        if manual_coord_enabled != last_mode:
                            st.session_state[last_mode_key] = manual_coord_enabled

                            if manual_coord_enabled:
                                st.session_state["_manual_ignore_click_signature"] = (
                                    st.session_state.get("_last_seen_map_click_signature")
                                )
                                st.session_state.pop("_manual_last_accepted_signature", None)
                                st.session_state.pop("_manual_coord_pending_pid", None)
                                st.session_state.pop("_manual_coord_pending_lat", None)
                                st.session_state.pop("_manual_coord_pending_lon", None)
                            else:
                                st.session_state.pop("_manual_coord_pending_pid", None)
                                st.session_state.pop("_manual_coord_pending_lat", None)
                                st.session_state.pop("_manual_coord_pending_lon", None)
                                st.session_state.pop("_manual_last_accepted_signature", None)

                            st.rerun(scope="app")

                        if manual_coord_enabled:
                            st.info(
                                "📍 Kartenmodus aktiv: links einmal auf den gewünschten Standort klicken. "
                                "Der Punkt wird nur vorgemerkt, bis du speicherst."
                            )

                        # Kartenklick-Vorschau übernehmen.
                        if (
                            manual_coord_enabled
                            and st.session_state.get("_manual_coord_pending_pid") == int(pid)
                            and st.session_state.get("_manual_coord_pending_lat") is not None
                            and st.session_state.get("_manual_coord_pending_lon") is not None
                        ):
                            pending_lat = float(st.session_state["_manual_coord_pending_lat"])
                            pending_lon = float(st.session_state["_manual_coord_pending_lon"])

                            # Nur setzen, wenn sich die Werte wirklich geändert haben.
                            if abs(safe_num(st.session_state.get(lat_key)) - pending_lat) > 1e-9:
                                st.session_state[lat_key] = pending_lat
                            if abs(safe_num(st.session_state.get(lon_key)) - pending_lon) > 1e-9:
                                st.session_state[lon_key] = pending_lon

                            st.success(
                                f"📍 Vorgemerkt: {pending_lat:.6f}, {pending_lon:.6f} – "
                                "mit „Speichern“ übernehmen."
                            )

                        st.caption("GPS-Koordinaten:")
                        st.number_input("Breitengrad", format="%.7f", key=lat_key)
                        st.number_input("Längengrad", format="%.7f", key=lon_key)

                        rm_preview = safe_num(st.session_state.get(rm_key))
                        fm_preview = safe_num(st.session_state.get(fm_key))
                        status_preview = str(st.session_state.get(status_key, "Offen"))

                        if status_preview == "Abgefahren":
                            st.success(
                                f"Vorschau: {rm_preview:.3f} RM / {fm_preview:.3f} FM · Abgefahren"
                            )
                        elif status_preview == "Teilweise abgefahren":
                            st.warning(
                                f"Vorschau: {rm_preview:.3f} RM / {fm_preview:.3f} FM · Teilweise abgefahren"
                            )

                        if st.button("Speichern", type="primary", key=f"save_polter_{pid}"):
                            rm_save = safe_num(st.session_state.get(rm_key))
                            fm_save = safe_num(st.session_state.get(fm_key))
                            status_save = automatic_status(rm_save)
                            note_save = st.session_state.get(note_key, "")
                            lat_save = safe_num(st.session_state.get(lat_key))
                            lon_save = safe_num(st.session_state.get(lon_key))

                            # 1) ZUERST den Polter aktualisieren – mit Prüfung, ob die
                            #    Restmenge inzwischen woanders geändert wurde.
                            # 2) DANN die Abfuhr protokollieren. So entsteht bei einem
                            #    Fehler keine doppelt gebuchte Abfuhr mehr.
                            try:
                                ok = update_polter(
                                    pid,
                                    rm_save,
                                    fm_save,
                                    status_save,
                                    note_save,
                                    None if lat_save == 0 else lat_save,
                                    None if lon_save == 0 else lon_save,
                                    expected_rm=row["menge_rm_aktuell"]
                                )
                            except Exception as exc:
                                log.exception("Polter %s konnte nicht gespeichert werden", pid)
                                st.error(f"Speichern fehlgeschlagen – bitte erneut versuchen. ({exc})")
                                ok = None

                            if ok is None:
                                st.stop()

                            if not ok:
                                st.session_state["_abfuhr_flash"] = (
                                    "warning",
                                    "Dieser Polter wurde inzwischen an anderer Stelle geändert "
                                    "(anderer Tab oder Kollege). Es wurde nichts überschrieben – "
                                    "bitte die aktuellen Werte prüfen und erneut speichern."
                                )
                                for k in [rm_key, fm_key, status_key, note_key, lat_key, lon_key]:
                                    st.session_state.pop(k, None)
                                st.session_state.pop(selected_pid_key, None)
                                bump_data_version()
                                st.rerun(scope="app")

                            # Nur echte Verringerungen als Abfuhr protokollieren.
                            # Beispiel: 30 RM -> 18 RM = 12 RM Abfuhr.
                            if rm_save < old_rm - EPS:
                                abgefahren_rm = round(old_rm - rm_save, 3)
                                abgefahren_fm = round(abgefahren_rm / UMR_FACTOR, 3)
                                try:
                                    record_abfuhr(
                                        pid,
                                        abgefahren_rm,
                                        abgefahren_fm,
                                        rm_save,
                                        fm_save
                                    )
                                except Exception:
                                    log.exception("Abfuhr für Polter %s konnte nicht protokolliert werden", pid)
                                    st.session_state["_abfuhr_flash_extra"] = (
                                        "Die Restmenge wurde gespeichert, der Eintrag in der "
                                        "Abfuhrhistorie konnte aber nicht angelegt werden."
                                    )

                            # Sämtlichen temporären Zustand dieses Polters entfernen.
                            for k in [
                                rm_key, fm_key, status_key, note_key, lat_key, lon_key,
                                manual_coord_key, last_mode_key
                            ]:
                                st.session_state.pop(k, None)

                            st.session_state.pop(selected_pid_key, None)
                            st.session_state.pop("_manual_coord_pending_pid", None)
                            st.session_state.pop("_manual_coord_pending_lat", None)
                            st.session_state.pop("_manual_coord_pending_lon", None)
                            st.session_state.pop("_manual_last_accepted_signature", None)
                            st.session_state.pop("_manual_ignore_click_signature", None)

                            st.session_state["_abfuhr_flash"] = (
                                "success",
                                f"Gespeichert: {rm_save:.3f} RM = {fm_save:.3f} FM · Status: {status_save}"
                            )
                            st.rerun(scope="app")

                        with st.expander("🚚 Abfuhren", expanded=False):
                            if st.checkbox("Abfuhrhistorie anzeigen", key=f"show_history_{pid}"):
                                hist = df_abfuhren(pid)

                                if hist.empty:
                                    st.caption("Für diesen Polter wurden bisher keine Abfuhren gebucht.")
                                else:
                                    hist = hist.copy()
                                    # Gespeichert wird in UTC – angezeigt in österreichischer Zeit.
                                    hist["gebucht_am"] = pd.to_datetime(
                                        hist["gebucht_am"], errors="coerce", utc=True
                                    ).dt.tz_convert("Europe/Vienna")
                                    hist["Datum / Uhrzeit"] = hist["gebucht_am"].dt.strftime(
                                        "%d.%m.%Y %H:%M"
                                    )

                                    show_hist = hist[
                                        ["Datum / Uhrzeit", "abgefahren_rm", "abgefahren_fm", "rest_rm", "rest_fm"]
                                    ].copy()
                                    show_hist.columns = [
                                        "Datum / Uhrzeit",
                                        "Abgefahren RM",
                                        "Abgefahren FM",
                                        "Rest RM",
                                        "Rest FM"
                                    ]

                                    st.dataframe(
                                        show_hist,
                                        width="stretch",
                                        hide_index=True
                                    )

                                    st.caption(
                                        f"Gesamt abgefahren: "
                                        f"{hist['abgefahren_rm'].fillna(0).sum():,.3f} RM · "
                                        f"{hist['abgefahren_fm'].fillna(0).sum():,.3f} FM"
                                    )

                        a, b, c = st.columns(3)
                        a.metric("Original RM", f"{safe_num(row['menge_rm_original']):,.3f}")
                        b.metric("Aktuell RM", f"{safe_num(row['menge_rm_aktuell']):,.3f}")
                        c.metric("Aktuell FM", f"{safe_num(row['kubatur_fm_aktuell']):,.3f}")

                        if pd.notna(row["lat"]) and pd.notna(row["lon"]):
                            st.link_button(
                                "📍 Google Maps",
                                f"https://www.google.com/maps?q={row['lat']},{row['lon']}"
                            )
                        if row.get("map_link"):
                            st.link_button("🗺️ Original-Kartenlink", row["map_link"])

                        with st.expander("Einzelnen Polter löschen"):
                            if st.checkbox("Löschen bestätigen", key=f"conf_{pid}"):
                                if st.button("Polter endgültig löschen", key=f"del_{pid}"):
                                    delete_one(pid)
                                    st.rerun(scope="app")

                    render_polter_editor(pid, selected_row)



    render_abfuhr_page()
