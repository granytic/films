"""Séances de cinéma à Paris, notées par SensCritique : AlloCiné pour le jour même, offi.fr pour la suite.

Usage : python collect_cinema.py            (à relancer chaque jour)
        python collect_cinema.py --sans-benshi
Produit cinema.json et cinema.html (page autonome, triée par note décroissante).
Réutilise les caches de collect.py : sc_cache.json (SensCritique) et benshi_cache.json (Benshi),
plus allocine_cache.json (année de production, durée, titre original de chaque film).

AlloCiné interdit son API interne (/_/) dans robots.txt : on ne lit que les pages HTML
publiques des salles et des films, au rythme d'une page par seconde environ.
"""
import base64
import html as htmlmod
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import collect
import offi
from collect import norm, clean_genres

HERE = Path(__file__).parent
UA = collect.UA
BASE = "https://www.allocine.fr"
PARIS = "/salle/cinema/ville-115755/"
INTERVAL = 1.0
_last = [0.0]


def get(url):
    wait = _last[0] + INTERVAL - time.time()
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.time()
    for i in range(3):
        r = subprocess.run(["curl", "-s", "-L", "-A", UA, "--max-time", "40", "-w", "\n%{http_code}", url],
                           capture_output=True)
        out = r.stdout.decode("utf-8", "replace")
        body, _, code = out.rpartition("\n")
        if code == "200":
            return body
        if code == "429":
            print("  AlloCiné limite les requêtes, pause 60s…", flush=True)
            time.sleep(60)
        else:
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url} : HTTP {code}")


def text(s):
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def unobf(cls):
    """AlloCiné masque ses liens : classe « ACr…base64… » -> URL."""
    m = re.search(r"\b(ACr[A-Za-z0-9+/=]+)", cls or "")
    if not m:
        return None
    raw = m.group(1).replace("ACr", "")
    try:
        u = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
    except Exception:  # noqa: BLE001
        return None
    return u if u.startswith("http") else BASE + u

# ---------------------------------------------------------------- salles


def arrondissement(addr):
    m = re.search(r"\b75(0\d\d|116)\b", addr or "")
    if not m:
        return None
    n = 16 if m.group(1) == "116" else int(m.group(1))
    return "1er" if n == 1 else f"{n}e"


def fetch_theaters():
    theaters, page = {}, 1
    while page <= 15:
        t = get(f"{BASE}{PARIS}" + (f"?page={page}" if page > 1 else ""))
        found = 0
        for card in t.split('class="theater-card')[1:]:
            m = re.search(r'href="/seance/salle_gen_csalle=(C\d+)\.html">\s*(.*?)\s*</a>', card, re.S)
            if not m or m.group(1) in theaters:
                continue
            addr = text((re.search(r'<address[^>]*>(.*?)</address>', card, re.S) or [None, ""])[1])
            theaters[m.group(1)] = {"id": m.group(1), "name": text(m.group(2)), "address": addr,
                                    "arr": arrondissement(addr)}
            found += 1
        if not found:
            break
        page += 1
    print(f"  {len(theaters)} salles à Paris", flush=True)
    return list(theaters.values())

# ---------------------------------------------------------------- séances d'une salle

MOIS = {m: i for i, m in enumerate(["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
                                     "septembre", "octobre", "novembre", "décembre"], 1)}


def age_from_certificate(c):
    c = (c or "").lower()
    m = re.search(r"moins de (\d+)", c)
    if m:
        return f"-{m.group(1)}"
    if "tout public" in c or "tous publics" in c:
        return "TP"
    return None


