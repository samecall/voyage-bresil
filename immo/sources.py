"""Collecteurs par site. Chaque collecteur produit des dicts d'annonces bruts."""
import html
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/159.0 Safari/537.36")
HERE = Path(__file__).parent
DELAY = 1.2  # politesse : une requête à la fois, espacée


class Blocked(Exception):
    pass


def fetch(url, referer=None):
    time.sleep(DELAY)
    headers = {"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"}
    if referer:
        headers["Referer"] = referer
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=40) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise Blocked(f"HTTP {e.code} {url}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise Blocked(f"{getattr(e, 'reason', e)} {url}") from e


def clean(s):
    s = re.sub(r"<(script|style|svg|noscript)[^>]*>.*?</\1>", " ", s or "", flags=re.S)
    s = re.sub(r"<br\s*/?>|</p>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    s = re.sub(r"<[a-zA-Z/][^<>]*$", "", s)  # balise coupée en fin de chaîne
    return re.sub(r"[ \t\xa0\u202f]+", " ", s).strip()


def num(s):
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    m = re.search(r"\d[\d \xa0\u202f]*(?:[.,]\d+)?", s)
    return float(re.sub(r"[^\d.,]", "", m.group()).replace(",", ".")) if m else None


def jsonld(page):
    for block in re.findall(r'<script[^>]*ld\+json[^>]*>(.*?)</script>', page, re.S):
        try:
            d = json.loads(block.strip(), strict=False)
        except ValueError:
            continue
        yield from (d if isinstance(d, list) else d.get("@graph", [d]))


def meta(page, name):
    m = re.search(r'<meta[^>]+(?:property|name)="%s"[^>]+content="([^"]*)"' % re.escape(name), page)
    return html.unescape(m.group(1)) if m else None


def surface_of(text):
    m = re.search(r"(\d{1,3}(?:[.,]\d+)?)\s*m(?:²|2\b)", text or "")
    return float(m.group(1).replace(",", ".")) if m else None


def rooms_of(text):
    t = (text or "").lower()
    m = re.search(r"\b[tf]\s?([1-6])\b|(\d)\s*pi[eè]ces?", t)
    if m:
        return int(m.group(1) or m.group(2))
    return 1 if "studio" in t else None


def dpe_of(text):
    for pat in (r"[ÉE]TIQUETTE [ÉE]NERGIE-CLIMAT\s*:?\s*([A-G])\b",
                r"Consommation\s*:\s*([A-G])\b",
                r"(?:DPE|classe [ée]nerg\w*|diagnostic de performance [ée]nerg\w*)\s*(?:\(DPE\))?\s*(?:classe)?\s*[:\-]?\s*\b([A-G])\b"):
        for m in re.finditer(pat, text or "", re.I):
            if not re.match(r"\s*[,/]?\s*B\s+C\b|\s+B\b", text[m.end():m.end() + 8]):
                return m.group(1).upper()
    return None


def body(page, start, stops=(), size=2500):
    """Texte visible à partir d'un repère (partie propre à l'annonce)."""
    t = clean(page)
    i = t.find(start)
    if i < 0:
        return ""
    t = t[i:i + size]
    for stop in stops:
        j = t.find(stop, len(start))
        if j > 0:
            t = t[:j]
    return t


def listing(source, url, **kw):
    base = dict(source=source, url=url, title=None, price=None, charges=None, surface=None,
                rooms=None, dpe=None, description="", photos=[], lat=None, lon=None,
                loc_precision=None, address=None, published=None, furnished=None, available=None)
    base.update(kw)
    return base


# ---------------------------------------------------------------- Bien'ici (API JSON)
def bienici(cfg, log):
    zone = json.loads(fetch("https://www.bienici.com/place.json?q=" + urllib.parse.quote(cfg["city"])))["zoneIds"]
    start, total = 0, 1
    while start < total:
        flt = {"size": 60, "from": start, "filterType": "rent", "propertyType": ["flat"],
               "maxPrice": cfg["search_max_price"], "zoneIdsByTypes": {"zoneIds": zone},
               "onTheMarket": [True]}
        d = json.loads(fetch("https://www.bienici.com/realEstateAds.json?filters="
                             + urllib.parse.quote(json.dumps(flt))))
        total, ads = d["total"], d["realEstateAds"]
        log(f"bienici: {start + len(ads)}/{total}")
        if not ads:
            break
        start += len(ads)
        for a in ads:
            pos = a.get("blurInfo", {}).get("position") or {}
            if a.get("blurInfo", {}).get("type") == "cityOrArrondissement":
                pos = {}
            exact = a.get("blurInfo", {}).get("type") in ("exact", None) and a.get("addressKnown")
            yield listing(
                "bienici", "https://www.bienici.com/annonce/" + a["id"], title=a.get("title"),
                price=a.get("price"), charges=a.get("charges"), surface=a.get("surfaceArea"),
                rooms=a.get("roomsQuantity"), dpe=a.get("energyClassification"),
                description=clean(a.get("description")),
                photos=[p.get("url") or p.get("url_photo") for p in a.get("photos", [])],
                lat=pos.get("lat"), lon=pos.get("lon"),
                loc_precision=("annonce" if exact else "annonce (approx.)") if pos else None,
                address=(a.get("district") or {}).get("name"),
                published=a.get("publicationDate"), furnished=a.get("isFurnished"),
                available=(a.get("availableDate") or "")[:10] or None)


# ---------------------------------------------------------------- sites HTML
def _paginate(source, first, page_url, link_re, base, cfg, log):
    seen = []
    for n in range(1, cfg["max_pages"] + 1):
        try:
            p = fetch(first if n == 1 else page_url(n))
        except Blocked as e:
            if n == 1:
                raise
            log(f"{source}: arrêt page {n} ({e})")
            break
        new = [u for u in dict.fromkeys(urllib.parse.urljoin(base, h) for h in re.findall(link_re, p))
               if u not in seen]
        if not new:
            break
        seen += new
        log(f"{source}: page {n}, +{len(new)} liens")
    return seen


def _details(source, urls, parse, log):
    for u in urls:
        try:
            x = parse(u, fetch(u))
        except Blocked as e:
            log(f"{source}: fiche ignorée ({e})")
            continue
        if x:
            yield x


def locservice(cfg, log):
    root = f"https://www.locservice.fr/{cfg['dept_slug']}-{cfg['dept']}/location-%s-{cfg['slug']}%s.html"
    urls = []
    for kind in ("appartement", "studio"):
        try:
            urls += _paginate("locservice", root % (kind, ""), lambda n, k=kind: root % (k, f"-p{n}"),
                              r'href="(https://www\.locservice\.fr/[^"]+/location-(?:appartement|studio)-%s/\d+)"'
                              % cfg["slug"], root % (kind, ""), cfg, log)
        except Blocked as e:
            log(f"locservice {kind}: {e}")

    def parse(u, p):
        ld = next((d for d in jsonld(p) if str(d.get("@type", "")).lower() == "apartment"), {})
        title = meta(p, "og:title") or clean(re.search(r"<title>(.*?)</title>", p, re.S).group(1))
        head = re.search(r"-\s*([\d \xa0]+)\s*€\s*-\s*([\d.,]+)\s*m", title)
        desc = clean(ld.get("description") or meta(p, "og:description"))
        t = clean(p)
        end = t.find("Réf. " + u.rsplit("/", 1)[-1])
        card = t[max(end - 300, 0):end] if end >= 0 else ""  # encadré propre à l'annonce
        if re.search(r"\bLoué\b|\bOccupé\b", card):
            return None  # déjà loué
        flags = [f for f in ("Réservé aux étudiants", "Disponible immédiatement") if f in card]
        desc = " . ".join(flags + [desc])
        return listing("locservice", u, title=title,
                       price=num(head.group(1)) if head else None,
                       surface=num(head.group(2)) if head else surface_of(title),
                       rooms=rooms_of(title + " " + desc), dpe=dpe_of(clean(p)), description=desc,
                       photos=ld.get("photos") or [], furnished=("Non meublé" not in card) and "eublé" in card + title)
    yield from _details("locservice", list(dict.fromkeys(urls)), parse, log)


def paruvendu(cfg, log):
    first = f"https://www.paruvendu.fr/immobilier/recherche/location/appartement/{cfg['slug']}-{cfg['zip']}/"
    urls = _paginate("paruvendu", first, lambda n: first + f"?p={n}",
                     r'href="(/immobilier/location/appartement/\d+A1[A-Z0-9]+)"', first, cfg, log)

    def parse(u, p):
        title = meta(p, "og:title") or clean(re.search(r"<title>(.*?)</title>", p, re.S).group(1))
        t = clean(p)
        desc = clean(meta(p, "og:description") or meta(p, "description"))
        ld = next((d for d in jsonld(p) if d.get("description") and d.get("@type") != "BreadcrumbList"), {})
        if len(clean(ld.get("description", ""))) > len(desc):
            desc = clean(ld["description"])
        full = re.search(r'<(?:p|div)[^>]+id="txtAnnonceTrunc"[^>]*>(.*?)</(?:p|div)>', p, re.S)
        if full and len(clean(full.group(1))) > len(desc):
            desc = clean(full.group(1))
        price = re.search(r"([\d \xa0]{2,7})\s*€\s*(?:CC|/ ?mois|par mois)", title + " " + t)
        photos = list(dict.fromkeys(re.findall(r'https://img\.paruvendu\.fr/media_ext/[^"\'\s)]+', p)))
        return listing("paruvendu", u, title=title, price=num(price.group(1)) if price else None,
                       surface=surface_of(title) or surface_of(desc), rooms=rooms_of(title),
                       dpe=dpe_of(t), description=desc, photos=photos[:15])
    yield from _details("paruvendu", urls, parse, log)


def figaro_full_text(page, short):
    """La page n'affiche qu'un extrait ; le texte complet est une chaîne des données embarquées."""
    key = lambda x: re.sub(r"\W+", "", x.lower())
    probe = key(short)[40:100]  # le début diffère (mention « Exclusivité »), on compare le milieu
    best = short
    for lit in re.findall(r'"((?:[^"\\\n]|\\.){80,8000})"', page):
        try:
            text = clean(json.loads('"' + lit.replace("\\'", "'") + '"', strict=False))
        except ValueError:
            continue
        if probe and len(text) > len(best) and probe in key(text):
            best = text
    return best


def figaro(cfg, log):
    first = ("https://immobilier.lefigaro.fr/annonces/immobilier-location-appartement-"
             f"{cfg['slug']}+{cfg['zip']}.html")
    urls = _paginate("figaro", first, lambda n: first + f"?page={n}",
                     r'href="(/annonces/annonce-\d+\.html)"', first, cfg, log)

    def parse(u, p):
        title = meta(p, "og:title") or clean(re.search(r"<title>(.*?)</title>", p, re.S).group(1))
        if cfg["zip"] not in title:
            return None  # annonces sponsorisées d'autres villes
        price = re.search(r"([\d \xa0\u202f]+)\s*€", title)
        t = clean(p)
        d = re.search(r'<p class="truncated-description">(.*?)</p>', p, re.S)
        desc = clean(d.group(1)) if d else clean(meta(p, "og:description"))
        card = re.search(r"dpe-card--([A-G])\b", p)
        desc = figaro_full_text(p, desc)
        photos = list(dict.fromkeys(re.findall(r'https://lh3\.googleusercontent\.com/[A-Za-z0-9_\-=]+', p)))
        return listing("figaro", u, title=title, price=num(price.group(1)) if price else None,
                       surface=surface_of(title), rooms=rooms_of(title), dpe=card.group(1) if card else None,
                       description=desc.strip(), photos=photos[:12])
    yield from _details("figaro", urls, parse, log)


def laforet(cfg, log):
    first = f"https://www.laforet.com/ville/location-appartement-{cfg['slug']}-{cfg['zip']}"
    urls = _paginate("laforet", first, lambda n: first + f"?page={n}",
                     r'href="(https://www\.laforet\.com/agence-immobiliere/[^"]+/louer/%s/appartement-[^"]+-\d+)"'
                     % cfg["slug"], first, cfg, log)

    def parse(u, p):
        title = clean(re.search(r"<title>(.*?)</title>", p, re.S).group(1))
        price = re.search(r"([\d \xa0\u202f]+)\s*€\s*/\s*mois", title)
        t = clean(p)
        end = t.find("Mentions légales et barèmes")
        starts = [m.end() for m in re.finditer(r"Description\s", t[:max(end, 0)])]
        desc = t[starts[-1]:end].strip()[:3000] if starts else clean(meta(p, "description"))
        photos = list(dict.fromkeys(re.findall(r'https://[^"\'\s]*laforet[^"\'\s]*\.(?:jpe?g|webp)', p)))
        return listing("laforet", u, title=title, price=num(price.group(1)) if price else None,
                       surface=surface_of(title), rooms=rooms_of(title), dpe=dpe_of(t),
                       description=desc, photos=photos[:12])
    yield from _details("laforet", urls, parse, log)


def orpi(cfg, log):
    first = f"https://www.orpi.com/location-immobiliere-{cfg['slug']}/louer-appartement/"
    urls = _paginate("orpi", first, lambda n: first + f"?page={n}",
                     r'href="(/annonce-location-appartement-[^"]+-%s-%s-[^"]+/)"' % (cfg["slug"], cfg["zip"]),
                     first, cfg, log)

    def parse(u, p):
        title = clean(re.search(r"<title>(.*?)</title>", p, re.S).group(1))
        price = re.search(r"([\d \xa0\u202f]+)\s*€", title)
        t = clean(p)
        d = re.search(r"L'avis de l'agent\s+(.{80,4000}?)Les informations sur les risques", t, re.S)
        photos = list(dict.fromkeys(re.findall(r'https://[^"\'\s]*orpi[^"\'\s]*\.(?:jpe?g|webp)', p)))
        return listing("orpi", u, title=title, price=num(price.group(1)) if price else None,
                       surface=surface_of(title), rooms=rooms_of(title), dpe=dpe_of(t),
                       description=(d.group(1) if d else clean(meta(p, "description"))), photos=photos[:12])
    yield from _details("orpi", urls, parse, log)


def immojeune(cfg, log):
    first = f"https://www.immojeune.com/logement-etudiant/{cfg['slug']}-{cfg['dept']}.html"
    urls = _paginate("immojeune", first, lambda n: first + f"?page={n}",
                     r'href="(/location-etudiant/%s-%s/[^"]+\.html)"' % (cfg["slug"], cfg["dept"]),
                     first, cfg, log)

    def parse(u, p):
        title = meta(p, "og:title") or clean(re.search(r"<title>(.*?)</title>", p, re.S).group(1))
        t = clean(p)
        price = re.search(r"([\d \xa0\u202f]{2,7})\s*€\s*(?:CC|/ ?mois|par mois)?", t)
        d = re.search(r"Description\s+(.{60,2000}?)(?:Voir plus|Lire la suite|Équipements|Caractéristiques)", t, re.S)
        return listing("immojeune", u, title=title, price=num(price.group(1)) if price else None,
                       surface=surface_of(title) or surface_of(t[:3000]), rooms=rooms_of(title),
                       dpe=dpe_of(t), description=d.group(1) if d else clean(meta(p, "description")))
    yield from _details("immojeune", urls, parse, log)


# ---------------------------------------------------------------- Leboncoin / SeLoger
# Ces sites refusent les clients automatisés : on ne contourne pas leur protection.
# À la place, on lit les pages que VOUS enregistrez depuis votre navigateur
# (Ctrl+S, « Page web, HTML seul ») et déposez dans immo/import/.
def _walk(o):
    if isinstance(o, dict):
        yield o
        o = o.values()
    elif not isinstance(o, list):
        return
    for v in o:
        yield from _walk(v)


def parse_saved(page):
    """Annonces contenues dans une page Leboncoin (liste ou fiche) ou une fiche SeLoger."""
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if m and "leboncoin" in page:
        seen = set()
        for a in _walk(json.loads(m.group(1))):
            if "list_id" not in a or "subject" not in a or a["list_id"] in seen:
                continue
            seen.add(a["list_id"])
            at = {x["key"]: x.get("value") for x in a.get("attributes", [])}
            where = a.get("location", {})
            yield listing(
                "leboncoin", a.get("url"), title=a["subject"], price=num((a.get("price") or [None])[0]),
                surface=num(at.get("square")), rooms=num(at.get("rooms")),
                dpe=(at.get("energy_rate") or "").upper() or None, description=a.get("body", ""),
                photos=(a.get("images") or {}).get("urls_large", []), lat=where.get("lat"),
                lon=where.get("lng"), loc_precision="annonce (approx.)" if where.get("lat") else None,
                address=where.get("city_label"), published=a.get("first_publication_date"))
        return
    url = meta(page, "og:url") or ""
    title = meta(page, "og:title") or ""
    if "seloger.com" in url and title:
        price = re.search(r"([\d \xa0\u202f]+)\s*€", title + " " + clean(page)[:3000])
        yield listing("seloger", url, title=title, price=num(price.group(1)) if price else None,
                      surface=surface_of(title), rooms=rooms_of(title), dpe=dpe_of(clean(page)),
                      description=clean(meta(page, "og:description")),
                      photos=[x for x in [meta(page, "og:image")] if x])


def importation(cfg, log):
    for f in sorted((HERE / "import").glob("*.htm*")):
        found = list(parse_saved(f.read_text(errors="replace")))
        log(f"import: {f.name} -> {len(found)} annonce(s)")
        yield from found


SOURCES = {f.__name__: f for f in
           (bienici, locservice, paruvendu, figaro, laforet, orpi, immojeune, importation)}
