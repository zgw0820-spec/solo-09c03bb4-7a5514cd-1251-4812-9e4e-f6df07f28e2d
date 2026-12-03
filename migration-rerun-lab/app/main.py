"""FastAPI 入口：网页表单 + JSON API。"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

import runner
from samples_loader import get_sample, load_samples, parse_steps_text

MAX_STEPS = 50
MAX_BREAKPOINTS = 20


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        dropped = runner.cleanup_stale_temp_dbs()
        if dropped:
            print(f"[startup] 回收遗留临时库: {dropped}")
    except Exception as exc:  # 数据库未就绪不阻断启动
        print(f"[startup][warn] 无法清理遗留临时库: {exc}")
    yield


app = FastAPI(title="迁移断点重跑实验台", lifespan=lifespan)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _resolve_steps(sample_id: str, custom_text: str, steps_list=None) -> list[dict]:
    if steps_list:
        steps = [
            {"name": str(s.get("name") or f"step_{i + 1}"), "sql": str(s.get("sql") or "")}
            for i, s in enumerate(steps_list)
        ]
    elif sample_id and sample_id != "__custom__":
        sample = get_sample(sample_id)
        if not sample:
            raise ValueError(f"未知样例: {sample_id}")
        steps = sample["steps"]
    else:
        steps = parse_steps_text(custom_text or "")
    steps = [st for st in steps if st["sql"].strip()]
    if not steps:
        raise ValueError("至少需要一个非空 SQL 步骤")
    if len(steps) > MAX_STEPS:
        raise ValueError(f"步骤过多（上限 {MAX_STEPS}）")
    return steps


def _parse_breakpoints(raw, n_steps: int) -> list[int]:
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        try:
            bps = [int(p) for p in parts]
        except ValueError:
            raise ValueError("断点格式应为逗号分隔的整数，如 1,2,3") from None
    else:
        bps = [int(x) for x in raw]
    bps = sorted(set(bps))
    if not bps:
        raise ValueError("至少选择一个断点")
    bad = [b for b in bps if b < 1 or b > n_steps]
    if bad:
        raise ValueError(f"断点超出范围（共 {n_steps} 步）: {bad}")
    if len(bps) > MAX_BREAKPOINTS:
        raise ValueError(f"断点过多（上限 {MAX_BREAKPOINTS}）")
    return bps


def _error_page(status: int, message: str) -> HTMLResponse:
    return HTMLResponse(
        f"<h1>{status}</h1><p>{message}</p><p><a href='/'>返回首页</a></p>",
        status_code=status,
    )


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(
        "index.html", {"request": request, "samples": load_samples()}
    )


@app.post("/run", response_class=HTMLResponse)
def run_form(
    request: Request,
    sample: str = Form(""),
    custom_steps: str = Form(""),
    baseline_sql: str = Form(""),
    breakpoints: str = Form(""),
):
    try:
        steps = _resolve_steps(sample, custom_steps)
        bps = _parse_breakpoints(breakpoints, len(steps))
    except ValueError as exc:
        return _error_page(400, str(exc))
    try:
        result = runner.run_round(steps, bps, baseline_sql=baseline_sql)
    except runner.RoundBusyError as exc:
        return _error_page(409, str(exc))
    return templates.TemplateResponse("result.html", {"request": request, "r": result})


@app.get("/api/samples")
def api_samples():
    return [
        {
            "id": s["id"],
            "description": s["description"],
            "steps": [st["name"] for st in s["steps"]],
        }
        for s in load_samples()
    ]


@app.post("/api/run")
def api_run(payload: dict = Body(...)):
    try:
        steps = _resolve_steps(
            payload.get("sample") or "",
            payload.get("steps_text") or "",
            steps_list=payload.get("steps"),
        )
        bps = _parse_breakpoints(payload.get("breakpoints") or [], len(steps))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    try:
        return runner.run_round(steps, bps, baseline_sql=payload.get("baseline_sql") or "")
    except runner.RoundBusyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
