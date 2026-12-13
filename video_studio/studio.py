import os, secrets, subprocess, tempfile, uuid, threading, math, json
from pathlib import Path
from datetime import datetime, timezone
from functools import wraps
from flask import Flask, request, render_template_string, send_from_directory, abort, redirect
from psycopg import connect
from psycopg.rows import dict_row
from PIL import Image, ImageDraw, ImageFont
import soundfile as sf
import re
from urllib.parse import urlparse
from urllib.request import urlopen
from io import BytesIO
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

def cards(search=''):
    with connect(os.environ['DATABASE_URL'], row_factory=dict_row, options='-c default_transaction_read_only=on -c statement_timeout=15000') as db:
        return db.execute("""
        SELECT to_jsonb(futgg_players) AS raw, source_card_id, coalesce(display_name,name) AS name, rating,
               primary_position, rarity, squad, released_at, pace, shooting,
               passing, dribbling, defending, physicality
        FROM futgg_players
        WHERE game_year=%s AND is_active AND (released_at IS NULL OR released_at <= now())
        AND (%s='' OR coalesce(display_name,name) ILIKE %s OR coalesce(squad,rarity,'') ILIKE %s)
        ORDER BY coalesce(released_at, first_seen_at) DESC NULLS LAST, rating DESC NULLS LAST, source_card_id DESC LIMIT 60
        """,(YEAR,search,"%"+search+"%","%"+search+"%")).fetchall()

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

LOGO_URL = 'https://app.eafc.live/icons/icon-512x512.png'

def site_logo():
    path=OUT/'brand-logo-512.png'
    try:
        if path.exists():
            with Image.open(path) as im: return im.convert('RGBA')
        with urlopen(LOGO_URL,timeout=10) as response:
            data=response.read(1_000_001)
        if len(data)>1_000_000: raise ValueError('Logo too large')
        with Image.open(BytesIO(data)) as im:
            im.thumbnail((512,512))
            logo=im.convert('RGBA')
        logo.save(path)
        return logo
    except Exception:
        app.logger.warning('Logo unavailable',exc_info=True)
        return None

def card_art(card):
    if not card: return None
    raw=card.get('raw') or {}
    for key in ('card_image_stored_url','card_image_url','card_art_url','image_url','card_image','image','player_image_url','face_image_url'):
        url=raw.get(key)
        if not isinstance(url,str): continue
        parsed=urlparse(url)
        if parsed.scheme!='https' or not parsed.hostname or not any(parsed.hostname==h or parsed.hostname.endswith('.'+h) for h in ('fut.gg','futbin.com','ea.com','easports.com','pub-72feccf0cfbc486493323bf0d7c3a8b5.r2.dev')): continue
        try:
            with urlopen(url,timeout=8) as response:
                if urlparse(response.geturl()).hostname != parsed.hostname: continue
                data=response.read(5_000_001)
            if len(data)>5_000_000: continue
            im=Image.open(BytesIO(data)); im.thumbnail((550,650)); return im.convert('RGBA')
        except Exception: continue
    return None

def bin_data(card):
    with connect(os.environ['DATABASE_URL'], row_factory=dict_row, options='-c default_transaction_read_only=on -c statement_timeout=15000') as db:
        return db.execute("""
            SELECT date_trunc('day', captured_at AT TIME ZONE 'UTC')::date AS day,
                   count(*) AS observations, percentile_cont(0.5) WITHIN GROUP (ORDER BY lowest_bin) AS median,
                   min(lowest_bin) AS low, max(lowest_bin) AS high
            FROM futgg_bin_history
            WHERE source_card_id=%s AND game_year=%s AND platform=%s
              AND captured_at >= now()-interval '14 days' AND captured_at <= now() AND lowest_bin>0
            GROUP BY 1 ORDER BY 1
        """,(card['source_card_id'],YEAR,PLATFORM)).fetchall()

def sales_data(card):
    with connect(os.environ['DATABASE_URL'], row_factory=dict_row, options='-c default_transaction_read_only=on -c statement_timeout=15000') as db:
        return db.execute("""
            SELECT date_trunc('day', approximate_sold_at AT TIME ZONE 'UTC')::date AS day,
                   count(*) AS sales, percentile_cont(0.5) WITHIN GROUP (ORDER BY sold_price) AS median
            FROM futgg_sales_history
            WHERE source_card_id=%s AND game_year=%s AND platform=%s
              AND approximate_sold_at >= now()-interval '14 days'
              AND approximate_sold_at <= now() AND sold_price>0
            GROUP BY 1 ORDER BY 1
        """,(card['source_card_id'],YEAR,PLATFORM)).fetchall()

