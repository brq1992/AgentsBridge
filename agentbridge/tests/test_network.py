import json
from pathlib import Path
import queue
import ssl
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from websockets.sync.client import connect
from bridge.hub import HubStore, create_tls, serve_hub
from bridge.network import RemoteAgent
from bridge.store import Store, uid


def until(predicate, seconds=12):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError('condition not reached before timeout')


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        create_tls(self.root,['127.0.0.1'])
        self.hub=HubStore(self.root/'hub.sqlite')
        self.server=None
        self.server_ready=threading.Event()
        def ready(server):
            self.server=server
            self.server_ready.set()
        self.hub_thread=threading.Thread(target=serve_hub,args=(self.hub,'127.0.0.1',0,
            self.root/'hub-cert.pem',self.root/'hub-key.pem',ready),daemon=True)
        self.hub_thread.start()
        self.assertTrue(self.server_ready.wait(5))
        self.url=f'wss://127.0.0.1:{self.server.socket.getsockname()[1]}'
        self.agents=[]
        self.threads=[]
        self.stops=[]
        self.delivered=queue.Queue()
        self.patch_prepare=patch('bridge.network.adapters.prepare',side_effect=lambda s,t:(s,t))
        self.patch_deliver=patch('bridge.network.adapters.deliver',side_effect=self.fake_native)
        self.patch_prepare.start()
        self.patch_deliver.start()

    def tearDown(self):
        for stop in self.stops:
            stop.set()
        for thread in self.threads:
            thread.join(12)
            self.assertFalse(thread.is_alive())
        self.server.shutdown()
        self.hub_thread.join(5)
        self.patch_prepare.stop()
        self.patch_deliver.stop()
        self.temp.cleanup()

    def fake_native(self,prepared):
        self.delivered.put(prepared)
        return {'transport':'test_double','meaning':'simulated_native_queue'}

    def agent(self,label,start=True):
        node=self.hub.add_node(label,['echo'])
        state=self.root/label
        state.mkdir()
        config=state/'network.json'
        config.write_text(json.dumps(node|{'hub_url':self.url,'hub_certificate':(self.root/'hub-cert.pem').read_text()}))
        store=Store(state/'ledger.sqlite')
        session=store.bind('codex',str(uuid.uuid4()),'echo','echo',{})
        stop=threading.Event()
        agent=RemoteAgent(store,state,config,stop,{'machine_id':str(uuid.uuid4()),'os_user_id':'test-user'})
        self.agents.append(agent)
        self.stops.append(stop)
        if start:
            self.start(agent)
        return agent,session

    def start(self,agent):
        for target in (agent.connection_loop,agent.delivery_loop):
            thread=threading.Thread(target=target,daemon=True)
            self.threads.append(thread)
            thread.start()

    def wait_directory(self,agent,count):
        until(lambda:agent.connected and len(agent.directory)==count)

    def test_two_agents_tls_roundtrip_both_directions(self):
        a,sa=self.agent('win-a')
        b,sb=self.agent('win-b')
        self.wait_directory(a,2)
        for source,s,receiver,r in ((a,sa,b,sb),(b,sb,a,sa)):
            m=source.forward('/send',{'actor':s['id'],'to':receiver.label+'/echo','body':'中文跨节点 echo','message_id':uid()})
            self.assertEqual(m['delivery'],'accepted')
            delivered=self.delivered.get(timeout=6)
            self.assertEqual(delivered[0]['id'],r['id'])
            claim=receiver.forward('/ack',{'actor':r['id'],'message_id':m['id']})
            self.assertTrue(claim['should_execute'])
            reply=receiver.forward('/reply',{'actor':r['id'],'message_id':m['id'],'body':claim['body']})
            delivered=self.delivered.get(timeout=6)
            self.assertEqual(delivered[0]['id'],s['id'])
            received=source.forward('/ack',{'actor':s['id'],'message_id':reply['id']})
            self.assertFalse(received['should_execute'])
            self.assertEqual(self.hub.status(m['id'])[0]['reply_delivery'],'received')
        self.assertTrue(self.delivered.empty())

    def join_rooms(self,agent,session):
        agent.store.bind('codex',session['native_id'],'echo','echo',{},room_mode='auto')
        until(lambda:any(s['alias']==agent.label+'/echo' and s['room_mode']=='auto' for s in self.hub.sessions()))

    def test_room_post_is_delivered_once_auto_acked_and_answerable(self):
        a,sa=self.agent('win-a')
        b,sb=self.agent('win-b')
        self.wait_directory(a,2)
        self.join_rooms(a,sa)
        self.join_rooms(b,sb)
        first=a.forward('/post',{'actor':sa['id'],'to':'win-b/echo','body':'房间你好','origin':'human'})
        self.assertEqual(first['delivery'],'accepted')
        delivered=self.delivered.get(timeout=6)
        self.assertEqual(delivered[0]['id'],sb['id'])
        self.assertIn('reply=yes',delivered[1])
        self.assertIn('房间你好',delivered[1])
        copy=first['delivered_to'][0]['message_id']
        until(lambda:self.hub.status(copy)[0]['delivery']=='received')
        status=a.forward('/status',{'actor':sa['id'],'message_id':first['id']})
        self.assertEqual((status['kind'],status['delivery'],status['result']['seq']),('post','accepted',1))
        rooms=b.forward('/rooms',{'actor':sb['id']})
        self.assertEqual([r['room'] for r in rooms],[first['room']])
        answer=b.forward('/post',{'actor':sb['id'],'room':first['room'],'body':'收到'})
        delivered=self.delivered.get(timeout=6)
        self.assertEqual(delivered[0]['id'],sa['id'])
        self.assertIn('#2 from=win-b/echo',delivered[1])
        until(lambda:self.hub.status(answer['delivered_to'][0]['message_id'])[0]['delivery']=='received')
        with a.store.connect() as c:
            job=dict(c.execute('SELECT state,auto_ack FROM net_jobs WHERE id=?',(answer['delivered_to'][0]['message_id'],)).fetchone())
        self.assertEqual(job,{'state':'received','auto_ack':'agent_received'})

    def test_binding_that_did_not_opt_in_receives_no_posts(self):
        a,sa=self.agent('win-a')
        b,sb=self.agent('win-b')
        self.wait_directory(a,2)
        self.join_rooms(a,sa)
        with self.assertRaises(Exception) as caught:
            a.forward('/post',{'actor':sa['id'],'to':'win-b/echo','body':'hi','origin':'human'})
        self.assertIn('rooms_off',str(caught.exception))

    def test_large_room_history_never_cuts_the_agent_off(self):
        from bridge import rooms
        a,sa=self.agent('win-a')
        b,sb=self.agent('win-b')
        self.wait_directory(a,2)
        self.join_rooms(a,sa)
        self.join_rooms(b,sb)
        room=a.forward('/post',{'actor':sa['id'],'to':'win-b/echo','body':'start','origin':'human'})['room']
        with patch.object(rooms,'RATE_PER_MINUTE',1000):
            for i in range(40):
                self.hub.rpc(a.node_id,uid('rpc'),'post',{'actor':a.node_id+':'+sa['id'],'generation':sa['generation'],
                             'room':room,'body':'长'*8000,'message_id':uid('p'),'origin':'human'})
        history=b.forward('/room_history',{'actor':sb['id'],'room':room,'last':50})
        self.assertTrue(history['truncated'])
        self.assertTrue(b.connected)
        original=self.hub.rpc
        def huge(node,rid,op,args):
            return {'blob':'x'*2000000} if op=='rooms' else original(node,rid,op,args)
        with patch.object(self.hub,'rpc',huge):
            with self.assertRaises(Exception) as caught:
                b.forward('/rooms',{'actor':sb['id']})
        self.assertIn('response_too_large',str(caught.exception))
        until(lambda:b.connected)
        sent=b.forward('/send',{'actor':sb['id'],'to':'win-a/echo','body':'still connected','message_id':uid()})
        self.assertEqual(sent['delivery'],'accepted')

    def test_snapshot_stays_within_the_hub_limit_disabled_first(self):
        a,sa=self.agent('win-a',start=False)
        for i in range(140):
            other=a.store.bind('codex',str(uuid.uuid4()),f'old{i}','echo',{})
            a.store.unbind(other['id'])
        moved=a.store.bind('codex',str(uuid.uuid4()),'old5','echo',{})       # reuses a retired name
        snapshot=a._snapshot()
        self.assertEqual(len(snapshot),128)
        enabled=[s['alias'] for s in snapshot if s['enabled']]
        self.assertEqual(sorted(enabled),['echo','old5'])
        self.assertTrue(all(not s['enabled'] for s in snapshot[:126]))          # disabled entries come first
        self.assertIn('old5.old.',' '.join(s['alias'] for s in snapshot[:126]))   # the retired holder is kept
        self.assertEqual(moved['alias'],'old5')

    def test_reused_name_registers_on_a_hub_that_writes_entries_in_order(self):
        a,sa=self.agent('win-a',start=False)
        x=a.store.bind('codex',str(uuid.uuid4()),'claude','echo',{})
        hub={}                                       # alias -> session, as a 318ac79 Hub keeps it (UNIQUE alias)
        def register(snapshot):
            for e in snapshot:
                key=e['tool']+':'+e['native_id']
                owner=next((k for k,v in hub.items() if v==e['alias'] and k!=key),None)
                if owner:
                    raise AssertionError('UNIQUE constraint failed: sessions.alias')
                hub[key]=e['alias']
        register(a._snapshot())
        a.store.bind('codex',str(uuid.uuid4()),'claude','echo',{},release=(x['id'],x['generation']))
        register(a._snapshot())

    def test_post_blocked_by_rooms_off_is_never_retried(self):
        a,sa=self.agent('win-a',start=False)
        a.store.bind('codex',sa['native_id'],'echo','echo',{},room_mode='off')
        with a.store.connect() as c:
            for mid,kind in (('m_post','post'),('m_request','request')):
                envelope={'id':mid,'kind':kind,'receiver':a.node_id+':'+sa['id'],'receiver_gen':sa['generation'],
                          'project':'echo','expires':time.time()+3600,'body':'x'}
                c.execute("INSERT INTO net_jobs(id,envelope,state,sequence) VALUES(?,?,'blocked',1)",(mid,json.dumps(envelope)))
                a._enqueue(c,'report',{'message_id':mid,'sequence':1,'phase':'blocked','error':None,'detail':None})
        self.assertEqual(a.retry_preflight(sa['id']),['m_request'])

    def test_rooms_off_block_stays_final_after_switching_back(self):
        a,sa=self.agent('win-a',start=False)
        a.store.bind('codex',sa['native_id'],'echo','echo',{},room_mode='auto')
        with a.store.connect() as c:
            envelope={'id':'m_post','kind':'post','receiver':a.node_id+':'+sa['id'],'receiver_gen':sa['generation'],
                      'project':'echo','expires':time.time()+3600,'body':'x'}
            c.execute("INSERT INTO net_jobs(id,envelope,state,sequence,error) VALUES(?,?,'blocked',1,?)",
                      ('m_post',json.dumps(envelope),json.dumps({'reason':'rooms_off'})))
            a._enqueue(c,'report',{'message_id':'m_post','sequence':1,'phase':'blocked','error':None,'detail':None})
        self.assertEqual(a.retry_preflight(sa['id']),[])

    def test_renotify_skips_only_room_posts(self):
        a,sa=self.agent('win-a',start=False)
        old=time.time()-3600
        with a.store.connect() as c:
            for mid,kind in (('m_reply','reply'),('m_post','post')):
                envelope={'id':mid,'kind':kind,'receiver':a.node_id+':'+sa['id'],'receiver_gen':sa['generation'],
                          'project':'echo','expires':time.time()+3600,'body':'x'}
                c.execute("INSERT INTO net_jobs(id,envelope,state,notified_at,auto_ack) VALUES(?,?,'submitted',?,?)",
                          (mid,json.dumps(envelope),old,'failed:hub error' if kind=='reply' else 'queued'))
        self.assertEqual([u['message_id'] for u in a.unclaimed()],['m_reply'])

    def test_offline_outbox_is_persistent_and_reconnects(self):
        a,sa=self.agent('win-a',start=False)
        b,sb=self.agent('win-b')
        self.wait_directory(b,1)
        mid=uid()
        pending=a.forward('/send',{'actor':sa['id'],'to':'win-b/echo','body':'buffered','message_id':mid})
        self.assertEqual(pending['delivery'],'local_pending')
        self.assertEqual(self.hub.status(mid),[])
        self.assertFalse(a.forward('/ack',{'actor':sa['id'],'message_id':mid})['should_execute'])
        recovered=RemoteAgent(a.store,a.state,a.state/'network.json',a.stop,a.identity)
        self.start(recovered)
        self.delivered.get(timeout=10)
        self.assertEqual(self.hub.status(mid)[0]['body'],'buffered')
        until(lambda:recovered.status()['pending_operations']==0)

    def test_retry_same_rpc_after_lost_ack_response(self):
        a,sa=self.agent('win-a')
        b,sb=self.agent('win-b')
        self.wait_directory(a,2)
        m=a.forward('/send',{'actor':sa['id'],'to':'win-b/echo','body':'once','message_id':uid()})
        self.delivered.get(timeout=6)
        original=b._exchange
        dropped=[False]
        def drop_once(ws,op,args,rid=None):
            result=original(ws,op,args,rid)
            if op=='ack' and not dropped[0]:
                dropped[0]=True
                raise OSError('test: response lost after Hub commit')
            return result
        b._exchange=drop_once
        result=b.forward('/ack',{'actor':sb['id'],'message_id':m['id']})
        self.assertTrue(result['should_execute'])
        self.assertTrue(dropped[0])
        self.assertFalse(b.forward('/ack',{'actor':sb['id'],'message_id':m['id']})['should_execute'])
        self.assertTrue(self.delivered.empty())

    def test_restart_submission_intent_never_reinjects(self):
        a,sa=self.agent('win-a',start=False)
        mid=uid()
        with a.store.connect() as c:
            c.execute("INSERT INTO net_jobs(id,envelope,state) VALUES(?,?,'submitting')",(mid,'{}'))
        recovered=RemoteAgent(a.store,a.state,a.state/'network.json',a.stop,a.identity)
        self.assertEqual(recovered.status()['jobs'][0]['state'],'delivery_uncertain')
        self.assertEqual(recovered.status()['pending_operations'],1)

    def test_tls_rejects_untrusted_certificate(self):
        with self.assertRaises(ssl.SSLCertVerificationError):
            connect(self.url,ssl=ssl.create_default_context(),proxy=None,open_timeout=3)

    def test_revocation_rejects_existing_websocket(self):
        node=self.hub.add_node('revoked',['echo'])
        context=ssl.create_default_context(cafile=str(self.root/'hub-cert.pem'))
        with connect(self.url,ssl=context,proxy=None) as ws:
            ws.send(json.dumps({'token':node['token'],'machine_id':str(uuid.uuid4()),'os_user_id':'test-user'}))
            self.assertTrue(json.loads(ws.recv())['ok'])
            self.hub.revoke(node['node_id'])
            ws.send(json.dumps({'id':uid('rpc'),'op':'directory','args':{}}))
            self.assertFalse(json.loads(ws.recv())['ok'])

    def test_enrollment_over_tls_without_node_secret_in_bundle(self):
        node=self.hub.add_node('joining',['echo'])
        code=self.hub.invite(node['node_id'],'127.0.0.1')
        context=ssl.create_default_context(cafile=str(self.root/'hub-cert.pem'))
        with connect(self.url,ssl=context,proxy=None) as ws:
            ws.send(json.dumps({'op':'enroll','code':code,'machine_id':str(uuid.uuid4()),'os_user_id':'user'}))
            response=json.loads(ws.recv())
            self.assertTrue(response['ok'])
            self.assertNotEqual(response['enrollment']['token'],node['token'])

    def test_hub_restart_reconnects_without_duplicate_native_delivery(self):
        a,sa=self.agent('win-a')
        b,sb=self.agent('win-b')
        self.wait_directory(a,2)
        m=a.forward('/send',{'actor':sa['id'],'to':'win-b/echo','body':'persisted','message_id':uid()})
        self.delivered.get(timeout=6)
        until(lambda:self.hub.status(m['id'])[0]['delivery']=='submitted')
        port=self.server.socket.getsockname()[1]
        self.server.shutdown()
        self.hub_thread.join(5)
        until(lambda:not a.connected and not b.connected)
        self.hub=HubStore(self.root/'hub.sqlite')
        self.server_ready.clear()
        def ready(server):
            self.server=server
            self.server_ready.set()
        self.hub_thread=threading.Thread(target=serve_hub,args=(self.hub,'127.0.0.1',port,
            self.root/'hub-cert.pem',self.root/'hub-key.pem',ready),daemon=True)
        self.hub_thread.start()
        self.assertTrue(self.server_ready.wait(5))
        until(lambda:a.connected and b.connected)
        claim=b.forward('/ack',{'actor':sb['id'],'message_id':m['id']})
        self.assertTrue(claim['should_execute'])
        self.assertTrue(self.delivered.empty())

    def test_explicit_retry_of_failed_preflight_delivers_exactly_once(self):
        a,sa=self.agent('win-a')
        b,sb=self.agent('win-b')
        self.wait_directory(a,2)
        unavailable=[True]
        def prepare(session,text):
            if session['id']==sb['id'] and unavailable[0]:
                raise FileNotFoundError('test: previous runtime registry disappeared')
            return session,text
        with patch('bridge.network.adapters.prepare',side_effect=prepare):
            m=a.forward('/send',{'actor':sa['id'],'to':'win-b/echo','body':'same original session','message_id':uid()})
            until(lambda:self.hub.status(m['id'])[0]['delivery']=='blocked')
            self.assertTrue(self.delivered.empty())

            unavailable[0]=False
            self.assertEqual(b.retry_preflight(sb['id']),[m['id']])
            self.assertEqual(b.retry_preflight(sb['id']),[])
            self.assertEqual(self.delivered.get(timeout=6)[0]['id'],sb['id'])
            claim=b.forward('/ack',{'actor':sb['id'],'message_id':m['id']})
            self.assertTrue(claim['should_execute'])
            self.assertEqual(b.retry_preflight(sb['id']),[])
            self.assertTrue(self.delivered.empty())

    def test_exact_json_echo_reply_is_auto_acked_and_mismatch_is_injected(self):
        a,sa=self.agent('win-a')
        b,sb=self.agent('win-b')
        a.config['auto_ack_final_echo']=True
        self.wait_directory(a,2)
        cases=(('{"op":"echo","text":"中文 ok"}','中文 ok',False),
               ('{"op":"echo","text":"expected"}','something else',True))
        for request,answer,injected in cases:
            m=a.forward('/send',{'actor':sa['id'],'to':'win-b/echo','body':request,'message_id':uid()})
            self.assertEqual(self.delivered.get(timeout=6)[0]['id'],sb['id'])
            self.assertTrue(b.forward('/ack',{'actor':sb['id'],'message_id':m['id']})['should_execute'])
            b.forward('/reply',{'actor':sb['id'],'message_id':m['id'],'body':answer})
            if injected:
                self.assertEqual(self.delivered.get(timeout=6)[0]['id'],sa['id'])
            else:
                until(lambda:self.hub.status(m['id'])[0]['reply_delivery']=='received')
                self.assertTrue(self.delivered.empty())
                reply_id=self.hub.status(m['id'])[0]['final_reply_id']
                def local():
                    with a.store.connect() as c:
                        return c.execute('SELECT auto_ack FROM net_jobs WHERE id=?',(reply_id,)).fetchone()[0]
                until(lambda:local()!='queued')   # Hub commits before the Agent records the answer
                self.assertEqual(local(),'agent_received')

    def test_automatic_recovery_after_manual_reopen(self):
        a,sa=self.agent('win-a')
        b,sb=self.agent('win-b')
        b.recovery_interval=0.1
        b._recovery_at=0
        self.wait_directory(a,2)
        unavailable=[True]
        def prepare(session,text):
            if session['id']==sb['id'] and unavailable[0]:
                raise FileNotFoundError('app closed')
            return session,text
        with patch('bridge.network.adapters.prepare',side_effect=prepare), patch('bridge.network.adapters.codex_args',return_value=[]):
            m=a.forward('/send',{'actor':sa['id'],'to':'win-b/echo','body':'reopen','message_id':uid()})
            until(lambda:self.hub.status(m['id'])[0]['delivery']=='blocked')
            self.assertTrue(self.delivered.empty())
            unavailable[0]=False
            self.assertEqual(self.delivered.get(timeout=6)[0]['id'],sb['id'])
            until(lambda:self.hub.status(m['id'])[0]['delivery']=='submitted')
            # Repeated reconciliation cannot replay a submitted but unacked job.
            for _ in range(3):
                b.recover_endpoints()
            self.assertTrue(self.delivered.empty())
            self.assertTrue(b.forward('/ack',{'actor':sb['id'],'message_id':m['id']})['should_execute'])
            reply=b.forward('/reply',{'actor':sb['id'],'message_id':m['id'],'body':'reopen'})
            self.delivered.get(timeout=6)
            self.assertFalse(a.forward('/ack',{'actor':sa['id'],'message_id':reply['id']})['should_execute'])
            self.assertEqual(self.hub.status(m['id'])[0]['reply_delivery'],'received')


if __name__=='__main__':
    unittest.main()
