"""EAFC Studio: single-worker, read-only, CPU-only vertical video production."""
import os
import secrets
import subprocess
import tempfile
import uuid
import threading
import math
import json
import hashlib
import logging
import re
import wave
import base64
from pathlib import Path
from datetime import datetime, timezone
from functools import wraps, lru_cache
from urllib.parse import urlparse
from urllib.request import build_opener, HTTPRedirectHandler, Request
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont
import numpy as np

LOG = logging.getLogger(__name__)
YEAR = int(os.getenv('GAME_YEAR', '27'))
DEFAULT_PLATFORM = 'pc' if os.getenv('MARKET_PLATFORM', 'ps5').lower() == 'pc' else 'ps5'
OUT = Path(os.getenv('OUTPUT_DIR', 'output')).resolve()
R2 = os.getenv('CARD_ART_BASE_URL', 'https://pub-72feccf0cfbc486493323bf0d7c3a8b5.r2.dev').rstrip('/')
LOGO_URL = 'https://app.eafc.live/icons/icon-512x512.png'
FPS = 24
W, H = 1080, 1920
ACCENT = '#aaff50'
MUTED = '#b4c9cb'
FONT_DIR = Path('/usr/share/fonts/truetype/dejavu')
lock = threading.Lock()
jobs = {}
pipeline = None

def db_connect():
    from psycopg import connect
    from psycopg.rows import dict_row
    return connect(os.environ['DATABASE_URL'], row_factory=dict_row,
                   options='-c default_transaction_read_only=on -c statement_timeout=15000')

def cards(search='', card_id=None):
    where = 'AND source_card_id=%s' if card_id is not None else """
        AND (%s='' OR coalesce(nullif(btrim(display_name),''),nullif(btrim(name),'')) ILIKE %s
             OR coalesce(squad,rarity,'') ILIKE %s)"""
    args = (YEAR, card_id) if card_id is not None else (YEAR, search, '%'+search+'%', '%'+search+'%')
    with db_connect() as db:
        return db.execute("""
        SELECT to_jsonb(futgg_players) AS raw, source_card_id,
               coalesce(nullif(btrim(display_name),''),nullif(btrim(name),'')) AS name, rating, primary_position,
               CASE WHEN rarity ~* 'squad builder|gauntlet builder|popular tactics|my squads' THEN NULL ELSE rarity END AS rarity,
               CASE WHEN squad ~* 'squad builder|gauntlet builder|popular tactics|my squads' THEN NULL ELSE squad END AS squad, released_at, first_seen_at
        FROM futgg_players
        WHERE game_year=%s AND is_active AND (released_at IS NULL OR released_at <= now())
          AND coalesce(nullif(btrim(display_name),''),nullif(btrim(name),'')) IS NOT NULL
          AND rating BETWEEN 1 AND 99
        """ + where + """
        ORDER BY (nullif(card_image_stored_url,'') IS NOT NULL OR nullif(card_image_stored_key,'') IS NOT NULL) DESC,
                 coalesce(released_at,first_seen_at) DESC NULLS LAST,
                 rating DESC NULLS LAST, source_card_id DESC LIMIT 60
        """, args).fetchall()

def history(card, platform, sales=False):
    if platform not in ('ps5', 'pc'):
        raise ValueError('Invalid market')
    table = 'futgg_sales_history' if sales else ('futbot_pc_bin_history' if platform == 'pc' else 'futgg_bin_history')
    price, stamp = ('sold_price','approximate_sold_at') if sales else ('lowest_bin','captured_at')
    # Table and column names above are fixed constants, never user input.
    with db_connect() as db:
        return db.execute(f"""
            SELECT ({stamp} AT TIME ZONE 'UTC')::date AS day, count(*) AS observations,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY {price}) AS median,
                   min({price}) AS low, max({price}) AS high
            FROM {table}
            WHERE source_card_id=%s AND game_year=%s AND platform=%s
              AND {stamp} >= now()-interval '14 days' AND {stamp} <= now() AND {price}>0
            GROUP BY 1 ORDER BY 1
        """, (card['source_card_id'], YEAR, platform)).fetchall()

def platform_label(platform):
    return 'PC' if platform == 'pc' else 'CONSOLE'

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def allowed_url(url):
    try:
        p = urlparse(url)
        return (p.scheme == 'https' and not p.username and not p.password and
                p.port in (None, 443) and p.hostname and
                (p.hostname in (urlparse(R2).hostname, 'app.eafc.live') or
                 any(p.hostname == h or p.hostname.endswith('.'+h) for h in ('fut.gg','futbin.com','ea.com','easports.com'))))
    except ValueError:
        return False

def art_candidates(card):
    raw = card.get('raw') or {}
    prefix = f"fc{YEAR}/futgg-card-images/{int(card['source_card_id'])}/"
    key = str(raw.get('card_image_stored_key') or '').lstrip('/')
    digest = str(raw.get('card_image_stored_hash') or '')
    stored = str(raw.get('card_image_stored_url') or '')
    if not key and re.fullmatch(r'[a-fA-F0-9]{64}', digest):
        key = prefix + digest[:16] + '.webp'
    candidates = []
    if key.startswith(prefix) and re.fullmatch(r'[a-fA-F0-9]{16}\.webp', key[len(prefix):]):
        candidates.append(R2+'/'+key)
    if stored and allowed_url(stored) and urlparse(stored).path.lstrip('/').startswith(prefix):
        candidates.append(stored)
    # Only full card art. A headshot is not a card graphic.
    source = raw.get('card_image_url')
    if isinstance(source, str):
        candidates.append(source)
    return list(dict.fromkeys(u for u in candidates if allowed_url(u)))

def decode_picture(data):
    with Image.open(BytesIO(data)) as im:
        if im.width < 32 or im.height < 32 or im.width*im.height > 20_000_000:
            raise ValueError('Invalid image dimensions')
        im.load()
        im = im.convert('RGBA')
        im.thumbnail((1200, 1600), Image.Resampling.LANCZOS)
        # Remove transparent padding so real artwork fills the available canvas.
        bbox = im.getbbox()
        if not bbox:
            raise ValueError('Empty artwork')
        return im.crop(bbox)

