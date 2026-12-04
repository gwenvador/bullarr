# API Bullarr

Toutes les routes de l'interface web sous `/api/` sont utilisables par une application externe (script, application mobile, domotique) : état des téléchargements, contrôle de l'import, bibliothèque, recherche, Nouveautés, réglages.

- **Liste complète des routes :** `/api/docs` dans un navigateur. La liste se lit dans la table de routage, elle est donc toujours à jour.
- **La même liste en JSON :** `/api/docs?format=json`, avec pour chaque route `path`, `methods`, `group` et `summary`.
- **Ce document :** l'authentification, les conventions et les opérations les plus utiles, avec des exemples.

> Ce sont les routes utilisées par l'interface web : elles peuvent évoluer d'une version à l'autre. Une application externe doit tolérer les champs inconnus et vérifier `success`.

## Authentification

1. Dans Bullarr, ouvrez **Mon profil → Clés API**, cliquez sur **Nouvelle clé**, donnez-lui un nom et choisissez ses droits.
2. Envoyez la clé à chaque requête, au choix :
   - en-tête `X-Api-Key: <clé>` (recommandé) ;
   - en-tête `Authorization: Bearer <clé>` ;
   - paramètre `?apikey=<clé>`, pour les clients qui ne savent pas ajouter d'en-tête. La clé apparaît alors dans les journaux du proxy.

```bash
curl -H "X-Api-Key: $BULLARR_KEY" https://bullarr.example.com/api/activity/status
```

Règles :

- **Portée de la clé :** elle ouvre les routes `/api/` uniquement, jamais les pages HTML.
- **Pas de jeton CSRF :** avec la clé, les requêtes `POST`, `PUT` et `DELETE` n'en ont pas besoin.
- **Clé fausse :** réponse `401` `{"success": false, "error": "Clé API invalide"}`, même si l'authentification est désactivée.
- **Sans clé :** si le mode Login est actif, un client qui envoie `Accept: application/json` reçoit `401`, et les autres sont redirigés vers `/login`.
- **Mode « Sans authentification » :** les routes répondent aussi sans clé. Mettez Bullarr derrière un mode Login si l'API est exposée.
- **Gestion des clés :** une clé ne peut ni lire, ni créer, ni supprimer de clé. Ces actions demandent une session ouverte dans le navigateur.
- **Stockage :** les clés sont chiffrées dans la base. Supprimer une clé la coupe immédiatement.

### Clés d'un compte

Chaque compte a ses propres clés, une par application. Une clé agit avec les droits du compte (rôle lecteur, bibliothèques visibles, genres masqués), réduits aux droits choisis pour elle : accès complet, lecture seule, tags, suivi de lecture, métadonnées, surveillance, demandes.

Quels droits donner :

| Droit (`scopes`) | Ce qu'il permet | Exemple d'usage |
|---|---|---|
| `read` — Lecture | Toutes les requêtes `GET` : bibliothèques, séries, tomes, nouveautés, téléchargements. Jamais les réglages, les comptes ni les clés. | Toute application qui affiche la bibliothèque |
| `tags` — Tags | Modifier les tags des séries | Script ou IA de classement |
| `reading` — Suivi de lecture | Lu / non lu, avancement, listes de lecture | Lecteur externe qui renvoie l'avancement |
| `metadata` — Métadonnées | Corriger les fiches, les relire sur Bédéthèque | Outil de correction |
| `monitor` — Surveillance | Surveiller ou non une série ou une bibliothèque | Outil qui choisit quoi suivre |
| `requests` — Demandes | Ajouter une série, demander un tome, chercher ou annuler une demande (`POST /api/requests`, `/api/requests/lookup`, `/api/requests/albums`, `/api/requests/album`) | Extension Chrome Bédéthèque : `read` + `requests` |
| `full` — Accès complet | Tout ce que permet le compte, réglages compris | Scripts d'administration |

Une route hors des droits de la clé répond `403` `{"success": false, "error": "Cette clé API ne permet pas cette action (droits : …)"}`.

- `GET` et `POST` `/api/auth/profile/api-keys` : lister les clés du compte connecté, en créer une avec `{"name": "...", "scopes": ["read", "tags"]}`.
- `PUT` et `DELETE` `/api/auth/profile/api-keys/<id>` : renommer une clé ou changer ses droits, la supprimer.
- `POST /api/auth/token` avec `{"username": "...", "password": "..."}` : un compte local obtient une clé (créée au besoin) avec son identifiant et son mot de passe. C'est ce qu'utilise l'extension Mihon / Tachiyomi. Réponses : `400` si la connexion par mot de passe n'est pas activée, `401` si les identifiants sont faux, `403` si le compte attend sa validation, `429` après trop d'échecs.

