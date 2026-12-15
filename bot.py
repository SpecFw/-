import os
import time
import base64
import json

import httpx
from fastapi import HTTPException
from server import TOKEN, OWNER, Action, execute, database, role, redeem, audit, menu_for, requests_open

client = httpx.Client(timeout=45)
url = 'https://' + os.environ['DOMAIN']
drafts = {}
searches = {}


def telegram(method, **payload):
    result = client.post(f'https://api.telegram.org/bot{TOKEN}/{method}',json=payload).json()
    if not result.get('ok'):
        raise RuntimeError(method)
    return result['result']


def send(uid, text, *rows, cover="", silent=False):
    keyboard = []
    for row in rows:
        buttons = []
        for label, action in row:
            target = dict(web_app=dict(url=url+action[3:])) if action.startswith('web') else dict(callback_data=action)
            buttons.append(dict(text=label,**target))
        keyboard.append(buttons)
    markup = dict(inline_keyboard=keyboard)
    if cover:
        response = client.post(f'https://api.telegram.org/bot{TOKEN}/sendPhoto',
            data=dict(chat_id=uid,caption=text,reply_markup=json.dumps(markup),
                      protect_content='true',disable_notification=str(silent).lower()),
            files={'photo':('cover.jpg',base64.b64decode(cover),'image/jpeg')})
        if response.json().get('ok'):
            return
    telegram('sendMessage',chat_id=uid,text=text,reply_markup=markup,disable_notification=silent,
             link_preview_options={'is_disabled':True},protect_content=True)


def send_menu(uid, user, lang, access, notes):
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
            rows.append([(label,action)])
        else:
            pair.append((label,action))
            if len(pair)==menu.columns:
                rows.append(pair)
                pair = []
    if pair:
        rows.append(pair)
    send(uid,text[:1024],*rows,cover=menu.cover,silent=menu.silent)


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
    back = [(tr('‹ Меню','‹ Menu','‹ 菜单'),'home')]
    web = [(tr('Открыть базу ↗','Open library ↗','打开知识库 ↗'),'web')]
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
        send(OWNER,f'Заявка · {name}\nID {uid}',[('Заявки / Requests / 申请','admin')])
        access='pending'
    if access in ('guest','pending'):
        return send_menu(uid,user,lang,access,[])
    if access=='blocked':
        return send(uid,tr('Доступ закрыт','Access denied','禁止访问'))
    if action in ('home','add') or text=='/start':
        searches.pop(uid,None)
    expiry,query = searches.get(uid,(0,None))
    if expiry>time.time() and query is None and text.strip() and not text.startswith('/'):
        text='/find '+text.strip()
    state = execute(uid,Action())
    notes = state['notes']
    if uid==OWNER:
        if action=='admin':
            rows = [[(f'{name[:24]} · {i}',f'user:{i}')] for i,name,r in state['users'] if r=='pending']
            admin = [(tr('Управление ↗','Manage ↗','管理 ↗'),'web?admin=1')]
            design = [(tr('Редактор бота ↗','Bot editor ↗','机器人编辑器 ↗'),'web?admin=design')]
            invitations = [(tr('Приглашения ↗','Invitations ↗','邀请 ↗'),'web?admin=invites')]
            return send(uid,tr('Заявки','Requests','申请')+f' · {len(rows)}',*rows[:15],design,invitations,[(tr('Бэкапы ↗','Backups ↗','备份 ↗'),'web?admin=backups')],admin,back)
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
            return send(uid,tr('Отправьте или перешлите текст, фото или файл до 10 МБ.',
                               'Send or forward text, a photo or a file up to 10 MB.',
                               '请发送或转发文字、照片或文件（最多 10 MB）。'),back)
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
            return send(uid,tr('Сохранено · Только я','Saved · Only me','已保存 · 仅自己'),
                        [(web[0][0],f'web?note={saved}')],back)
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
            return send(uid,note.title,[(tr('Сохранить лично','Save privately','仅自己保存'),key)],back)
    if action=='search':
        searches[uid]=(time.time()+300,None)
        return send(uid,tr('Напишите, что найти.','What are you looking for?','请输入搜索内容。'),back)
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
        command, raw_id = action.split(':')
        for note in notes:
            if str(note['id'])!=raw_id:
                continue
            if command!='note':
                execute(uid,Action(op=command,id=note['id']))
                note['star']=command=='star'
            mark = (tr('Убрать из избранного','Unsave','取消收藏'),'unstar:') if note['star'] else (
                tr('В избранное','Save','收藏'),'star:')
            title = note['title']+'\n'+note['category']
            if note['tags']:
                title += '\n'+'  '.join('#'+tag for tag in note['tags'])
            buttons = [[(web[0][0],f'web?note={raw_id}')]]
            if note['filename']:
                title += '\n📎 '+note['filename']
                buttons.append([(tr('Просмотр ↗','Preview ↗','预览 ↗'),f'web?note={raw_id}&preview=1'),
                                (tr('Получить файл','Get file','获取文件'),f"file:{raw_id}:{note['revision'][:24]}")])
            return send(uid,title,*buttons,[(mark[0],mark[1]+raw_id)],back)
        return send(uid,tr('Материал недоступен','Item unavailable','内容不可用'),back)
    if action.split(':')[0] in ('list','stars','pins','results') or text.startswith('/find '):
        mode, _, number = action.partition(':')
        page = int(number or 0)
        terms = []
        if text.startswith('/find '):
            mode='results'
            searches[uid]=(time.time()+300,text[6:].strip())
        if mode=='results':
            expiry,query=searches.get(uid,(0,None))
            if expiry<time.time() or not query:
                return send(uid,tr('Повторите поиск','Search again','请重新搜索'),back)
            terms=query.casefold().split()
        matches=[]
        for note in notes:
            if (mode=='stars' and not note['star']) or (mode=='pins' and not note['pinned']):
                continue
            fields=[note['title'],note['category'],note['body'],note['filename'],*note['tags']]
            combined=' '.join(fields).casefold()
            if all(word in combined for word in terms):
                matches.append(note)
        pages=max(1,(len(matches)+7)//8)
        page=min(max(0,page),pages-1)
        rows=[[(('★ ' if n['star'] else '')+n['title'][:45],f"note:{n['id']}")]
              for n in matches[page*8:page*8+8]]
        arrows=[]
        if page>0:
            arrows.append(('‹',f'{mode}:{page-1}'))
        if page+1<pages:
            arrows.append(('›',f'{mode}:{page+1}'))
        if arrows:
            rows.append(arrows)
        counter = f' · {len(matches)}'
        if pages>1:
            counter += f'   /   {page+1} из {pages}' if lang==0 else f'   ·   {page+1}/{pages}'
        return send(uid,tr('Материалов','Items','条目')+counter,*rows,web,back)
    if action=='profile':
        return send(uid,f'?  ·  {access}\nID {uid}',web,back)
    send_menu(uid,user,lang,access,notes)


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
