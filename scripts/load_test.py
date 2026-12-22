"""Repeatable 50-stream gateway benchmark using an in-process mock provider."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import statistics
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

mock = FastAPI()
PROVIDER_DELAY = 0.025

@mock.post("/v1/chat/completions")
async def completion(req: Request):
    body=await req.json()
    async def stream():
        yield 'data: '+json.dumps({"id":"mock-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":None}]})+'\n\n'
        await asyncio.sleep(PROVIDER_DELAY)
        yield 'data: '+json.dumps({"id":"mock-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":None}]})+'\n\n'
        yield 'data: '+json.dumps({"id":"mock-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":12,"completion_tokens":1,"total_tokens":13}})+'\n\n'
        yield 'data: [DONE]\n\n'
    if body.get("stream"): return StreamingResponse(stream(),media_type="text/event-stream")
    return {"id":"mock-1","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":12,"completion_tokens":1}}

def serve(app,port):
    server=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=port,log_level="error",lifespan="on"))
    thread=threading.Thread(target=server.run,daemon=True);thread.start()
    deadline=time.time()+10
    while time.time()<deadline:
        try:
            with socket.create_connection(("127.0.0.1",port),timeout=.2): return server,thread
        except OSError: time.sleep(.05)
    raise RuntimeError(f"server did not start on {port}")

def percentile(values,q):
    values=sorted(values)
    return values[min(len(values)-1,round((len(values)-1)*q))] if values else 0

async def batch(url,count,headers):
    body={"model":"auto","stream":True,"messages":[{"role":"user","content":"benchmark stream"}]}
    async with httpx.AsyncClient(timeout=30) as client:
        async def one():
            start=time.perf_counter(); first=None; chunks=0; setup=0.0; pre_provider=0.0; headers_ms=0.0
            async with client.stream("POST",url,headers=headers,json=body) as response:
                headers_ms=(time.perf_counter()-start)*1000
                response.raise_for_status()
                setup=float(response.headers.get("x-tomato-gateway-setup-ms","0"))
                pre_provider=float(response.headers.get("x-tomato-gateway-pre-provider-ms","0"))
                async for line in response.aiter_lines():
                    if line.startswith("data:"):
                        if first is None:first=(time.perf_counter()-start)*1000
                        chunks+=1
            return first or (time.perf_counter()-start)*1000,chunks,setup,headers_ms,pre_provider
        return await asyncio.gather(*(one() for _ in range(count)))

async def main(count):
    os.environ.update({"ENABLE_TEST_HOOKS":"true","ADMIN_TOKEN":"local-load-test-token","GROQ_API_KEY":"local-mock-key","GROQ_CHAT_URL":"http://127.0.0.1:8091/v1/chat/completions","GROQ_MODEL":"mock-chat","GEMINI_API_KEY":"local-mock-key","GEMINI_CHAT_URL":"http://127.0.0.1:8091/v1/chat/completions","SHADOW_PROVIDER":"gemini","SHADOW_SAMPLE_RATE":"1","DATABASE_PATH":f"data/load-test-{uuid.uuid4().hex[:8]}.db"})
    mock_server,mock_thread=serve(mock,8091)
    from app import app
    gateway,gateway_thread=serve(app,8092)
    admin={"Authorization":"Bearer local-load-test-token"}
    async with httpx.AsyncClient(timeout=30) as client:
        team=(await client.post("http://127.0.0.1:8092/api/eval/team",headers=admin,json={"name":"load-test","rpm":count+20,"budget_inr":10000,"token_budget":1000000})).json()
    team_headers={"Authorization":"Bearer "+team["api_key"]}
    warmup=min(10,count)
    await asyncio.gather(batch("http://127.0.0.1:8091/v1/chat/completions",warmup,{}),batch("http://127.0.0.1:8092/v1/chat/completions",warmup,team_headers))
    direct=await batch("http://127.0.0.1:8091/v1/chat/completions",count,{})
    through=await batch("http://127.0.0.1:8092/v1/chat/completions",count,team_headers)
    direct_ttft=[x[0] for x in direct];gateway_ttft=[x[0] for x in through];gateway_setup=[x[2] for x in through];direct_headers=[x[3] for x in direct];gateway_pre=[x[4] for x in through]
    overhead=percentile(gateway_pre,.95)
    async with httpx.AsyncClient(timeout=30) as client:
        await client.post("http://127.0.0.1:8092/v1/chat/completions",headers=team_headers,json={"model":"auto","messages":[{"role":"system","content":"Benchmark shadow route"},{"role":"user","content":"Compare this hidden candidate response."}]})
        for _ in range(100):
            shadow=(await client.get("http://127.0.0.1:8092/api/admin/shadow-report",headers=admin)).json()
            if shadow["runs"]:break
            await asyncio.sleep(.02)
        dashboard=(await client.get("http://127.0.0.1:8092/api/admin/dashboard",headers=admin)).json()
    report={"concurrency":count,"warmup_streams_per_path":warmup,"provider_delay_ms":PROVIDER_DELAY*1000,"direct_provider_headers_p95_ms":round(percentile(direct_headers,.95),2),"direct_provider_ttft_p50_ms":round(percentile(direct_ttft,.5),2),"direct_provider_ttft_p95_ms":round(percentile(direct_ttft,.95),2),"gateway_ttft_p50_ms":round(percentile(gateway_ttft,.5),2),"gateway_ttft_p95_ms":round(percentile(gateway_ttft,.95),2),"gateway_pre_provider_p50_ms":round(percentile(gateway_pre,.5),2),"gateway_pre_provider_p95_ms":round(percentile(gateway_pre,.95),2),"gateway_setup_p50_ms":round(percentile(gateway_setup,.5),2),"gateway_setup_p95_ms":round(percentile(gateway_setup,.95),2),"estimated_gateway_overhead_p95_ms":round(overhead,2),"streams_completed":sum(x[1]>0 for x in through),"dashboard_trace_count":dashboard["metrics"]["requests"],"trace_dropped":dashboard["metrics"]["trace_dropped"],"shadow_comparisons":len(shadow["runs"]),"provider":"local mock; not a live-provider benchmark"}
    print(json.dumps(report,indent=2))
    gateway.should_exit=True;mock_server.should_exit=True
    gateway_thread.join(timeout=2);mock_thread.join(timeout=2)

if __name__=="__main__":
    parser=argparse.ArgumentParser();parser.add_argument("--concurrency",type=int,default=50);args=parser.parse_args()
    asyncio.run(main(max(1,args.concurrency)))