### Connexion SSO d'une application (sans clé API)

Pour une application mobile qui doit passer par le SSO du navigateur (passkeys) :

1. Ouvrez `GET /login/redirect?app=1` dans le navigateur du téléphone. À la fin du SSO, Bullarr redirige vers `bullarr://auth?code=<code>` (adresse fixe, jamais fournie par le client).
2. Échangez le code : `POST /api/auth/app-login` avec `{"code": "<code>"}`. La réponse `{"success": true, "user": {...}}` porte le cookie de session ; `GET /api/auth/csrf` donne ensuite le jeton des requêtes d'écriture.

Le code vaut 60 secondes et ne sert qu'une fois. Code inconnu, expiré ou déjà utilisé : `400`. Après 10 échecs en une minute depuis la même adresse : `429`. Réponse `400` aussi si le SSO n'est pas activé.

## Conventions

- **Corps de requête :** JSON, avec l'en-tête `Content-Type: application/json`.
- **Réponses :** JSON. La plupart contiennent `success` (booléen). Quelques routes de lecture renvoient directement une liste (`/api/libraries`, `/api/library/<id>/series`, `/api/series/<id>/volumes`).
- **Erreurs :** code HTTP `4xx` ou `5xx`, et le corps `{"success": false, "error": "message lisible"}`. Le message est en français et détaillé, il peut être affiché tel quel.
- **Identifiants :** ce sont des entiers. Une **série** appartient à une **bibliothèque** et contient des **tomes** (*volumes*). Un téléchargement suivi a un **identifiant de suivi** (`tracking_id`), qui est le champ `id` des lignes `pending` de `/api/activity/status`.
- **Actions longues :** une recherche automatique, un scan ou un import démarre en arrière-plan et répond tout de suite. L'avancement se lit ensuite sur une route d'état.

## Téléchargements

### État de tous les téléchargements

`GET /api/activity/status`

```json
{
  "success": true,
  "clients": [{"client": "qbittorrent", "label": "qBittorrent", "error": null, "items": [ … ]}],
  "pending": [{"id": 6602, "client": "telegram", "title": "Alix - T12.cbz", "series_id": 42,
               "volume_number": 12, "bytes_downloaded": 1048576, "bytes_total": 52428800,
               "priority": 0, "paused": 0, "status": "pending"}],
  "completed_pending_ids": []
}
```

- **`clients` :** l'état brut de chaque client configuré (qBittorrent, rTorrent, Deluge, aMule).
- **`pending` :** les téléchargements suivis par Bullarr, quelle que soit la source.

### Mettre en premier, mettre en pause, reprendre

`POST /api/activity/download-control`

```json
{"tracking_id": 6602, "action": "top"}
```

- **`action` :** `top` (télécharger en premier), `pause` ou `resume`.
- **Téléchargement non suivi :** à la place de `tracking_id`, envoyez `client` (`qbittorrent`, `amule` ou `telegram`) et `id`, l'identifiant du client (le hash du torrent ou du fichier aMule).
- **Telegram :** `top` interrompt le transfert moins prioritaire, qui reprend plus tard depuis son fichier `.part`.

### Retirer un téléchargement suivi

`POST /api/activity/pending/remove` avec `{"id": 6602}`.

### Corriger la série ou le tome d'un téléchargement

`POST /api/activity/update-tracking` avec `{"tracking_id": 6602, "series_id": 42, "volume_number": 12}`. Pour une intégrale, un hors-série ou un épisode, utilisez à la place les paires `is_integral`/`integral_number`, `is_hs`/`hs_number` ou `is_episode`/`episode_number`.

## Import

| Route | Rôle |
|---|---|
| `GET /api/import/progress` | Léger, à interroger souvent. Renvoie l'import en cours (`currently_processing` : fichier, opération, durée), `importing_filepaths` et `import_paused`. |
| `GET /api/import/pending-count` | Fichiers en attente d'import. |
| `GET /api/import/state` | État complet de la page Import. Plus lourd. |
| `POST /api/import/scan` | Rescanne les répertoires d'import. |
| `POST /api/import/stop` | Arrête l'import après le fichier en cours et met l'import automatique en pause. |
| `POST /api/import/resume` | Reprend l'import automatique. |
| `GET /api/import/history` | Historique des imports. |
| `POST /api/import/history/<operation_id>/undo` | Annule un import. |