def fetch_picture(url):
    if not allowed_url(url):
        raise ValueError('Unapproved artwork host')
    cache = OUT / 'art-cache'
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / (hashlib.sha256(url.encode()).hexdigest()+'.png')
    if path.exists():
        try:
            return decode_picture(path.read_bytes())
        except Exception:
            path.unlink(missing_ok=True)
    req = Request(url, headers={'User-Agent':'EAFC-Studio/2.0','Accept':'image/*'})
    with build_opener(NoRedirect).open(req, timeout=12) as response:
        data = response.read(8_000_001)
    if len(data) > 8_000_000:
        raise ValueError('Artwork exceeds 8 MB')
    im = decode_picture(data)  # R2 .webp objects can actually contain PNG bytes.
    with tempfile.NamedTemporaryFile(dir=cache, suffix='.png', delete=False) as f:
        temp = Path(f.name)
    try:
        im.save(temp)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return im

def card_art(card):
    errors = []
    for url in art_candidates(card):
        try:
            return fetch_picture(url), url
        except Exception as exc:
            errors.append(f'{urlparse(url).hostname}: {type(exc).__name__}')
            LOG.warning('Artwork download failed for card %s: %s', card['source_card_id'], errors[-1])
    raise ValueError('No full card artwork available. Check R2 mirror URL/key and access. ' + '; '.join(errors))

def site_logo():
    try:
        return fetch_picture(LOGO_URL)
    except Exception:
        LOG.warning('Site logo unavailable; using wordmark')
        return None

def stats_for(card):
    raw = card.get('raw') or {}
    fields = ('diving','handling','kicking','reflexes','speed','positioning') if card.get('primary_position') == 'GK' else ('pace','shooting','passing','dribbling','defending','physicality')
    return [(k, int(raw[k])) for k in fields if isinstance(raw.get(k), (int,float)) and 0 <= raw[k] <= 99]

def number(value):
    return f'{int(value):,}'

def scene(kind, headline, narration, **extra):
    return dict(kind=kind, headline=headline, narration=narration, **extra)

POSITIONS = {'ST':'striker','CF':'centre forward','CAM':'attacking midfielder','CM':'central midfielder','CDM':'defensive midfielder','LM':'left midfielder','RM':'right midfielder','LW':'left winger','RW':'right winger','LB':'left back','RB':'right back','CB':'centre back','LWB':'left wing back','RWB':'right wing back','GK':'goalkeeper'}

def speech_text(text):
    # Brand stays on screen; avoid ambiguous homographs in the spoken call to action.
    text = re.sub(r'\bEA\s*FC[.\s]+live\b', 'E A Sports F C updates', text, flags=re.I)
    text = re.sub(r'\b(?:'+'|'.join(POSITIONS)+r')\b', lambda m: POSITIONS[m.group()], text)
    return text

def spoken_price(value):
    value = float(value)
    if value >= 1000000:
        return f'{value/1000000:.2f}'.rstrip('0').rstrip('.') + ' million'
    if value >= 1000:
        return f'{value/1000:.1f}'.rstrip('0').rstrip('.') + ' thousand'
    return str(round(value))

def plan(card, platform, format_name):
    name = card['name']
    rating = card.get('rating')
    pos = POSITIONS.get(card.get('primary_position'), '')
    promo = card.get('squad') or card.get('rarity') or 'Ultimate Team'
    stats = sorted(stats_for(card), key=lambda item:item[1], reverse=True)
    bins, sales = card.get('bins', []), card.get('sales', [])
    market = bins or sales
    latest = market[-1] if market else None
    price = spoken_price(latest['median']) if latest else None
    label = 'PC' if platform == 'pc' else 'console'
    if price and bins:
        intro = f"{price} coins for {name}? Let's see what you're getting for your money."
    elif price:
        intro = f"{name} has been selling for around {price} coins. Worth a look?"
    else:
        intro = f"Would you put {name} in your team? Here's the {rating or ''} rated {pos or 'card'}."
    result = [scene('hero', 'CARD SPOTLIGHT', intro)]
    if stats:
        top = dict(stats)
        if pos == 'goalkeeper':
            keys = [k for k in ('reflexes','diving','handling') if k in top]
        elif pos in ('centre back','left back','right back','defensive midfielder'):
            keys = [k for k in ('defending','physicality','pace') if k in top]
        elif pos in ('central midfielder','attacking midfielder','left midfielder','right midfielder'):
            keys = [k for k in ('passing','dribbling','pace') if k in top]
        else:
            keys = [k for k in ('pace','shooting','dribbling') if k in top]
        if not keys: keys = [k for k,v in stats[:3]]
        numbers = ', '.join(f'{top[k]} {k}' for k in keys[:-1])
        numbers = (numbers + ' and ' if numbers else '') + f'{top[keys[-1]]} {keys[-1]}'
        line = f"You're getting {numbers}."
        if pos in ('central midfielder','attacking midfielder') and top.get('passing',0)>=85:
            line += " If you like playing through the middle, that's worth a look."
        elif top.get('pace',0)>=90 and pos != 'goalkeeper':
            line += " Pace certainly isn't the issue here."
        result.append(scene('stats','THE BIG NUMBERS',line))
    if latest:
        kind = 'bins' if bins else 'sales'
        if len(market)>1 and market[0]['median']>0:
            change = (latest['median']/market[0]['median']-1)*100
            if abs(change)>=2:
                line = f"On {label}, {'asking prices' if bins else 'recorded sale prices'} are {'up' if change>0 else 'down'} around {abs(change):.0f} percent across our recent samples."
            else:
                line = f"The recent {label} {'listing' if bins else 'sale'} samples have barely moved overall."
        else:
            line = f"We've only got one day of {label} {'listing' if bins else 'sale'} data, so it's too early to call a trend."
        result.append(scene(kind,'THE MARKET' if bins else 'RECORDED SALES',line,data=market))
    else:
        result.append(scene('missing','PRICE NOT CONFIRMED',"We haven't got a recent price for this one yet, so I'm not going to guess."))
    if format_name == 'long':
        # Additional distinct editorial beats; no fake prices, predictions or performance claims.
        raw = card.get('raw') or {}
        profile = []
        if raw.get('skill_moves'): profile.append(f"{raw['skill_moves']} star skills")
        if raw.get('weak_foot'): profile.append(f"{raw['weak_foot']} star weak foot")
        if raw.get('foot'): profile.append(f"{raw['foot']} preferred foot")
        result.insert(2, scene('profile','PLAYER PROFILE',
            (', '.join(profile)+'. ' if profile else '') +
            'Check the positions and playstyles against the role you need. Face stats alone do not show every in-game attribute. A higher overall rating does not guarantee a better fit.'))
        if stats:
            weakest = stats[-1]
            result.insert(3, scene('detail','THE TRADE-OFF', f"The lowest recorded face stat is {weakest[1]} {weakest[0]}. Compare the full set of attributes with your current player. Focus on the numbers that actually matter for the position, rather than just the overall rating."))
        if len(bins)>1:
            change = (bins[-1]['median']/bins[0]['median']-1)*100
            result.append(scene('bins','PRICE MOVEMENT', f"Across the observed dates, the daily median listing moved {'up' if change>=0 else 'down'} {abs(change):.1f} percent. That is a historical comparison, not a prediction. There may be gaps in the captured market data.", data=bins))
        if sales:
            last=sales[-1]
            result.append(scene('sales','WHAT ACTUALLY SOLD', f"The latest observed day contains {last['observations']} captured sales, with a median of {number(last['median'])} coins. These are sampled transactions, not the entire market. Listing prices and completed sales tell different stories.", data=sales))
        else:
            result.append(scene('missing','SALES NOT AVAILABLE','We do not have a recent completed sale sample for this selection. A listing is not proof of a sale. Check current listings and compare recent transactions before committing coins.'))
        if not stats or len(bins)<2:
            result.append(scene('profile','WHAT TO CHECK NEXT','Look at the current buy now price and compare several listings rather than relying on a single observation. For gameplay, check the detailed attributes, preferred foot and the roles that suit your formation.'))
        result.append(scene('profile','BEFORE YOU BUY','Compare the alternatives in the same position. Remember the transfer market tax when evaluating a trade, and do not assume the next price will match the previous one. Build the decision around your own squad and budget.'))
    result.append(scene('outro','BUY OR WAIT?', ('Would you pay that, or put the coins into the rest of your team?' if price else 'Would this card get into your starting eleven?')))
    return result