def parse_theater(t):
    films = []
    for card in t.split('class="card entity-card entity-card-list movie-card-theater')[1:]:
        m = re.search(r'class="meta-title-link" href="/film/fichefilm_gen_cfilm=(\d+)\.html">(.*?)</a>', card, re.S)
        if not m:
            continue
        info = (re.search(r'meta-body-info">(.*?)</div>', card, re.S) or [None, ""])[1]
        genres = [text(g) for g in re.findall(r'dark-grey-link">(.*?)</span>', info, re.S)]
        rel = (re.search(r'class="date">(.*?)</span>', info) or [None, None])[1]
        direction = (re.search(r'meta-body-direction[^"]*">(.*?)</div>', card, re.S) or [None, ""])[1]
        directors = [text(d) for d in re.findall(r'dark-grey-link">(.*?)</span>', direction, re.S)]
        cert = text((re.search(r'certificate-text">(.*?)</span>', card, re.S) or [None, ""])[1])
        shows = []
        for v in re.split(r'<div class="showtimes-version', card)[1:]:
            label = text((re.search(r'class="text">(.*?)</div>', v, re.S) or [None, ""])[1])
            vm = re.search(r"\bEn (VOST|VO|VF)\w*", label)
            version = vm.group(1).replace("VOST", "VO") if vm else ""
            for s in re.finditer(r'<span class="([^"]*showtimes-hour-item[^"]*)"[^>]*data-showtime-time="([^"]+)"', v):
                shows.append({"t": s.group(2)[:16], "v": version, "url": unobf(s.group(1))})
        if shows:
            films.append({"acId": m.group(1), "title": text(m.group(2)), "genres": genres,
                          "directors": directors, "release": text(rel) if rel else None,
                          "age": age_from_certificate(cert), "shows": shows})
    return films

# ---------------------------------------------------------------- fiche film (année, durée, titre original)


def film_details(ac_id):
    t = get(f"{BASE}/film/fichefilm_gen_cfilm={ac_id}.html")
    plain = text(re.sub(r"<script.*?</script>|<style.*?</style>", "", t, flags=re.S))
    year = re.search(r"Année de production\s+((?:19|20)\d\d)", plain)
    dur = re.search(r"\b(\d)h\s?(\d{1,2})\s?min\b", plain)
    orig = re.search(r"Titre original\s+(.+?)\s+(?:Distributeur|Récompenses|Année de production|Nationalit)", plain)
    return {"year": int(year.group(1)) if year else None,
            "runtime": int(dur.group(1)) * 60 + int(dur.group(2)) if dur else None,
            "original": orig.group(1).strip() if orig else None}

# ---------------------------------------------------------------- assemblage


