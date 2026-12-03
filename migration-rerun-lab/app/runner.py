"""整轮实验编排：同一基线的对照运行 + 逐断点"提交-断开-新连接重跑"。

约束实现：
- 每个 SQL 步骤在独立事务中执行并单独提交；
- 每个断点使用独立的临时数据库，断点之间互不影响；
- 整轮任意时刻最多同时存在两个临时库（对照库 + 当前断点库）；
- 断点库用完立即回收，整轮结束回收对照库（finally 保证）。
"""
from __future__ import annotations

import os
import threading
import uuid

import psycopg2

import compare

PGHOST = os.environ.get("PGHOST", "localhost")
PGPORT = os.environ.get("PGPORT", "5432")
PGUSER = os.environ.get("PGUSER", "postgres")
PGPASSWORD = os.environ.get("PGPASSWORD") or None
PGADMIN_DB = os.environ.get("PGADMIN_DB", "postgres")
TEMP_PREFIX = "mrl_"

_round_lock = threading.Lock()


class RoundBusyError(RuntimeError):
    """已有整轮实验在运行（保证临时库数量上限）。"""


def _connect(dbname: str, autocommit: bool = False):
    conn = psycopg2.connect(
        host=PGHOST, port=PGPORT, user=PGUSER, password=PGPASSWORD, dbname=dbname
    )
    conn.autocommit = autocommit
    return conn


def create_db(name: str) -> None:
    conn = _connect(PGADMIN_DB, autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{name}"')
    finally:
        conn.close()


def drop_db(name: str) -> None:
    conn = _connect(PGADMIN_DB, autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        conn.close()


def cleanup_stale_temp_dbs() -> list[str]:
    """回收上一轮异常退出遗留的临时库，返回回收名单。"""
    conn = _connect(PGADMIN_DB, autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT datname FROM pg_database WHERE starts_with(datname, %s)",
                (TEMP_PREFIX,),
            )
            names = [row[0] for row in cur.fetchall()]
    finally:
        conn.close()
    for name in names:
        drop_db(name)
    return names


def run_steps(dbname: str, steps: list[dict]) -> list[dict]:
    """在一条新连接上逐步执行，每步独立提交；首个失败步骤后停止。"""
    results = []
    conn = _connect(dbname)
    try:
        for i, step in enumerate(steps, 1):
            try:
                with conn.cursor() as cur:
                    cur.execute(step["sql"])
                conn.commit()
                results.append({"step": i, "name": step["name"], "ok": True, "error": None})
            except Exception as exc:  # 报告任意 SQL 错误
                conn.rollback()
                results.append(
                    {"step": i, "name": step["name"], "ok": False, "error": str(exc).strip()}
                )
                break
    finally:
        conn.close()
    return results


def _first_error(results: list[dict]) -> dict | None:
    return next((r for r in results if not r["ok"]), None)


def _apply_baseline(dbname: str, baseline_sql: str) -> dict | None:
    if not baseline_sql or not baseline_sql.strip():
        return None
    res = run_steps(dbname, [{"name": "baseline", "sql": baseline_sql}])
    return {"ok": res[0]["ok"], "error": res[0]["error"]}


def run_round(steps: list[dict], breakpoints: list[int], baseline_sql: str = "") -> dict:
    """跑一整轮：对照运行一次，再逐个断点重跑并对比。"""
    if not _round_lock.acquire(blocking=False):
        raise RoundBusyError("已有整轮实验在运行，请稍后再试")
    control_db = None
    try:
        token = uuid.uuid4().hex[:8]
        control_db = f"{TEMP_PREFIX}{token}_control"
        create_db(control_db)
        result = {
            "token": token,
            "steps": [
                {"n": i, "name": s["name"], "sql": s["sql"]} for i, s in enumerate(steps, 1)
            ],
            "baseline_sql": baseline_sql or "",
            "control": None,
            "aborted": False,
            "breakpoints": [],
        }
        try:
            control_baseline = _apply_baseline(control_db, baseline_sql)
            control_steps = run_steps(control_db, steps)
            result["control"] = {"baseline": control_baseline, "steps": control_steps}
            baseline_failed = control_baseline is not None and not control_baseline["ok"]
            if baseline_failed or _first_error(control_steps):
                result["aborted"] = True
                return result

            for bp in breakpoints:
                bp_db = f"{TEMP_PREFIX}{token}_bp{bp}"
                create_db(bp_db)
                entry: dict = {"breakpoint": bp, "database": bp_db}
                try:
                    entry["baseline"] = _apply_baseline(bp_db, baseline_sql)
                    entry["phase1"] = run_steps(bp_db, steps[:bp])
                    p1_err = _first_error(entry["phase1"])
                    base_err = entry["baseline"] is not None and not entry["baseline"]["ok"]
                    if p1_err or base_err:
                        entry["verdict"] = "setup_failed"
                    else:
                        # 模拟断开：run_steps 每次调用都新建连接，这里即"另开连接从头执行"
                        entry["rerun"] = run_steps(bp_db, steps)
                        rerr = _first_error(entry["rerun"])
                        if rerr:
                            entry["verdict"] = "error"
                            entry["first_error"] = rerr
                        else:
                            cconn = _connect(control_db)
                            rconn = _connect(bp_db)
                            try:
                                diff = compare.diff(cconn, rconn)
                            finally:
                                cconn.close()
                                rconn.close()
                            entry["diff"] = diff
                            entry["verdict"] = "matches" if diff["empty"] else "differs"
                finally:
                    drop_db(bp_db)  # 断点库立即回收，全程最多两个临时库
                result["breakpoints"].append(entry)
        finally:
            if control_db:
                drop_db(control_db)
        return result
    finally:
        _round_lock.release()
