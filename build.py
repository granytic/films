"""Régénère les pages à partir des données déjà collectées (aucune requête réseau).

- index.html et cinema.html : pages autonomes (données intégrées), à ouvrir en local.
- publication/ : les mêmes pages, qui chargent films.json / cinema.json posés à côté.
  C'est ce dossier qui est publié sur claude.ai.
"""
import json
import shutil
from pathlib import Path

from collect import clean_genres

HERE = Path(__file__).parent
OUT = HERE / "publication"

PAGES = [("template.html", "films.json", "index.html"),
         ("template_cinema.html", "cinema.json", "cinema.html")]


# ancienne page « Enfants », devenue un filtre : les favoris y mènent toujours
REDIRECT = """<!DOCTYPE html>
<html lang="fr"><meta charset="utf-8"><title>Films gratuits pour enfants</title>
<meta http-equiv="refresh" content="0;url=index.html#enfants">
<p><a href="index.html#enfants">Films gratuits pour enfants</a></p></html>
"""


def main():
    OUT.mkdir(exist_ok=True)
    for tpl_name, data_name, page in PAGES:
        tpl = (HERE / tpl_name).read_text(encoding="utf-8")
        src = HERE / data_name
        if not src.exists():
            print(f"{data_name} absent : {page} non générée")
            continue
        data = json.loads(src.read_text(encoding="utf-8"))
        for f in data["films"]:
            f["genres"] = clean_genres(f.get("genres"))
        (HERE / page).write_text(
            tpl.replace("/*__DATA__*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/")), encoding="utf-8")
        (OUT / page).write_text(tpl, encoding="utf-8")
        (OUT / data_name).write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print(f"{page} : {len(data['films'])} films (données du {data['generated']})")
    (OUT / "enfants.html").write_text(REDIRECT, encoding="utf-8")
    shutil.rmtree(HERE / "__pycache__", ignore_errors=True)


if __name__ == "__main__":
    main()
