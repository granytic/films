# Films notés : VOD gratuite et séances à Paris

Deux pages classées par note SensCritique :

- `index.html` : films gratuits sur ARTE, TF1+, M6+ et france.tv ;
- `cinema.html` : films à l'affiche dans les salles parisiennes (AlloCiné pour le jour même,
  offi.fr pour les jours suivants, jusqu'au mardi).

Sur les deux pages, la case « Enfants » ne garde que les films avec un âge conseillé par Benshi,
filmspourenfants.net ou AlloCiné Kids ; côté VOD, il ajoute les courts métrages de films-pour-enfants.com.

Chaque film affiche réalisateur, année, durée, genre, nombre de votants, classification
et âge conseillé par ces guides quand il existe.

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

Les caches (`sc_cache.json`, `benshi_cache.json`, `allocine_cache.json`, `offi_cache.json`, `arte_cache.json`) évitent de
refaire les recherches déjà faites.
