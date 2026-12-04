"""semrush — daily Semrush snapshot: rankings, competitors, backlinks, Site Audit.

Sources (all official Semrush APIs, one key: ``SEMRUSH_API_KEY``)
  * Analytics API  ``domain_ranks``           organic keywords, traffic, Semrush rank per database
  * Analytics API  ``domain_organic``         top ranking keywords with position, volume, URL
  * Analytics API  ``domain_organic_organic`` organic competitors (shared keywords)
  * Analytics API  ``phrase_this``            volume / CPC / competition for the brand's seed keywords
  * Backlinks API  ``backlinks_overview``     Authority Score, backlinks, referring domains
  * Projects API   ``siteaudit/info``         Site Health, errors / warnings of an existing Site Audit project

Every call costs Semrush API units. Line limits live in ``brand.yaml`` and the
output reports an estimate of the units each run used, so the monthly budget
stays visible in the briefing.

Outputs ``data/<brand>/<date>/semrush.json`` with:
  overview          per database: organic keywords, traffic, rank (+ change vs last run)
  keywords          ranking keywords per database with day-over-day position change
  striking_distance positions 4–20 with real search volume (cheapest gains)
  movers            biggest position gains and drops since the last run
  new / lost        keywords that entered or left the top list since the last run
  competitors       organic competitors per database
  seed_volumes      demand for the brand's seed keywords
  backlinks         Authority Score, backlinks, referring domains (+ change)
  site_audit        Site Health and issue counts from the Site Audit project
  units_estimate    API units this run is expected to have used
"""
from __future__ import annotations

import csv
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hub.cli import fixture, run_module  # noqa: E402
from hub.config import Brand, env  # noqa: E402
from hub.http import session  # noqa: E402
from hub.storage import previous_output  # noqa: E402

MODULE = "semrush"
ANALYTICS = "https://api.semrush.com/"
BACKLINKS = "https://api.semrush.com/analytics/v1/"
PROJECTS = "https://api.semrush.com/reports/v1/projects"

# Approximate unit prices per returned line (Semrush API docs); used for the estimate only.
UNIT_COST = {"domain_ranks": 10, "domain_organic": 10, "domain_organic_organic": 40,
             "phrase_this": 10, "backlinks_overview": 40}

COLUMNS = {
    "domain_ranks": "Db,Dn,Rk,Or,Ot,Oc",
    "domain_organic": "Ph,Po,Pp,Nq,Cp,Ur,Tr,Kd",
    "domain_organic_organic": "Dn,Cr,Np,Or,Ot",
    "phrase_this": "Ph,Nq,Cp,Co,Nr",
}
# Semrush CSV header -> our field name
FIELDS = {
    "Database": "database", "Domain": "domain", "Rank": "rank", "Organic Keywords": "organic_keywords",
    "Organic Traffic": "organic_traffic", "Organic Cost": "organic_cost", "Keyword": "keyword",
    "Position": "position", "Previous Position": "previous_position", "Search Volume": "volume",
    "CPC": "cpc", "Url": "url", "Traffic (%)": "traffic_pct", "Keyword Difficulty": "difficulty",
    "Competitor Relevance": "relevance", "Common Keywords": "common_keywords",
    "Competition": "competition", "Number of Results": "results",
}


class SemrushError(RuntimeError):
    pass


# --------------------------------------------------------------------------- API
def parse_csv(text: str) -> list[dict]:
    """Semrush analytics answers are ``;``-separated CSV, or ``ERROR <n> :: <message>``."""
    text = (text or "").strip()
    if not text:
        return []
    if text.startswith("ERROR"):
        if text.startswith("ERROR 50 "):  # NOTHING FOUND: a valid, empty answer
            return []
        raise SemrushError(text[:200])
    rows = list(csv.DictReader(io.StringIO(text), delimiter=";"))
    return [{FIELDS.get(k.strip(), k.strip()): _num(v) for k, v in r.items() if k} for r in rows]


def _num(v):
    if v is None:
        return None
    v = v.strip()
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v


