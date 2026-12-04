# Bullarr pour Bédéthèque (Chrome / Edge / Brave)

Sur les fiches série et album de bedetheque.com :

- bandeau sous le titre : série déjà dans Bullarr (tomes possédés, lien vers la fiche), sinon « Ajouter à Bullarr » (administrateur) ou « Demander à Bullarr » (lecteur) ;
- une pastille par album : ✓ possédé, « Ajouter à Bullarr » (administrateur, lance la recherche) ou « Demander » (lecteur) pour un tome manquant, « Demandé » / « Recherche en cours » ;
- série absente : « Ajouter à Bullarr » sur un album ajoute la série puis lance la recherche de cet album.

## Installation

1. Télécharger le zip (Configuration → À propos → Chrome) et le décompresser.
2. `chrome://extensions` → activer « Mode développeur » → « Charger l'extension non empaquetée » → choisir le dossier.
3. Cliquer sur l'icône Bullarr : indiquer l'adresse du serveur, « Enregistrer et tester ».

Sans clé API, l'extension utilise la session Bullarr ouverte dans le navigateur. Une clé API
(Profil → Clés API, droits « Lecture » et « Demandes ») fonctionne sans session.

Côté serveur : `POST /api/requests/albums` (état des albums) et `POST /api/requests` (ajout / demande).
