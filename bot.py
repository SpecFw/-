import hashlib
import os
import time
import base64
import json

import httpx
from fastapi import HTTPException
from server import MENU_LABELS, TOKEN, OWNER, Action, execute, database, role, redeem, audit, menu_for, requests_open

client = httpx.Client(timeout=45)
url = 'https://' + os.environ['DOMAIN']
drafts = {}
searches = {}
recent = {}


def telegram(method, **payload):
    result = client.post(f'https://api.telegram.org/bot{TOKEN}/{method}',json=payload).json()
    if not result.get('ok'):
        raise RuntimeError(method)
    return result['result']


def send(uid, text, *rows, cover=None, silent=False, replace=None):
    keyboard = []
    for row in rows:
        buttons = []
        for label, action in row:
            if action.startswith('web'):
                target = dict(web_app=dict(url=url+action[3:]))
            elif action=='copy_id':
                target = dict(copy_text=dict(text=str(uid)))
            else:
                target = dict(callback_data=action)
            buttons.append(dict(text=label,**target))
        keyboard.append(buttons)
    markup = dict(inline_keyboard=keyboard)
    if replace and replace.get('message_id'):
        photo = bool(replace.get('photo')) and cover != ''
        blank = replace.get('text')=='\u2063' and not text and not cover
        if photo or blank:
            edit = dict(chat_id=uid,message_id=replace['message_id'],reply_markup=markup)
            try:
                if photo and replace.get('caption','')!=text:
                    return telegram('editMessageCaption',caption=text,**edit)
                if replace.get('reply_markup')==markup:
                    return
                return telegram('editMessageReplyMarkup',**edit)
            except RuntimeError:
                pass  # The old message may no longer be editable.
    # Fresh screens (e.g. a typed search) have no callback message to reuse.
    if cover is None and not text:
        access, menu = menu_for(uid)
        if menu and access in ('owner','editor','reader'):
            cover = menu.cover
            silent = menu.silent
    if cover:
        fields = dict(chat_id=uid,reply_markup=json.dumps(markup),
                      protect_content='true',disable_notification=str(silent).lower())
        if text:
            fields['caption']=text
        response = client.post(f'https://api.telegram.org/bot{TOKEN}/sendPhoto',
            data=fields,files={'photo':('cover.jpg',base64.b64decode(cover),'image/jpeg')})
        if response.json().get('ok'):
            return
    # Telegram requires a nonempty message to attach an inline keyboard.
    telegram('sendMessage',chat_id=uid,text=text or '\u2063',reply_markup=markup,disable_notification=silent,
             link_preview_options={'is_disabled':True},protect_content=True)


def send_menu(uid, user, lang, access, notes, replace=None):
    current, menu = menu_for(uid)
    if current!=access or not menu:
        return
    text = menu.welcome[lang].replace('{name}',user['first_name']).replace('{id}',str(uid))
    if access not in ('guest','pending') and menu.stats:
        text += f'\n{len(notes)} ' + ('материалов','items','条目')[lang]
    rows = []
    pair = []
    for button in menu.buttons:
        action = button.action
        if not button.visible or (action in ('admin','add') and uid!=OWNER):
            continue
        if action=='pins' and not any(n['pinned'] for n in notes):
            continue
        label = button.labels[lang]
        if action in ('web','admin','add','request'):
            if pair:
                rows.append(pair)
                pair = []
            target = 'web?admin=1' if action=='admin' else action
            rows.append([(label,target)])
        else:
            pair.append((label,action))
            if len(pair)==menu.columns:
                rows.append(pair)
                pair = []
    if pair:
        rows.append(pair)
    visible = menu.show_text or access=='pending'
    send(uid,text[:1024] if visible else '',*rows,cover=menu.cover,silent=menu.silent,replace=replace)


