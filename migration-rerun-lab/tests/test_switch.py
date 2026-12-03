"""换版演练回归测试：直接驱动 app/demo.py，需可用的 PostgreSQL（PGHOST 等环境变量）。

覆盖：冲突拒绝并回滚、成功换版后视图/外键指向新台账且巡检保留、
换版后移除设备登记被拒、登记与换版交错的四种次序、总用时含锁等待。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import demo  # noqa: E402


def _fresh():
    demo.reset_demo()
    st = demo.state()
    assert [r["device_no"] for r in st["view_rows"]] == [
        "A-1001", "A-1002", "A-1003", "A-1004", "A-1005", "A-1006",
    ]
    assert st["candidate"]["removed"] == ["A-1005", "A-1006"]
    assert st["candidate"]["added"] == ["A-2001"]
    return st


def _fk_target():
    conn = demo.connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT confrelid::regclass::text FROM pg_constraint "
                "WHERE conname = 'inspection_log_device_fk'"
            )
            return cur.fetchone()[0]
    finally:
        conn.close()


def _view_refs():
    conn = demo.connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_get_viewdef('switchdemo.device_detail'::regclass, true)")
            return cur.fetchone()[0]
    finally:
        conn.close()


def test_conflict_rolls_back_without_touching_fk_or_view():
    _fresh()
    assert _fk_target() == "switchdemo.device_ledger_current"
    ok = demo.register("A-1005", "会落到新版缺失设备")
    assert ok["ok"] and ok["inspection_id"] == 1
    try:
        demo.switch()
        raise AssertionError("应当因 A-1005 缺失而拒绝换版")
    except demo.SwitchConflict as exc:
        assert exc.missing_devices == ["A-1005"]
        assert exc.elapsed_ms is not None and exc.lock_wait_ms is not None
    st = demo.state()
    assert len(st["view_rows"]) == 6 and st["candidate"] is not None
    assert [r["device_no"] for r in st["inspections"]] == ["A-1005"]  # 已登记巡检保留
    assert _fk_target() == "switchdemo.device_ledger_current"
    assert "device_ledger_current" in _view_refs()
    assert st["history"][0]["outcome"] == "conflict"
    assert st["history"][0]["missing_devices"] == ["A-1005"]
    # 失败后旧台账仍可登记
    assert demo.register("A-1006", "旧台账照常")["ok"]


def test_switch_success_rebinds_view_and_fk_and_keeps_inspections():
    _fresh()
    assert demo.register("A-1001", "保留")["ok"]
    assert demo.register("A-1002", "保留")["ok"]
    r = demo.switch()
    assert r["ok"] and r["preserved_inspections"] == 2
    assert r["lock_wait_ms"] <= r["elapsed_ms"]
    st = demo.state()
    assert st["candidate"] is None
    assert [(x["device_no"], x["site"], x["inspection_count"]) for x in st["view_rows"]] == [
        ("A-1001", "北区中心站", 1),
        ("A-1002", "北区中心站", 1),
        ("A-1003", "南区中心站", 0),
        ("A-1004", "南区中心站", 0),
        ("A-2001", "东区新站", 0),
    ]
    # 原视图仍可查，出数来自新台账；巡检站点随新台账
    assert _fk_target().endswith("device_ledger_current")
    assert "device_ledger_current" in _view_refs()
    conn = demo.connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM switchdemo.inspection_log")
            assert cur.fetchone()[0] == 2
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema='switchdemo' ORDER BY 1"
            )
            tables = [r[0] for r in cur.fetchall()]
    finally:
        conn.close()
    assert "device_ledger_previous" not in tables
    # 换版后：移除设备登记被拒，新设备可登记
    assert demo.register("A-1005", "已移除")["code"] == "fk_violation"
    assert demo.register("A-2001", "新设备")["ok"]
    # 候选已不存在，二次换版给出明确拒绝
    try:
        demo.switch()
        raise AssertionError("候选不存在时应拒绝")
    except demo.SwitchConflict as exc:
        assert "候选台账不存在" in str(exc)


def _interleave(reg_device, reg_hold, reg_delay, sw_hold, sw_delay):
    _fresh()
    out = {}

    def do_reg():
        time.sleep(reg_delay / 1000.0)
        out["reg"] = demo.register(reg_device, "thread", reg_hold)

    def do_sw():
        time.sleep(sw_delay / 1000.0)
        try:
            out["sw"] = demo.switch(sw_hold)
        except demo.SwitchConflict as exc:
            out["sw"] = {
                "ok": False,
                "code": "conflict",
                "missing_devices": exc.missing_devices,
                "elapsed_ms": exc.elapsed_ms,
                "lock_wait_ms": exc.lock_wait_ms,
            }

    threads = [threading.Thread(target=do_reg), threading.Thread(target=do_sw)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def test_interleave_register_commits_before_switch_keeps_device():
    out = _interleave("A-1001", 600, 0, 0, 200)
    assert out["reg"]["ok"]
    assert out["sw"]["ok"] and out["sw"]["preserved_inspections"] == 1
    # 换版等待了登记的锁
    assert out["sw"]["lock_wait_ms"] >= 300
    assert out["sw"]["elapsed_ms"] >= out["sw"]["lock_wait_ms"]
    assert demo.state()["view_rows"][0]["inspection_count"] == 1


def test_interleave_register_of_removed_device_blocks_switch():
    out = _interleave("A-1005", 600, 0, 0, 200)
    assert out["reg"]["ok"]
    assert out["sw"]["code"] == "conflict"
    assert out["sw"]["missing_devices"] == ["A-1005"]
    assert out["sw"]["lock_wait_ms"] >= 300
    st = demo.state()
    assert len(st["view_rows"]) == 6  # 旧台账与引用关系照常
    assert st["candidate"] is not None


def test_interleave_switch_first_rejects_removed_device():
    out = _interleave("A-1005", 0, 200, 600, 0)
    assert out["sw"]["ok"]
    assert out["reg"]["code"] == "fk_violation"
    assert demo.state()["view_rows"][-1]["device_no"] == "A-2001"


def test_interleave_switch_first_allows_new_device():
    out = _interleave("A-2001", 0, 200, 600, 0)
    assert out["sw"]["ok"]
    assert out["reg"]["ok"]
    assert out["reg"]["inspection_total"] == 1


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failures = 0
    for fn in tests:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as exc:
            failures += 1
            print(f"FAIL {fn.__name__}: {exc}")
            import traceback
            traceback.print_exc()
    print(json.dumps({"tests": len(tests), "failures": failures}))
    sys.exit(1 if failures else 0)
