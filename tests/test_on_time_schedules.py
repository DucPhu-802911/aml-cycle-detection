"""Supabase pg_cron starts the scheduled workflows on time; GitHub's own schedules are only a backstop."""
from __future__ import annotations

from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parent.parent
SQL = (ROOT / "ops" / "aml_schedules.sql").read_text(encoding="utf-8")
JOBS = re.findall(r"cron\.schedule\('([^']+)', '([^']+)', \$\$SELECT ops\.dispatch_aml_workflow\('([^']+)'\)\$\$\)", SQL)


def test_every_job_has_a_timeout() -> None:
    for path in (ROOT / ".github" / "workflows").glob("*.yml"):
        for name, job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items():
            assert job.get("timeout-minutes"), (path.name, name)


def test_every_scheduled_workflow_starts_from_pg_cron_at_the_same_time() -> None:
    backstop = {}
    for path in (ROOT / ".github" / "workflows").glob("*.yml"):
        wf = yaml.safe_load(path.read_text(encoding="utf-8"))
        on = wf.get("on") or wf.get(True)  # YAML 1.1 reads the key `on` as True
        if isinstance(on, dict) and on.get("schedule"):
            backstop[path.name] = {e["cron"] for e in on["schedule"]}
            assert "workflow_dispatch" in on, path.name
            assert "cancel-in-progress" in wf["concurrency"], path.name  # an on-time and a late run never overlap
    assert {name: {cron} for _, cron, name in JOBS} == backstop
    assert re.search(r"cron\.schedule\('aml-dispatch-check', '[^']+', \$\$SELECT ops\.check_aml_dispatches\(\)\$\$\)", SQL)
    allowed = SQL.split("NOT IN (", 1)[1].split(")", 1)[0]
    assert all(f"'{name}'" in allowed for name in backstop)
