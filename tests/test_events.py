import json

from app.db import Repo
from app.events import KafkaSink, LogSink, Relay


class FakeSink:
    name = "fake"

    def __init__(self):
        self.batches, self.fail = [], False

    def publish(self, events):
        if self.fail:
            raise RuntimeError("broker down")
        self.batches.append(list(events))

    def close(self):
        pass


def _repo(db_target):
    r = Repo(db_target)
    for i in range(5):
        r.audit(f"C{i % 2}", "t", f"act{i}", {"secret": "pii"})
    return r


def test_relay_publishes_in_order_without_pii_and_catches_up_after_outage(db_target):
    r, sink = _repo(db_target), FakeSink()
    relay = Relay(r, sink)
    sink.fail = True
    assert relay.pump() == 0 and relay.last_error and r.relay_cursor("fake") == 0           # outage: cursor stays put
    assert r.relay_stats("fake")["failed"] == 5
    sink.fail = False
    assert relay.pump() == 5 and relay.last_error is None
    ev = [e for b in sink.batches for e in b]
    assert [e["seq"] for e in ev] == [1, 2, 3, 4, 5]
    assert all("detail" not in e and "pii" not in json.dumps(e) for e in ev)
    r.audit("C9", "t", "later", {})
    assert relay.pump() == 1 and r.relay_stats("fake")["lag"] == 0                          # incremental, nothing re-sent
    r.close()


def test_only_one_relay_publishes_at_a_time(db_target):
    r = _repo(db_target)
    a, b = Relay(r, FakeSink()), Relay(r, FakeSink())
    assert a.pump() == 5
    r.audit("C1", "t", "x", {})
    assert b.pump() == 0                                                                     # a holds the lease; b stands by
    r._x("UPDATE relay_cursor SET lease_until=0")                                            # a's lease lapses (crash)
    assert b.pump() == 1
    r.close()


def test_kafka_sink_keys_by_claim_and_reports_delivery_failure():
    class P:
        def __init__(self, fail):
            self.sent, self.fail = [], fail

        def produce(self, topic, key, value, on_delivery):
            self.sent.append((topic, key, json.loads(value)))
            on_delivery("broker unreachable" if self.fail else None, None)

        def poll(self, _):
            pass

        def flush(self, _):
            return 0
    ok = P(False)
    KafkaSink("x", "topic", producer=ok).publish([{"claim_id": "C1", "seq": 1}, {"claim_id": None, "seq": 2}])
    assert [(t, k) for t, k, _ in ok.sent] == [("topic", "C1"), ("topic", "-")]
    import pytest
    with pytest.raises(RuntimeError):
        KafkaSink("x", "topic", producer=P(True)).publish([{"claim_id": "C1", "seq": 1}])


def test_log_sink_appends_json_lines(tmp_path):
    s = LogSink(tmp_path / "e.jsonl")
    s.publish([{"seq": 1}, {"seq": 2}])
    s.publish([{"seq": 3}])
    assert [json.loads(x)["seq"] for x in (tmp_path / "e.jsonl").read_text().splitlines()] == [1, 2, 3]
