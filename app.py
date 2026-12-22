"""Tomato AI gateway: a small, runnable reference platform."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from collections import defaultdict
from jsonschema import ValidationError as SchemaError, validate as validate_schema
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

load_dotenv()
app = FastAPI(title="Tomato AI Platform", version="0.1.0")
DB = os.getenv("DATABASE_PATH", "data/tomato.db")
os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
TEST_HOOKS = os.getenv("ENABLE_TEST_HOOKS", "false").lower() == "true"
USD_INR = float(os.getenv("USD_INR", "90"))
THRESHOLD = float(os.getenv("CACHE_THRESHOLD", ".95"))
CACHE_TTL = int(os.getenv("CACHE_TTL", "300"))
BREAKER_TRIP = int(os.getenv("BREAKER_TRIP", "3"))
BREAKER_RESET = int(os.getenv("BREAKER_RESET_SECONDS", "20"))
breaker = defaultdict(lambda: {"failures": 0, "opened_at": 0.0})

PROVIDERS = {
    "groq": {"key": os.getenv("GROQ_API_KEY", ""), "model": os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"), "url": "https://api.groq.com/openai/v1/chat/completions", "in": float(os.getenv("GROQ_USD_IN", ".17")), "out": float(os.getenv("GROQ_USD_OUT", ".36")), "latency": float(os.getenv("GROQ_LATENCY", ".5")), "quality": float(os.getenv("GROQ_QUALITY", "1"))},
    "gemini": {"key": os.getenv("GEMINI_API_KEY", ""), "model": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"), "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "in": float(os.getenv("GEMINI_USD_IN", ".30")), "out": float(os.getenv("GEMINI_USD_OUT", "2.50")), "latency": float(os.getenv("GEMINI_LATENCY", "1")), "quality": float(os.getenv("GEMINI_QUALITY", "2"))},
}

@contextmanager
def db():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally: c.close()

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS teams(id TEXT PRIMARY KEY,name TEXT,rpm INTEGER DEFAULT 60,budget_inr REAL DEFAULT 10000,blocked_topics TEXT DEFAULT '[]',policy TEXT DEFAULT 'cheapest',spent REAL DEFAULT 0,tokens INTEGER DEFAULT 0,token_budget INTEGER DEFAULT 5000000);
        CREATE TABLE IF NOT EXISTS keys(hash TEXT PRIMARY KEY,team_id TEXT,created TEXT);
        CREATE TABLE IF NOT EXISTS traces(id TEXT PRIMARY KEY,team_id TEXT,provider TEXT,model TEXT,input_tokens INTEGER,output_tokens INTEGER,cost_inr REAL,latency_ms REAL,cache_hit INTEGER,fallback INTEGER,error TEXT,created TEXT);
        CREATE TABLE IF NOT EXISTS cache(team_id TEXT,key TEXT,response TEXT,created REAL,PRIMARY KEY(team_id,key));
        CREATE TABLE IF NOT EXISTS prompts(name TEXT,version INTEGER,template TEXT,active INTEGER DEFAULT 0,PRIMARY KEY(name,version));
        CREATE TABLE IF NOT EXISTS eval_runs(id TEXT PRIMARY KEY,name TEXT,result TEXT,created TEXT);
        CREATE TABLE IF NOT EXISTS request_windows(team_id TEXT,created REAL);
        CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY,customer TEXT,status TEXT,amount REAL);
        """)
        cols={r[1] for r in c.execute("PRAGMA table_info(teams)")}
        if "token_budget" not in cols: c.execute("ALTER TABLE teams ADD COLUMN token_budget INTEGER DEFAULT 5000000")
        c.execute("INSERT OR IGNORE INTO teams(id,name) VALUES('demo','Tomato demo team')")
        c.execute("INSERT OR IGNORE INTO orders VALUES('ORD-1001','Asha','delivered',1299)")
        c.execute("INSERT OR IGNORE INTO orders VALUES('ORD-1002','Ravi','refunded',799)")
        c.execute("INSERT OR IGNORE INTO prompts VALUES('refund-agent',1,'You are a refund assistant. Check orders with tools and give concise policy-grounded answers. {question}',1)")
init_db()

