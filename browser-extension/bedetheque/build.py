#!/usr/bin/env python3
"""Fabrique les deux paquets de l'extension depuis ce dossier :
- bullarr-bedetheque-chrome.zip : dossier bullarr-bedetheque/ à décompresser (Chrome, Edge, Brave) ;
- bullarr-bedetheque-firefox.xpi : fichiers à la racine, manifest.firefox.json renommé manifest.json.

Usage : python3 build.py <dossier de sortie>
"""
import os
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SKIP = {'build.py', 'manifest.firefox.json', 'manifest.json'}


def files():
    for root, _, names in os.walk(HERE):
        for name in sorted(names):
            path = os.path.join(root, name)
            rel = os.path.relpath(path, HERE)
            if rel not in SKIP and not name.startswith('.'):
                yield path, rel


def build(out_dir):
    os.makedirs(out_dir, exist_ok=True)
    with zipfile.ZipFile(os.path.join(out_dir, 'bullarr-bedetheque-chrome.zip'), 'w', zipfile.ZIP_DEFLATED) as z:
        z.write(os.path.join(HERE, 'manifest.json'), 'bullarr-bedetheque/manifest.json')
        for path, rel in files():
            z.write(path, os.path.join('bullarr-bedetheque', rel))
    with zipfile.ZipFile(os.path.join(out_dir, 'bullarr-bedetheque-firefox.xpi'), 'w', zipfile.ZIP_DEFLATED) as z:
        z.write(os.path.join(HERE, 'manifest.firefox.json'), 'manifest.json')
        for path, rel in files():
            z.write(path, rel)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    build(sys.argv[1])
    print('ok')
