"""Ferme en fin de requête les connexions SQLite que le code de Bullarr a laissées ouvertes.

Une centaine de fonctions ouvrent `sqlite3.connect(...)` et n'appellent `conn.close()` que
sur le chemin normal : sur une exception, la connexion (et un éventuel verrou d'écriture)
restait ouverte jusqu'au passage du ramasse-miettes. Plutôt que de réindenter chacune,
`sqlite3.connect` est enveloppé : pendant une requête Flask, une connexion ouverte depuis
le code de l'application est notée, et toute connexion encore ouverte à la fin de la
requête est fermée (une transaction non validée est annulée, comme à sa destruction).

Hors requête (planificateur, threads de fond) rien ne change. Les connexions ouvertes par
une bibliothèque (Telethon garde la sienne d'une requête à l'autre) ne sont jamais suivies.
"""
import logging
import os
import sqlite3
import sys
import weakref

from flask import g, has_request_context, request

logger = logging.getLogger('bullarr.sqlite')

_APP_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep
_original_connect = getattr(sqlite3.connect, '_bullarr_original', sqlite3.connect)


class TrackedConnection(sqlite3.Connection):
    """Sous-classe Python : seule différence, elle accepte les références faibles."""


def _opened_by_app(frame):
    filename = frame.f_code.co_filename
    return filename.startswith(_APP_DIR) and 'site-packages' not in filename


def _connect(*args, **kwargs):
    if ('factory' not in kwargs and len(args) < 6 and has_request_context()
            and _opened_by_app(sys._getframe(1))):
        conn = _original_connect(*args, factory=TrackedConnection, **kwargs)
        try:
            g.setdefault('_bullarr_sqlite_conns', []).append(weakref.ref(conn))
        except Exception:
            pass
        return conn
    return _original_connect(*args, **kwargs)


_connect._bullarr_original = _original_connect


def close_leftover_connections(path=''):
    refs = g.pop('_bullarr_sqlite_conns', None)
    if not refs:
        return 0
    closed = 0
    for ref in refs:
        conn = ref()
        if conn is None:
            continue
        try:
            conn.in_transaction  # ProgrammingError si déjà fermée
        except sqlite3.ProgrammingError:
            continue
        try:
            conn.close()
            closed += 1
        except Exception:
            pass
    if closed:
        logger.info('%d connexion(s) SQLite restée(s) ouverte(s) fermée(s) en fin de requête %s', closed, path)
    return closed


def install(app):
    sqlite3.connect = _connect

    @app.teardown_request
    def _close_leftover_sqlite(_exc):
        try:
            close_leftover_connections(request.path)
        except Exception:
            pass
