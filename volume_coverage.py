"""Tomes contenus dans le fichier d'un autre tome.

Un fichier « Tome 1 » qui regroupe en réalité les tomes 1, 2 et 3 : l'utilisateur coche
les tomes 2 et 3 dans « Éditer ce tome » (colonne volumes.contains_volumes, liste JSON
de numéros de tomes classiques). Ces numéros comptent alors comme possédés partout où
la possession d'un tome est décidée : tomes manquants de la série, complétude,
surveillance et matching de Nouveautés.
"""
import json
import sqlite3


def parse_contained_numbers(raw):
    """Liste JSON stockée -> ensemble de numéros entiers (valeurs invalides ignorées)."""
    if not raw:
        return set()
    try:
        values = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return set()
    if not isinstance(values, list):
        return set()
    numbers = set()
    for value in values:
        try:
            numbers.add(int(value))
        except (TypeError, ValueError):
            continue
    return numbers


def contained_volume_numbers(cursor, series_ids):
    """{série: numéros couverts par le fichier présent d'un autre tome}."""
    series_ids = [sid for sid in series_ids if sid is not None]
    if not series_ids:
        return {}
    placeholders = ','.join('?' for _ in series_ids)
    try:
        cursor.execute(f'''
            SELECT series_id, contains_volumes FROM volumes
            WHERE series_id IN ({placeholders})
              AND COALESCE(contains_volumes, '') NOT IN ('', '[]')
              AND COALESCE(filepath, '') != '' AND COALESCE(filesystem_present, 1) = 1
        ''', series_ids)
    except sqlite3.OperationalError:
        # Base pas encore migrée (colonne absente).
        return {}
    covered = {}
    for series_id, raw in cursor.fetchall():
        numbers = parse_contained_numbers(raw)
        if numbers:
            covered.setdefault(series_id, set()).update(numbers)
    return covered
