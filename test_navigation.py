"""Run directly against a temporary database, without a Telegram connection."""
import os
import tempfile
from unittest.mock import patch


def check():
    import bot
    import server
    def run(op, **kw):
        return server.execute(11,server.Action(op=op,**kw))

    with server.database() as db:
        db.execute("INSERT INTO users VALUES (22,'Test','reader')")
        old,_=server.resolve_menu(db,'reader')
        old.buttons=[b for b in old.buttons if b.action not in server.EXTRA_BUTTONS]
        for b in old.buttons:
            if b.action=='web':
                b.labels[0]='Моя база ↗'
        db.execute("INSERT INTO settings VALUES ('menu:reader',?)",(server.seal(old.model_dump_json().encode()),))
    menu=run('menu_get',value='reader')
    assert all(not b.visible for b in menu['menu'].buttons if b.action in server.EXTRA_BUTTONS)
    next(b for b in menu['menu'].buttons if b.action=='recent').visible=True
    run('menu_save',value='reader',menu=menu['menu'],revision=menu['revision'])
    run('add',title='Secret',category='Private',tags=['Hidden'])
    for i in range(10):
        run('add',title=f'Item {i}',category=f'Group {i}',tags=['Common'],private=False,
            filename=f'{i}.TXT',upload='YWJj' if i else 'YWJjZGVm')

    def click(action='',uid=22,lang='ru',photo=False):
        user=dict(id=uid,first_name='Test',language_code=lang)
        msg={'chat':dict(id=uid,type='private'),'from':user,'text':'/start'}
        event={'message':msg}
        if action:
            msg.update(message_id=7,text='\u2063')
            if photo:
                msg.pop('text')
                msg['photo']=[{'file_id':'existing-cover'}]
            event={'callback_query':{'message':msg,'from':user,'data':action,'id':'1'}}
        with patch.object(bot,'telegram') as api:
            bot.handle(event)
            call=api.call_args
            assert call.args[0]==('editMessageReplyMarkup' if action else 'sendMessage')
            if photo:
                assert call.kwargs['message_id']==7 and api.call_count==2
            assert call.kwargs.get('text','\u2063')=='\u2063'
            rows=call.kwargs['reply_markup']['inline_keyboard']
            assert '↗' not in str(rows)
            assert all(len(b.get('callback_data','').encode())<=64 for row in rows for b in row)
            return {b['text']:b.get('callback_data',b.get('web_app',{}).get('url')) for row in rows for b in row}

    assert {'Недавние','Моя база'}<=click().keys()
    assert 'Недавние' not in click(uid=11)
    assert 'Hidden' not in click('tags')
    assert 'Private' not in click('categories')
    assert 'Group 9' in click(click('categories')['Следующая'])
    assert 'Item 0' in click(click('categories')['Group 0'])
    assert 'Item 9' in click(click('tags')['Common'])
    files=click(click('formats')['.txt'])
    assert next(iter(click(files['По размеру'])))=='0.TXT'
    assert next(iter(click(files['По имени'])))=='0.TXT'
    for mode in ('list','files','updated'):
        second=click(click(mode)['Следующая'])
        card=click(next(iter(second.values())))
        assert card['Просмотр'].endswith('&preview=1')
        starred=click(card['В избранное'])
        assert 'Убрать из избранного' in starred
        assert 'Предыдущая' in click(starred['Назад'])
        click(starred['Убрать из избранного'])
    assert 'Item 1' in click('recent')
    assert 'Item 1' not in click('recent',uid=11)
    run('delete',id=3)
    assert 'Item 1' not in click('recent')
    for lang in ('ru','en','zh'):
        click('note:2',lang=lang)
        click('browse',lang=lang)
    click('clear_recent')
    assert 'Item 0' not in click('recent')
    current=run('menu_get',value='reader')
    current['menu'].cover='/9j/bW9ja//Z'
    run('menu_save',value='reader',menu=current['menu'],revision=current['revision'])
    with patch.object(bot.client,'post') as post:
        listing=click('list',photo=True)
        card=click(listing['Item 9'],photo=True)
        saved=click(card['В избранное'],photo=True)
        assert 'Item 9' in str(click(saved['Назад'],photo=True))
        assert 'Моя база' in click('home',photo=True)
        post.assert_not_called()
        post.return_value.json.return_value={'ok':True}
        bot.handle({'message':{'chat':dict(id=22,type='private'),'from':dict(id=22,first_name='Test'),
                               'text':'/find Item'}})
        post.assert_called_once()
        assert post.call_args.args[0].endswith('/sendPhoto')
        assert 'caption' not in post.call_args.kwargs['data']
    print('Navigation OK')


if __name__=='__main__':
    with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ,
            DB=folder+'/base.db',DOMAIN='example.org',BOT_TOKEN='test',
            OWNER_ID='11',DATA_KEY=os.urandom(32).hex()):
        check()
