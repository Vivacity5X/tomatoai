"""Background eval worker consuming durable jobs from Redis Streams."""
import asyncio
import json
import os

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app import run_eval_job

STREAM="tomato:eval-jobs";GROUP="tomato-eval-workers";CONSUMER="eval-worker"

async def main():
    client=Redis.from_url(os.getenv("REDIS_URL","redis://redis:6379/0"),decode_responses=True)
    try:await client.xgroup_create(STREAM,GROUP,id="0-0",mkstream=True)
    except ResponseError as e:
        if "BUSYGROUP" not in str(e):raise
    print(f"eval worker ready: stream={STREAM} group={GROUP} consumer={CONSUMER}",flush=True)
    while True:
        pending=await client.xreadgroup(GROUP,CONSUMER,{STREAM:"0"},count=1)
        entries=[item for _,stream_entries in (pending or []) for item in stream_entries]
        if not entries:
            fresh=await client.xreadgroup(GROUP,CONSUMER,{STREAM:">"},count=1,block=5000)
            entries=[item for _,stream_entries in (fresh or []) for item in stream_entries]
        for entry_id,fields in entries:
            job_id=fields["job_id"]
            print(f"eval worker received job {job_id}",flush=True)
            await run_eval_job(job_id,json.loads(fields["payload"]))
            await client.xack(STREAM,GROUP,entry_id)
            await client.xdel(STREAM,entry_id)
            print(f"eval worker completed job {job_id}",flush=True)

if __name__=="__main__":asyncio.run(main())