## Bibliothèque

| Route | Rôle |
|---|---|
| `GET /api/libraries` | Bibliothèques, avec `series_count` et `volumes_count`. |
| `GET /api/library/<library_id>/series` | Séries d'une bibliothèque (liste), avec `total_size` (octets des fichiers) et `total_votes` (somme des votes Bédéthèque de leurs tomes, pour trier par popularité). |
| `GET /api/library/<library_id>/stats` | Statistiques. |
| `GET /api/catalog/series` | Catalogue léger et paginé des séries qui ont au moins un tome sur le disque, pour les clients externes. Paramètres : `q` (titre ou auteur, sans accents), `sort` (`title`, `added`, `updated`), `page` (à partir de 1), `size` (1 à 100), `library_id` (facultatif). |
| `GET /api/series/<series_id>` | Détail d'une série, avec les données Bédéthèque. |
| `GET /api/series/<series_id>/volumes` | Tomes : fichier, format, numéro, métadonnées. |
| `PUT /api/series/<series_id>/tags` | Remplace les tags d'une série (`{"tags": ["famille", "satire"]}`). |
| `PUT /api/series/<series_id>/reading-lists` | Met à jour les listes d'une série (`{"to_read_later": true, "is_favorite": false}`, clés facultatives). |
| `POST /api/scan/<library_id>?force=1` | Scan de la bibliothèque. Répond `202` avec `job_id`, ou `409` si un scan tourne déjà. |
| `GET /api/scan/jobs/<job_id>` | Avancement du scan. |
| `POST /api/scan/series/<series_id>` | Scan d'une seule série. |
| `POST /api/series/move` | Administrateur : déplace des séries vers une autre bibliothèque (`{"series_ids": [12, 13], "library_id": 3}`) : dossier déplacé sur le disque, chemins des tomes et de l'historique d'import mis à jour, Komga rescanné. Répond `202` avec `job_id`, `409` si un déplacement tourne déjà. |
| `GET /api/series/move/<job_id>` | Avancement : `status` (`running`, `succeeded`, `failed`), `current`/`total`, et par série `results` (`success`, `title`, `error`, `new_path`). |
| `GET /api/volumes/<volume_id>/download` | Télécharge le fichier d'un tome. |
| `GET /api/series/<series_id>/download` | Archive ZIP de toute la série. |
| `GET /api/volumes/<volume_id>/reader` | Lecteur : titre et nombre de pages d'un tome (CBZ, CBR ou PDF). |
| `GET /api/volumes/<volume_id>/reader/page/<n>` | Lecteur : image de la page `n` (à partir de 1). |
| `GET /api/volumes/<volume_id>/reader/thumb/<n>` | Lecteur : miniature de la page `n`. |
| `POST /api/volumes/<volume_id>/read-status` | Marque un tome comme lu ou non lu (`{"read": true}`). |
| `GET /api/export/volumes.csv` | Export CSV de toutes les BD présentes sur le disque, avec les données de l'album et de sa série (`?library_id=` facultatif). |
| `POST /api/volumes/<volume_id>/reader/progress` | Envoie à Komga la page lue (`{"page": 12, "completed": false}`). Répond `synced: false` si Komga est désactivé, si l'envoi est coupé ou si le tome n'y est pas rattaché. |

### Ajouter une série

1. `GET /api/bedetheque/search?q=Blacksad` cherche la série dans Bédéthèque.
2. `POST /api/bedetheque/add-series` avec `{"url": "<url Bédéthèque>", "library_id": 2}` l'ajoute.

> Si « Recherche automatique à l'ajout » est activée dans les réglages, l'ajout lance aussi la recherche et le téléchargement des tomes manquants. Ajoutez `"skip_auto_acquire": true` pour l'éviter.

### Historique de lecture

| Route | Rôle |
|---|---|
| `GET /api/reading-history` | Tomes lus ou commencés par le compte courant, du plus récent au plus ancien (`page`, `pages_count`, `completed`, `read_at`). `library_id` facultatif. |
| `GET /api/reading-history/export.csv` | Export CSV de cet historique. |
| `POST /api/reading-history/import` | Import d'un CSV au même format. |
| `GET /api/reading-history/users` | Administrateur : comptes dont on peut afficher l'historique (`?user=` sur les routes ci-dessus). |

### Historique des actions

