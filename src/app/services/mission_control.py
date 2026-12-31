"""n82 mission control: one read-only dashboard over the local QA telemetry.

Zero-LLM, zero network. It reads five local sources and nothing else:

1. the newest n69 quality scorecard, .json or .md (date in the name, else mtime),
2. the morning integ canary state,
3. the newest n75 seeded-fixture board (`qa-fixtures-check` output),
4. the n81 Swarm PR radar: the newest org-wide run while fresh, else the newest scoped one,
5. the Director registry, the next-cycle plan, and two allow-listed fields
   of the personal Slack bot config.

Fail closed: a missing, unparsable or stale source shows as UNKNOWN or
STALE with the reason. It never shows as green, and its numbers never show
as zeros. Every panel names its source file and timestamp.

Secrets: any path whose name (or resolved name) contains "secret" is never
opened, and the Slack config is read through an allow-list of two fields,
each validated before it is shown.
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from glob import glob
from pathlib import Path
from typing import Any

from .swarm_radar import _e, _incidental

# Panel states, worst first for the overall roll-up.
OK, ATTENTION, ALERT, PARTIAL, UNKNOWN, STALE = "ok", "attention", "alert", "partial", "unknown", "stale"
_SEVERITY = {ALERT: 5, UNKNOWN: 4, STALE: 3, PARTIAL: 2, ATTENTION: 1, OK: 0}
PILL = {OK: "OK", ATTENTION: "ATTENTION", ALERT: "ALERT", PARTIAL: "PARTIAL", UNKNOWN: "UNKNOWN", STALE: "STALE"}

# How old each source may be before it is stale.
STALE_HOURS = {
    "scorecard": 8 * 24,   # regenerated weekly-ish; a month bucket moves slowly
    "canary": 26,          # morning routine, weekdays
    "fixtures": 72,        # run by hand around fixture work
    "radar": 7 * 24,
    "registry": 24,        # Director rewrites it every sweep
    "plan": 7 * 24,
}

MAX_BYTES = 25 * 1024 * 1024


class SecretPathRefused(RuntimeError):
    """A path that looks like a secrets file. Never opened."""


@dataclass
class Paths:
    scorecard_glob: str
    canary_state: str
    fixtures_glob: str
    radar_glob: str
    registry: str
    plan: str
    slack_config: str

    @classmethod
    def from_settings(cls, s: Any) -> "Paths":
        return cls(scorecard_glob=s.mission_control_scorecard_glob, canary_state=s.mission_control_canary_state,
                   fixtures_glob=s.mission_control_fixtures_glob, radar_glob=s.mission_control_radar_glob,
                   registry=s.mission_control_registry, plan=s.mission_control_plan,
                   slack_config=s.mission_control_slack_config)


# ---------------------------------------------------------------------------
# Safe reads
# ---------------------------------------------------------------------------


def is_secret_path(path: str | os.PathLike) -> bool:
    p = Path(os.path.expanduser(str(path)))
    names = {p.name.lower()}
    try:
        names.add(p.resolve().name.lower())
    except OSError:
        pass
    return any("secret" in n for n in names)


def read_text(path: str | os.PathLike) -> str:
    """The only way this module opens a file."""
    if is_secret_path(path):
        raise SecretPathRefused(f"refused to open {Path(path).name}: looks like a secrets file")
    p = Path(os.path.expanduser(str(path)))
    size = p.stat().st_size
    if size > MAX_BYTES:
        raise ValueError(f"file is {size} bytes, over the {MAX_BYTES} byte cap")
    return p.read_text(encoding="utf-8")


def newest(pattern: str, *, suffix: str | None = None) -> Path | None:
    hits = [Path(x) for x in glob(os.path.expanduser(pattern))
            if not is_secret_path(x) and Path(x).is_file() and (suffix is None or x.endswith(suffix))]
    return max(hits, key=lambda x: (x.stat().st_mtime, x.name)) if hits else None


def _mtime(p: Path) -> datetime:
    return datetime.fromtimestamp(p.stat().st_mtime, timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds") if dt else None


def parse_time(value: Any) -> datetime | None:
    """ISO 8601 (Z or offset), or the scorecard's "2026-12-28 09:16 PST"."""
    if not isinstance(value, str) or not value.strip():
        return None
    v = value.strip()
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?::\d{2})?\s*(PST|PDT|UTC)", v)
    if m:
        off = {"PST": -8, "PDT": -7, "UTC": 0}[m.group(3)]
        return datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}:00").replace(
            tzinfo=timezone(timedelta(hours=off)))
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def age_text(hours: float | None) -> str:
    if hours is None:
        return "age unknown"
    if hours < 0:
        return "in the future"
    if hours < 1:
        return f"{int(hours * 60)}m"
    if hours < 48:
        return f"{hours:.0f}h"
    d = int(hours // 24)
    return f"{d}d {int(hours - d * 24)}h"


def _short(path: str | os.PathLike | None) -> str | None:
    if path is None:
        return None
    s = str(path)
    home = os.path.expanduser("~")
    return "~" + s[len(home):] if s.startswith(home + os.sep) else s


# ---------------------------------------------------------------------------
# Panel scaffolding
# ---------------------------------------------------------------------------


@dataclass
class Panel:
    key: str
    title: str
    status: str = UNKNOWN
    reason: str | None = None
    source: dict = field(default_factory=dict)
    data: dict | None = None
    notes: list[str] = field(default_factory=list)
    parts: dict | None = None

    def as_dict(self) -> dict:
        d = {"key": self.key, "title": self.title, "status": self.status, "pill": PILL[self.status],
             "reason": self.reason, "source": self.source, "data": self.data, "notes": self.notes}
        if self.parts is not None:
            d["parts"] = self.parts
        return d


def _source(path: Path | str | None, *, kind: str, ts: datetime | None, ts_field: str, now: datetime,
            stale_key: str | None) -> dict:
    age = (now - ts).total_seconds() / 3600 if ts else None
    return {"path": _short(path), "kind": kind, "timestamp": _iso(ts), "timestamp_from": ts_field,
            "age_hours": round(age, 2) if age is not None else None, "age": age_text(age),
            "stale_after_hours": STALE_HOURS.get(stale_key) if stale_key else None}


def _unknown(panel: Panel, reason: str, *, path: Path | str | None = None) -> Panel:
    panel.status, panel.reason, panel.data = UNKNOWN, f"not checked ({reason})", None
    if not panel.source:
        panel.source = {"path": _short(path), "kind": None, "timestamp": None, "timestamp_from": None,
                        "age_hours": None, "age": "age unknown", "stale_after_hours": None}
    return panel


def _stale_check(panel: Panel, key: str) -> bool:
    age = panel.source.get("age_hours")
    limit = STALE_HOURS[key]
    if age is None:
        _unknown(panel, "no usable timestamp")
        return True
    if age > limit:
        panel.status = STALE
        panel.reason = f"stale ({age_text(age)}; older than {age_text(limit)})"
        return True
    return False


def _load_json_file(path: Path) -> Any:
    return json.loads(read_text(path))


# ---------------------------------------------------------------------------
# 1. Quality scorecard
# ---------------------------------------------------------------------------

# key -> (metric label prefix, short label, unit)
SCORECARD_METRICS = {
    "pass_rate": ("Case pass %", "Case pass rate", "pct"),
    "not_run": ("Case Not Run %", "Case Not Run", "pct"),
    "shared_env_not_run": ("Shared-env share of Not Run", "Shared-env share of Not Run", "pct"),
    "hands_off": ("Hands-off runs", "Hands-off runs", "pct"),
    "escape_rate": ("Escape rate", "Escape rate", "pct"),
    "bounce_rate": ("Bounce rate", "Bounce rate", "pct"),
    "cycle_to_review_min": ("Median run queued → awaiting review", "Queued → awaiting review", "minutes"),
    "cycle_to_signoff_h": ("Median run queued → reviewed / signed off", "Queued → signed off", "hours"),
}


def _fmt(value: Any, unit: str) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "n/a"
    if unit == "pct":
        return f"{value:.1f}%"
    if unit == "minutes":
        return f"{value:g} min"
    if unit == "hours":
        return f"{value:g} h"
    return f"{value:g}"


def _num(x: Any) -> float | None:
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _scorecard_from_json(card: dict) -> tuple[dict, datetime | None]:
    meta = card["meta"]
    months = meta["months"]
    if not isinstance(months, list) or not months:
        raise ValueError("meta.months is empty")
    cur, prev = months[-1], (months[-2] if len(months) > 1 else None)
    rows = []
    for sec in (card.get("sections") or {}).values():
        if isinstance(sec, dict):
            rows.extend(r for r in sec.get("rows") or [] if isinstance(r, dict))
    metrics = {}
    for key, (prefix, label, unit) in SCORECARD_METRICS.items():
        row = next((r for r in rows if str(r.get("metric", "")).lower().startswith(prefix.lower())), None)
        if not row:
            continue
        cells = row.get("months") or {}
        c = cells.get(cur["key"]) or {}
        p = cells.get(prev["key"]) or {} if prev else {}
        val, pv = _num(c.get("value")), _num(p.get("value"))
        metrics[key] = {"label": label, "metric": str(row.get("metric")), "unit": unit, "value": val,
                        "display": _fmt(val, unit), "prev": pv, "prev_display": _fmt(pv, unit),
                        "num": _num(c.get("num")), "den": _num(c.get("den")), "n": _num(c.get("n"))}
    window = meta.get("window") or {}
    data = {"format": "json", "project": meta.get("project"),
            "window": {"first_day": window.get("first_day"), "last_day": window.get("last_day")},
            "month": {"key": cur.get("key"), "label": cur.get("label"), "partial": bool(cur.get("partial"))},
            "prev_month": prev.get("label") if prev else None, "metrics": metrics}
    return data, parse_time(meta.get("generated_at"))


_MD_NUM = re.compile(r"^\s*(-?\d+(?:\.\d+)?)")


def _scorecard_from_md(text: str) -> tuple[dict, datetime | None]:
    gen = re.search(r"Generated (\d{4}-\d{2}-\d{2} \d{2}:\d{2} (?:PST|PDT|UTC))", text)
    window = re.search(r"(\d{4}-\d{2}-\d{2}) to (\d{4}-\d{2}-\d{2})", text)
    labels: list[str] = []
    found: dict[str, list[str]] = {}
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells and cells[0] == "Metric":
            labels = cells[1:]
            continue
        if not labels or set("".join(cells)) <= set("-: "):
            continue
        name = cells[0]
        for key, (prefix, _label, _unit) in SCORECARD_METRICS.items():
            if key not in found and name.lower().startswith(prefix.lower()):
                found[key] = cells[1:]
                found.setdefault("_labels_" + key, labels)  # type: ignore[arg-type]
    metrics = {}
    month_label = prev_label = None
    partial = False
    for key, (prefix, label, unit) in SCORECARD_METRICS.items():
        vals = found.get(key)
        if not vals:
            continue
        hdr = found["_labels_" + key]
        cur_raw, prev_raw = vals[-1], (vals[-2] if len(vals) > 1 else "")
        month_label = month_label or re.sub(r"\s*\(partial\)", "", hdr[-1])
        partial = partial or "(partial)" in hdr[-1]
        prev_label = prev_label or (re.sub(r"\s*\(partial\)", "", hdr[-2]) if len(hdr) > 1 else None)
        m, pm = _MD_NUM.match(cur_raw), _MD_NUM.match(prev_raw)
        val = float(m.group(1)) if m else None
        pv = float(pm.group(1)) if pm else None
        frac = re.search(r"\((\d+)/(\d+)\)", cur_raw)
        metrics[key] = {"label": label, "metric": prefix, "unit": unit, "value": val, "display": _fmt(val, unit),
                        "prev": pv, "prev_display": _fmt(pv, unit),
                        "num": int(frac.group(1)) if frac else None, "den": int(frac.group(2)) if frac else None,
                        "n": None}
    data = {"format": "markdown", "project": None,
            "window": {"first_day": window.group(1) if window else None,
                       "last_day": window.group(2) if window else None},
            "month": {"key": None, "label": month_label, "partial": partial},
            "prev_month": prev_label, "metrics": metrics}
    return data, parse_time(gen.group(1)) if gen else None


_NAME_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def _name_date(p: Path) -> datetime | None:
    m = _NAME_DATE.search(p.name)
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
    except ValueError:
        return None


def _recency(p: Path) -> tuple[str, date]:
    """The day a scorecard file stands for: the date in its name, else its
    mtime's local calendar day (the names are local days too)."""
    d = _name_date(p)
    if d is not None:
        return "date in the file name", d.date()
    return "file modified time", datetime.fromtimestamp(p.stat().st_mtime).date()


def scorecard_candidates(pattern: str) -> list[Path]:
    """Every .json and .md scorecard, newest first.

    Newest = the date in the file name (2026-12-30), else mtime, compared by
    calendar day. On the same day a JSON beats a markdown file (a run writes
    both, and the JSON is the structured one); then mtime, then name.
    """
    base = pattern[: -len(Path(pattern).suffix)] if pattern.endswith((".json", ".md")) else pattern
    hits = {Path(x) for suf in (".json", ".md") for x in glob(os.path.expanduser(base + suf))
            if not is_secret_path(x) and Path(x).is_file()}

    def key(x: Path):
        return (_recency(x)[1], x.suffix == ".json", x.stat().st_mtime, x.name)

    return sorted(hits, key=key, reverse=True)


def scorecard_panel(pattern: str, now: datetime) -> Panel:
    """The newest scorecard only. Fail closed: if the newest file is unreadable
    the panel is UNKNOWN and names the older file it did not fall back to, so
    an old month never passes as the current one."""
    panel = Panel("scorecard", "Quality scorecard")
    cands = scorecard_candidates(pattern)
    if not cands:
        return _unknown(panel, f"no file matches {_short(pattern)}.json or .md")
    used, older = cands[0], cands[1:]
    picked_by = _recency(used)[0]
    older_note = (f"; older {older[0].name} not shown in its place (it would be last-known numbers)"
                  if older else "")
    try:
        if used.suffix == ".json":
            data, ts = _scorecard_from_json(_load_json_file(used))
        else:
            data, ts = _scorecard_from_md(read_text(used))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeDecodeError, SecretPathRefused) as e:
        return _unknown(panel, f"newest scorecard {used.name} unreadable: {type(e).__name__}: {str(e)[:120]}"
                               f"{older_note}", path=used)
    ts_field = "meta.generated_at" if data["format"] == "json" else "Generated line"
    if ts is None:
        ts, ts_field = _mtime(used), "file modified time"
    panel.source = _source(used, kind=data["format"], ts=ts, ts_field=ts_field, now=now, stale_key="scorecard")
    panel.source["picked_by"] = picked_by
    if older:
        panel.notes.append(f"newest of {len(cands)} scorecard files (by {picked_by}); "
                           f"next older: {older[0].name}")
    if not data["metrics"]:
        return _unknown(panel, f"no known metrics in newest scorecard {used.name}{older_note}")
    panel.data = data
    if _stale_check(panel, "scorecard"):
        return panel
    panel.status = OK
    return panel


