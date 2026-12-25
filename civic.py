"""Civic logic for the authority dashboard.

The same rules as the Flutter app (priority.dart, escalation.dart,
civic_logic.dart), written in Python so the dashboard and the app agree.
Everything is calculated from the real reports. The distances, response times
and weights are project settings, not official government standards.
"""
import math

import pandas as pd

SAME_SPOT_M = 50
MASTER_RADIUS_M = 100
MASTER_MIN_REPORTS = 2

RESPONSE_HOURS = {
    "Fire": 2,
    "Flood": 6,
    "Public Safety / Infrastructure": 24,
    "Water / Sewerage": 48,
    "Road Damage": 72,
    "Pothole": 72,
    "Streetlight": 96,
    "Garbage": 72,
}

CATEGORY_WEIGHT = {
    "Fire": 20,
    "Flood": 16,
    "Public Safety / Infrastructure": 16,
    "Water / Sewerage": 12,
    "Road Damage": 12,
    "Pothole": 10,
    "Streetlight": 8,
    "Garbage": 6,
}
RAIN_SENSITIVE = {"Flood", "Water / Sewerage", "Road Damage", "Pothole", "Public Safety / Infrastructure"}
SEVERITY_POINTS = {"Low": 8, "Medium": 16, "High": 24, "Critical": 30}

DEPARTMENTS = {
    "Pothole": "TMA / Communication & Works",
    "Road Damage": "TMA / Communication & Works",
    "Garbage": "TMA Sanitation",
    "Streetlight": "TMA Street Lighting",
    "Water / Sewerage": "WASA / Public Health Engineering",
    "Flood": "District Disaster Management",
    "Fire": "Rescue 1122 / Fire Brigade",
}
DEFAULT_DEPARTMENT = "TMA / Deputy Commissioner Office"

DONE = ("Resolved", "Verified")


def department(category):
    return DEPARTMENTS.get(category, DEFAULT_DEPARTMENT)


def is_done(status):
    return status in DONE


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def hours_text(h):
    if h < 1:
        return f"{max(1, round(h * 60))} min"
    if h < 48:
        return f"{round(h)} h"
    return f"{h / 24:.1f} days"


def escalation(row, now):
    """(level, label) like the app: 0 on track, 1 due soon, 2 overdue, 3 escalated."""
    if row["status"] == "Resolved" or pd.isna(row["createdAt"]):
        return None, ""
    target = float(RESPONSE_HOURS.get(row["category"], 72))
    if bool(row.get("isUrgent", False)):
        target /= 2
    elapsed = (now - row["createdAt"]).total_seconds() / 3600
    ratio = elapsed / target
    if ratio < 0.75:
        return 0, "On track"
    if ratio < 1:
        return 1, "Due soon"
    if ratio < 2:
        return 2, "Overdue"
    return 3, "Escalated"


def priority(row, now):
    """Explainable priority score 0-100, same factors as the app."""
    if row["status"] == "Resolved":
        return 0, "Resolved"
    pts = SEVERITY_POINTS.get(row.get("userSeverity"), 0)
    pts += CATEGORY_WEIGHT.get(row["category"], 0)
    pts += 10 if bool(row.get("isUrgent", False)) else 0
    pts += round(min(int(row.get("supports", 0) or 0), 10) * 1.5)
    near = row.get("nearbySensitive")
    if isinstance(near, list) and near:
        best = 0
        for n in near:
            t = n.get("type") if isinstance(n, dict) else None
            best = max(best, 6 if t == "place_of_worship" else 10)
        pts += best
    rain = row.get("rainForecastMm3d")
    in_season = now.month in (7, 8, 9)
    heavy = rain is not None and not pd.isna(rain) and rain >= 10
    if row["category"] in RAIN_SENSITIVE and (in_season or heavy):
        pts += 5
    if not pd.isna(row["createdAt"]):
        pts += min(max((now - row["createdAt"]).days, 0), 10)
    level = "Critical" if pts >= 70 else "High" if pts >= 50 else "Medium" if pts >= 30 else "Low"
    return pts, level


def master_problems(df):
    """Group open reports of one category within MASTER_RADIUS_M into one case.

    Returns (list of groups, dict report id -> group number)."""
    groups = []
    owner = {}
    open_df = df[~df["status"].isin(DONE)].dropna(subset=["latitude", "longitude"])
    for cat, part in open_df.groupby("category"):
        rows = list(part.itertuples())
        seen = set()
        for start in rows:
            if start.id in seen:
                continue
            seen.add(start.id)
            stack = [start]
            members = []
            while stack:
                cur = stack.pop()
                members.append(cur)
                for o in rows:
                    if o.id in seen:
                        continue
                    if haversine_m(cur.latitude, cur.longitude, o.latitude, o.longitude) <= MASTER_RADIUS_M:
                        seen.add(o.id)
                        stack.append(o)
            if len(members) >= MASTER_MIN_REPORTS:
                groups.append((cat, members))
    groups.sort(key=lambda g: -len(g[1]))
    for i, (_, members) in enumerate(groups, start=1):
        for m in members:
            owner[m.id] = i
    return groups, owner


def recurring_counts(df):
    """For each report: how many earlier reports of the same category within
    SAME_SPOT_M were already resolved (the problem came back)."""
    geo = df.dropna(subset=["latitude", "longitude"])
    done = geo[geo["status"].isin(DONE)]
    out = {}
    for r in geo.itertuples():
        n = 0
        for o in done.itertuples():
            if o.id == r.id or o.category != r.category:
                continue
            if pd.notna(o.createdAt) and pd.notna(r.createdAt) and o.createdAt >= r.createdAt:
                continue
            if haversine_m(r.latitude, r.longitude, o.latitude, o.longitude) <= SAME_SPOT_M:
                n += 1
        out[r.id] = n
    return out


def accountability(df, now):
    rows = []
    d = df.copy()
    d["dept"] = d["category"].map(department)
    for dept, part in d.groupby("dept"):
        done = part[part["status"].isin(DONE)]
        open_ = part[~part["status"].isin(DONE)]
        overdue = 0
        for _, r in open_.iterrows():
            lvl, _ = escalation(r, now)
            if lvl is not None and lvl >= 2:
                overdue += 1
        hours = []
        for _, r in done.iterrows():
            if pd.notna(r["createdAt"]) and pd.notna(r.get("statusUpdatedAt")) and r["statusUpdatedAt"] > r["createdAt"]:
                hours.append((r["statusUpdatedAt"] - r["createdAt"]).total_seconds() / 3600)
        reopened = int((part["reopenCount"].fillna(0) > 0).sum()) if "reopenCount" in part else 0
        rows.append(
            {
                "Department": dept,
                "Reports": len(part),
                "Open": len(open_),
                "Overdue": overdue,
                "Fixed %": round(100 * len(done) / len(part)) if len(part) else 0,
                "Avg time to fix": hours_text(sum(hours) / len(hours)) if hours else "no fix yet",
                "Reopened": reopened,
            }
        )
    return pd.DataFrame(rows).sort_values("Reports", ascending=False).reset_index(drop=True)