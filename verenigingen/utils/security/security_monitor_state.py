"""Where the SecurityMonitor keeps its state (#4433).

The monitor used to hold every window, incident and index in the memory of ONE process.
Production runs several gunicorn workers, so each saw only its own share of the traffic: a
detector threshold was counted per worker, the dashboard showed whichever worker answered,
and the scheduler and Zabbix never saw web-fed events.

`SharedMonitorState` keeps the same structures in Redis (`frappe.cache`), so every worker and
the scheduler read and write one set. `LocalMonitorState` is the old in-process behaviour,
kept for tests that need a monitor nobody else can see (#630).

Both expose the same collection-like objects, so the monitor's detector and merge logic is one
code path.

Rules for the shared state:
- Keys are built with `frappe.cache.make_key`, which prefixes the site's db name. Raw
  `frappe.cache().get/set` calls are NOT prefixed and would be shared across sites.
- Every key has a TTL, refreshed on write, so an idle store empties itself. The #1305 caps
  bound a busy one (windows are capped lists, incidents are trimmed to the same maxima).
- Values are JSON, never pickle.
- A window append is one atomic pipeline (RPUSH, LTRIM, EXPIRE). Incident create / merge /
  resolve are read-modify-write, so they run under one Redis lock (`lock()`).
- Redis errors are NOT swallowed here: the caller decides (see `SecurityMonitor.record_security_event`,
  which fails open and logs, so a store failure never blocks a request).
"""

import json
import threading
from collections import deque
from dataclasses import asdict, fields as dataclass_fields
from datetime import datetime

import frappe
from frappe.utils import get_datetime

# The longest detector window reads one hour of events.
WINDOW_TTL_SECONDS = 2 * 60 * 60
# Incidents count as active for 24h; the history is kept a week.
INCIDENT_TTL_SECONDS = 7 * 24 * 60 * 60
LOCK_TIMEOUT_SECONDS = 10
LOCK_WAIT_SECONDS = 5


# --- codecs ---------------------------------------------------------------------------


def _iso_or_value(value):
    return value.isoformat() if isinstance(value, datetime) else value


def encode_event(event: dict) -> str:
    return json.dumps({**event, "timestamp": _iso_or_value(event["timestamp"])}, default=str)


def decode_event(raw) -> dict:
    event = json.loads(raw)
    event["timestamp"] = get_datetime(event["timestamp"])
    return event


def encode_metrics(metrics) -> str:
    data = asdict(metrics)
    data["timestamp"] = _iso_or_value(data["timestamp"])
    return json.dumps(data, default=str)


def _known_fields(cls, data: dict) -> dict:
    """Only the fields this version of the dataclass has: a body written by another version
    (a field added or removed in a rolling deploy) must still be readable."""
    names = {f.name for f in dataclass_fields(cls)}
    return {k: v for k, v in data.items() if k in names}


def decode_metrics(raw):
    from verenigingen.utils.security.security_monitoring import SecurityMetrics

    data = json.loads(raw)
    data["timestamp"] = get_datetime(data["timestamp"])
    return SecurityMetrics(**_known_fields(SecurityMetrics, data))


def decode_or_skip(decode, raw):
    """`decode(raw)`, or None for an entry nothing can read (corrupt JSON, a shape this version
    does not know). One unreadable entry must not break every write and read for the 7 days its
    key lives, so it is skipped and logged (once per window)."""
    try:
        return decode(raw)
    except Exception:
        from verenigingen.utils.security.api_security_framework import _log_monitor_feed_failure_once

        # Own title and dedup key: a decode error must not mask a real feed failure of the same
        # exception type for the dedup window.
        _log_monitor_feed_failure_once(
            "unreadable shared monitor entry",
            "security_monitor_state",
            title="Security monitor unreadable entry",
        )
        return None


def encode_incident(incident) -> str:
    data = asdict(incident)
    data["timestamp"] = _iso_or_value(data["timestamp"])
    data["last_seen"] = _iso_or_value(data["last_seen"])
    data["threat_level"] = incident.threat_level.value
    return json.dumps(data, default=str)


def decode_incident(raw):
    from verenigingen.utils.security.security_monitoring import SecurityIncident, ThreatLevel

    data = json.loads(raw)
    data["timestamp"] = get_datetime(data["timestamp"])
    data["last_seen"] = get_datetime(data["last_seen"]) if data.get("last_seen") else None
    data["threat_level"] = ThreatLevel(data["threat_level"])
    return SecurityIncident(**_known_fields(SecurityIncident, data))


# --- redis plumbing -------------------------------------------------------------------