# ---------------------------------------------------------------------------
# 2. Integ canary
# ---------------------------------------------------------------------------


def canary_panel(path: str, now: datetime) -> Panel:
    panel = Panel("canary", "Morning integ canary")
    p = Path(os.path.expanduser(path))
    if not p.is_file():
        return _unknown(panel, f"{_short(p)} not found", path=p)
    try:
        st = _load_json_file(p)
        if not isinstance(st, dict):
            raise ValueError("top level is not an object")
    except (OSError, ValueError, SecretPathRefused) as e:
        return _unknown(panel, f"unparsable: {type(e).__name__}: {str(e)[:120]}", path=p)
    ts = parse_time(st.get("last_run_utc"))
    panel.source = _source(p, kind="json", ts=ts, ts_field="last_run_utc", now=now, stale_key="canary")
    if ts is None:
        return _unknown(panel, "no last_run_utc in the state file")
    lag = st.get("check1_deploy_lag")
    loki = st.get("check2_loki_60m")
    data: dict = {"last_run_utc": _iso(ts), "deploy_lag": None, "loki": None, "active_alerts": []}
    missing = []
    if isinstance(lag, dict) and isinstance(lag.get("alerts"), dict):
        alerts = []
        for svc, a in lag["alerts"].items():
            a = a if isinstance(a, dict) else {}
            alerts.append({"service": str(svc), "lag_hours": _num(a.get("lag_hours")),
                           "ahead_by": _num(a.get("ahead_by"))})
        alerts.sort(key=lambda a: -(a["lag_hours"] or 0))
        data["deploy_lag"] = {"threshold_hours": _num(lag.get("threshold_hours")), "alerts": alerts,
                              "ok": [str(x) for x in lag.get("ok") or [] if isinstance(x, str)]}
    else:
        missing.append("deploy-lag check (check1_deploy_lag) missing")
    if isinstance(loki, dict) and isinstance(loki.get("status"), str):
        counts = loki.get("counts") if isinstance(loki.get("counts"), dict) else {}
        data["loki"] = {"status": loki["status"].upper(), "breaches": [str(b) for b in loki.get("breaches") or []],
                        "services": len(counts)}
    else:
        missing.append("Loki 60m check (check2_loki_60m) missing")
    data["active_alerts"] = [str(a) for a in st.get("active_alerts") or [] if isinstance(a, (str, int, float))]
    panel.data = data
    if _stale_check(panel, "canary"):
        return panel
    lag_alerts = len((data["deploy_lag"] or {}).get("alerts") or [])
    loki_status = (data["loki"] or {}).get("status")
    if lag_alerts or (data["loki"] and (data["loki"]["breaches"] or loki_status not in ("OK", "UNKNOWN"))):
        panel.status = ALERT
        bits = []
        if lag_alerts:
            bits.append(f"{lag_alerts} deploy-lag alert(s)")
        if data["loki"] and loki_status != "OK":
            bits.append(f"Loki {loki_status}")
        panel.reason = "; ".join(bits)
    elif missing or loki_status == "UNKNOWN":
        panel.status = PARTIAL
        panel.reason = "; ".join(missing + (["Loki 60m status UNKNOWN"] if loki_status == "UNKNOWN" else []))
    else:
        panel.status = OK
    if missing and panel.status == ALERT:
        panel.notes.extend(missing)
    return panel


