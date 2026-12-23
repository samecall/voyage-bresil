#!/usr/bin/env python3
"""Recherche immobilière : collecte -> SQLite -> dédoublonnage -> localisation -> classement.

  python3 immo.py collect [source ...]   # toutes les sources par défaut
  python3 immo.py report                 # classement + export Markdown/CSV
"""
import csv
import difflib
import json
import math
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.parse
from pathlib import Path

import sources as S

HERE = Path(__file__).parent
DATA = HERE / "data"
FIELDS = ["source", "url", "title", "price", "charges", "surface", "rooms", "dpe", "description",
          "photos", "lat", "lon", "loc_precision", "address", "published", "furnished", "available"]

# Arrêts T1/T2 de Valenciennes (IGN, BDTOPO_V3:equipement_de_transport, lat, lon)
TRAM = {
    "Gare": (50.36402, 3.51826), "Clemenceau": (50.36093, 3.52035), "Hôtel de Ville": (50.35820, 3.52233),
    "Sous-Préfecture": (50.35617, 3.51984), "Porte-de-Paris": (50.35382, 3.51697),
    "Sainte-Catherine": (50.35145, 3.51692), "Nungesser": (50.34838, 3.51929), "Vosges": (50.34206, 3.51716),
    "la Briquette": (50.34008, 3.52108), "Jules Chevalier": (50.33402, 3.51875),
    "Chemin Vert": (50.33106, 3.51372), "Campus Mont Houy": (50.32867, 3.51464),
    "Pont-Jacob": (50.36575, 3.51443), "Croix d'Anzin": (50.36740, 3.50837),
}
PLACE_ARMES = (50.357817, 3.523273)


def load_cfg():
    p = HERE / "config.json"
    if not p.exists():
        p = HERE / "config.example.json"
    return json.loads(p.read_text())


def db():
    DATA.mkdir(exist_ok=True)
    c = sqlite3.connect(DATA / "annonces.db")
    c.row_factory = sqlite3.Row
    c.execute(f"CREATE TABLE IF NOT EXISTS listings({', '.join(FIELDS)}, first_seen, last_seen, PRIMARY KEY(url))")
    c.execute("CREATE TABLE IF NOT EXISTS runs(at, source, count, error)")
    c.execute("CREATE TABLE IF NOT EXISTS geocache(q PRIMARY KEY, lat, lon, label)")
    return c


def collect(names):
    cfg, c = load_cfg(), db()
    log = lambda m: print(m, file=sys.stderr, flush=True)
    for name in names or S.SOURCES:
        now, n, err = time.strftime("%Y-%m-%dT%H:%M:%S"), 0, None
        try:
            for x in S.SOURCES[name](cfg, log):
                x["photos"] = json.dumps(x["photos"])
                c.execute(
                    f"INSERT INTO listings({','.join(FIELDS)},first_seen,last_seen) "
                    f"VALUES({','.join('?' * (len(FIELDS) + 2))}) ON CONFLICT(url) DO UPDATE SET "
                    + ",".join(f"{f}=excluded.{f}" for f in FIELDS + ["last_seen"] if f != "url"),
                    [x[f] for f in FIELDS] + [now, now])
                n += 1
                c.commit()
        except S.Blocked as e:
            err = str(e)[:300]
        except Exception as e:  # une source cassée ne doit pas arrêter les autres
            err = f"{type(e).__name__}: {e}"[:300]
        c.execute("INSERT INTO runs VALUES(?,?,?,?)", (now, name, n, err))
        c.commit()
        log(f"== {name}: {n} annonces" + (f" | ERREUR {err}" if err else ""))


def dist(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(h))


