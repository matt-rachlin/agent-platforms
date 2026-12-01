import json

from fastapi import APIRouter, Depends
from sse_starlette.sse import EventSourceResponse

from claw.observe import Observer
from claw.server.deps import get_observer

router = APIRouter()


@router.get("/activity")
async def get_activity(observer: Observer = Depends(get_observer)):
    return observer.get_activity()


@router.get("/activity/stream")
async def stream_activity(observer: Observer = Depends(get_observer)):
    async def event_generator():
        async for event in observer.subscribe_events():
            yield {"event": event["event_type"], "data": json.dumps(event)}

    return EventSourceResponse(event_generator())