def auto_script(c):
    raw=c.get('raw') or {}
    details=[]
    for key,label in [('skill_moves','star skill moves'),('weak_foot','star weak foot'),('height_cm','centimetres tall'),('foot','preferred foot'),('accelerate_type','acceleration type')]:
        if raw.get(key): details.append(f'{raw[key]} {label}')
    sales=c.get('sales') or []
    market='We are not quoting a live market price in this breakdown, so check the current listings before making a decision.'
    if sales:
        latest=sales[-1]
        market=f"On {latest['day'].strftime('%d %B')}, the recorded median sale price was {int(latest['median']):,} coins, across {latest['sales']} captured sales. This is a sample of observed transactions, not the current buy now price or total market volume."
    bins=c.get('bins') or []
    if bins:
        latest=bins[-1]
        market+=f" The daily median observed buy now listing on {latest['day'].strftime('%d %B')} was {int(latest['median']):,} coins."
        if len(bins)>1:
            change=(latest['median']/bins[0]['median']-1)*100
            market+=f" That is a change of {abs(change):.1f} percent {'up' if change>=0 else 'down'} from {bins[0]['day'].strftime('%d %B')}."
    profile=('The recorded player profile includes '+', '.join(details)+'.') if details else ''
    name=c['name']; pos=c['primary_position'] or 'listed position'; rating=c['rating']
    keys=('diving','handling','kicking','reflexes','speed','positioning') if pos=='GK' else ('pace','shooting','passing','dribbling','defending','physicality')
    stats=[(k,raw[k]) for k in keys if raw.get(k) is not None]
    stats.sort(key=lambda x:x[1],reverse=True)
    facts=', '.join(f'{v} {k}' for k,v in stats)
    strongest=f'The highest face stat is {stats[0][0]} at {stats[0][1]}.' if stats else 'Detailed face stats are not available in this record.'
    return f"""Here is a closer look at {name} in FC{YEAR}. This is a {rating} rated card, listed at {pos}. Before you decide whether this belongs in your team, look beyond the overall rating. {('The recorded face stats are '+facts+'.') if facts else ''} {strongest} {profile} Those numbers are a useful starting point, but they do not tell the whole story. Think about the role you actually need in your squad. For an attacking role, compare the movement and finishing attributes with your current player. For a midfield role, consider passing and ball control. For defensive duties, look at the defensive and physical attributes together. Chemistry, playstyles and the individual in game attributes can also change how a card feels. Do not assume a high overall rating automatically means better value. Compare the card with alternatives in the same position before spending coins. {market} Follow EAFC Live for more card breakdowns based on the recorded Ultimate Team data."""

