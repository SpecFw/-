"""Run directly with Python in a fresh process. Only a temporary database is used."""
import base64
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
import sys
from unittest.mock import patch


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        with server.database() as db:
            db.execute("INSERT OR REPLACE INTO users VALUES (22,'Reader','reader')")
        self.note = self.act('add',title='Original',category='Inbox',private=False,
                             filename='file.txt',upload='YWJj')['notes'][0]

    def act(self, op, **options):
        return server.execute(11,server.Action(op=op,**options))

    def test_partial_restore_is_private(self):
        self.act('delete',id=self.note['id'])
        snap = self.act('backup')['backups'][0]
        self.act('purge',id=self.note['id'])
        inspection = self.act('verify',value=snap['name'])['inspection']
        self.assertTrue(any(item['deleted'] and item['id']==self.note['id'] for item in inspection['items']))
        result = self.act('extract',value=snap['name'],id=self.note['id'],revision=snap['sha256'])
        restored = result['saved']
        self.assertNotEqual(restored,self.note['id'])
        self.assertEqual(self.act('file',id=restored).body,b'abc')
        for action in (server.Action(op='file',id=restored),server.Action(op='verify',value=snap['name'])):
            with self.assertRaises(server.HTTPException) as error:
                server.execute(22,action)
            self.assertEqual(error.exception.status_code,403)

    def test_protection_and_tamper_detection(self):
        self.act('policy',policy={'manual':1})
        snap=self.act('backup')['backups'][0]
        self.act('protect',value=snap['name'])
        self.act('backup')
        path=backup.ROOT/snap['name']
        data=path.read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(),snap['sha256'])
        bad=bytearray(data)
        bad[-1]^=1
        with self.assertRaises(server.HTTPException) as error:
            self.act('import',upload=base64.b64encode(bad).decode())
        self.assertEqual(error.exception.status_code,422)
        self.assertEqual(path.read_bytes(),data)
        self.assertEqual(self.act('file',id=self.note['id']).body,b'abc')

    def test_chat_file_requires_current_access_and_version(self):
        action=server.Action(op='chat_file',id=self.note['id'],revision=self.note['revision'])
        with patch.object(server.httpx,'post') as post:
            post.return_value.json.return_value={'ok':True}
            server.execute(22,action)
            self.assertEqual(post.call_args.kwargs['data']['chat_id'],22)
            self.assertEqual(post.call_args.kwargs['files']['document'][:2],('file.txt',b'abc'))
            self.act('edit',id=action.id,category='Inbox',title='Updated',private=False)
            with self.assertRaises(server.HTTPException) as stale:
                server.execute(22,action)
            self.assertEqual(stale.exception.status_code,409)
            self.act('role',id=22,value='blocked')
            with self.assertRaises(server.HTTPException) as denied:
                server.execute(22,action)
            self.assertEqual(denied.exception.status_code,403)
            self.assertEqual(post.call_count,1)

    def test_stale_batch_is_atomic(self):
        other=self.act('add',title='Other',category='Inbox')['notes'][0]
        selection={self.note['id']:self.note['revision'],other['id']:'stale'}
        with self.assertRaises(server.HTTPException) as error:
            self.act('batch',selection=selection,value='trash')
        self.assertEqual(error.exception.status_code,409)
        self.assertEqual(self.act('file',id=self.note['id']).body,b'abc')


def setUpModule():
    global backup, server
    if 'server' in sys.modules or 'backup' in sys.modules:
        raise unittest.SkipTest('Run this test in an isolated Python process')
    temp=tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(temp.cleanup)
    folder=Path(temp.name)
    env=patch.dict(os.environ, DB=str(folder/'base.db'),BACKUP_DIR=str(folder/'backups'),
                   OWNER_ID='11',BOT_TOKEN='test',DATA_KEY=os.urandom(32).hex())
    env.start()
    unittest.addModuleCleanup(env.stop)
    import backup
    import server
    unittest.addModuleCleanup(sys.modules.pop,'backup')
    unittest.addModuleCleanup(sys.modules.pop,'server')


if __name__ == '__main__':
    unittest.main()
