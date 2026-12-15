import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import backup
import time
from contextlib import asynccontextmanager, contextmanager
from urllib.parse import parse_qsl

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

TOKEN = os.environ['BOT_TOKEN']
OWNER = int(os.environ['OWNER_ID'])
DB = os.getenv('DB', '/data/base.db')
cipher = AESGCM(bytes.fromhex(os.environ['DATA_KEY']))
TRASH_DAYS = 30
os.umask(0o077)


def seal(data):
    nonce = os.urandom(12)
    return nonce + cipher.encrypt(nonce, data, None)


def unseal(data):
    return cipher.decrypt(data[:12], data[12:], None)


@contextmanager
def database():
    db = sqlite3.connect(DB, timeout=15)
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            yield db
    finally:
        db.close()


with database() as db:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,name TEXT,role TEXT);
    CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY AUTOINCREMENT,author INTEGER,
        private INTEGER,data BLOB,file BLOB,source INTEGER UNIQUE);
    CREATE TABLE IF NOT EXISTS stars(uid INTEGER,nid INTEGER,PRIMARY KEY(uid,nid));
    CREATE TABLE IF NOT EXISTS invites(
        id INTEGER PRIMARY KEY AUTOINCREMENT,digest BLOB UNIQUE,expires INTEGER,
        quota INTEGER,used INTEGER DEFAULT 0,revoked INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS events(
        id INTEGER PRIMARY KEY,stamp INTEGER DEFAULT (unixepoch()),actor INTEGER,
        action TEXT,detail TEXT);
    CREATE TABLE IF NOT EXISTS trash(nid INTEGER PRIMARY KEY,deleted INTEGER);
    CREATE TABLE IF NOT EXISTS pins(nid INTEGER PRIMARY KEY,stamp INTEGER);
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
    """)
    # Refuse to rotate backups or write new records with an accidentally changed key.
    db.execute('BEGIN IMMEDIATE')
    key_id = hmac.new(bytes.fromhex(os.environ['DATA_KEY']), b'vault-key-id', 'sha256').hexdigest()
    existing = db.execute("SELECT value FROM settings WHERE key='key_id'").fetchone()
    if existing is None:
        sample = db.execute('SELECT data FROM notes LIMIT 1').fetchone()
        if sample:
            unseal(sample[0])
        db.execute("INSERT INTO settings VALUES('key_id',?)",(key_id,))
    elif not hmac.compare_digest(existing[0],key_id):
        raise RuntimeError('DATA_KEY does not match this database')


def audit(db, uid, action, detail=''):
    db.execute('INSERT INTO events(actor,action,detail) VALUES(?,?,?)',(uid,action,str(detail)))


def maintenance(stop):
    while not stop.is_set():
        try:
            with database() as db:
                cutoff = int(time.time()) - TRASH_DAYS * 86400
                expired = db.execute('SELECT nid FROM trash WHERE deleted<=?',(cutoff,)).fetchall()
                for (nid,) in expired:
                    purge(db,nid)
                    audit(db,0,'purge',nid)
                db.execute('DELETE FROM events WHERE id <= (SELECT max(id) FROM events)-5000')
            name = backup.snapshot(automatic=True)
            if name:
                with database() as db:
                    audit(db,0,'backup',name)
        except Exception as error:
            print('Maintenance failed:',type(error).__name__,flush=True)
            try:
                with database() as db:
                    audit(db,0,'failure')
            except sqlite3.Error:
                print('Unable to write maintenance log', flush=True)
        stop.wait(900)


@asynccontextmanager
async def lifespan(app):
    stop = threading.Event()
    worker = threading.Thread(target=maintenance,args=(stop,),daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=5)


app = FastAPI(openapi_url=None, lifespan=lifespan)


def purge(db,nid):
    db.execute('DELETE FROM stars WHERE nid=?',(nid,))
    db.execute('DELETE FROM pins WHERE nid=?',(nid,))
    db.execute('DELETE FROM notes WHERE id=?',(nid,))
    db.execute('DELETE FROM trash WHERE nid=?',(nid,))


def invite_digest(code):
    return hashlib.sha256(code.encode()).digest()


def redeem(db,uid,name,code):
    if role(db,uid) not in ('guest','pending'):
        return False
    result = db.execute("""
        UPDATE invites SET used=used+1
        WHERE digest=? AND expires>unixepoch() AND used<quota AND revoked=0 RETURNING id
    """,(invite_digest(code),)).fetchone()
    if not result:
        return False
    db.execute("INSERT OR REPLACE INTO users VALUES(?,?,'reader')",(uid,name))
    audit(db,uid,'join',result[0])
    return True


def admin_data(db):
    trash = []
    for nid,stamp,record in db.execute("""
            SELECT nid,deleted,data FROM trash JOIN notes ON nid=notes.id ORDER BY deleted DESC"""):
        trash.append([nid,stamp,json.loads(unseal(record))['title']])
    return dict(
        trash=trash,
        backups=backup.snapshots(),
        invites=db.execute("""SELECT id,expires,quota,used FROM invites
            WHERE revoked=0 AND expires>unixepoch() AND used<quota ORDER BY id DESC""").fetchall(),
        events=db.execute('SELECT stamp,actor,action,detail FROM events ORDER BY id DESC LIMIT 200').fetchall()
    )


def identity(raw):
    try:
        fields = dict(parse_qsl(raw, keep_blank_values=True, strict_parsing=True))
        signature = fields.pop('hash')
        key = hmac.digest(b'WebAppData', TOKEN.encode(), 'sha256')
        message = '\n'.join(f'{k}={fields[k]}' for k in sorted(fields))
        expected = hmac.new(key, message.encode(), hashlib.sha256).hexdigest()
        if hmac.compare_digest(signature, expected) and -30 <= time.time()-int(fields['auth_date']) <= 3600:
            return int(json.loads(fields['user'])['id'])
    except (ValueError, KeyError, TypeError):
        pass
    raise HTTPException(401)


def role(db, uid):
    if uid == OWNER:
        return 'owner'
    row = db.execute('SELECT role FROM users WHERE id=?', (uid,)).fetchone()
    return row[0] if row else 'guest'


# Each saved variant is an independent snapshot. Guest menus never inherit member content.
MENU_LABELS = {
    'web': ['Открыть базу ↗','Open library ↗','打开知识库 ↗'],
    'list': ['Каталог','Catalog','目录'],
    'search': ['Поиск','Search','搜索'],
    'stars': ['Избранное','Saved','收藏'],
    'profile': ['Профиль','Profile','个人资料'],
    'pins': ['Закреплённое','Pinned','置顶'],
    'add': ['＋ Добавить','＋ Add','＋ 添加'],
    'admin': ['Админ-панель','Admin','管理'],
    'request': ['Запросить доступ','Request access','申请访问']
}
WELCOME = {
    'members': ['?  ·  База знаний','?  ·  Knowledge base','?  ·  知识库'],
    'guest': ['Закрытая база','Private library','私人知识库'],
    'pending': ['Заявка на рассмотрении','Pending review','等待审核']
}


class MenuButton(BaseModel):
    action: str
    labels: list[str]
    visible: bool = True


class Menu(BaseModel):
    welcome: list[str]
    buttons: list[MenuButton]
    cover: str = Field('', max_length=2800000)
    stats: bool = True
    columns: int = Field(2,ge=1,le=2)
    silent: bool = False


def menu_actions(scope):
    if scope=='guest':
        return ['request']
    if scope=='pending':
        return []
    return [key for key in MENU_LABELS if key!='request']


def validate_menu(scope, menu):
    allowed = menu_actions(scope)
    actions = [item.action for item in menu.buttons]
    if sorted(actions)!=sorted(allowed):
        raise HTTPException(422)
    for field, limit in [(menu.welcome,600)] + [(item.labels,48) for item in menu.buttons]:
        if len(field)!=3 or any(not text.strip() or len(text)>limit for text in field):
            raise HTTPException(422)
    for item in menu.buttons:
        if item.action in ('admin','web','request') and not item.visible:
            raise HTTPException(422)
    if menu.cover:
        try:
            image = base64.b64decode(menu.cover,validate=True)
        except ValueError:
            raise HTTPException(422)
        if not image.startswith(b'\xff\xd8\xff') or not image.endswith(b'\xff\xd9'):
            raise HTTPException(422)


def resolve_menu(db, scope):
    chain = [scope]
    if scope.startswith('user:'):
        target = role(db,int(scope[5:]))
        require(target in ('reader','editor'))
        chain.append(target)
    if chain[-1] in ('owner','editor','reader'):
        chain.append('members')
    for key in chain:
        row = db.execute("SELECT value FROM settings WHERE key=?",('menu:'+key,)).fetchone()
        if row:
            return Menu.model_validate_json(unseal(row[0])), key
    buttons = [MenuButton(action=k,labels=MENU_LABELS[k]) for k in menu_actions(scope)]
    return Menu(welcome=WELCOME[chain[-1]],buttons=buttons), 'default'


def menu_for(uid):
    with database() as db:
        access = role(db,uid)
        if access=='blocked':
            return access, None
        scope = f'user:{uid}' if access in ('reader','editor') else access
        return access, resolve_menu(db,scope)[0]


def edit_menu(uid, action):
    require(uid==OWNER)
    scope = action.value
    if scope not in ('members','reader','editor','owner','guest','pending'):
        if not scope.startswith('user:') or not scope[5:].isascii() or not scope[5:].isdigit() or len(scope)>21:
            raise HTTPException(422)
    with database() as db:
        current, source = resolve_menu(db,scope)
        if action.op in ('menu_save','menu_reset'):
            if action.revision != menu_revision(current,source):
                raise HTTPException(409)
            if action.op=='menu_reset':
                db.execute('DELETE FROM settings WHERE key=?',('menu:'+scope,))
            else:
                if not action.menu:
                    raise HTTPException(422)
                validate_menu(scope,action.menu)
                record = seal(action.menu.model_dump_json().encode())
                db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',('menu:'+scope,record))
            audit(db,uid,action.op,scope)
            current, source = resolve_menu(db,scope)
        return dict(menu=current,source=source,revision=menu_revision(current,source))


def menu_revision(menu,source):
    return hashlib.sha256((source+menu.model_dump_json()).encode()).hexdigest()


class Action(BaseModel):
    menu: Menu | None = None
    revision: str = ''
    op: str = 'list'
    id: int = 0
    title: str = Field('', max_length=100)
    body: str = Field('', max_length=30000)
    category: str = Field('', max_length=60)
    private: bool = True
    filename: str = Field('', max_length=240)
    upload: str = Field('', max_length=14000000)
    value: str = ''
    hours: int = Field(24, ge=1, le=720)
    quota: int = Field(1, ge=1, le=50)


def require(condition):
    if not condition:
        raise HTTPException(403)


def chunks(file):
    with file:
        while chunk := file.read(backup.CHUNK):
            yield chunk


def execute(uid, a):
    if a.op in ('menu_get','menu_save','menu_reset'):
        return edit_menu(uid,a)
    link = None
    if a.op == 'export':
        require(uid==OWNER and backup.PATTERN.fullmatch(a.value))
        try:
            file = (backup.ROOT/a.value).open('rb')
        except FileNotFoundError:
            raise HTTPException(404)
        with database() as db:
            audit(db,uid,'export',a.value)
        return StreamingResponse(chunks(file),media_type='application/octet-stream',
                                 headers={'Content-Disposition':f'attachment; filename="{a.value}"'})
    if a.op == 'backup':
        require(uid==OWNER)
        name = backup.snapshot()
    with database() as db:
        access = role(db, uid)
        owner = uid == OWNER
        require(access in ('owner', 'editor', 'reader'))
        if a.op in ('admin','backup','invite','revoke','restore','purge'):
            require(owner)
            if a.op=='backup':
                audit(db,uid,'backup',name)
            elif a.op=='invite':
                bot = db.execute("SELECT value FROM settings WHERE key='bot'").fetchone()
                if not bot:
                    raise HTTPException(503)
                code = secrets.token_urlsafe(24)
                link = f'https://t.me/{bot[0]}?start=join_{code}'
                cursor = db.execute('INSERT INTO invites(digest,expires,quota) VALUES(?,?,?)',
                                    (invite_digest(code),int(time.time())+3600*a.hours,a.quota))
                audit(db,uid,'invite',cursor.lastrowid)
            elif a.op=='revoke':
                if db.execute('UPDATE invites SET revoked=1 WHERE id=? AND revoked=0',(a.id,)).rowcount:
                    audit(db,uid,'revoke',a.id)
            elif a.op in ('purge','restore'):
                require(db.execute('SELECT 1 FROM trash WHERE nid=?',(a.id,)).fetchone())
                if a.op=='purge':
                    purge(db,a.id)
                else:
                    db.execute('DELETE FROM trash WHERE nid=?',(a.id,))
                audit(db,uid,a.op,a.id)
        elif a.op == 'role':
            require(owner and a.id != OWNER and a.value in ('reader','editor','blocked'))
            require(db.execute('UPDATE users SET role=? WHERE id=?', (a.value, a.id)).rowcount)
            audit(db,uid,a.value,a.id)
        elif a.op in ('star','unstar','file','delete','edit','pin','unpin'):
            row = db.execute('SELECT author,private FROM notes WHERE id=? AND id NOT IN (SELECT nid FROM trash)',(a.id,)).fetchone()
            require(row and (owner or not row[1]))
            if a.op == 'file':
                blob = db.execute('SELECT file FROM notes WHERE id=?',(a.id,)).fetchone()[0]
                require(blob is not None)
                audit(db,uid,'file',a.id)
                return Response(unseal(blob),media_type='application/octet-stream',
                                headers={'Content-Disposition':'attachment'})
            if a.op in ('pin','unpin'):
                require(owner)
                if a.op=='pin':
                    db.execute('INSERT OR REPLACE INTO pins VALUES(?,?)',(a.id,time.time_ns()//1000))
                else:
                    db.execute('DELETE FROM pins WHERE nid=?',(a.id,))
                audit(db,uid,a.op,a.id)
            elif a.op == 'star':
                db.execute('INSERT OR IGNORE INTO stars VALUES (?,?)',(uid,a.id))
            elif a.op == 'unstar':
                db.execute('DELETE FROM stars WHERE uid=? AND nid=?',(uid,a.id))
            else:
                require(owner or (access=='editor' and row[0]==uid))
                if a.op == 'delete':
                    db.execute('INSERT INTO trash VALUES(?,unixepoch())',(a.id,))
                    db.execute('DELETE FROM pins WHERE nid=?',(a.id,))
                    audit(db,uid,'delete',a.id)
        if a.op in ('add','edit'):
            require((owner or (access=='editor' and not a.private)) and a.title.strip() and a.category.strip())
            blob = None
            if a.upload:
                try:
                    data = base64.b64decode(a.upload, validate=True)
                except ValueError:
                    raise HTTPException(400)
                require(len(data)<=10_000_000 and a.filename)
                blob = seal(data)
            elif a.op=='edit':
                old = db.execute('SELECT data FROM notes WHERE id=?',(a.id,)).fetchone()[0]
                a.filename = json.loads(unseal(old))['filename']
            else:
                a.filename = ''
            record = seal(json.dumps(dict(title=a.title,body=a.body,category=a.category,filename=a.filename)).encode())
            if a.op=='add':
                cursor = db.execute('INSERT INTO notes(author,private,data,file) VALUES(?,?,?,?)',(uid,a.private,record,blob))
            else:
                db.execute('UPDATE notes SET private=?,data=?,file=coalesce(?,file) WHERE id=?',(a.private,record,blob,a.id))
            audit(db,uid,a.op,cursor.lastrowid if a.op=='add' else a.id)
        notes = []
        for nid,author,private,data,star,pinned in db.execute("""
            SELECT n.id,author,private,data,s.uid,p.stamp FROM notes n LEFT JOIN stars s ON n.id=s.nid AND s.uid=?
            LEFT JOIN pins p ON p.nid=n.id
            WHERE (private=0 OR ?) AND n.id NOT IN (SELECT nid FROM trash) ORDER BY n.id DESC""",(uid,owner)):
            notes.append(dict(id=nid,pinned=pinned or 0,private=bool(private),star=bool(star),edit=owner or
                              (author==uid and access=='editor'),**json.loads(unseal(data))))
        users = db.execute('SELECT id,name,role FROM users WHERE id!=?',(OWNER,)).fetchall() if owner else []
        result = dict(role=access,notes=notes,users=users)
        if owner and a.op in ('admin','role','backup','invite','revoke','restore','purge'):
            result.update(admin_data(db),link=link)
        return result


@app.get('/')
def root():
    return FileResponse('app.html')


@app.post('/api')
def api(action: Action, authorization: str = Header('')):
    return execute(identity(authorization),action)
