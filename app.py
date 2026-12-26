"""Tomato AI gateway: a small, runnable reference platform."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import random
import secrets
import sqlite3
import time
import uuid
from collections import defaultdict
from collections import deque
from difflib import SequenceMatcher
from jsonschema import ValidationError as SchemaError, validate as validate_schema
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
try:
    from redis.asyncio import Redis
except ImportError:  # Optional for local single-process mode.
    Redis=None

load_dotenv()
app = FastAPI(title="Tomato AI Platform", version="0.1.0")
DB = os.getenv("DATABASE_PATH", "data/tomato.db")
os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
TEST_HOOKS = os.getenv("ENABLE_TEST_HOOKS", "false").lower() == "true"
USD_INR = float(os.getenv("USD_INR", "90"))
THRESHOLD = float(os.getenv("CACHE_THRESHOLD", ".95"))
CACHE_TTL = int(os.getenv("CACHE_TTL", "300"))
EMBED_MODEL = os.getenv("EMBED_MODEL", "gemini-embedding-001")
BREAKER_TRIP = int(os.getenv("BREAKER_TRIP", "3"))
BREAKER_RESET = int(os.getenv("BREAKER_RESET_SECONDS", "20"))
breaker = defaultdict(lambda: {"failures": 0, "opened_at": 0.0})
SHADOW_PROVIDER=os.getenv("SHADOW_PROVIDER","").strip().lower()
SHADOW_SAMPLE_RATE=max(0.0,min(1.0,float(os.getenv("SHADOW_SAMPLE_RATE","0"))))
key_team_cache = {}
team_snapshot_cache = {}
request_windows = defaultdict(deque)

PROVIDERS = {
    "groq": {"key": os.getenv("GROQ_API_KEY", ""), "model": os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"), "url": os.getenv("GROQ_CHAT_URL") or "https://api.groq.com/openai/v1/chat/completions", "in": float(os.getenv("GROQ_USD_IN", ".17")), "out": float(os.getenv("GROQ_USD_OUT", ".36")), "latency": float(os.getenv("GROQ_LATENCY", ".5")), "quality": float(os.getenv("GROQ_QUALITY", "1"))},
    "gemini": {"key": os.getenv("GEMINI_API_KEY", ""), "model": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"), "url": os.getenv("GEMINI_CHAT_URL") or "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "in": float(os.getenv("GEMINI_USD_IN", ".30")), "out": float(os.getenv("GEMINI_USD_OUT", "2.50")), "latency": float(os.getenv("GEMINI_LATENCY", "1")), "quality": float(os.getenv("GEMINI_QUALITY", "2"))},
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
        CREATE TABLE IF NOT EXISTS eval_jobs(id TEXT PRIMARY KEY,name TEXT,status TEXT,payload TEXT,result TEXT,error TEXT,created TEXT,updated TEXT);
        CREATE TABLE IF NOT EXISTS shadow_reports(id TEXT PRIMARY KEY,team_id TEXT,primary_provider TEXT,candidate_provider TEXT,similarity REAL,primary_latency_ms REAL,candidate_latency_ms REAL,candidate_cost_inr REAL,error TEXT,created TEXT);
        CREATE TABLE IF NOT EXISTS eval_jobs(id TEXT PRIMARY KEY,name TEXT,status TEXT,payload TEXT,result TEXT,error TEXT,created TEXT,updated TEXT);
        CREATE TABLE IF NOT EXISTS request_windows(team_id TEXT,created REAL);
        CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY,customer TEXT,status TEXT,amount REAL);
        """)
        cols={r[1] for r in c.execute("PRAGMA table_info(teams)")}
        if "token_budget" not in cols: c.execute("ALTER TABLE teams ADD COLUMN token_budget INTEGER DEFAULT 5000000")
        cache_cols={r[1] for r in c.execute("PRAGMA table_info(cache)")}
        if "embedding" not in cache_cols: c.execute("ALTER TABLE cache ADD COLUMN embedding TEXT")
        if "scope" not in cache_cols: c.execute("ALTER TABLE cache ADD COLUMN scope TEXT")
        c.execute("INSERT OR IGNORE INTO teams(id,name) VALUES('demo','Tomato demo team')")
        c.execute("INSERT OR IGNORE INTO orders VALUES('ORD-1001','Asha','delivered',1299)")
        c.execute("INSERT OR IGNORE INTO orders VALUES('ORD-1002','Ravi','refunded',799)")
        c.execute("INSERT OR IGNORE INTO prompts VALUES('refund-agent',1,'You are a refund assistant. Check orders with tools and give concise policy-grounded answers. {question}',1)")
init_db()