| Route | Rôle |
|---|---|
| `GET /api/actions/history` | Toutes les actions faites dans Bullarr, de la plus récente à la plus ancienne : `action_type`, `series_id`, `series_title`, `detail`, `success`, `error`, `created_at`. Paramètres : `limit` (50 par défaut), `type` (par exemple `move_series`, `scan`, `read`, `settings`), `series_id`. |
| `GET /api/actions/history/<action_id>` | Détail fichier par fichier d'un renommage. |

Types : `rename`, `delete`, `delete_volume`, `merge`, `move_volume`, `move_series`, `renumber_volume`, `convert`, `scan`, `read`, `reading_list`, `tags`, `metadata`, `series_edit`, `match`, `monitor`, `library`, `review`, `download`, `download_control`, `download_remove`, `scrape`, `export`, `import`, `add_series`, `request`, `user`, `settings`, `ai`, `auto_acquire`, `upscale*`, `downscale*`. Pour `settings`, seul le nom de la section est noté, jamais les valeurs. Les imports et les téléchargements ont en plus leur propre historique (`GET /api/import/history`, `GET /api/missing-monitor/history`).

### Serveur MCP

| Route | Rôle |
|---|---|
| `GET /api/mcp/info` | Administrateur : état du serveur MCP (`enabled`), adresse avec jeton, origine du jeton (`env` ou `settings`) et liste des outils. |
| `POST /api/mcp/config` | Administrateur : `{"enabled": true}` active ou coupe `/mcp` (un jeton est créé s'il n'y en a pas) ; `{"regenerate": true}` remplace le jeton. |
| `POST /mcp`, `POST /mcp/<jeton>` | Le serveur MCP lui-même (JSON-RPC, transport HTTP), jeton en `Authorization: Bearer` ou dans l'adresse. Voir le README. |

### Upscaling

| Route | Rôle |
|---|---|
| `POST /api/volumes/<volume_id>/upscale` | Met un tome en file d'upscaling sur le serveur (`{"model": "quality"}`, facultatif). Le CBZ est remplacé par la version HD, l'original est gardé de côté. |
| `DELETE /api/volumes/<volume_id>/upscale` | Annule l'upscaling en attente ou en cours. |
| `POST /api/upscale/batch` | Plusieurs tomes d'un coup : `items` = `[{"volume_id": 12, "model": "quality"}]`, ou `volume_ids` avec `model`. `downscale` = `{"target": ..., "keep": ...}` pour réduire des tomes trop lourds. |
| `POST /api/volumes/<volume_id>/downscale` | Réduit un tome trop lourd (`{"target": 2400, "keep": true}`) : pages ramenées à `target` px et réencodées en JPEG ; `keep: false` supprime l'original une fois la version réduite vérifiée. Même file que l'upscaling. |
| `POST /api/volumes/<volume_id>/upscale/restore` | Remet la version SD gardée à la place de la version HD. |
| `GET /api/upscale/jobs` | File d'attente : en attente, en cours, récemment terminés. |
| `GET /api/upscale/volumes` | Tomes en basse définition, versions SD gardées et file (données de la page Upscaling). |
| `GET /api/volumes/<volume_id>/upscale/backup/info` | Original gardé de côté (pour comparer). |
| `GET /api/volumes/<volume_id>/upscale/backup/page/<n>` | Page `n` de l'original. |

### Demandes de BD

Un lecteur demande une série, ou un tome manquant d'une série déjà dans la bibliothèque ; un administrateur valide ou refuse.

