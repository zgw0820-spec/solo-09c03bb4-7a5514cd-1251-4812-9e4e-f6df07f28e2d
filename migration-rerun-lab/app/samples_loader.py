"""迁移步骤来源：内置样例目录 + 自定义文本（-- @step 分隔）。"""
from __future__ import annotations

import os
import re
from pathlib import Path

SAMPLES_DIR = Path(os.environ.get("SAMPLES_DIR", "samples"))

STEP_MARKER = re.compile(r"^\s*--\s*@step\s+(.+?)\s*$")


def parse_steps_text(text: str) -> list[dict]:
    """把一段 SQL 文本按 '-- @step 名称' 标记行拆成有序步骤。"""
    steps: list[dict] = []
    name: str | None = None
    buf: list[str] = []

    def flush():
        nonlocal name, buf
        sql = "\n".join(buf).strip()
        if sql:
            steps.append({"name": name or f"step_{len(steps) + 1}", "sql": sql})
        name, buf = None, []

    for line in text.splitlines():
        m = STEP_MARKER.match(line)
        if m:
            flush()
            name = m.group(1)
        else:
            buf.append(line)
    flush()
    return steps


def load_samples() -> list[dict]:
    samples = []
    if not SAMPLES_DIR.is_dir():
        return samples
    for d in sorted(SAMPLES_DIR.iterdir()):
        if not d.is_dir():
            continue
        files = sorted(d.glob("*.sql"))
        if not files:
            continue
        steps = [
            {"name": f.stem, "sql": f.read_text(encoding="utf-8")} for f in files
        ]
        desc = ""
        readme = d / "README.md"
        if readme.exists():
            first = readme.read_text(encoding="utf-8").strip().splitlines()
            desc = first[0].strip("# ").strip() if first else ""
        samples.append({"id": d.name, "description": desc, "steps": steps})
    return samples


def get_sample(sample_id: str) -> dict | None:
    for s in load_samples():
        if s["id"] == sample_id:
            return s
    return None
