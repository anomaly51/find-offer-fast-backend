"""Shared short-lived state. PostgreSQL remains the authority for users and money."""
import hashlib
import json
import logging
import secrets

from redis import Redis, RedisError

logger = logging.getLogger(__name__)


class Cache:
    def __init__(self, settings):
        self.prefix = settings.redis_prefix
        self.ttl = settings.cache_seconds
        self.client = Redis.from_url(
            settings.redis_url, decode_responses=True, socket_connect_timeout=2,
            socket_timeout=2, health_check_interval=30,
        ) if settings.redis_url else None

    def key(self, name):
        return f"{self.prefix}:{name}"

    def ready(self):
        return bool(self.client and self.client.ping())

    def close(self):
        if self.client:
            self.client.close()

    def allow_auth(self, address):
        # The script atomically creates the counter and its TTL across all replicas.
        key = self.key("rate:" + hashlib.sha256(address.encode()).hexdigest())
        return self.client.eval(
            "local n=redis.call('INCR',KEYS[1]); "
            "if n==1 then redis.call('EXPIRE',KEYS[1],60) end; return n", 1, key,
        ) <= 30

    def new_challenge(self, nonce_hash):
        self.client.set(self.key("nonce:" + nonce_hash), "1", ex=300, nx=True)

    def consume_challenge(self, nonce_hash):
        return self.client.getdel(self.key("nonce:" + nonce_hash)) is not None

    def invalidate(self):
        if self.client:
            try:
                # A new generation prevents stale concurrent readers from repopulating current data.
                self.client.set(self.key("generation"), secrets.token_hex(16))
            except RedisError:
                logger.warning("Redis cache invalidation unavailable; entries expire shortly")

    def read_through(self, name, load):
        if not self.client:
            return load()
        try:
            generation = self.client.get(self.key("generation")) or "0"
            key = self.key(f"data:{generation}:{name}")
            cached = self.client.get(key)
            if cached is not None:
                return json.loads(cached)
        except (RedisError, ValueError):
            return load()
        value = load()
        try:
            self.client.set(key, json.dumps(value), ex=self.ttl)
        except RedisError:
            pass  # Read caches may fail open; authentication state never does.
        return value