TOPICS = {
    'risers': ('Market risers', 'Three cards climbing in price'),
    'fallers': ('Market fallers', 'Three cards getting cheaper'),
    'profits': ('Recent trade results', 'Tracked entries and exits after tax'),
    'volume': ('Most traded', 'Cards with the most captured sales'),
    'budget': ('Budget watch', 'Popular cards under 50,000 coins'),
    'promo': ('Promo watch', 'Recently tracked special cards'),
}

def topic_rows(topic, platform):
    if topic not in TOPICS or platform not in ('ps5','pc'):
        raise ValueError('Invalid video category')
    table = 'futbot_pc_bin_history' if platform == 'pc' else 'futgg_bin_history'
    if topic in ('risers','fallers'):
        order = 'metric DESC' if topic=='risers' else 'metric ASC'
        direction = '> 0' if topic=='risers' else '< 0'
        sql = f"""
        WITH daily AS (
          SELECT source_card_id, (captured_at AT TIME ZONE 'UTC')::date AS day,
                 percentile_cont(0.5) WITHIN GROUP (ORDER BY lowest_bin) AS price
          FROM {table} WHERE game_year=%s AND platform=%s AND lowest_bin>0
            AND captured_at >= now()-interval '48 hours'
          GROUP BY 1,2 HAVING count(*)>=3
        ), changes AS (
          SELECT source_card_id, (array_agg(price ORDER BY day))[1] AS before,
                 (array_agg(price ORDER BY day DESC))[1] AS price
          FROM daily GROUP BY 1 HAVING count(*)>=2 AND max(day)=(now() AT TIME ZONE 'UTC')::date
        )
        SELECT p.source_card_id, p.name, p.rating, c.price, c.before,
               100*(c.price/c.before-1) AS metric
        FROM changes c JOIN futgg_players p USING(source_card_id)
        WHERE p.game_year=%s AND p.is_active AND p.name IS NOT NULL AND c.before>=1000
          AND 100*(c.price/c.before-1) {direction}
        ORDER BY {order} LIMIT 12"""
        args=(YEAR,platform,YEAR)
    elif topic=='profits':
        if platform!='ps5': raise ValueError('Tracked recommendation outcomes are Console-only; choose Console for this category.')
        sql="""SELECT p.source_card_id,p.name,p.rating,o.entry_price AS before,
               o.realised_sell_price AS price,o.net_profit_after_tax AS metric
        FROM futgg_recommendation_outcomes o JOIN futgg_players p USING(source_card_id)
        WHERE p.game_year=%s AND o.graded_at>=now()-interval '7 days'
          AND o.entry_achieved AND o.exit_achieved AND o.net_profit_after_tax>0
          AND o.entry_price>0 AND o.realised_sell_price>0 AND p.name IS NOT NULL
        ORDER BY o.graded_at DESC LIMIT 30"""
        args=(YEAR,)
    elif topic in ('volume','budget'):
        cap='AND h.sold_price<=50000' if topic=='budget' else ''
        sql=f"""SELECT p.source_card_id,p.name,p.rating,count(*) AS metric,
          percentile_cont(0.5) WITHIN GROUP (ORDER BY h.sold_price) AS price
        FROM futgg_sales_history h JOIN futgg_players p USING(source_card_id)
        WHERE h.game_year=%s AND h.platform=%s AND p.game_year=%s
          AND h.approximate_sold_at>=now()-interval '24 hours' AND h.sold_price>0
          AND p.name IS NOT NULL {cap}
        GROUP BY p.source_card_id,p.name,p.rating ORDER BY metric DESC LIMIT 12"""
        args=(YEAR,platform,YEAR)
    else:
        sql="""SELECT source_card_id,name,rating,coalesce(released_at,first_seen_at) AS tracked
        FROM futgg_players WHERE game_year=%s AND is_active AND name IS NOT NULL
          AND rating>=80 AND lower(coalesce(rarity,'')) NOT IN ('rare','common','gold rare','gold common','')
          AND coalesce(released_at,first_seen_at)>=now()-interval '7 days'
          AND (released_at IS NULL OR released_at<=now())
        ORDER BY coalesce(released_at,first_seen_at) DESC,rating DESC LIMIT 12"""
        args=(YEAR,)
    with db_connect() as db:
        return db.execute(sql,args).fetchall()