def plain(s):
    s = unicodedata.normalize("NFKD", (s or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", "".join(ch for ch in s if not unicodedata.combining(ch))).strip()


def geocode_text(c, cfg, r):
    """Déduit une position d'une rue/place citée dans le texte (IGN). Sinon None."""
    text = f"{r['title']} . {r['description']}"
    street = (r"\b((?i:rue|avenue|boulevard|place|impasse|chauss[ée]e|all[ée]e|quai|square))\s+"
              r"((?:(?i:de la|de l'|de|du|des|d'|la|le|l')\s*)?[A-ZÉÈÀÂ0-9][\wÀ-ÿ'\-]*"
              r"(?:[ \-](?:(?:de|du|des|d'|la|le)\s+)?[A-ZÉÈÀ][\wÀ-ÿ'\-]*){0,3})")
    near = re.compile(r"(proche|pr[èe]s|proximit[ée]|non loin|minutes?|\bmin\b|\bmn\b|\bm\b|m[èe]tres|pas|face)"
                      r"[^.,;]{0,18}$|centre\s*\(\s*$", re.I)
    q = next((f"{m.group(1)} {m.group(2)}" for m in re.finditer(street, text)
              if not near.search(text[max(0, m.start() - 30):m.start()])), None)
    if not q:
        return None
    row = c.execute("SELECT lat,lon,label FROM geocache WHERE q=?", (q,)).fetchone()
    if not row:
        try:
            d = json.loads(S.fetch("https://data.geopf.fr/geocodage/search?limit=1&index=address&citycode="
                                   f"{cfg['insee']}&q=" + urllib.parse.quote(q)))["features"]
        except S.Blocked:
            return None
        ok = d and d[0]["properties"]["score"] > 0.55
        row = ((d[0]["geometry"]["coordinates"][1], d[0]["geometry"]["coordinates"][0],
                d[0]["properties"]["label"]) if ok else (None, None, None))
        c.execute("INSERT INTO geocache VALUES(?,?,?,?)", (q, *row))
    return tuple(row) if row[0] else None


def same(a, b):
    """Doublon seulement sur indices concordants : mieux vaut un doublon qu'un logement perdu."""
    if not (a["price"] and b["price"] and a["surface"] and b["surface"]):
        return False
    ds = abs(a["surface"] - b["surface"])
    rounded = a["surface"] == int(a["surface"]) or b["surface"] == int(b["surface"])
    if abs(a["price"] - b["price"]) > 5 or ds > (0.99 if rounded else 0.06):
        return False
    if a["dpe"] and b["dpe"] and a["dpe"].upper() != b["dpe"].upper() and a["source"] == b["source"]:
        return False
    if a["rooms"] and b["rooms"] and a["rooms"] != b["rooms"]:
        return False
    ta, tb = plain(a["description"])[:600], plain(b["description"])[:600]
    ratio = difflib.SequenceMatcher(None, ta, tb, autojunk=False).ratio() if ta and tb else 0
    close = a["lat"] and b["lat"] and dist((a["lat"], a["lon"]), (b["lat"], b["lon"])) < 250
    agency = lambda r: (r["source"], r["url"].split("/")[-1].split("-")[0])
    if agency(a) == agency(b) and a["source"] in ("bienici",):
        return ratio > 0.95 and ds < 0.06
    if a["source"] == b["source"]:
        return ratio > 0.9 or bool(close and ds < 0.06 and a["source"] == "bienici")
    return ratio > 0.6 or bool(close and ds < 0.06)


MONTHS = ["janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet", "aout",
          "septembre", "octobre", "novembre", "decembre"]


def available_from(r):
    """Date de disponibilité (AAAA-MM-JJ), « now », ou None."""
    if r.get("available"):
        return "now" if r["available"] <= time.strftime("%Y-%m-%d") else r["available"]
    raw = unicodedata.normalize("NFKD", (r["description"] or "").lower()).encode("ascii", "ignore").decode()
    m = re.search(r"(?:disponible|libre)[^.\n]{0,25}?(\d{1,2})[/.](\d{1,2})[/.](20\d\d)", raw)
    if m:
        return f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}"
    m = re.search(r"(?:disponible|libre)[^.\n]{0,25}?\b(\d{1,2}|1er)?\s*\b(" + "|".join(MONTHS) + r")\b(?:\s+(20\d\d))?", raw)
    if m:
        month = MONTHS.index(m[2]) + 1
        year = int(m[3]) if m[3] else (2027 if month < 10 else 2026)
        day = int(m[1]) if m[1] and m[1].isdigit() else 1
        return f"{year}-{month:02d}-{day:02d}"
    if re.search(r"(disponible|libre)[^.\n]{0,20}(immediat|de suite|tout de suite)|disponible immediatement", raw):
        return "now"
    return None


def assess(r, cfg):
    """Renvoie (motifs d'exclusion, points d'attention)."""
    t = plain(f"{r['title']} {r['description']}")
    out, warn = [], []
    if not r["price"]:
        out.append("loyer inconnu")
    elif r["price"] > cfg["max_price"]:
        out.append(f"loyer {r['price']:.0f} € > budget")
    elif r["price"] < 200:
        out.append("loyer trop bas pour un logement (parking, chambre, erreur)")
    shared = re.sub(r"(pas de|aucune|sans|non adapte a la|colocation non)( colocation)?( possible| acceptee)?", " ", t)
    if re.search(r"\bcolocation\b|\bcoloc\b|chambre (meublee )?(a louer )?chez|chez l habitant", shared):
        out.append("colocation / chambre partagée")
    if re.match(r"\W*(location )?(chambre|parking|garage|box)\b", plain(r["title"])):
        out.append("pas un logement indépendant")
    if re.search(r"cuisine (commune|partagee|collective)|sanitaires (communs|partages)|"
                 r"(douche|wc|toilettes|sanitaires|salle d eau|salle de bains?)[a-z ]{0,30}?"
                 r"(sur le palier|en commun|partagee?s?)\b", t):
        out.append("cuisine ou sanitaires partagés")
    if re.search(r"(pas de|sans|aucune) (cuisine|kitchenette|coin cuisine)\b", t):
        out.append("pas de cuisine")
    elif not re.search(r"cuisin|kitchenette|plaque", t):
        warn.append("cuisine non mentionnée")
    raw = f"{r['title']} {r['description']}".lower()
    free = available_from(r)
    if free == "now":
        warn.append("libre tout de suite : sera-t-il encore là fin janvier ?")
    elif free and free > cfg["latest_move_in"]:
        out.append(f"disponible seulement à partir du {free}")
    elif free:
        warn.append(f"disponible au {free}")
    hc = re.search(r"(\d{3})\s*(?:€|euros)\s*(?:hc|hors charges)\s*\+\s*(\d{1,3})\s*(?:€|euros)", raw)
    if hc and int(hc[1]) + int(hc[2]) > cfg["max_price"]:
        out.append(f"total réel {int(hc[1]) + int(hc[2])} € avec les charges")
    if re.search(r"à partir de \d|logement intermédiaire|\blli\b|plafonds? de ressources", raw):
        warn.append("loyer « à partir de » ou logement intermédiaire (conditions de revenus)")
    if r["surface"] and r["surface"] < 9:
        out.append("moins de 9 m² (minimum légal de décence)")
    elif r["surface"] and r["surface"] < 14:
        warn.append(f"très petit ({r['surface']:.0f} m²)")
    if (r["dpe"] or "").upper() == "G":
        out.append("DPE G (location interdite pour un nouveau bail)")
    elif (r["dpe"] or "").upper() == "F":
        warn.append("DPE F : chauffage cher")
    if re.search(r"(reserve|uniquement|exclusivement)[^.]{0,25}etudiant|residence etudiante|bail etudiant", t):
        warn.append("réservé ou destiné aux étudiants")
    if not hc and re.search(r"charges? (non comprises|en sus)|\+ ?\d+ ?(€|euros) ?de charges", raw):
        warn.append("charges peut-être en plus : vérifier le total")
    return out, warn


def score(r, d_armes, d_tram, warn):
    s = 100.0
    s -= min((d_armes if d_armes is not None else 1500) / 30, 50)
    if (r["loc_precision"] or "").startswith("rue citée"):
        s -= 6  # position déduite du texte
    s -= min((d_tram if d_tram is not None else 600) / 50, 20)
    s -= (r["price"] - 300) / 10
    s += min((r["surface"] or 14) - 14, 16)
    s += {"A": 8, "B": 7, "C": 5, "D": 2, "E": -3, "F": -12}.get((r["dpe"] or "").upper(), -2)
    if re.search(r"renove|refait a neuf|neuf|tres bon etat|propre", plain(r["description"])):
        s += 4
    if re.search(r"cuisine (entierement |toute )?equipee|kitchenette equipee", plain(r["description"])):
        s += 3
    s -= 7 * len(warn)
    return round(s, 1)


def report():
    cfg, c = load_cfg(), db()
    # seules les annonces vues lors de la dernière collecte réussie de leur source
    last = dict(c.execute("SELECT source, max(at) FROM runs WHERE count>0 GROUP BY source").fetchall())
    rows = [dict(r) for r in c.execute("SELECT * FROM listings") if r["last_seen"] >= last.get(r["source"], "9")]
    for r in rows:
        if not r["lat"]:
            g = geocode_text(c, cfg, r)
            if g:
                r["lat"], r["lon"], r["loc_precision"] = g[0], g[1], f"rue citée : {g[2]}"
    c.commit()
    for r in rows:
        r["description"] = re.sub(r"\s*<[a-zA-Z/][^<>]*$", "", r["description"] or "")
    groups = []
    for r in sorted(rows, key=lambda r: (not r["lat"], -len(r["description"] or ""))):
        g = next((g for g in groups if all(same(m, r) for m in g)), None)
        g.append(r) if g else groups.append([r])

    kept, rejected = [], []
    for g in groups:
        r = dict(g[0])
        for other in g[1:]:
            for f in ("dpe", "surface", "rooms", "lat", "lon", "loc_precision", "available"):
                r[f] = r[f] or other[f]
        # des coordonnées publiées par une annonce valent mieux qu'une rue devinée dans un texte
        exact = next((m for m in g if (m["loc_precision"] or "").startswith("annonce")), None)
        if exact:
            r.update({f: exact[f] for f in ("lat", "lon", "loc_precision")})
        r["address"] = r["address"] or next((m["address"] for m in g if m["address"]), None)
        r["description"] = max((m["description"] or "" for m in g), key=len)
        out, warn = assess(r, cfg)
        # une restriction signalée par n'importe quel doublon reste signalée
        for m in g[1:]:
            o, w = assess(dict(m), cfg)
            out += [x for x in o if x not in out and "loyer" not in x and "m²" not in x]
            warn += [x for x in w if "étudiants" in x and x not in warn]
        d_armes = d_tram = stop = None
        if r["lat"]:
            pos = (r["lat"], r["lon"])
            d_armes = dist(pos, PLACE_ARMES)
            stop, d_tram = min(((n, dist(pos, p)) for n, p in TRAM.items()), key=lambda x: x[1])
            if d_armes > cfg["max_distance_m"]:
                out.append(f"à {d_armes / 1000:.1f} km de la place d'Armes")
        else:
            warn.append("adresse inconnue : quartier à demander")
        r.update(warn=warn, d_armes=d_armes, d_tram=d_tram, stop=stop,
                 urls=[x["url"] for x in g], sources=sorted({x["source"] for x in g}))
        if out:
            r["out"] = out
            rejected.append(r)
        else:
            r["score"] = score(r, d_armes, d_tram, warn)
            kept.append(r)
    kept.sort(key=lambda r: (any(w.startswith("cuisine non") for w in r["warn"]), -r["score"]))

    walk = lambda m: f"{max(1, round(m * 1.3 / 80))} min"
    md = [f"# Appartements à {cfg['city']} — {cfg['max_price']} € maximum", "",
          f"Collecte du {max(last.values())[:10]} : {len(rows)} annonces brutes, {len(groups)} après "
          f"dédoublonnage, {len(kept)} retenues. Temps à pied estimés (vol d'oiseau × 1,3).", "",
          "| # | Loyer | m² | DPE | Place d'Armes | Tram le plus proche | Quartier | Attention | Lien |",
          "|--|--|--|--|--|--|--|--|--|"]
    for i, r in enumerate(kept, 1):
        md.append("| {} | {:.0f} € | {} | {} | {} | {} | {} | {} | {} |".format(
            i, r["price"], f"{r['surface']:.0f}" if r["surface"] else "?", r["dpe"] or "?",
            walk(r["d_armes"]) if r["d_armes"] is not None else "?",
            f"{r['stop']} ({walk(r['d_tram'])})" if r["stop"] else "?",
            (r["address"] or "").replace("Valenciennes - ", "").replace("|", "/")[:45],
            " ; ".join(r["warn"]) or "-",
            " ".join(f"[{u.split('/')[2].replace('www.', '')}]({u})" for u in r["urls"][:3])))
    missing = [n for n in S.SOURCES if not c.execute("SELECT 1 FROM runs WHERE source=?", (n,)).fetchone()]
    md += ["", "Sources jamais terminées : " + (", ".join(missing) or "aucune")]
    md += ["", "## État des sources", "", "| Source | Annonces | Dernier résultat |", "|--|--|--|"]
    for r in c.execute("SELECT source,count,error FROM runs WHERE rowid IN (SELECT max(rowid) FROM runs GROUP BY source)"):
        md.append(f"| {r['source']} | {r['count']} | {(r['error'] or 'ok').replace('|', '/')[:140]} |")
    (DATA / "classement.md").write_text("\n".join(md) + "\n")
    (DATA / "classement.json").write_text(json.dumps({"kept": kept, "rejected": rejected}, ensure_ascii=False, indent=1))
    with open(DATA / "classement.csv", "w", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["rang", "score", "loyer", "surface", "pieces", "dpe", "m_place_armes", "arret_tram",
                    "m_tram", "precision_adresse", "attention", "titre", "urls", "photos", "description"])
        safe = lambda s: "'" + s if s and s[0] in "=+-@" else s  # pas de formules dans le tableur
        for i, r in enumerate(kept, 1):
            w.writerow([i, r["score"], r["price"], r["surface"], r["rooms"], r["dpe"],
                        round(r["d_armes"]) if r["d_armes"] is not None else "", r["stop"],
                        round(r["d_tram"]) if r["d_tram"] is not None else "", r["loc_precision"],
                        " ; ".join(r["warn"]), safe(r["title"]), " ".join(r["urls"]),
                        " ".join(x for x in json.loads(r["photos"])[:5] if x), safe(r["description"])])
    print("\n".join(md))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "collect":
        collect(sys.argv[2:])
    elif cmd == "report":
        report()
    else:
        sys.exit(__doc__)