| Route | Rôle |
|---|---|
| `GET /api/requests` | Demandes, filtrables par `?status=` (par exemple `pending` ou `rejected`). Un lecteur ne voit que les siennes. |
| `POST /api/requests` | Nouvelle demande de série : `{"url": "<adresse de la série sur bedetheque.com>", "title": "..."}`. Demande d'un tome manquant : `{"series_id": 10, "volume_id": 200}` (un tome sans fichier de la fiche série). Réponse : `status` (`pending`, `searching` = recherche lancée, `already` = tome déjà là), `volume_label`, `duplicate` si déjà demandé. Dans `GET /api/series/<id>`, chaque tome porte `requested` (`pending`, `searching`, `rejected` ou `null`) pour le compte connecté ; dans `GET /api/requests`, une demande de tome a `kind: "volume"`, `volume_id` et `volume_label`, et passe à `added` quand le fichier arrive. |
| `POST /api/requests/lookup` | Pour des résultats Bédéthèque (`{"urls": [...]}`) : déjà dans la bibliothèque, déjà demandé. |
| `POST /api/requests/albums` | Pour une page Bédéthèque (utilisé par l'extension Chrome) : `{"series_url": "<fiche série>", "albums": [{"url": "<fiche album>", "name": "3. Titre"}]}`. Réponse : `series` (`state` = `library` avec `series_id`, `owned`, `total`, ou `absent`, `pending`, `rejected`), `can_add` (ajout direct sans validation), et `albums` : pour chaque album reconnu, `volume_id`, `label`, `owned`, `requested`. |
| `POST /api/requests/album` | Pour un album d'une série déjà présente (extension Chrome / Firefox) : `{"series_url": "...", "url": "<fiche album>", "name": "9. Titre"}`. Si la fiche Bullarr ne connaît pas l'album, la liste des albums est d'abord relue sur Bédéthèque. Même réponse que `POST /api/requests` avec `volume_id`. |
| `POST /api/requests/<request_id>/approve` | Administrateur : valide et ajoute la série (`{"library_id": 2}` facultatif) ; pour une demande de tome, lance la recherche automatique de ce tome. |
| `POST /api/requests/<request_id>/reject` | Administrateur : refuse (`{"reason": "..."}` facultatif). |
| `DELETE /api/requests/<request_id>` | Annule une demande encore en attente. |
| `GET /api/requests/pending-count` | Demandes de BD et de compte à valider (cloche de l'en-tête). |

### Version

`GET /api/updates` : version installée et dernières versions publiées de Bullarr et de l'application Android.

## Recherche de fichiers

### Chercher un tome sur les sources

`POST /api/missing-monitor/search`

```json
{"title": "Blake et Mortimer", "volume_num": 4, "series_id": 715,
 "sources": ["prowlarr", "ebdz", "telegram", "fourtoutici", "annas_archive", "vk"]}
```

- **Sources :** sans `sources`, toutes les sources actives sont interrogées.
- **Intégrale, hors-série ou épisode :** ajoutez `is_integral`, `is_hs` ou `is_episode` à `true`. `volume_num` porte alors le numéro de l'intégrale, du hors-série ou de l'épisode.
- **Réponse :** `{"success": true, "results": [...]}`.

Chaque résultat contient :

| Champ | Contenu |
|---|---|
| `source` | La source du résultat. |
| `filename` ou `title` | Le nom du fichier. |
| `size` | La taille. |
| `volume` | Le numéro de tome lu dans le nom. |
| `unconfirmed_volume` et `unconfirmed_reason` | Si le nom ne confirme pas le tome demandé, et pourquoi. |

Selon la source, le résultat contient aussi :

| Source | Champs |
|---|---|
| Prowlarr | `download_url`, `info_url`, `seeders` |
| EBDZ | `link` (ed2k), `thread_url` |
| Telegram | `channel`, `message_id`, `channel_title` |
| fourtoutici | `file_id`, `download_url` |
| VK | `download_url`, `thread_url` |

### Télécharger un résultat

Envoyez le résultat au client correspondant. Les champs communs sont les suivants :

| Champ | Contenu |
|---|---|
| `title` ou `filename` | Le nom du fichier. |
| `series_id`, `volume_id`, `volume_number` | Rattachent le téléchargement à la série et au tome. |
| `force_replace` | `true` remplace un tome déjà possédé. |
| `source_link` | La page de la release, affichée dans l'Historique. |

| Source | Route | Champs propres |
|---|---|---|
| Prowlarr (torrent) | `POST /api/qbittorrent/add`, `/api/rtorrent/add` ou `/api/deluge/add` | `torrent_url`, `source: "prowlarr"`, `category` (qBittorrent, optionnel) |
| EBDZ (ed2k) | `POST /api/emule/add` | `link`, `source: "ebdz"` |
| Telegram | `POST /api/telegram-channels/download` | `channel`, `message_id`, `channel_title`, `filename` |
| fourtoutici | `POST /api/fourtoutici/download` | `file_id`, `filename` |
| Forum VK | `POST /api/vk/download` | `url` (`download_url` du résultat), `filename` |

Exemple :

```bash
curl -X POST -H "X-Api-Key: $BULLARR_KEY" -H "Content-Type: application/json" \
     -d '{"url": "https://vk.com/doc625817526_640729992?hash=…", "filename": "Mamie Luger - 01.pdf", "series_id": 1364, "volume_number": 1}' \
     https://bullarr.example.com/api/vk/download
```

Le téléchargement apparaît ensuite dans `GET /api/activity/status`.

### Recherche automatique (chercher et télécharger)

`POST /api/bedetheque/auto-acquire/run`

| Corps | Effet |
|---|---|
| `{"series_id": 42}` | Tous les tomes manquants de la série. |
| `{"series_id": 42, "volume_number": 12}` | Un tome précis. |
| `{"series_id": 42, "oneshot": true}` | Un one-shot. |

- **Variantes :** `is_integral`, `is_hs` et `is_episode` fonctionnent comme pour la recherche.
- **Avancement :** `GET /api/bedetheque/auto-acquire/status/<series_id>`.
- **Validations en attente :** les résultats ambigus attendent une validation. `GET /api/auto-acquire/reviews` les liste, et `POST /api/auto-acquire/reviews/<id>/download` avec `{"candidate_index": 0}` télécharge le candidat choisi.

## Nouveautés

| Route | Contenu |
|---|---|
| `GET /api/ebdz/rss/latest?limit=100&refresh=1` | Flux RSS : DupeFR, Prowlarr, forum VK… `refresh=1` force la relecture des flux. |
| `GET /api/telegram-channels/latest?limit=100` | Derniers fichiers des canaux Telegram. |
| `GET /api/ebdz/latest?limit=10` | Dernières sessions de lecture d'EBDZ. |
| `GET /api/ebdz/nouveautes/new-count` | Nombre de nouveautés non vues. |

Chaque entrée indique si la série est en bibliothèque (`already_in_library`), si le tome est possédé (`already_owned`), la série reconnue (`series_id`, `series_title`, `bedetheque_url`) et les liens de téléchargement (`download_links`). Les entrées du forum VK ont `vk: true`.

## Surveillance des tomes manquants

| Route | Rôle |
|---|---|
| `GET /api/missing-monitor/stats` | Séries surveillées, tomes manquants, derniers envois. |
| `GET /api/missing-monitor/series` | Séries surveillées. |
| `POST /api/missing-monitor/series/<series_id>/monitor` | Active ou coupe la surveillance d'une série (`{"enabled": true}`). |
| `GET /api/missing-monitor/history` | Historique des téléchargements de la surveillance. |

## Notifications instantanées (UnifiedPush)

L'application Android enregistre l'adresse que lui donne son distributeur UnifiedPush (l'app
ntfy, en général). Bullarr y envoie ensuite chaque évènement, sous la forme d'un JSON
`{"kind", "title", "body"}`, avec `kind` parmi `import_completed`, `import_available`,
`monitor_found`, `review` et `test`.

- `POST /api/push/register` : `{"endpoint": "https://ntfy.sh/up…?up=1", "device": "Fairphone 5",
  "previous_endpoint": "…"}` (le dernier champ est facultatif ; l'ancienne adresse est alors
  retirée). 20 téléphones au maximum.
- `POST /api/push/unregister` : `{"endpoint": "…"}`.
- `POST /api/push/test` : envoie une notification `test` à tous les téléphones abonnés ;
  `400` si aucun ne l'est.
- `GET /api/push/devices` : la liste des téléphones abonnés, sans leurs adresses.

Une adresse que le distributeur déclare supprimée (réponse `404` ou `410`) est retirée
automatiquement.

## Exemple complet en Python

```python
import requests

BASE = "https://bullarr.example.com"
session = requests.Session()
session.headers["X-Api-Key"] = "VOTRE_CLE"

def api(method, path, **kwargs):
    response = session.request(method, BASE + path, timeout=60, **kwargs)
    data = response.json()
    if response.status_code >= 400 or (isinstance(data, dict) and data.get("success") is False):
        raise RuntimeError(data.get("error") if isinstance(data, dict) else response.text)
    return data

# Téléchargements en cours, avec leur progression
for item in api("GET", "/api/activity/status")["pending"]:
    total = item.get("bytes_total") or 0
    done = item.get("bytes_downloaded") or 0
    print(item["id"], item["client"], item["title"], f"{100 * done // total}%" if total else "")

# Chercher le tome 4 et envoyer le premier résultat VK confirmé
results = api("POST", "/api/missing-monitor/search",
              json={"title": "Blake et Mortimer", "volume_num": 4, "series_id": 715, "sources": ["vk"]})["results"]
best = next((r for r in results if not r.get("unconfirmed_volume")), None)
if best:
    api("POST", "/api/vk/download", json={"url": best["download_url"], "filename": best["filename"],
                                         "series_id": 715, "volume_number": 4})
```
