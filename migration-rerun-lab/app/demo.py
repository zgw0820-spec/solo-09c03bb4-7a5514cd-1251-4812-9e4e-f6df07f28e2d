"""换版演练：现行台账 → 候选台账的在线切换。

关键点：
- 换版在一个事务内完成：先锁住巡检表与两张台账，阻断新登记并等待已持锁事务提交；
- 提交前检查所有已提交巡检引用的设备是否都在候选台账中，缺失则整体回滚；
- 换版成功后巡检表外键与设备详情视图都指向新台账，巡检行原样保留；
- 失败时旧台账、视图、外键不变，等待中的登记继续按旧台账校验；
- 总用时自打开事务起算，包含等待其他事务释放锁的时间。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import psycopg2
from psycopg2 import errors as pg_errors

PGHOST = os.environ.get("PGHOST", "localhost")
PGPORT = os.environ.get("PGPORT", "5432")
PGUSER = os.environ.get("PGUSER", "postgres")
PGPASSWORD = os.environ.get("PGPASSWORD") or None
PGADMIN_DB = os.environ.get("PGADMIN_DB", "postgres")

SCHEMA = "switchdemo"
INIT_SQL = Path(
    os.environ.get("DEMO_SQL_PATH")
    or (Path(__file__).resolve().parent.parent / "db" / "init.sql")
)

VIEW_SQL = f"""
CREATE VIEW {SCHEMA}.device_detail AS
SELECT l.device_no,
       l.site,
       count(i.id)::int       AS inspection_count,
       max(i.inspected_at)    AS last_inspected_at
