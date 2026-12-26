from __future__ import annotations

import datetime
import os
import threading
import time
from pathlib import Path

import pytest

from nodemaster import android_entry
from nodemaster._compat_pydantic import CompatBaseModel, ValidationError


def test_b16_compat_pydantic_mode_json_and_strict_int_float_rejection():
    class Sample(CompatBaseModel):
        count: int = 1
        opt_count: int | None = None
        when: datetime.datetime | None = None
        location: Path | None = None

    # mode="json" must serialize datetime and Path cleanly on both Pydantic v1 and v2
    item = Sample.model_validate({
        "count": 3,
        "opt_count": 4,
        "when": datetime.datetime(2026, 12, 26, 12, 0, tzinfo=datetime.UTC),
        "location": Path("/tmp/demo"),
    })
    dumped = item.model_dump(mode="json")
    assert dumped["count"] == 3
    assert isinstance(dumped["when"], str) and dumped["when"].startswith("2026-12-26")
    assert isinstance(dumped["location"], str)

    # Lossy floats for int / int | None MUST raise ValidationError (no silent 2.9 -> 2 truncation)
    with pytest.raises(ValidationError):
        Sample.model_validate({"count": 2.9})
    with pytest.raises(ValidationError):
        Sample.model_validate({"count": 1, "opt_count": 3.5})

    # Integral float 2.0 still accepted cleanly (matches Pydantic v2 non-strict int)
    ok = Sample.model_validate({"count": 2.0})
    assert ok.count == 2


def test_b14_p12_android_entry_callbacks_and_unexpected_exit(tmp_path: Path, monkeypatch):
    activity_log: list[tuple[int, int, str, int, int]] = []
    exits: list[str] = []

    class FakeBridge:
        def onTaskActivity(self, active_count: int, task_id: int, kind: str, done: int, total: int):
            activity_log.append((active_count, task_id, kind, done, total))

        def onServerExited(self, reason: str):
            exits.append(reason)

    android_entry.set_callbacks(FakeBridge())
    try:
        # Activity throttling allows 0 -> 1 and 1 -> 0 transitions immediately
        android_entry._handle_task_activity({"active_count": 1, "task_id": 7, "kind": "detect", "done": 0, "total": 10})
        android_entry._handle_task_activity({"active_count": 1, "task_id": 7, "kind": "detect", "done": 10, "total": 10})
        android_entry._handle_task_activity({"active_count": 0, "task_id": None, "kind": None, "done": 0, "total": 0})
        assert activity_log[0] == (1, 7, "detect", 0, 10)
        assert activity_log[-1] == (0, 0, "", 0, 0)

        # Unexpected exit callback propagates cleanly
        android_entry._notify_unexpected_exit("simulated crash")
        assert exits == ["simulated crash"]
    finally:
        android_entry.set_callbacks(None)
