"""
Suppressions en cascade appliquées par des déclencheurs SQLite.

Revue de code : le schéma déclare des clés étrangères ON DELETE CASCADE / SET NULL, mais
SQLite ne les applique que si chaque connexion active PRAGMA foreign_keys (jamais fait,
et Bullarr ouvre ses connexions à une centaine d'endroits). Supprimer une bibliothèque ou
une série laissait donc des lignes orphelines.

Les déclencheurs AFTER DELETE ci-dessous sont générés à partir des clés étrangères
déclarées (PRAGMA foreign_key_list) : ils s'appliquent quelle que soit la connexion, et
une nouvelle clé étrangère déclarée plus tard est prise en compte au démarrage suivant.
Seules les tables existantes y figurent (un déclencheur qui vise une table absente ferait
échouer la suppression elle-même) ; ils sont recréés au démarrage si la liste change.
Les fichiers sur disque ne sont jamais touchés : uniquement des lignes de la base.
"""
import sqlite3

TRIGGER_PREFIX = 'bullarr_cascade_'


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def cascade_actions(conn):
    """{table parente: [(action, table enfant, colonne enfant, colonne parente)]}"""
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    actions = {}
    for child in tables:
        for fk in conn.execute(f'PRAGMA foreign_key_list({_quote(child)})'):
            parent, child_col, parent_col, on_delete = fk[2], fk[3], fk[4] or 'id', (fk[6] or '').upper()
            if parent not in tables or on_delete not in ('CASCADE', 'SET NULL'):
                continue
            action = 'delete' if on_delete == 'CASCADE' else 'null'
            actions.setdefault(parent, []).append((action, child, child_col, parent_col))
    for parent in actions:
        actions[parent].sort()
    return actions


def _trigger_sql(parent, items):
    statements = []
    for action, child, child_col, parent_col in items:
        if action == 'delete':
            statements.append(f'DELETE FROM {_quote(child)} WHERE {_quote(child_col)} = OLD.{_quote(parent_col)};')
        else:
            statements.append(f'UPDATE {_quote(child)} SET {_quote(child_col)} = NULL '
                              f'WHERE {_quote(child_col)} = OLD.{_quote(parent_col)};')
    body = '\n    '.join(statements)
    return (f'CREATE TRIGGER {_quote(TRIGGER_PREFIX + parent)} AFTER DELETE ON {_quote(parent)}\n'
            f'BEGIN\n    {body}\nEND')


def install_cascade_triggers(db_path):
    """Crée/met à jour les déclencheurs. Retourne le nombre de déclencheurs modifiés."""
    conn = sqlite3.connect(db_path, timeout=60.0)
    try:
        conn.execute('BEGIN IMMEDIATE')
        wanted = {TRIGGER_PREFIX + parent: _trigger_sql(parent, items)
                  for parent, items in cascade_actions(conn).items()}
        existing = dict(conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND name LIKE ?",
            (TRIGGER_PREFIX + '%',)).fetchall())
        changed = 0
        for name, sql in existing.items():
            if wanted.get(name) != sql:
                conn.execute(f'DROP TRIGGER IF EXISTS {_quote(name)}')
                changed += 1
        for name, sql in wanted.items():
            if existing.get(name) != sql:
                conn.execute(sql)
                changed += 1
        conn.commit()
        return changed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def orphan_counts(conn):
    """Lignes orphelines par clé étrangère CASCADE / SET NULL (lecture seule)."""
    counts = {}
    for parent, items in cascade_actions(conn).items():
        for action, child, child_col, parent_col in items:
            n = conn.execute(
                f'SELECT COUNT(*) FROM {_quote(child)} WHERE {_quote(child_col)} IS NOT NULL '
                f'AND {_quote(child_col)} NOT IN (SELECT {_quote(parent_col)} FROM {_quote(parent)})').fetchone()[0]
            if n:
                counts[(action, child, child_col, parent)] = n
    return counts


def clean_orphans(conn):
    """Applique après coup ce que les cascades auraient fait (à répéter : supprimer une
    série orpheline rend ses tomes orphelins). Retourne le détail des lignes traitées."""
    done = {}
    for _ in range(10):
        counts = orphan_counts(conn)
        if not counts:
            break
        for (action, child, child_col, parent), n in counts.items():
            parent_col = next(i[3] for i in cascade_actions(conn)[parent] if i[1] == child and i[2] == child_col)
            where = (f'{_quote(child_col)} IS NOT NULL AND {_quote(child_col)} NOT IN '
                     f'(SELECT {_quote(parent_col)} FROM {_quote(parent)})')
            if action == 'delete':
                conn.execute(f'DELETE FROM {_quote(child)} WHERE {where}')
            else:
                conn.execute(f'UPDATE {_quote(child)} SET {_quote(child_col)} = NULL WHERE {where}')
            key = f'{action} {child}.{child_col}'
            done[key] = done.get(key, 0) + n
    return done
