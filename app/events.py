"""Event relay: the hash-chained audit log is the outbox, Kafka (or a file/log) is just a downstream sink.

Why not Kafka *instead of* the database?  Kafka is a log, not a queryable store: the officer queue needs
"open work, by lane, oldest first", per-claim joins, duplicate-bill lookups and transactional state changes, all of
which are indexed queries here. Kafka earns its place for fan-out (analytics, notifications, a data lake, a second
consumer team) and for absorbing a burst far beyond the DB's write rate. So: the database stays the source of truth;
every state change is already an audit row written in the same transaction as the change; this relay tails those
rows by sequence number and publishes them. At-least-once, ordered per claim (key = claim_id), consumers dedupe on
`seq`. If Kafka is down the relay just falls behind and catches up: the claim flow is unaffected.

Events carry no personal data: claim id, action, actor, timestamp, audit sequence and hash.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Protocol

log = logging.getLogger("starr.events")


class Sink(Protocol):
    name: str

    def publish(self, events: list[dict]) -> None: ...      # raise on any failure; the relay will retry the batch
    def close(self) -> None: ...


class LogSink:
    """Append-only JSON lines: handy on-prem and for tests."""
    name = "log"

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def publish(self, events: list[dict]) -> None:
        with open(self.path, "a", encoding="utf-8") as fh:
            for e in events:
                fh.write(json.dumps(e, separators=(",", ":")) + "\n")

    def close(self) -> None:
        pass


class KafkaSink:
    """confluent-kafka producer: idempotent, acks=all, keyed by claim id (per-claim ordering), snappy/lz4 batches.
    Works with Confluent Cloud (set KAFKA_SECURITY=SASL_SSL and the key/secret) or an on-prem broker."""
    name = "kafka"

    def __init__(self, bootstrap: str, topic: str, conf: dict | None = None, producer=None):
        self.topic = topic
        if producer is None:
            from confluent_kafka import Producer                      # imported lazily: optional dependency
            base = {"bootstrap.servers": bootstrap, "enable.idempotence": True, "acks": "all", "compression.type": "lz4",
                    "linger.ms": 20, "batch.num.messages": 1000, "message.timeout.ms": 30000}
            producer = Producer({**base, **(conf or {})})
        self.p = producer

    def publish(self, events: list[dict]) -> None:
        errors: list[str] = []

        def cb(err, _msg):
            if err is not None:
                errors.append(str(err))

        for e in events:
            self.p.produce(self.topic, key=str(e.get("claim_id") or "-"), value=json.dumps(e, separators=(",", ":")), on_delivery=cb)
            self.p.poll(0)
        left = self.p.flush(30)
        if errors or left:
            raise RuntimeError(f"kafka delivery failed: {errors[:1] or f'{left} messages unsent'}")

    def close(self) -> None:
        try:
            self.p.flush(5)
        except Exception:
            pass


def make_sink(settings) -> Sink | None:
    kind = (settings.event_sink or "none").lower()
    if kind == "none":
        return None
    if kind == "log":
        return LogSink(settings.data_dir / "events.jsonl")
    if kind == "kafka":
        conf: dict = {}
        if settings.kafka_security:
            conf["security.protocol"] = settings.kafka_security
            if settings.kafka_security.startswith("SASL"):
                conf.update({"sasl.mechanisms": "PLAIN", "sasl.username": settings.kafka_key, "sasl.password": settings.kafka_secret})
        return KafkaSink(settings.kafka_bootstrap, settings.kafka_topic, conf)
    raise ValueError(f"unknown EVENT_SINK {kind!r}")


class Relay:
    """Tails the audit log from its saved cursor and hands batches to the sink. Safe to run in several processes
    only if they use different `name`s (each name has its own cursor); run one per sink."""

    def __init__(self, repo, sink: Sink, name: str | None = None, batch: int = 500, idle_s: float = 0.5):
        self.repo, self.sink, self.name = repo, sink, name or sink.name
        self.batch, self.idle_s = batch, idle_s
        self._stop = threading.Event()
        self._t: threading.Thread | None = None
        self.last_error: str | None = None
        self.owner = f"{os.uname().nodename}:{os.getpid()}:{id(self)}"

    def pump(self) -> int:
        """One pass. Returns how many events were published (0 when caught up or the sink is failing)."""
        if not self.repo.relay_lease(self.name, self.owner):             # another process is the active relay
            return 0
        cur = self.repo.relay_cursor(self.name)
        rows = self.repo.audit_after(cur, self.batch)
        if not rows:
            return 0
        events = [{"seq": r["seq"], "ts": r["ts"], "claim_id": r["claim_id"], "type": r["action"], "actor": r["actor"],
                   "hash": r["hash"]} for r in rows]
        try:
            self.sink.publish(events)
        except Exception as e:                                         # leave the cursor where it was: the batch is retried
            self.last_error = str(e)[:200]
            self.repo.relay_advance(self.name, cur, failed=len(events))
            log.warning("event relay %s failed: %s", self.name, e)
            return 0
        self.last_error = None
        self.repo.relay_advance(self.name, rows[-1]["seq"], sent=len(events))
        return len(events)

    def _loop(self) -> None:
        backoff = self.idle_s
        while not self._stop.is_set():
            n = 0
            try:
                n = self.pump()
                backoff = self.idle_s if (n or not self.last_error) else min(backoff * 2, 30)
            except Exception:
                log.exception("relay loop")
                backoff = min(backoff * 2, 30)
            if n < self.batch:
                self._stop.wait(backoff)

    def start(self) -> None:
        self._t = threading.Thread(target=self._loop, name=f"relay-{self.name}", daemon=True)
        self._t.start()

    def stop(self) -> None:
        self._stop.set()
        if self._t:
            self._t.join(5)
        self.sink.close()