def load(name):
    p = HERE / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save(name, d):
    (HERE / name).write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def main():
    print("Salles…", flush=True)
    theaters = fetch_theaters()
    films = {}
    print("Séances…", flush=True)
    for i, th in enumerate(theaters, 1):
        try:
            parsed = parse_theater(get(f"{BASE}/seance/salle_gen_csalle={th['id']}.html"))
        except Exception as e:  # noqa: BLE001
            print("  erreur salle", th["name"], e, file=sys.stderr)
            continue
        for f in parsed:
            m = films.setdefault(f["acId"], {k: f[k] for k in ("acId", "title", "genres", "directors", "release", "age")}
                                 | {"cinemas": []})
            m["age"] = m["age"] or f["age"]
            m["cinemas"].append({"id": th["id"], "shows": f["shows"]})
        if i % 20 == 0:
            print(f"  {i}/{len(theaters)} salles", flush=True)
    films = list(films.values())
    print(f"  {len(films)} films à l'affiche", flush=True)

    print("Fiches films…", flush=True)
    ac = load("allocine_cache.json")
    for f in films:
        if f["acId"] not in ac:
            try:
                ac[f["acId"]] = film_details(f["acId"])
            except Exception as e:  # noqa: BLE001
                print("  erreur fiche", f["title"], e, file=sys.stderr)
                ac[f["acId"]] = {}
        d = ac.get(f["acId"]) or {}
        f["year"] = d.get("year") or (int(f["release"][-4:]) if f.get("release") and f["release"][-4:].isdigit() else None)
        f["runtime"] = d.get("runtime")
        f["original"] = d.get("original")
        f["director"] = ", ".join(f.pop("directors")[:2]) or None
        f["url"] = f"{BASE}/film/fichefilm_gen_cfilm={f['acId']}.html"
    save("allocine_cache.json", ac)

    print("Jours suivants…", flush=True)
    oc = load("offi_cache.json")
    try:
        offi.programme(theaters, films, oc)
    except Exception as e:  # noqa: BLE001
        print("  offi.fr indisponible, séances du jour seulement :", e, file=sys.stderr)
    save("offi_cache.json", oc)

    # SensCritique (même cache que collect.py)
    cache = load("sc_cache.json")
    for f in films:  # homonyme d'un autre réalisateur : on cherche de nouveau
        k = f"{norm(f['title'])}|{f['year']}"
        if collect.same_director(f.get("director"), cache.get(k, {}).get("dirs")) is False:
            del cache[k]
    collect.retry_misses(cache, [f"{norm(f['title'])}|{f['year']}" for f in films], limit=40)
    todo = [f for f in films if f"{norm(f['title'])}|{f['year']}" not in cache]
    print(f"Notes SensCritique… {len(films) - len(todo)} en cache, {len(todo)} à chercher", flush=True)
    for i, f in enumerate(todo, 1):
        try:
            r = collect.sc_match(f["title"], f["year"], f.get("original"), f.get("director"))
            if not r.get("id") and f.get("release"):  # ressortie : l'année AlloCiné peut être celle de la reprise
                r = collect.sc_match(f["title"], None, f.get("original"), f.get("director"))
            cache[f"{norm(f['title'])}|{f['year']}"] = r
        except Exception as e:  # noqa: BLE001
            print("  SC erreur:", f["title"], e, file=sys.stderr)
        if i % 50 == 0:
            save("sc_cache.json", cache)
    save("sc_cache.json", cache)
    for f in films:
        f["sc"] = cache.get(f"{norm(f['title'])}|{f['year']}", {"id": None, "rating": None, "url": None})
        if not f["genres"] and f["sc"].get("genres"):
            f["genres"] = f["sc"]["genres"][:3]
        f["genres"] = clean_genres(f["genres"])

    # Benshi (même cache que collect.py)
    if "--sans-benshi" not in sys.argv:
        bc = load("benshi_cache.json")
        btodo = [f for f in films if collect.benshi_candidate(f) and f"{norm(f['title'])}|{f['year']}" not in bc]
        print(f"Âges Benshi… {len(btodo)} films à chercher", flush=True)
        for f in btodo:
            try:
                bc[f"{norm(f['title'])}|{f['year']}"] = collect.benshi_match(f["title"], f["year"], f.get("original"))
            except Exception as e:  # noqa: BLE001
                print("  Benshi erreur:", f["title"], e, file=sys.stderr)
        save("benshi_cache.json", bc)
        for f in films:
            b = bc.get(f"{norm(f['title'])}|{f['year']}") or {}
            if b.get("age") is not None:
                f["benshi"] = b

    # filmspourenfants.net et AlloCiné Kids (guides partagés avec collect.py)
    kc = load("enfants_cache.json")
    guide = collect.fpe_by_title(collect.fpe_index(kc))
    ackids = collect.ac_kids_index(kc)
    by_url = {x[4]: x for x in ackids}  # même fiche AlloCiné : pas besoin de comparer les titres
    ackids = collect.fpe_by_title(ackids)
    save("enfants_cache.json", kc)
    for f in films:
        dirs = f.get("director") or ", ".join(f["sc"].get("dirs") or [])
        g = collect.fpe_match(guide, f["title"], f["year"], f.get("original"), dirs)
        if g:
            f["fpe"] = g
        x = by_url.get(f["url"])
        g = {"age": x[3], "url": x[4]} if x else (
            collect.fpe_match(ackids, f["title"], f["year"], f.get("original"), dirs) if f["acId"].startswith("o") else None)
        if g:
            f["ack"] = g
    print(f"Enfants : {sum(1 for f in films if f.get('benshi') or f.get('fpe') or f.get('ack'))} films avec un âge conseillé", flush=True)

    for f in films:
        f.pop("original", None)
        f.pop("release", None)
    films.sort(key=lambda f: (f["sc"].get("rating") is None, -(f["sc"].get("rating") or 0), f["title"]))
    data = {"generated": collect.paris_now(),
            "theaters": {t["id"]: {k: t[k] for k in ("name", "address", "arr")} for t in theaters},
            "films": films}
    save("cinema.json", data)
    tpl = (HERE / "template_cinema.html").read_text(encoding="utf-8")
    (HERE / "cinema.html").write_text(
        tpl.replace("/*__DATA__*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/")), encoding="utf-8")
    rated = sum(1 for f in films if f["sc"].get("rating") is not None)
    print(f"OK : {len(films)} films dans {len(theaters)} salles, {rated} notés -> cinema.html")


if __name__ == "__main__":
    main()
