"""Collecte les films gratuits (ARTE, TF1+, M6+, france.tv…) et leur note SensCritique.

Usage : python collect.py
Produit films.json et index.html (page autonome, triée par note décroissante).
Les correspondances SensCritique sont mises en cache dans sc_cache.json.
"""
import base64
import html as htmlmod
import json
import os
import re
import subprocess
import urllib.parse
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import requests

import arte

HERE = Path(__file__).parent
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36"
S = requests.Session()
S.headers["User-Agent"] = UA

PLATFORMS = {
    "art": "ARTE",
    "tf1": "TF1+",
    "sxp": "M6+",
    "ftv": "france.tv",
    # « Autres » (désactivées par défaut sur la page) : catalogues gratuits sans publicité
    "ffr": "filmfriend",
    "ctx": "Cultpix",
    "ytf": "YouTube · CINE FEEL",
    "ytg": "YouTube · CINEGOLD",
    # courts métrages, uniquement dans la rubrique « Enfants »
    "fpc": "films-pour-enfants.com",
}
OTHERS = ["ffr", "ctx", "ytf", "ytg"]
KIDS_ONLY = ["fpc"]
YOUTUBE = {"ytf": "CINE_FEEL_FILMS", "ytg": "CINEGOLD_1"}

# ---------------------------------------------------------------- utilitaires

