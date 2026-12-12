"""Live events for open apps: "a report arrived, show the rating screen".

Every API replica keeps its own WebSocket connections. An event published on one replica
reaches sockets on the others through a Redis pub/sub channel. Events are hints only:
a phone that was offline asks /review-queue after it reconnects, so nothing is lost.
"""
import asyncio
import json
import logging
from collections import defaultdict

from redis import RedisError
from redis.asyncio import Redis as AsyncRedis

logger = logging.getLogger(__name__)


class Hub:
    def __init__(self, cache, redis_url: str):
        self.cache = cache
        self.redis_url = redis_url
        self.channel = cache.key("events")
        self.queues: dict[str, set[asyncio.Queue]] = defaultdict(set)
        self.loop: asyncio.AbstractEventLoop | None = None

    def join(self, user_id: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        self.queues[user_id].add(queue)
        return queue

    def leave(self, user_id: str, queue: asyncio.Queue):
        self.queues[user_id].discard(queue)
        if not self.queues[user_id]:
            del self.queues[user_id]

    def deliver(self, envelope: dict):
        """Runs on the event loop: hand the event to this replica's sockets."""
        event = envelope["event"]
        for user_id in envelope["to"]:
            for queue in self.queues.get(user_id, ()):
                if queue.full():
                    continue  # A stuck client catches up through /review-queue.
                queue.put_nowait(event)

    def publish(self, to, event: dict):
        """Safe to call from request threads, after the database commit."""
        envelope = {"to": sorted(set(to)), "event": event}
        if not envelope["to"]:
            return
        if self.cache.client:
            try:
                self.cache.client.publish(self.channel, json.dumps(envelope))
                return
            except RedisError:
                logger.warning("Redis publish failed; delivering to local sockets only")
        if self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.deliver, envelope)

    async def listen(self):
        while True:
            client = AsyncRedis.from_url(self.redis_url, decode_responses=True,
                                         socket_connect_timeout=5, health_check_interval=30)
            pubsub = client.pubsub()
            try:
                await pubsub.subscribe(self.channel)
                while True:
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=30)
                    if message is not None:
                        self.deliver(json.loads(message["data"]))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Redis event subscription dropped; reconnecting")
                await asyncio.sleep(2)
            finally:
                try:
                    await pubsub.aclose()
                    await client.aclose()
                except Exception:
                    pass
