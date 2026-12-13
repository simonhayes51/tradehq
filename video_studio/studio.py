import os, secrets, subprocess, tempfile, uuid, threading, math, json
from pathlib import Path
from datetime import datetime, timezone
from functools import wraps
from flask import Flask, request, render_template_string, send_from_directory, abort, redirect
from psycopg import connect
from psycopg.rows import dict_row
from PIL import Image, ImageDraw, ImageFont
import soundfile as sf
import numpy as np

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 32768
OUT = Path(os.getenv('OUTPUT_DIR','output')).resolve()
OUT.mkdir(exist_ok=True)
PASSWORD = os.environ['STUDIO_PASSWORD']
YEAR = int(os.getenv('GAME_YEAR','27'))
PLATFORM = os.getenv('MARKET_PLATFORM','console')
lock = threading.Lock()
jobs = {}
pipeline = None
FONT = '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'

def auth(fn):
    @wraps(fn)
    def wrapped(*a, **kw):
        credentials = request.authorization
        if not credentials or not secrets.compare_digest(credentials.password or '', PASSWORD):
            return 'Authentication required', 401, {'WWW-Authenticate':'Basic realm="EAFC Studio"'}
        return fn(*a, **kw)
    return wrapped

def cards():
    with connect(os.environ['DATABASE_URL'], row_factory=dict_row, options='-c default_transaction_read_only=on -c statement_timeout=15000') as db:
        return db.execute("""
        SELECT source_card_id, coalesce(display_name,name) AS name, rating,
               primary_position, rarity, squad, released_at, pace, shooting,
               passing, dribbling, defending, physicality
        FROM futgg_players
        WHERE game_year=%s AND is_active AND released_at IS NOT NULL
        AND released_at >= now() - interval '7 days' AND released_at <= now()
        ORDER BY released_at DESC, rating DESC LIMIT 40
        """,(YEAR,)).fetchall()

def font(size):
    return ImageFont.truetype(FONT,size)

def wrap(draw, text, size, width):
    lines=[]; line=''
    for word in text.split():
        candidate=(line+' '+word).strip()
        if line and draw.textlength(candidate,font=font(size))>width:
            lines.append(line); line=word
        else: line=candidate
    return lines+[line]

def frame(path, title, subtitle, caption, index, total):
    im=Image.new('RGB',(1080,1920),'#101216'); d=ImageDraw.Draw(im)
    d.rectangle((0,0,1080,18),fill='#ff761c')
    d.text((70,90),'EAFC.LIVE',font=font(62),fill='#ff761c')
    d.text((70,185),'ULTIMATE TEAM  /  RELEASE WATCH',font=font(30),fill='#aab0bc')
    d.rounded_rectangle((70,310,970,1180),radius=40,fill='#20242d')
    y=380
    for line in wrap(d,title,76,810):
        d.text((110,y),line,font=font(76),fill='white'); y+=95
    y=max(y+40,720)
    for line in wrap(d,subtitle,48,810):
        d.text((110,y),line,font=font(48),fill='#ffb36d'); y+=65
    y=1300
    for line in wrap(d,caption,48,870):
        d.text((80,y),line,font=font(48),fill='white'); y+=65
    d.rectangle((70,1650,970,1660),fill='#353b45')
    d.rectangle((70,1650,70+900*(index+1)/total,1660),fill='#ff761c')
    d.text((70,1710),'EAFC.LIVE  •  FC'+str(YEAR),font=font(32),fill='#aab0bc')
    im.save(path)

def run(*args):
    subprocess.run(args,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=600)