def topic_plan(topic, platform, fmt):
    selected=[]; seen=set()
    for row in topic_rows(topic,platform):
        if row['source_card_id'] in seen: continue
        seen.add(row['source_card_id'])
        matches=cards(card_id=row['source_card_id'])
        if not matches: continue
        try: art,url=card_art(matches[0])
        except Exception: continue
        selected.append((row,matches[0],art))
        if len(selected)==(5 if fmt=='long' else 3): break
    if len(selected)<2: raise ValueError('Not enough qualifying cards with artwork for this category.')
    title=TOPICS[topic][0]
    label='PC' if platform=='pc' else 'console'
    intro={'risers':f'Prices are climbing on {label}. Here are a few cards worth keeping an eye on.',
           'fallers':f'Looking for a cheaper pickup on {label}? These cards have dropped in our recent price samples.',
           'profits':'Here are some recent tracked trade results, with the five percent market tax already taken off.',
           'volume':f'Which cards are changing hands? Here are some of the busiest in our {label} sales sample.',
           'budget':f'Working with fifty thousand coins? Here are some popular cards from our recent {label} sales sample.',
           'promo':'Here are some special cards we have recently picked up in the tracker.'}[topic]
    result=[scene('topic_intro',title,intro)]
    for row,card,art in selected:
        name=card['name']; price=spoken_price(row['price']) if row.get('price') else ''
        if topic in ('risers','fallers'):
            metric=f"{float(row['metric']):+.1f}%"; detail=f"{number(row['before'])} → {number(row['price'])} coins"
            line=f"{name}, {'up' if row['metric']>0 else 'down'} around {abs(float(row['metric'])):.0f} percent to {price} coins."
        elif topic=='profits':
            metric='+'+number(row['metric']); detail='COINS AFTER TAX'
            line=f"{name}: tracked entry at {spoken_price(row['before'])}, exit at {price}. That's {spoken_price(row['metric'])} coins after tax."
        elif topic in ('volume','budget'):
            metric=number(row['metric'])+' SALES'; detail=number(row['price'])+' COIN MEDIAN'
            line=f"{name}, around {price} coins, with {row['metric']} sales captured in the last day."
        else:
            metric=str(card['rating'])+' RATED'; detail=card.get('rarity') or 'SPECIAL CARD'
            line=f"{name}, {card['rating']} rated. One of the special cards we've recently tracked."
        if fmt=='long':
            line += {'risers':' That is a change in sampled asking prices, not a guaranteed sale.','fallers':' Check the current listings before jumping in; a drop can keep going.','profits':' This is a tracked recommendation outcome, not a claim that we personally made the trade.','volume':' That is the captured sample, not the total number of sales on the market.','budget':' Check the current price and whether the card fits your team before buying.','promo':' The tracking date is not necessarily the release date.'}[topic]
        result.append(scene('topic_card',title,line,topic_name=name,metric=metric,detail=detail,topic_art=art))
    result.append(scene('topic_intro','YOUR CALL','Which one are you keeping an eye on? Let us know in the comments.'))
    if fmt=='long' and sum(len(x['narration'].split()) for x in result)<145:
        raise ValueError('Not enough qualifying data for a long video. Try short format.')
    return title,result

def custom_plan(title, subtitle, script):
    sentences = re.split(r'(?<=[.!?])\s+', script.strip())
    groups, current = [], ''
    for sentence in sentences:
        for start in range(0,len(sentence.split()),32):
            part = ' '.join(sentence.split()[start:start+32])
            if current and len((current+' '+part).split())>32:
                groups.append(current); current=''
            current = (current+' '+part).strip()
    if current: groups.append(current)
    return [scene('custom', title if i==0 else subtitle, g) for i,g in enumerate(groups)]

@lru_cache(maxsize=128)
def font(size, bold=True):
    name = 'DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf'
    return ImageFont.truetype(str(FONT_DIR/name), size)

def fit(draw, value, size, width):
    value = str(value)
    while size>20 and draw.textlength(value,font=font(size))>width:
        size-=2
    return font(size)

def text_at(d, xy, value, size, color='white', width=920, anchor='la'):
    d.text(xy,str(value),font=fit(d,value,size,width),fill=color,anchor=anchor)

def lines(d, value, width, size):
    result=[]; current=''
    for word in str(value).split():
        test=(current+' '+word).strip()
        if current and d.textlength(test,font=font(size))>width:
            result.append(current); current=word
        else: current=test
    if current: result.append(current)
    return result

@lru_cache(maxsize=1)
def background():
    im=Image.new('RGB',(W,H))
    # Soft teal radial lighting, angular editorial graphics.
    a=np.zeros((H,W,3),dtype=np.uint8)
    yy,xx=np.ogrid[:H,:W]
    glow=np.maximum(0,1-np.sqrt(((xx-550)/850)**2+((yy-750)/1000)**2))
    a[:,:,0]=8+glow*10; a[:,:,1]=16+glow*40; a[:,:,2]=23+glow*43
    im=Image.fromarray(a); d=ImageDraw.Draw(im)
    for x in range(-1200,1800,145):
        d.line((x,1430,x+1050,380),fill='#19333d',width=2)
    d.polygon([(0,0),(1080,0),(1080,160),(0,340)],fill='#0b1820')
    d.polygon([(0,1480),(1080,1350),(1080,1920),(0,1920)],fill='#09141c')
    return im

def paste_art(im, art, center, bounds):
    if art is None: return
    pic=art.copy(); pic.thumbnail(bounds, Image.Resampling.LANCZOS)
    # Upscale small R2 imagery with high quality resampling.
    scale=min(bounds[0]/pic.width,bounds[1]/pic.height)
    if scale>1: pic=pic.resize((round(pic.width*scale),round(pic.height*scale)),Image.Resampling.LANCZOS)
    x=int(center[0]-pic.width/2); y=int(center[1]-pic.height/2)
    im.paste(pic,(x,y),pic)

def chart(d, data, kind, platform, phase=1.0):
    vals=[float(r['median']) for r in data]
    low, high=min(vals), max(vals)
    pad=max((high-low)*.12, high*.015,1)
    lower=max(0,low-pad); upper=high+pad
    x0,x1,y0,y1=190,875,880,1240
    for v in [lower,(lower+upper)/2,upper]:
        y=round(y1-(v-lower)/(upper-lower)*(y1-y0))
        d.line((x0,y,x1,y),fill='#36505b',width=2)
        text_at(d,(175,y),number(v),28,MUTED,140,'rm')
    span=max((data[-1]['day']-data[0]['day']).days,1)
    pts=[(round(x0+(x1-x0)*(r['day']-data[0]['day']).days/span),
          round(y1-(float(r['median'])-lower)/(upper-lower)*(y1-y0))) for r in data]
    # Avoid interpolating across dates with missing observations.
    reveal=x0+(x1-x0)*phase
    for i in range(1,len(pts)):
        a,b=pts[i-1],pts[i]
        if a[0]<reveal and (data[i]['day']-data[i-1]['day']).days == 1:
            t=min(1,(reveal-a[0])/max(1,b[0]-a[0]))
            end=(round(a[0]+(b[0]-a[0])*t),round(a[1]+(b[1]-a[1])*t))
            d.line((a,end),fill=ACCENT,width=9)
    for x,y in pts:
        if x<=reveal: d.ellipse((x-7,y-7,x+7,y+7),fill=ACCENT)
    if pts[-1][0]<=reveal:
        d.ellipse((pts[-1][0]-14,pts[-1][1]-14,pts[-1][0]+14,pts[-1][1]+14),outline='white',width=4)
    text_at(d,(x0,1266),data[0]['day'].strftime('%d %b'),28,MUTED)
    if len(data)>1: text_at(d,(x1,1266),data[-1]['day'].strftime('%d %b'),28,MUTED,200,'ra')
    text_at(d,(80,1325),f"{platform_label(platform)}  •  DAILY MEDIAN {'LISTING' if kind=='bins' else 'RECORDED SALE'} (UTC)",30,MUTED,850)

