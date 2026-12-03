#!/usr/bin/env bash
# 冒烟测试：旧实验台接口 + 换版演练接口。
# 用法: scripts/smoke.sh [base_url]   默认 http://127.0.0.1:8000
set -euo pipefail

BASE="${1:-http://127.0.0.1:8000}"

echo "== GET / =="
curl -fsS "$BASE/" -o /dev/null && echo "ok"

echo "== GET /switch =="
curl -fsS "$BASE/switch" -o /dev/null && echo "ok"

echo "== GET /api/samples =="
curl -fsS "$BASE/api/samples" | grep -q '01_rerun_error' && echo "ok"

run() { # sample breakpoints
  curl -fsS -X POST "$BASE/api/run" \
    -H 'Content-Type: application/json' \
    -d "{\"sample\": \"$1\", \"breakpoints\": [$2]}"
}

check() { # name json expected-substring
  if grep -q "$3" <<<"$2"; then
    echo "PASS $1"
  else
    echo "FAIL $1"; echo "$2"; exit 1
  fi
}

j=$(run 01_rerun_error "1,2,3")
check "rerun_error 全部报错" "$j" '"verdict":"error"'
check "rerun_error 首个报错在第1步" "$j" '"first_error":{"step":1'

j=$(run 04_mixed "1,2,3")
check "mixed 断点1可重跑" "$j" '"breakpoint":1.*"verdict":"matches"'
check "mixed 断点2卡在第2步" "$j" '"first_error":{"step":2'

j=$(run 02_data_diff "1,3")
check "data_diff 成功但不一致" "$j" '"verdict":"differs"'
check "data_diff 有行值差异" "$j" '"value_diffs_total":[1-9]'

j=$(run 03_idempotent "1,2,3")
check "idempotent 完全一致" "$j" '"verdict":"matches"'
if grep -q '"verdict":"\(error\|differs\)"' <<<"$j"; then
  echo "FAIL idempotent 出现非 matches 结论"; echo "$j"; exit 1
fi

# ---- 换版演练 ----
switch_reset() { curl -fsS -X POST "$BASE/api/switch/reset" >/dev/null; }
switch_register() { # device_no [hold_ms]
  curl -fsS -X POST "$BASE/api/switch/register" \
    -H 'Content-Type: application/json' \
    -d "{\"device_no\": \"$1\", \"note\": \"smoke\", \"hold_ms\": ${2:-0}}"
}
switch_apply() { # [hold_ms]
  curl -sS -X POST "$BASE/api/switch/apply" \
    -H 'Content-Type: application/json' -d "{\"hold_ms\": ${1:-0}}"
}

switch_reset
check_api() { # name json expected-substring
  if grep -q "$3" <<<"$2"; then echo "PASS $1"; else echo "FAIL $1"; echo "$2"; exit 1; fi
}

j=$(switch_register A-1005)
check_api "换版前登记 A-1005" "$j" '"code":"registered"'
j=$(switch_apply)
check_api "换版因缺失设备被拒" "$j" '"code":"conflict"'
check_api "冲突列出 A-1005" "$j" '"missing_devices":\["A-1005"\]'

switch_reset
j=$(switch_register A-1001)
check_api "换版前登记 A-1001" "$j" '"code":"registered"'
j=$(switch_apply)
check_api "换版成功" "$j" '"code":"switched"'
j=$(curl -fsS "$BASE/api/switch/state")
check_api "换版后原视图只剩新台账设备" "$j" '"view_rows":\[{"device_no":"A-1001"'
if grep -q '"device_no": "A-1005"' <<<"$j"; then
  echo "FAIL 换版后状态里仍出现 A-1005 作为设备行"; echo "$j"; exit 1
fi
j=$(switch_register A-1005)
check_api "换版后登记被移除设备被外键拒绝" "$j" '"code":"fk_violation"'

switch_reset
echo "全部冒烟检查通过"
