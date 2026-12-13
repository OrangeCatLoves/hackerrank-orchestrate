"""Read-only access to the supplied files, filtered to one request and its evidence cutoff.

Every record published after `as_of` is withheld here, before anything reaches the model, so a
leak from the future is impossible by construction. The number withheld is reported instead.
"""
from __future__ import annotations

import csv
import sqlite3
from functools import lru_cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DATASET = REPO / "dataset"


def set_dataset(path: str | Path) -> None:
    global DATASET
    DATASET = Path(path).resolve()
    requests.cache_clear()


def query(db: str, sql: str, *args) -> list[dict]:
    con = sqlite3.connect(f"file:{(DATASET / (db + '.sqlite')).as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args)]
    finally:
        con.close()


@lru_cache(maxsize=4)
def requests(filename: str) -> dict[str, dict]:
    with open(DATASET / filename, encoding="utf-8", newline="") as fh:
        return {row["case_id"]: row for row in csv.DictReader(fh)}


def get_request(case_id: str) -> dict:
    for name in ("marketing_requests.csv", "sample_marketing_requests.csv"):
        if case_id in requests(name):
            row = dict(requests(name)[case_id])
            row["budget_usd"] = float(row["budget_usd"])
            row["secondary_limit_pct"] = float(row["secondary_limit_pct"])
            for key in ("outcome_value_usd", "incentive_cost_usd"):
                row[key] = float(row[key]) if row[key] else None
            return row
    raise KeyError(f"unknown case_id {case_id}")


def brief(campaign_id: str) -> str:
    for path in sorted((DATASET / "campaign_briefs").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        if f"`{campaign_id}`" in text:
            return text
    raise KeyError(f"no brief for {campaign_id}")


class Case:
    """All evidence for one request that was visible at its cutoff."""

    def __init__(self, case_id: str):
        self.id = case_id
        self.request = get_request(case_id)
        self.as_of = self.request["as_of"]
        self.withheld = 0
        self.scopes = {s["scope_id"]: s for s in query(
            "case_scopes", "select * from case_scopes where case_id=? order by rowid", case_id)}
        self.ads = {a["ad_id"]: a for a in query(
            "ads", "select * from ads where campaign_id=?", self.request["campaign_id"])}
        self.deliveries: dict[str, dict] = {}
        self.limits: list[dict] = []
        for sid in self.scopes:
            for d in query("delivery_report", "select * from delivery_report where scope_id=? "
                           "and delivery_date<=? order by rowid", sid, self.as_of):
                self._attach(d)
            self.limits += self._visible(query(
                "ad_limits", "select * from ad_limits where scope_id=? order by effective_on", sid))

    def _visible(self, rows: list[dict]) -> list[dict]:
        keep = [r for r in rows if r["reported_on"] <= self.as_of]
        self.withheld += len(rows) - len(keep)
        return keep

    def _attach(self, d: dict) -> dict:
        did = d["delivery_id"]
        for key, db in (("outcomes", "outcome_reports"), ("secondary", "secondary_reports"),
                        ("segments", "video_segment_metrics"), ("ab", "ab_tests")):
            rows = query(db, f"select * from {db} where delivery_id=? order by reported_on", did)
            d[key] = self._visible(rows)
        d["segments"].sort(key=lambda s: s["segment_start_ms"])
        self.deliveries[did] = d
        return d

    def delivery(self, delivery_id: str) -> dict | None:
        """A case delivery, or a reference delivery (peer or archive) of the same campaign's catalog."""
        if delivery_id in self.deliveries:
            return self.deliveries[delivery_id]
        rows = query("delivery_report", "select * from delivery_report where delivery_id=? "
                     "and delivery_date<=?", delivery_id, self.as_of)
        if not rows or rows[0]["ad_id"] not in self.ads:
            return None
        scope = query("case_scopes", "select * from case_scopes where scope_id=?", rows[0]["scope_id"])[0]
        if scope["case_id"] not in (None, self.id):
            return None  # another client's decision is not evidence for this one
        d = self._attach(rows[0])
        d["reference_scope"] = scope
        return d

    def scope_of(self, d: dict) -> dict:
        return self.scopes.get(d["scope_id"]) or d["reference_scope"]

    def peers(self) -> list[dict]:
        """Peer deliveries in this campaign's catalog whose flight ended before the cutoff."""
        out = []
        for ad in self.ads.values():
            if ad["ad_source"] == "peer":
                out += [r["delivery_id"] for r in query(
                    "delivery_report", "select delivery_id from delivery_report where ad_id=? "
                    "and delivery_date<=? order by delivery_date desc limit 3", ad["ad_id"], self.as_of)]
        return out

    def in_force_limit(self, scope_id: str, ad_id: str) -> dict | None:
        rows = [l for l in self.limits if l["scope_id"] == scope_id and l["ad_id"] == ad_id
                and l["effective_on"] <= self.as_of]
        return max(rows, key=lambda l: (l["effective_on"], l["reported_on"])) if rows else None
