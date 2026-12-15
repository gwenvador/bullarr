"""Identification de la série d'un fichier : UNE seule règle pour Nouveautés (EBDZ,
Telegram, RSS) et la surveillance des séries.

« pour nouveautés et surveillance pourquoi avoir 2 codes ? » : chaque source et la
surveillance avaient leur propre rapprochement (clés de titre ici, préfixe parmi les séries
surveillées là), si bien qu'une série vue dans Nouveautés pouvait ne jamais déclencher la
surveillance (Cubitus). Toutes passent maintenant par build_series_identifier.

Règle, sur toutes les séries de la bibliothèque (jamais les seules surveillées, pour ne pas
attribuer à une série surveillée le fichier d'une autre série au titre plus long) :
1. clés de titre du nom brut, du titre lu par parse_filename, puis de ce titre amputé de
   ses derniers mots (auteurs, éditeur…), du plus long au plus court ; les séries
   « X (Préfixe) » sont aussi indexées sous « Préfixe X » (series_title_match) ;
2. sinon, le rapprochement par variantes de la recherche Bédéthèque (titres avec « & »,
   tirets…), qui exige lui aussi une série unique.
Une clé partagée par plusieurs séries arrête l'étape 1 (jamais de choix au hasard) ; l'étape 2
n'accepte elle aussi qu'une série unique.

L'étape 2 est approximative (le titre d'une série de la bibliothèque qui commence le nom suffit :
« Young » pour « Young Hellboy ») : identify.detailed(name) renvoie (série, exact) et seule
l'étape 1 est « exacte ». La surveillance ne télécharge sans validation qu'un résultat exact,
et EBDZ (titres de sujets, déjà des noms de séries) n'utilise que l'étape 1.
"""


_ARTICLES = {'le', 'la', 'les', "l'", 'un', 'une', 'des', 'de', 'du', 'd', 'l', 'the', 'a', 'an', 'et', '&', '-'}


def _significant_words(words):
    return sum(1 for w in words if w.strip('()[],.:;!?').lower() not in _ARTICLES and w.strip('()[],.:;!?-'))


def build_series_identifier(rows):
    """rows : [(series_id, title), ...]. Retourne identify(name) -> series_id ou None."""
    from series_title_match import index_series_by_title
    from blueprints.ebdz.routes import _cached_title_match_key
    from blueprints.library.scanner import LibraryScanner
    from blueprints.library.routes import (
        _normalize_title_for_match, _match_series_for_auto_import, _build_auto_import_series_match_index)

    rows = [(row[0], row[1]) for row in rows if row[1]]
    index = {
        key: (matches[0][0] if len({m[0] for m in matches}) == 1 else None)
        for key, matches in index_series_by_title(rows, lambda r: r[1], _cached_title_match_key).items()
    }
    auto_rows = [(sid, None, None, title, 0, None) for sid, title in rows]
    auto_index = _build_auto_import_series_match_index(auto_rows)

    def detailed(name, exact_only=False):
        raw = str(name or '').strip()
        if not raw:
            return None, False
        parsed = LibraryScanner.parse_filename(raw).get('title') or raw
        words = parsed.split()
        # Mots de fin retirés (auteurs, éditeur…) tant qu'il reste au moins 2 mots significatifs :
        # « Young Hellboy » ne doit pas devenir « Young », ni « Rip Kirby » « RIP ».
        variants = [raw, parsed] + [' '.join(words[:-n]) for n in range(1, len(words))
                                    if _significant_words(words[:-n]) >= 2]
        for value in variants:
            key = _cached_title_match_key(value) if value else ''
            if key and key in index:
                if index[key] is not None:
                    return index[key], True
                break  # clé ambiguë : pas de choix ici, seul le repli (lui aussi unique) peut trancher
        if exact_only:
            return None, False
        auto = _match_series_for_auto_import(_normalize_title_for_match(parsed), auto_rows, auto_index)
        return (auto[0], False) if auto else (None, False)

    def identify(name, exact_only=False):
        return detailed(name, exact_only)[0]

    identify.detailed = detailed
    return identify


# Façons dont Nouveautés a trouvé la série : toutes sont sûres sauf le repli approximatif.
SURE_MATCHES = {'thread', 'override', 'hint', 'exact'}


def _field(item, key):
    try:
        return item[key]
    except (KeyError, IndexError, TypeError):
        return None