def shared_site_key(namespace: str, name: str) -> bytes:
    """Site-prefixed (`make_key` adds the db name); a raw key would be shared across sites.

    Built at every use, never cached on an object: the monitor is a process-wide singleton and
    one gunicorn worker serves several sites, so a key fixed at construction would send every
    later site's events to the first site's keys."""
    return frappe.cache.make_key(f"security_monitor:{namespace}:{name}")


def _pipeline_run(build):
    """Queue commands on one pipeline (`build(pipe)`) and execute them together."""
    pipe = frappe.cache.pipeline()
    build(pipe)
    return pipe.execute()


class SharedWindow:
    """A capped, expiring list in Redis with the slice of the `deque` interface the monitor uses."""

    def __init__(
        self, namespace, name, maxlen, encode=encode_event, decode=decode_event, ttl=WINDOW_TTL_SECONDS
    ):
        self.maxlen = maxlen
        self._namespace, self._name = namespace, name
        self._encode, self._decode, self._ttl = encode, decode, ttl

    @property
    def key(self):
        return shared_site_key(self._namespace, self._name)

    def append(self, item):
        key = self.key

        def build(pipe):
            pipe.rpush(key, self._encode(item))
            pipe.ltrim(key, -self.maxlen, -1)
            pipe.expire(key, self._ttl)

        _pipeline_run(build)

    def _items(self):
        key = self.key
        decoded = (
            decode_or_skip(self._decode, raw) for raw in _pipeline_run(lambda p: p.lrange(key, 0, -1))[0]
        )
        return [item for item in decoded if item is not None]

    def __iter__(self):
        return iter(self._items())

    def __len__(self):
        key = self.key
        return _pipeline_run(lambda p: p.llen(key))[0]

    def __getitem__(self, index):
        return self._items()[index]

    def clear(self):
        key = self.key
        _pipeline_run(lambda p: p.delete(key))


class SharedIncidents:
    """Incident history: ids in an ordered list, bodies in a hash (so a resolve updates both views)."""

    def __init__(self, namespace):
        self._namespace = namespace

    # Keys are built at use (see `_key`), so a worker serving several sites stays site-correct.
    @property
    def order_key(self):
        return shared_site_key(self._namespace, "incident_order")

    @property
    def bodies_key(self):
        return shared_site_key(self._namespace, "incident_data")

    @property
    def active_key(self):
        return shared_site_key(self._namespace, "incident_active")

    @property
    def medium_key(self):
        return shared_site_key(self._namespace, "incident_open_medium")

    @property
    def history_ids_key(self):
        """SET of the ids in the history list. A body lives exactly while its id is in this set
        or in the active set; that is how `cap` and `SharedActiveThreats.__delitem__` decide."""
        return shared_site_key(self._namespace, "incident_history_ids")

    @property
    def seq_key(self):
        return shared_site_key(self._namespace, "incident_seq")

    LEVELS = ("low", "medium", "high", "critical")  # eviction order, lowest priority first

    def tier_key(self, level):
        """Sorted set of the active incident ids of one level, scored by their timestamp."""
        return shared_site_key(self._namespace, f"incident_active_{level}")

    def _touch(self, pipe):
        keys = (
            self.order_key,
            self.bodies_key,
            self.active_key,
            self.medium_key,
            self.seq_key,
            self.history_ids_key,
        )
        for key in keys + tuple(self.tier_key(level) for level in self.LEVELS):
            pipe.expire(key, INCIDENT_TTL_SECONDS)

    def write(self, incident):
        """Refresh the body of an incident, unless it is in neither the history nor the active
        set (trimmed and then resolved): its body was deleted with its last reference and a
        write here would bring it back with nothing left to delete it."""
        id_ = incident.incident_id
        refs = _pipeline_run(
            lambda p: [p.sismember(self.history_ids_key, id_), p.hexists(self.active_key, id_)]
        )
        if not any(refs):
            return

        def build(pipe):
            pipe.hset(self.bodies_key, incident.incident_id, encode_incident(incident))
            self._touch(pipe)

        _pipeline_run(build)

    def bodies(self, ids):
        if not ids:
            return []
        raws = _pipeline_run(lambda p: p.hmget(self.bodies_key, ids))[0]
        decoded = (decode_or_skip(decode_incident, raw) for raw in raws if raw is not None)
        return [incident for incident in decoded if incident is not None]

    # list-like history
    def append(self, incident):
        def build(pipe):
            pipe.hset(self.bodies_key, incident.incident_id, encode_incident(incident))
            pipe.rpush(self.order_key, incident.incident_id)
            pipe.sadd(self.history_ids_key, incident.incident_id)
            self._touch(pipe)

        _pipeline_run(build)

    def cap(self, maxlen):
        """Drop the oldest history beyond `maxlen`, with their bodies."""
        overflow = _pipeline_run(lambda p: p.llen(self.order_key))[0] - maxlen
        if overflow <= 0:
            return
        dropped = _pipeline_run(lambda p: p.lrange(self.order_key, 0, overflow - 1))[0]
        # An incident can leave the history while still open: its body is the active set's too.
        still_open = _pipeline_run(lambda p: [p.hexists(self.active_key, i) for i in dropped])
        gone = [i for i, open_ in zip(dropped, still_open) if not open_]

        def build(pipe):
            pipe.ltrim(self.order_key, overflow, -1)
            pipe.srem(self.history_ids_key, *dropped)
            if gone:
                pipe.hdel(self.bodies_key, *gone)

        _pipeline_run(build)

    def __len__(self):
        return _pipeline_run(lambda p: p.llen(self.order_key))[0]

    def __iter__(self):
        return iter(self[:])

    def __getitem__(self, index):
        ids = _pipeline_run(lambda p: p.lrange(self.order_key, 0, -1))[0][index]
        if isinstance(index, slice):
            return self.bodies([i.decode() if isinstance(i, bytes) else i for i in ids])
        found = self.bodies([ids.decode() if isinstance(ids, bytes) else ids])
        if not found:
            raise IndexError(index)
        return found[0]

    # active-threat mapping
    def active(self):
        return SharedActiveThreats(self)

    def open_medium(self):
        return SharedOpenMediumIndex(self)

    def next_seq(self):
        def build(pipe):
            pipe.incr(self.seq_key)
            pipe.expire(self.seq_key, INCIDENT_TTL_SECONDS)

        return int(_pipeline_run(build)[0]) - 1


