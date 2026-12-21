<div align="center">

<img src="web/public/icon.svg" width="96" alt="Logo Carnet">

# Carnet

**L'expérience Notion, sur votre propre serveur.**
Éditeur par blocs · pages imbriquées · bases de données (tableau, kanban, liste, galerie, calendrier) · **liens de partage et écriture à plusieurs en direct** · barre d'outils façon Google Docs · mode lecture · import Obsidian et Notion · export Markdown · une API JSON.

[Démarrage](#démarrage-rapide) · [Partage](#partage-et-écriture-à-plusieurs) · [API](#api) · [English](README.md)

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

Ouvrez **http://votre-serveur:8044**. Sans Docker : `(cd web && npm ci && npm run build)` puis `python3 -m carnet` (Python 3.10+, aucune dépendance côté serveur). Par défaut il n'écoute que sur `127.0.0.1:8044` : ajoutez `CARNET_HOST=0.0.0.0` pour l'ouvrir aux autres appareils.

**Appli de bureau (Windows et Linux)** : [`desktop/`](desktop/) contient une petite appli native (Tauri) qui ouvre Carnet dans sa propre fenêtre. Téléchargez-la dans les [releases](https://github.com/mathyouadr/carnet/releases) (`desktop-v*`) : `.exe` pour Windows (environ 3 Mo, sans droits administrateur), `.AppImage` ou `.deb` pour Linux. Elle **se met à jour toute seule** depuis GitHub (paquets signés, choix *Redémarrer / Plus tard*).

#### Fichiers locaux

Un fichier `.carnet` garde un arbre de notes (pages, sous-pages, bases, pièces jointes) dans un seul fichier sur votre ordinateur. Ouvrez-le avec *Ouvrir…* dans la barre latérale, en double-cliquant dessus, ou créez-en un avec *Nouveau fichier…*. L'appli fonctionne **sans serveur** (bouton *Utiliser sans serveur*).

| | Serveur seul | Fichiers locaux seuls | Les deux |
|---|---|---|---|
| Pages du serveur, partage, édition à plusieurs | oui | non | pages du serveur |
| Fichiers `.carnet` (création, modification, pièces jointes) | non | oui | oui |
| Assistant IA, orthographe et grammaire, Markdown | oui | non | pages du serveur seulement |
| Déplacer des pages entre un fichier et le serveur | non | non | oui, dans les deux sens (*Enregistrer en .carnet*, *Envoyer dans Mon Carnet*) |

Limites : le partage d'une page locale demande qu'elle soit d'abord dans *Mon Carnet* sur le serveur (*Envoyer dans Mon Carnet*) ; l'IA, la grammaire et le Markdown demandent un serveur ; un fichier est refusé tant qu'une copie de celui-ci est ouverte.

## Venir d'Obsidian, de Notion ou de Joplin

**Paramètres → Importer** accepte un `.zip` (ou un `.md`) : coffre Obsidian zippé, export Notion « Markdown & CSV », dossier de fichiers Markdown. En ligne de commande : `python3 -m carnet import ~/Obsidian/MonCoffre`.

Pour garder des fichiers `.md` là où ils sont : `CARNET_MD_FOLDERS=Coffre=/chemin/du/coffre` les affiche en **lecture seule** dans la barre latérale (sous-dossiers = sous-pages, liens `[[ ]]`, rétroliens, recherche). Les fichiers restent la référence.

Pour partir : **Paramètres → Tout exporter** donne un zip de fichiers Markdown (sous-pages en dossiers, pièces jointes dans `_files/`).

## Partage et écriture à plusieurs

Bouton **Partager** dans la barre du haut d'une page, puis activez un lien :

| Lien | L'invité peut |
|---|---|
| **Lecture** | lire la page et tout ce qu'elle contient, télécharger ses fichiers, voir les modifications arriver en direct |
| **Modification** | faire comme vous, dans cette page seulement : écrire, créer et supprimer des sous-pages, ajouter des lignes, envoyer des fichiers |

Avec un lien de modification, on écrit **en même temps que vous** : curseurs colorés avec les prénoms, présence sous le titre, chacun annule ses propres modifications. Désactiver un lien déconnecte ses invités aussitôt. *Paramètres → Partages* liste les liens actifs et leur dernière visite.

**Les invités ne voient rien d'autre** : pas de compte, ni recherche, ni réglages, ni export, ni IA, ni historique ; les liens vers des pages non partagées sont grisés. Ce qu'ils écrivent est nettoyé par le serveur, ce qu'ils suppriment va dans votre corbeille.

**Mise en route.** Le partage est désactivé tant que `CARNET_SHARE_PORT` n'est pas défini. Carnet ouvre alors un **second port qui ne répond qu'aux liens** (`/s/<jeton>/…`). N'exposez **que ce port**, derrière un proxy inverse en HTTPS, avec `CARNET_SHARE_ORIGIN` (l'URL publique) et `CARNET_SHARE_TRUSTED_PROXY` (l'IP du proxy, seul pair accepté). Jetons aléatoires de 128 bits stockés hachés, limites de débit, blocage après des liens erronés répétés, envois plafonnés.

<details>
<summary>Limites connues</summary>

- Le texte en direct d'une page partagée montre le **libellé** des mentions de pages non partagées (les pages elles-mêmes restent inaccessibles).
- Le texte tapé juste avant une écriture externe par l'API peut finir dans une *copie conservée* (*Restaurer ma copie* l'ajoute à la page) plutôt que dans la page.
- Une session en direct commencée avec du texte ne peut pas enregistrer une page entièrement vidée.
- Les lectures invité ralentissent quand une base partagée grossit.

Détails : [docs/api.md](docs/api.md#shares-and-live-co-editing).
</details>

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