trace_queue: asyncio.Queue = asyncio.Queue(maxsize=10000)
trace_worker_task = None
trace_dropped = 0
provider_http_client: httpx.AsyncClient|None = None
redis_client: Redis|None = None

@app.on_event("startup")
async def start_trace_worker():
    global trace_worker_task, provider_http_client, redis_client
    if trace_worker_task is None or trace_worker_task.done(): trace_worker_task=asyncio.create_task(trace_worker())
    if provider_http_client is None:
        provider_http_client=httpx.AsyncClient(limits=httpx.Limits(max_connections=200,max_keepalive_connections=100,keepalive_expiry=30),timeout=35)
    if os.getenv("REDIS_URL") and redis_client is None:
        try:
            redis_client=Redis.from_url(os.getenv("REDIS_URL"),decode_responses=True)
            await redis_client.ping()
        except Exception:
            if redis_client:await redis_client.aclose()
            redis_client=None

@app.on_event("shutdown")
async def stop_trace_worker():
    global trace_worker_task, provider_http_client, redis_client
    if trace_worker_task:
        trace_worker_task.cancel()
        try: await trace_worker_task
        except asyncio.CancelledError: pass
        trace_worker_task=None
    if provider_http_client:
        await provider_http_client.aclose();provider_http_client=None
    if redis_client:
        await redis_client.aclose();redis_client=None

async def trace_worker():
    while True:
        item=await trace_queue.get()
        try:
            if redis_client: await redis_client.xadd("tomato:traces",{"payload":json.dumps(item)},maxlen=100000,approximate=True)
            else: await asyncio.to_thread(write_trace,*item)
        except Exception: await asyncio.to_thread(write_trace,*item)
        finally: trace_queue.task_done()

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
    key = auth.split(None,1)[1]; digest=hash_key(key)
    tid=key_team_cache.get(digest)
    if tid and tid in team_snapshot_cache:
        resolved=dict(team_snapshot_cache[tid]);resolved["_key_hash"]=digest;return resolved
    with db() as c:
        row=c.execute("SELECT * FROM teams WHERE id=?",(tid,)).fetchone() if tid else c.execute("SELECT t.* FROM keys k JOIN teams t ON k.team_id=t.id WHERE k.hash=?",(digest,)).fetchone()
        if row and not tid:key_team_cache[digest]=row["id"]
    if row is None and key == os.getenv("ADMIN_TOKEN", ""): return {"id":"demo","rpm":999999,"budget_inr":1e12,"blocked_topics":"[]","policy":"cheapest","spent":0,"tokens":0}
    if not row: raise HTTPException(401,"Invalid API key")
    team_snapshot_cache[row["id"]]=dict(row)
    resolved=dict(row);resolved["_key_hash"]=digest
    return resolved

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
    client=provider_http_client
    if client is None:
      client=httpx.AsyncClient(timeout=timeout);own_client=True
    else: own_client=False
    try:
        last_error = None
        for attempt in range(3):
            try:
                r=await client.post(p["url"],headers=headers,json=data)
                if r.status_code == 429 or r.status_code >= 500:
                    r.raise_for_status()
                r.raise_for_status()
                breaker[provider] = {"failures": 0, "opened_at": 0.0}
                return strip_internal_reasoning(r.json())
            except (httpx.RequestError, httpx.HTTPStatusError) as e:
                last_error = e
                retryable = not isinstance(e, httpx.HTTPStatusError) or e.response.status_code == 429 or e.response.status_code >= 500
                if not retryable or attempt == 2: break
                await asyncio.sleep(.15 * (2 ** attempt))
        breaker[provider]["failures"] += 1
        if breaker[provider]["failures"] >= BREAKER_TRIP:
            breaker[provider]["opened_at"] = time.time()
        raise last_error
    finally:
        if own_client: await client.aclose()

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

def strip_internal_reasoning(response):
    """Remove private provider reasoning from OpenAI-compatible responses."""
    if not isinstance(response,dict): return response
    for choice in response.get("choices",[]):
        if not isinstance(choice,dict): continue
        for field in ("message","delta"):
            part=choice.get(field)
            if not isinstance(part,dict): continue
            for private_field in ("reasoning","reasoning_content","analysis"):
                part.pop(private_field,None)
            if part.get("channel") in ("analysis","reasoning"):
                part.pop("channel",None)
    return response

def cost_of(name, tin,tout): return ((tin*PROVIDERS[name]["in"]+tout*PROVIDERS[name]["out"])/1_000_000)*USD_INR