def frame(s, card, art, logo, platform, index, total, phase=1.0):
    im=background().copy(); d=ImageDraw.Draw(im)
    if logo is not None:
        mark=logo.copy(); mark.thumbnail((74,74)); im.paste(mark,(64,76),mark)
    text_at(d,(152 if logo is not None else 66,88),'EAFC.LIVE',48)
    text_at(d,(915,99),f'FC{YEAR}  /  {platform_label(platform)}',30,ACCENT,350,'ra')
    d.rectangle((65,177,915,183),fill='#37525c')
    d.rectangle((65,177,65+850*(index+1)/total,183),fill=ACCENT)
    text_at(d,(66,218),s['headline'].upper(),55,ACCENT,850)
    kind=s['kind']; name=card['name'] if card else s['headline']
    if kind=='topic_card':
        text_at(d,(65,320),s['topic_name'],76,'white',850)
        paste_art(im,s['topic_art'],(490,800+int((1-phase)*45)),(680,740))
        text_at(d,(490,1220),s['metric'],105,ACCENT,850,'mm')
        text_at(d,(490,1340),s['detail'],40,MUTED,850,'mm')
    elif kind in ('hero','outro','missing'):
        text_at(d,(64,310),name,91,'white',850)
        if card:
            promo=card.get('squad') or card.get('rarity') or 'ULTIMATE TEAM'
            text_at(d,(68,414),str(promo).upper(),37,MUTED,835)
            paste_art(im,art,(500,900+int((1-phase)*55)),(780,940))
        if kind=='missing':
            d.rounded_rectangle((85,1300,915,1410),radius=25,fill='#19313d',outline=ACCENT,width=2)
            text_at(d,(500,1355),'NO RECENT MARKET SAMPLE',41,'white',780,'mm')
        elif kind=='outro': text_at(d,(500,1360),'BUY  /  WAIT',65,ACCENT,780,'mm')
    elif kind in ('stats','detail','profile'):
        text_at(d,(65,310),name,75,'white',850)
        paste_art(im,art,(285,750),(470,650))
        raw=card.get('raw') or {}
        if kind=='profile':
            entries=[('SKILLS',raw.get('skill_moves')),('WEAK FOOT',raw.get('weak_foot')),('FOOT',raw.get('foot')),('POSITION',card.get('primary_position'))]
            entries=[(k,v) for k,v in entries if v is not None]
        else:
            entries=sorted(stats_for(card),key=lambda item:item[1],reverse=kind=='stats')[:4]
        for i,(key,val) in enumerate(entries):
            y=490+i*168
            text_at(d,(550,y),key.upper(),31,MUTED,345)
            text_at(d,(550,y+41),val,78,ACCENT if i==0 else 'white',345)
            if isinstance(val,int) and kind!='profile':
                d.rounded_rectangle((550,y+125,895,y+138),radius=6,fill='#334952')
                d.rounded_rectangle((550,y+125,550+max(2,345*val/99*phase),y+138),radius=6,fill=ACCENT)
        text_at(d,(67,1230), 'COMPARE THE FULL CARD',42,MUTED,850)
    elif kind in ('bins','sales'):
        data=s['data']; latest=data[-1]
        paste_art(im,art,(780,515),(270,365))
        text_at(d,(68,322),name,64,'white',600)
        text_at(d,(68,452),number(latest['median']),112,ACCENT,550)
        text_at(d,(72,585),'COINS  /  '+latest['day'].strftime('%d %b').upper(),36,MUTED,560)
        if len(data)>1:
            change=(latest['median']/data[0]['median']-1)*100
            text_at(d,(69,685),f'{change:+.1f}%  SINCE {data[0]["day"].strftime("%d %b").upper()}',42,ACCENT if change>=0 else '#ff997f',790)
        else: text_at(d,(69,685),'ONE OBSERVED DAY',38,MUTED)
        chart(d,data,kind,platform,phase)
    else:
        y=460
        for line in lines(d,s['headline'].upper(),850,104)[:5]:
            text_at(d,(70,y),line,104,'white',850); y+=122
        text_at(d,(70,1190),'EAFC.LIVE',55,ACCENT)
    # Captions are added after camera motion, in social-video safe area.
    d.rounded_rectangle((65,1455,915,1615),radius=24,fill='#091117',outline='#38515a',width=2)
    text_at(d,(65,1670),'EAFC.LIVE',32,MUTED)
    return im

def caption_groups(text):
    words=text.split()
    # Keep 3–5 words where possible, no hanging single word at the end.
    out=[]
    while words:
        count=4 if len(words)>5 else len(words)
        if len(words)==6: count=3
        out.append(' '.join(words[:count])); words=words[count:]
    return out

def caption_times(text, seconds):
    groups=caption_groups(text)
    weights=[max(1,sum(len(w.strip('.,!?')) for w in g.split())) for g in groups]
    total=sum(weights); elapsed=0; result=[]
    for g,w in zip(groups,weights):
        end=elapsed+seconds*w/total
        result.append((elapsed,end,g)); elapsed=end
    return result

def ass_time(seconds):
    cs=max(0,round(seconds*100)); h,cs=divmod(cs,360000); m,cs=divmod(cs,6000); s,cs=divmod(cs,100)
    return f'{h}:{m:02}:{s:02}.{cs:02}'