class Client:
    """Thin wrapper that reads recorded answers in fixture mode and counts units."""

    def __init__(self, key: str | None, fx: Path | None):
        self.key, self.fx, self.units = key, fx, 0
        self.recorded = fixture(fx, "semrush") if fx else None

    def analytics(self, kind: str, limit: int, **params) -> list[dict]:
        tag = params.get("domain") or params.get("phrase")
        if self.recorded is not None:
            rows = (self.recorded.get(kind, {}) or {}).get(f"{params.get('database')}:{tag}", [])
        else:
            r = session().get(ANALYTICS, timeout=60, params={
                "type": kind, "key": self.key, "export_columns": COLUMNS[kind], "display_limit": limit, **params})
            r.raise_for_status()
            rows = parse_csv(r.text)
        self.units += UNIT_COST[kind] * max(len(rows), 1)
        return rows

    def backlinks(self, domain: str) -> dict | None:
        if self.recorded is not None:
            rows = (self.recorded.get("backlinks_overview") or {}).get(domain)
        else:
            r = session().get(BACKLINKS, timeout=60, params={
                "type": "backlinks_overview", "key": self.key, "target": domain, "target_type": "root_domain",
                "export_columns": "ascore,total,domains_num,ips_num,follows_num,nofollows_num"})
            r.raise_for_status()
            rows = parse_csv(r.text)
            rows = rows[0] if rows else None
        self.units += UNIT_COST["backlinks_overview"]
        return rows

    def site_audit(self, project_id: str) -> dict | None:
        if self.recorded is not None:
            return self.recorded.get("siteaudit_info")
        r = session().get(f"{PROJECTS}/{project_id}/siteaudit/info", params={"key": self.key}, timeout=60)
        if r.status_code >= 400:
            raise SemrushError(f"Site Audit API {r.status_code}: {r.text[:200]}")
        return r.json()