def render(job, title, subtitle, script):
    global pipeline
    try:
        from kokoro import KPipeline
        if pipeline is None: pipeline=KPipeline(lang_code='b',repo_id='hexgrad/Kokoro-82M')
        # Short caption blocks, with audio generated separately for accurate timing.
        words=script.split()
        blocks=[' '.join(words[i:i+12]) for i in range(0,len(words),12)]
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp); segments=[]; duration=0
            for i, block in enumerate(blocks):
                audio=[np.asarray(a) for _,_,a in pipeline(block,voice='bm_george',speed=1.0) if a is not None]
                if not audio: raise ValueError('No narration generated')
                wav=np.concatenate(audio); seconds=len(wav)/24000
                duration+=seconds
                sf.write(p/'voice.wav',wav,24000)
                frame(p/'scene.png',title,subtitle,block,i,len(blocks))
                seg=p/f'{i:03}.mp4'
                run('ffmpeg','-y','-loop','1','-i',str(p/'scene.png'),'-i',str(p/'voice.wav'),
                    '-vf',"scale=2160:3840,zoompan=z='min(zoom+0.0005,1.04)':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=1:s=1080x1920:fps=30,format=yuv420p",
                    '-c:v','libx264','-preset','veryfast','-threads','2','-c:a','aac','-ar','48000','-ac','2','-shortest',str(seg))
                segments.append(seg)
            if duration<61: raise ValueError(f'Narration is only {duration:.0f}s; expand script for a 61+ second video.')
            listing=p/'concat.txt'
            listing.write_text(''.join("file '"+str(s)+"'\n" for s in segments))
            target=OUT/(job+'.mp4')
            run('ffmpeg','-y','-f','concat','-safe','0','-i',str(listing),'-c','copy','-movflags','+faststart',str(target))
            (OUT/(job+'.json')).write_text(json.dumps({'title':title,'script':script,'duration':duration}))
        jobs[job]='Ready'
    except Exception as exc:
        app.logger.exception('Render failed')
        jobs[job]='Failed: '+str(exc)[:300]
    finally: lock.release()

PAGE="""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>EAFC Studio</title>
<style>body{background:#101216;color:#eee;font:16px system-ui;max-width:850px;margin:30px auto;padding:15px}h1{color:#ff761c}article,form{background:#20242d;padding:18px;border-radius:12px;margin:12px 0}input,textarea,button{box-sizing:border-box;width:100%;padding:12px;margin:7px 0;background:#101216;color:white;border:1px solid #555;border-radius:6px}button{background:#ff761c;color:#111;font-weight:bold}a{color:#ffb36d}</style>
<h1>EAFC.STUDIO</h1><p>FC{{year}} · Release watch · Local rendering</p>
{% if error %}<p>{{error}}</p>{% endif %}
{% for c in cards %}<article><b>{{c.name}} · {{c.rating}} · {{c.primary_position}}</b><p>{{c.squad or c.rarity}} · {{c.released_at}}</p><p>PAC {{c.pace}} / SHO {{c.shooting}} / PAS {{c.passing}} / DRI {{c.dribbling}} / DEF {{c.defending}} / PHY {{c.physicality}}</p></article>{% endfor %}
<form method=post action="/render"><input type=hidden name=token value="{{token}}"><label>Headline</label><input name=title required maxlength=75 placeholder="TOTY release watch"><label>Card / promo facts</label><input name=subtitle required maxlength=140><label>Original commentary (aim for 170–210 words; check facts)</label><textarea name=script required rows=12 maxlength=2500></textarea><button>Render video</button></form>
<h2>Render queue</h2>{% for id,status in jobs.items() %}<p>{{id[:8]}} · {{status}} {% if status=='Ready' %}<a href="/video/{{id}}.mp4">Download</a>{% endif %}</p>{% endfor %}
<h2>Saved videos</h2>{% for file in videos %}<p><a href="/video/{{file}}">{{file}}</a></p>{% endfor %}<a href="/">Refresh</a>"""
TOKEN=secrets.token_urlsafe(32)
@app.get('/')
@auth
def home():
    error=None
    try: data=cards()
    except Exception: app.logger.exception('Database read failed'); data=[]; error='Database unavailable; check connection and schema.'
    return render_template_string(PAGE,cards=data,year=YEAR,error=error,token=TOKEN,jobs=dict(jobs),videos=sorted(p.name for p in OUT.glob('*.mp4')))

@app.post('/render')
@auth
def submit():
    if not secrets.compare_digest(request.form.get('token',''),TOKEN): abort(403)
    title=request.form.get('title','').strip(); subtitle=request.form.get('subtitle','').strip(); script=request.form.get('script','').strip()
    if not (0<len(title)<=75 and 0<len(subtitle)<=140 and 130<=len(script.split())<=240 and len(script)<=2500): abort(400,'Check headline and script length')
    if not lock.acquire(blocking=False): abort(409,'Render already running')
    job=uuid.uuid4().hex; jobs[job]='Rendering'
    threading.Thread(target=render,args=(job,title,subtitle,script),daemon=True).start()
    return redirect('/')

@app.get('/video/<filename>')
@auth
def video(filename):
    if not filename.endswith('.mp4'): abort(404)
    return send_from_directory(OUT,filename,as_attachment=True)

if __name__=='__main__':
    from gunicorn.app.base import BaseApplication
    class Server(BaseApplication):
        def load_config(self):
            for k,v in {'bind':'0.0.0.0:8080','workers':1,'threads':4,'timeout':120}.items(): self.cfg.set(k,v)
        def load(self): return app
    Server().run()
