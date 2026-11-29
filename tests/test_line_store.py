"""Tests for src/line_store.py 的記憶體實作（不需要資料庫）。

InMemoryLineEventStore 是 webhook 單元測試的替身，規則必須與 PostgreSQL 版相同
（PostgreSQL 版的同一組規則在 tests/test_schema_002.py 以真資料庫驗證）。
"""

from datetime import datetime, timedelta, timezone

import pytest

from line_store import (
    InMemoryLineEventStore,
    LineEventStore,
    PooledLineEventStore,
)

T0 = datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(clock):
    return InMemoryLineEventStore(clock=clock)


def test_both_implementations_follow_the_protocol(store):
    assert isinstance(store, LineEventStore)
    assert isinstance(PooledLineEventStore(pool=None), LineEventStore)


def test_record_is_idempotent_and_keeps_original_row(store):
    assert store.record("E1", "a" * 64, "message", False) is True
    assert store.record("E1", "b" * 64, "follow", True) is False
    assert store.events["E1"]["user_hash"] == "a" * 64
    assert store.events["E1"]["event_type"] == "message"
    assert store.status_of("E1") == "received"


def test_normal_flow(store):
    store.record("E1", None, "message", False)
    assert store.mark_processing("E1") is True
    assert store.mark_processing("E1") is False
    assert store.finish("E1", "done") is True
    assert store.status_of("E1") == "done"


def test_finish_requires_processing(store):
    store.record("E1", None, "message", False)
    assert store.finish("E1", "done") is False
    assert store.status_of("E1") == "received"


@pytest.mark.parametrize("terminal", ["done", "failed"])
@pytest.mark.parametrize("late", ["done", "failed"])
def test_terminal_status_is_never_overwritten(store, clock, terminal, late):
    store.record("E1", None, "message", False)
    store.mark_processing("E1")
    store.finish("E1", terminal)
    clock.now += timedelta(hours=1)
    assert store.mark_processing("E1") is False
    assert store.finish("E1", late) is False
    assert store.expire_open() == 0
    assert store.status_of("E1") == terminal


def test_unknown_event_transitions_return_false(store):
    assert store.mark_processing("missing") is False
    assert store.finish("missing", "done") is False
    assert store.status_of("missing") is None


@pytest.mark.parametrize("status", ["received", "processing", "retrying"])
def test_finish_rejects_non_terminal_status(store, status):
    store.record("E1", None, "message", False)
    store.mark_processing("E1")
    with pytest.raises(ValueError):
        store.finish("E1", status)
    assert store.status_of("E1") == "processing"


def test_expire_open_is_strictly_more_than_five_minutes(store, clock):
    store.record("RECEIVED", None, "message", False)
    store.record("PROCESSING", None, "message", False)
    store.mark_processing("PROCESSING")
    clock.now += timedelta(minutes=5)
    assert store.expire_open() == 0  # 剛好 5 分鐘不算逾時
    clock.now += timedelta(seconds=1)
    assert store.expire_open() == 2
    assert store.status_of("RECEIVED") == "failed"
    assert store.status_of("PROCESSING") == "failed"
    # 逾時之後才完成的請求不能把 failed 改回 done
    assert store.finish("PROCESSING", "done") is False


def test_updated_at_moves_with_transitions(store, clock):
    store.record("E1", None, "message", False)
    clock.now += timedelta(minutes=4)
    store.mark_processing("E1")
    clock.now += timedelta(minutes=4)
    # 從 processing 起算才 4 分鐘：不逾時
    assert store.expire_open() == 0
    assert store.events["E1"]["received_at"] == T0
    assert store.events["E1"]["updated_at"] == T0 + timedelta(minutes=4)