def paris_now():
    """Heure de Paris, y compris sur les serveurs GitHub (qui sont en UTC)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Paris")).strftime("%Y-%m-%d %H:%M")
    except Exception:  # noqa: BLE001  (Windows sans base de fuseaux : heure locale)
        return datetime.now().strftime("%Y-%m-%d %H:%M")


def norm(s):
    # apostrophe courbe et ligatures : « L’Enfant » = « L'Enfant », « sœurs » = « soeurs »
    s = re.sub(r"[’‘ʼ`´]", " ", s or "")
    for a, b in (("œ", "oe"), ("Œ", "OE"), ("æ", "ae"), ("Æ", "AE")):
        s = s.replace(a, b)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"&", " et ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def norm_age(a):
    """Classification CSA : 'TP' (tous publics) ou '-10', '-12', '-16', '-18'."""
    a = str(a or "").strip().upper()
    if a in ("TP", "U", "0", "ALL", "TOUS PUBLICS"):
        return "TP"
    m = re.search(r"(10|12|16|18)", a)
    return f"-{m.group(1)}" if m else None


_last = [0.0]
SC_INTERVAL = 0.7  # secondes entre deux requêtes SensCritique (évite le blocage 429)


class RateLimited(RuntimeError):
    pass


def post_json(url, payload, headers=None, tries=6, throttle=False, give_up_429=False):
    for i in range(tries):
        if throttle:
            wait = _last[0] + SC_INTERVAL - time.time()
            if wait > 0:
                time.sleep(wait)
            _last[0] = time.time()
        try:
            r = S.post(url, json=payload, headers=headers or {}, timeout=30)
        except requests.RequestException:
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))
            continue
        if r.status_code == 200:
            return r.json()
        if r.status_code == 429:
            site = requests.utils.urlparse(url).hostname
            if give_up_429:
                raise RateLimited(f"{site} refuse les requêtes (429)")
            pause = min(int(r.headers.get("retry-after") or 60), 240)
            print(f"  {site} limite les requêtes, pause {pause}s…", flush=True)
            time.sleep(pause)
            continue
        if r.status_code in (502, 503, 504):
            time.sleep(3 * (i + 1))
            continue
        r.raise_for_status()
    raise RuntimeError(f"{url} : échec après {tries} essais")

# ---------------------------------------------------------------- JustWatch (ARTE, TF1+, M6+)

JW_Q = """query($after:String,$pk:[String!]){
  popularTitles(country:FR, first:100, after:$after,
    filter:{objectTypes:[MOVIE], packages:$pk, monetizationTypes:[FREE,ADS]}){
    totalCount pageInfo{hasNextPage endCursor}
    edges{ node{ objectId
      content(country:FR, language:"fr"){ title originalTitle originalReleaseYear runtime
        posterUrl(profile:S166, format:JPG) externalIds{imdbId}
        ageCertification genres{translation(language:"fr")} credits(role:DIRECTOR){name} }
      offers(country:FR, platform:WEB){ monetizationType standardWebURL package{shortName} }
    } } } }"""


JW_SEARCH_Q = """query($q:String!){
  popularTitles(country:FR, first:5, filter:{objectTypes:[MOVIE], searchQuery:$q}){
    edges{ node{ content(country:FR, language:"fr"){ title originalTitle originalReleaseYear } } } } }"""


def same_film(title, year, cand_title, cand_year):
    """Le candidat (titre français, année) désigne-t-il le même film ?
    Mots du titre (sans les petits mots) : l'un des deux ensembles doit contenir l'autre
    (« Dune de Jodorowsky » / « Jodorowsky's Dune » oui, « Cercle des tricheuses » / « Cercle des neiges » non),
    et même année à un an près ; sans année, il faut exactement les mêmes mots, et au moins deux."""
    wa = {w for w in norm(title).split() if len(w) > 2}
    wb = {w for w in norm(cand_title).split() if len(w) > 2}
    if year and cand_year:
        same_words = bool(wa) and (wa == wb or (min(len(wa), len(wb)) >= 2 and (wa <= wb or wb <= wa)))
        return same_words and abs(cand_year - year) <= 1
    return wa == wb and len(wa) >= 2


def search_query(title):
    return re.sub(r"[\"«»“”]", " ", title).strip()


def jw_original(title, year):
    """Titre original d'un film connu seulement par son titre français (france.tv), via JustWatch."""
    j = post_json("https://apis.justwatch.com/graphql", {"query": JW_SEARCH_Q, "variables": {"q": search_query(title)}},
                  tries=3, give_up_429=True)
    for e in (j.get("data") or {}).get("popularTitles", {}).get("edges", []):
        c = e["node"]["content"]
        if same_film(title, year, c.get("title"), c.get("originalReleaseYear")):
            return c.get("originalTitle") or ""
    return ""


TMDB_API = "https://api.themoviedb.org/3"


def tmdb_get(path, params=None):
    """GET sur l'API TMDb (en français). None sans clé TMDB_TOKEN."""
    token = os.environ.get("TMDB_TOKEN", "").strip()
    if not token:
        return None
    params = {"language": "fr-FR", **(params or {})}
    headers = {"accept": "application/json"}
    if len(token) > 40:
        headers["Authorization"] = f"Bearer {token}"
    else:
        params["api_key"] = token
    for i in range(3):
        r = S.get(f"{TMDB_API}{path}", params=params, headers=headers, timeout=30)
        if r.status_code == 429:
            time.sleep(min(int(r.headers.get("retry-after") or 2), 10))
            continue
        r.raise_for_status()
        return r.json()
    raise RateLimited("api.themoviedb.org refuse les requêtes (429)")


def tmdb_movie(title, year=None, runtime=None):
    """Année, titre original, réalisateur et IMDb d'un film connu par son seul titre (vidéo YouTube).
    Parmi les films TMDb de même titre, on garde celui dont la durée est la plus proche.
    None sans clé TMDb, {} si rien ne convient."""
    params = {"query": search_query(title), "include_adult": "false"}
    if year:
        params["year"] = year
    j = tmdb_get("/search/movie", params)
    if j is None:
        return None
    t = norm(title)
    cands = [c for c in j.get("results", [])[:10] if t in (norm(c.get("title")), norm(c.get("original_title")))][:4]
    best, gap = None, None
    for c in cands:
        d = tmdb_get(f"/movie/{c['id']}", {"append_to_response": "credits"}) or {}
        g = abs((d.get("runtime") or 0) - runtime) if runtime and d.get("runtime") else 999
        if best is None or g < gap:
            best, gap = d, g
    if not best or (runtime and gap != 999 and gap > 15):
        return {}
    dirs = [p["name"] for p in (best.get("credits") or {}).get("crew", []) if p.get("job") == "Director"]
    return {"year": int(best["release_date"][:4]) if best.get("release_date") else None,
            "original": best.get("original_title"), "director": ", ".join(dirs[:2]) or None,
            "imdb": best.get("imdb_id") or None}


def tmdb_original(title, year):
    """Titre original via TMDb (themoviedb.org), en secours de JustWatch qui refuse la recherche depuis GitHub.
    Clé à fournir dans la variable d'environnement TMDB_TOKEN : le « jeton d'accès en lecture » (long)
    ou la « clé d'API » (courte) de https://www.themoviedb.org/settings/api. Sans clé, renvoie None."""
    j = tmdb_get("/search/movie", {"query": search_query(title), "include_adult": "false"})
    if j is None:
        return None
    for c in j.get("results", [])[:7]:
        y = int(c["release_date"][:4]) if c.get("release_date") else None
        if same_film(title, year, c.get("title"), y):
            return c.get("original_title") or ""
    return ""


def fetch_justwatch(pk, types=("FREE", "ADS")):
    out, after = [], None
    while True:
        j = post_json("https://apis.justwatch.com/graphql", {"query": JW_Q, "variables": {"pk": [pk], "after": after}})
        pt = j["data"]["popularTitles"]
        for e in pt["edges"]:
            n = e["node"]
            c = n["content"]
            offers = [o for o in n["offers"] if o["package"]["shortName"] == pk and o["monetizationType"] in types
                      and o.get("standardWebURL")]
            if not offers:
                continue
            poster = c.get("posterUrl")
            out.append({
                "title": c["title"],
                "original": c.get("originalTitle"),
                "year": c.get("originalReleaseYear"),
                "runtime": c.get("runtime"),
                "poster": f"https://images.justwatch.com{poster}" if poster else None,
                "imdb": (c.get("externalIds") or {}).get("imdbId"),
                "platform": pk,
                "url": offers[0]["standardWebURL"],
                "director": ", ".join(x["name"] for x in (c.get("credits") or [])[:2]) or None,
                "genres": [g["translation"] for g in (c.get("genres") or []) if g.get("translation")],
                "age": norm_age(c.get("ageCertification")),
            })
        if not pt["pageInfo"]["hasNextPage"]:
            break
        after = pt["pageInfo"]["endCursor"]
    print(f"  {PLATFORMS[pk]}: {len(out)} films", flush=True)
    return out

# ---------------------------------------------------------------- france.tv

FTV_CATS = ["films", "films_films-comedie", "films_films-drame", "films_films-suspense", "films_films-d-animation"]


def ftv_slug(s):
    return norm(s).replace(" ", "-")


def ftv_url(it):
    """Adresse de la page du film. france.tv exige la bonne sous-catégorie dans le chemin
    (/films/films-drame/…) : sinon il redirige vers la bonne page, ou vers un direct.
    On essaie chaque sous-catégorie puis /films/, et on garde la page qui répond."""
    slug = f"{it['id']}-{ftv_slug(it['title'])}.html"
    paths = [sc["url_complete"].replace("_", "/") for sc in it.get("sub_categories") or []
             if (sc.get("url_complete") or "").startswith("films_")] + ["films"]
    urls = [f"https://www.france.tv/{p}/{slug}" for p in dict.fromkeys(paths)]
    for u in urls:
        try:
            r = S.head(u, allow_redirects=False, timeout=20)
        except Exception:  # noqa: BLE001
            break
        if r.status_code == 200:
            return u
        loc = r.headers.get("location") or ""
        if r.status_code in (301, 302, 307, 308) and loc and "/direct" not in loc:
            return requests.compat.urljoin(u, loc)
    return urls[0]


def ftv_genres(it, collection_label):
    out = []
    for sc in it.get("sub_categories") or []:
        lab = re.sub(r"^Films? (d'|de |)", "", sc.get("label") or "").strip()
        if lab.lower().startswith("documentaire"):
            lab = "Documentaire"
        if lab and not re.search(r"courts? métrages|\d+-\d+ ans|magazine|décryptage", lab, re.I):
            lab = {"suspense": "Thriller", "animation": "Animation"}.get(lab.lower(), lab.capitalize())
            if lab not in out:
                out.append(lab)
    if "réel" in (collection_label or "").lower() and "Documentaire" not in out:
        out.append("Documentaire")
    return out


def fetch_francetv():
    films = {}
    for cat in FTV_CATS:
        try:
            d = S.get(f"https://api-mobile.yatta.francetv.fr/apps/categories/{cat}?platform=apps", timeout=30).json()
        except Exception as e:  # noqa: BLE001
            print("  france.tv:", cat, e, file=sys.stderr)
            continue
        for c in d.get("collections", []):
            for it in c.get("items", []):
                if it.get("type") not in ("unitaire", "integrale") or (it.get("duration") or 0) < 3600:
                    continue
                title = it.get("title")
                key = norm(title)
                if not key or key in films:
                    continue
                poster = None
                for img in it.get("images") or []:
                    urls = img.get("urls") or {}
                    poster = urls.get("w:400") or urls.get("w:800") or next(iter(urls.values()), None)
                    if img.get("type") in ("vignette_3x4", "carre"):
                        break
                films[key] = {
                    "title": title,
                    "year": it.get("production_year"),
                    "runtime": round((it.get("duration") or 0) / 60),
                    "poster": poster,
                    "imdb": None,
                    "platform": "ftv",
                    "url": ftv_url(it),
                    "director": it.get("director"),
                    "genres": ftv_genres(it, c.get("label")),
                    "age": norm_age(it.get("rating_csa_code")),
                    "until": it.get("end_date"),
                }
    out = list(films.values())
    print(f"  france.tv: {len(out)} films", flush=True)
    return out

# ---------------------------------------------------------------- YouTube

YT_GENRES = {"action", "aventure", "comédie", "drame", "romance", "thriller", "crime", "western", "guerre", "horreur",
             "policier", "musique", "comédie musicale", "comédie romantique", "comédie dramatique", "fantastique",
             "science-fiction", "historique", "drame historique", "biopic", "sport", "famille", "animation", "documentaire"}


def _yt_find(o, key):
    if isinstance(o, dict):
        if key in o:
            yield o[key]
        for v in o.values():
            yield from _yt_find(v, key)
    elif isinstance(o, list):
        for v in o:
            yield from _yt_find(v, key)


def _yt_page(items):
    vids, tok = [], None
    for it in items:
        lk = ((it.get("richItemRenderer") or {}).get("content") or {}).get("lockupViewModel")
        if lk:
            title = lk["metadata"]["lockupMetadataViewModel"]["title"]["content"]
            dur = next((b.get("text") for b in _yt_find(lk, "thumbnailBadgeViewModel")
                        if re.match(r"^\d+(:\d\d)+$", b.get("text") or "")), None)
            vids.append((lk.get("contentId"), title, dur))
        c = it.get("continuationItemRenderer")
        if c:
            tok = c["continuationEndpoint"]["continuationCommand"]["token"]
    return vids, tok


def youtube_videos(handle):
    """(id, titre, durée) de toutes les vidéos d'une chaîne, sans clé d'API (page publique + suite)."""
    yt = requests.Session()
    yt.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                     "(KHTML, like Gecko) Chrome/131 Safari/537.36", "Accept-Language": "fr-FR,fr"})
    yt.cookies.set("SOCS", "CAI", domain=".youtube.com")  # écran de consentement : refusé
    h = yt.get(f"https://www.youtube.com/@{handle}/videos", timeout=30).text
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", h)
    ver = re.search(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"', h)
    if not m or not ver:
        raise RuntimeError("page de la chaîne illisible")
    vids, tok = _yt_page(next(_yt_find(json.loads(m.group(1)), "richGridRenderer"))["contents"])
    for _ in range(50):
        if not tok:
            break
        r = yt.post("https://www.youtube.com/youtubei/v1/browse", timeout=30, json={
            "context": {"client": {"clientName": "WEB", "clientVersion": ver.group(1), "hl": "fr", "gl": "FR"}},
            "continuation": tok}).json()
        v, tok = _yt_page([x for a in _yt_find(r, "appendContinuationItemsAction") for x in a.get("continuationItems", [])])
        vids += v
    return vids


def fetch_youtube(pk, cache):
    """Films complets d'une chaîne YouTube. Titre de vidéo : « Titre (1989)⎪Acteur⎪Genre⎪Film complet⎪Code »."""
    try:
        vids = youtube_videos(YOUTUBE[pk])
    except Exception as e:  # noqa: BLE001
        print(f"  {PLATFORMS[pk]} : lecture impossible ({e})", file=sys.stderr)
        return []
    out = []
    for vid, raw_title, dur in vids:
        parts = [x.strip() for x in re.split(r"⎪|\s\|\s|\|", raw_title or "") if x.strip()]
        if not parts or not dur or dur.count(":") != 2:
            continue
        h_, m_, _s = (int(x) for x in dur.split(":"))
        runtime = h_ * 60 + m_
        if runtime < 60:
            continue
        title = parts[0]
        ym = re.search(r"\((\d{4})\)\s*$", title)
        year = int(ym.group(1)) if ym else None
        title = re.sub(r"\s*\(\d{4}\)\s*$", "", title).strip()
        genres = []
        for x in parts[1:]:
            for g in re.split(r"\s*&\s*|,\s*", x):
                if g.lower() in YT_GENRES and g.capitalize() not in genres:
                    genres.append(g.capitalize())
        if vid not in cache:
            try:
                info = tmdb_movie(title, year, runtime)
            except Exception as e:  # noqa: BLE001
                print("  TMDb :", title, e, file=sys.stderr)
                info = None
            if info is not None:
                cache[vid] = info
        info = cache.get(vid) or {}
        out.append({"title": title, "original": info.get("original"), "year": year or info.get("year"),
                    "runtime": runtime, "poster": None, "imdb": info.get("imdb"), "platform": pk,
                    "url": f"https://www.youtube.com/watch?v={vid}", "director": info.get("director"),
                    "genres": genres, "age": None})
    print(f"  {PLATFORMS[pk]}: {len(out)} films", flush=True)
    return out

# ---------------------------------------------------------------- SensCritique

SC_FIELDS = "id title originalTitle url rating yearOfProduction dateRelease universe stats{ ratingCount } genresInfos{ label }"
SC_Q = """query S($query:String,$limit:Int){ searchProductExplorer(query:$query, limit:$limit, offset:0){
  items{ %s } } }"""
# Réalisateurs des fiches SensCritique, pour départager les homonymes (« La Guerre des otages » de 1979).
# Si SensCritique refuse ce champ, on s'en passe (SC_DIRS[0] passe à False) et tout fonctionne comme avant.
SC_DIRS = [True]
SC_DIR_FIELD = " directors{ name }"


def sc_post(build):
    """Requête SensCritique, avec les réalisateurs si possible, sinon sans."""
    payload = build(SC_DIR_FIELD if SC_DIRS[0] else "")
    j = post_json("https://apollo.senscritique.com/", payload, SC_H, throttle=True)
    if SC_DIRS[0] and (j or {}).get("errors") and "director" in json.dumps(j["errors"]).lower():
        print("  SensCritique ne fournit pas les réalisateurs : vérification par réalisateur désactivée", file=sys.stderr)
        SC_DIRS[0] = False
        j = post_json("https://apollo.senscritique.com/", build(""), SC_H, throttle=True)
    return j or {}


def dir_names(v):
    """Liste de noms de réalisateurs, depuis « A, B », « A et B » ou une liste de {name}.
    Un pseudonyme entre parenthèses compte comme un nom de plus : « Quentin Dupieux (Mr. Oizo) »."""
    if not v:
        return []
    if isinstance(v, str):
        v = re.split(r",|;|/|&|\bet\b|\band\b", v)
    out = []
    for d in v:
        d = d.get("name") if isinstance(d, dict) else d
        if not d:
            continue
        out += [x.strip() for x in re.split(r"[()]", d) if x.strip()]
    return out


def _same_person(a, b):
    """« Danny De Vito » / « Danny DeVito », « Jouzeau Raphaël » / « Raphaël Jouzeau »."""
    ta, tb = a.split(), b.split()
    if a.replace(" ", "") == b.replace(" ", ""):
        return True
    # nom de famille (dernier mot) de l'un présent dans l'autre, en mots ou collé
    return any(len(t[-1]) >= 3 and (t[-1] in o or t[-1] in "".join(o))
               for t, o in ((ta, tb), (tb, ta)))


def same_director(a, b):
    """True / False si on peut comparer les réalisateurs, None sinon."""
    na = [norm(n) for n in dir_names(a) if norm(n)]
    nb = [norm(n) for n in dir_names(b) if norm(n)]
    if not na or not nb:
        return None
    return any(_same_person(x, y) for x in na for y in nb)
SC_H = {"Origin": "https://www.senscritique.com", "Referer": "https://www.senscritique.com/"}


def sc_search(title, limit=12):
    j = sc_post(lambda extra: {"query": SC_Q % (SC_FIELDS + extra), "variables": {"query": title, "limit": limit}})
    return [i for i in ((j.get("data") or {}).get("searchProductExplorer") or {}).get("items", []) if i.get("universe") == 1]


def title_sim(a, b):
    """Similarité de deux titres normalisés, 0 si ce n'est manifestement pas le même film.
    Accepté : titres quasi identiques (≥ 0,9) ou l'un contenu mot pour mot dans l'autre
    (« scarface le balafre » / « scarface »). Refusé : « le cercle des tricheuses » / « le cercle des neiges »."""
    if not a or not b:
        return 0
    r = SequenceMatcher(None, a, b).ratio()
    if r >= 0.9:
        return r
    short, long_ = sorted((a, b), key=len)
    if len(short) >= 4 and f" {short} " in f" {long_} ":
        return max(r, 0.8)
    return 0


def _score(c, variants, year):
    names = [n for n in (norm(c.get("title")), norm(c.get("originalTitle"))) if n]
    if not names:
        return 0
    sim = max(title_sim(v, n) for v in variants for n in names)
    if not sim:
        return 0
    years = {c.get("yearOfProduction")}
    if c.get("dateRelease"):
        years.add(int(c["dateRelease"][:4]))
    years.discard(None)
    if year and years:
        dy = min(abs(y - year) for y in years)
        if dy == 0:
            ys = 1.0
        elif dy == 1:
            ys = 0.92
        elif dy <= 3 and sim >= 0.9:
            ys = 0.8
        else:
            return 0
    else:
        ys = 0.7
    return sim * ys


def sc_match(title, year, original=None, director=None):
    base = re.sub(r"\s*\(.*?\)\s*", " ", title).strip()
    variants = {norm(t) for t in (title, base, original) if t}
    variants |= {re.sub(r"\b\d+\b", lambda m: NUM_FR.get(m.group(0), m.group(0)), v) for v in variants}
    queries = [title] + [q for q in (base, original) if q and norm(q) != norm(title)]
    # titre très courant (« New York, New York ») : le bon film est plus loin dans les résultats
    # (27e), et SensCritique ignore réalisateur ou année ajoutés à la recherche → on élargit
    queries.append((title, 50))
    best, best_score = None, 0.0
    for q in queries:
        q, limit = q if isinstance(q, tuple) else (q, 12)
        for c in sc_search(q, limit):
            s = _score(c, variants, year)
            same = same_director(director, c.get("directors"))
            if same is False:
                continue  # homonyme : autre réalisateur
            if same:
                s *= 1.1
            if s > best_score:
                best, best_score = c, s
        if best_score >= 0.85:
            break
    if best and best_score >= 0.6:
        return {"id": best["id"], "rating": best.get("rating"), "url": "https://www.senscritique.com" + best["url"],
                "scTitle": best["title"], "votes": (best.get("stats") or {}).get("ratingCount"),
                "genres": [g["label"] for g in best.get("genresInfos") or [] if g.get("label")],
                "dirs": dir_names(best.get("directors"))}
    return {"id": None, "rating": None, "url": None, "checked": paris_now()[:10]}


def retry_misses(cache, keys, days=7, limit=120):
    """Films restés sans fiche : recherchés de nouveau au bout de `days` jours (les plus anciens
    d'abord, `limit` par passage), car un échec peut venir d'une panne ou d'une règle depuis corrigée."""
    today = datetime.fromisoformat(paris_now()[:10]).date()
    old = []
    for k in set(keys):
        v = cache.get(k)
        if v is not None and not v.get("id"):
            t = v.get("checked") or ""
            if not t or (today - datetime.fromisoformat(t).date()).days >= days:
                old.append((t, k))
    for _, k in sorted(old)[:limit]:
        del cache[k]
    return min(len(old), limit)


def sc_refresh(cache, batch=30):
    """Met à jour note et votants des films déjà trouvés, par lots (peu de requêtes)."""
    ids = sorted({v["id"] for v in cache.values() if v.get("id")})
    fresh = {}
    for i in range(0, len(ids), batch):
        chunk = ids[i:i + batch]
        def build(extra, chunk=chunk):
            return {"query": "{ " + " ".join(f"p{x}:product(id:{x}){{ id rating stats{{ ratingCount }} genresInfos{{ label }}{extra} }}"
                                             for x in chunk) + " }"}
        try:
            j = sc_post(build)
        except Exception as e:  # noqa: BLE001
            print("  rafraîchissement SensCritique impossible :", e, file=sys.stderr)
            return 0
        if j.get("errors") and not any((j.get("data") or {}).values()):
            print("  rafraîchissement SensCritique non pris en charge :", j["errors"][0].get("message"), file=sys.stderr)
            print("  (relancez avec --rafraichir pour tout rechercher à nouveau)", file=sys.stderr)
            return 0
        for v in (j.get("data") or {}).values():
            if v:
                fresh[v["id"]] = v
    for v in cache.values():
        p = fresh.get(v.get("id"))
        if p:
            v["rating"] = p.get("rating")
            v["votes"] = (p.get("stats") or {}).get("ratingCount")
            v["genres"] = [g["label"] for g in p.get("genresInfos") or [] if g.get("label")]
            if p.get("directors"):
                v["dirs"] = dir_names(p["directors"])
    return len(fresh)

GENRE_MAP = {"Comédie Romantique": "Romance", "Thriller": "Mystère & Thriller", "Crime & Thriller": "Policier",
             "Musique & Comédie Musicale": "Musical", "Pour enfants": "Jeunesse",
             "Comédie romantique": "Romance", "Comédie dramatique": "Drame", "Comédie musicale": "Musical",
             "Policier": "Policier", "Thriller": "Mystère & Thriller", "Science-fiction": "Science-Fiction",
             "Guerre": "Film de guerre", "Historique": "Histoire", "Aventure": "Action & Aventure", "Action": "Action & Aventure",
             "Science Fiction": "Science-Fiction", "Epouvante-horreur": "Horreur", "Épouvante-horreur": "Horreur",
             "Famille": "Jeunesse", "Espionnage": "Mystère & Thriller", "Judiciaire": "Drame",
             "Arts Martiaux": "Action & Aventure", "Biopic": "Histoire", "Musique": "Musical"}
GENRE_DROP = {"Réalisé en Europe", "Reality TV", "Sport & Fitness", "Cinéma", "Portrait", "Tv", "TV", "Divers"}


def clean_genres(gs):
    out = []
    for g in gs or []:
        g = GENRE_MAP.get(g, g)
        if g not in GENRE_DROP and g not in out:
            out.append(g)
    return out

# ---------------------------------------------------------------- Benshi (âge conseillé pour les enfants)
# On interroge le guide guide.benshi.fr (bien plus complet que la plateforme benshi.fr).
# Python/requests échoue à la négociation TLS avec Benshi : on passe par curl.

BENSHI_INTERVAL = 1.0
_bl = [0.0]
STOP = {"le", "la", "les", "un", "une", "des", "de", "du", "et", "a", "au", "aux", "l", "d", "en", "the", "of", "pour"}


def benshi_search(q):
    wait = _bl[0] + BENSHI_INTERVAL - time.time()
    if wait > 0:
        time.sleep(wait)
    _bl[0] = time.time()
    body = json.dumps({"text": q, "lang": "fr"})
    r = subprocess.run(["curl", "-s", "-A", UA, "--max-time", "30", "-H", "Content-Type: application/json",
                        "-H", "X-Requested-With: XMLHttpRequest", "--data-binary", "@-",
                        "https://guide.benshi.fr/api/search"], input=body.encode(), capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"curl {r.returncode}")
    out = []
    for card in json.loads(r.stdout.decode("utf-8", "replace")).get("movies", []):
        href = re.search(r'href="\s*(/films/[^\s"]+)', card)
        title = re.search(r'film-card__title[^>]*>\s*(.*?)\s*</h3>', card, re.S)
        age = re.search(r"partir de (\d+) ans?", card)
        if href and title:
            out.append((htmlmod.unescape(re.sub(r"<[^>]+>", "", title.group(1))).strip(),
                        "https://guide.benshi.fr" + href.group(1), int(age.group(1)) if age else None))
    return out


NUM_FR = {"2": "deux", "3": "trois", "4": "quatre", "5": "cinq", "7": "sept", "10": "dix", "12": "douze", "101": "cent un"}


def benshi_match(title, year=None, original=None):
    base = re.sub(r"\s*\(.*?\)\s*", " ", title).strip()
    variants = {norm(t) for t in (title, base, original) if t}
    variants |= {re.sub(r"\b\d+\b", lambda m: NUM_FR.get(m.group(0), m.group(0)), v) for v in variants}
    words = sorted((w for w in norm(base).split() if w not in STOP), key=len, reverse=True)
    queries = [base] + ([" ".join(words[:2])] if len(words) > 2 else [])
    for q in queries:
        for t, u, age in benshi_search(q):
            if age is not None and max(SequenceMatcher(None, v, norm(t)).ratio() for v in variants) >= 0.92:
                by = benshi_year(u)
                if year and by and abs(by - year) > 2:
                    continue  # même titre, autre film (ex. « Bambi » 2013 ≠ Bambi 1942)
                return {"age": age, "url": u, "title": t, "year": by}
    return {"age": None, "url": None}


def benshi_year(url):
    wait = _bl[0] + BENSHI_INTERVAL - time.time()
    if wait > 0:
        time.sleep(wait)
    _bl[0] = time.time()
    r = subprocess.run(["curl", "-s", "-A", UA, "--max-time", "30", url], capture_output=True)
    t = r.stdout.decode("utf-8", "replace")
    m = re.search(r"\|\s*(?:<[^>]+>\s*)*(?:\d+h\d*|\d+\s*min)\s*(?:<[^>]+>\s*)*\|\s*(?:<[^>]+>\s*)*((?:19|20)\d\d)\b", t)
    if not m:
        txt = re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", t)))
        m = re.search(r"\|\s*(?:\d+h\d*|\d+\s*min)\s*\|\s*((?:19|20)\d\d)\b", txt)
    return int(m.group(1)) if m else None


def benshi_candidate(f):
    """Benshi ne référence que des films pour enfants : inutile de chercher les -12/-16/-18."""
    return f.get("age") not in ("-12", "-16", "-18") and "Horreur" not in (f.get("genres") or [])

# ---------------------------------------------------------------- rubrique « Enfants »
# - films-pour-enfants.com : courts métrages gratuits et sans publicité (source de films)
# - filmspourenfants.net : guide qui donne un âge conseillé (« à partir de 7 ans ») à environ 3 000 titres
# Tout est gardé dans enfants_cache.json, qui sert de secours si un site ne répond pas.

FPE_API = "https://www.filmspourenfants.net/wp-json/wp/v2/"
FPC = "https://films-pour-enfants.com"


def _fpe_pages(path, fields):
    out, page, total = [], 1, 1
    while page <= total:
        r = S.get(FPE_API + path, params={"per_page": 100, "page": page, "_fields": fields}, timeout=60)
        r.raise_for_status()
        total = int(r.headers.get("X-WP-TotalPages") or 1)
        out += r.json()
        page += 1
    return out


def fpe_index(cache, days=7):
    """Guide filmspourenfants.net : [titre, année, créateurs, âge conseillé, adresse], relu une fois par semaine."""
    old = cache.get("guide") or {}
    today = datetime.fromisoformat(paris_now()[:10]).date()
    if old.get("films") and (today - datetime.fromisoformat(old["date"]).date()).days < days:
        return old["films"]
    try:
        terms = {t: {x["id"]: htmlmod.unescape(x["name"]) for x in _fpe_pages(t, "id,name")}
                 for t in ("annee", "createurs", "format", "gp_hubs")}
        films = []
        for p in _fpe_pages("pages", "link,title,annee,createurs,format,gp_hubs"):
            v = {t: [terms[t][i] for i in p.get(t) or [] if i in terms[t]] for t in terms}
            age = re.search(r"\d+", " ".join(v["gp_hubs"]))  # « À partir de 7 ans »
            if not age or "Série" in v["format"]:
                continue
            year = next((int(y) for y in v["annee"] if re.fullmatch(r"\d{4}", y)), None)
            films.append([htmlmod.unescape(p["title"]["rendered"]).strip(), year, ", ".join(v["createurs"]),
                          int(age.group()), p["link"]])
        if not films:
            raise RuntimeError("guide vide")
        cache["guide"] = {"date": paris_now()[:10], "films": films}
    except Exception as e:  # noqa: BLE001
        print(f"  filmspourenfants.net : lecture impossible ({e}), ancienne copie utilisée", file=sys.stderr)
    films = (cache.get("guide") or {}).get("films") or []
    print(f"  filmspourenfants.net : {len(films)} films avec un âge conseillé", flush=True)
    return films


AC_KIDS = "https://www.allocine.fr/film/enfants/"
AC_KIDS_AGES = ("age-5260", "age-5261", "age-1000000017", "age-5262")  # dès 3, 6, 8 et 10 ans


def _ac_text(s):
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def parse_ac_kids(t):
    """Une page de la liste AlloCiné Kids : [titre, année de sortie, réalisateurs, âge « Dès X ans », adresse]."""
    films = []
    for card in re.split(r'class="card entity-card entity-card-list', t)[1:]:
        m = re.search(r'class="meta-title-link" href="(/film/fichefilm_gen_cfilm=\d+\.html)"[^>]*>(.*?)</a>', card, re.S)
        age = re.search(r'kids-label-text">\s*D[èe]s (\d+) ans', card)
        if not m or not age:
            continue
        date = re.search(r'class="date">[^<]*?((?:19|20)\d\d)\s*<', card)
        direction = (re.search(r'meta-body-direction[^"]*">(.*?)</div>', card, re.S) or [None, ""])[1]
        dirs = [_ac_text(d) for d in re.findall(r'dark-grey-link"[^>]*>(.*?)</(?:span|a)>', direction, re.S)]
        films.append([_ac_text(m.group(2)), int(date.group(1)) if date else None, ", ".join(dirs),
                      int(age.group(1)), "https://www.allocine.fr" + m.group(1)])
    return films


def _ac_kids_list(slug):
    """Toutes les pages d'une tranche d'âge. Le lien vers la dernière page est masqué (« ACr…base64… »)."""
    films, page, total = {}, 1, 1
    while page <= total:
        for i in range(3):
            r = subprocess.run(["curl", "-s", "-L", "-A", UA, "--max-time", "40", "-w", "\n%{http_code}",
                                f"{AC_KIDS}{slug}/" + (f"?page={page}" if page > 1 else "")], capture_output=True)
            t, _, code = r.stdout.decode("utf-8", "replace").rpartition("\n")
            if code == "200":
                break
            time.sleep(60 if code == "429" else 5 * (i + 1))
        else:
            raise RuntimeError(f"{slug}, page {page} : HTTP {code}")
        if page == 1:
            links = t
            for m in re.findall(r"\bACr([A-Za-z0-9+/=]+)", t):
                m = m.replace("ACr", "")
                try:
                    links += " " + base64.b64decode(m + "=" * (-len(m) % 4)).decode("utf-8")
                except ValueError:
                    pass
            total = max([int(n) for n in re.findall(slug + r"/\?page=(\d+)", links)] or [1])
        for x in parse_ac_kids(t):
            films[x[4]] = x
        page += 1
        time.sleep(1)
    return films


def ac_kids_index(cache, days=7):
    """Listes publiques « films pour enfants » d'AlloCiné (étiquette Kids), relues une fois par semaine.

    Leur pagination est instable (des films se répètent, d'autres sautent) : on complète la copie
    précédente au lieu de la remplacer."""
    old = cache.get("allocine") or {}
    today = datetime.fromisoformat(paris_now()[:10]).date()
    if old.get("films") and (today - datetime.fromisoformat(old["date"]).date()).days < days:
        return old["films"]
    try:
        films = {x[4]: x for x in old.get("films") or []}
        with ThreadPoolExecutor(len(AC_KIDS_AGES)) as ex:
            for found in ex.map(_ac_kids_list, AC_KIDS_AGES):
                if not found:
                    raise RuntimeError("liste vide")
                films.update(found)
        cache["allocine"] = {"date": paris_now()[:10], "films": list(films.values())}
    except Exception as e:  # noqa: BLE001
        print(f"  AlloCiné Kids : lecture impossible ({e}), ancienne copie utilisée", file=sys.stderr)
    films = (cache.get("allocine") or {}).get("films") or []
    print(f"  AlloCiné Kids : {len(films)} films avec un âge conseillé", flush=True)
    return films


def fpe_by_title(films):
    idx = {}
    for x in films:
        for t in {norm(x[0]), norm(re.sub(r"\(.*?\)", " ", x[0]))}:
            if t:
                idx.setdefault(t, []).append(x)
    return idx


def fpe_match(idx, title, year=None, original=None, director=None):
    """Même titre, et année à un an près sans réalisateur contradictoire ; sans année, il faut le même réalisateur."""
    base = re.sub(r"\s*\(.*?\)\s*", " ", title).strip()
    for t in dict.fromkeys(norm(x) for x in (title, base, original) if x):
        for x in idx.get(t, []):
            same = same_director(director, x[2])
            if same is False:
                continue
            if year and x[1]:
                ok = abs(year - x[1]) <= (5 if same else 1)  # une ressortie peut porter une date récente
            else:
                ok = bool(same)
            if ok:
                return {"age": x[3], "url": x[4]}
    # titre écrit autrement (« Les 12 travaux » / « Les Douze Travaux », « Flow » / « Flow : le chat… ») :
    # même réalisateur, et mêmes mots à un an près, ou titre contenu dans l'autre la même année
    wt = _title_words(base)
    if year and wt:
        for x in {x[4]: x for v in idx.values() for x in v}.values():
            if not x[1] or abs(x[1] - year) > 1:
                continue
            wx = _title_words(x[0])
            if (wx == wt or (x[1] == year and wx and (wx <= wt or wt <= wx))) and same_director(director, x[2]):
                return {"age": x[3], "url": x[4]}
    return None


def _title_words(t):
    return {NUM_FR.get(w, w) for w in norm(re.sub(r"\(.*?\)", " ", t)).split() if w not in STOP}


def fetch_courts(cache):
    """Courts métrages de films-pour-enfants.com. La liste donne titre, durée et âge ; année et
    réalisateur viennent de la fiche de chaque film, lue une seule fois."""
    known = cache.setdefault("courts", {})
    try:
        h = S.get(f"{FPC}/tous-les-films-pour-enfants", timeout=60).text
        flux = "".join(json.loads(f'"{x}"') for x in re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', h, re.S))
        items = {}
        for m in re.finditer(r'\{"id":\d+,"slug":"', flux):
            o = json.JSONDecoder().raw_decode(flux, m.start())[0]
            if o.get("title") and "age_min" in o:
                items[o["slug"]] = o
        if not items:
            raise RuntimeError("liste vide")
    except Exception as e:  # noqa: BLE001
        print(f"  {PLATFORMS['fpc']} : lecture impossible ({e})", file=sys.stderr)
        return []
    out, failed = [], 0
    for slug, o in items.items():
        url = f"{FPC}/fiches-pedagogiques/{slug}"
        if slug not in known:
            try:
                r = S.get(url, timeout=30)
                r.raise_for_status()
                info = {}
                for block in re.findall(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', r.text, re.S):
                    for g in json.loads(block).get("@graph", []):
                        if g.get("@type") == "Movie":
                            y = re.match(r"\d{4}", str(g.get("dateCreated") or ""))
                            info = {"year": int(y.group()) if y else None, "director": ", ".join(dir_names_ld(g.get("director")))}
                known[slug] = info
                time.sleep(0.2)
            except Exception:  # noqa: BLE001
                failed += 1  # relu au prochain passage
        info = known.get(slug) or {}
        out.append({"title": o["title"].strip(), "original": None, "year": info.get("year"),
                    "runtime": max(1, round((o.get("duration") or 0) / 60)) if o.get("duration") else None,
                    "poster": None, "imdb": None, "platform": "fpc", "url": url, "director": info.get("director") or None,
                    "genres": ["Court métrage"], "age": None, "siteAge": o.get("age_min")})
    print(f"  {PLATFORMS['fpc']} : {len(out)} courts métrages"
          + (f", {failed} fiches illisibles" if failed else ""), flush=True)
    return out


def dir_names_ld(d):
    return [x["name"] for x in (d if isinstance(d, list) else [d]) if isinstance(x, dict) and x.get("name")]

# ---------------------------------------------------------------- assemblage


def main():
    print("Catalogues…", flush=True)
    raw = []
    for pk in ("art", "tf1", "sxp"):
        raw += fetch_justwatch(pk)
    apath = HERE / "arte_cache.json"
    acache = json.loads(apath.read_text(encoding="utf-8")) if apath.exists() else {}
    known = {m.group(1) for f in raw if f["platform"] == "art" and (m := arte.ID.search(f["url"]))}
    raw += arte.fetch(acache, known, paris_now()[:10],
                      lambda: apath.write_text(json.dumps(acache, ensure_ascii=False), encoding="utf-8"))
    raw += fetch_francetv()
    for pk in ("ffr", "ctx"):  # sans publicité uniquement
        try:
            raw += fetch_justwatch(pk, types=("FREE",))
        except Exception as e:  # noqa: BLE001
            print(f"  {PLATFORMS[pk]} : {e}", file=sys.stderr)
    ypath = HERE / "youtube_cache.json"
    ycache = json.loads(ypath.read_text(encoding="utf-8")) if ypath.exists() else {}
    for pk in YOUTUBE:
        raw += fetch_youtube(pk, ycache)
    ypath.write_text(json.dumps(ycache, ensure_ascii=False), encoding="utf-8")

    kpath = HERE / "enfants_cache.json"
    kcache = json.loads(kpath.read_text(encoding="utf-8")) if kpath.exists() else {}
    guide = fpe_by_title(fpe_index(kcache))
    ackids = fpe_by_title(ac_kids_index(kcache))
    raw += fetch_courts(kcache)
    kpath.write_text(json.dumps(kcache, ensure_ascii=False), encoding="utf-8")

    # fusion : un film peut être sur plusieurs plateformes
    merged = {}
    for f in raw:
        key = (norm(f["title"]), f["year"])
        m = merged.get(key)
        if not m:
            # même titre sans année connue d'un côté, ou à un an près avec le même réalisateur
            # (« Rester vertical » : 2016 chez ARTE et TF1, 2015 chez france.tv)
            alt = next((k for k in merged if k[0] == key[0] and (
                k[1] is None or f["year"] is None
                or (abs(k[1] - f["year"]) <= 1 and same_director(merged[k].get("director"), f.get("director"))))), None)
            m = merged.get(alt) if alt else None
        if not m:
            m = {k: f.get(k) for k in ("title", "original", "year", "runtime", "poster", "imdb")}
            m["offers"] = []
            merged[key] = m
        m["year"] = m["year"] or f["year"]
        m["poster"] = m["poster"] or f["poster"]
        m["imdb"] = m["imdb"] or f["imdb"]
        m["original"] = m.get("original") or f.get("original")
        for k in ("director", "age", "runtime", "siteAge"):
            m[k] = m.get(k) or f.get(k)
        m["genres"] = m.get("genres") or f.get("genres") or []
        if f["platform"] not in [o["p"] for o in m["offers"]]:
            m["offers"].append({"p": f["platform"], "url": f["url"], "until": f.get("until")})
    films = list(merged.values())
    print(f"{len(films)} films uniques", flush=True)

    # titres originaux manquants (france.tv ne donne que le titre français)
    ot_path = HERE / "titres_originaux.json"
    otc = json.loads(ot_path.read_text(encoding="utf-8")) if ot_path.exists() else {}
    new_orig, use_jw = set(), True
    missing = [f for f in films if not f.get("original") and any(o["p"] not in KIDS_ONLY for o in f["offers"])]
    print(f"Titres originaux… {sum(1 for f in missing if norm(f['title']) + '|' + str(f['year']) not in otc)} à chercher", flush=True)
    for f in missing:
        k = f"{norm(f['title'])}|{f['year']}"
        if k not in otc:
            try:
                o = ""
                if use_jw:
                    try:
                        o = jw_original(f["title"], f["year"])
                    except RateLimited as e:
                        # JustWatch refuse souvent la recherche depuis les serveurs de GitHub : TMDb prend le relais
                        print(f"  {e} : on continue avec TMDb seul", flush=True)
                        use_jw = False
                if not o:
                    t = tmdb_original(f["title"], f["year"])
                    if t is None and not use_jw:
                        continue  # ni JustWatch ni clé TMDb : cherché à un prochain passage
                    o = t or ""
                otc[k] = o
            except RateLimited as e:
                print(f"  {e} : recherche des titres originaux interrompue", flush=True)
                break
            except Exception as e:  # noqa: BLE001
                print("  Titre original, erreur:", f["title"], e, file=sys.stderr)
                continue
            if otc[k] and norm(otc[k]) != norm(f["title"]):
                new_orig.add(k)
    for f in missing:
        f["original"] = otc.get(f"{norm(f['title'])}|{f['year']}") or None
    ot_path.write_text(json.dumps(otc, ensure_ascii=False, indent=0), encoding="utf-8")

    cache_path = HERE / "sc_cache.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() and "--rafraichir" not in sys.argv else {}
    if cache:
        print("Mise à jour des notes déjà connues…", flush=True)
        n = sc_refresh(cache)
        print(f"  {n} fiches SensCritique rafraîchies", flush=True)

    def lookup(f):
        k = f"{norm(f['title'])}|{f['year']}"
        if k not in cache:
            try:
                cache[k] = sc_match(f["title"], f["year"], f.get("original"), f.get("director"))
            except Exception as e:  # noqa: BLE001
                print("  SC erreur:", f["title"], e, file=sys.stderr)
                return f, {"id": None, "rating": None, "url": None}
        return f, cache[k]

    # rapprochement contredit par le réalisateur (homonyme) : on cherche de nouveau
    wrong = [f for f in films if same_director(f.get("director"), cache.get(f"{norm(f['title'])}|{f['year']}", {}).get("dirs")) is False]
    for f in wrong:
        print(f"  Mauvais rapprochement corrigé : {f['title']} ({f['year']}, {f.get('director')})", flush=True)
        del cache[f"{norm(f['title'])}|{f['year']}"]
    # un film resté sans note dont on vient d'apprendre le titre original est recherché de nouveau
    for k in new_orig:
        if k in cache and not cache[k].get("id"):
            del cache[k]
    n = retry_misses(cache, [f"{norm(f['title'])}|{f['year']}" for f in films])
    if n:
        print(f"  {n} films sans fiche SensCritique recherchés de nouveau", flush=True)
    # les courts métrages de films-pour-enfants.com ne sont pas cherchés sur SensCritique (presque jamais notés)
    todo = [f for f in films if f"{norm(f['title'])}|{f['year']}" not in cache
            and any(o["p"] not in KIDS_ONLY for o in f["offers"])]
    print(f"Notes SensCritique… {len(films) - len(todo)} en cache, {len(todo)} à chercher"
          f" (~{round(len(todo) * SC_INTERVAL * 1.3 / 60)} min)", flush=True)
    for i, f in enumerate(todo, 1):
        lookup(f)
        if i % 100 == 0:
            print(f"  {i}/{len(todo)}", flush=True)
            cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    for f in films:
        f["sc"] = cache.get(f"{norm(f['title'])}|{f['year']}", {"id": None, "rating": None, "url": None})
        if not f.get("genres") and f["sc"].get("genres"):
            f["genres"] = f["sc"]["genres"][:3]
        f["genres"] = clean_genres(f.get("genres"))
        f.pop("poster", None)

    if "--sans-benshi" not in sys.argv:
        bpath = HERE / "benshi_cache.json"
        bcache = json.loads(bpath.read_text(encoding="utf-8")) if bpath.exists() else {}
        btodo = [f for f in films if benshi_candidate(f) and f"{norm(f['title'])}|{f['year']}" not in bcache]
        print(f"Âges Benshi… {len(btodo)} films à chercher (~{round(len(btodo) * 1.3 * BENSHI_INTERVAL / 60)} min)", flush=True)
        for i, f in enumerate(btodo, 1):
            try:
                bcache[f"{norm(f['title'])}|{f['year']}"] = benshi_match(f["title"], f["year"], f.get("original"))
            except Exception as e:  # noqa: BLE001
                print("  Benshi erreur:", f["title"], e, file=sys.stderr)
            if i % 100 == 0:
                print(f"  {i}/{len(btodo)}", flush=True)
                bpath.write_text(json.dumps(bcache, ensure_ascii=False), encoding="utf-8")
        bpath.write_text(json.dumps(bcache, ensure_ascii=False), encoding="utf-8")
        for f in films:
            b = bcache.get(f"{norm(f['title'])}|{f['year']}") or {}
            if b.get("age") is not None:
                f["benshi"] = b

    for f in films:
        dirs = f.get("director") or (f.get("sc") or {}).get("dirs")  # réalisateur SensCritique à défaut
        for k, idx in (("fpe", guide), ("ack", ackids)):
            g = fpe_match(idx, f["title"], f["year"], f.get("original"), dirs)
            if g:  # quel que soit l'âge conseillé
                f[k] = g
        f.pop("original", None)
        if f.get("siteAge") is None:
            f.pop("siteAge", None)
    print(f"Rubrique Enfants : {sum(1 for f in films if f.get('benshi') or f.get('fpe') or f.get('ack'))} films notés par un guide", flush=True)

    films.sort(key=lambda f: (f["sc"]["rating"] is None, -(f["sc"]["rating"] or 0), f["title"]))
    data = {"generated": paris_now(), "platforms": PLATFORMS, "others": OTHERS, "kidsOnly": KIDS_ONLY, "films": films}
    (HERE / "films.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

    tpl = (HERE / "template.html").read_text(encoding="utf-8")
    html = tpl.replace("/*__DATA__*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/"))
    (HERE / "index.html").write_text(html, encoding="utf-8")
    rated = sum(1 for f in films if f["sc"]["rating"] is not None)
    print(f"OK : {len(films)} films, {rated} notés -> index.html")


if __name__ == "__main__":
    main()
