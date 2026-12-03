"""对比两个数据库 public schema 的表结构与数据（对照库 vs 重跑库）。

- 结构：表清单、列名、列类型（format_type 输出，含长度/精度）；
- 数据：有主键的表按主键对齐后逐列比值；无主键的表退化为整行多重集对比；
- 每类差异最多保留 MAX_PER_CATEGORY 条，并给出总数。
"""
from __future__ import annotations

from collections import Counter

from psycopg2 import sql as pgsql

MAX_PER_CATEGORY = 20

_SCHEMA_SQL = """
SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod)
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid
WHERE c.relkind IN ('r', 'p')
  AND n.nspname = 'public'
  AND a.attnum > 0
  AND NOT a.attisdropped
ORDER BY c.relname, a.attnum
"""

_PK_SQL = """
SELECT c.relname, array_agg(a.attname ORDER BY k.ord)
FROM pg_constraint con
JOIN pg_class c ON c.oid = con.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord) ON TRUE
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
WHERE con.contype = 'p' AND n.nspname = 'public'
GROUP BY c.relname
"""


def _snapshot(conn):
    with conn.cursor() as cur:
        cur.execute(_SCHEMA_SQL)
        tables: dict[str, list[tuple[str, str]]] = {}
        for table, column, coltype in cur.fetchall():
            tables.setdefault(table, []).append((column, coltype))
        cur.execute(_PK_SQL)
        pks = {t: list(cols) for t, cols in cur.fetchall()}
    return tables, pks


def _rows(conn, table: str, columns: list[str]):
    query = pgsql.SQL("SELECT {cols} FROM {tbl}").format(
        cols=pgsql.SQL(", ").join(pgsql.Identifier(c) for c in columns),
        tbl=pgsql.Identifier(table),
    )
    with conn.cursor() as cur:
        cur.execute(query)
        return cur.fetchall()


def _fmt_row(columns: list[str], row) -> str:
    return ", ".join(f"{c}={v}" for c, v in zip(columns, row))


def _diff_data(cconn, rconn, table: str, common_cols: list[str], pk: list[str] | None):
    rows_c = _rows(cconn, table, common_cols)
    rows_r = _rows(rconn, table, common_cols)
    out = {
        "pk": pk,
        "control_rows": len(rows_c),
        "rerun_rows": len(rows_r),
        "value_diffs": [],
        "value_diffs_total": 0,
        "missing_in_rerun": [],
        "missing_in_rerun_total": 0,
        "extra_in_rerun": [],
        "extra_in_rerun_total": 0,
    }
    if pk:
        idx = {c: i for i, c in enumerate(common_cols)}
        pk_idx = [idx[c] for c in pk]

        def key(row):
            return tuple(repr(row[i]) for i in pk_idx)

        map_c = {key(r): r for r in rows_c}
        map_r = {key(r): r for r in rows_r}
        missing_keys = [k for k in map_c if k not in map_r]
        extra_keys = [k for k in map_r if k not in map_c]
        out["missing_in_rerun_total"] = len(missing_keys)
        out["extra_in_rerun_total"] = len(extra_keys)
        out["missing_in_rerun"] = [
            _fmt_row(common_cols, map_c[k]) for k in missing_keys[:MAX_PER_CATEGORY]
        ]
        out["extra_in_rerun"] = [
            _fmt_row(common_cols, map_r[k]) for k in extra_keys[:MAX_PER_CATEGORY]
        ]
        diffs = []
        non_pk = [c for c in common_cols if c not in pk]
        for k, rc in map_c.items():
            rr = map_r.get(k)
            if rr is None:
                continue
            pk_str = ", ".join(f"{c}={rc[idx[c]]}" for c in pk)
            for c in non_pk:
                i = idx[c]
                if repr(rc[i]) != repr(rr[i]):
                    diffs.append(
                        {
                            "pk": pk_str,
                            "column": c,
                            "control": str(rc[i]),
                            "rerun": str(rr[i]),
                        }
                    )
        out["value_diffs_total"] = len(diffs)
        out["value_diffs"] = diffs[:MAX_PER_CATEGORY]
    else:
        # 无主键：整行多重集对比
        cnt_c = Counter(tuple(repr(v) for v in r) for r in rows_c)
        cnt_r = Counter(tuple(repr(v) for v in r) for r in rows_r)
        disp = {}
        for r in rows_c + rows_r:
            disp.setdefault(tuple(repr(v) for v in r), _fmt_row(common_cols, r))
        missing = list((cnt_c - cnt_r).elements())
        extra = list((cnt_r - cnt_c).elements())
        out["missing_in_rerun_total"] = len(missing)
        out["extra_in_rerun_total"] = len(extra)
        out["missing_in_rerun"] = [disp[k] for k in missing[:MAX_PER_CATEGORY]]
        out["extra_in_rerun"] = [disp[k] for k in extra[:MAX_PER_CATEGORY]]

    if (
        out["control_rows"] == out["rerun_rows"]
        and not out["value_diffs_total"]
        and not out["missing_in_rerun_total"]
        and not out["extra_in_rerun_total"]
    ):
        return None
    return out


def diff(control_conn, rerun_conn) -> dict:
    """返回结构/数据差异；empty=True 表示完全一致。"""
    schema_c, pks_c = _snapshot(control_conn)
    schema_r, _pks_r = _snapshot(rerun_conn)
    result = {
        "tables_only_in_control": sorted(set(schema_c) - set(schema_r)),
        "tables_only_in_rerun": sorted(set(schema_r) - set(schema_c)),
        "column_diffs": {},
        "data_diffs": {},
    }
    for table in sorted(set(schema_c) & set(schema_r)):
        cols_c = schema_c[table]
        cols_r = schema_r[table]
        names_c = [c for c, _ in cols_c]
        names_r = [c for c, _ in cols_r]
        types_c = dict(cols_c)
        types_r = dict(cols_r)
        cd = {
            "only_in_control": [
                {"column": c, "type": types_c[c]} for c in names_c if c not in types_r
            ],
            "only_in_rerun": [
                {"column": c, "type": types_r[c]} for c in names_r if c not in types_c
            ],
            "type_mismatch": [
                {"column": c, "control_type": types_c[c], "rerun_type": types_r[c]}
                for c in names_c
                if c in types_r and types_c[c] != types_r[c]
            ],
        }
        if any(cd.values()):
            result["column_diffs"][table] = cd
        common = [c for c in names_c if c in types_r]
        pk = pks_c.get(table)
        usable_pk = pk if pk and all(p in common for p in pk) else None
        dd = _diff_data(control_conn, rerun_conn, table, common, usable_pk)
        if dd:
            result["data_diffs"][table] = dd
    result["empty"] = not (
        result["tables_only_in_control"]
        or result["tables_only_in_rerun"]
        or result["column_diffs"]
        or result["data_diffs"]
    )
    return result
