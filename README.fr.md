<div align="center">

<img src="web/public/icon.svg" width="96" alt="Logo Carnet">

# Carnet

**L'expérience Notion, sur votre propre serveur.**
Éditeur par blocs · pages imbriquées · bases de données (tableau, kanban, liste, galerie, calendrier) · barre d'outils façon Google Docs · mode lecture · import Obsidian et Notion · export Markdown · une API JSON.

[English](README.md)

<img src="docs/screenshots/desktop-light.png" alt="Carnet sur ordinateur" width="860">

</div>

## Pourquoi Carnet ?

Notion est agréable, mais vos notes sont chez quelqu'un d'autre. Obsidian garde vos fichiers, mais on lit du Markdown brut et on monte l'appli à coups de plugins. Joplin est privé, mais austère. Carnet prend le meilleur des trois :

- **De Notion, l'expérience** : tout est une page, une page contient des blocs et d'autres pages, sans limite. `/` pour insérer n'importe quel bloc, poignée pour glisser, colonnes par glisser-déposer. Des bases de données dont chaque ligne est une page, avec vues, filtres et tris.
- **De Google Docs, la barre d'outils** : une barre fixe en haut (type de bloc, gras, couleurs, surlignage, alignement, listes, retrait, tableaux, formules…) et un **mode Lecture** propre pour réviser ou imprimer en PDF.
- **D'Obsidian, la liberté** : mentions `@` et liens `[[ ]]` avec rétroliens, import d'un coffre complet en un clic (le front matter devient des propriétés de base de données), export de tout en fichiers Markdown qui s'ouvrent comme un coffre Obsidian.
- **De Joplin, la confidentialité** : auto-hébergé, un fichier SQLite et un dossier de pièces jointes à sauvegarder, mot de passe et jetons d'API, rien n'est envoyé ailleurs.

## Démarrage rapide

```bash
git clone https://github.com/mathyouadr/carnet.git && cd carnet
cp .env.example .env          # choisissez un mot de passe (CARNET_PASSWORD), CARNET_LANG=fr
docker compose up -d
```

Ouvrez **http://votre-serveur:8044**. Sans Docker : `(cd web && npm ci && npm run build)` puis `python3 -m carnet` (Python 3.10+, aucune dépendance côté serveur).

**Appli Windows** : [`desktop/`](desktop/) contient une petite appli native (Tauri, installateur d'environ 3 Mo, sans droits administrateur). Carnet s'ouvre dans sa propre fenêtre, avec son icône dans la barre des tâches. Au premier lancement, saisissez l'adresse de votre serveur.

## Venir d'Obsidian, de Notion ou de Joplin

**Paramètres → Importer** accepte un `.zip` (ou un `.md`) : coffre Obsidian zippé, export Notion « Markdown & CSV », dossier de fichiers Markdown. En ligne de commande : `python3 -m carnet import ~/Obsidian/MonCoffre`.

Pour garder des fichiers `.md` là où ils sont : `CARNET_MD_FOLDERS=Coffre=/chemin/du/coffre` les affiche en **lecture seule** dans la barre latérale (sous-dossiers = sous-pages, liens `[[ ]]`, rétroliens, recherche). Les fichiers restent la référence.

Pour partir : **Paramètres → Tout exporter** donne un zip de fichiers Markdown (sous-pages en dossiers, pièces jointes dans `_files/`).

## Partage

Une page (et tout ce qu'elle contient) se partage avec quiconque a le lien : *⋯ → Partager*, en lien de **lecture** ou de **modification**. Les personnes avec un lien de modification écrivent le texte en direct avec vous, curseurs colorés. Les invités n'ont pas de compte et ne voient rien d'autre : ni recherche, ni réglages, ni export, ni IA.

Le partage est désactivé tant que `CARNET_SHARE_PORT` n'est pas défini. Carnet ouvre alors un second port, qui ne répond qu'aux liens (`/s/<jeton>/…`). N'exposez **que ce port**, derrière un proxy inverse en HTTPS, avec `CARNET_SHARE_ORIGIN` (l'URL publique) et `CARNET_SHARE_TRUSTED_PROXY` (l'IP du proxy). Le port principal de Carnet reste privé.

Limites connues : une page partagée affiche le libellé (pas la page) des mentions de pages non partagées ; le texte tapé juste avant une écriture API externe peut atterrir dans une « copie conservée » ; une session en direct commencée avec du texte ne peut pas enregistrer un document entièrement vidé ; les lectures invité ralentissent quand une base grossit. Détails : [docs/api.md](docs/api.md#shares-and-live-co-editing).

## API

Les pages acceptent et renvoient du **Markdown** : voir [docs/api.md](docs/api.md).

```bash
curl -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"title":"OSPF","props":{"Matière":"SISR","Révisé":false}}' http://localhost:8044/api/databases/<id>/rows
```

## Raccourcis

`/` blocs · `@` mentionner une page · `Ctrl+K` rechercher · `Ctrl+Alt+N` nouvelle page · `Ctrl+Maj+L` Édition / Lecture · `Ctrl+\` barre latérale.

## Licence

[AGPL-3.0-or-later](LICENSE).