# Mots vides ignorés quand on compare un titre de fiche aux mots d'un nom de fichier.
_STOP_WORDS = {'le', 'la', 'les', 'l', 'de', 'des', 'du', 'd', 'un', 'une', 'et', 'en', 'au', 'aux', 'a', 'the', 'of'}


def _title_words(title):
    """Mots significatifs d'un titre (minuscules, sans accents ni ponctuation)."""
    import re
    import unicodedata
    text = unicodedata.normalize('NFKD', str(title or '')).encode('ascii', 'ignore').decode().lower()
    return [word for word in re.split(r'[^a-z0-9]+', text) if word and word not in _STOP_WORDS]



def _nouveautes_name_overrides_path():
    import os
    from flask import current_app, has_app_context
    db_path = current_app.config.get('DATABASE') if has_app_context() else None
    base_dir = os.path.dirname(db_path) if db_path else './data'
    return os.path.join(base_dir, 'nouveautes_name_overrides.json')


def load_nouveautes_name_overrides():
    """Charge les associations manuelles de nom/fiche Bédéthèque (sans création de série)."""
    import json
    try:
        with open(_nouveautes_name_overrides_path(), encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return {}


def _write_nouveautes_name_overrides(overrides):
    import json
    import os
    path = _nouveautes_name_overrides_path()
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    temp = path + '.tmp'
    with open(temp, 'w', encoding='utf-8') as handle:
        json.dump(overrides, handle, ensure_ascii=False)
    os.replace(temp, path)


def nouveautes_name_override_keys(source, item):
    """Clés candidates pour retrouver un override nom-seul d'une entrée Nouveautés."""
    from blueprints.library.routes import _normalize_title_for_match
    from blueprints.library.scanner import LibraryScanner
    from blueprints.missing_monitor.new_file_handler import _canonical_ebdz_thread_id

    keys = []
    thread = _canonical_ebdz_thread_id(_field(item, 'thread_id'), _field(item, 'thread_url'))
    if source == 'ebdz' or thread:
        if thread:
            keys.append(f'ebdz:{thread}')
    link = str(_field(item, 'link') or '').strip()
    title = str(_field(item, 'title') or '').strip()
    if source == 'rss' or (link and not thread):
        if link:
            keys.append(f'rss:{link}')
        if title:
            keys.append(f'rss:{title}')
    filename = str(_field(item, 'filename') or '').strip()
    if source == 'telegram' or (filename and not thread and not link):
        if filename:
            parsed = LibraryScanner.parse_filename(filename).get('title', '')
            norm = _normalize_title_for_match(parsed)
            if norm:
                keys.append(f'telegram:{norm}')
            keys.append(f'telegram_file:{filename}')
    return keys


def save_nouveautes_name_override(key, title, bedetheque_url=''):
    overrides = load_nouveautes_name_overrides()
    overrides[key] = {
        'title': str(title or '').strip(),
        'bedetheque_url': str(bedetheque_url or '').strip().rstrip('/'),
    }
    _write_nouveautes_name_overrides(overrides)


def clear_nouveautes_name_override(key):
    overrides = load_nouveautes_name_overrides()
    if key in overrides:
        del overrides[key]
        _write_nouveautes_name_overrides(overrides)


def get_nouveautes_name_override(source, item, overrides=None):
    data = load_nouveautes_name_overrides() if overrides is None else overrides
    if not data:
        return None
    for key in nouveautes_name_override_keys(source, item):
        val = data.get(key)
        if isinstance(val, dict) and val.get('title'):
            return val
    return None


class NouveautesMatcher:
    """LA série d'une nouveauté, telle que la page Nouveautés l'affiche. C'est Nouveautés qui
    fait le matching ; la surveillance, appelée quand un nouveau fichier est découvert, reprend
    ce résultat et vérifie seulement que la série est surveillée et que le tome manque.

    series_for(source, item) -> (series_id ou None, comment) ; comment parmi
    'thread' (sujet EBDZ lié à la série), 'override' (série choisie à la main dans Nouveautés),
    'hint' (lien Bédéthèque de la légende Telegram), 'exact' (clé de titre), 'approx' (repli
    approximatif, à valider). La source (EBDZ, Telegram, RSS) n'intervient pas : seules les
    informations portées par le fichier comptent, dans cet ordre : sujet EBDZ lié, correction
    manuelle, lien Bédéthèque, titre.
    """

    def __init__(self, cursor):
        from blueprints.missing_monitor.new_file_handler import _canonical_ebdz_thread_id
        self._canonical_thread = _canonical_ebdz_thread_id
        # Colonne absente (base ancienne ou minimale) : lue comme NULL.
        columns = {row[1] for row in cursor.execute('PRAGMA table_info(series)').fetchall()}
        select = ', '.join(name if name in columns else 'NULL'
                           for name in ('id', 'title', 'ebdz_thread_id', 'ebdz_thread_url', 'bedetheque_url'))
        rows = cursor.execute(f'SELECT {select} FROM series').fetchall()
        self.series_ids = {row[0] for row in rows}
        self.identify = build_series_identifier([(row[0], row[1]) for row in rows])
        self.thread_series = {}
        self.bedetheque_series = {}
        self.series_bedetheque_url = {}
        self.series_titles = {row[0]: row[1] for row in rows}
        self._catalog_cache = {}
        from blueprints.ebdz.routes import _cached_title_match_key
        self.title_key_series = {}
        for series_id, title, *_rest in rows:
            key = _cached_title_match_key(title) if title else ''
            if key:
                self.title_key_series.setdefault(key, []).append(series_id)
        for series_id, _title, thread_id, thread_url, bedetheque_url in rows:
            thread = _canonical_ebdz_thread_id(thread_id, thread_url)
            if thread:
                self.thread_series.setdefault(thread, []).append(series_id)
            url = (bedetheque_url or '').strip().rstrip('/')
            if url:
                self.bedetheque_series.setdefault(url, []).append(series_id)
                self.series_bedetheque_url[series_id] = url
        try:
            overrides = cursor.execute('SELECT normalized_title, series_id FROM telegram_title_overrides').fetchall()
        except Exception:  # table absente
            overrides = []
        self.telegram_overrides = {row[0]: row[1] for row in overrides if row[1] in self.series_ids}
        self._rss_overrides = None
        self._name_overrides = None

    def _rss_override(self, item):
        if self._rss_overrides is None:
            from blueprints.ebdz.routes import _load_rss_match_overrides
            self._rss_overrides = _load_rss_match_overrides()
        value = self._rss_overrides.get(_field(item, 'link')) or self._rss_overrides.get(_field(item, 'title'))
        try:
            value = int(value) if value is not None else None
        except (TypeError, ValueError):
            return None
        return value if value in self.series_ids else None

    def _detailed(self, name, exact_only=False):
        series_id, exact = self.identify.detailed(name, exact_only)
        if series_id is None:
            return None, None
        return series_id, ('exact' if exact else 'approx')

    def _name_override(self, source, item):
        if self._name_overrides is None:
            self._name_overrides = load_nouveautes_name_overrides()
        return get_nouveautes_name_override(source, item, self._name_overrides)

    def series_for(self, source, item):
        """``source`` est ignoré : la règle ne dépend que de ce que porte le fichier."""
        from blueprints.library.routes import _normalize_title_for_match
        from blueprints.library.scanner import LibraryScanner
        # 0. Nom / fiche Bédéthèque choisi à la main dans Nouveautés sans créer la série.
        name_ov = self._name_override(source, item)
        if name_ov:
            ov_url = (name_ov.get('bedetheque_url') or '').strip().rstrip('/')
            linked_ov = self.bedetheque_series.get(ov_url) if ov_url else None
            if linked_ov:
                return linked_ov[0], 'override'
            return None, None
        # 1. Sujet EBDZ lié à une série.
        thread = self._canonical_thread(_field(item, 'thread_id'), _field(item, 'thread_url'))
        linked = self.thread_series.get(thread) if thread else None
        if linked:
            # Plusieurs séries liées au même sujet : la première, à valider.
            return linked[0], ('thread' if len(linked) == 1 else 'approx')
        # 2. Série choisie à la main dans Nouveautés (par lien, titre ou titre normalisé).
        override = self._rss_override(item)
        filename = _field(item, 'filename') or ''
        if override is None and filename:
            parsed = LibraryScanner.parse_filename(filename).get('title', '')
            override = self.telegram_overrides.get(_normalize_title_for_match(parsed))
        if override is not None:
            return override, 'override'
        # 3. Lien Bédéthèque donné avec le fichier.
        hint = (_field(item, 'bedetheque_url_hint') or '').strip().rstrip('/')
        hinted = self.bedetheque_series.get(hint) if hint else None
        if hinted:
            return hinted[0], ('hint' if len(hinted) == 1 else 'approx')
        # 4. Titre. Un titre de sujet (thread_title) est déjà un nom de série : clé exacte
        # seulement ; un nom de release ou de fichier passe aussi par le repli approximatif.
        thread_title = _field(item, 'thread_title')
        if thread_title:
            return self._detailed(thread_title, exact_only=True)
        name = _field(item, 'title') or filename
        series_id, how = self._detailed(name)
        if series_id is None:
            # Aucun titre de la bibliothèque ne correspond (« Adoption.Une.Histoire.D.Adoption.T03 »
            # pour « L'adoption / Une histoire d'adoption ») : la fiche Bédéthèque trouvée pour ce
            # nom désigne peut-être une série possédée. Rattachement « catalog », à valider
            # (pas dans SURE_MATCHES) : la surveillance ne télécharge pas seule sur cette base.
            url, _words = self._bedetheque_url(name)
            linked = self.bedetheque_series.get(url) if url else None
            if linked:
                return linked[0], ('catalog' if len(linked) == 1 else 'approx')
            return None, None
        if how != 'approx':
            return series_id, how
        # Repli approximatif (« Japon.1.An.Apres… » pris pour « Japon ») : tranché par la fiche
        # Bédéthèque, comme dans « Créer une nouvelle série ». Le titre seul reste la règle pour
        # le reste : le catalogue écarte trop de noms de release (titre d'album, auteurs).
        url, words = self._bedetheque_url(name)
        if not url or words <= len(_title_words(self.series_titles.get(series_id))):
            return series_id, how  # index absent, ou pas de fiche plus précise que la série approchée
        linked = self.bedetheque_series.get(url)
        if linked:
            if series_id in linked:
                return series_id, how
            return linked[0], ('exact' if len(linked) == 1 else 'approx')
        return None, None  # c'est une autre série, pas encore en bibliothèque

    def _bedetheque_url(self, name):
        """(adresse, nombre de mots) de la fiche Bédéthèque la plus précise pour name : tous les mots
        de son titre figurent dans name (« Japon 1 an après » oui, « Undertaker (en portugais) »
        non) et elle en a le plus. ('', 0) si aucune, (None, 0) si l'index local n'existe pas.
        Fiches de l'index local du catalogue (aucune requête au site) et séries de la bibliothèque."""
        key = str(name or '')
        if key in self._catalog_cache:
            return self._catalog_cache[key]
        from blueprints.bedetheque.catalog_index import search_catalog_index
        from blueprints.bedetheque.scraper import BedethequeScraper
        from blueprints.ebdz.routes import _cached_title_match_key
        scraper = BedethequeScraper.__new__(BedethequeScraper)
        name_words = set(_title_words(key))
        variants = []
        for variant in scraper._search_variants(key):
            if variant and variant.lower() not in {v.lower() for v in variants}:
                variants.append(variant)
        candidates = {}
        index_built = False
        for variant in variants:
            try:
                results = search_catalog_index(variant, 30)
            except Exception:  # index illisible : comme absent
                results = None
            if results is None:
                continue
            index_built = True
            for result in results:
                url = (result.get('url') or '').strip().rstrip('/')
                if url:
                    candidates.setdefault(url, result.get('title') or '')
            for series_id in self.title_key_series.get(_cached_title_match_key(variant), ()):
                url = self.series_bedetheque_url.get(series_id)
                if url:
                    candidates.setdefault(url, self.series_titles.get(series_id) or '')
        if not index_built:
            self._catalog_cache[key] = (None, 0)
            return self._catalog_cache[key]
        best = ('', 0)
        for url, title in candidates.items():
            words = _title_words(title)
            if words and set(words) <= name_words and len(words) > best[1]:
                best = (url, len(words))
        self._catalog_cache[key] = best
        return best

def match_new_items(source, items, matcher=None):
    """Matching de Nouveautés des fichiers qui viennent d'être découverts : chaque item reçoit
    ``nouveautes_series_id`` et ``nouveautes_match`` (voir NouveautesMatcher.series_for).
    La surveillance (process_new_monitor_files) est appelée ensuite avec ces items."""
    if matcher is None and items:
        from blueprints.library.routes import get_db_connection
        conn = get_db_connection()
        try:
            matcher = NouveautesMatcher(conn.cursor())
        finally:
            conn.close()
    for item in items:
        if 'nouveautes_match' in item:
            continue
        series_id, how = matcher.series_for(source, item)
        item['nouveautes_series_id'] = series_id
        item['nouveautes_match'] = how
    return items
