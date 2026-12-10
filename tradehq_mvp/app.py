import os, re, secrets, json, time
from contextlib import asynccontextmanager
from pathlib import Path
import asyncpg, httpx
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request, HTTPException, Form, UploadFile, File
from fastapi.responses import FileResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware
from pydantic import BaseModel, Field

@asynccontextmanager
async def lifespan(app):
    app.state.db = await asyncpg.create_pool(os.environ["TRADEHQ_DATABASE_URL"])
    app.state.market = await asyncpg.create_pool(os.environ["MARKET_DATABASE_URL"], min_size=1,max_size=5)
    app.state.cipher = Fernet(os.environ["WEBHOOK_ENCRYPTION_KEY"])
    await app.state.db.execute("""CREATE TABLE IF NOT EXISTS destinations(id bigserial primary key, owner text not null, label text not null, secret text not null);
    CREATE TABLE IF NOT EXISTS trades(id bigserial primary key, owner text not null, card_id bigint not null, name text not null, platform text not null, game_year int not null, entry int not null, target int, quantity int not null, sale int, created_at timestamptz default now());
    CREATE TABLE IF NOT EXISTS posts(id bigserial primary key, owner text not null, body text not null, results jsonb not null, created_at timestamptz default now());""")
    yield
    await app.state.market.close()
    await app.state.db.close()

app=FastAPI(lifespan=lifespan)
app.add_middleware(SessionMiddleware,secret_key=os.environ["SESSION_SECRET"],https_only=os.getenv("COOKIE_SECURE","1")=="1",same_site="lax")
YEAR=int(os.getenv("GAME_YEAR","27"))
def owner(req):
    if not req.session.get("uid"): raise HTTPException(401,"Sign in with Discord")
    return req.session["uid"]
def guard(req):
    uid=owner(req)
    if not secrets.compare_digest(req.headers.get("x-csrf-token",""),req.session.get("csrf","!")): raise HTTPException(403,"Invalid CSRF token")
    return uid
@app.get("/")
async def home(): return FileResponse(Path(__file__).with_name("index.html"))
@app.get("/login")
async def login(req:Request):
    from urllib.parse import urlencode
    state=secrets.token_urlsafe(32);req.session["oauth_state"]=state
    return RedirectResponse("https://discord.com/oauth2/authorize?"+urlencode(dict(client_id=os.environ["DISCORD_CLIENT_ID"],redirect_uri=os.environ["DISCORD_REDIRECT_URI"],response_type="code",scope="identify",state=state)))
@app.get("/callback")
async def callback(req:Request,code:str,state:str):
    if not secrets.compare_digest(state,req.session.pop("oauth_state","!")): raise HTTPException(400,"Invalid state")
    async with httpx.AsyncClient(timeout=15) as c:
        token=await c.post("https://discord.com/api/oauth2/token",data=dict(client_id=os.environ["DISCORD_CLIENT_ID"],client_secret=os.environ["DISCORD_CLIENT_SECRET"],grant_type="authorization_code",code=code,redirect_uri=os.environ["DISCORD_REDIRECT_URI"]))
        token.raise_for_status()
        me=await c.get("https://discord.com/api/users/@me",headers={"Authorization":"Bearer "+token.json()["access_token"]});me.raise_for_status()
    req.session.clear();req.session.update(uid=me.json()["id"],name=me.json()["username"],csrf=secrets.token_urlsafe(32))
    return RedirectResponse("/")
@app.get("/api/me")
async def me(req:Request): return dict(id=owner(req),name=req.session["name"],csrf=req.session["csrf"])
@app.post("/api/logout")
async def logout(req:Request): guard(req);req.session.clear();return {"ok":True}
class Destination(BaseModel):
    label:str=Field(min_length=1,max_length=100)
    url:str
@app.get("/api/destinations")
async def destinations(req:Request):
    return [dict(x) for x in await app.state.db.fetch("SELECT id,label FROM destinations WHERE owner=$1 ORDER BY id",owner(req))]
@app.post("/api/destinations")
async def add_destination(req:Request,d:Destination):
    uid=guard(req)
    if not re.fullmatch(r"https://discord\.com/api/webhooks/[0-9]+/[A-Za-z0-9_-]+",d.url): raise HTTPException(400,"Use an authorised Discord webhook URL")
    async with httpx.AsyncClient(timeout=10) as c:
        res=await c.get(d.url)
        if res.status_code!=200: raise HTTPException(400,"Webhook could not be verified")
    await app.state.db.execute("INSERT INTO destinations(owner,label,secret) VALUES($1,$2,$3)",uid,d.label,app.state.cipher.encrypt(d.url.encode()).decode())
    return {"ok":True}
@app.delete("/api/destinations/{id}")
async def remove_destination(req:Request,id:int):
    await app.state.db.execute("DELETE FROM destinations WHERE id=$1 AND owner=$2",id,guard(req));return {"ok":True}
