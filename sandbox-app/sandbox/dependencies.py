import os
from time import sleep

import httpx
import psycopg
from psycopg.types.json import Jsonb
from redis import Redis


class Dependencies:
    def __init__(self, live, transport):
        self.live = live
        self.transport = transport
        self.cache = Redis.from_url(os.environ["REDIS_URL"], socket_timeout=1,
                                    socket_connect_timeout=1) if live else None

    def change(self, service, version, previous):
        if self.live:
            with psycopg.connect(connect_timeout=3) as db:
                db.execute(
                    """INSERT INTO change_events
                       (commit_sha, service_name, author, summary, config_diff)
                       VALUES (%s,%s,'sandbox','Routing version change',%s)""",
                    ("bad2410" if version.endswith("-bad") else "a312c01",
                     service, Jsonb({"from": previous, "to": version})),
                )

    def query(self, slow):
        if self.live:
            with psycopg.connect(connect_timeout=3) as db:
                if slow:
                    db.execute("SELECT pg_sleep(0.2)")
                db.execute("SELECT count(*) FROM service_topology").fetchone()
        elif slow:
            sleep(.2)

    @property
    def downstream_enabled(self):
        return self.live or self.transport is not None

    def call(self, service, request_id, storm):
        if not self.downstream_enabled:
            return False
        headers = {"X-Request-ID": request_id, "X-Storm": str(int(storm))}
        port = {"inventory-service": 8002, "payment-worker": 8003}[service]
        with httpx.Client(transport=self.transport, timeout=4, trust_env=False) as client:
            try:
                return client.post(f"http://{service}:{port}/simulate/request",
                                   headers=headers).is_success
            except httpx.HTTPError:
                return False