def frame(path, title, subtitle, caption, index, total, card=None, art=None, logo=None):
    im=Image.new('RGB',(1080,1920),'#101216'); d=ImageDraw.Draw(im)
    d.rectangle((0,0,1080,18),fill='#ff761c')
    if logo is not None:
        mark=logo.copy(); mark.thumbnail((100,100))
        im.paste(mark,(70,65),mark)
    d.text((190 if logo is not None else 70,90),'EAFC.LIVE',font=font(62),fill='#ff761c')
    d.text((70,185),'ULTIMATE TEAM  /  RELEASE WATCH',font=font(30),fill='#aab0bc')
    mode=index%4
    y=260
    for line in wrap(d,title,64,850)[:3]:
        d.text((70,y),line,font=font(64),fill='white'); y+=78
    y=max(y+20,490)
    if card:
        if mode==3 and (card.get('sales') or card.get('bins')):
            use_bins=bool(card.get('bins')) and (not card.get('sales') or (index//4)%2==0)
            data=card['bins'] if use_bins else card['sales']; values=[float(x['median']) for x in data]
            lo=min(values); hi=max(values); span=max(hi-lo,1)
            d.text((75,y),'OBSERVED BIN' if use_bins else 'RECORDED SALES',font=font(48),fill='#ff761c')
            d.text((75,y+65),f"{int(values[-1]):,} coins",font=font(80),fill='white')
            d.text((75,y+160),f"{PLATFORM.upper()} | Daily median | UTC",font=font(30),fill='#b8c0cd')
            x0,x1=100,900; y0,y1=y+250,y+540
            days=max((data[-1]['day']-data[0]['day']).days,1)
            pts=[(x0+(x1-x0)*(v['day']-data[0]['day']).days/days,y1-(y1-y0)*(float(v['median'])-lo)/span) for v in data]
            for yy in (y0,(y0+y1)//2,y1): d.line((x0,yy,x1,yy),fill='#353b45',width=2)
            if len(pts)>1: d.line(pts,fill='#ff761c',width=8)
            for xx,yy in pts: d.ellipse((xx-8,yy-8,xx+8,yy+8),fill='white')
            d.text((75,y1+20),str(data[0]['day']),font=font(30),fill='#b8c0cd')
            d.text((680,y1+20),str(data[-1]['day']),font=font(30),fill='#b8c0cd')
        elif mode==0 or mode==3:
            if art:
                im.paste(art,(int((1080-art.width)/2),y),art)
            else:
                d.rounded_rectangle((290,y,790,y+450),radius=45,fill='#292e38',outline='#ff761c',width=5)
                d.text((340,y+45),str(card['rating']),font=font(150),fill='#ff761c')
                d.text((340,y+235),str(card['primary_position'] or ''),font=font(60),fill='white')
                for j,line in enumerate(wrap(d,card['name'],44,410)[:2]): d.text((340,y+320+j*50),line,font=font(44),fill='white')
        else:
            stats=[('PAC','pace'),('SHO','shooting'),('PAS','passing'),('DRI','dribbling'),('DEF','defending'),('PHY','physicality')]
            if card.get('primary_position')=='GK':
                stats=[('DIV','diving'),('HAN','handling'),('KIC','kicking'),('REF','reflexes'),('SPD','speed'),('POS','positioning')]
                card={**card,**{k:(card.get('raw') or {}).get(k) for _,k in stats}}
            if mode==2: stats.sort(key=lambda item:card.get(item[1]) or 0,reverse=True)
            for j,(label,key) in enumerate(stats):
                v=card.get(key)
                yy=y+j*94
                d.text((75,yy),label,font=font(38),fill='#b8c0cd')
                d.rounded_rectangle((200,yy+12,820,yy+46),radius=17,fill='#353b45')
                if v is not None and v>0: d.rounded_rectangle((200,yy+12,200+620*min(v,99)/99,yy+46),radius=12,fill='#ff761c')
                d.text((850,yy),str(v) if v is not None else '—',font=font(42),fill='white')
    else:
        for line in wrap(d,subtitle,54,850)[:5]:
            d.text((75,y),line,font=font(54),fill='#ffb36d'); y+=75
    d.rounded_rectangle((55,1250,975,1600),radius=28,fill='#20242d')
    y=1280
    for j,line in enumerate(wrap(d,caption,56,850)[:5]):
        d.text((80,y),line,font=font(56),fill='#ffb36d' if j==0 else 'white'); y+=62
    d.rectangle((70,1650,970,1660),fill='#353b45')
    d.rectangle((70,1650,70+900*(index+1)/total,1660),fill='#ff761c')
    d.text((70,1710),'EAFC.LIVE  •  FC'+str(YEAR),font=font(32),fill='#aab0bc')
    im.save(path)

def run(*args):
    subprocess.run(args,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=600)

def render(job, title, subtitle, script, card=None):
    global pipeline
    try:
        from kokoro import KPipeline
        if pipeline is None: pipeline=KPipeline(lang_code='b',repo_id='hexgrad/Kokoro-82M')
        # Short caption blocks, with audio generated separately for accurate timing.
        art=card_art(card)
        logo=site_logo()
        words=script.split()
        blocks=[' '.join(words[i:i+8]) for i in range(0,len(words),8)]
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp); segments=[]; duration=0
            for i, block in enumerate(blocks):
                audio=[np.asarray(a) for _,_,a in pipeline(block,voice='bm_george',speed=1.0) if a is not None]
                if not audio: raise ValueError('No narration generated')
                wav=np.concatenate(audio); seconds=len(wav)/24000
                duration+=seconds
                sf.write(p/'voice.wav',wav,24000)
                jobs[job]=f'Rendering scene {i+1}/{len(blocks)}'
                frame(p/'scene.png',title,subtitle,block,i,len(blocks),card,art,logo)
                seg=p/f'{i:03}.mp4'
                run('ffmpeg','-y','-loop','1','-i',str(p/'scene.png'),'-i',str(p/'voice.wav'),
                    '-vf',"fps=24,format=yuv420p",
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
<h1 style="display:flex;align-items:center;gap:14px"><img src="/brand-logo" width="56" height="56" alt="" onerror="this.style.display='none'">EAFC.STUDIO</h1><p>FC{{year}} · Card library · Local rendering</p>
<form method=get><input name=q placeholder='Search player or promo' value='{{request.args.get("q", "")}}'><button>Search cards</button></form>{% if error %}<p>{{error}}</p>{% endif %}
{% if not cards and not error %}<p>No eligible cards found for FC{{year}}. Check GAME_YEAR.</p>{% endif %}{% for c in cards %}<article>{% if c.raw.card_image_stored_url %}<img loading='lazy' src='{{c.raw.card_image_stored_url}}' alt='' style='width:100px;float:right;margin:0 0 8px 12px' onerror="this.style.display='none'">{% endif %}<b>{{c.name}} · {{c.rating}} · {{c.primary_position}}</b><p>{{c.squad or c.rarity}} · {{c.released_at or 'Release date unknown'}} · First detected {{c.raw.first_seen_at}}</p><p>PAC {{c.pace}} / SHO {{c.shooting}} / PAS {{c.passing}} / DRI {{c.dribbling}} / DEF {{c.defending}} / PHY {{c.physicality}}</p><form method=post action='/render'><input type=hidden name=token value='{{token}}'><input type=hidden name=card_id value='{{c.source_card_id}}'><input type=hidden name=q value='{{request.args.get("q", "")}}'><button>Generate card breakdown</button></form></article>{% endfor %}
<form method=post action="/render"><input type=hidden name=token value="{{token}}"><label>Headline</label><input name=title required maxlength=75 placeholder="TOTY release watch"><label>Card / promo facts</label><input name=subtitle required maxlength=140><label>Original commentary (aim for 170–210 words; check facts)</label><textarea name=script required rows=12 maxlength=2500></textarea><button>Render video</button></form>
<h2>Render queue</h2>{% for id,status in jobs.items() %}<p>{{id[:8]}} · {{status}} {% if status=='Ready' %}<a href="/video/{{id}}.mp4">Download</a>{% endif %}</p>{% endfor %}
<h2>Saved videos</h2>{% for file in videos %}<p><a href="/video/{{file}}">{{file}}</a></p>{% endfor %}<a href="/">Refresh</a>"""
TOKEN=secrets.token_urlsafe(32)
@app.get('/')
@auth
def home():
    error=None
    try: data=cards(request.args.get('q','')[:100])
    except Exception: app.logger.exception('Database read failed'); data=[]; error='Database unavailable; check connection and schema.'
    return render_template_string(PAGE,cards=data,year=YEAR,error=error,token=TOKEN,jobs=dict(jobs),videos=sorted(p.name for p in OUT.glob('*.mp4')))

@app.post('/render')
@auth
def submit():
    if not secrets.compare_digest(request.form.get('token',''),TOKEN): abort(403)
    title=request.form.get('title','').strip(); subtitle=request.form.get('subtitle','').strip(); script=request.form.get('script','').strip()
    card=None
    if request.form.get('card_id'):
        card=next((c for c in cards(request.form.get('q','')[:100]) if str(c['source_card_id'])==request.form['card_id']),None)
        if not card: abort(404)
        try: card['sales']=sales_data(card)
        except Exception: app.logger.exception('Sales lookup failed'); card['sales']=[]
        try: card['bins']=bin_data(card)
        except Exception: app.logger.exception('BIN lookup failed'); card['bins']=[]
        title=(str(card['name'])+' | Card breakdown')[:75]; subtitle=str(card['squad'] or card['rarity'] or 'Ultimate Team')[:140]; script=auto_script(card)
    if not (0<len(title)<=75 and 0<len(subtitle)<=140 and 130<=len(script.split())<=280 and len(script)<=2500): abort(400,'Check headline and script length')
    if not lock.acquire(blocking=False): abort(409,'Render already running')
    job=uuid.uuid4().hex; jobs[job]='Rendering'
    threading.Thread(target=render,args=(job,title,subtitle,script,card),daemon=True).start()
    return redirect('/')

@app.get('/brand-logo')
@auth
def brand_logo():
    if site_logo() is None: abort(404)
    return send_from_directory(OUT,'brand-logo-512.png',max_age=86400)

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
