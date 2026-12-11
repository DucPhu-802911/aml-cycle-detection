"""Write static JSON snapshots of the most visited API responses into the frontend build.

    python -m api.export_snapshot            # -> web/public/snapshot/*.json

The free Render web service sleeps when idle. The static site serves these files instantly, so the
landing pages render while the live API wakes up. The names must match SNAPSHOTS in web/src/lib/api.ts.
"""
import json
import os

from fastapi.encoders import jsonable_encoder

from . import db, service
from . import main  # noqa: F401  (registers datetime encoders)

OUT = os.path.join(os.path.dirname(__file__), "..", "web", "public", "snapshot")


def main_():
    db.init()
    os.makedirs(OUT, exist_ok=True)
    default_filters = {"window": 24}
    overview_24 = service.overview(24)
    featured_id = overview_24.get("featured_cycle_id") or "C3-00289"
    snaps = {
        "overview_24.json": overview_24,
        "sensitivity.json": service.sensitivity(),
        "pipeline.json": service.pipeline_info(),
        "alerts_24.json": service.alert_queue(24, 300),
        "facets.json": service.cycle_facets(),
        "accounts_top.json": service.top_accounts(),
        "patterns_coverage.json": service.pattern_coverage(),
        "cycles_default.json": service.list_cycles(default_filters, 1, 20, "risk_score_pit", "desc"),
        "typologies.json": service.typologies(),
        f"cycle_{featured_id}.json": service.cycle_detail(featured_id),
    }
    if db.MODEL_EVAL:
        snaps["model_eval.json"] = db.MODEL_EVAL
    for name, data in snaps.items():
        path = os.path.join(OUT, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(jsonable_encoder(data), f, separators=(",", ":"))
        print(f"{name}: {os.path.getsize(path) / 1e3:.1f} KB")


if __name__ == "__main__":
    main_()
