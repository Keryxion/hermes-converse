import importlib.util
import io
import json
import os
import re
from pathlib import Path
import tempfile
import unittest
import wave
from unittest.mock import patch

import numpy as np
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

spec = importlib.util.spec_from_file_location('viewer', Path(__file__).parents[1] / 'server.py')
viewer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(viewer)
STEM = 'input-' + 'a' * 32


def fixture(root):
    start = 1800000000000
    events = [{'event': 'recording_started', 'unix_ms': start, 'rate': 16000,
               'output_rate': 24000, 'vad': 'synthetic', 'device_name': 'Synthetic test microphone', 'session_id': 'synthetic'}]
    for direction, rate, suffix in [('input', 16000, '.wav'), ('output', 24000, '-output.wav')]:
        t = np.arange(rate * 6) / rate
        signal = (.22 * np.sin(2*np.pi*(330 if direction == 'input' else 660)*t) * (np.sin(t*5)**2) * 32767).astype('<i2')
        with wave.open(str(root / (STEM + suffix)), 'wb') as wav:
            wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(rate);wav.writeframes(signal.tobytes())
        for i in range(60):
            events.append({'event': 'audio', 'direction': direction, 'received_unix_ms': start+(i+1)*100,
                           'offset_samples': i*rate//10, 'samples': rate//10})
    def frame(t, **f):
        events.append({'event': 'diagnostic' if f['type'] in ('transcript', 'turn_started', 'turn_finished', 'playback_ended') else 'server',
                       'received_unix_ms': start+t, 'frame': {'turn_id': 'test-turn', **f}})
    events.append({'event':'diagnostic','unix_ms':start+1200,'frame':{'type':'capture_started','capture_id':'capture','wake':False}})
    frame(2500, type='turn_started', capture_id='capture', source='speech')
    frame(2500, type='transcript', role='user', text='How does the microphone sound?')
    frame(3000, type='speaking')
    frame(3100, type='transcript', role='assistant', text='Here is a synthetic reply for checking the viewer.')
    frame(6000, type='turn_done')
    frame(6001, type='turn_finished', outcome='completed', next_action='standby', playback_pending=True)
    frame(6200, type='playback_ended', reason='reported')
    events.append({'event':'recording_ended','unix_ms':start+6201,'reason':'standby'})
    events.sort(key=viewer.stamp)
    (root / (STEM + '.jsonl')).write_text(''.join(json.dumps(e)+'\n' for e in events))
    return start


class AudioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.start = fixture(self.root)
        self.root_patch = patch.object(viewer, 'ROOT', self.root)
        self.root_patch.start()

    def tearDown(self):
        self.root_patch.stop();self.tmp.cleanup()

    def test_clip_alignment_and_levels(self):
        samples, rate, _ = viewer.clip(STEM, 'input', self.start+1000, self.start+2000)
        self.assertEqual(len(samples), rate)
        expected, _ = viewer.pcm_read(self.root/(STEM+'.wav'),rate,rate*2)
        np.testing.assert_array_equal(samples, expected)
        result = viewer.analyze(samples, rate)
        self.assertEqual(result['duration'], 1)
        self.assertEqual(len(result['levels']), 100)
        self.assertGreater(result['peak_db'], result['rms_db'])
        self.assertTrue(result['spectrum'])

    def test_active_wav_with_stale_header(self):
        path=self.root/(STEM+'.wav')
        with path.open('r+b') as f:
            f.seek(40);f.write((320).to_bytes(4,'little'))
        samples, rate = viewer.pcm_read(path, 16000, 32000)
        self.assertEqual(len(samples), rate)

    def test_conversation_and_partial_jsonl(self):
        with (self.root/(STEM+'.jsonl')).open('a') as f:f.write('{"unfinished"')
        result=viewer.describe(STEM, viewer.timeline(STEM))
        self.assertEqual(len(result['turns']),1)
        self.assertEqual(result['turns'][0]['user'],'How does the microphone sound?')
        self.assertIn('synthetic reply',result['turns'][0]['assistant'])

    def test_path_traversal_and_symlink_rejected(self):
        with self.assertRaises(web.HTTPNotFound):viewer.recording_path('../secrets','')
        (self.root/('input-'+'b'*32+'.jsonl')).symlink_to(self.root/(STEM+'.jsonl'))
        with self.assertRaises(web.HTTPNotFound):viewer.timeline('input-'+'b'*32)

    def test_burst_reply_preserves_first_sample_and_microphone_tail(self):
        samples = np.arange(92736).astype('<i2')
        with wave.open(str(self.root/(STEM+'-output.wav')), 'wb') as wav:
            wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(24000);wav.writeframes(samples.tobytes())
        events = [e for e in viewer.timeline(STEM) if e.get('event') == 'recording_started' or e.get('direction') == 'input']
        offset = 0
        for time, count in [(3000,16384),(3001,16384),(3001,16384),(3549,16384),(4231,16384),(4914,10816)]:
            events.append({'event':'audio','direction':'output','received_unix_ms':self.start+time,
                           'offset_samples':offset,'samples':count})
            offset += count
        for direction,time,frame in [
            ('server',500,{'type':'wake_grant','claim_id':'wake-2','wake_word':'Hey Arya'}),
            ('diagnostic',1500,{'type':'turn_started','turn_id':'count','capture_id':None,'source':'speech'}),
            ('diagnostic',1500,{'type':'transcript','turn_id':'count','role':'user','text':'count',
                                      'activation':{'kind':'wake','claim_id':'wake-2'}}),
            ('server',3000,{'type':'speaking','turn_id':'count'}),
            ('server',4930,{'type':'turn_done','turn_id':'count'}),
            ('diagnostic',4931,{'type':'turn_finished','turn_id':'count','outcome':'completed','next_action':'listen','playback_pending':True}),
            ('diagnostic',7788,{'type':'playback_ended','turn_id':'count','reason':'reported'})]:
            events.append({'event':direction,'received_unix_ms':self.start+time,'frame':frame})
        events.sort(key=viewer.stamp)
        (self.root/(STEM+'.jsonl')).write_text(''.join(json.dumps(e)+'\n' for e in events))
        reply,_,_=viewer.clip(STEM,'output',self.start+2750,self.start+4930)
        np.testing.assert_array_equal(reply,samples)
        turn=viewer.describe(STEM,events)['turns'][0]
        self.assertEqual(turn['playback_end'],self.start+7788)
        self.assertEqual(turn['activation']['claim_id'],'wake-2')
        self.assertEqual(turn['user_end'],self.start+1500)

    def test_diagnostic_transcripts_do_not_duplicate_wire_transcripts(self):
        events=[e for e in viewer.timeline(STEM) if e.get('frame',{}).get('type')!='transcript']
        events.append({'event':'server','unix_ms':self.start+3000,'frame':{'type':'transcript','turn_id':'test-turn','role':'assistant','text':'wire copy'}})
        for role,text in [('user','The request'),('assistant','One two three four five')]:
            events.append({'event':'diagnostic','received_unix_ms':self.start+4000,
                           'frame':{'type':'transcript','turn_id':'test-turn','role':role,'text':text}})
        turn=viewer.describe(STEM,events)['turns'][0]
        self.assertEqual(turn['user'],'The request')
        self.assertEqual(turn['assistant'],'One two three four five')

    def test_zero_turn_capture_shows_activation_vad_and_stt_skip(self):
        events = [e for e in viewer.timeline(STEM) if e.get('event') == 'recording_started' or e.get('event') == 'audio']
        events += [
            {'event':'client','received_unix_ms':self.start+100,'frame':{'type':'wake','claim_id':'wake-1','wake_word':'test'}},
            {'event':'server','received_unix_ms':self.start+200,'frame':{'type':'wake_grant','claim_id':'wake-1','wake_word':'test'}},
            {'event':'diagnostic','received_unix_ms':self.start+300,'frame':{'type':'vad','probability':.9,'speech_ms':210,'accepted':False,'reason':'speech_too_short'}},
            {'event':'diagnostic','received_unix_ms':self.start+400,'frame':{'type':'stt_skipped','reason':'capture_abandoned'}},
            {'event':'recording_stopped','received_unix_ms':self.start+500,'reason':'queue_full'},
        ]
        (self.root/(STEM+'.jsonl')).write_text(''.join(json.dumps(e)+'\n' for e in events))
        result=viewer.inspect_recording(STEM)
        self.assertEqual(result['turns'],[])
        self.assertEqual(len(result['activations']),1)
        self.assertEqual(result['vad']['max_speech_ms'],210)
        self.assertIn('stt skipped',[a['stage'] for a in result['activity']])
        self.assertTrue(result['incomplete'])

    def test_missing_wav_is_empty_audio(self):
        (self.root / (STEM + '-output.wav')).unlink()
        samples, rate, _ = viewer.clip(STEM, 'output', self.start, self.start + 7000)
        self.assertEqual(len(samples), 0)
        self.assertEqual(rate, 24000)

    def test_spec_examples_decode_without_legacy_inference(self):
        path = Path(os.environ.get('RECORDINGS_SPEC', Path(__file__).parents[3] / 'specs/recordings.md'))
        examples = re.findall(r'```jsonl\n(.*?)```', path.read_text(), re.S)
        conversation, failed = [[json.loads(line) for line in example.strip().splitlines()] for example in examples]
        result = viewer.describe(STEM, conversation)
        self.assertEqual([t['id'] for t in result['turns']], ['t1', 't2'])
        self.assertTrue(result['turns'][0]['interrupted'])
        self.assertLess(result['turns'][1]['start'], result['turns'][0]['end'])
        self.assertEqual(result['turns'][1]['playback_end'], 1800000001950)
        self.assertEqual(result['completion_reason'], 'standby')
        result = viewer.describe(STEM, failed)
        self.assertEqual(result['turns'], [])
        self.assertEqual(result['completion_reason'], 'wake_denied')



class AuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.status={'auth_enabled': True,'logged_in':False}
        async def status(request):
            self.cookie=request.headers.get('Cookie')
            return web.json_response(self.status)
        app=web.Application();app.router.add_get('/api/auth/status',status)
        self.webui=TestServer(app);await self.webui.start_server()
        self.p=patch.object(viewer,'WEBUI',str(self.webui.make_url('')).rstrip('/'));self.p.start()
        self.client=TestClient(TestServer(viewer.create_app()));await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close();await self.webui.close();self.p.stop()

    async def test_every_data_route_requires_webui_session(self):
        for path in ['/api/recordings',f'/api/recordings/{STEM}',f'/api/recordings/{STEM}/events',f'/api/recordings/{STEM}/audio?start=0&end=1000']:
            response=await self.client.get(path)
            self.assertEqual(response.status,401)

    async def test_cookie_validation_and_fail_closed(self):
        self.status['logged_in']=True
        response=await self.client.get('/api/recordings',headers={'Cookie':'hermes_session=test'})
        self.assertEqual(response.status,200)
        self.assertEqual(self.cookie,'hermes_session=test')
        self.assertEqual(response.headers['Cache-Control'],'no-store')
        self.status['auth_enabled']=False
        response=await self.client.get('/api/recordings')
        self.assertEqual(response.status,401)

    async def test_authenticated_clip_and_analysis(self):
        self.status['logged_in']=True
        with tempfile.TemporaryDirectory() as folder, patch.object(viewer,'ROOT',Path(folder)):
            start=fixture(Path(folder))
            url=f'/api/recordings/{STEM}/audio?direction=input&start={start+1000}&end={start+2000}'
            response=await self.client.get(url)
            self.assertEqual(response.status,200)
            with wave.open(io.BytesIO(await response.read())) as wav:
                self.assertEqual(wav.getnframes(),16000)
            response=await self.client.get(url,headers={'Range':'bytes=100-199'})
            self.assertEqual(response.status,206)
            self.assertEqual(len(await response.read()),100)
            self.assertEqual(response.headers['Content-Range'],'bytes 100-199/32044')
            response=await self.client.get(url,headers={'Range':'bytes=999999-'})
            self.assertEqual(response.status,416)
            response=await self.client.get(url+'&view=analysis')
            self.assertEqual((await response.json())['duration'],1)
            response=await self.client.get(url.replace('direction=input','direction=bad'))
            self.assertEqual(response.status,400)

    async def test_delete_requires_login_and_same_origin_request_header(self):
        url=f'/api/recordings/{STEM}'
        with tempfile.TemporaryDirectory() as folder, patch.object(viewer,'ROOT',Path(folder)):
            fixture(Path(folder))
            response=await self.client.delete(url,headers={'X-Requested-With':'XMLHttpRequest'})
            self.assertEqual(response.status,401)
            self.status['logged_in']=True
            response=await self.client.delete(url)
            self.assertEqual(response.status,403)
            self.assertEqual(len(list(Path(folder).iterdir())),3)
            other=Path(folder)/'input-unrelated.wav'
            other.write_bytes(b'keep')
            response=await self.client.delete(url,headers={'X-Requested-With':'XMLHttpRequest'})
            self.assertEqual(response.status,200)
            self.assertEqual({p.name for p in Path(folder).iterdir()},{other.name,'deleted'})
            self.assertEqual(len(list((Path(folder)/'deleted').iterdir())),3)
            response=await self.client.delete(url,headers={'X-Requested-With':'XMLHttpRequest'})
            self.assertEqual(response.status,200)

    async def test_delete_moves_symlink_without_following_it(self):
        self.status['logged_in']=True
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as outside, patch.object(viewer,'ROOT',Path(folder)):
            fixture(Path(folder))
            external=Path(outside)/'private.txt'
            external.write_text('keep')
            path=Path(folder)/(STEM+'.wav')
            path.unlink();path.symlink_to(external)
            response=await self.client.delete(f'/api/recordings/{STEM}',headers={'X-Requested-With':'XMLHttpRequest'})
            self.assertEqual(response.status,200)
            self.assertEqual(external.read_text(),'keep')
            self.assertEqual({p.name for p in Path(folder).iterdir()},{'deleted'})
            self.assertTrue((Path(folder)/'deleted'/(STEM+'.wav')).is_symlink())
            response=await self.client.delete('/api/recordings/not-a-recording',headers={'X-Requested-With':'XMLHttpRequest'})
            self.assertEqual(response.status,404)

    async def test_recording_page_and_proxy_prefix(self):
        response=await self.client.get(f'/recordings/{STEM}')
        self.assertEqual(response.status,200)
        self.assertIn('<base href="/">',await response.text())
        response=await self.client.get(f'/recordings/{STEM}',headers={'X-Forwarded-Prefix':'/voice-debugger'})
        self.assertEqual(response.status,200)
        self.assertIn('<base href="/voice-debugger/">',await response.text())
        response=await self.client.get('/recordings/invalid')
        self.assertEqual(response.status,404)
        response=await self.client.get('/',headers={'X-Forwarded-Prefix':'//other.example'})
        self.assertEqual(response.status,400)
