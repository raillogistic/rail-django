"""In-memory subscription and presence tracking with bounded capacity."""

from __future__ import annotations

from collections import OrderedDict
from django.utils import timezone

_MAX_TABLES = 256
_MAX_USERS_PER_TABLE = 500
_subscriptions: OrderedDict[str, OrderedDict[str, None]] = OrderedDict()
_presence: OrderedDict[str, OrderedDict[str, dict]] = OrderedDict()
_emission_timestamps: OrderedDict[str, float] = OrderedDict()


def _table_key(app: str, model: str) -> str:
    return f"{app}.{model}"


def _ensure_table_bucket(store: OrderedDict, key: str) -> OrderedDict:
    if key not in store:
        store[key] = OrderedDict()
        while len(store) > _MAX_TABLES:
            store.popitem(last=False)
    else:
        store.move_to_end(key)
    return store[key]


def subscribe(app: str, model: str, user_id: str) -> None:
    bucket = _ensure_table_bucket(_subscriptions, _table_key(app, model))
    uid = str(user_id)
    bucket[uid] = None
    bucket.move_to_end(uid)
    while len(bucket) > _MAX_USERS_PER_TABLE:
        bucket.popitem(last=False)


def unsubscribe(app: str, model: str, user_id: str) -> None:
    key = _table_key(app, model)
    if key in _subscriptions:
        _subscriptions[key].pop(str(user_id), None)


def set_presence(app: str, model: str, user_id: str, action: str) -> dict:
    payload = {
        "userId": str(user_id),
        "action": action,
        "timestamp": timezone.now().isoformat(),
    }
    bucket = _ensure_table_bucket(_presence, _table_key(app, model))
    uid = str(user_id)
    bucket[uid] = payload
    bucket.move_to_end(uid)
    while len(bucket) > _MAX_USERS_PER_TABLE:
        bucket.popitem(last=False)
    return payload


def list_presence(app: str, model: str) -> list[dict]:
    return list(_presence.get(_table_key(app, model), {}).values())


def can_emit(app: str, model: str, min_interval_seconds: float = 0.5) -> bool:
    from time import time

    key = _table_key(app, model)
    now = time()
    previous = _emission_timestamps.get(key, 0.0)
    if now - previous < min_interval_seconds:
        return False
    _emission_timestamps[key] = now
    _emission_timestamps.move_to_end(key)
    while len(_emission_timestamps) > _MAX_TABLES:
        _emission_timestamps.popitem(last=False)
    return True


def subscription_health(app: str, model: str) -> dict:
    key = _table_key(app, model)
    return {
        "table": key,
        "activeSubscribers": len(_subscriptions.get(key, {})),
        "activePresenceUsers": len(_presence.get(key, {})),
    }