async def embed_text(text: str):
    key=PROVIDERS["gemini"]["key"]
    if not key: return None
    url=f"https://generativelanguage.googleapis.com/v1beta/models/{EMBED_MODEL}:embedContent"
    async with httpx.AsyncClient(timeout=8) as client:
        r=await client.post(url,params={"key":key},json={"model":f"models/{EMBED_MODEL}","content":{"parts":[{"text":text}]}})
        r.raise_for_status()
        return r.json()["embedding"]["values"]

def cosine(a,b):
    if not a or not b or len(a)!=len(b): return 0.0
    dot=sum(x*y for x,y in zip(a,b)); na=sum(x*x for x in a)**.5; nb=sum(y*y for y in b)**.5
    return dot/(na*nb) if na and nb else 0.0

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
    request_started=time.perf_counter()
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
    rate_key=team.get("_key_hash") or team["id"]
    now_sec=time.monotonic(); window=request_windows[rate_key]
    while window and now_sec-window[0]>=60:window.popleft()
    if len(window)>=team["rpm"]: raise HTTPException(429,"Team requests-per-minute limit exceeded")
    window.append(now_sec)
    if body.get("stream"):
        return await stream_chat(body,team,x_tomato_chaos,request_started)
    key=hashlib.sha256((team["id"]+json.dumps(cleaned,sort_keys=True)+str(body.get("tools"))+str(body.get("response_format"))).encode()).hexdigest()
    chaos_requested=bool(x_tomato_chaos and x_tomato_chaos.startswith("fail-provider="))
    cache_embedding=None; cache_scope=None
    if not chaos_requested:
        with db() as c:
            hit=c.execute("SELECT response,created FROM cache WHERE team_id=? AND key=?",(team["id"],key)).fetchone()
            if hit and time.time()-hit["created"]<CACHE_TTL:
                result=strip_internal_reasoning(json.loads(hit["response"])); log_trace(team["id"],"cache",body.get("model","auto"),0,0,0,0,True,False,None); return result
        # Semantic matches are limited to simple single-turn text requests. Tools,
        # schemas, multimodal inputs and conversation history require exact matches.
        cacheable=(not body.get("tools") and not body.get("response_format") and len(cleaned)==1 and cleaned[0].get("role")=="user" and isinstance(cleaned[0].get("content"),str))
        if cacheable:
            cache_scope=hashlib.sha256(json.dumps({"policy":team["policy"],"temperature":body.get("temperature"),"top_p":body.get("top_p"),"max_tokens":body.get("max_tokens")},sort_keys=True).encode()).hexdigest()
            try:
                cache_embedding=await embed_text(cleaned[0]["content"])
                if cache_embedding:
                    with db() as c:
                        rows=c.execute("SELECT response,created,embedding FROM cache WHERE team_id=? AND scope=? AND embedding IS NOT NULL",(team["id"],cache_scope)).fetchall()
                    for row in rows:
                        if time.time()-row["created"]<=CACHE_TTL and cosine(cache_embedding,json.loads(row["embedding"]))>=THRESHOLD:
                            result=strip_internal_reasoning(json.loads(row["response"])); log_trace(team["id"],"cache",body.get("model","auto"),0,0,0,0,True,False,None); return result
            except Exception:
                cache_embedding=None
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
    def record_usage(error=None,cache_response=False):
        with db() as c:
            c.execute("UPDATE teams SET spent=spent+?,tokens=tokens+? WHERE id=?",(cost,tin+tout,team["id"]))
            if cache_response and not chaos_requested:
                c.execute("INSERT OR REPLACE INTO cache(team_id,key,response,created,embedding,scope) VALUES(?,?,?,?,?,?)",(team["id"],key,json.dumps(response),time.time(),json.dumps(cache_embedding) if cache_embedding else None,cache_scope))
        apply_cached_usage(team["id"],tin+tout,cost)
        log_trace(team["id"],chosen,PROVIDERS[chosen]["model"],tin,tout,cost,latency,False,len(errors)>0,error)

    if team.get("tokens",0)+tin+tout>team.get("token_budget",5000000):
        record_usage("Team token budget exceeded")
        raise HTTPException(429,"Team token budget exceeded")
    if team["spent"]+cost>team["budget_inr"]:
        record_usage("Team INR budget exceeded")
        raise HTTPException(429,"Team INR budget exceeded")
    schema=(body.get("response_format") or {}).get("json_schema",{}).get("schema")
    if schema:
        try: validate_schema(json.loads(response["choices"][0]["message"]["content"]),schema)
        except (ValueError,KeyError,SchemaError):
            # One repair attempt. Reuse the successful route and require schema-only JSON.
            repair={"messages":cleaned+[{"role":"user","content":"Repair your previous answer to valid JSON matching this schema. Return JSON only: "+json.dumps(schema)}],"temperature":0}
            try:
                fixed=await resilient_call(chosen,repair)
                validate_schema(json.loads(fixed["choices"][0]["message"]["content"]),schema)
                repair_in,repair_out=tokens_of(fixed)
                response=fixed; tin+=repair_in;tout+=repair_out;cost=cost_of(chosen,tin,tout)
            except Exception: raise HTTPException(502,"Provider response did not match the requested JSON schema")
    if team.get("tokens",0)+tin+tout>team.get("token_budget",5000000):
        record_usage("Team token budget exceeded")
        raise HTTPException(429,"Team token budget exceeded")
    if team["spent"]+cost>team["budget_inr"]:
        record_usage("Team INR budget exceeded")
        raise HTTPException(429,"Team INR budget exceeded")
    record_usage(cache_response=True)
    if SHADOW_PROVIDER in PROVIDERS and SHADOW_PROVIDER!=chosen and PROVIDERS[SHADOW_PROVIDER]["key"] and random.random()<SHADOW_SAMPLE_RATE:
        asyncio.create_task(shadow_request(team,body,response,chosen,SHADOW_PROVIDER,latency))
    return response

