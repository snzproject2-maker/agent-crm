"""Регрессии путей проекта: версии, согласования, доступ и разделение чатов."""
import io
import unittest

import test_engineering_tasks as fixture


class ProjectSpace(unittest.TestCase):
    def setUp(self):
        env = fixture.EngineeringQueue()
        env.setUp()
        self.addCleanup(env.doCleanups)
        self.web = env.web
        self.crm = env.app
        self.pid = self.web.post('/api/projects', json={'name': 'Корпус 4'}).json['id']
        self.url = f'/api/projects/{self.pid}'

    def upload(self, **fields):
        response = self.web.post(self.url+'/files', data={
            'file': (io.BytesIO(b'%PDF-1.7\n'), 'plan.pdf'), 'section': 'АР', **fields})
        self.assertEqual(response.status_code, 201)
        return response.json['id']

    def test_revision_review_and_access(self):
        first = self.upload()
        second = self.upload(series=first)
        result = self.web.post(self.url+'/reviews', json=dict(
            kind='Замечание', recipient='КЖ', stage='Координация разделов',
            note='Проверить отметку', source=first, reference=second))
        self.assertEqual(result.status_code, 201)
        data = self.web.get(self.url).json
        self.assertEqual([f['revision'] for f in data['files']], [2, 1])
        review_url = self.url+'/reviews/'+str(data['reviews'][0]['id'])+'/resolve'
        self.assertEqual(self.web.post(review_url,json=dict(file=second,resolution='Сверено')).status_code,200)
        self.assertEqual(self.web.post(review_url,json=dict(file=first,resolution='Поздняя запись')).status_code,409)
        with self.web.session_transaction() as sess:
            sess['uid'] = self.crm.q1("SELECT id FROM users WHERE role='student'")['id']
        self.assertEqual(self.web.get(self.url).status_code,404)
        self.assertEqual(self.web.get(f'{self.url}/files/{first}/preview').status_code,404)

    def test_chat_scope(self):
        old = self.web.post('/api/chat/session', json={}).json['session']
        scoped = self.web.post('/api/chat/session', json={'project_id':self.pid}).json['session']
        self.assertNotEqual(old['id'],scoped['id'])
        self.assertEqual([r['id'] for r in self.web.get('/api/chat/sessions').json['sessions']], [old['id']])
        sessions = self.web.get(f'/api/chat/sessions?project_id={self.pid}').json['sessions']
        self.assertEqual([r['id'] for r in sessions], [scoped['id']])
