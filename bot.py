import os
import time
import base64
import json

import httpx
from server import TOKEN, OWNER, Action, execute, database, role, redeem, audit, menu_for

client = httpx.Client(timeout=45)
url = 'https://' + os.environ['DOMAIN']
drafts = {}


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
        if access=='guest' and action=='request':
            db.execute("INSERT INTO users VALUES(?,?,'pending')",(uid,name))
            audit(db,uid,'request')
    if invited and access in ('guest','pending'):
        send(uid,tr('Приглашение недействительно','Invalid or expired invitation','邀请无效或已过期'))
    if access=='guest' and action=='request':
        send(OWNER,f'Заявка · {name}\nID {uid}',[('Заявки / Requests / 申请','admin')])
        access='pending'
    if access in ('guest','pending'):
        return send_menu(uid,user,lang,access,[])
    if access=='blocked':
        return send(uid,tr('Доступ закрыт','Access denied','禁止访问'))
    state = execute(uid,Action())
    notes = state['notes']
    if uid==OWNER:
        if action in ('home','add') or text=='/start':
            drafts.pop(uid,None)
        if action=='admin':
            rows = [[(f'{name[:24]} · {i}',f'user:{i}')] for i,name,r in state['users'] if r=='pending']
            admin = [(tr('Управление ↗','Manage ↗','管理 ↗'),'web?admin=1')]
            design = [(tr('Редактор бота ↗','Bot editor ↗','机器人编辑器 ↗'),'web?admin=design')]
            invitations = [(tr('Приглашения ↗','Invitations ↗','邀请 ↗'),'web?admin=invites')]
            return send(uid,tr('Заявки','Requests','申请')+f' · {len(rows)}',*rows[:15],design,invitations,admin,back)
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
            draft = drafts.get(uid)
            if draft and draft[0]==action and time.time()<draft[1]:
                execute(uid,draft[2])
                drafts.pop(uid)
                return send(uid,tr('Сохранено · Только я','Saved · Only me','已保存 · 仅自己'),web,back)
        if not cb and not text.startswith('/') and (text or msg.get('document') or msg.get('photo')):
            doc = msg.get('document') or msg.get('photo',[{}])[-1]
            body = text or msg.get('caption','')
            filename = doc.get('file_name','photo.jpg') if doc else ''
            upload = ''
            if doc:
                if doc.get('file_size',0)>10_000_000:
                    return send(uid,'Max 10 MB',back)
                path = telegram('getFile',file_id=doc['file_id'])['file_path']
                data = client.get(f'https://api.telegram.org/file/bot{TOKEN}/{path}').raise_for_status().content
                upload = base64.b64encode(data).decode()
            note = Action(op='add',title=(filename or body.strip().split('\n')[0])[:100],
                          category=tr('Входящие','Inbox','收件箱'),body=body,filename=filename,upload=upload)
            key = f"save:{msg['message_id']}"
            drafts[uid] = (key,time.time()+900,note)
            return send(uid,note.title,[(tr('Сохранить лично','Save privately','仅自己保存'),key)],back)
    if action=='search':
        return send(uid,tr('Отправьте /find и запрос','Send /find followed by a query','发送 /find 和关键词'),back)
    if action.startswith('note:'):
        for note in notes:
            if action==f"note:{note['id']}":
                return send(uid,note['title']+'\n'+note['category'],[(web[0][0],f"web?note={note['id']}")],back)
    if action in ('list','stars','pins') or text.startswith('/find '):
        q = text[6:].casefold()
        rows = [[(n['title'][:45],f"note:{n['id']}")] for n in notes if
                (action!='stars' or n['star']) and (action!='pins' or n['pinned'])
                and q in (n['title']+' '+n['body']).casefold()]
        return send(uid,tr('Материалов','Items','条目')+f' · {len(rows)}',*rows[:10],web,back)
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
            for update in telegram('getUpdates',offset=offset,timeout=30,allowed_updates=['message','callback_query']):
                try:
                    handle(update)
                except Exception as error:
                    print('Update failed:',type(error).__name__,flush=True)
                offset = update['update_id']+1
        except Exception as error:
            print('Polling failed:',type(error).__name__,flush=True)
            time.sleep(5)
