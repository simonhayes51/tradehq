"""Run with python -m unittest discover -s video_studio -v.
FFmpeg smoke test uses deterministic audio, not Kokoro or a production database.
"""
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch
import json
import subprocess
import shutil
import os
import re

import numpy as np
from PIL import Image, ImageDraw
import studio


def sample():
    return {'source_card_id':84129044,'name':'Gordon','rating':87,'primary_position':'LW',
            'squad':'Special', 'raw':{'card_image_stored_key':f'fc{studio.YEAR}/futgg-card-images/84129044/dd5d2e821a51e75c.webp',
            'pace':94,'shooting':84,'passing':82,'dribbling':88,'defending':56,'physicality':76},
            'bins':[{'day':date(2026,12,14)+timedelta(days=i),'median':v,'observations':30}
                    for i,v in enumerate([22000,24000,20500,21000])], 'sales':[]}


class StudioTests(unittest.TestCase):
    def test_mirror_key_and_season(self):
        c=sample()
        self.assertEqual(studio.art_candidates(c),[studio.R2+'/'+c['raw']['card_image_stored_key']])
        c['raw']['card_image_stored_key']='fc26/futgg-card-images/0/dd5d2e821a51e75c.webp'
        c['raw']['card_image_url']='https://example.invalid/card.webp'
        c['raw']['player_image_url']='https://fut.gg/face.png'
        self.assertEqual(studio.art_candidates(c),[])
        with self.assertRaisesRegex(ValueError,'No full card artwork'):
            studio.card_art(c)
        self.assertFalse(studio.allowed_url('https://fut.gg.evil.invalid/art'))
        self.assertFalse(studio.allowed_url('https://fut.gg:1234/art'))

    def test_decode_png_disguised_as_webp(self):
        from io import BytesIO
        buf=BytesIO()
        im=Image.new('RGBA',(100,150),(0,0,0,0))
        ImageDraw.Draw(im).rectangle((10,15,89,134),fill='gold')
        im.save(buf,format='PNG')
        self.assertEqual(studio.decode_picture(buf.getvalue()).size,(80,120))

    def test_market_isolation(self):
        from unittest.mock import MagicMock
        conn=MagicMock()
        with patch.object(studio,'db_connect',return_value=conn):
            studio.history(sample(),'pc')
            args=conn.__enter__.return_value.execute.call_args.args
            self.assertIn('FROM futbot_pc_bin_history',args[0]); self.assertEqual(args[1][-1],'pc')
            studio.history(sample(),'ps5')
            args=conn.__enter__.return_value.execute.call_args.args
            self.assertIn('FROM futgg_bin_history',args[0]); self.assertEqual(args[1][-1],'ps5')
            studio.history(sample(),'pc',sales=True)
            self.assertIn('FROM futgg_sales_history',conn.__enter__.return_value.execute.call_args.args[0])

    def test_plans_and_captions(self):
        short=studio.plan(sample(),'pc','short')
        self.assertEqual([s['kind'] for s in short],['hero','stats','bins','outro'])
        self.assertIn('PC',short[2]['narration'])
        long=studio.plan(sample(),'ps5','long')
        self.assertGreaterEqual(sum(len(s['narration'].split()) for s in long),160)
        c=sample(); c['bins']=[]
        self.assertIn('missing',[s['kind'] for s in studio.plan(c,'ps5','short')])
        text='One two three four five six seven eight nine ten eleven'
        groups=studio.caption_groups(text)
        self.assertEqual(' '.join(groups),text)
        self.assertTrue(all(3<=len(g.split())<=5 for g in groups))
        self.assertAlmostEqual(studio.caption_times(text,9)[-1][1],9)

    def test_authenticated_storyboard(self):
        try:
            import flask
        except ImportError:
            self.skipTest('Flask unavailable')
        card=sample()
        art=Image.new('RGBA',(350,500),'gold')
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{'STUDIO_PASSWORD':'test-secret'}), patch.object(studio,'OUT',Path(tmp)), patch.object(studio,'cards',return_value=[card]), patch.object(studio,'card_art',return_value=(art,studio.art_candidates(card)[0])), patch.object(studio,'history',side_effect=[card['bins'],[]]), patch.object(studio,'site_logo',return_value=None):
            app=studio.create_app()
            app.testing=True
            client=app.test_client()
            auth=('studio','test-secret')
            self.assertEqual(client.get('/').status_code,401)
            response=client.get('/',auth=auth)
            self.assertEqual(response.status_code,200)
            token=re.search(rb'name=token value="([^"]+)"',response.data).group(1).decode()
            self.assertEqual(client.post('/preview',auth=auth,data={'token':'wrong'}).status_code,403)
            response=client.post('/preview',auth=auth,data={'token':token,'card_id':str(card['source_card_id']),'platform':'pc','format':'short','audio':'voice'},follow_redirects=True)
            self.assertEqual(response.status_code,200)
            self.assertIn(b'Card artwork verified',response.data)
            import base64
            from io import BytesIO
            images=re.findall(rb'src="data:image/jpeg;base64,([^"]+)"',response.data)
            self.assertEqual(len(images),4)
            for encoded in images:
                with Image.open(BytesIO(base64.b64decode(encoded))) as preview:
                    self.assertEqual(preview.size,(540,960))
            pid=re.search(rb'name=preview_id value="([^"]+)"',response.data).group(1).decode()
            url=f'/preview/{pid}/0.jpg'
            self.assertEqual(client.get(url,auth=auth).content_type,'image/jpeg')
            self.assertEqual(client.get(url).status_code,401)
            preview_id=re.search(rb'name=preview_id value="([^"]+)"',response.data).group(1).decode()
            narration=[item['narration'] for item in studio.plan(card,'pc','short')]
            self.assertEqual(client.post('/render',auth=auth,data={'token':token,'preview_id':preview_id,'narration':[]}).status_code,400)
            class ImmediateThread:
                def __init__(self,target,daemon): self.target=target
                def start(self): self.target()
            def fake_render(target,scenes,*args,**kwargs):
                target.write_bytes(b'fixture')
                self.assertEqual(scenes[0]['narration'],narration[0])
                return 25
            with patch.object(studio.threading,'Thread',ImmediateThread),patch.object(studio,'render_video',side_effect=fake_render):
                response=client.post('/render',auth=auth,data={'token':token,'preview_id':preview_id,'narration':narration})
                self.assertEqual(response.status_code,302)
                self.assertEqual(len(list(Path(tmp).glob('*.mp4'))),1)
                self.assertEqual(len(list(Path(tmp).glob('*.json'))),1)

    def test_visual_plan_and_timing(self):
        short=studio.visual_card_plan(sample(),'pc','short')
        self.assertEqual([s['kind'] for s in short],['hero','bins','stats','outro'])
        self.assertTrue(15<=sum(studio.visual_frames(short,'short'))/studio.FPS<=40)
        long=studio.visual_card_plan(sample(),'pc','long')
        self.assertEqual(sum(studio.visual_frames(long,'long'))/studio.FPS,63)
        self.assertEqual(len({s['kind'] for s in long}),len(long))

    def test_topic_storyboards(self):
        from datetime import datetime, timezone
        fixture=sample()
        art=Image.new('RGBA',(350,500),'gold')
        cards=[{**fixture,'source_card_id':i,'name':name} for i,name in enumerate(['Alpha','Beta','Gamma'],1)]
        for topic in studio.TOPICS:
            rows=[dict(source_card_id=c['source_card_id'],price=20000,before=17000,metric=-8 if topic=='fallers' else 20,tracked=datetime.now(timezone.utc),confirmed_release=False) for c in cards]
            with patch.object(studio,'topic_rows',return_value=rows),patch.object(studio,'cards',side_effect=lambda card_id:[cards[card_id-1]]),patch.object(studio,'card_art',return_value=(art,'fixture')):
                title,scenes=studio.topic_plan(topic,'ps5','short')
                self.assertEqual([x['kind'] for x in scenes],['topic_intro']+['topic_card']*3+['topic_summary'])
                self.assertEqual(len(scenes[0]['overview']),3)
                for i,sc in enumerate(scenes):
                    frame=studio.frame(sc,None,None,None,'ps5',i,len(scenes))
                    self.assertEqual(frame.size,(1080,1920))
                self.assertIsNotNone(scenes[1]['topic_art'])

    def test_silent_web_flow(self):
        card=sample()
        art=Image.new('RGBA',(350,500),'gold')
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{'STUDIO_PASSWORD':'test-secret'}), patch.object(studio,'OUT',Path(tmp)), patch.object(studio,'cards',return_value=[card]), patch.object(studio,'card_art',return_value=(art,studio.art_candidates(card)[0])), patch.object(studio,'history',side_effect=[card['bins'],[]]), patch.object(studio,'site_logo',return_value=None):
            app=studio.create_app(); app.testing=True
            client=app.test_client(); auth=('studio','test-secret')
            response=client.get('/',auth=auth)
            self.assertIn(b'value="silent" selected',response.data)
            token=re.search(rb'name=token value="([^"]+)"',response.data).group(1).decode()
            response=client.post('/preview',auth=auth,data={'token':token,'card_id':str(card['source_card_id'])},follow_redirects=True)
            self.assertEqual(response.status_code,200)
            self.assertIn(b'No synthetic speech',response.data)
            self.assertNotIn(b'name="narration"',response.data)
            pid=re.search(rb'name=preview_id value="([^"]+)"',response.data).group(1).decode()
            class ImmediateThread:
                def __init__(self,target,daemon): self.target=target
                def start(self): self.target()
            def fake_render(target,scenes,*args,**kwargs):
                self.assertEqual(kwargs['audio_mode'],'silent')
                target.write_bytes(b'fixture')
                return 17
            with patch.object(studio.threading,'Thread',ImmediateThread),patch.object(studio,'render_video',side_effect=fake_render):
                response=client.post('/render',auth=auth,data={'token':token,'preview_id':pid})
                self.assertEqual(response.status_code,302)
                metadata=json.loads(next(Path(tmp).glob('*.json')).read_text())
                self.assertEqual(metadata['audio_mode'],'silent')
            self.assertEqual(client.get('/?audio=invalid',auth=auth).status_code,400)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg unavailable')
    def test_silent_render_no_audio(self):
        card=sample()
        art=Image.new('RGBA',(350,500),'gold')
        scenes=studio.visual_card_plan(card,'ps5','short')
        def forbidden(*args): raise AssertionError('Silent render called TTS')
        # Use the normal timing and actual FFmpeg encode.
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'silent.mp4'
            duration=studio.render_video(path,scenes,card,art,None,'ps5','short',voice=forbidden)
            out=subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(path)])
            streams=json.loads(out)['streams']
            self.assertEqual(len(streams),1)
            self.assertEqual((streams[0]['codec_name'],streams[0]['width'],streams[0]['height']),('h264',1080,1920))
            self.assertAlmostEqual(float(streams[0]['duration']),duration,places=2)
    
    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg unavailable')
    def test_render_smoke(self):
        card=sample()
        # Fixture only; live R2 retrieval is verified separately.
        art=Image.new('RGBA',(350,500),'#ca8f32')
        scenes=studio.plan(card,'pc','short')
        def voice(text,speed):
            return np.zeros(12000,dtype=np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'smoke.mp4'
            duration=studio.render_video(path,scenes,card,art,None,'pc','short',voice=voice,audio_mode='captioned')
            out=subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(path)])
            streams=json.loads(out)['streams']
            self.assertEqual((streams[0]['codec_name'],streams[0]['width'],streams[0]['height']),('h264',1080,1920))
            self.assertEqual(streams[1]['codec_name'],'aac')
            self.assertAlmostEqual(float(streams[0]['duration']),duration,places=2)
            self.assertAlmostEqual(float(streams[1]['duration']),duration,places=2)
            with patch.object(studio,'ass_file',side_effect=AssertionError('Unexpected burnt-in captions')):
                studio.render_video(path,scenes,card,art,None,'pc','short',voice=voice,audio_mode='voice')
            streams=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(path)]))['streams']
            self.assertEqual([x['codec_type'] for x in streams],['video','audio'])
            with self.assertRaisesRegex(ValueError,'reach 61 seconds'):
                studio.render_video(path,scenes,card,art,None,'pc','long',voice=voice,audio_mode='captioned')


if __name__=='__main__':
    unittest.main()