async def stream_chat(body,team,chaos,request_started):
    routes=pick(team["policy"]); failed=(chaos or "").replace("fail-provider=","").strip()
    client_stream_options=body.get("stream_options")
    expose_usage_chunk=isinstance(client_stream_options,dict) and bool(client_stream_options.get("include_usage"))
    if failed in routes: routes.remove(failed); routes.append(failed)
    errors=[]
    for name in routes:
        if name==failed: errors.append("chaos hook"); continue
        state=breaker[name]
        if state["opened_at"] and time.time()-state["opened_at"]<BREAKER_RESET:
            errors.append(name+": circuit open");continue
        if state["opened_at"]:state["opened_at"]=0.0
        client=provider_http_client
        own_client=client is None
        if own_client:client=httpx.AsyncClient(timeout=None)
        started=time.perf_counter()
        pre_provider_ms=0.0
        try:
            p=PROVIDERS[name]; headers={"Authorization":f"Bearer {p['key']}","Content-Type":"application/json"}
            provider_body={**body,"model":p["model"]}
            if name=="gemini":
                provider_stream_options=provider_body.get("stream_options")
                if not isinstance(provider_stream_options,dict):provider_stream_options={}
                provider_body["stream_options"]={**provider_stream_options,"include_usage":True}
            upstream=None
            for attempt in range(3):
                try:
                    if attempt==0:pre_provider_ms=(time.perf_counter()-request_started)*1000
                    upstream=await client.send(client.build_request("POST",p["url"],headers=headers,json=provider_body),stream=True)
                    upstream.raise_for_status();break
                except (httpx.RequestError,httpx.HTTPStatusError) as e:
                    if upstream is not None:await upstream.aclose();upstream=None
                    retryable=not isinstance(e,httpx.HTTPStatusError) or e.response.status_code==429 or e.response.status_code>=500
                    if not retryable or attempt==2:raise
                    await asyncio.sleep(.15*(2**attempt))
            breaker[name]={"failures":0,"opened_at":0.0}
            async def generate():
                tin=tout=0; frame=[]; stream_error=None
                try:
                    async for line in upstream.aiter_lines():
                        if line:
                            frame.append(line); continue
                        if not frame: continue
                        out,usage,done=filter_sse_frame(frame,include_usage_chunk=expose_usage_chunk)
                        frame=[]
                        if usage:
                            tin=int(usage.get("prompt_tokens",tin) or tin); tout=int(usage.get("completion_tokens",tout) or tout)
                        if out: yield out.encode("utf-8")
                        if done: break
                    if frame:
                        out,usage,done=filter_sse_frame(frame,include_usage_chunk=expose_usage_chunk)
                        if usage:
                            tin=int(usage.get("prompt_tokens",tin) or tin); tout=int(usage.get("completion_tokens",tout) or tout)
                        if out: yield out.encode("utf-8")
                except Exception as e:
                    stream_error=type(e).__name__
                    raise
                finally:
                    latency=(time.perf_counter()-started)*1000
                    cost=cost_of(name,tin,tout)
                    await asyncio.to_thread(account_usage,team["id"],tin+tout,cost)
                    apply_cached_usage(team["id"],tin+tout,cost)
                    log_trace(team["id"],name,p["model"],tin,tout,cost,latency,False,bool(errors),stream_error)
                    await upstream.aclose()
                    if own_client:await client.aclose()
            setup_ms=(time.perf_counter()-started)*1000
            return StreamingResponse(generate(),media_type="text/event-stream",headers={"X-Tomato-Provider":name,"X-Tomato-Gateway-Pre-Provider-Ms":f"{pre_provider_ms:.3f}","X-Tomato-Gateway-Setup-Ms":f"{setup_ms:.3f}","Cache-Control":"no-cache"})
        except Exception as e:
            breaker[name]["failures"]+=1
            if breaker[name]["failures"]>=BREAKER_TRIP:breaker[name]["opened_at"]=time.time()
            errors.append(type(e).__name__)
            if own_client:await client.aclose()
            continue
    raise HTTPException(502,"All configured providers failed",headers={"X-Tomato-Route-Errors":str(errors)})

