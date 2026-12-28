"""Films gratuits d'arte.tv, lus sur les pages publiques de la rubrique « Films ».

JustWatch ne signale pas tous les films d'ARTE : cette lecture complète sa liste.
robots.txt d'ARTE demande 42 s entre deux pages et interdit /search et l'API interne /api/emac/ :
on ne lit que /fr/videos/…, à ce rythme. Pour rester court :
- la rubrique va du plus récent au plus ancien : on s'arrête à la première page déjà connue,
  avec une relecture complète une fois par semaine ;
- la fiche d'un film (réalisateur, année) n'est lue qu'une fois, et seulement si JustWatch ne l'a pas.
Tout est gardé dans arte_cache.json, qui sert de secours si le site ne répond pas.
"""
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36"
BASE = "https://www.arte.tv"
LIST = BASE + "/fr/videos/cinema/films/"
INTERVAL = 42.0
BUDGET = 25 * 60   # au-delà, les fiches restantes attendent le passage suivant
MIN_DURATION = 40 * 60
ID = re.compile(r"/videos/(\d{6}-\d{3}-[A-Z])/")
_last = [0.0]


def get(url):
    for i in range(3):
        wait = _last[0] + INTERVAL - time.time()
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        r = subprocess.run(["curl", "-s", "-L", "-A", UA, "--max-time", "40", "-w", "\n%{http_code}", url],
                           capture_output=True)
        body, _, code = r.stdout.decode("utf-8", "replace").rpartition("\n")
        if code == "200":
            return body
        if code == "404":
            break
    raise RuntimeError(f"{url} : HTTP {code}")


def programs(page):
    """Les programmes décrits dans les données intégrées à la page."""
    data = "".join(json.loads(f'"{m}"') for m in
                   re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', page))
    dec, out = json.JSONDecoder(), {}
    for m in re.finditer(r'\{"deeplink":"arte://program/', data):
        try:
            o, _ = dec.raw_decode(data, m.start())
        except ValueError:
            continue
        if o.get("programId") and o.get("title"):
            if o["programId"] not in out or o.get("credits"):  # la fiche complète prime sur les carrousels
                out[o["programId"]] = o
    pages = re.search(r'"pages":(\d+),"totalCount":\d+', data)
    return out, int(pages.group(1)) if pages else 1


def read_list(cache, today):
    """Met à jour cache["films"] : identifiant -> titre, adresse, durée, dates de disponibilité."""
    films = cache.setdefault("films", {})
    full = not cache.get("full") or (datetime.fromisoformat(today) - datetime.fromisoformat(cache["full"])).days >= 7
    seen, page, total = set(), 1, 1
    while page <= total:
        found, n = programs(get(LIST + (f"?page={page}" if page > 1 else "")))
        total = n if page == 1 else total
        if not found:
            raise RuntimeError(f"page {page} illisible")
        known = all(i in films for i in found)
        for i, p in found.items():
            av = p.get("availability") or {}
            films[i] = {**films.get(i, {}), "title": p["title"].strip(), "url": BASE + re.sub(r"^https?://[^/]+", "", p["url"]),
                        "duration": p.get("duration") or 0, "start": av.get("start"), "end": av.get("end"),
                        "age": p.get("ageRating") or 0, "cinema": (p.get("genre") or {}).get("label") == "Cinéma"}
        seen |= set(found)
        if known and not full:
            break
        page += 1
    if full:  # retirés de la rubrique
        cache["films"] = {i: f for i, f in films.items() if i in seen}
        cache["full"] = today
    return page if page <= total else total


def details(url, pid):
    p = programs(get(url))[0].get(pid)
    if p is None or "credits" not in p:
        raise RuntimeError(f"{url} : fiche illisible")
    c = {x.get("code"): x.get("values") or [] for x in p.get("credits") or []}
    year = re.search(r"(?:19|20)\d\d", " ".join(c.get("PRODUCTION_YEAR", [])))
    return {"director": ", ".join(c.get("REA", [])[:2]) or None, "year": int(year.group()) if year else None}


def fetch(cache, known, today, save=lambda: None):
    """Films de la rubrique absents de `known` (identifiants ARTE déjà donnés par JustWatch)."""
    t0 = time.time()
    try:
        print(f"  arte.tv : {read_list(cache, today)} page(s) de la rubrique Films lue(s)", flush=True)
        save()
    except Exception as e:  # noqa: BLE001
        print(f"  arte.tv : lecture impossible ({e}), ancienne copie utilisée", file=sys.stderr)
    now, out, waiting = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), [], 0
    for pid, f in (cache.get("films") or {}).items():
        if pid in known or not f["cinema"] or f["duration"] < MIN_DURATION:
            continue
        if not f["start"] or f["start"] > now or not f["end"] or f["end"] <= now:
            continue
        if "year" not in f:
            if time.time() - t0 > BUDGET:
                waiting += 1
                continue
            try:
                f.update(details(f["url"], pid))
                save()
            except Exception as e:  # noqa: BLE001
                print("  arte.tv :", e, file=sys.stderr)
                continue
        out.append({"title": f["title"], "year": f["year"], "runtime": round(f["duration"] / 60), "poster": None,
                    "imdb": None, "platform": "art", "url": f["url"], "director": f["director"], "genres": [],
                    "age": f"-{f['age']}" if f["age"] else None, "until": None})
    print(f"  arte.tv : {len(out)} films absents de JustWatch"
          + (f", {waiting} fiches à lire au prochain passage" if waiting else ""), flush=True)
    return out
