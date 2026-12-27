"""Séances des jours suivants à Paris (source : pages publiques de L'Officiel des spectacles, offi.fr).

AlloCiné ne montre sur ses pages publiques que le jour même ; les autres jours passent par son API
interne, interdite par son robots.txt. offi.fr affiche le programme de chaque salle jusqu'au mardi
et autorise la lecture de ces pages. Le site renvoie des erreurs 503 si on va trop vite : une page
toutes les 2 secondes, et on patiente en cas de refus.
"""
import html as htmlmod
import re
import subprocess
import sys
import time
from datetime import date, timedelta

import collect
from collect import norm

BASE = "https://www.offi.fr/cinema/"
INTERVAL = 2.0
_last = [0.0]
MOIS = {m: i for i, m in enumerate(["janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet", "aout",
                                    "septembre", "octobre", "novembre", "decembre"], 1)}
# mots qui ne distinguent pas une salle d'une autre
VIDES = {"le", "la", "les", "l", "du", "de", "des", "d", "cinema", "cinemas", "cine", "theatre", "the"}


def get(url):
    for i in range(5):
        time.sleep(max(0, _last[0] + INTERVAL + 8 * i - time.time()))
        r = subprocess.run(["curl", "-s", "-L", "-A", collect.UA, "--max-time", "40", "-w", "\n%{http_code}", url],
                           capture_output=True)
        _last[0] = time.time()
        body, _, code = r.stdout.decode("utf-8", "replace").rpartition("\n")
        if code == "200":
            return body
        if code == "404":
            break
    raise RuntimeError(f"{url} : HTTP {code}")


def text(s):
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def minutes(s):
    m = re.search(r"\b(\d)h(\d{2})?\b", s or "")
    return int(m.group(1)) * 60 + int(m.group(2) or 0) if m else None


def day_of(label, today):
    """« Lundi 28 Décembre » -> 2026-12-28 (l'année la plus proche d'aujourd'hui)."""
    m = re.search(r"(\d{1,2})\s+(\S+)", label)
    if not m or norm(m.group(2)) not in MOIS:
        return None
    ds = []
    for y in (today.year - 1, today.year, today.year + 1):
        try:
            ds.append(date(y, MOIS[norm(m.group(2))], int(m.group(1))))
        except ValueError:  # 29 février
            pass
    return min(ds, key=lambda d: abs(d - today)).isoformat()


def theater_links():
    """Adresse de page -> arrondissement."""
    out = {}
    for n in range(1, 21):
        arr = "1er" if n == 1 else f"{n}e"
        try:
            t = get(f"{BASE}paris-{arr}.html")
        except Exception as e:  # noqa: BLE001
            print("  offi, erreur", arr, e, file=sys.stderr)
            continue
        for slug in re.findall(r'href="https://www\.offi\.fr/cinema/([a-z0-9-]+-\d+)\.html"', t):
            out.setdefault(slug, arr)
    return out


def parse_theater(t, today):
    """Nom, adresse et séances d'une salle : [{id, slug, title, runtime, genre, shows}]."""
    name = text((re.search(r"<h1[^>]*>(.*?)</h1>", t, re.S) or [None, ""])[1])
    days = dict(re.findall(r'href="#(t_\d+)" role="tab"[^>]*>(.*?)</a>', t, re.S))
    films = {}
    for part in re.split(r'<div role="tabpanel"', t)[1:]:
        m = re.search(r'id="(t_\d+)"', part[:300])
        day = m and m.group(1) in days and day_of(text(days[m.group(1)]), today)
        if not day:
            continue
        for card in part.split('id="minifiche_')[1:]:
            a = re.search(r'<h5[^>]*>\s*<a[^>]*href="[^"]*/evenement/([^"]+?-(\d+))\.html"[^>]*>(.*?)</a>', card, re.S)
            if not a:
                continue
            tags = [text(x) for x in re.findall(r'item-info">(.*?)</span>', card, re.S)]
            f = films.setdefault(a.group(2), {
                "id": a.group(2), "slug": a.group(1), "title": text(a.group(3)),
                "runtime": next((minutes(x) for x in tags if minutes(x)), None),
                "genre": tags[0] if tags and not minutes(tags[0]) else None, "shows": []})
            desc = card.split("single-event-description", 1)[-1]
            # une même fiche peut avoir plusieurs blocs : version, puis horaires
            for b in re.split(r'(?=<div class="d-md-block)', desc):
                note = text((re.search(r'text-secondary-grey"\s*>(.*?)</span>', b, re.S) or [None, ""])[1])
                v = re.match(r"(VO|VF)\b", note)
                for h in re.findall(r'event-times">\s*(\d{1,2}):(\d\d)', b):
                    f["shows"].append({"t": f"{day}T{int(h[0]):02d}:{h[1]}", "v": v.group(1) if v else "", "url": None})
    return name, [f for f in films.values() if f["shows"]]


def film_details(slug):
    t = get(f"{BASE}evenement/{slug}.html")
    sub = (re.search(r'class="page-subtitle">(.*?)</div>', t, re.S) or [None, ""])[1]
    plain = text(re.sub(r"<script.*?</script>|<style.*?</style>", "", t, flags=re.S))
    year = re.search(r"Année de production\s*:\s*((?:18|19|20)\d\d)", plain) or re.search(r"\(((?:18|19|20)\d\d)\)", text(sub))
    orig = re.search(r"Titre original\s*:\s*(.+?)\s+(?:Réalisation|Principaux artistes|Genre|Nationalité|Langue de tournage|Durée)\s*:", plain)
    dur = re.search(r"Durée\s*:\s*(\dh\d{0,2})", plain)
    return {"directors": [text(x) for x in re.findall(r'itemprop="name">(.*?)</span>', sub, re.S)],
            "year": int(year.group(1)) if year else None,
            "original": orig.group(1) if orig and len(orig.group(1)) < 120 else None,
            "runtime": minutes(dur.group(1)) if dur else None}


