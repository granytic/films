# Films notés : VOD gratuite et séances à Paris

Deux pages classées par note SensCritique :

- `index.html` : films gratuits sur ARTE, TF1+, M6+ et france.tv ;
- `cinema.html` : films à l'affiche dans les salles parisiennes (aujourd'hui et demain).

Chaque film affiche réalisateur, année, durée, genre, nombre de votants, classification
et âge conseillé par Benshi quand il existe.

## Mise à jour

Automatique chaque jour à 7h (heure de Paris) par GitHub Actions
(`.github/workflows/refresh.yml`), qui publie le site sur GitHub Pages.

À la main :

```
pip install -r requirements.txt
python collect.py          # VOD
python collect_cinema.py   # séances
python build.py            # pages (index.html, cinema.html et dossier publication/)
```

Les caches (`sc_cache.json`, `benshi_cache.json`, `allocine_cache.json`) évitent de
refaire les recherches déjà faites.