# ---------------------------------------------------------------------------
# 3. Seeded fixture board
# ---------------------------------------------------------------------------

_BADGE = re.compile(r"^(✓|✗|\?)\s+(present|missing|unknown)\s+(\S+)\s+—\s+(.*)$")
_SUMMARY = re.compile(r"^(\d+) present · (\d+) missing · (\d+) unknown(?: \(exit (\d+)\))?\s*$")


def fixtures_panel(pattern: str, now: datetime) -> Panel:
    panel = Panel("fixtures", "Seeded fixture board")
    p = newest(pattern)
    if not p:
        return _unknown(panel, f"no file matches {_short(pattern)}")
    ts = _mtime(p)
    panel.source = _source(p, kind="text", ts=ts, ts_field="file modified time", now=now, stale_key="fixtures")
    try:
        text = read_text(p)
    except (OSError, ValueError, UnicodeDecodeError, SecretPathRefused) as e:
        return _unknown(panel, f"unreadable: {type(e).__name__}: {str(e)[:120]}")
    badges, summary = [], None
    for line in text.splitlines():
        m = _BADGE.match(line.strip())
        if m:
            badges.append({"name": m.group(3), "state": m.group(2), "title": m.group(4).strip()})
            continue
        s = _SUMMARY.match(line.strip())
        if s:
            summary = {"present": int(s.group(1)), "missing": int(s.group(2)), "unknown": int(s.group(3)),
                       "exit": int(s.group(4)) if s.group(4) else None}
    if summary is None:
        return _unknown(panel, f"no summary line in {p.name} (the run may have been cut short)")
    parsed = Counter(b["state"] for b in badges)
    if any(parsed.get(k, 0) != summary[k] for k in ("present", "missing", "unknown")):
        return _unknown(panel, f"summary says {summary['present']}/{summary['missing']}/{summary['unknown']} "
                               f"but {len(badges)} badge line(s) parsed as {dict(parsed)}")
    panel.data = {"counts": {k: summary[k] for k in ("present", "missing", "unknown")},
                  "total": len(badges), "exit": summary["exit"], "badges": badges}
    if _stale_check(panel, "fixtures"):
        return panel
    if summary["missing"] or summary["unknown"]:
        panel.status = ATTENTION
        bits = [f"{summary['missing']} missing"] if summary["missing"] else []
        if summary["unknown"]:
            bits.append(f"{summary['unknown']} unknown")
        panel.reason = ", ".join(bits)
    else:
        panel.status = OK
    return panel


# ---------------------------------------------------------------------------
# 4. Swarm PR radar
# ---------------------------------------------------------------------------


def _hotspot(prs: list) -> dict | None:
    touch: dict[tuple[str, str], set] = {}
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        ov = pr.get("overlap") or {}
        for o in ov.get("with") or []:
            for f in (o or {}).get("shared") or []:
                if _incidental(str(f)):  # docs/manifests: the radar's own "incidental" rule
                    continue
                touch.setdefault((str(pr.get("repo")), str(f)), set()).update({pr.get("url"), o.get("url")})
    if not touch:
        return None
    (repo, path), urls = max(touch.items(), key=lambda kv: (len(kv[1]), kv[0]))
    return {"repo": repo, "path": path, "prs": len(urls)}