def handle(update):
    cb = update.get('callback_query')
    msg = cb['message'] if cb else update['message']
    user = cb['from'] if cb else msg['from']
    uid = user['id']
    if msg['chat']['type']!='private' or msg['chat']['id']!=uid:
        return
    lang = {'ru':0,'zh':2}.get(user.get('language_code','ru')[:2],1)

    def tr(ru,en,zh):
        return (ru,en,zh)[lang]

    action = cb['data'] if cb else ''
    if cb:
        try:
            telegram('answerCallbackQuery',callback_query_id=cb['id'])
        except RuntimeError:
            pass
    text = msg.get('text','') if not cb else ''
    back = [(tr('Меню','Menu','菜单'),'home')]
    open_note = tr('К материалу','View item','查看内容')
    catalog = (tr('Каталог','Catalog','目录'),'list')
    favorites = (tr('Избранное','Saved','收藏'),'stars')
    files = (tr('Файлы','Files','文件'),'files')
    search = (tr('Поиск','Search','搜索'),'search')
    def screen(*rows):
        return send(uid,'',*rows,replace=msg if cb else None)

    name = user['first_name']+' @'+user.get('username','—')
    invited = text.startswith('/start join_')
    with database() as db:
        access = role(db,uid)
        if invited and access in ('guest','pending'):
            if redeem(db,uid,name,text.removeprefix('/start join_')):
                access='reader'
        closed = access=='guest' and not requests_open(db)
        if access=='guest' and action=='request' and not closed:
            db.execute("INSERT INTO users VALUES(?,?,'pending')",(uid,name))
            audit(db,uid,'request')
    if closed:
        return send(uid,tr('Вход по приглашению','Invitation required','仅限受邀者'))
    if invited and access in ('guest','pending'):
        send(uid,tr('Приглашение недействительно','Invalid or expired invitation','邀请无效或已过期'))
    if access=='guest' and action=='request':
        send(OWNER,f'Заявка · {name}\nID {uid}',[('Админ-панель','web?admin=1')])
        access='pending'
    if access in ('guest','pending'):
        return send_menu(uid,user,lang,access,[])
    if access=='blocked':
        return send(uid,tr('Доступ закрыт','Access denied','禁止访问'))
    if action in ('home','add') or text=='/start' or (action and searches.get(uid,(0,None))[1] is None):
        searches.pop(uid,None)
    expiry,query = searches.get(uid,(0,None))
    if expiry>time.time() and query is None and text.strip() and not text.startswith('/'):
        text='/find '+text.strip()
    state = execute(uid,Action())
    notes = state['notes']
    if uid==OWNER:
        if action=='admin':
            # Old inline keyboards can still send the former callback.
            return screen([(tr('Админ-панель','Admin','管理'),'web?admin=1')])
        if action.startswith('user:'):
            target = int(action.split(':')[1])
            return send(uid,f'ID {target}',[(tr('Читатель','Reader','读者'),f'approve:{target}'),
                        (tr('Отклонить','Decline','拒绝'),f'deny:{target}')],back)
        if action.startswith(('approve:','deny:')):
            target = int(action.split(':')[1])
            decision = 'reader' if action.startswith('approve') else 'blocked'
            with database() as db:
                if role(db,target)!='pending':
                    return
                db.execute('UPDATE users SET role=? WHERE id=?',(decision,target))
                audit(db,uid,decision,target)
            send(uid,'✓',back)
            return send(target,'✓ /start' if decision=='reader' else '×')
        if action=='add':
            return screen(back)
        if action.startswith('save:'):
            draft = drafts.get(action)
            if not draft or time.time()>=draft[0]:
                return send(uid,tr('Уже сохранено или истекло время подтверждения.',
                                   'Already saved or confirmation expired.','已保存或确认已过期。'),back)
            _,note,file_id=draft
            try:
                if file_id:
                    path = telegram('getFile',file_id=file_id)['file_path']
                    data = client.get(f'https://api.telegram.org/file/bot{TOKEN}/{path}').raise_for_status().content
                    if not data or len(data)>10_000_000:
                        return send(uid,'1 B – 10 MB',back)
                    note=note.model_copy(update={'upload':base64.b64encode(data).decode()})
                saved = execute(uid,note)['saved']
            except Exception:
                return send(uid,tr('Не удалось сохранить. Повторите попытку.',
                                   'Could not save. Try again.','保存失败，请重试。'),
                            [(tr('Повторить','Retry','重试'),action)],back)
            drafts.pop(action)
            return screen([(open_note,f'web?note={saved}')],back)
        doc = msg.get('document') or msg.get('photo',[{}])[-1]
        for kind,default in [('video','video.mp4'),('audio','audio.mp3'),('voice','voice.ogg'),('animation','animation.mp4')]:
            if msg.get(kind):
                doc={'file_name':default,**msg[kind]}
                break
        if not cb and not text.startswith('/') and (text.strip() or doc):
            body = text or msg.get('caption','')
            filename = doc.get('file_name','photo.jpg')[:240] if doc else ''
            if doc.get('file_size',0)>10_000_000:
                return send(uid,'Max 10 MB',back)
            note = Action(op='add',title=(filename or body.strip().split('\n')[0])[:100],
                          category=tr('Входящие','Inbox','收件箱'),body=body,filename=filename)
            key = f"save:{msg['message_id']}"
            drafts[key] = (time.time()+900,note,doc.get('file_id'))
            return send(uid,'',[(tr('Сохранить лично','Save privately','仅自己保存'),key)],back)
    if action=='search':
        searches[uid]=(time.time()+300,None)
        return screen(back)
    if action.startswith('file:'):
        parts = action.split(':')
        note = next((n for n in notes if str(n['id'])==parts[1]),None)
        if len(parts)!=3 or not note or not note['filename'] or note['revision'][:24]!=parts[2]:
            return send(uid,tr('Файл недоступен или изменился','File unavailable or changed','文件已更改或不可用'),back)
        try:
            execute(uid,Action(op='chat_file',id=note['id'],revision=note['revision']))
        except HTTPException as error:
            if error.status_code==502:
                return send(uid,tr('Ошибка отправки. Попробуйте снова.','Delivery failed. Try again.','发送失败，请重试。'),back)
            return send(uid,tr('Файл недоступен','File unavailable','文件不可用'),back)
        return
    if action.startswith(('note:','star:','unstar:')):
        command, _, target = action.partition(':')
        raw_id, _, origin = target.partition(':')
        if not valid_route(origin):
            origin = ''
            target = raw_id
        for note in notes:
            if str(note['id'])!=raw_id:
                continue
            if command=='note':
                history=recent.get(uid,[])
                recent[uid]=[note['id']]+[i for i in history if i!=note['id']][:19]
            else:
                execute(uid,Action(op=command,id=note['id']))
                note['star']=command=='star'
            mark = (tr('Убрать из избранного','Unsave','取消收藏'),'unstar:') if note['star'] else (
                tr('В избранное','Save','收藏'),'star:')
            buttons = [[(note['title'][:45],f'web?note={raw_id}')]]
            if note['filename']:
                buttons.append([(tr('Просмотр','Preview','预览'),f'web?note={raw_id}&preview=1'),
                                (tr('Получить файл','Get file','获取文件'),f"file:{raw_id}:{note['revision'][:24]}")])
            nav = [(tr('Назад','Back','返回'),origin),*back] if origin else back
            return screen(*buttons,[(mark[0],mark[1]+target)],nav)
        return send(uid,tr('Материал недоступен','Item unavailable','内容不可用'),back)
    if action=='profile':
        copy = (tr('Скопировать ID','Copy ID','复制 ID'),'copy_id')
        return screen([favorites,files],[copy],[(tr('Обзор','Browse','浏览'),'browse')],back)
    if action=='clear_recent':
        recent.pop(uid,None)
        action='browse'
    if action=='browse':
        return screen(*[[(MENU_LABELS[k][lang],k) for k in pair] for pair in (
            ('categories','tags'),('files','formats'),('recent','updated'),('list','search'))],back)
    if text.startswith('/find '):
        action='results'
        searches[uid]=(time.time()+300,text[6:].strip())
    if valid_route(action):
        parts=action.split(':')
        mode=parts[0]
        page=int(parts[1]) if len(parts)>1 else 0
        order=parts[2] if len(parts)>2 else '0'
        group=parts[3] if len(parts)>3 else ''
        def route(page=0, sort=order, key=group):
            return f'{mode}:{page}:{sort}:{key}'.rstrip(':')
        browse=(tr('Обзор','Browse','浏览'),'browse')
        clear=(tr('Очистить недавние','Clear recent','清除最近浏览'),'clear_recent')
        matches=notes
        if mode in GROUPS:
            if not group:
                labels=sorted({value for n in notes for value in groups(n,mode)},key=str.casefold)
                rows=[[(label[:45],route(key=group_key(label)))] for label in labels]
                return screen(*paginate(rows,page,route,tr),[browse,*back])
            matches=[n for n in notes if any(group_key(v)==group for v in groups(n,mode))]
        elif mode=='recent':
            visible={n['id']:n for n in notes}
            matches=[visible[i] for i in recent.get(uid,[]) if i in visible]
        elif mode=='updated':
            matches=sorted(notes,key=lambda n:n['updated'],reverse=True)
        elif mode=='results':
            expiry,query=searches.get(uid,(0,None))
            if expiry<time.time() or not query:
                return screen([search],back)
            terms=query.casefold().split()
            matches=[]
            for note in notes:
                fields=[note['title'],note['category'],note['body'],note['filename'],*note['tags']]
                combined=' '.join(fields).casefold()
                if all(word in combined for word in terms):
                    matches.append(note)
        elif mode in ('files','stars','pins'):
            field={'files':'filename','stars':'star','pins':'pinned'}[mode]
            matches=[n for n in notes if n[field]]
        if not matches:
            if mode=='results':
                return screen([search],back)
            if mode in ('stars','pins'):
                return screen([catalog],back)
            if mode in GROUPS or mode=='recent':
                return screen([browse],back)
            if uid==OWNER:
                return screen([(tr('＋ Добавить','＋ Add','＋ 添加'),'add')],back)
            return screen([catalog],back) if mode=='files' else screen(back)
        by_file=mode in ('files','formats')
        field='filename' if by_file else 'title'
        if order=='1':
            matches.sort(key=lambda n:n[field].casefold())
        elif order=='2':
            matches.sort(key=lambda n:n['size'],reverse=True)
        page=min(page,(len(matches)-1)//8)
        origin=route(page)
        rows=[[(('★ ' if n['star'] else '')+n[field][:45],f"note:{n['id']}:{origin}")] for n in matches]
        buttons=paginate(rows,page,route,tr)
        if len(matches)>1 and mode!='recent':
            options=[tr('По дате','By date','按日期'),tr('По имени','By name','按名称')]
            if by_file:
                options.append(tr('По размеру','By size','按大小'))
            buttons.append([(label,route(sort=str(i))) for i,label in enumerate(options) if str(i)!=order])
        if mode=='recent':
            buttons.append([clear])
        if mode in GROUPS:
            buttons.append([(MENU_LABELS[mode][lang],mode),*back])
        elif mode=='results':
            buttons.append([search,*back])
        else:
            buttons.append([browse,*back])
        return screen(*buttons)
    send_menu(uid,user,lang,access,notes,replace=msg if cb else None)


GROUPS = ('categories','tags','formats')
MODES = (*GROUPS,'list','stars','pins','results','files','recent','updated')


def valid_route(value):
    parts=value.split(':')
    return (parts[0] in MODES and len(parts)<=4 and
            (len(parts)<2 or (parts[1].isascii() and parts[1].isdigit() and len(parts[1])<=6)) and
            (len(parts)<3 or parts[2] in ('0','1','2')) and
            (len(parts)<4 or (parts[0] in GROUPS and len(parts[3])==12 and parts[3].isalnum() and parts[3].isascii())))


def groups(note,mode):
    if mode=='tags':
        return note['tags']
    if mode=='categories':
        return [note['category']]
    filename=note['filename']
    if not filename:
        return []
    stem,_,ext=filename.rpartition('.')
    return ['.'+ext.casefold() if stem and ext else '—']


def group_key(label):
    return hashlib.sha256(label.encode()).hexdigest()[:12]


def paginate(rows,page,route,tr):
    page=min(page,max(0,(len(rows)-1)//8))
    result=rows[page*8:page*8+8]
    nav=[]
    if page:
        nav.append((tr('Предыдущая','Previous','上一页'),route(page-1)))
    if page*8+8<len(rows):
        nav.append((tr('Следующая','Next','下一页'),route(page+1)))
    if nav:
        result.append(nav)
    return result


if __name__=='__main__':
    offset = 0
    ready = False
    while True:
        try:
            if not ready:
                username = telegram('getMe')['username']
                with database() as db:
                    db.execute("INSERT OR REPLACE INTO settings VALUES('bot',?)",(username,))
                ready = True
            for cache in (searches,drafts):
                for key,item in list(cache.items()):
                    if item[0]<time.time():
                        cache.pop(key)
            for update in telegram('getUpdates',offset=offset,timeout=30,allowed_updates=['message','callback_query']):
                try:
                    handle(update)
                except Exception as error:
                    print('Update failed:',type(error).__name__,flush=True)
                offset = update['update_id']+1
        except Exception as error:
            print('Polling failed:',type(error).__name__,flush=True)
            time.sleep(5)
