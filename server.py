import base64
import hashlib
import io
import httpx
import hmac
import json
import os
import re
import secrets
import sqlite3
import shutil
from cryptography.exceptions import InvalidTag
import threading
import backup
import time
from contextlib import asynccontextmanager, contextmanager
from urllib.parse import parse_qsl, quote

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
    CREATE TABLE IF NOT EXISTS grants(nid INTEGER,uid INTEGER,expires INTEGER,PRIMARY KEY(nid,uid));
    CREATE TABLE IF NOT EXISTS versions(id INTEGER PRIMARY KEY AUTOINCREMENT,nid INTEGER,
        stamp INTEGER DEFAULT (unixepoch()),data BLOB,file BLOB,changed INTEGER);
    CREATE INDEX IF NOT EXISTS by_note ON versions(nid,id);
    CREATE TABLE IF NOT EXISTS progress(uid INTEGER,nid INTEGER,data BLOB NOT NULL,PRIMARY KEY(uid,nid));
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


def deliver(name):
    """Send only an explicitly requested encrypted archive to the configured owner."""
    path = backup.path_for(name)
    if path.stat().st_size>49_000_000:
        raise HTTPException(413)
    with path.open('rb') as data:
        response=httpx.post(f'https://api.telegram.org/bot{TOKEN}/sendDocument',
                            data={'chat_id':OWNER,'disable_notification':'true'},
                            files={'document':(name,data,'application/octet-stream')},timeout=90)
    if not response.is_success or not response.json().get('ok'):
        raise HTTPException(502)