# `swarm-radar --json DIR` names its file radar-YYYY-MM-DD.json; anything after
# the date (radar-2026-12-31-kyle-morgan.json) was renamed by hand for a scoped run.
_RADAR_ORG_NAME = re.compile(r"radar-\d{4}-\d{2}-\d{2}\.json")


def _load_radar(p: Path) -> tuple[dict, datetime, str]:
    run = _load_json_file(p)
    if not isinstance(run, dict):
        raise ValueError("top level is not an object")
    ts = parse_time(run.get("generated_at"))
    if ts is None:
        return run, _mtime(p), "file modified time"
    return run, ts, "generated_at"


def _radar_filter(run: dict) -> list[str]:
    """The author/repo filters a run recorded in params (empty = org-wide)."""
    params = run.get("params") if isinstance(run.get("params"), dict) else {}
    out = []
    for k in ("authors", "repos"):
        v = params.get(k)
        if v:
            out.append(f"{k} " + ", ".join(str(x) for x in (v if isinstance(v, list) else [v])))
    return out


def _pick_radar(pattern: str, now: datetime) -> tuple[Path, dict | None, datetime | None, str | None, list[str]] | str:
    """Prefer the newest org-wide snapshot while it is fresh; else the newest
    scoped one; else the stale org-wide one (shown STALE). Org-wide = the
    plain radar-YYYY-MM-DD.json name AND no author/repo filter in params.

    Returns (path, run, ts, ts_field, notes) or an UNKNOWN reason. run is None
    when the chosen file is unreadable (the caller fails closed on it)."""
    hits = [Path(x) for x in glob(os.path.expanduser(pattern)) if not is_secret_path(x) and Path(x).is_file()]
    if not hits:
        return f"no file matches {_short(pattern)}"
    hits.sort(key=lambda x: (x.stat().st_mtime, x.name), reverse=True)
    org_named = [h for h in hits if _RADAR_ORG_NAME.fullmatch(h.name)]
    notes: list[str] = []
    org = None
    if org_named:
        o = org_named[0]
        try:
            run, ts, tsf = _load_radar(o)
        except (OSError, ValueError, SecretPathRefused) as e:
            return f"newest org-wide radar {o.name} unparsable: {type(e).__name__}: {str(e)[:120]}"
        filt = _radar_filter(run)
        if filt:
            notes.append(f"{o.name} has an org-wide name but records a filter ({'; '.join(filt)}); "
                         "treated as scoped")
        else:
            org = (o, run, ts, tsf)
            age = (now - ts).total_seconds() / 3600
            if age <= STALE_HOURS["radar"]:
                return o, run, ts, tsf, notes
            notes.append(f"org-wide {o.name} is stale ({age_text(age)}); showing the newest scoped snapshot")
    # Older plain-named files are older org-wide runs, never a scoped view.
    scoped = [h for h in hits if not _RADAR_ORG_NAME.fullmatch(h.name)]
    if org_named and org is None:
        scoped = sorted(scoped + [org_named[0]], key=lambda x: (x.stat().st_mtime, x.name), reverse=True)
    if scoped:
        s = scoped[0]
        try:
            run, ts, tsf = _load_radar(s)
        except (OSError, ValueError, SecretPathRefused) as e:
            return f"newest scoped radar {s.name} unparsable: {type(e).__name__}: {str(e)[:120]}"
        if not org_named:
            notes.append("no org-wide radar snapshot found; showing the newest scoped one")
        return s, run, ts, tsf, notes
    o, run, ts, tsf = org  # type: ignore[misc]
    return o, run, ts, tsf, []  # stale org-wide, no scoped one: the panel shows STALE


def radar_panel(pattern: str, now: datetime) -> Panel:
    panel = Panel("radar", "Swarm PR radar")
    picked = _pick_radar(pattern, now)
    if isinstance(picked, str):
        return _unknown(panel, picked)
    p, run, ts, ts_field, pick_notes = picked
    panel.source = _source(p, kind="json", ts=ts, ts_field=ts_field, now=now, stale_key="radar")
    filt = _radar_filter(run)
    scoped = bool(filt) or not _RADAR_ORG_NAME.fullmatch(p.name)
    panel.source["scope"] = "scoped" if scoped else "org-wide"
    if scoped:
        label = "; ".join(filt) or f"file name {p.name}"
        panel.title = f"Swarm PR radar (scoped: {label})"
        pick_notes.append(f"SCOPED snapshot ({label}): counts cover only this filter, not the whole org")
    panel.notes.extend(pick_notes)
    html_file = p.with_suffix(".html")
    panel.source["html"] = str(html_file) if html_file.is_file() and not is_secret_path(html_file) else None
    status = run.get("status")
    if status == "not_checked":
        return _unknown(panel, f"the radar run itself was not checked: {run.get('reason') or 'no reason given'}")
    s = run.get("summary")
    try:
        risk, routing = s["risk"], s["routing"]
        params = run.get("params") or {}
        data = {"run_status": status, "scope": {"kind": panel.source["scope"],
                                                 "orgs": list(params.get("orgs") or []),
                                                 "repos": list(params.get("repos") or []),
                                                 "authors": list(params.get("authors") or []),
                                                 "days": params.get("days"), "since": params.get("since")},
                "scanned": _num((run.get("search") or {}).get("scanned")), "found": _num(s["prs_found"]),
                "scored": _num(s["prs_scored"]),
                "risk": {k: _num(risk.get(k)) for k in ("HIGH", "MED", "LOW", "UNKNOWN")},
                "routing": {str(k): _num(v) for k, v in routing.items()},
                "overlap_pairs": _num(s.get("overlap_pairs")),
                "hotspot": _hotspot(run.get("prs") or []),
                "notes": [str(n) for n in run.get("notes") or []][:5]}
    except (KeyError, TypeError, AttributeError) as e:
        return _unknown(panel, f"summary missing or malformed ({type(e).__name__}: {e})")
    if data["found"] is None or data["risk"]["HIGH"] is None:
        return _unknown(panel, "summary has no PR counts")
    panel.data = data
    if _stale_check(panel, "radar"):
        return panel
    if status == "partial":
        panel.status = PARTIAL
        panel.reason = "partial read: " + ("; ".join(data["notes"]) or "some PRs not checked")
    elif status == "ok":
        panel.status = OK
    else:
        return _unknown(panel, f"unrecognised run status {status!r}")
    return panel


# ---------------------------------------------------------------------------
# 5. Orchestration and plan
# ---------------------------------------------------------------------------

_ACK_MODE = re.compile(r"[A-Za-z][A-Za-z_-]{0,23}")
# The only Slack config fields this module ever reads.
SLACK_CONFIG_ALLOWED = ("ack_mode", "allowed_peer_bots")


def _state_of(status: Any) -> str:
    s = str(status or "").strip().lower()
    for key, words in (("working", ("working",)), ("waiting", ("waiting",)), ("blocked", ("blocked",)),
                       ("done", ("done", "idle"))):
        if s.startswith(words):
            return key
    return "other"