FROM {SCHEMA}.device_ledger_current l
LEFT JOIN {SCHEMA}.inspection_log i ON i.device_no = l.device_no
GROUP BY l.device_no, l.site
"""


class SwitchConflict(RuntimeError):
    """换版被拒绝：已提交巡检引用了新版缺失的设备，或候选版已不存在。"""

    def __init__(self, message: str, missing_devices: list[str] | None = None,
                 elapsed_ms: float | None = None, lock_wait_ms: float | None = None):
        super().__init__(message)
        self.missing_devices = missing_devices or []
        self.elapsed_ms = elapsed_ms
        self.lock_wait_ms = lock_wait_ms


def connect(autocommit: bool = False):
    conn = psycopg2.connect(
        host=PGHOST, port=PGPORT, user=PGUSER, password=PGPASSWORD, dbname=PGADMIN_DB
    )
    conn.autocommit = autocommit
    return conn


def _ms(t0: float) -> float:
    return round((time.monotonic() - t0) * 1000.0, 1)


def ensure_demo() -> bool:
    """首次启动时写入样例。

    容器首次启动已由 db/init.sql 建好 schema，这里只做完整性检查：
    现行台账、巡检表、视图都在才视为可用，否则重放 init.sql。
    """
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT to_regclass('{SCHEMA}.demo_meta') IS NOT NULL")
            ready = cur.fetchone()[0]
            if ready:
                # 候选台账在换版成功后已不存在，不能据此判定未初始化。
                for rel in (
                    "device_ledger_current",
                    "inspection_log",
                    "device_detail",
                ):
                    cur.execute(f"SELECT to_regclass('{SCHEMA}.{rel}') IS NOT NULL")
                    ready = ready and cur.fetchone()[0]
    finally:
        conn.close()
    if ready:
        return False
    reset_demo()
    return True


def _logging(level: str, message: str) -> None:
    print(f"[switchdemo][{level}] {message}", flush=True)


def reset_demo() -> None:
    """重放样例初始化脚本（DROP SCHEMA CASCADE + 重建），用于反复演练。"""
    sql = INIT_SQL.read_text(encoding="utf-8")
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _candidate_exists(cur) -> bool:
    cur.execute(f"SELECT to_regclass('{SCHEMA}.device_ledger_candidate') IS NOT NULL")
    return cur.fetchone()[0]


def state() -> dict:
    """页面展示用：现行台账（通过原视图）、候选对比、巡检、换版历史。"""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT device_no, site, inspection_count, last_inspected_at "
                f"FROM {SCHEMA}.device_detail ORDER BY device_no"
            )
            view_rows = [
                {
                    "device_no": r[0],
                    "site": r[1],
                    "inspection_count": r[2],
                    "last_inspected_at": r[3],
                }
                for r in cur.fetchall()
            ]
            cur.execute(
                f"SELECT device_no, site FROM {SCHEMA}.device_ledger_current ORDER BY device_no"
            )
            current = [{"device_no": r[0], "site": r[1]} for r in cur.fetchall()]

            candidate = None
            if _candidate_exists(cur):
                cur.execute(
                    f"SELECT device_no, site FROM {SCHEMA}.device_ledger_candidate "
                    f"ORDER BY device_no"
                )
                cand_rows = [{"device_no": r[0], "site": r[1]} for r in cur.fetchall()]
                cur_dev = {r["device_no"]: r["site"] for r in current}
                cand_dev = {r["device_no"]: r["site"] for r in cand_rows}
                candidate = {
                    "rows": cand_rows,
                    "removed": sorted(set(cur_dev) - set(cand_dev)),
                    "added": sorted(set(cand_dev) - set(cur_dev)),
                    "site_changed": sorted(
                        d for d in set(cur_dev) & set(cand_dev) if cur_dev[d] != cand_dev[d]
                    ),
                }

            cur.execute(
                f"SELECT i.id, i.device_no, l.site, i.note, i.inspected_at "
                f"FROM {SCHEMA}.inspection_log i "
                f"LEFT JOIN {SCHEMA}.device_ledger_current l ON l.device_no = i.device_no "
                f"ORDER BY i.id DESC LIMIT 30"
            )
            inspections = [
                {
                    "id": r[0],
                    "device_no": r[1],
                    "site": r[2],
                    "note": r[3],
                    "inspected_at": r[4],
                }
                for r in cur.fetchall()
            ]

            cur.execute(
                f"SELECT id, attempted_at, outcome, elapsed_ms, lock_wait_ms, "
                f"missing_devices, preserved_inspections, detail "
                f"FROM {SCHEMA}.switch_history ORDER BY id DESC LIMIT 10"
            )
            history = [
                {
                    "id": r[0],
                    "attempted_at": r[1],
                    "outcome": r[2],
                    "elapsed_ms": float(r[3]),
                    "lock_wait_ms": float(r[4]),
                    "missing_devices": r[5] or [],
                    "preserved_inspections": r[6],
                    "detail": r[7],
                }
                for r in cur.fetchall()
            ]
    finally:
        conn.close()
    return {
        "view_rows": view_rows,
        "current": current,
        "candidate": candidate,
        "inspections": inspections,
        "history": history,
    }


def register(device_no: str, note: str = "", hold_ms: int = 0) -> dict:
    """按设备号登记巡检：一个事务写一行，外键校验在提交前完成。"""
    device_no = (device_no or "").strip()
    note = (note or "").strip()
    hold_ms = max(0, min(int(hold_ms or 0), 30_000))
    if not device_no:
        return {"ok": False, "error": "设备号不能为空", "code": "invalid"}
    t0 = time.monotonic()
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {SCHEMA}.inspection_log (device_no, note) VALUES (%s, %s)",
                (device_no, note),
            )
            if hold_ms:
                # 预演用：持锁停留，方便另一标签页发起换版以观察锁等待
                time.sleep(hold_ms / 1000.0)
            cur.execute(f"SELECT count(*) FROM {SCHEMA}.inspection_log")
            total = cur.fetchone()[0]
            cur.execute(f"SELECT id FROM {SCHEMA}.inspection_log ORDER BY id DESC LIMIT 1")
            row_id = cur.fetchone()[0]
        conn.commit()
        _logging("info", f"register device={device_no} id={row_id} total={total}")
        return {
            "ok": True,
            "code": "registered",
            "device_no": device_no,
            "inspection_id": row_id,
            "inspection_total": total,
            "elapsed_ms": _ms(t0),
        }
    except pg_errors.ForeignKeyViolation as exc:
        conn.rollback()
        _logging("info", f"register device={device_no} rejected by FK")
        return {
            "ok": False,
            "code": "fk_violation",
            "device_no": device_no,
            "error": f"设备 {device_no} 不在现行台账中，登记被外键拒绝",
            "detail": str(exc).strip().splitlines()[0],
            "elapsed_ms": _ms(t0),
        }
    except Exception as exc:
        conn.rollback()
        return {
            "ok": False,
            "code": "error",
            "device_no": device_no,
            "error": f"登记失败：{exc}",
            "elapsed_ms": _ms(t0),
        }
    finally:
        conn.close()


def _record(outcome: str, elapsed_ms: float, lock_wait_ms: float,
            missing: list[str], preserved: int, detail: str) -> None:
    _logging(
        "info",
        f"{outcome} elapsed={elapsed_ms:.1f}ms lock_wait={lock_wait_ms:.1f}ms "
        + f"missing={missing or '[]'} preserved={preserved} {detail}",
    )
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {SCHEMA}.switch_history "
                f"(outcome, elapsed_ms, lock_wait_ms, missing_devices, "
                f"preserved_inspections, detail) VALUES (%s, %s, %s, %s, %s, %s)",
                (outcome, elapsed_ms, lock_wait_ms, missing, preserved, detail),
            )
        conn.commit()
    except Exception as exc:  # 历史记录失败不影响换版结论
        conn.rollback()
        _logging("warn", f"写入换版历史失败: {exc}")
    finally:
        conn.close()


def switch(hold_ms: int = 0) -> dict:
    """启用候选台账。返回 success / conflict / error 三种结果。"""
    hold_ms = max(0, min(int(hold_ms or 0), 30_000))
    t0 = time.monotonic()
    conn = connect()
    lock_wait_ms = 0.0
    preserved = 0
    try:
        with conn.cursor() as cur:
            # psycopg2 非 autocommit 连接在首条语句时隐式开启事务，提交/回滚前一直持有锁。
            try:
                # 锁顺序与登记一致：先巡检表、后台账；登记拿巡检 ROW EXCLUSIVE 后再做外键检查，
                # 因此这里不会与登记形成环。等待已持锁的登记提交的时间计入 lock_wait。
                cur.execute(
                    f"LOCK TABLE {SCHEMA}.inspection_log IN SHARE ROW EXCLUSIVE MODE"
                )
                cur.execute(
                    f"LOCK TABLE {SCHEMA}.device_ledger_current IN ACCESS EXCLUSIVE MODE"
                )
                cur.execute(
                    f"LOCK TABLE {SCHEMA}.device_ledger_candidate IN ACCESS EXCLUSIVE MODE"
                )
            except pg_errors.UndefinedTable:
                conn.rollback()
                elapsed = _ms(t0)
                detail = "候选台账不存在（可能已启用过），请先重置演练样例"
                _record("conflict", elapsed, 0.0, [], 0, detail)
                raise SwitchConflict(detail, elapsed_ms=elapsed, lock_wait_ms=0.0)
            lock_wait_ms = _ms(t0)

            if hold_ms:
                # 预演用：换版持锁期间停留，便于另一标签页发起登记观察阻塞
                time.sleep(hold_ms / 1000.0)

            # 已提交巡检（含换版等待期间刚提交的）中，引用了候选台账没有的设备
            cur.execute(
                f"SELECT DISTINCT i.device_no FROM {SCHEMA}.inspection_log i "
                f"WHERE NOT EXISTS ("
                f"  SELECT 1 FROM {SCHEMA}.device_ledger_candidate c "
                f"  WHERE c.device_no = i.device_no"
                f") ORDER BY 1"
            )
            missing = [r[0] for r in cur.fetchall()]
            cur.execute(f"SELECT count(*) FROM {SCHEMA}.inspection_log")
            preserved = cur.fetchone()[0]

            if missing:
                conn.rollback()
                elapsed = _ms(t0)
                detail = "已提交巡检引用了新版缺失的设备：" + ", ".join(missing)
                _record("conflict", elapsed, lock_wait_ms, missing, preserved, detail)
                raise SwitchConflict(
                    f"换版被拒绝：{len(missing)} 台已巡检设备不在候选台账中",
                    missing,
                    elapsed_ms=elapsed,
                    lock_wait_ms=lock_wait_ms,
                )

            # 同一事务内：替换外键、替换视图、换名台账、丢弃旧台账。
            cur.execute(
                f"ALTER TABLE {SCHEMA}.inspection_log "
                f"DROP CONSTRAINT inspection_log_device_fk"
            )
            cur.execute(f"DROP VIEW {SCHEMA}.device_detail")
            cur.execute(
                f"ALTER TABLE {SCHEMA}.device_ledger_current "
                f"RENAME TO device_ledger_previous"
            )
            cur.execute(
                f"ALTER TABLE {SCHEMA}.device_ledger_candidate "
                f"RENAME TO device_ledger_current"
            )
            cur.execute(
                f"ALTER TABLE {SCHEMA}.inspection_log "
                f"ADD CONSTRAINT inspection_log_device_fk "
                f"FOREIGN KEY (device_no) "
                f"REFERENCES {SCHEMA}.device_ledger_current (device_no)"
            )
            cur.execute(f"DROP TABLE {SCHEMA}.device_ledger_previous")
            cur.execute(VIEW_SQL)
        conn.commit()
        elapsed = _ms(t0)
        detail = (
            f"换版成功，保留 {preserved} 条巡检；等待锁 {lock_wait_ms:.1f} ms"
        )
        _record("success", elapsed, lock_wait_ms, [], preserved, detail)
        return {
            "ok": True,
            "code": "switched",
            "elapsed_ms": elapsed,
            "lock_wait_ms": lock_wait_ms,
            "preserved_inspections": preserved,
            "detail": detail,
        }
    except SwitchConflict:
        raise
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        elapsed = _ms(t0)
        detail = f"换版失败：{exc}"
        _record("error", elapsed, lock_wait_ms, [], 0, detail)
        return {
            "ok": False,
            "code": "error",
            "error": detail,
            "elapsed_ms": elapsed,
            "lock_wait_ms": lock_wait_ms,
        }
    finally:
        conn.close()