def words(name):
    return {w for w in norm(name).split() if w not in VIDES}


# noms trop différents pour être rapprochés tout seuls
ALIAS = {"pathe la geode cite des sciences et de l industrie": "La Géode - IMAX"}


def match_theater(name, arr, theaters):
    """Salle AlloCiné du même arrondissement : un nom contenu dans l'autre, ou un tiers des mots en commun."""
    name = ALIAS.get(norm(name), name)
    w, best, top = words(name), None, (0, 0)
    for th in theaters:
        o = words(th["name"])
        if th["arr"] != arr or not w & o:
            continue
        s = (len(w & o) / min(len(w), len(o)) == 1, len(w & o) / len(w | o))
        if (s[0] or s[1] >= 0.3) and s > top:
            best, top = th, s
    return best


def programme(theaters, films, cache):
    """Ajoute les séances d'offi.fr à celles d'AlloCiné (listes modifiées sur place).

    Salle connue d'AlloCiné : seulement les jours suivants. Salle absente d'AlloCiné : tous les jours.
    `cache` garde réalisateur, année et durée de chaque fiche offi.fr."""
    today = date.fromisoformat(collect.paris_now()[:10])
    links = theater_links()
    if not links:
        raise RuntimeError("aucune salle lue sur offi.fr")
    print(f"  offi.fr : {len(links)} salles", flush=True)
    seen = {}  # fiche offi -> {film, séances par salle}
    base = list(theaters)
    for i, (slug, arr) in enumerate(links.items(), 1):
        try:
            name, prog = parse_theater(get(f"{BASE}{slug}.html"), today)
        except Exception as e:  # noqa: BLE001
            print("  offi, erreur salle", slug, e, file=sys.stderr)
            continue
        if not prog or not name:
            continue
        th = match_theater(name, arr, base)
        if th:
            for f in prog:
                f["shows"] = [s for s in f["shows"] if s["t"][:10] > today.isoformat()]
        else:
            th = {"id": "o" + slug.rsplit("-", 1)[1], "name": name, "address": "", "arr": arr}
            theaters.append(th)
        for f in prog:
            if f["shows"]:
                seen.setdefault(f["id"], {"film": f, "cinemas": []})["cinemas"].append((th["id"], f["shows"]))
        if i % 20 == 0:
            print(f"  {i}/{len(links)} salles", flush=True)

    by_title = {}
    for f in films:
        for t in {norm(f["title"]), norm(f.get("original") or "")} - {""}:
            by_title.setdefault(t, []).append(f)
    new = 0
    for oid, x in seen.items():
        o = x["film"]
        same = by_title.get(norm(o["title"]), [])
        # même titre et même durée : inutile d'ouvrir la fiche
        film = next((f for f in same if o["runtime"] and f.get("runtime") and abs(f["runtime"] - o["runtime"]) <= 3), None)
        if not film:
            if oid not in cache:
                try:
                    cache[oid] = film_details(o["slug"])
                except Exception as e:  # noqa: BLE001
                    print("  offi, erreur fiche", o["title"], e, file=sys.stderr)
            d = cache.get(oid) or {}
            director = ", ".join((d.get("directors") or [])[:2]) or None
            cands = same + by_title.get(norm(d.get("original") or ""), [])
            for f in cands:
                who = collect.same_director(director, f.get("director"))
                near = bool(d.get("year") and f.get("year") and abs(d["year"] - f["year"]) <= 1)
                if who or (who is None and near):
                    film = f
                    break
            if not film:  # « La Bataille de Gaulle - Partie 2 : … » : titre contenu dans l'autre, même durée
                w = collect._title_words(o["title"])
                for f in films:
                    wf = collect._title_words(f["title"])
                    if (w and wf and (w <= wf or wf <= w) and collect.same_director(director, f.get("director"))
                            and d.get("year") and f.get("year") and abs(d["year"] - f["year"]) <= 1
                            and abs((f.get("runtime") or 0) - (d.get("runtime") or 0)) <= 5):
                        film = f
                        break
        if not film:
            film = {"acId": "o" + oid, "title": o["title"], "genres": [o["genre"]] if o["genre"] else [],
                    "release": None, "age": None, "cinemas": [], "year": d.get("year"),
                    "runtime": d.get("runtime") or o["runtime"], "original": d.get("original"),
                    "director": director, "url": f"{BASE}evenement/{o['slug']}.html"}
            films.append(film)
            by_title.setdefault(norm(film["title"]), []).append(film)
            new += 1
        for tid, shows in x["cinemas"]:
            c = next((c for c in film["cinemas"] if c["id"] == tid), None)
            if not c:
                c = {"id": tid, "shows": []}
                film["cinemas"].append(c)
            have = {s["t"] for s in c["shows"]}
            for s in shows:
                if s["t"] not in have:
                    have.add(s["t"])
                    c["shows"].append(s)
    print(f"  offi.fr : {len(seen)} films au programme, dont {new} absents d'AlloCiné aujourd'hui", flush=True)