def filter_sse_frame(lines,include_usage_chunk=True):
    data=[line[5:].strip() for line in lines if line.startswith("data:")]
    if not data: return "\n".join(lines)+"\n\n",None,False
    payload="\n".join(data)
    if payload.strip()=="[DONE]": return "data: [DONE]\n\n",None,True
    try: obj=json.loads(payload)
    except ValueError: return "\n".join(lines)+"\n\n",None,False
    usage=obj.get("usage") or {}
    if not usage:
        for choice in obj.get("choices",[]):
            usage=(choice.get("x_groq") or {}).get("usage") or usage
    for choice in obj.get("choices",[]):
        delta=choice.get("delta")
        if isinstance(delta,dict):
            for field in ("reasoning","reasoning_content","analysis"): delta.pop(field,None)
            if delta.get("channel") in ("analysis","reasoning"): delta.pop("channel",None)
    choices=obj.get("choices",[])
    if usage and not choices:
        encoded="data: "+json.dumps(obj,separators=(",",":"))+"\n\n"
        return (encoded if include_usage_chunk else ""),usage,False
    if choices and all(not ch.get("delta") and ch.get("finish_reason") is None for ch in choices):
        if usage: return "data: "+json.dumps(obj,separators=(",",":"))+"\n\n",usage,False
        return "",None,False
    return "data: "+json.dumps(obj,separators=(",",":"))+"\n\n",usage,False

async def shadow_request(team,body,primary_response,primary_provider,candidate_provider,primary_latency):
    started=time.perf_counter();error=None;candidate_cost=0.0;similarity=0.0
    try:
        shadow_body={**body,"stream":False}
        result=await resilient_call(candidate_provider,shadow_body)
        candidate_tin,candidate_tout=tokens_of(result);candidate_cost=cost_of(candidate_provider,candidate_tin,candidate_tout)
        primary_message=(primary_response.get("choices") or [{}])[0].get("message") or {}
        candidate_message=(result.get("choices") or [{}])[0].get("message") or {}
        left=primary_message.get("content") or json.dumps(primary_message.get("tool_calls") or [],sort_keys=True)
        right=candidate_message.get("content") or json.dumps(candidate_message.get("tool_calls") or [],sort_keys=True)
        similarity=SequenceMatcher(None,str(left).strip().lower(),str(right).strip().lower()).ratio()
        await asyncio.to_thread(account_usage,team["id"],candidate_tin+candidate_tout,candidate_cost)
        apply_cached_usage(team["id"],candidate_tin+candidate_tout,candidate_cost)
        log_trace(team["id"],candidate_provider,"shadow:"+PROVIDERS[candidate_provider]["model"],candidate_tin,candidate_tout,candidate_cost,(time.perf_counter()-started)*1000,False,False,None)
    except Exception as e:error=type(e).__name__
    report=(uuid.uuid4().hex,team["id"],primary_provider,candidate_provider,similarity,primary_latency,(time.perf_counter()-started)*1000,candidate_cost,error,now())
    await asyncio.to_thread(write_shadow_report,*report)

def write_shadow_report(report_id,team_id,primary,candidate,similarity,primary_latency,candidate_latency,cost,error,created):
    with db() as c:c.execute("INSERT INTO shadow_reports VALUES(?,?,?,?,?,?,?,?,?,?)",(report_id,team_id,primary,candidate,similarity,primary_latency,candidate_latency,cost,error,created))

@app.get("/api/admin/shadow-report")
def shadow_report(authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""):raise HTTPException(401,"Admin token required")
    with db() as c:rows=[dict(r) for r in c.execute("SELECT * FROM shadow_reports ORDER BY created DESC LIMIT 500")]
    return {"candidate":SHADOW_PROVIDER or None,"sample_rate":SHADOW_SAMPLE_RATE,"runs":rows}

def log_trace(tid,provider,model,tin,tout,cost,latency,hit,fallback,error):
    global trace_dropped
    item=(uuid.uuid4().hex,tid,provider,model,tin,tout,cost,latency,int(hit),int(fallback),error,now())
    try: trace_queue.put_nowait(item)
    except asyncio.QueueFull: trace_dropped+=1