def now(): return datetime.now(timezone.utc).isoformat()
def hash_key(k): return hashlib.sha256(k.encode()).hexdigest()
def redact(s: str) -> str:
    # Phone, email, Aadhaar and PAN are removed before provider calls and log writes.
    s = re.sub(r"\b[A-Z]{5}\d{4}[A-Z]\b", "[PAN]", s, flags=re.I)
    s = re.sub(r"\b\d{4}[ -]?\d{4}[ -]?\d{4}\b", "[AADHAAR]", s)
    s = re.sub(r"(?<!\w)(?:\+?91[ -]?)?[6-9]\d{9}\b", "[PHONE]", s)
    return re.sub(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", "[EMAIL]", s)

def resolve(auth: str | None):
    if not auth or not auth.lower().startswith("bearer "): raise HTTPException(401, "Bearer API key required")
    key = auth.split(None,1)[1]
    with db() as c: row = c.execute("SELECT t.* FROM keys k JOIN teams t ON k.team_id=t.id WHERE k.hash=?",(hash_key(key),)).fetchone()
    if row is None and key == os.getenv("ADMIN_TOKEN", ""): return {"id":"demo","rpm":999999,"budget_inr":1e12,"blocked_topics":"[]","policy":"cheapest","spent":0,"tokens":0}
    if not row: raise HTTPException(401,"Invalid API key")
    return dict(row)

def pick(policy: str):
    names = [n for n,p in PROVIDERS.items() if p["key"]]
    if not names: raise HTTPException(503,"No provider API keys configured")
    if policy == "fastest": names.sort(key=lambda n: PROVIDERS[n]["latency"])
    elif policy in ("quality","best_quality"): names.sort(key=lambda n: PROVIDERS[n]["quality"],reverse=True)
    else: names.sort(key=lambda n: PROVIDERS[n]["in"]+PROVIDERS[n]["out"])
    return names

async def provider_call(provider: str, body: dict, timeout=35):
    p=PROVIDERS[provider]
    headers={"Authorization":f"Bearer {p['key']}","Content-Type":"application/json"}
    data={**body,"model":p["model"]}
    async with httpx.AsyncClient(timeout=timeout) as client:
        last_error = None
        for attempt in range(3):
            try:
                r=await client.post(p["url"],headers=headers,json=data)
                if r.status_code == 429 or r.status_code >= 500:
                    r.raise_for_status()
                r.raise_for_status()
                breaker[provider] = {"failures": 0, "opened_at": 0.0}
                return r.json()
            except (httpx.RequestError, httpx.HTTPStatusError) as e:
                last_error = e
                retryable = not isinstance(e, httpx.HTTPStatusError) or e.response.status_code == 429 or e.response.status_code >= 500
                if not retryable or attempt == 2: break
                await asyncio.sleep(.15 * (2 ** attempt))
        breaker[provider]["failures"] += 1
        if breaker[provider]["failures"] >= BREAKER_TRIP:
            breaker[provider]["opened_at"] = time.time()
        raise last_error

async def resilient_call(provider: str, body: dict):
    state = breaker[provider]
    if state["opened_at"] and time.time() - state["opened_at"] < BREAKER_RESET:
        raise RuntimeError("provider circuit is open")
    if state["opened_at"]:
        # One probe after the cool-down. Success closes the breaker in provider_call.
        state["opened_at"] = 0.0
    return await provider_call(provider, body)

def tokens_of(resp):
    u=resp.get("usage") or {}; return int(u.get("prompt_tokens",0)),int(u.get("completion_tokens",0))
def cost_of(name, tin,tout): return ((tin*PROVIDERS[name]["in"]+tout*PROVIDERS[name]["out"])/1_000_000)*USD_INR

class TeamIn(BaseModel):
    name: str = "New team"
    rpm: int = Field(60,ge=1)
    budget_inr: float = Field(10000,gt=0)
    token_budget: int = Field(5000000,gt=0)
    blocked_topics: list[str] = []

@app.get("/health")
def health(): return {"status":"ok","providers":[n for n,p in PROVIDERS.items() if p["key"]]}

@app.post("/api/eval/team")
def create_eval_team(spec: TeamIn = TeamIn()):
    if not TEST_HOOKS: raise HTTPException(404,"Not found")
    tid="team_"+uuid.uuid4().hex[:12]; key="tomato_"+secrets.token_urlsafe(28)
    with db() as c:
        c.execute("INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics,token_budget) VALUES(?,?,?,?,?,?)",(tid,spec.name,spec.rpm,spec.budget_inr,json.dumps(spec.blocked_topics),spec.token_budget))
        c.execute("INSERT INTO keys VALUES(?,?,?)",(hash_key(key),tid,now()))
    return {"api_key":key}

@app.get("/api/eval/providers")
def eval_providers():
    if not TEST_HOOKS: raise HTTPException(404,"Not found")
    return {"providers":list(PROVIDERS)}

@app.post("/v1/chat/completions")
async def chat(req: Request, authorization: str|None=Header(None), x_tomato_chaos: str|None=Header(None)):
    team=resolve(authorization); body=await req.json(); messages=body.get("messages")
    if not isinstance(messages,list) or not messages: raise HTTPException(400,"messages must be a non-empty array")
    if team["spent"] >= team["budget_inr"]: raise HTTPException(429,"Team INR budget exceeded")
    if team.get("tokens",0) >= team.get("token_budget",5000000): raise HTTPException(429,"Team token budget exceeded")
    text=" ".join(str(m.get("content", "")) for m in messages if isinstance(m,dict))
    blocked=json.loads(team["blocked_topics"] or "[]")
    if any(str(term).lower() in text.lower() for term in blocked): raise HTTPException(400,"Request blocked by team topic policy")
    cleaned=[]
    for m in messages:
        copy=dict(m)
        if isinstance(copy.get("content"),str): copy["content"]=redact(copy["content"])
        elif isinstance(copy.get("content"),list): copy["content"]=[{**x,"text":redact(x["text"])} if isinstance(x,dict) and isinstance(x.get("text"),str) else x for x in copy["content"]]
        cleaned.append(copy)
    body["messages"]=cleaned
    with db() as c:
        c.execute("DELETE FROM request_windows WHERE created<?",(time.time()-60,))
        count=c.execute("SELECT COUNT(*) FROM request_windows WHERE team_id=?",(team["id"],)).fetchone()[0]
        if count>=team["rpm"]: raise HTTPException(429,"Team requests-per-minute limit exceeded")
        c.execute("INSERT INTO request_windows VALUES(?,?)",(team["id"],time.time()))
    if body.get("stream"):
        return await stream_chat(body,team,x_tomato_chaos)
    key=hashlib.sha256((team["id"]+json.dumps(cleaned,sort_keys=True)+str(body.get("tools"))+str(body.get("response_format"))).encode()).hexdigest()
    chaos_requested=bool(x_tomato_chaos and x_tomato_chaos.startswith("fail-provider="))
    if not chaos_requested:
        with db() as c:
            hit=c.execute("SELECT response,created FROM cache WHERE team_id=? AND key=?",(team["id"],key)).fetchone()
            if hit and time.time()-hit["created"]<CACHE_TTL:
                result=json.loads(hit["response"]); log_trace(team["id"],"cache",body.get("model","auto"),0,0,0,0,True,False,None); return result
    routes=pick(team["policy"]); chaos=(x_tomato_chaos or "").replace("fail-provider=","").strip()
    if chaos in routes: routes.remove(chaos); routes.append(chaos)
    errors=[]; start=time.perf_counter(); response=None; chosen=None
    for i,name in enumerate(routes):
        if name==chaos: errors.append(f"{name}: chaos hook"); continue
        try:
            response=await resilient_call(name,body); chosen=name; break
        except Exception as e: errors.append(f"{name}: {type(e).__name__}")
    latency=(time.perf_counter()-start)*1000
    if response is None:
        log_trace(team["id"],"none",body.get("model","auto"),0,0,0,latency,False,True,";".join(errors))
        raise HTTPException(502,"All configured providers failed",headers={"X-Tomato-Route-Errors":str(errors)})
    tin,tout=tokens_of(response); cost=cost_of(chosen,tin,tout)
    if team.get("tokens",0)+tin+tout>team.get("token_budget",5000000): raise HTTPException(429,"Team token budget exceeded")
    schema=(body.get("response_format") or {}).get("json_schema",{}).get("schema")
    if schema:
        try: validate_schema(json.loads(response["choices"][0]["message"]["content"]),schema)
        except (ValueError,KeyError,SchemaError):
            # One repair attempt. Reuse the successful route and require schema-only JSON.
            repair={"messages":cleaned+[{"role":"user","content":"Repair your previous answer to valid JSON matching this schema. Return JSON only: "+json.dumps(schema)}],"temperature":0}
            try:
                fixed=await provider_call(chosen,repair)
                validate_schema(json.loads(fixed["choices"][0]["message"]["content"]),schema)
                response=fixed; tin,tout=tokens_of(fixed); cost=cost_of(chosen,tin,tout)
            except Exception: raise HTTPException(502,"Provider response did not match the requested JSON schema")
    if team["spent"]+cost>team["budget_inr"]: raise HTTPException(429,"Team INR budget exceeded")
    with db() as c:
        c.execute("UPDATE teams SET spent=spent+?,tokens=tokens+? WHERE id=?",(cost,tin+tout,team["id"]))
        if not chaos_requested: c.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?,?)",(team["id"],key,json.dumps(response),time.time()))
    log_trace(team["id"],chosen,PROVIDERS[chosen]["model"],tin,tout,cost,latency,False,len(errors)>0,None)
    return response