def maintenance(stop):
    last_alert=0
    while not stop.is_set():
        config=None
        try:
            with database() as db:
                config=backup.policy(db)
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
                    send_copy=config.telegram and backup.policy(db).telegram
                if send_copy:
                    deliver(name)
                    with database() as db:
                        audit(db,0,'deliver',name)
        except Exception as error:
            print('Maintenance failed:',type(error).__name__,flush=True)
            try:
                with database() as db:
                    audit(db,0,'failure',type(error).__name__)
            except sqlite3.Error:
                print('Unable to write maintenance log', flush=True)
            if config and config.alerts and time.time()-last_alert>=3600:
                last_alert=time.time()
                try:
                    httpx.post(f'https://api.telegram.org/bot{TOKEN}/sendMessage',timeout=10,
                               json={'chat_id':OWNER,'text':'⚠ Backup · '+type(error).__name__+' · /start'})
                except httpx.HTTPError:
                    pass
        stop.wait(300)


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
    db.execute('DELETE FROM versions WHERE nid=?',(nid,))
    db.execute('DELETE FROM grants WHERE nid=?',(nid,))
    db.execute('DELETE FROM progress WHERE nid=?',(nid,))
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
    config = backup.policy(db)
    backup.ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    daily=db.execute("""SELECT stamp/86400,count(*) FROM events
                        WHERE stamp >= (unixepoch()/86400-6)*86400 AND actor!=0
                        GROUP BY stamp/86400""").fetchall()
    return dict(
        activity=dict(daily),now=int(time.time()),policy=config,requests_open=requests_open(db),
        due=config.due(),free=shutil.disk_usage(backup.ROOT).free,
        database_size=os.path.getsize(DB),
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
EXTRA_BUTTONS = {
    'files': ['Файлы','Files','文件'],
    'recent': ['Недавние','Recent','最近浏览'],
    'categories': ['Категории','Categories','分类'],
    'tags': ['Теги','Tags','标签'],
    'formats': ['Форматы','Formats','格式'],
    'updated': ['Обновлённые','Updated','最近更新'],
}
MENU_LABELS = {
    **EXTRA_BUTTONS,
    'web': ['Открыть базу','Open library','打开知识库'],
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
    show_text: bool = False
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
            menu = Menu.model_validate_json(unseal(row[0]))
            # Upgrade old snapshots in memory without rewriting personal settings.
            for button in menu.buttons:
                if button.action=='web':
                    button.labels=[label.removesuffix(' ↗') or label for label in button.labels]
            present = {b.action for b in menu.buttons}
            for action,labels in EXTRA_BUTTONS.items():
                if action in menu_actions(scope) and action not in present:
                    menu.buttons.append(MenuButton(action=action,labels=labels,visible=False))
            return menu, key
    buttons = [MenuButton(action=k,labels=MENU_LABELS[k],visible=k not in EXTRA_BUTTONS) for k in menu_actions(scope)]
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
    people: list[int] = Field(default_factory=list,max_length=500)
    tags: list[str] = Field(default_factory=list,max_length=20)
    detach: bool = False
    ttl: int = Field(0,ge=-1,le=8760)
    deadline: int = Field(0,ge=0,le=2**53-1)
    version: int = 0
    line: int = Field(-1,ge=-1,le=30000)
    policy: backup.Policy | None = None
    selection: dict[int,str] = Field(default_factory=dict,max_length=500)


def require(condition):
    if not condition:
        raise HTTPException(403)


def chunks(file):
    with file:
        while chunk := file.read(backup.CHUNK):
            yield chunk


def archive(db, nid, replacing):
    # Store an old file only when the attachment changes. Text edits reuse it.
    db.execute("""
        INSERT INTO versions(nid,data,file,changed)
        SELECT id,data,CASE WHEN ? THEN file END,? FROM notes WHERE id=?
    """,(replacing,replacing,nid))
    db.execute("""
        DELETE FROM versions WHERE nid=? AND id NOT IN
        (SELECT id FROM versions WHERE nid=? ORDER BY id DESC LIMIT 5)
    """,(nid,nid))


def revert(db, action):
    version = db.execute('SELECT data FROM versions WHERE nid=? AND id=?',
                         (action.id,action.version)).fetchone()
    if not version:
        raise HTTPException(409)
    # First replacement at or after this version contains its original attachment.
    attachment = db.execute("""
        SELECT file FROM versions WHERE nid=? AND id>=? AND changed=1 ORDER BY id LIMIT 1
    """,(action.id,action.version)).fetchone()
    archive(db,action.id,attachment is not None)
    if attachment:
        db.execute('UPDATE notes SET file=? WHERE id=?',(attachment[0],action.id))
    restored = json.loads(unseal(version[0]))
    restored['updated'] = int(time.time())
    db.execute('UPDATE notes SET data=?,private=1 WHERE id=?',
               (seal(json.dumps(restored).encode()),action.id))
    db.execute('DELETE FROM grants WHERE nid=?',(action.id,))
    db.execute('DELETE FROM pins WHERE nid=?',(action.id,))
    audit(db,OWNER,'revert',action.id)


def save_note(db, uid, access, a):
    owner = uid==OWNER
    require(owner or (access=='editor' and not a.private and not a.people))
    tags = list(dict.fromkeys(t.strip().lstrip('#') for t in a.tags if t.strip().lstrip('#')))
    if not a.title.strip() or not a.category.strip() or any(len(tag)>40 for tag in tags):
        raise HTTPException(422)
    if a.people:
        require(owner and a.private)
        if any(role(db,target) not in ('reader','editor') for target in a.people):
            raise HTTPException(409)
    replacing = bool(a.upload or a.detach)
    blob = None
    if a.upload:
        try:
            data = base64.b64decode(a.upload, validate=True)
        except ValueError:
            raise HTTPException(400)
        if len(data)>10_000_000 or not a.filename:
            raise HTTPException(422)
        blob = seal(data)
    elif a.op=='edit' and not a.detach:
        old = db.execute('SELECT data FROM notes WHERE id=?',(a.id,)).fetchone()[0]
        a.filename = json.loads(unseal(old))['filename']
    else:
        a.filename = ''
    now = int(time.time())
    record = seal(json.dumps(dict(title=a.title.strip(),body=a.body,category=a.category.strip(),
                                  filename=a.filename,tags=tags,updated=now)).encode())
    if a.op=='add':
        cursor = db.execute('INSERT INTO notes(author,private,data,file) VALUES(?,?,?,?)',
                            (uid,a.private,record,blob))
        nid = cursor.lastrowid
    else:
        nid = a.id
        archive(db,nid,replacing)
        db.execute("""UPDATE notes SET private=?,data=?,file=CASE WHEN ? THEN ? ELSE file END
                      WHERE id=?""",(a.private,record,replacing,blob,nid))
    db.execute('DELETE FROM grants WHERE nid=?',(nid,))
    if a.people:
        expiry = now+a.ttl*3600 if a.ttl else 0
        if a.ttl == -1:
            # Preserve the original deadline during an ordinary edit.
            expiry = a.deadline
            if expiry<=now:
                raise HTTPException(409)
        db.executemany('INSERT INTO grants VALUES(?,?,?)',[(nid,target,expiry) for target in set(a.people)])
    audit(db,uid,a.op,nid)
    return nid


def qr_response(db, uid, nid, source):
    import segno
    if source=='file':
        blob = db.execute('SELECT file FROM notes WHERE id=?',(nid,)).fetchone()[0]
        require(blob is not None)
        raw = unseal(blob)
    else:
        record = db.execute('SELECT data FROM notes WHERE id=?',(nid,)).fetchone()[0]
        raw = json.loads(unseal(record))['body'].encode()
    if not raw or len(raw)>2000 or b'\x00' in raw:
        raise HTTPException(422)
    try:
        raw.decode()
    except UnicodeDecodeError:
        raise HTTPException(422)
    output = io.BytesIO()
    segno.make_qr(raw, mode='byte',error='L').save(output,kind='png',scale=6)
    audit(db,uid,'qr',nid)
    return Response(output.getvalue(),media_type='image/png',headers={'Cache-Control':'no-store'})


# Used by both catalog and individual operations, including Telegram callbacks.
VISIBLE = """(n.private=0 OR :owner OR EXISTS (
    SELECT 1 FROM grants g WHERE g.nid=n.id AND g.uid=:uid AND (g.expires=0 OR g.expires>unixepoch())
)) AND NOT EXISTS (SELECT 1 FROM trash t WHERE t.nid=n.id)"""


STEP = re.compile(r'^\s*(?:☐|[-*]\s+\[ \])\s*(\S.*)$')


def checklist(body):
    """Map source line numbers to stable keys, skipping fenced examples."""
    if '☐' not in body and '[ ]' not in body:
        return {}
    fence = None
    counts, steps = {}, {}
    for number,line in enumerate(body.split('\n')):
        stripped = line.lstrip()
        if fence:
            if stripped.startswith(fence):
                fence = None
            continue
        if stripped.startswith(('```','~~~')):
            fence = stripped[:3]
            continue
        match = STEP.match(line)
        if match:
            title = match[1].strip()
            counts[title] = counts.get(title,0)+1
            key = hashlib.sha256(title.encode()).hexdigest()
            steps[number] = f'{key}.{counts[title]}'
    return steps


def step_state(steps,record):
    done = set(json.loads(unseal(record))) if record else set()
    return dict(lines=list(steps),done=[i for i,key in steps.items() if key in done])


def change_steps(db,uid,a,data):
    if not a.revision:
        raise HTTPException(409)
    steps = checklist(json.loads(unseal(data))['body'])
    if not steps or a.value not in ('check','uncheck','reset'):
        raise HTTPException(422)
    row = db.execute('SELECT data FROM progress WHERE uid=? AND nid=?',(uid,a.id)).fetchone()
    done = set(step_state(steps,row and row[0])['done'])
    if a.value=='reset':
        done.clear()
    elif a.line not in steps:
        raise HTTPException(422)
    elif a.value=='check':
        done.add(a.line)
    else:
        done.discard(a.line)
    if done:
        record = seal(json.dumps([steps[i] for i in done]).encode())
        db.execute('INSERT OR REPLACE INTO progress(uid,nid,data) VALUES(?,?,?)',(uid,a.id,record))
    else:
        db.execute('DELETE FROM progress WHERE uid=? AND nid=?',(uid,a.id))
    return dict(done=sorted(done))


def library(db, uid, access):
    owner = uid==OWNER
    grants = {}
    if owner:
        for nid,target,end in db.execute('SELECT nid,uid,expires FROM grants WHERE expires=0 OR expires>unixepoch()'):
            grants.setdefault(nid,[]).append((target,end))
    query = """
        SELECT n.id,n.author,n.private,n.data,s.uid,p.stamp,length(n.file),pr.data
        FROM notes n LEFT JOIN stars s ON n.id=s.nid AND s.uid=:uid
        LEFT JOIN progress pr ON pr.nid=n.id AND pr.uid=:uid
        LEFT JOIN pins p ON p.nid=n.id WHERE """ + VISIBLE + ' ORDER BY n.id DESC'
    notes = []
    for nid,author,private,data,star,pinned,size,progress in db.execute(query,dict(uid=uid,owner=owner)):
        note = json.loads(unseal(data))
        steps = checklist(note['body'])
        if steps:
            note['steps'] = step_state(steps,progress)
        note.setdefault('tags',[])
        note.setdefault('updated',0)
        note.update(id=nid,pinned=pinned or 0,private=bool(private),star=bool(star),
                    edit=owner or (access=='editor' and author==uid and not private),
                    size=max(0,(size or 0)-28),revision=hashlib.sha256(data).hexdigest())
        if owner:
            note['grants']=grants.get(nid,[])
        notes.append(note)
    return notes


ADMIN_ACTIONS = {
    'admin','role','backup','invite','revoke','restore','purge','policy','protect','unprotect',
    'import','verify','extract','deliver','batch','registration','revoke_all','end_grant','renew_grant'
}


def requests_open(db):
    return not db.execute("SELECT 1 FROM settings WHERE key='requests' AND value='closed'").fetchone()


def batch(db, a):
    """Apply a selection atomically, rejecting stale or partially deleted selections."""
    if not a.selection or len(a.selection)>500 or a.value not in ('move','tag','hide','trash','pin','unpin'):
        raise HTTPException(422)
    label = a.category.strip()
    if a.value in ('move','tag') and not label:
        raise HTTPException(422)
    for nid,rev in a.selection.items():
        row = db.execute('SELECT data FROM notes WHERE id=? AND id NOT IN (SELECT nid FROM trash)',(nid,)).fetchone()
        if not row or hashlib.sha256(row[0]).hexdigest()!=rev:
            raise HTTPException(409)
        note = json.loads(unseal(row[0]))
        if a.value=='trash':
            db.execute('INSERT INTO trash VALUES(?,unixepoch())',(nid,))
            db.execute('DELETE FROM pins WHERE nid=?',(nid,))
            audit(db,OWNER,'delete',nid)
            continue
        if a.value in ('pin','unpin'):
            db.execute('DELETE FROM pins WHERE nid=?',(nid,))
            if a.value=='pin':
                db.execute('INSERT INTO pins VALUES(?,?)',(nid,time.time_ns()//1000))
        elif a.value=='hide':
            db.execute('DELETE FROM grants WHERE nid=?',(nid,))
            db.execute('UPDATE notes SET private=1 WHERE id=?',(nid,))
        else:
            if a.value=='move':
                if note['category']==label:
                    continue
                note['category']=label
            else:
                tags=note.setdefault('tags',[])
                tag=label.lstrip('#')
                if tag in tags:
                    continue
                if not tag or len(tag)>40 or len(tags)>=20 or ',' in tag or '，' in tag:
                    raise HTTPException(422)
                tags.append(tag)
            archive(db,nid,False)
        note['updated']=int(time.time())
        db.execute('UPDATE notes SET data=? WHERE id=?',(seal(json.dumps(note).encode()),nid))
        audit(db,OWNER,a.value,nid)


def change_grant(db,a):
    if len(a.people)!=1:
        raise HTTPException(422)
    target=a.people[0]
    row=db.execute("""SELECT data FROM notes WHERE id=? AND private=1 AND
                      id NOT IN (SELECT nid FROM trash)""",(a.id,)).fetchone()
    if not row or hashlib.sha256(row[0]).hexdigest()!=a.revision:
        raise HTTPException(409)
    if a.op=='end_grant':
        cursor=db.execute('DELETE FROM grants WHERE nid=? AND uid=?',(a.id,target))
    else:
        require(role(db,target) in ('reader','editor'))
        cursor=db.execute("""UPDATE grants SET expires=max(expires,unixepoch())+?
            WHERE nid=? AND uid=? AND expires>0""",(a.hours*3600,a.id,target))
    if not cursor.rowcount:
        raise HTTPException(409)
    # Changing access invalidates previous download tickets and editor revisions.
    db.execute('UPDATE notes SET data=? WHERE id=?',(seal(unseal(row[0])),a.id))
    audit(db,OWNER,a.op,f'{a.id} → {target}')


def inspect_archive(a):
    with backup.inspect_copy(a.value) as (source,info):
        if a.op=='verify':
            items=[]
            for nid,data,deleted in source.execute("""
                SELECT n.id,data,t.deleted FROM notes n LEFT JOIN trash t ON n.id=t.nid ORDER BY n.id DESC
            """):
                note=json.loads(unseal(data))
                items.append(dict(id=nid,title=note['title'],category=note['category'],
                                  filename=note['filename'],deleted=bool(deleted)))
            return dict(info=info,items=items)
        if not a.revision or a.revision!=info['sha256']:
            raise HTTPException(409)
        row=source.execute('SELECT data,file FROM notes WHERE id=?',(a.id,)).fetchone()
        if not row:
            raise HTTPException(404)
        return row


def prepare_archive(a):
    # Never hold a live SQLite write transaction while waiting for the archive lock.
    try:
        if a.op=='backup':
            return backup.snapshot()
        if a.op=='import':
            return backup.import_file(io.BytesIO(base64.b64decode(a.upload,validate=True)))
        if a.op=='deliver':
            deliver(a.value)
        if a.op in ('protect','unprotect'):
            backup.protect(a.value,a.op=='protect')
        if a.op in ('verify','extract'):
            return inspect_archive(a)
    except httpx.HTTPError:
        raise HTTPException(502)
    except FileNotFoundError:
        raise HTTPException(404)
    except (OSError,ValueError,sqlite3.Error,InvalidTag) as error:
        with database() as db:
            audit(db,OWNER,'failure',type(error).__name__)
        raise HTTPException(507 if isinstance(error,OSError) else 422)


def attachment(uid,action):
    with database() as db:
        require(role(db,uid) in ('owner','editor','reader'))
        row=db.execute('SELECT data,file FROM notes n WHERE n.id=:id AND '+VISIBLE,
                       dict(id=action.id,uid=uid,owner=uid==OWNER)).fetchone()
        require(row and row[1] is not None)
        if action.revision and action.revision!=hashlib.sha256(row[0]).hexdigest():
            raise HTTPException(409)
        name=json.loads(unseal(row[0]))['filename']
        if action.op=='file':
            audit(db,uid,'file',action.id)
        return name,unseal(row[1])


def send_attachment(uid, action):
    if not action.revision:
        raise HTTPException(409)
    name,data=attachment(uid,action)
    filename = ''.join(c if c.isprintable() and c not in '/\\' else '_' for c in name)
    try:
        response = httpx.post(f'https://api.telegram.org/bot{TOKEN}/sendDocument',
            data={'chat_id':uid,'protect_content':'true','disable_content_type_detection':'true'},
            files={'document':(filename,data,'application/octet-stream')},timeout=45)
        if not response.is_success or not response.json().get('ok'):
            raise HTTPException(502)
    except (httpx.HTTPError,ValueError):
        raise HTTPException(502)
    with database() as db:
        audit(db,uid,'chat_file',action.id)
    return {'ok':True}


def execute(uid, a):
    if a.op=='file':
        name,data=attachment(uid,a)
        return Response(data,media_type='application/octet-stream',
                        headers={'Content-Disposition':"attachment; filename*=UTF-8''"+quote(name,safe=''),
                                 'Access-Control-Allow-Origin':'https://web.telegram.org',
                                 'Cache-Control':'private, no-store'})
    if a.op=='chat_file':
        return send_attachment(uid,a)
    if a.op in ('menu_get','menu_save','menu_reset'):
        return edit_menu(uid,a)
    link = None
    saved = None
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
    if a.op in ADMIN_ACTIONS:
        require(uid==OWNER)
        prepared = prepare_archive(a)
    with database() as db:
        access = role(db, uid)
        owner = uid == OWNER
        require(access in ('owner', 'editor', 'reader'))
        if a.op in ADMIN_ACTIONS and a.op!='role':
            if a.op=='batch':
                batch(db,a)
            elif a.op in ('end_grant','renew_grant'):
                change_grant(db,a)
            elif a.op=='policy':
                if not a.policy:
                    raise HTTPException(422)
                db.execute("INSERT OR REPLACE INTO settings VALUES('backup_policy',?)",(a.policy.model_dump_json(),))
                audit(db,uid,'policy')
            elif a.op=='registration':
                if a.value not in ('closed','open'):
                    raise HTTPException(422)
                db.execute("INSERT OR REPLACE INTO settings VALUES('requests',?)",(a.value,))
                audit(db,uid,a.op,a.value)
            elif a.op=='revoke_all':
                db.execute('UPDATE invites SET revoked=1 WHERE revoked=0')
                audit(db,uid,a.op)
            elif a.op=='extract':
                data,blob=prepared
                note=json.loads(unseal(data))
                note['updated']=int(time.time())
                saved=db.execute('INSERT INTO notes(author,private,data,file) VALUES(?,1,?,?)',
                                 (uid,seal(json.dumps(note).encode()),blob)).lastrowid
                audit(db,uid,'extract',saved)
            elif a.op in ('verify','protect','unprotect','deliver'):
                audit(db,uid,a.op,a.value)
            elif a.op in ('backup','import'):
                audit(db,uid,a.op,prepared)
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
            if a.value=='blocked':
                db.execute('DELETE FROM grants WHERE uid=?',(a.id,))
            audit(db,uid,a.value,a.id)
        elif a.op in ('star','unstar','delete','edit','pin','unpin','history','revert','qr','ticket','inspect','steps'):
            row = db.execute('SELECT author,private,data FROM notes n WHERE n.id=:id AND '+VISIBLE,
                             dict(id=a.id,uid=uid,owner=owner)).fetchone()
            require(row)
            if a.revision and a.revision!=hashlib.sha256(row[2]).hexdigest():
                raise HTTPException(409)
            if a.op=='steps':
                return change_steps(db,uid,a,row[2])
            if a.op=='inspect':
                return {'ok':True}
            if a.op=='ticket':
                meta = json.loads(unseal(row[2]))
                require(meta['filename'] and a.revision)
                payload = json.dumps(['download',uid,a.id,a.revision,int(time.time())+90]).encode()
                token = base64.urlsafe_b64encode(seal(payload)).decode()
                return {'path':'/download/'+token}
            if a.op=='qr':
                return qr_response(db,uid,a.id,a.value)
            if a.op=='history':
                require(owner)
                return [dict(version=vid,stamp=stamp,**json.loads(unseal(data)))
                        for vid,stamp,data in db.execute(
                            'SELECT id,stamp,data FROM versions WHERE nid=? ORDER BY id DESC',(a.id,))]
            if a.op=='revert':
                require(owner)
                revert(db,a)
            elif a.op in ('pin','unpin'):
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
                require(owner or (access=='editor' and row[0]==uid and not row[1]))
                if a.op == 'delete':
                    db.execute('INSERT INTO trash VALUES(?,unixepoch())',(a.id,))
                    db.execute('DELETE FROM pins WHERE nid=?',(a.id,))
                    audit(db,uid,'delete',a.id)
        if a.op in ('add','edit'):
            saved = save_note(db,uid,access,a)
        notes = library(db,uid,access)
        users = db.execute('SELECT id,name,role FROM users WHERE id!=?',(OWNER,)).fetchall() if owner else []
        result = dict(role=access,notes=notes,users=users,saved=saved)
        if owner and a.op in ADMIN_ACTIONS:
            result.update(admin_data(db),link=link)
            if a.op=='verify':
                result['inspection']=prepared
        return result


@app.get('/download/{token}')
def download(token: str):
    if len(token)>512:
        raise HTTPException(404)
    try:
        ticket = unseal(base64.urlsafe_b64decode(token))
        kind,uid,nid,revision,expiry = json.loads(ticket)
    except (InvalidTag, ValueError, TypeError):
        raise HTTPException(404)
    require(kind=='download' and time.time()<expiry)
    return execute(uid, Action(op='file',id=nid,revision=revision))


@app.get('/pdfjs/{name}')
def pdfjs(name: str):
    if name not in ('pdf.min.mjs','pdf.worker.min.mjs','LICENSE'):
        raise HTTPException(404)
    return FileResponse('pdfjs/'+name,media_type='text/plain' if name=='LICENSE' else 'text/javascript')


@app.get('/')
def root():
    return FileResponse('app.html')


@app.post('/api')
def api(action: Action, authorization: str = Header('')):
    return execute(identity(authorization),action)
