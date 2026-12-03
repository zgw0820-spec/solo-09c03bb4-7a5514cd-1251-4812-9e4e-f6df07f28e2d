#!/usr/bin/env bash
# 冒烟测试：对运行中的服务依次跑三个内置样例并检查结论。
# 用法: scripts/smoke.sh [base_url]   默认 http://127.0.0.1:8000
set -euo pipefail

BASE="${1:-http://127.0.0.1:8000}"

echo "== GET / =="
curl -fsS "$BASE/" -o /dev/null && echo "ok"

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

echo "全部冒烟检查通过"