@app.get("/api/cards")
async def cards(req:Request,q:str):
    owner(req)
    if len(q.strip())<2:return []
    return [dict(x) for x in await app.state.market.fetch("""SELECT DISTINCT source_card_id AS id, COALESCE(NULLIF(display_name,''),name) AS name,rating,rarity,COALESCE(card_image_stored_url,card_image_url,player_image_url) AS image FROM futgg_market_snapshot WHERE game_year=$1 AND (display_name ILIKE $2 OR name ILIKE $2 OR source_card_id::text=$3) ORDER BY rating DESC LIMIT 25""",YEAR,"%"+q.strip()+"%",q.strip())]
class Trade(BaseModel):
    card_id:int=Field(gt=0)
    platform:str
    entry:int=Field(gt=0,le=15000000)
    target:int|None=Field(default=None,gt=0,le=15000000)
    quantity:int=Field(gt=0,le=10000)
@app.post("/api/trades")
async def add_trade(req:Request,t:Trade):
    uid=guard(req)
    if t.platform not in ("console","pc"):raise HTTPException(400,"Invalid platform")
    card=await app.state.market.fetchrow("SELECT COALESCE(NULLIF(display_name,''),name) AS name FROM futgg_market_snapshot WHERE source_card_id=$1 AND game_year=$2 LIMIT 1",t.card_id,YEAR)
    if not card:raise HTTPException(404,"Card not found")
    id=await app.state.db.fetchval("INSERT INTO trades(owner,card_id,name,platform,game_year,entry,target,quantity) VALUES($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id",uid,t.card_id,card["name"],t.platform,YEAR,t.entry,t.target,t.quantity)
    return {"id":id}
@app.get("/api/trades")
async def trades(req:Request):
    rows=[dict(x) for x in await app.state.db.fetch("SELECT * FROM trades WHERE owner=$1 ORDER BY id DESC",owner(req))]
    prices={}
    for row in rows:
        key=(row["platform"],row["game_year"],row["card_id"])
        if row["sale"] is None and key not in prices:
            table="futbot_pc_bin_history" if key[0]=="pc" else "futgg_bin_history"
            prices[key]=await app.state.market.fetchrow(f"SELECT lowest_bin,captured_at FROM {table} WHERE game_year=$1 AND source_card_id=$2 AND lowest_bin>0 ORDER BY captured_at DESC LIMIT 1",key[1],key[2])
        p=prices.get(key);row["current"]=p["lowest_bin"] if p else None;row["price_at"]=p["captured_at"] if p else None
        value=row["sale"] if row["sale"] is not None else row["current"]
        row["profit"]=(value*95//100-row["entry"])*row["quantity"] if value is not None else None
    return rows
class Sale(BaseModel): price:int=Field(gt=0,le=15000000)
@app.post("/api/trades/{id}/sell")
async def sell(req:Request,id:int,s:Sale):
    result=await app.state.db.execute("UPDATE trades SET sale=$1 WHERE id=$2 AND owner=$3 AND sale IS NULL",s.price,id,guard(req))
    if result=="UPDATE 0":raise HTTPException(404,"Open trade not found")
    return {"ok":True}
@app.get("/api/posts")
async def posts(req:Request):
    return [dict(x) for x in await app.state.db.fetch("SELECT id,body,results,created_at FROM posts WHERE owner=$1 ORDER BY id DESC LIMIT 100",owner(req))]
@app.post("/api/publish")
async def publish(req:Request,body:str=Form(""),ids:str=Form(...),image:UploadFile|None=File(None)):
    uid=guard(req)
    try: selected=list(set(int(x) for x in json.loads(ids)))
    except (ValueError,TypeError):raise HTTPException(400,"Invalid destinations")
    if not 1<=len(selected)<=20 or len(body)>2000 or not (body.strip() or image):raise HTTPException(400,"Select 1–20 destinations and enter text or an image")
    data=await image.read(8*1024*1024+1) if image else None
    if image and (len(data)>8*1024*1024 or image.content_type not in ("image/png","image/jpeg","image/webp","image/gif")):raise HTTPException(400,"Image must be PNG, JPEG, WEBP or GIF, up to 8 MB")
    rows=await app.state.db.fetch("SELECT * FROM destinations WHERE owner=$1 AND id=ANY($2::bigint[])",uid,selected)
    if len(rows)!=len(selected):raise HTTPException(403,"Unknown destination")
    results=[]
    async with httpx.AsyncClient(timeout=15) as c:
        for row in rows:
            url=app.state.cipher.decrypt(row["secret"].encode()).decode()
            payload={"content":body,"allowed_mentions":{"parse":[]}}
            try:
                response=await c.post(url,params={"wait":"true"},data={"payload_json":json.dumps(payload)},files={"files[0]":("trade-image",data,image.content_type)} if image else None) if image else await c.post(url,params={"wait":"true"},json=payload)
                results.append({"label":row["label"],"ok":response.is_success,"status":response.status_code})
            except httpx.HTTPError:results.append({"label":row["label"],"ok":False,"status":"network error"})
    await app.state.db.execute("INSERT INTO posts(owner,body,results) VALUES($1,$2,$3::jsonb)",uid,body,json.dumps(results))
    return results
