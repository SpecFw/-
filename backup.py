"""Encrypted, streaming snapshots. Run restore only while both services are stopped."""
import argparse
import fcntl
import hmac
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

DB = Path(os.getenv('DB', '/data/base.db'))
ROOT = Path(os.getenv('BACKUP_DIR', str(DB.parent / 'backups')))
KEY = hmac.digest(bytes.fromhex(os.environ['DATA_KEY']), b'vault-backups-v1', 'sha256')
MAGIC = b'VAULT01'
CHUNK = 1024 * 1024
PATTERN = re.compile(r'(auto|manual)-\d{8}-\d{12}\.vault')


@contextmanager
def locked():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (ROOT / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def snapshots():
    result = []
    for path in ROOT.glob('*.vault'):
        if not PATTERN.fullmatch(path.name):
            continue
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        result.append(dict(name=path.name, size=stat.st_size, time=int(stat.st_mtime)))
    return sorted(result, key=lambda x: x['name'].split('-', 1)[1], reverse=True)


def check(db):
    if db.execute('PRAGMA integrity_check').fetchone() != ('ok',):
        raise ValueError('SQLite integrity check failed')


def publish(tmp, target):
    with open(tmp, 'rb') as file:
        os.fsync(file.fileno())
    os.replace(tmp, target)
    directory = os.open(target.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def snapshot(automatic=False):
    with locked():
        now = datetime.now(timezone.utc)
        kind = 'auto' if automatic else 'manual'
        existing = [s for s in snapshots() if s['name'].startswith(kind)]
        if automatic:
            due = now.replace(hour=3, minute=0, second=0, microsecond=0)
            if now < due:
                due -= timedelta(days=1)
            if existing and existing[0]['time'] >= due.timestamp():
                return None
        name = f'{kind}-{now:%Y%m%d-%H%M%S%f}.vault'
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            temp = Path(folder) / 'encrypted'
            with closing(sqlite3.connect(DB.as_uri()+'?mode=ro', uri=True, timeout=30)) as src, \
                    closing(sqlite3.connect(Path(folder)/'copy.db')) as copy:
                src.backup(copy, pages=128)
                check(copy)
            nonce = os.urandom(12)
            enc = Cipher(algorithms.AES(KEY), modes.GCM(nonce)).encryptor()
            with open(Path(folder)/'copy.db','rb') as data, temp.open('wb') as out:
                out.write(MAGIC + nonce)
                while block := data.read(CHUNK):
                    out.write(enc.update(block))
                out.write(enc.finalize() + enc.tag)
            publish(temp, ROOT / name)
        keep = 7 if automatic else 3
        for old in existing[keep-1:]:
            (ROOT / old['name']).unlink(missing_ok=True)
        return name


def restore(name):
    if not PATTERN.fullmatch(name):
        raise ValueError('Invalid backup name')
    with locked(), tempfile.TemporaryDirectory(dir=DB.parent) as folder:
        tmp = Path(folder)/'restored.db'
        with (ROOT/name).open('rb') as data, tmp.open('wb') as out:
            if data.read(len(MAGIC)) != MAGIC:
                raise ValueError('Invalid header')
            nonce = data.read(12)
            dec = Cipher(algorithms.AES(KEY), modes.GCM(nonce)).decryptor()
            remaining = os.fstat(data.fileno()).st_size - data.tell() - 16
            while remaining > 0:
                block = data.read(min(CHUNK,remaining))
                if not block:
                    raise ValueError('Truncated backup')
                out.write(dec.update(block))
                remaining -= len(block)
            out.write(dec.finalize_with_tag(data.read(16)))
        with closing(sqlite3.connect(tmp)) as db:
            check(db)
            db.execute('UPDATE invites SET revoked=1')
            db.execute("UPDATE users SET role='pending' WHERE role IN ('reader','editor')")
            db.execute("INSERT INTO events(actor,action,detail) VALUES(?,'recover',?)",
                       (int(os.environ['OWNER_ID']), name))
            db.commit()
        for suffix in ('-wal','-shm','-journal'):
            if Path(str(DB)+suffix).exists():
                raise RuntimeError('Database not cleanly stopped')
        publish(tmp, DB)


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['list','create','restore'])
    parser.add_argument('name', nargs='?')
    args = parser.parse_args()
    if args.command == 'list':
        for item in snapshots():
            print(item['name'], item['size'])
    elif args.command == 'create':
        print(snapshot())
    elif args.name:
        restore(args.name)
        print('Restored', args.name)
    else:
        parser.error('Specify a backup name')
