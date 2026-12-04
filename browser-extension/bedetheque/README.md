# Bullarr pour Bédéthèque (Chrome, Edge, Brave, Firefox)

Sur les fiches série et album de bedetheque.com :

- bandeau sous le titre : série déjà dans Bullarr (tomes possédés, lien vers la fiche), sinon « Ajouter à Bullarr » (administrateur) ou « Demander à Bullarr » (lecteur) ;
- une pastille par album : ✓ possédé, « Ajouter à Bullarr » (administrateur, lance la recherche) ou « Demander » (lecteur) pour un tome manquant, « Demandé » / « Recherche en cours » ;
- album pas encore dans la fiche Bullarr (nouveauté) : « Ajouter à Bullarr » relit la série sur Bédéthèque puis lance la recherche ;
- série absente : « Ajouter à Bullarr » sur un album ajoute la série puis lance la recherche de cet album.

## Installation dans Chrome, Edge ou Brave

1. Télécharger le zip (Configuration → À propos → Extension web, depuis Chrome) et le décompresser.
2. `chrome://extensions` → activer « Mode développeur » → « Charger l'extension non empaquetée » → choisir le dossier.
3. Cliquer sur l'icône Bullarr : indiquer l'adresse du serveur, « Enregistrer et tester ».

## Installation dans Firefox

Firefox n'installe pour de bon que les extensions signées par Mozilla. Sans signature :

- **Firefox normal** : `about:debugging#/runtime/this-firefox` → « Charger un module complémentaire temporaire » → choisir le fichier `.xpi`. L'extension reste jusqu'à la fermeture de Firefox.
- **Firefox Developer Edition, Nightly ou ESR** : dans `about:config`, mettre `xpinstall.signatures.required` à `false`, puis ouvrir le `.xpi` (glisser dans la fenêtre) : installation permanente.

Ensuite, réglages : `about:addons` → Bullarr pour Bédéthèque → Options, ou l'icône de la barre d'outils. Accepter l'accès à bedetheque.com et au serveur Bullarr si Firefox le demande.

## Connexion

Sans clé API, l'extension utilise la session Bullarr ouverte dans le navigateur. Une clé API
(Profil → Clés API, droits « Lecture » et « Demandes ») fonctionne sans session.

Paquets : `python3 build.py <dossier>` produit le zip Chrome et le `.xpi` Firefox (même code, manifeste `manifest.firefox.json` pour Firefox).

Côté serveur : `POST /api/requests/albums` (état des albums) et `POST /api/requests` (ajout / demande).