def _registry_part(path: str, now: datetime) -> dict:
    p = Path(os.path.expanduser(path))
    part = {"status": UNKNOWN, "reason": None, "source": None, "data": None}
    if not p.is_file():
        part["reason"] = f"not checked ({_short(p)} not found)"
        return part
    try:
        reg = _load_json_file(p)
        threads = reg["threads"]
        if not isinstance(threads, list):
            raise TypeError("threads is not a list")
    except (OSError, ValueError, KeyError, TypeError, SecretPathRefused) as e:
        part["reason"] = f"not checked (unparsable: {type(e).__name__}: {str(e)[:120]})"
        return part
    ts = parse_time(reg.get("generated_at"))
    ts_field = "generated_at"
    if ts is None:
        ts, ts_field = _mtime(p), "file modified time"
    part["source"] = _source(p, kind="json", ts=ts, ts_field=ts_field, now=now, stale_key="registry")
    roles = Counter(str((t or {}).get("role") or "other") for t in threads if isinstance(t, dict))
    states = Counter(_state_of((t or {}).get("status")) for t in threads if isinstance(t, dict))

    def titles(role: str) -> list[str]:
        return [str(t.get("title") or t.get("id") or "?") for t in threads
                if isinstance(t, dict) and t.get("role") == role]

    part["data"] = {"threads": sum(roles.values()),
                    "roles": {"director": roles.get("director", 0), "leads": roles.get("lead", 0),
                              "routines": roles.get("routine", 0), "workers": roles.get("worker", 0),
                              "other": sum(v for k, v in roles.items()
                                           if k not in ("director", "lead", "routine", "worker"))},
                    "states": {k: states.get(k, 0) for k in ("working", "waiting", "blocked", "done", "other")},
                    "leads": titles("lead"), "workers": titles("worker"),
                    "sweep_last_success": _iso(parse_time((reg.get("sweep") or {}).get("last_success")))}
    age = part["source"]["age_hours"]
    if age is not None and age > STALE_HOURS["registry"]:
        part["status"], part["reason"] = STALE, f"stale ({age_text(age)})"
    else:
        part["status"] = OK
    return part


def _plan_part(path: str, now: datetime) -> dict:
    p = Path(os.path.expanduser(path))
    part = {"status": UNKNOWN, "reason": None, "source": None, "data": None}
    if not p.is_file():
        part["reason"] = f"not checked ({_short(p)} not found)"
        return part
    try:
        plan = _load_json_file(p)
        items = plan["items"]
        if not isinstance(items, list) or not items:
            raise ValueError("items is empty")
    except (OSError, ValueError, KeyError, TypeError, SecretPathRefused) as e:
        part["reason"] = f"not checked (unparsable: {type(e).__name__}: {str(e)[:120]})"
        return part
    ts = parse_time(plan.get("updated_at"))
    ts_field = "updated_at"
    if ts is None:
        ts, ts_field = _mtime(p), "file modified time"
    part["source"] = _source(p, kind="json", ts=ts, ts_field=ts_field, now=now, stale_key="plan")
    items = [i for i in items if isinstance(i, dict)]
    done = sum(1 for i in items if i.get("done") is True)
    open_pri = Counter(str(i.get("priority") or "none") for i in items if i.get("done") is not True)
    part["data"] = {"done": done, "total": len(items), "pct": round(100 * done / len(items), 1) if items else None,
                    "open_by_priority": dict(sorted(open_pri.items()))}
    age = part["source"]["age_hours"]
    if age is not None and age > STALE_HOURS["plan"]:
        part["status"], part["reason"] = STALE, f"stale ({age_text(age)})"
    else:
        part["status"] = OK
    return part


def read_slack_config(path: str) -> dict:
    """Only the allow-listed fields, each validated. A token placed in either
    field (or anywhere else in the file) is never returned."""
    raw = json.loads(read_text(path))
    if not isinstance(raw, dict):
        raise ValueError("top level is not an object")
    picked = {k: raw.get(k) for k in SLACK_CONFIG_ALLOWED}
    ack = picked["ack_mode"]
    if ack is None:
        ack_out = None
    elif isinstance(ack, str) and _ACK_MODE.fullmatch(ack) and not re.match(r"xox|sk-|ghp_", ack):
        ack_out = ack
    else:
        ack_out = "unrecognised value (not shown)"
    bots = picked["allowed_peer_bots"]
    bots_out = len(bots) if isinstance(bots, (list, dict)) else (None if bots is None else "unrecognised")
    return {"ack_mode": ack_out, "allowed_peer_bots": bots_out}


def _slack_part(path: str, now: datetime) -> dict:
    p = Path(os.path.expanduser(path))
    part = {"status": UNKNOWN, "reason": None, "source": None, "data": None}
    if is_secret_path(p):
        part["reason"] = "not checked (refused: the configured path looks like a secrets file)"
        return part
    if not p.is_file():
        part["reason"] = f"not checked ({_short(p)} not found)"
        return part
    try:
        part["data"] = read_slack_config(str(p))
    except (OSError, ValueError, SecretPathRefused) as e:
        part["reason"] = f"not checked (unparsable: {type(e).__name__})"
        return part
    part["source"] = _source(p, kind="json (2 allow-listed fields)", ts=_mtime(p), ts_field="file modified time",
                             now=now, stale_key=None)
    part["status"] = OK
    return part


def orchestration_panel(paths: Paths, now: datetime) -> Panel:
    panel = Panel("orchestration", "Orchestration and plan")
    parts = {"registry": _registry_part(paths.registry, now), "plan": _plan_part(paths.plan, now),
             "slack": _slack_part(paths.slack_config, now)}
    panel.parts = parts
    panel.source = parts["registry"]["source"] or {"path": _short(os.path.expanduser(paths.registry)),
                                                    "kind": None, "timestamp": None, "timestamp_from": None,
                                                    "age_hours": None, "age": "age unknown",
                                                    "stale_after_hours": STALE_HOURS["registry"]}
    states = [x["status"] for x in parts.values()]
    bad = {k: x for k, x in parts.items() if x["status"] != OK}
    if all(s == UNKNOWN for s in states):
        panel.status, panel.reason = UNKNOWN, "not checked (no source readable)"
    elif bad:
        panel.status, panel.reason = PARTIAL, "; ".join(f"{k}: {x['reason']}" for k, x in bad.items())
    else:
        panel.status = OK
    panel.data = {k: x["data"] for k, x in parts.items()}
    return panel


# ---------------------------------------------------------------------------
# Aggregate
# ---------------------------------------------------------------------------


def _kpi(key: str, label: str, panel: Panel, value: Any, display: str | None, *, status: str | None = None,
         sub: str | None = None) -> dict:
    if panel.status in (UNKNOWN, STALE) or display is None:
        shown = "stale" if panel.status == STALE else "UNKNOWN"
        return {"key": key, "label": label, "value": None, "display": shown, "status": panel.status,
                "panel": panel.key, "sub": panel.reason}
    return {"key": key, "label": label, "value": value, "display": display, "status": status or panel.status,
            "panel": panel.key, "sub": sub}