class SharedActiveThreats:
    """`dict`-like view of the incidents that are open (not resolved or evicted)."""

    def __init__(self, incidents: SharedIncidents):
        self._i = incidents

    def get(self, incident_id, default=None):
        if incident_id is None:
            return default
        found = self._i.bodies([incident_id]) if self.__contains__(incident_id) else []
        return found[0] if found else default

    def __getitem__(self, incident_id):
        found = self.get(incident_id)
        if found is None:
            raise KeyError(incident_id)
        return found

    def __contains__(self, incident_id):
        return bool(_pipeline_run(lambda p: p.hexists(self._i.active_key, incident_id))[0])

    def __setitem__(self, incident_id, incident):
        def build(pipe):
            pipe.hset(self._i.bodies_key, incident_id, encode_incident(incident))
            pipe.hset(self._i.active_key, incident_id, 1)
            pipe.zadd(
                self._i.tier_key(incident.threat_level.value), {incident_id: incident.timestamp.timestamp()}
            )
            self._i._touch(pipe)

        _pipeline_run(build)

    def __delitem__(self, incident_id):
        """Close an incident (resolve, auto-resolve, evict). Its body goes with it unless the
        history still lists it; the history's `cap` deletes it when it is trimmed later."""
        in_history = _pipeline_run(lambda p: p.sismember(self._i.history_ids_key, incident_id))[0]

        def build(pipe):
            pipe.hdel(self._i.active_key, incident_id)
            for level in self._i.LEVELS:
                pipe.zrem(self._i.tier_key(level), incident_id)
            if not in_history:
                pipe.hdel(self._i.bodies_key, incident_id)

        _pipeline_run(build)

    def evict_one(self, cutoff):
        """Drop the lowest-priority open incident, oldest first within a level (as the in-process
        monitor does): first anything older than `cutoff`, then LOW, MEDIUM, HIGH, CRITICAL.
        A handful of sorted-set reads, however many incidents are open."""
        levels, limit = self._i.LEVELS, cutoff.timestamp()

        def build(pipe):
            for level in levels:
                pipe.zrangebyscore(
                    self._i.tier_key(level), "-inf", f"({limit}", start=0, num=1, withscores=True
                )
            for level in levels:
                pipe.zrange(self._i.tier_key(level), 0, 0, withscores=True)

        found = _pipeline_run(build)
        stale = [hit[0] for hit in found[: len(levels)] if hit]
        oldest_per_level = [hit[0] for hit in found[len(levels) :] if hit]
        victims = [min(stale, key=lambda hit: hit[1])] if stale else oldest_per_level[:1]
        if victims:
            del self[victims[0][0].decode()]
            return
        # Open ids with no sorted-set entry (written by an older version): still make room.
        ids = _pipeline_run(lambda p: p.hkeys(self._i.active_key))[0]
        if ids:
            del self[ids[0].decode()]

    def __len__(self):
        return _pipeline_run(lambda p: p.hlen(self._i.active_key))[0]

    def keys(self):
        return [incident_id for incident_id, _incident in self.items()]

    def items(self):
        """Oldest first, so a tie in the eviction order goes to the oldest incident."""
        ids = [i.decode() for i in _pipeline_run(lambda p: p.hkeys(self._i.active_key))[0]]
        bodies = [b for b in self._i.bodies(ids)]
        return [(b.incident_id, b) for b in sorted(bodies, key=lambda b: b.timestamp)]

    def values(self):
        return [incident for _id, incident in self.items()]

    def __iter__(self):
        return iter([incident_id for incident_id, _incident in self.items()])


