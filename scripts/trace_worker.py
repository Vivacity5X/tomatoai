"""Durable Redis Streams consumer that writes gateway traces to SQLite."""
import asyncio
import json
import os

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app import write_trace

STREAM="tomato:traces";GROUP="tomato-trace-workers";CONSUMER="trace-worker"

async def main():
    client=Redis.from_url(os.getenv("REDIS_URL","redis://redis:6379/0"),decode_responses=True)
    try:await client.xgroup_create(STREAM,GROUP,id="0-0",mkstream=True)
    except ResponseError as e:
        if "BUSYGROUP" not in str(e):raise
    print(f"trace worker ready: stream={STREAM} group={GROUP} consumer={CONSUMER}",flush=True)
    while True:
        pending=await client.xreadgroup(GROUP,CONSUMER,{STREAM:"0"},count=100)
        entries=[item for _,stream_entries in (pending or []) for item in stream_entries]
        if not entries:
            fresh=await client.xreadgroup(GROUP,CONSUMER,{STREAM:">"},count=100,block=5000)
            entries=[item for _,stream_entries in (fresh or []) for item in stream_entries]
        if not entries:continue
        for entry_id,fields in entries:
            item=json.loads(fields["payload"])
            await asyncio.to_thread(write_trace,*item)
            await client.xack(STREAM,GROUP,entry_id)
            await client.xdel(STREAM,entry_id)
        print(f"trace worker stored {len(entries)} trace(s)",flush=True)

if __name__=="__main__":asyncio.run(main())
