import re
import sqlite3
import unicodedata


def normalize_exclusion_text(text):
    """Normalise un texte pour le filtrage Nouveautés : minuscules, sans accents, ponctuation en espaces."""
    if not text:
        return ''
    s = unicodedata.normalize('NFKD', str(text))
    s = ''.join(c for c in s if not unicodedata.combining(c))
    s = s.lower()
    s = re.sub(r'[^a-z0-9]+', ' ', s).strip()
    return s


def _ensure_table(conn):
    conn.execute('''
        CREATE TABLE IF NOT EXISTS nouveautes_exclusions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pattern TEXT NOT NULL,
            normalized_pattern TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    ''')


def list_exclusions(db_path):
    if not db_path:
        return []
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_table(conn)
        rows = conn.execute(
            'SELECT id, pattern, created_at FROM nouveautes_exclusions ORDER BY pattern COLLATE NOCASE ASC'
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def add_exclusion(db_path, pattern):
    clean = (pattern or '').strip()
    norm = normalize_exclusion_text(clean)
    if not norm:
        raise ValueError('Mot-clé vide')
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        _ensure_table(conn)
        conn.execute(
            'INSERT OR IGNORE INTO nouveautes_exclusions (pattern, normalized_pattern) VALUES (?, ?)',
            (clean, norm),
        )
        conn.commit()
    finally:
        conn.close()
    return list_exclusions(db_path)


def delete_exclusion(db_path, excl_id):
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        _ensure_table(conn)
        conn.execute('DELETE FROM nouveautes_exclusions WHERE id = ?', (int(excl_id),))
        conn.commit()
    finally:
        conn.close()
    return list_exclusions(db_path)


def load_normalized_exclusions(db_path):
    if not db_path:
        return []
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        _ensure_table(conn)
        rows = conn.execute('SELECT normalized_pattern FROM nouveautes_exclusions').fetchall()
        return [r[0] for r in rows if r[0]]
    finally:
        conn.close()


def is_text_excluded(text, norm_patterns):
    if not norm_patterns or not text:
        return False
    norm = normalize_exclusion_text(text)
    if not norm:
        return False
    return any(p in norm for p in norm_patterns)


def is_entry_excluded(entry, norm_patterns):
    if not norm_patterns or not isinstance(entry, dict):
        return False
    parts = [
        entry.get('title'),
        entry.get('filename'),
        entry.get('series_title'),
        entry.get('matched_series_title'),
        entry.get('bedetheque_title'),
        entry.get('parsed_title'),
        entry.get('feed_name'),
        entry.get('channel_title'),
        entry.get('category'),
    ]
    haystack = ' '.join(str(p) for p in parts if p)
    return is_text_excluded(haystack, norm_patterns)