def _kpis(panels: dict[str, Panel]) -> list[dict]:
    sc, ca, fx, rd, oc = (panels[k] for k in ("scorecard", "canary", "fixtures", "radar", "orchestration"))
    out = []
    m = (sc.data or {}).get("metrics") or {}
    month = ((sc.data or {}).get("month") or {}).get("label")
    for key, label in (("pass_rate", "Case pass rate"), ("shared_env_not_run", "Shared-env Not Run"),
                       ("hands_off", "Hands-off runs"), ("escape_rate", "Escape rate")):
        x = m.get(key)
        out.append(_kpi(key, label, sc, x and x["value"], x["display"] if x and x["value"] is not None else None,
                        status=OK, sub=f"{month} · prev {x['prev_display']}" if x else None))
    if ca.data and ca.status not in (UNKNOWN, STALE):
        n = len((ca.data.get("deploy_lag") or {}).get("alerts") or [])
        loki = (ca.data.get("loki") or {}).get("status") or "UNKNOWN"
        out.append(_kpi("canary_alerts", "Integ canary alerts", ca, n, str(n),
                        status=ALERT if n else OK, sub=f"Loki 60m {loki}"))
    else:
        out.append(_kpi("canary_alerts", "Integ canary alerts", ca, None, None))
    if fx.data and fx.status not in (UNKNOWN, STALE):
        c = fx.data["counts"]
        out.append(_kpi("fixtures", "Fixtures present", fx, c["present"], f"{c['present']}/{fx.data['total']}",
                        sub=f"{c['missing']} missing · {c['unknown']} unknown"))
    else:
        out.append(_kpi("fixtures", "Fixtures present", fx, None, None))
    if rd.data and rd.status not in (UNKNOWN, STALE):
        out.append(_kpi("radar_high", "Swarm PRs HIGH risk", rd, rd.data["risk"]["HIGH"],
                        str(rd.data["risk"]["HIGH"]), status=OK,
                        sub=("SCOPED · " if rd.data["scope"].get("kind") == "scoped" else "org-wide · ")
                        + f"of {rd.data['found']:g} found · {rd.data['scored']:g} scored"))
    else:
        out.append(_kpi("radar_high", "Swarm PRs HIGH risk", rd, None, None))
    plan = (oc.parts or {}).get("plan") or {}
    if plan.get("status") == OK and plan.get("data"):
        d = plan["data"]
        out.append({"key": "plan", "label": "Next-cycle plan", "value": d["done"],
                    "display": f"{d['done']}/{d['total']}", "status": OK, "panel": "orchestration",
                    "sub": f"{d['pct']:g}% done"})
    else:
        out.append({"key": "plan", "label": "Next-cycle plan", "value": None,
                    "display": "stale" if plan.get("status") == STALE else "UNKNOWN",
                    "status": plan.get("status") or UNKNOWN, "panel": "orchestration", "sub": plan.get("reason")})
    return out


