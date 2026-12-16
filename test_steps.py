"""Run directly with Python. No live database or Telegram connection is used."""
import os
import tempfile
import unittest
from unittest.mock import patch


def setUpModule():
    global server
    folder=tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(folder.cleanup)
    env=patch.dict(os.environ, DB=folder.name+'/vault.db',BACKUP_DIR=folder.name+'/backups',
                   OWNER_ID='11',BOT_TOKEN='test',DATA_KEY=os.urandom(32).hex())
    env.start()
    unittest.addModuleCleanup(env.stop)
    import server
    with server.database() as db:
        db.execute("INSERT INTO users VALUES (22,'Reader','reader')")


class Checklists(unittest.TestCase):
    def act(self,op,uid=11,**opts):
        return server.execute(uid,server.Action(op=op,**opts))

    def setUp(self):
        result=self.act('add',title='Guide',category='Docs',private=False,
                        body='Intro\n☐ First\n- [ ] Second\n☐ First\n```\n☐ Code\n```\n☐ ')
        self.nid=result['saved']
        self.rev=self.note()['revision']

    def note(self,uid=11):
        return next(n for n in self.act('list',uid)['notes'] if n['id']==self.nid)

    def update(self,line,value='check',uid=22):
        return self.act('steps',uid,id=self.nid,line=line,value=value,revision=self.rev)['done']

    def test_isolation_and_reset(self):
        self.assertEqual(self.note()['steps']['lines'],[1,2,3])
        self.assertEqual(self.update(1),[1])
        self.assertEqual(self.update(3),[1,3])
        self.assertEqual(self.update(3),[1,3])
        self.assertEqual(self.update(1,'uncheck'),[3])
        self.assertEqual(self.note()['steps']['done'],[])
        self.assertEqual(self.note(22)['revision'],self.rev)
        self.assertEqual(self.update(2,uid=11),[2])
        self.assertEqual(self.update(-1,'reset'),[])
        self.assertEqual(self.note()['steps']['done'],[2])

    def test_edit_and_access(self):
        self.update(1)
        self.update(2)
        self.act('edit',id=self.nid,title='New',category='Docs',body='- [ ] Updated\n☐ First',private=False)
        self.assertEqual(self.note(22)['steps'],dict(lines=[0,1],done=[1]))
        with self.assertRaises(server.HTTPException) as stale:
            self.update(0)
        self.assertEqual(stale.exception.status_code,409)
        self.act('edit',id=self.nid,title='Private',category='Docs',body='☐ First')
        self.rev=self.note()['revision']
        with self.assertRaises(server.HTTPException) as denied:
            self.update(0)
        self.assertEqual(denied.exception.status_code,403)

    def test_validation_and_cleanup(self):
        for line in (0,5,7,999):
            with self.assertRaises(server.HTTPException) as bad:
                self.update(line)
            self.assertEqual(bad.exception.status_code,422)
        self.update(2)
        snap=self.act('backup')['backups'][0]
        self.act('verify',value=snap['name'])
        self.act('delete',id=self.nid)
        with self.assertRaises(server.HTTPException):
            self.update(2)
        self.act('restore',id=self.nid)
        self.assertEqual(self.note(22)['steps']['done'],[2])
        self.act('delete',id=self.nid)
        self.act('purge',id=self.nid)
        with server.database() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM progress WHERE nid=?',(self.nid,)).fetchone())


if __name__=='__main__':
    unittest.main()