async def stream_chat(body,team,chaos):
    routes=pick(team["policy"]); failed=(chaos or "").replace("fail-provider=","").strip()
    if failed in routes: routes.remove(failed); routes.append(failed)
    for name in routes:
        if name==failed: continue
        client=httpx.AsyncClient(timeout=None)
        try:
            p=PROVIDERS[name]; headers={"Authorization":f"Bearer {p['key']}","Content-Type":"application/json"}
            upstream=await client.send(client.build_request("POST",p["url"],headers=headers,json={**body,"model":p["model"]}),stream=True)
            upstream.raise_for_status()
            async def generate():
                try:
                    async for chunk in upstream.aiter_bytes(): yield chunk
                finally:
                    await upstream.aclose()
                    await client.aclose()
            return StreamingResponse(generate(),media_type="text/event-stream",headers={"X-Tomato-Provider":name,"Cache-Control":"no-cache"})
        except Exception:
            await client.aclose()
            continue
    raise HTTPException(502,"All configured providers failed")

def log_trace(tid,provider,model,tin,tout,cost,latency,hit,fallback,error):
    with db() as c: c.execute("INSERT INTO traces VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(uuid.uuid4().hex,tid,provider,model,tin,tout,cost,latency,int(hit),int(fallback),error,now()))

@app.get("/api/admin/dashboard")
def dashboard(authorization: str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    with db() as c:
        teams=[dict(r) for r in c.execute("SELECT id,name,rpm,budget_inr,spent,tokens,token_budget,policy FROM teams")]
        traces=[dict(r) for r in c.execute("SELECT * FROM traces ORDER BY created DESC LIMIT 500")]
    lats=sorted(t["latency_ms"] for t in traces if t["provider"]!="cache")
    def pct(q): return lats[min(len(lats)-1,int((len(lats)-1)*q))] if lats else 0
    return {"teams":teams,"traces":traces,"metrics":{"requests":len(traces),"errors":sum(bool(t["error"]) for t in traces),"cache_hit_rate":sum(t["cache_hit"] for t in traces)/max(len(traces),1),"p50_ms":pct(.5),"p95_ms":pct(.95),"spend_inr":sum(t["cost_inr"] for t in traces)}}

@app.get("/admin", response_class=__import__("fastapi").responses.HTMLResponse)
def admin_page():
    return """<!doctype html><html><meta name='viewport' content='width=device-width'><title>Tomato AI · Admin</title><style>body{font:15px system-ui;max-width:1100px;margin:40px auto;padding:0 20px;background:#fbf8f2;color:#27251f}h1{color:#c7472c}.card{background:white;border:1px solid #e5ded3;border-radius:12px;padding:18px;margin:16px 0}input,button{padding:10px;border:1px solid #ccc;border-radius:7px}button{background:#c7472c;color:white;cursor:pointer}pre{white-space:pre-wrap}</style><h1>Tomato AI Platform</h1><p>Control plane · request metrics and team spend</p><div class='card'><input id='token' type='password' placeholder='Admin token'><button onclick='load()'>Load dashboard</button></div><div id='out'></div><script>async function load(){let r=await fetch('/api/admin/dashboard',{headers:{Authorization:'Bearer '+document.querySelector('#token').value}});let d=await r.json();document.querySelector('#out').innerHTML='<div class=card><h2>Metrics</h2><pre>'+JSON.stringify(d.metrics,null,2)+'</pre></div><div class=card><h2>Teams</h2><pre>'+JSON.stringify(d.teams,null,2)+'</pre></div><div class=card><h2>Recent traces</h2><pre>'+JSON.stringify(d.traces,null,2)+'</pre></div>'}</script></html>"""

@app.post("/api/admin/teams")
def admin_team(spec:TeamIn,authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    tid="team_"+uuid.uuid4().hex[:12]; key="tomato_"+secrets.token_urlsafe(28)
    with db() as c:
        c.execute("INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics,token_budget) VALUES(?,?,?,?,?,?)",(tid,spec.name,spec.rpm,spec.budget_inr,json.dumps(spec.blocked_topics),spec.token_budget))
        c.execute("INSERT INTO keys VALUES(?,?,?)",(hash_key(key),tid,now()))
    return {"id":tid,"api_key":key}

@app.patch("/api/admin/teams/{team_id}/policy")
def update_policy(team_id: str, payload: dict, authorization: str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    policy=payload.get("policy")
    if policy not in ("cheapest","fastest","quality"): raise HTTPException(400,"policy must be cheapest, fastest, or quality")
    with db() as c:
        cur=c.execute("UPDATE teams SET policy=? WHERE id=?",(policy,team_id))
        if not cur.rowcount: raise HTTPException(404,"Team not found")
    return {"id":team_id,"policy":policy}

@app.post("/api/admin/prompts/{name}/versions")
def save_prompt(name:str,payload:dict,authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    template=payload.get("template")
    if not isinstance(template,str) or not template: raise HTTPException(400,"template required")
    with db() as c:
        version=c.execute("SELECT COALESCE(MAX(version),0)+1 FROM prompts WHERE name=?",(name,)).fetchone()[0]
        c.execute("INSERT INTO prompts(name,version,template,active) VALUES(?,?,?,0)",(name,version,template))
    return {"name":name,"version":version}

@app.post("/api/admin/prompts/{name}/promote/{version}")
def promote(name:str,version:int,authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    with db() as c:
        if not c.execute("SELECT 1 FROM prompts WHERE name=? AND version=?",(name,version)).fetchone(): raise HTTPException(404,"Prompt version not found")
        c.execute("UPDATE prompts SET active=0 WHERE name=?",(name,)); c.execute("UPDATE prompts SET active=1 WHERE name=? AND version=?",(name,version))
    return {"name":name,"active_version":version}

@app.get("/api/admin/prompts/{name}")
def get_prompts(name:str,authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    with db() as c: rows=[dict(r) for r in c.execute("SELECT * FROM prompts WHERE name=? ORDER BY version",(name,))]
    return {"versions":rows}

@app.post("/api/admin/evals/run")
async def eval_run(payload:dict,authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    dataset=payload.get("dataset",[]); models=payload.get("models",["groq","gemini"]); name=payload.get("prompt","refund-agent")
    with db() as c: versions=[dict(r) for r in c.execute("SELECT * FROM prompts WHERE name=? ORDER BY version",(name,))]
    report=[]
    for v in versions:
        for provider in models:
            if provider not in PROVIDERS or not PROVIDERS[provider]["key"]: continue
            start=time.perf_counter(); correct=0; total_cost=0
            for item in dataset:
                question=redact(str(item.get("input",""))); expected=str(item.get("expected",""))
                try:
                    result=await provider_call(provider,{"messages":[{"role":"user","content":v["template"].replace("{question}",question)}],"temperature":0})
                    answer=result["choices"][0]["message"]["content"]; correct+=int(expected.lower() in answer.lower()) if expected else 0
                    tin,tout=tokens_of(result); total_cost+=cost_of(provider,tin,tout)
                except Exception: pass
            report.append({"version":v["version"],"provider":provider,"accuracy":correct/max(len(dataset),1),"latency_ms":(time.perf_counter()-start)*1000,"cost_inr":total_cost})
    rid=uuid.uuid4().hex
    with db() as c:c.execute("INSERT INTO eval_runs VALUES(?,?,?,?)",(rid,name,json.dumps(report),now()))
    return {"id":rid,"results":report}

@app.get("/api/admin/evals")
def evals(authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    with db() as c: rows=[dict(r) for r in c.execute("SELECT * FROM eval_runs ORDER BY created DESC")]
    return {"runs":rows}

@app.post("/agent/refund")
async def refund_agent(payload:dict,authorization:str|None=Header(None)):
    team=resolve(authorization); order_id=str(payload.get("order_id",""))
    with db() as c: order=c.execute("SELECT * FROM orders WHERE id=?",(order_id,)).fetchone()
    if not order: raise HTTPException(404,"Order not found")
    question=f"Customer asks about refund for order {order_id}. Order record: {dict(order)}. Explain status and next step."
    # The reference agent uses only this gateway's provider routing and tracing path.
    result=await chat_agent_call(team,question)
    return {"order":dict(order),"resolution":result}

async def chat_agent_call(team,question):
    routes=pick(team["policy"]); start=time.perf_counter(); errors=[]
    body={"messages":[{"role":"user","content":redact(question)}],"temperature":.2}
    for provider in routes:
        try:
            result=await resilient_call(provider,body); tin,tout=tokens_of(result); cost=cost_of(provider,tin,tout)
            with db() as c:c.execute("UPDATE teams SET spent=spent+?,tokens=tokens+? WHERE id=?",(cost,tin+tout,team["id"]))
            log_trace(team["id"],provider,PROVIDERS[provider]["model"],tin,tout,cost,(time.perf_counter()-start)*1000,False,bool(errors),None)
            return result["choices"][0]["message"]["content"]
        except Exception as e:errors.append(type(e).__name__)
    raise HTTPException(502,"Agent provider failure")
