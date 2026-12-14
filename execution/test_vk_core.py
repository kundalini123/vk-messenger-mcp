"""Offline behavior checks. No process may launch the real account bridge."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import vk_core as v


class Offline(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.calls=[]
        self.patches=[patch.object(v,'DATA',self.root/'vk'),patch.object(v,'_bridge',self.fake),
                      patch('subprocess.run',side_effect=AssertionError('live operation'))]
        for ctx in self.patches:
            ctx.start()
            self.addCleanup(ctx.stop)

    def fake(self,mode='rpc',**data):
        if mode=='status': return {'owner':42,'signed_in':True}
        if data['op']=='one':
            return {'data':{'items':[{'peer_id':data['peer'],'conversation_message_id':data['message']}]}}
        if data['op']=='send':
            self.calls.append(data)
            if data['text']=='timeout': raise v.VkError('offline')
            return {'id':111}
        raise AssertionError('unexpected operation')

    def test_probe_uses_only_selected_peer(self):
        with patch.object(v, '_bridge', return_value={'ok': True}) as bridge:
            self.assertTrue(v.call('probe', peer=42)['ok'])
            for peer in (None, 0, False, '42', 2**31):
                with self.assertRaises(v.VkError):
                    v.call('probe', peer=peer)
            bridge.assert_called_once_with('probe', peer=42)

    def test_delivery_idempotence(self):
        f=self.root/'образец.txt'
        f.write_text('один')
        opts=dict(peer=123,text='one',files=[str(f)],request_id='same')
        self.assertFalse(v.call("send",**opts)['duplicate'])
        self.assertTrue(v.call("send",**opts)['duplicate'])
        f.write_text('два')
        with self.assertRaises(v.VkError): v.call("send",**opts)
        with self.assertRaises(v.VkError): v.call('send',peer=888,text='one',request_id='same')
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0]['owner'],42)
        self.assertTrue(self.calls[0]['dedupe']>0)

    def test_uncertain_delivery_no_retry(self):
        for _ in range(2):
            with self.assertRaises(v.VkError): v.call('send',peer=42,text='timeout',request_id='u1')
        self.assertEqual(len(self.calls),1)
        with self.assertRaisesRegex(v.VkError,r'request_id=[a-f0-9]{32}'):
            v.call('send',peer=42,text='timeout')

    def test_reply_and_forward(self):
        v.call('send',peer=24,text='ok',reply=15)
        self.assertEqual(self.calls[-1]['reply'],15)
        v.call('forward',source=24,peer=77,ids=[15,16])
        self.assertEqual(self.calls[-1]['source'],24)
        self.assertEqual(self.calls[-1]['ids_input'],[15,16])
        self.assertEqual(self.calls[-1]['peer'],77)
        with patch.object(v,'_read',return_value={'items':[{'peer_id':99,'conversation_message_id':15}]}):
            with self.assertRaises(v.VkError): v.call('send',peer=24,text='wrong',reply=15)
        self.assertEqual(len(self.calls),2)

    def test_input_guards(self):
        for args in [dict(peer=2,text=''),dict(peer=0,text='x'),dict(peer=False,text='x'),
                     dict(peer=2,text='x',files=['/no/such/file.txt'])]:
            with self.assertRaises(v.VkError): v.call('send',**args)
        self.assertEqual(self.calls,[])

    def test_remote_input(self):
        for url in ['https://vk.ru.example.org/','https://vk.ru@evil.invalid/','file:///etc/hosts',
                    'https://127.0.0.1/','http://vk.ru/', 'https://example.test/']:
            with self.assertRaises(v.VkError): v._download_url(url)
        self.assertTrue(v._download_url('https://a.vkuserphoto.ru/a'))
        msg=v._message(dict(peer_id=7,date=12345,conversation_message_id=19,
            attachments=[{'type':'doc','doc':{'id':11,'title':'a','url':'private','access_key':'secret'}}],
            text='https://vk.me/join/secret'),7,{})
        self.assertNotIn('secret',json.dumps(msg))
        self.assertNotIn('private',json.dumps(msg))
        self.assertEqual(msg['attachments'][0]['ref'],'7:19:0:11')
        with self.assertRaises(v.VkError): v._message({'peer_id':8},7,{})

    def test_updates_pagination(self):
        data=[dict(cmid=n) for n in range(101,0,-1)]
        with patch.object(v,'_history',side_effect=lambda peer,lim,off:dict(items=data[off:off+lim],total=len(data))):
            a=v.call('updates',peer=1,after=25,limit=20)
            self.assertEqual([x['cmid'] for x in a['items']],list(range(26,46)))
            self.assertTrue(a['has_more'])
            b=v.call('updates',peer=1,after=a['next'],limit=100)
            self.assertEqual(b['items'][0]['cmid'],46)
            self.assertFalse(b['has_more'])


if __name__=='__main__': unittest.main()