# --------------------------------------------------------------------------- analysis
def keyword_deltas(today: list[dict], before: list[dict]) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Annotate today's keywords with the change since the last run.

    Returns (keywords, movers, new, lost). A positive ``change`` means the keyword moved up.
    Without an earlier run, Semrush's own ``previous_position`` (its last database
    update) is used, so the very first briefing already shows movement.
    """
    prev = {(k["database"], k["keyword"]): k for k in before}
    out = []
    for k in today:
        p = prev.get((k["database"], k["keyword"]))
        if p and isinstance(p.get("position"), int):
            change = p["position"] - k["position"]
        elif not before and isinstance(k.get("previous_position"), int) and k["previous_position"] > 0:
            change = k["previous_position"] - k["position"]
        else:
            change = None
        out.append({**k, "change": change})
    movers = sorted([k for k in out if k["change"]], key=lambda k: -abs(k["change"]))[:10]
    new = [k for k in out if (k["database"], k["keyword"]) not in prev] if before else []
    now = {(k["database"], k["keyword"]) for k in today}
    lost = [k for k in before if (k["database"], k["keyword"]) not in now]
    return out, movers, new[:15], lost[:15]


def striking_distance(keywords: list[dict], cfg: dict) -> list[dict]:
    lo, hi = cfg.get("striking_positions", [4, 20])
    min_vol = cfg.get("striking_min_volume", 10)
    hits = [k for k in keywords if isinstance(k.get("position"), int) and lo <= k["position"] <= hi
            and (k.get("volume") or 0) >= min_vol]
    return sorted(hits, key=lambda k: (-(k.get("volume") or 0), k["position"]))[:20]


def delta(now, before, key):
    if not now or not before or not isinstance(now.get(key), (int, float)) or not isinstance(before.get(key), (int, float)):
        return None
    return now[key] - before[key]


def audit_summary(info: dict | None) -> dict | None:
    """Reduce the Site Audit ``info`` answer to what the briefing needs."""
    if not info:
        return None
    snap = info.get("current_snapshot") or {}
    quality = snap.get("quality") or info.get("quality") or {}
    return {
        "site_health": quality.get("value"),
        "site_health_change": quality.get("delta"),
        "pages_crawled": info.get("pages_crawled") or snap.get("pages_crawled"),
        "errors": info.get("errors"), "warnings": info.get("warnings"), "notices": info.get("notices"),
        "top_errors": sorted(snap.get("errors") or [], key=lambda e: -(e.get("count") or 0))[:5],
        "top_warnings": sorted(snap.get("warnings") or [], key=lambda e: -(e.get("count") or 0))[:5],
        "last_audit": info.get("last_audit"),
    }


# --------------------------------------------------------------------------- entry
def collect(brand: Brand, day: str, fx):
    cfg = brand.module(MODULE)
    warnings: list[str] = []
    key_env = cfg.get("api_key_env", "SEMRUSH_API_KEY")
    key = env(key_env)
    if not key and not fx:
        return {"configured": False}, [f"Semrush not configured ({key_env} missing)"]
    domain = cfg.get("domain") or brand.domain
    if not domain:
        return {"configured": False}, ["Semrush: no domain in brand.yaml"]
    api = Client(key, fx)
    if fx and api.recorded is None:
        return {"configured": False}, ["Semrush: no recorded semrush.json in fixtures"]
    dbs = cfg.get("databases", ["us"])
    prev = previous_output(brand.slug, day, MODULE) or {}

    overview, keywords, competitors, seeds = {}, [], {}, []
    for db in dbs:
        try:
            rows = api.analytics("domain_ranks", 1, domain=domain, database=db)
            overview[db] = rows[0] if rows else {"organic_keywords": 0, "organic_traffic": 0}
            if p := (prev.get("overview") or {}).get(db):
                overview[db]["keywords_change"] = delta(overview[db], p, "organic_keywords")
                overview[db]["traffic_change"] = delta(overview[db], p, "organic_traffic")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"domain_ranks {db}: {exc}")
        try:
            keywords += [{**k, "database": db} for k in
                         api.analytics("domain_organic", int(cfg.get("keyword_limit", 30)), domain=domain,
                                       database=db, display_sort="tr_desc")]
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"domain_organic {db}: {exc}")
        if cfg.get("competitor_limit", 5):
            try:
                competitors[db] = api.analytics("domain_organic_organic", int(cfg.get("competitor_limit", 5)),
                                                domain=domain, database=db)
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"competitors {db}: {exc}")
        for phrase in brand.ready(cfg.get("seed_keywords", []))[: int(cfg.get("seed_limit", 10))]:
            try:
                seeds += [{**r, "database": db} for r in api.analytics("phrase_this", 1, phrase=phrase, database=db)]
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"phrase_this '{phrase}' {db}: {exc}")
                break  # same error for the rest; save units

    keywords, movers, new, lost = keyword_deltas(keywords, prev.get("keywords") or [])

    backlinks = None
    try:
        backlinks = api.backlinks(domain)
        if backlinks and (p := prev.get("backlinks")):
            backlinks["ascore_change"] = delta(backlinks, p, "ascore")
            backlinks["domains_change"] = delta(backlinks, p, "domains_num")
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"backlinks: {exc}")

    audit = None
    if project := str(cfg.get("site_audit_project_id") or "").strip():
        try:
            audit = audit_summary(api.site_audit(project))
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"site audit: {exc}")

    return {
        "configured": True,
        "domain": domain,
        "databases": dbs,
        "overview": overview,
        "keywords": keywords,
        "striking_distance": striking_distance(keywords, cfg),
        "movers": movers,
        "new_keywords": new,
        "lost_keywords": lost,
        "competitors": competitors,
        "seed_volumes": sorted(seeds, key=lambda r: -(r.get("volume") or 0)),
        "backlinks": backlinks,
        "site_audit": audit,
        "units_estimate": api.units,
    }, warnings


if __name__ == "__main__":
    raise SystemExit(run_module(MODULE, __doc__.splitlines()[0], collect))