def build(paths: Paths, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    panels = {
        "scorecard": scorecard_panel(paths.scorecard_glob, now),
        "canary": canary_panel(paths.canary_state, now),
        "fixtures": fixtures_panel(paths.fixtures_glob, now),
        "radar": radar_panel(paths.radar_glob, now),
        "orchestration": orchestration_panel(paths, now),
    }
    overall = max((p.status for p in panels.values()), key=lambda s: _SEVERITY[s])
    return {"tool": "mission-control", "version": 1, "generated_at": _iso(now), "status": overall,
            "pill": PILL[overall],
            "counts": dict(Counter(p.status for p in panels.values())),
            "kpis": _kpis(panels), "panels": {k: p.as_dict() for k, p in panels.items()},
            "read_only": True}


def headline(agg: dict) -> str:
    bits = [f"{p['title']}: {p['pill']}" + (f" ({p['reason']})" if p["reason"] else "")
            for p in agg["panels"].values()]
    return f"Mission control {agg['pill']} · " + " · ".join(bits)


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

_CSS = """
:root{--bg:#0a0e16;--panel:#111827;--panel2:#162033;--line:#233150;--text:#e7ecf6;--mute:#8d99b3;
--ok:#3ddc97;--att:#ffb547;--alert:#ff5d6c;--unk:#a78bfa;--stale:#94a3b8;--acc:#7c9cff}
*{box-sizing:border-box}html{-webkit-print-color-adjust:exact;print-color-adjust:exact}
body{margin:0;background:radial-gradient(1200px 600px at 10% -10%,#16223d 0%,var(--bg) 55%);color:var(--text);
font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
header{display:flex;align-items:center;gap:16px;flex-wrap:wrap;padding:28px 36px 6px}
h1{margin:0;font-size:28px;letter-spacing:.3px;font-weight:700}
h1 .dot{display:inline-block;width:12px;height:12px;border-radius:50%;background:var(--acc);
margin-right:10px;box-shadow:0 0 14px var(--acc)}
.sub{color:var(--mute);font-size:13px;padding:0 36px}
.pill{display:inline-block;font-size:11px;font-weight:800;letter-spacing:.8px;border-radius:999px;padding:3px 10px;
border:1px solid currentColor}
.s-ok{color:var(--ok);background:rgba(61,220,151,.10)}.s-attention{color:var(--att);background:rgba(255,181,71,.10)}
.s-alert{color:var(--alert);background:rgba(255,93,108,.12)}.s-partial{color:var(--att);background:rgba(255,181,71,.08)}
.s-unknown{color:var(--unk);background:rgba(167,139,250,.12)}.s-stale{color:var(--stale);background:rgba(148,163,184,.12)}
.kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;padding:18px 36px 8px}
@media (max-width:820px){.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}
.kpi{background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:14px;
padding:14px 16px;position:relative;overflow:hidden}
.kpi:before{content:"";position:absolute;left:0;top:0;bottom:0;width:4px;background:var(--line)}
.kpi.s-ok:before{background:var(--ok)}.kpi.s-alert:before{background:var(--alert)}
.kpi.s-attention:before,.kpi.s-partial:before{background:var(--att)}.kpi.s-unknown:before{background:var(--unk)}
.kpi.s-stale:before{background:var(--stale)}.kpi{color:var(--text)}
.kpi .v{font-size:32px;font-weight:750;letter-spacing:-.5px;font-variant-numeric:tabular-nums}
.kpi.s-unknown .v,.kpi.s-stale .v{font-size:20px;color:var(--unk)}.kpi.s-stale .v{color:var(--stale)}
.kpi.s-alert .v{color:var(--alert)}
.kpi .l{color:var(--mute);font-size:11px;text-transform:uppercase;letter-spacing:.8px;font-weight:600}
.kpi .k{color:var(--mute);font-size:12px;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
main{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:14px;padding:12px 36px 28px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:16px 18px;break-inside:avoid}
.panel.wide{grid-column:span 2}@media (max-width:900px){.panel.wide{grid-column:auto}}
.panel h2{margin:0;font-size:16px;display:flex;align-items:center;gap:10px;justify-content:space-between}
.reason{margin:8px 0 0;font-size:13px;color:var(--att)}.panel.st-unknown .reason{color:var(--unk)}
.panel.st-stale .reason{color:var(--stale)}.panel.st-alert .reason{color:var(--alert)}
.src{margin-top:6px;color:var(--mute);font-size:12px;word-break:break-all}
.body{margin-top:12px}.panel.st-stale .body{opacity:.55}
.lastknown{font-size:11px;color:var(--stale);text-transform:uppercase;letter-spacing:.6px;margin-bottom:6px}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{padding:5px 6px;border-bottom:1px solid var(--line);
text-align:left}th{color:var(--mute);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.6px}
td.n{text-align:right;font-variant-numeric:tabular-nums}
.badges{display:flex;flex-wrap:wrap;gap:8px}.badge{border:1px solid var(--line);border-radius:10px;padding:8px 10px;
background:var(--panel2);min-width:180px;flex:1}.badge .bn{font-weight:650;font-size:13px}
.badge .bt{color:var(--mute);font-size:12px;margin-top:2px}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}.chip{background:var(--panel2);border:1px solid var(--line);
border-radius:8px;padding:4px 9px;font-size:12px}.chip b{font-variant-numeric:tabular-nums}
.chip.high b{color:var(--alert)}.chip.med b{color:var(--att)}.chip.low b{color:var(--ok)}
.big{font-size:32px;font-weight:750;font-variant-numeric:tabular-nums;margin-top:4px}
.bar{height:12px;background:var(--panel2);border:1px solid var(--line);border-radius:999px;overflow:hidden;margin:8px 0}
.bar>span{display:block;height:100%;background:linear-gradient(90deg,var(--acc),var(--ok))}
.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}
h3{margin:10px 0 4px;font-size:11px;color:var(--mute);text-transform:uppercase;letter-spacing:.7px}
ul{margin:4px 0;padding-left:18px}li{margin:2px 0}a{color:var(--acc)}
.notes{margin-top:8px;color:var(--mute);font-size:12px}
footer{color:var(--mute);font-size:12px;padding:0 36px 30px}
@media (min-width:1700px){body{font-size:17px}.kpi .v{font-size:40px}h1{font-size:34px}}
@media print{body{background:#fff;color:#111}:root{--panel:#fff;--panel2:#f5f7fb;--line:#d5dbe7;--text:#111;
--mute:#4b5568}.kpi,.panel{box-shadow:none}main{grid-template-columns:1fr 1fr}h1 .dot{box-shadow:none}
.panel,.kpi{break-inside:avoid}a{color:#1d4ed8}}
"""


def _pill(status: str) -> str:
    return f'<span class="pill s-{_e(status)}">{_e(PILL.get(status, "UNKNOWN"))}</span>'


def _src_line(src: dict | None) -> str:
    if not src or not src.get("path"):
        return '<div class="src">source: none found</div>'
    ts = src.get("timestamp") or "no timestamp"
    lim = src.get("stale_after_hours")
    return (f'<div class="src">source: {_e(src["path"])} · {_e(ts)} ({_e(src.get("timestamp_from"))}) · '
            f'age {_e(src.get("age"))}' + (f" · stale after {_e(age_text(lim))}" if lim else "") + "</div>")


def _rel_link(target: str | None, out_path: str | None) -> str | None:
    if not target:
        return None
    try:
        rel = os.path.relpath(target, os.path.dirname(os.path.abspath(out_path))) if out_path else target
    except ValueError:
        rel = target
    return urllib.parse.quote(rel.replace(os.sep, "/"), safe="/._-~")


def _scorecard_body(d: dict) -> str:
    month = d["month"]
    rows = "".join(
        f"<tr><td>{_e(x['label'])}</td><td class=\"n\"><b>{_e(x['display'])}</b>"
        + (f" <span class=\"src\">({_e(int(x['num']))}/{_e(int(x['den']))})</span>"
           if x.get("num") is not None and x.get("den") is not None else "")
        + f"</td><td class=\"n\">{_e(x['prev_display'])}</td></tr>"
        for x in d["metrics"].values())
    return (f"<table><tr><th>Metric</th><th>{_e(month.get('label'))}{' (partial)' if month.get('partial') else ''}"
            f"</th><th>{_e(d.get('prev_month') or 'prev')}</th></tr>{rows}</table>"
            f"<div class=\"notes\">Window {_e(d['window'].get('first_day'))} → {_e(d['window'].get('last_day'))}"
            f" · read from {_e(d['format'])}</div>")


def _canary_body(d: dict) -> str:
    out = []
    lag = d.get("deploy_lag")
    if lag is None:
        out.append("<h3>Deploy lag</h3><div>not checked (missing from the state file)</div>")
    else:
        rows = "".join(f"<tr><td>{_e(a['service'])}</td><td class=\"n\">{_e(a['lag_hours'])} h</td>"
                       f"<td class=\"n\">{_e(a['ahead_by'])}</td></tr>" for a in lag["alerts"])
        out.append(f"<h3>Deploy lag (threshold {_e(lag.get('threshold_hours'))} h)</h3>"
                   + (f"<table><tr><th>Service</th><th>Lag</th><th>Commits behind</th></tr>{rows}</table>"
                      if lag["alerts"] else "<div>no deploy-lag alerts</div>")
                   + (f"<div class=\"notes\">within threshold: {_e(', '.join(lag['ok']))}</div>" if lag["ok"] else ""))
    loki = d.get("loki")
    if loki is None:
        out.append("<h3>Loki 60m</h3><div>not checked (missing from the state file)</div>")
    else:
        st = {"OK": OK, "UNKNOWN": UNKNOWN}.get(loki["status"], ALERT)
        out.append(f"<h3>Loki 60m</h3><div>{_pill(st)} <span class=\"src\">{_e(loki['status'])} across "
                   f"{_e(loki['services'])} service(s)</span></div>"
                   + (_ul_e(loki["breaches"]) if loki["breaches"] else ""))
    if d.get("active_alerts"):
        out.append("<h3>Active alerts</h3>" + _ul_e(d["active_alerts"]))
    return "".join(out)


def _ul_e(items: list) -> str:
    return "<ul>" + "".join(f"<li>{_e(x)}</li>" for x in items) + "</ul>"


_BADGE_STATUS = {"present": OK, "missing": ALERT, "unknown": UNKNOWN}


def _fixtures_body(d: dict) -> str:
    c = d["counts"]
    chips = (f"<div class=\"chips\"><span class=\"chip low\">present <b>{_e(c['present'])}</b></span>"
             f"<span class=\"chip high\">missing <b>{_e(c['missing'])}</b></span>"
             f"<span class=\"chip\">unknown <b>{_e(c['unknown'])}</b></span></div>")
    badges = "".join(f"<div class=\"badge\"><span class=\"pill s-{_BADGE_STATUS.get(b['state'], UNKNOWN)}\">"
                     f"{_e(b['state'].upper())}</span> "
                     f"<span class=\"bn\">{_e(b['name'])}</span><div class=\"bt\">{_e(b['title'])}</div></div>"
                     for b in d["badges"])
    return chips + f"<div class=\"badges\">{badges}</div>"


def _radar_body(d: dict, html_link: str | None) -> str:
    sc = d["scope"]
    scope = ("SCOPED · " if sc.get("kind") == "scoped" else "org-wide · ") + (
        ", ".join(sc["repos"]) or ", ".join(sc["orgs"]) or "?")
    if sc["authors"]:
        scope += " · authors " + ", ".join(sc["authors"])
    r = d["risk"]
    chips = (f"<div class=\"chips\"><span class=\"chip\">scanned <b>{_e(_n(d['scanned']))}</b></span>"
             f"<span class=\"chip\">detected <b>{_e(_n(d['found']))}</b></span>"
             f"<span class=\"chip\">scored <b>{_e(_n(d['scored']))}</b></span>"
             f"<span class=\"chip high\">HIGH <b>{_e(_n(r['HIGH']))}</b></span>"
             f"<span class=\"chip med\">MED <b>{_e(_n(r['MED']))}</b></span>"
             f"<span class=\"chip low\">LOW <b>{_e(_n(r['LOW']))}</b></span>"
             + (f"<span class=\"chip\">unknown <b>{_e(_n(r['UNKNOWN']))}</b></span>" if r.get("UNKNOWN") else "")
             + "</div>")
    routing = "".join(f"<tr><td>{_e(k)}</td><td class=\"n\">{_e(_n(v))}</td></tr>" for k, v in d["routing"].items())
    hs = d.get("hotspot")
    hot = (f"{_e(hs['repo'])} · <code>{_e(hs['path'])}</code> ({_e(hs['prs'])} PRs)" if hs
           else "no overlapping files among scored PRs")
    link = (f"<div class=\"notes\"><a href=\"{_e(html_link)}\">Open the full radar page</a></div>"
            if html_link else "<div class=\"notes\">no matching radar HTML next to the JSON</div>")
    return (f"<div class=\"notes\">{_e(scope)} · last {_e(sc.get('days'))} days (since {_e(sc.get('since'))})</div>"
            + chips + f"<div class=\"cols\"><div><h3>QA routing</h3><table>{routing}</table></div>"
            f"<div><h3>Top overlap hotspot</h3><div>{hot}</div><h3>Overlap pairs</h3>"
            f"<div>{_e(_n(d.get('overlap_pairs')))}</div></div></div>" + link)


def _n(x: Any) -> str:
    if x is None:
        return "n/a"
    return f"{x:g}" if isinstance(x, float) else str(x)


def _part_head(name: str, part: dict) -> str:
    return (f"<h3>{_e(name)} {_pill(part['status'])}</h3>"
            + (f"<div class=\"reason\">{_e(part['reason'])}</div>" if part.get("reason") else "")
            + (_src_line(part["source"]) if part.get("source") else ""))


def _orch_body(parts: dict) -> str:
    reg, plan, slack = parts["registry"], parts["plan"], parts["slack"]
    cols = []
    h = _part_head("Director registry", reg)
    if reg["data"]:
        d = reg["data"]
        ro, stt = d["roles"], d["states"]
        h += (f"<div class=\"chips\"><span class=\"chip\">leads <b>{_e(ro['leads'])}</b></span>"
              f"<span class=\"chip\">routines <b>{_e(ro['routines'])}</b></span>"
              f"<span class=\"chip\">active workers <b>{_e(ro['workers'])}</b></span></div>"
              f"<div class=\"chips\">" + "".join(f"<span class=\"chip\">{_e(k)} <b>{_e(v)}</b></span>"
                                                 for k, v in stt.items() if v) + "</div>")
        if d["leads"]:
            h += "<h3>Leads</h3>" + _ul_e(d["leads"])
        if d["workers"]:
            h += "<h3>Workers</h3>" + _ul_e(d["workers"][:12])
    cols.append(f"<div>{h}</div>")
    h = _part_head("Next-cycle plan", plan)
    if plan["data"]:
        d = plan["data"]
        pct = max(0.0, min(100.0, float(d["pct"] or 0)))
        h += (f"<div class=\"big\">{_e(d['done'])}/{_e(d['total'])} <span class=\"src\">items done "
              f"({_e(_n(d['pct']))}%)</span></div>"
              f"<div class=\"bar\"><span style=\"width:{pct:.1f}%\"></span></div>"
              f"<div class=\"notes\">open by priority: "
              + (_e(" · ".join(f"{k} {v}" for k, v in d["open_by_priority"].items())) or "none") + "</div>")
    cols.append(f"<div>{h}</div>")
    h = _part_head("Personal Slack bot", slack)
    if slack["data"]:
        d = slack["data"]
        bots = d["allowed_peer_bots"]
        h += (f"<table><tr><td>ack mode</td><td class=\"n\">{_e(d['ack_mode'] or 'not set')}</td></tr>"
              f"<tr><td>allowed peer bots</td><td class=\"n\">{_e('not set' if bots is None else bots)}</td></tr>"
              f"</table><div class=\"notes\">Only these two fields are read; the secrets file is never opened."
              f"</div>")
    cols.append(f"<div>{h}</div>")
    return f"<div class=\"cols\">{''.join(cols)}</div>"


def render_html(agg: dict, *, out_path: str | None = None) -> str:
    """One self-contained page: no scripts, no external styles or fonts, a
    CSP that blocks every fetch. Every file-derived string is escaped."""
    title = "QA Mission Control"
    parts = ["<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
             "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
             "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; "
             "style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'\">"
             "<meta name=\"referrer\" content=\"no-referrer\">"
             f"<title>{title}</title><style>{_CSS}</style></head><body>",
             f"<header><h1><span class=\"dot\"></span>{title}</h1>{_pill(agg['status'])}</header>",
             f"<div class=\"sub\">Generated {_e(agg['generated_at'])} · zero-LLM, read-only, local files only · "
             + _e(" · ".join(f"{v} {PILL[k].lower()}" for k, v in agg["counts"].items())) + "</div>"]
    parts.append("<section class=\"kpis\">" + "".join(
        f"<div class=\"kpi s-{_e(k['status'])}\"><div class=\"l\">{_e(k['label'])}</div>"
        f"<div class=\"v\">{_e(k['display'])}</div><div class=\"k\" title=\"{_e(k.get('sub') or '')}\">"
        f"{_e(k.get('sub') or '')}</div></div>" for k in agg["kpis"]) + "</section><main>")
    bodies = {"scorecard": _scorecard_body, "canary": _canary_body, "fixtures": _fixtures_body}
    for key, p in agg["panels"].items():
        cls = "panel wide" if key == "orchestration" else "panel"
        head = (f"<div class=\"{cls} st-{_e(p['status'])}\"><h2><span>{_e(p['title'])}</span>{_pill(p['status'])}"
                f"</h2>" + (f"<div class=\"reason\">{_e(p['reason'])}</div>" if p["reason"] else ""))
        if key == "orchestration":
            body = _orch_body(p["parts"])
            src = ""
        else:
            src = _src_line(p["source"])
            if p["data"] is None:
                body = ""
            elif key == "radar":
                body = _radar_body(p["data"], _rel_link(p["source"].get("html"), out_path))
            else:
                body = bodies[key](p["data"])
            if body and p["status"] == STALE:
                body = "<div class=\"lastknown\">last known values, not current</div>" + body
        notes = (f"<div class=\"notes\">{_ul_e(p['notes'])}</div>" if p.get("notes") else "")
        parts.append(head + src + (f"<div class=\"body\">{body}</div>" if body else "") + notes + "</div>")
    parts.append("</main><footer>Sources are read, never written. A panel that could not be read says UNKNOWN "
                 "or STALE with the reason; it is never shown as green or as zeros.</footer></body></html>")
    return "".join(parts)
