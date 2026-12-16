"""Encrypted SQLite archives. Full restore requires stopped services."""
import argparse
import fcntl
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, Field

DB = Path(os.getenv('DB', '/data/base.db')).resolve()
ROOT = Path(os.getenv('BACKUP_DIR', str(DB.parent / 'backups')))
DATA_KEY = bytes.fromhex(os.environ['DATA_KEY'])
KEY = hmac.digest(DATA_KEY, b'vault-backups-v1', 'sha256')
MAGIC = b'VAULT01'
CHUNK = 1024 * 1024
PATTERN = re.compile(r'(auto|manual)-\d{8}-\d{12}\.vault')


class Policy(BaseModel):
    interval: Literal[6, 12, 24] = 24
    hour: int = Field(3, ge=0, le=23)
    automatic: int = Field(7, ge=1, le=60)
    manual: int = Field(3, ge=1, le=30)
    telegram: bool = False
    alerts: bool = False

    def due(self):
        period = self.interval * 3600
        start = self.hour * 3600
        return start + ((int(time.time()) - start) // period) * period


def policy(db):
    row = db.execute("SELECT value FROM settings WHERE key='backup_policy'").fetchone()
    return Policy.model_validate_json(row[0]) if row else Policy()


@contextmanager
def locked():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (ROOT / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def path_for(name):
    if not PATTERN.fullmatch(name):
        raise ValueError('Invalid backup name')
    path = ROOT/name
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(name)
    return path


def metadata(path):
    stat = path.stat()
    info = dict(name=path.name, size=stat.st_size, time=int(stat.st_mtime),
                protected=path.with_suffix('.keep').exists(), verified=None)
    try:
        extra = json.loads(path.with_suffix('.json').read_text())
        if extra['modified'] == stat.st_mtime_ns and extra['size'] == stat.st_size:
            info.update(extra)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return info


def snapshots():
    result = []
    for path in ROOT.glob('*.vault'):
        if not PATTERN.fullmatch(path.name) or path.is_symlink():
            continue
        try:
            result.append(metadata(path))
        except FileNotFoundError:
            pass
    return sorted(result, key=lambda x: x['name'].split('-', 1)[1], reverse=True)


def check(db):
    if db.execute('PRAGMA integrity_check').fetchone() != ('ok',):
        raise ValueError('SQLite integrity check failed')
    row = db.execute("SELECT value FROM settings WHERE key='key_id'").fetchone()
    if row and not hmac.compare_digest(row[0],hmac.new(DATA_KEY,b'vault-key-id','sha256').hexdigest()):
        raise ValueError('Wrong data key')


def publish(tmp, target):
    with open(tmp, 'rb') as file:
        os.fsync(file.fileno())
    os.replace(tmp, target)
    directory = os.open(target.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def decrypt(path, tmp):
    digest = hashlib.sha256()
    with path.open('rb') as data, tmp.open('wb') as out:
        header = data.read(len(MAGIC)+12)
        if not header.startswith(MAGIC):
            raise ValueError('Invalid header')
        digest.update(header)
        dec = Cipher(algorithms.AES(KEY), modes.GCM(header[len(MAGIC):])).decryptor()
        remaining = os.fstat(data.fileno()).st_size - data.tell() - 16
        while remaining > 0:
            block = data.read(min(CHUNK,remaining))
            if not block:
                raise ValueError('Truncated backup')
            digest.update(block)
            out.write(dec.update(block))
            remaining -= len(block)
        tag = data.read(16)
        digest.update(tag)
        out.write(dec.finalize_with_tag(tag))
    return digest.hexdigest()


def validate_copy(path, tmp):
    digest = decrypt(path,tmp)
    with closing(sqlite3.connect(tmp)) as db:
        check(db)
        count,files = db.execute('SELECT count(*),count(file) FROM notes').fetchone()
        users = db.execute('SELECT count(*) FROM users').fetchone()[0]
        cipher = AESGCM(DATA_KEY)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ('notes','versions'):
            if table not in tables:
                continue
            for record,blob in db.execute(f'SELECT data,file FROM {table}'):
                json.loads(cipher.decrypt(record[:12],record[12:],None))
                if blob is not None:
                    cipher.decrypt(blob[:12],blob[12:],None)
        if 'progress' in tables:
            for (record,) in db.execute('SELECT data FROM progress'):
                json.loads(cipher.decrypt(record[:12],record[12:],None))
        for (menu,) in db.execute("SELECT value FROM settings WHERE key LIKE 'menu:%'"):
            json.loads(cipher.decrypt(menu[:12],menu[12:],None))
    return dict(sha256=digest,verified=int(time.time()),count=count,files=files,users=users)


def report(path, info):
    stat = path.stat()
    with tempfile.NamedTemporaryFile(mode='w', dir=ROOT, delete=False) as out:
        json.dump(dict(info,modified=stat.st_mtime_ns,size=stat.st_size),out)
    publish(out.name,path.with_suffix('.json'))


def protect(name, enabled):
    with locked():
        marker = path_for(name).with_suffix('.keep')
        if enabled:
            marker.touch(mode=0o600)
        else:
            marker.unlink(missing_ok=True)


def archive_name(kind):
    now = time.time_ns()
    return f"{kind}-{time.strftime('%Y%m%d-%H%M%S',time.gmtime(now//10**9))}{now//1000%10**6:06d}.vault"


def import_file(stream):
    """Authenticate uploads before publishing, never overwrite a local archive."""
    with locked(), tempfile.TemporaryDirectory(dir=ROOT) as folder:
        path=Path(folder)/'encrypted'
        with path.open('wb') as out:
            shutil.copyfileobj(stream,out,CHUNK)
        info=validate_copy(path,Path(folder)/'verified.db')
        for existing in snapshots():
            if existing.get('sha256')==info['sha256']:
                name=existing['name']
                (ROOT/name).with_suffix('.keep').touch(mode=0o600)
                return name
        name=archive_name('manual')
        target=ROOT/name
        target.with_suffix('.keep').touch(mode=0o600)
        publish(path,target)
        report(target,info)
        return name


def snapshot(automatic=False):
    with locked(), closing(sqlite3.connect(DB.as_uri()+'?mode=ro', uri=True, timeout=30)) as src:
        config = policy(src)
        kind = 'auto' if automatic else 'manual'
        existing = [s for s in snapshots() if s['name'].startswith(kind)]
        if automatic and existing and existing[0]['time'] >= config.due() and existing[0]['verified']:
            return None
        if shutil.disk_usage(ROOT).free < DB.stat().st_size*2 + 2*CHUNK:
            raise OSError('Insufficient snapshot space')
        name=archive_name(kind)
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            temp = Path(folder) / 'encrypted'
            raw = Path(folder)/'copy.db'
            with closing(sqlite3.connect(raw)) as copy:
                src.backup(copy,pages=128)
                check(copy)
            nonce = os.urandom(12)
            enc = Cipher(algorithms.AES(KEY), modes.GCM(nonce)).encryptor()
            with raw.open('rb') as data, temp.open('wb') as out:
                out.write(MAGIC + nonce)
                while block := data.read(CHUNK):
                    out.write(enc.update(block))
                out.write(enc.finalize() + enc.tag)
            # Round trip before publication and before retiring any older snapshot.
            raw.unlink()
            info = validate_copy(temp,raw)
            publish(temp,ROOT/name)
            report(ROOT/name,info)
        keep = config.automatic if automatic else config.manual
        candidates = [s for s in existing if not s['protected']]
        for old in candidates[keep-1:]:
            path = ROOT/old['name']
            path.unlink(missing_ok=True)
            path.with_suffix('.json').unlink(missing_ok=True)
        return name


@contextmanager
def inspect_copy(name):
    with locked(), tempfile.TemporaryDirectory(dir=ROOT) as folder:
        path = path_for(name)
        tmp = Path(folder)/'check.db'
        info = validate_copy(path,tmp)
        report(path,info)
        with closing(sqlite3.connect(tmp.as_uri()+'?mode=ro',uri=True)) as db:
            yield db,info


def restore(name):
    with locked(), tempfile.TemporaryDirectory(dir=DB.parent) as folder:
        tmp = Path(folder)/'restored.db'
        validate_copy(path_for(name),tmp)
        with closing(sqlite3.connect(tmp)) as db:
            config=policy(db)
            config.telegram=False
            config.alerts=False
            db.execute("INSERT OR REPLACE INTO settings VALUES('backup_policy',?)",(config.model_dump_json(),))
            db.execute('UPDATE invites SET revoked=1')
            db.execute("UPDATE users SET role='pending' WHERE role IN ('reader','editor')")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='grants'").fetchone():
                db.execute('DELETE FROM grants')
            db.execute("INSERT INTO events(actor,action,detail) VALUES(?,'recover',?)",
                       (int(os.environ['OWNER_ID']),name))
            db.commit()
        for suffix in ('-wal','-shm','-journal'):
            if Path(str(DB)+suffix).exists():
                raise RuntimeError('Database not cleanly stopped')
        publish(tmp,DB)


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['list','create','restore','verify','protect','unprotect','import'])
    parser.add_argument('name', nargs='?')
    args = parser.parse_args()
    if args.command == 'list':
        for item in snapshots():
            print(item['name'],item['size'],'protected' if item['protected'] else '',item.get('sha256',''))
    elif args.command == 'import':
        print(import_file(sys.stdin.buffer))
    elif args.command == 'create':
        print(snapshot())
    elif not args.name:
        parser.error('Specify a backup name')
    elif args.command == 'verify':
        with inspect_copy(args.name) as (_,info):
            print(json.dumps(info))
    elif args.command in ('protect','unprotect'):
        protect(args.name,args.command=='protect')
    else:
        restore(args.name)
        print('Restored',args.name)