class SharedOpenMediumIndex:
    """`dict`-like (merge key tuple -> incident id), the key stored as JSON."""

    def __init__(self, incidents: SharedIncidents):
        self._i = incidents

    @staticmethod
    def _encode_merge_key(key):
        return json.dumps(list(key))

    def get(self, key, default=None):
        raw = _pipeline_run(lambda p: p.hget(self._i.medium_key, self._encode_merge_key(key)))[0]
        return raw.decode() if raw is not None else default

    def __setitem__(self, key, incident_id):
        def build(pipe):
            pipe.hset(self._i.medium_key, self._encode_merge_key(key), incident_id)
            pipe.expire(self._i.medium_key, INCIDENT_TTL_SECONDS)

        _pipeline_run(build)

    def __delitem__(self, key):
        _pipeline_run(lambda p: p.hdel(self._i.medium_key, self._encode_merge_key(key)))

    def __len__(self):
        return _pipeline_run(lambda p: p.hlen(self._i.medium_key))[0]

    def items(self):
        raw = _pipeline_run(lambda p: p.hgetall(self._i.medium_key))[0]
        return [(tuple(json.loads(k)), v.decode()) for k, v in raw.items()]


# --- the two states -------------------------------------------------------------------


class SharedMonitorState:
    """Everything the monitor tracks, in Redis, shared by every worker of the site."""

    shared = True

    def __init__(self, window_sizes: dict, max_metrics: int, namespace: str = "default"):
        self._namespace = namespace
        self.sliding_windows = {
            name: SharedWindow(namespace, f"window:{name}", maxlen) for name, maxlen in window_sizes.items()
        }
        self.metrics_history = SharedWindow(
            namespace, "metrics", max_metrics, encode=encode_metrics, decode=decode_metrics
        )
        self._incidents = SharedIncidents(namespace)
        self.incidents = self._incidents
        self.active_threats = self._incidents.active()
        self.open_medium_index = self._incidents.open_medium()

    def next_seq(self):
        return self._incidents.next_seq()

    def lock(self):
        """One Redis lock per site and namespace for incident create / merge / resolve."""
        return frappe.cache.lock(
            shared_site_key(self._namespace, "lock"),
            timeout=LOCK_TIMEOUT_SECONDS,
            blocking_timeout=LOCK_WAIT_SECONDS,
        )

    def persist(self, incident):
        self._incidents.write(incident)

    def cap_incidents(self, maxlen):
        self._incidents.cap(maxlen)

    def clear(self):
        """Delete this namespace's keys (test cleanup)."""
        keys = [w.key for w in self.sliding_windows.values()] + [self.metrics_history.key]
        i = self._incidents
        keys += [
            i.order_key,
            i.bodies_key,
            i.active_key,
            i.medium_key,
            i.seq_key,
            i.history_ids_key,
            *[i.tier_key(level) for level in i.LEVELS],
            shared_site_key(self._namespace, "lock"),
        ]
        _pipeline_run(lambda p: p.delete(*keys))


# One module-level lock, not an attribute: the monitor is pickled when a LOW incident's
# auto-resolve is enqueued, and a lock cannot be pickled.
_LOCAL_LOCK = threading.RLock()


class LocalMonitorState:
    """The monitor's original per-process state; nothing outside this object can see it."""

    shared = False

    def __init__(self, window_sizes: dict, max_metrics: int):
        self.incidents = []
        self.active_threats = {}
        self.open_medium_index = {}
        self.metrics_history = deque(maxlen=max_metrics)
        self.sliding_windows = {name: deque(maxlen=maxlen) for name, maxlen in window_sizes.items()}
        self._counter = 0

    def next_seq(self):
        seq = self._counter
        self._counter += 1
        return seq

    def lock(self):
        return _LOCAL_LOCK

    def persist(self, incident):
        """In-place mutation is already visible; nothing to write."""

    def cap_incidents(self, maxlen):
        if len(self.incidents) > maxlen:
            del self.incidents[: len(self.incidents) - maxlen]

    def clear(self):
        pass