def ass_file(path,text,seconds):
    header="""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,DejaVu Sans,52,&H0050FFAA,&H00FFFFFF,&H00101010,&H00101010,-1,0,0,0,100,100,0,0,1,2,0,5,70,170,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events=[]
    for start,end,group in caption_times(text,seconds):
        # Prevent ASS override tags and newlines from custom input.
        safe=group.replace('\\','/').replace('{','(').replace('}',')')
        # Two compact lines only when necessary; scale unusually long groups to fit.
        d=ImageDraw.Draw(Image.new('RGB',(1,1)))
        size=52
        while size>26 and d.textlength(safe,font=font(size))>785: size-=2
        events.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Caption,,0,0,0,,{{\\pos(490,1535)\\fs{size}}}{safe}")
    path.write_text(header+'\n'.join(events)+'\n',encoding='utf-8')

def run(*args, cwd=None):
    result=subprocess.run(args,cwd=cwd,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=900)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors='replace')[-750:])
 
def synthesize(text, speed):
    global pipeline
    from kokoro import KPipeline
    if pipeline is None:
        pipeline=KPipeline(lang_code='b',repo_id='hexgrad/Kokoro-82M',device='cpu')
    chunks=[np.asarray(a,dtype=np.float32) for _,_,a in pipeline(text,voice=os.getenv('STUDIO_VOICE','bm_george'),speed=speed) if a is not None]
    if not chunks: raise ValueError('No narration generated')
    return np.concatenate(chunks)

def write_wav(path, samples):
    with wave.open(str(path),'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
        w.writeframes((np.clip(samples,-1,1)*32767).astype('<i2').tobytes())

def render_video(target, scenes, card, art, logo, platform, format_name, status=lambda x:None, voice=synthesize):
    """Preflight speech, then use FFmpeg motion + timed captions; one final audio mux."""
    speed=1.06 if format_name=='short' else 1.0
    tracks=[]
    for i,s in enumerate(scenes):
        status(f'Narration {i+1}/{len(scenes)}')
        wav=voice(speech_text(s['narration']),speed)
        # Small natural beat at each cut. Frame-align audio to avoid concat drift.
        frames=max(1,math.ceil((len(wav)+3600)/1000))
        tracks.append(np.pad(wav,(0,frames*1000-len(wav))))
    seconds=sum(map(len,tracks))/24000
    if format_name=='long' and seconds<61:
        raise ValueError(f'Narration is {seconds:.1f}s. Add original commentary to reach 61 seconds.')
    if format_name=='short' and seconds>45:
        raise ValueError(f'Short narration is {seconds:.1f}s. Shorten commentary or select long format.')
    with tempfile.TemporaryDirectory() as temp:
        p=Path(temp)
        for i,(s,wav) in enumerate(zip(scenes,tracks)):
            status(f'Animating scene {i+1}/{len(scenes)}')
            count=len(wav)//1000
            # Animate artwork entrance, stat bars and chart reveal at 8 fps,
            # then hold the last pose under a continuous 24 fps camera move.
            poses=min(7,max(2,math.ceil(count/3)))
            for j in range(poses):
                phase=1-(1-j/(poses-1))**2
                frame(s,card,art,logo,platform,i,len(scenes),phase).save(p/f'pose-{j:02}.png')
            ass_file(p/'caption.ass',s['narration'],len(wav)/24000-.15)
            zoom="1.015+0.035*on/"+str(max(1,count-1)) if i%2==0 else "1.05-0.035*on/"+str(max(1,count-1))
            vf=f"fps=24,tpad=stop_mode=clone:stop_duration={count/FPS:.3f},scale=1440:2560,zoompan=z='{zoom}':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=1:s=1080x1920:fps=24,setsar=1,ass=caption.ass,format=yuv420p"
            run('ffmpeg','-v','error','-y','-filter_threads','2','-framerate','8','-i','pose-%02d.png','-vf',vf,
                '-frames:v',str(count),'-c:v','libx264','-preset','veryfast','-crf','19','-threads','2',f'{i:03}.mp4',cwd=p)
            for j in range(poses): (p/f'pose-{j:02}.png').unlink()
        (p/'concat.txt').write_text(''.join(f"file '{i:03}.mp4'\n" for i in range(len(scenes))))
        write_wav(p/'voice.wav',np.concatenate(tracks))
        run('ffmpeg','-v','error','-y','-f','concat','-safe','0','-i','concat.txt','-i','voice.wav',
            '-map','0:v:0','-map','1:a:0','-c:v','copy','-c:a','aac','-b:a','160k','-ar','48000',
            '-movflags','+faststart',str(p/'final.mp4'),cwd=p)
        # Atomic publication, even when OUTPUT_DIR is on a separate mount.
        import shutil
        partial=target.with_suffix('.part')
        try:
            shutil.copyfile(p/'final.mp4',partial)
            partial.replace(target)
        finally: partial.unlink(missing_ok=True)
    return seconds

PAGE = """<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>EAFC Studio</title>
<style>
:root{color-scheme:dark;--bg:#09141c;--panel:#14252e;--accent:#aaff50;--muted:#b4c9cb}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:white;font:16px system-ui}main{max-width:1140px;margin:auto;padding:28px 18px 70px}header{display:flex;align-items:center;gap:12px;margin-bottom:24px}header img{width:52px;height:52px}h1{margin:0;font-size:26px;letter-spacing:-1px}h2{font-size:21px;margin:26px 0 12px}small,.muted{color:var(--muted)}.panel,article{background:var(--panel);border:1px solid #30434d;border-radius:16px;padding:16px}form{margin:0}label{display:block;color:var(--muted);font-size:14px;margin:10px 0 5px}input,select,textarea,button{font:inherit;border-radius:8px;padding:11px;color:white;background:#0b1820;border:1px solid #42606c;width:100%;min-width:0}button{background:var(--accent);color:#101b12;font-weight:750;border:none;cursor:pointer;margin-top:10px}a{color:var(--accent)}.controls{display:grid;grid-template-columns:2fr 1fr 1fr auto;gap:10px;align-items:end}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:12px}.card img{height:210px;width:100%;object-fit:contain;display:block}.card h3{margin:10px 0 3px;font-size:18px}.card p{margin:4px 0;font-size:14px}.story{display:grid;grid-template-columns: repeat(auto-fill,minmax(225px,1fr));gap:14px}.story img{width:100%;height:auto;border-radius:10px;display:block}.story textarea{margin-top:8px;min-height:128px}.notice{padding:12px;border:1px solid #fed38b;border-radius:8px;background:#352b20;margin:10px 0}.job{display:flex;gap:12px;align-items:center;flex-wrap:wrap;padding:10px 0;border-bottom:1px solid #30434d}video{max-width:100%;width:290px;display:block;margin-top:10px}.wide{max-width:480px}.row{display:flex;gap:12px;align-items:center;flex-wrap:wrap}@media(max-width:650px){.controls{grid-template-columns:1fr 1fr}.controls div:first-child{grid-column:span 2}.controls button{grid-column:span 2}.grid{grid-template-columns:repeat(2,minmax(0,1fr))}.card{padding:10px}.card img{height:165px}}
</style></head><body><main>
<header><img src="{{url_for('brand_logo')}}" alt="" onerror="this.hidden=true"><div><h1>EAFC<span style="color:var(--accent)">.STUDIO</span></h1><small>FC{{year}} · Local video production</small></div></header>
{% if error %}<div class=notice>{{error}}</div>{% endif %}
{% if preview %}
<a href="{{url_for('home',q=q,platform=preview.platform,format=preview.format)}}">← Back to library</a>
<h2>{{preview.title}}</h2><p class=muted>{{preview.format|capitalize}} · {{preview.platform|upper}} · {{preview.scenes|length}} scenes · {{preview.words}} words</p>
{% if preview.art_url %}<p>Card artwork verified · {{preview.art_url}}</p>{% endif %}
<p class=muted>Preview the actual render layouts and edit the narration for each scene. Captions use compact phrases and are timed to the generated voice. Preview images show the layout before animation.</p>
<form method=post action="{{url_for('render_submit')}}"><input type=hidden name=token value="{{token}}"><input type=hidden name=preview_id value="{{preview.id}}">
<div class=story>{% for s in preview.scenes %}<article><img src="{{preview.images[loop.index0]}}" alt="{{s.headline}}"><label for="scene{{loop.index0}}">{{s.headline}}</label><textarea id="scene{{loop.index0}}" name="narration" maxlength=850 required>{{s.narration}}</textarea></article>{% endfor %}</div>
<button type=submit>Render {{'61+ second' if preview.format=='long' else 'short'}} video</button></form>
{% else %}
<form class="panel controls" method=get><div><label for=q>Search cards</label><input id=q name=q value="{{q}}" placeholder="Player or promo"></div><div><label for=market>Market</label><select id=market name=platform><option value=ps5 {{'selected' if platform=='ps5'}}>Console</option><option value=pc {{'selected' if platform=='pc'}}>PC</option></select></div><div><label for=format>Video length</label><select id=format name=format><option value=short {{'selected' if format=='short'}}>Short (typically 15–45s)</option><option value=long {{'selected' if format=='long'}}>Long (61+s)</option></select></div><button>Search / apply</button></form>
<h2>Video ideas</h2><div class=grid>{% for key,topic in topics.items() %}<article><h3>{{topic[0]}}</h3><p class=muted>{{topic[1]}}</p><form method=post action="{{url_for('preview_submit')}}"><input type=hidden name=token value="{{token}}"><input type=hidden name=platform value="{{platform}}"><input type=hidden name=format value="{{format}}"><input type=hidden name=topic value="{{key}}"><button>Generate preview</button></form></article>{% endfor %}</div><h2>Card library</h2>
{% if not cards and not error %}<p>No eligible cards found for FC{{year}}.</p>{% endif %}
<div class=grid>{% for c in cards %}<article class=card>{% if c.thumb %}<img loading=lazy src="{{c.thumb}}" alt="{{c.name}} card" onerror="this.hidden=true">{% endif %}<h3>{{c.name}} · {{c.rating or '—'}}</h3><p>{{c.primary_position or ''}} · {{c.squad or c.rarity or 'Ultimate Team'}}</p>{% if c.released_at %}<small>Released {{c.released_at.strftime('%d %b %Y')}}</small>{% elif c.first_seen_at %}<small>First tracked {{c.first_seen_at.strftime('%d %b %Y')}}</small>{% endif %}
<form method=post action="{{url_for('preview_submit')}}"><input type=hidden name=token value="{{token}}"><input type=hidden name=q value="{{q}}"><input type=hidden name=platform value="{{platform}}"><input type=hidden name=format value="{{format}}"><input type=hidden name=card_id value="{{c.source_card_id}}"><button>Preview video</button></form></article>{% endfor %}</div>
<h2>Custom commentary</h2><form class=panel method=post action="{{url_for('preview_submit')}}"><input type=hidden name=token value="{{token}}"><input type=hidden name=platform value="{{platform}}"><input type=hidden name=format value="{{format}}"><label>Headline</label><input name=title required maxlength=75><label>Topic</label><input name=subtitle required maxlength=100><label>Narration (short: 35–90 words; long: 160–280 words)</label><textarea name=script rows=5 required maxlength=2500></textarea><button>Preview custom video</button></form>
{% endif %}
<h2>Render queue</h2><div class=panel>{% for id,status in jobs.items() %}<div class=job><strong>{{id[:8]}}</strong><span>{{status}}</span>{% if status=='Ready' %}<a href="{{url_for('video',filename=id+'.mp4',download=1)}}">Download</a>{% endif %}</div>{% else %}<span class=muted>No jobs in this session.</span>{% endfor %}<p><a href="{{url_for('home',q=q,platform=platform,format=format)}}">Refresh queue</a></p></div>
<h2>Saved videos</h2><div class=panel>{% for file in videos %}<div class=job><span>{{file}}</span><a href="{{url_for('video',filename=file)}}">Watch</a><a href="{{url_for('video',filename=file,download=1)}}">Download</a></div>{% else %}<span class=muted>No saved videos yet.</span>{% endfor %}</div>
</main></body></html>"""

def storyboard_jpeg(p,index):
    s=p['scenes'][index]
    im=frame(s,p['card'],p['art'],p['logo'],p['platform'],index,len(p['scenes']))
    d=ImageDraw.Draw(im); groups=caption_groups(s['narration'])
    if groups: text_at(d,(490,1535),groups[0],52,ACCENT,785,'mm')
    im.thumbnail((540,960),Image.Resampling.LANCZOS)
    output=BytesIO(); im.save(output,format='JPEG',quality=88); output.seek(0)
    return output

def create_app():
    from flask import Flask, request, render_template_string, send_from_directory, abort, redirect, url_for, send_file
    app=Flask(__name__)
    app.config['MAX_CONTENT_LENGTH']=32768
    password=os.environ['STUDIO_PASSWORD']
    if not password: raise ValueError('STUDIO_PASSWORD must not be empty')
    token=secrets.token_urlsafe(32)
    previews={}
    preview_lock=threading.Lock()
    OUT.mkdir(parents=True,exist_ok=True)

    def auth(fn):
        @wraps(fn)
        def wrapped(*a,**kw):
            creds=request.authorization
            if not creds or not secrets.compare_digest((creds.password or '').encode(),password.encode()):
                return 'Authentication required',401,{'WWW-Authenticate':'Basic realm="EAFC Studio"'}
            return fn(*a,**kw)
        return wrapped

    def verify():
        if not secrets.compare_digest(request.form.get('token','').encode(),token.encode()): abort(403)

    def options(values):
        platform=values.get('platform',DEFAULT_PLATFORM)
        fmt=values.get('format','short')
        if platform not in ('ps5','pc') or fmt not in ('short','long'): abort(400)
        return platform,fmt

    def page(data=None,error=None,preview=None,platform=DEFAULT_PLATFORM,fmt='short',q=''):
        return render_template_string(PAGE,cards=data or [],error=error,preview=preview,
            platform=platform,format=fmt,q=q,year=YEAR,token=token,jobs=dict(jobs),topics=TOPICS,
            videos=sorted((p.name for p in OUT.glob('*.mp4')),reverse=True))

    def get_preview(id):
        with preview_lock:
            p=previews.get(id)
            if not p or (datetime.now(timezone.utc)-p['created']).total_seconds()>3600: abort(404,'Preview expired. Create a new preview.')
            return p

    @app.get('/')
    @auth
    def home():
        platform,fmt=options(request.args); q=request.args.get('q','')[:100]
        try:
            data=cards(q)
            for c in data:
                candidates=art_candidates(c)
                c['thumb']=candidates[0] if candidates else None
            return page(data,platform=platform,fmt=fmt,q=q)
        except Exception:
            LOG.exception('Card library lookup failed')
            return page(error='Database unavailable; check connection and schema.',platform=platform,fmt=fmt,q=q)

    @app.post('/preview')
    @auth
    def preview_submit():
        verify(); platform,fmt=options(request.form); q=request.form.get('q','')[:100]
        try:
            card=art=art_url=None
            if request.form.get('topic'):
                title,scenes=topic_plan(request.form['topic'],platform,fmt)
            elif request.form.get('card_id'):
                matches=cards(card_id=int(request.form['card_id']))
                if not matches: raise ValueError('Card not found')
                card=matches[0]
                art,art_url=card_art(card)
                for key,sales in [('bins',False),('sales',True)]:
                    try: card[key]=history(card,platform,sales)
                    except Exception:
                        LOG.exception('Market history lookup failed: %s', key)
                        card[key]=[]
                scenes=plan(card,platform,fmt)
                title=card['name']
            else:
                title=request.form.get('title','').strip(); subtitle=request.form.get('subtitle','').strip(); script=request.form.get('script','').strip()
                count=len(script.split())
                if not title or len(title)>75 or not subtitle or len(subtitle)>100 or len(script)>2500 or not ((35<=count<=90) if fmt=='short' else (160<=count<=280)):
                    raise ValueError('Check headline, topic and narration length for the selected format.')
                scenes=custom_plan(title,subtitle,script)
            id=uuid.uuid4().hex
            p=dict(id=id,title=title,scenes=scenes,card=card,art=art,art_url=art_url,logo=site_logo(),
                platform=platform,format=fmt,created=datetime.now(timezone.utc),q=q,
                words=sum(len(s['narration'].split()) for s in scenes))
            p['images'] = []
            for i, scene_item in enumerate(scenes):
                image_bytes = storyboard_jpeg(p, i).getvalue()
                p['images'].append('data:image/jpeg;base64,' + base64.b64encode(image_bytes).decode('ascii'))
            with preview_lock:
                while len(previews)>=6: previews.pop(next(iter(previews)))
                previews[id]=p
            return redirect(url_for('preview_page',preview_id=id))
        except Exception as exc:
            LOG.exception('Preview preparation failed')
            return page(error=str(exc)[:280] if isinstance(exc,ValueError) else 'Could not prepare preview; check database and service logs.',platform=platform,fmt=fmt,q=q),422

    @app.get('/preview/<preview_id>')
    @auth
    def preview_page(preview_id):
        p=get_preview(preview_id)
        return page(preview=p,platform=p['platform'],fmt=p['format'],q=p['q'])

    @app.get('/preview/<preview_id>/<int:index>.jpg')
    @auth
    def preview_image(preview_id,index):
        p=get_preview(preview_id)
        if not 0<=index<len(p['scenes']): abort(404)
        return send_file(storyboard_jpeg(p,index),mimetype='image/jpeg',max_age=0)

    @app.post('/render')
    @auth
    def render_submit():
        verify()
        p=get_preview(request.form.get('preview_id',''))
        narrations=request.form.getlist('narration')
        if len(narrations)!=len(p['scenes']) or any(not s.strip() or len(s)>850 for s in narrations): abort(400,'Check scene narration')
        words=sum(len(s.split()) for s in narrations)
        if not ((30<=words<=105) if p['format']=='short' else (145<=words<=300)):
            abort(400,'Short format requires 30–105 words; long format requires 145–300 words.')
        scenes=[{**s,'narration':n.strip()} for s,n in zip(p['scenes'],narrations)]
        if not lock.acquire(blocking=False): abort(409,'A render is already running. Try again when it completes.')
        job=uuid.uuid4().hex; jobs[job]='Queued'
        def work():
            try:
                duration=render_video(OUT/(job+'.mp4'),scenes,p['card'],p['art'],p['logo'],p['platform'],p['format'],
                                      status=lambda s:jobs.__setitem__(job,s))
                (OUT/(job+'.json')).write_text(json.dumps(dict(title=p['title'],duration=duration,
                    format=p['format'],platform=p['platform'],artwork=p['art_url'],scenes=[{k:v for k,v in s.items() if k not in ('data','topic_art')} for s in scenes]),ensure_ascii=False))
                jobs[job]='Ready'
            except Exception as exc:
                LOG.exception('Render failed')
                jobs[job]='Failed: '+str(exc)[:280]
            finally: lock.release()
        try: threading.Thread(target=work,daemon=True).start()
        except Exception:
            lock.release(); jobs[job]='Failed to start'; raise
        return redirect(url_for('home',q=p['q'],platform=p['platform'],format=p['format']))

    @app.get('/brand-logo')
    @auth
    def brand_logo():
        logo=site_logo()
        if logo is None: abort(404)
        output=BytesIO(); logo.save(output,format='PNG'); output.seek(0)
        return send_file(output,mimetype='image/png',max_age=86400)

    @app.get('/video/<filename>')
    @auth
    def video(filename):
        if not re.fullmatch(r'[a-f0-9]{32}\.mp4',filename): abort(404)
        return send_from_directory(OUT,filename,as_attachment=request.args.get('download')=='1')

    return app

if __name__=='__main__':
    from gunicorn.app.base import BaseApplication
    app=create_app()
    class Server(BaseApplication):
        def load_config(self):
            for k,v in {'bind':'0.0.0.0:8080','workers':1,'threads':4,'timeout':120}.items(): self.cfg.set(k,v)
        def load(self): return app
    Server().run()