def write_trace(trace_id,tid,provider,model,tin,tout,cost,latency,hit,fallback,error,created):
    with db() as c: c.execute("INSERT OR IGNORE INTO traces VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(trace_id,tid,provider,model,tin,tout,cost,latency,hit,fallback,error,created))

def account_usage(team_id,tokens,cost):
    with db() as c:c.execute("UPDATE teams SET spent=spent+?,tokens=tokens+? WHERE id=?",(cost,tokens,team_id))

def apply_cached_usage(team_id,tokens,cost):
    snapshot=team_snapshot_cache.get(team_id)
    if snapshot:
        snapshot["spent"]+=cost;snapshot["tokens"]+=tokens

@app.get("/api/admin/dashboard")
async def dashboard(authorization: str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    await trace_queue.join()
    if redis_client:
        deadline=time.monotonic()+2
        while time.monotonic()<deadline and await redis_client.xlen("tomato:traces"):
            await asyncio.sleep(.02)
    with db() as c:
        teams=[dict(r) for r in c.execute("SELECT id,name,rpm,budget_inr,spent,tokens,token_budget,policy FROM teams")]
        traces=[dict(r) for r in c.execute("SELECT * FROM traces ORDER BY created DESC LIMIT 500")]
    lats=sorted(t["latency_ms"] for t in traces if t["provider"]!="cache")
    def pct(q): return lats[min(len(lats)-1,int((len(lats)-1)*q))] if lats else 0
    return {"teams":teams,"traces":traces,"metrics":{"requests":len(traces),"errors":sum(bool(t["error"]) for t in traces),"cache_hit_rate":sum(t["cache_hit"] for t in traces)/max(len(traces),1),"p50_ms":pct(.5),"p95_ms":pct(.95),"spend_inr":sum(t["cost_inr"] for t in traces),"trace_dropped":trace_dropped}}

@app.get("/admin", response_class=__import__("fastapi").responses.HTMLResponse)
def admin_page():
    return FileResponse(os.path.join(os.path.dirname(__file__),"static","admin.html"))

@app.post("/api/admin/teams")
def admin_team(spec:TeamIn,authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    tid="team_"+uuid.uuid4().hex[:12]; key="tomato_"+secrets.token_urlsafe(28)
    with db() as c:
        c.execute("INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics,token_budget) VALUES(?,?,?,?,?,?)",(tid,spec.name,spec.rpm,spec.budget_inr,json.dumps(spec.blocked_topics),spec.token_budget))
        c.execute("INSERT INTO keys VALUES(?,?,?)",(hash_key(key),tid,now()))
    return {"id":tid,"api_key":key}

@app.patch("/api/admin/teams/{team_id}")
def update_team(team_id:str,payload:dict,authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    allowed={"name","rpm","budget_inr","token_budget","blocked_topics"}
    changes={k:v for k,v in payload.items() if k in allowed}
    if not changes: raise HTTPException(400,"No supported team fields supplied")
    if "rpm" in changes and (not isinstance(changes["rpm"],int) or changes["rpm"]<1): raise HTTPException(400,"rpm must be a positive integer")
    if "budget_inr" in changes and float(changes["budget_inr"])<=0: raise HTTPException(400,"budget_inr must be positive")
    if "token_budget" in changes and int(changes["token_budget"])<=0: raise HTTPException(400,"token_budget must be positive")
    if "blocked_topics" in changes:
        if not isinstance(changes["blocked_topics"],list): raise HTTPException(400,"blocked_topics must be an array")
        changes["blocked_topics"]=json.dumps(changes["blocked_topics"])
    setters=", ".join(f"{key}=?" for key in changes)
    values=[float(v) if k=="budget_inr" else v for k,v in changes.items()]
    with db() as c:
        cur=c.execute(f"UPDATE teams SET {setters} WHERE id=?",(*values,team_id))
        if not cur.rowcount: raise HTTPException(404,"Team not found")
    team_snapshot_cache.pop(team_id,None)
    return {"id":team_id,"updated":list(changes)}

@app.post("/api/admin/teams/{team_id}/keys")
def issue_team_key(team_id:str,authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    key="tomato_"+secrets.token_urlsafe(28)
    with db() as c:
        if not c.execute("SELECT 1 FROM teams WHERE id=?",(team_id,)).fetchone(): raise HTTPException(404,"Team not found")
        c.execute("INSERT INTO keys VALUES(?,?,?)",(hash_key(key),team_id,now()))
    return {"api_key":key,"message":"Store this key now; it cannot be retrieved later."}

@app.delete("/api/admin/teams/{team_id}/keys")
def revoke_team_key(team_id:str,payload:dict,authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    key=payload.get("api_key","")
    if not key: raise HTTPException(400,"api_key is required")
    digest=hash_key(key)
    with db() as c:
        cur=c.execute("DELETE FROM keys WHERE team_id=? AND hash=?",(team_id,digest))
        if not cur.rowcount: raise HTTPException(404,"Key not found for team")
    key_team_cache.pop(digest,None)
    return {"revoked":True}

@app.patch("/api/admin/teams/{team_id}/policy")
def update_policy(team_id: str, payload: dict, authorization: str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    policy=payload.get("policy")
    if policy not in ("cheapest","fastest","quality"): raise HTTPException(400,"policy must be cheapest, fastest, or quality")
    with db() as c:
        cur=c.execute("UPDATE teams SET policy=? WHERE id=?",(policy,team_id))
        if not cur.rowcount: raise HTTPException(404,"Team not found")
    team_snapshot_cache.pop(team_id,None)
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

@app.post("/api/admin/evals/jobs",status_code=202)
async def start_eval_job(payload:dict,authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    job_id=uuid.uuid4().hex; name=str(payload.get("prompt","refund-agent"))
    with db() as c:c.execute("INSERT INTO eval_jobs VALUES(?,?,? ,?,NULL,NULL,?,?)",(job_id,name,"queued",json.dumps(payload),now(),now()))
    if redis_client:
        try:await redis_client.xadd("tomato:eval-jobs",{"job_id":job_id,"payload":json.dumps(payload)})
        except Exception:asyncio.create_task(run_eval_job(job_id,payload))
    else:asyncio.create_task(run_eval_job(job_id,payload))
    return {"id":job_id,"status":"queued","status_url":f"/api/admin/evals/jobs/{job_id}"}

async def run_eval_job(job_id,payload):
    name=str(payload.get("prompt","refund-agent"));dataset=payload.get("dataset",[]);models=payload.get("models",["groq","gemini"])
    with db() as c:c.execute("UPDATE eval_jobs SET status='running',updated=? WHERE id=?",(now(),job_id))
    try:
        with db() as c: versions=[dict(r) for r in c.execute("SELECT * FROM prompts WHERE name=? ORDER BY version",(name,))]
        report=[]
        for v in versions:
            for provider in models:
                if provider not in PROVIDERS or not PROVIDERS[provider]["key"]: continue
                start=time.perf_counter();correct=0;total_cost=0;errors=0
                for item in dataset:
                    question=redact(str(item.get("input","")));expected=str(item.get("expected",""))
                    try:
                        result=await resilient_call(provider,{"messages":[{"role":"user","content":v["template"].replace("{question}",question)}],"temperature":0})
                        answer=result["choices"][0]["message"].get("content") or ""
                        correct+=int(expected.lower() in answer.lower()) if expected else 0
                        tin,tout=tokens_of(result);total_cost+=cost_of(provider,tin,tout)
                    except Exception: errors+=1
                report.append({"version":v["version"],"provider":provider,"accuracy":correct/max(len(dataset),1),"latency_ms":(time.perf_counter()-start)*1000,"cost_inr":total_cost,"errors":errors})
        with db() as c:
            c.execute("INSERT INTO eval_runs VALUES(?,?,?,?)",(job_id,name,json.dumps(report),now()))
            c.execute("UPDATE eval_jobs SET status='completed',result=?,updated=? WHERE id=?",(json.dumps(report),now(),job_id))
    except Exception as e:
        with db() as c:c.execute("UPDATE eval_jobs SET status='failed',error=?,updated=? WHERE id=?",(type(e).__name__,now(),job_id))

@app.get("/api/admin/evals/jobs/{job_id}")
def get_eval_job(job_id:str,authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    with db() as c: row=c.execute("SELECT id,name,status,result,error,created,updated FROM eval_jobs WHERE id=?",(job_id,)).fetchone()
    if not row: raise HTTPException(404,"Eval job not found")
    result=dict(row)
    if result["result"]: result["result"]=json.loads(result["result"])
    return result

@app.get("/api/admin/evals")
def evals(authorization:str|None=Header(None)):
    if not authorization or authorization.split()[-1]!=os.getenv("ADMIN_TOKEN",""): raise HTTPException(401,"Admin token required")
    with db() as c: rows=[dict(r) for r in c.execute("SELECT * FROM eval_runs ORDER BY created DESC")]
    return {"runs":rows}

@app.post("/agent/refund")
async def refund_agent(payload:dict,authorization:str|None=Header(None)):
    team=resolve(authorization); order_id=str(payload.get("order_id","")).strip()
    if not order_id: raise HTTPException(400,"order_id is required")
    question=str(payload.get("message") or f"Check order {order_id} and explain its refund status and next step.")
    return await chat_agent_call(team,order_id,question)

async def chat_agent_call(team,order_id,question):
    with db() as c:
        prompt=c.execute("SELECT template FROM prompts WHERE name='refund-agent' AND active=1 ORDER BY version DESC LIMIT 1").fetchone()
    system=(prompt["template"] if prompt else "You are a refund support agent. Use tools to check order facts.").replace("{question}",redact(question))
    system += "\nUse tools for order facts. Never issue a refund unless the customer clearly asks to issue or process one."
    refund_authorized=bool(re.search(r"\b(?:please\s+)?(?:issue|process|initiate|request|give|send)\s+(?:me\s+)?(?:a\s+)?refund\b|\brefund\s+(?:my|this|the)\s+order\b|\bi want a refund\b|\bcan i get a refund\b",question,re.I))
    messages=[{"role":"system","content":system},{"role":"user","content":redact(f"Order ID: {order_id}. Customer request: {question}")}]
    tools=[
        {"type":"function","function":{"name":"get_order","description":"Look up an order in the mock orders database.","parameters":{"type":"object","properties":{"order_id":{"type":"string"}},"required":["order_id"],"additionalProperties":False}}},
        {"type":"function","function":{"name":"request_refund","description":"Issue an idempotent refund for an eligible delivered mock order, only when the customer explicitly asks to refund it.","parameters":{"type":"object","properties":{"order_id":{"type":"string"},"reason":{"type":"string"}},"required":["order_id","reason"],"additionalProperties":False}}}
    ]
    events=[]; started=time.perf_counter(); answer=""
    for turn in range(5):
        body={"messages":messages,"tools":tools,"tool_choice":"auto","temperature":.2}
        errors=[]; result=None; provider_used=None
        for provider in pick(team["policy"]):
            try:
                result=await resilient_call(provider,body); provider_used=provider; break
            except Exception as e: errors.append(type(e).__name__)
        if result is None: raise HTTPException(502,"Agent provider failure")
        tin,tout=tokens_of(result); cost=cost_of(provider_used,tin,tout)
        with db() as c:
            current=c.execute("SELECT spent,tokens,budget_inr,token_budget FROM teams WHERE id=?",(team["id"],)).fetchone()
            if current and (current["spent"]+cost>current["budget_inr"] or current["tokens"]+tin+tout>current["token_budget"]):
                raise HTTPException(429,"Team budget exceeded during agent run")
            if current:c.execute("UPDATE teams SET spent=spent+?,tokens=tokens+? WHERE id=?",(cost,tin+tout,team["id"]))
        apply_cached_usage(team["id"],tin+tout,cost)
        log_trace(team["id"],provider_used,PROVIDERS[provider_used]["model"],tin,tout,cost,(time.perf_counter()-started)*1000,False,bool(errors),None)
        message=result["choices"][0]["message"]; calls=message.get("tool_calls") or []
        messages.append(message)
        if not calls:
            answer=message.get("content") or "I could not produce a resolution. Please try again."
            break
        for call in calls:
            fn=call.get("function",{}); name=fn.get("name"); call_id=call.get("id",uuid.uuid4().hex)
            try: args=json.loads(fn.get("arguments") or "{}")
            except ValueError: args={}
            if name=="get_order":
                oid=str(args.get("order_id",""))
                with db() as c: row=c.execute("SELECT * FROM orders WHERE id=?",(oid,)).fetchone() if oid==order_id else None
                result_obj=dict(row) if row else {"error":"order not found"}
            elif name=="request_refund":
                oid=str(args.get("order_id",""))
                if not refund_authorized: result_obj={"ok":False,"error":"customer has not explicitly requested a refund"}
                elif oid!=order_id: result_obj={"ok":False,"error":"tool order_id must match the requested order_id"}
                else:
                  with db() as c:
                    row=c.execute("SELECT * FROM orders WHERE id=?",(oid,)).fetchone()
                    if not row: result_obj={"ok":False,"error":"order not found"}
                    elif row["status"]=="refunded": result_obj={"ok":True,"status":"refunded","message":"Refund was already issued."}
                    elif row["status"]!="delivered": result_obj={"ok":False,"status":row["status"],"error":"Only delivered orders can be refunded in this demo."}
                    else:
                        c.execute("UPDATE orders SET status='refunded' WHERE id=?",(oid,))
                        result_obj={"ok":True,"status":"refunded","amount":row["amount"],"reason":str(args.get("reason","customer request"))}
            else: result_obj={"error":"unknown tool"}
            events.append({"tool":name,"result":result_obj})
            messages.append({"role":"tool","tool_call_id":call_id,"content":json.dumps(result_obj)})
    return {"order_id":order_id,"resolution":answer,"tool_events":events}
