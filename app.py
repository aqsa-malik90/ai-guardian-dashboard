import os
import datetime
import hmac
import requests

import pandas as pd
import streamlit as st
import folium
from streamlit_folium import st_folium
import firebase_admin
from firebase_admin import credentials, firestore

import civic

KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "serviceAccountKey.json")
STATUSES = ["Submitted", "Assigned", "In Progress", "Resolved", "Verified"]
STATUS_COLORS = {
    "Submitted": "#0A5C3F",
    "Assigned": "#6F5BD6",
    "In Progress": "#F08A24",
    "Resolved": "#2FA36B",
    "Verified": "#3AA6A6",
}
TZ = "Asia/Karachi"

st.set_page_config(page_title="AI Guardian Authority Dashboard", layout="wide")

st.markdown(
    """
    <style>
    .block-container {padding-top: 1.6rem;}
    h1, h2, h3 {color: #0B3D2B;}
    div[data-testid="stMetric"] {
        background: #EAF6F0; border: 1px solid #CDEBDD;
        border-radius: 14px; padding: 12px 16px;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


def _secret(name):
    try:
        return st.secrets[name]
    except Exception:
        return None


@st.cache_resource
def get_db():
    if not firebase_admin._apps:
        fb = _secret("firebase")
        if fb is not None:
            cred = credentials.Certificate(dict(fb))
        elif os.path.exists(KEY_FILE):
            cred = credentials.Certificate(KEY_FILE)
        else:
            return None
        firebase_admin.initialize_app(cred)
    return firestore.client()


FB_KEY = _secret("firebase_web_api_key")
ALLOWED_DOMAINS = [d.lower() for d in (_secret("authority_domains") or [])]


def _fb(endpoint, payload):
    r = requests.post(
        f"https://identitytoolkit.googleapis.com/v1/accounts:{endpoint}?key={FB_KEY}",
        json=payload,
        timeout=20,
    )
    data = r.json()
    if r.status_code != 200:
        raise ValueError(data.get("error", {}).get("message", "UNKNOWN_ERROR"))
    return data


def _domain_ok(email):
    dom = email.lower().rsplit("@", 1)[-1]
    return any(dom == d or dom.endswith("." + d) for d in ALLOWED_DOMAINS)


def _officer_signup(name, email, dept, district, pw):
    d = _fb("signUp", {"email": email, "password": pw, "returnSecureToken": True})
    _fb("sendOobCode", {"requestType": "VERIFY_EMAIL", "idToken": d["idToken"]})
    status = "approved" if _domain_ok(email) else "pending"
    get_db().collection("authorities").document(d["localId"]).set(
        {
            "name": name,
            "email": email.lower(),
            "department": dept,
            "district": district,
            "status": status,
            "createdAt": firestore.SERVER_TIMESTAMP,
        }
    )
    return status


def _officer_login(email, pw):
    d = _fb("signInWithPassword", {"email": email, "password": pw, "returnSecureToken": True})
    info = _fb("lookup", {"idToken": d["idToken"]})["users"][0]
    if not info.get("emailVerified"):
        return None, "Please verify your email first. A link was sent to your inbox."
    doc = get_db().collection("authorities").document(d["localId"]).get()
    if not doc.exists:
        return None, "This account is not registered as an authority officer. Please sign up first."
    o = doc.to_dict() or {}
    if o.get("status") != "approved":
        return None, "Your account is waiting for approval."
    return o, None


def login_gate():
    if st.session_state.get("auth_user"):
        return
    if FB_KEY is None:
        # old shared login, used only when no Firebase key is set
        users = _secret("authority_users")
        if users is None:
            return
        st.title("AI Guardian Pakistan")
        st.subheader("Authority login")
        u = st.text_input("Username")
        p = st.text_input("Password", type="password")
        if st.button("Log in", type="primary"):
            if u in users and hmac.compare_digest(str(users[u]), p):
                st.session_state["auth_user"] = u
                st.rerun()
            else:
                st.error("Wrong username or password.")
        st.stop()
    st.title("AI Guardian Pakistan")
    st.caption("Authority portal. For government officers only.")
    t_in, t_up = st.tabs(["Log in", "Sign up"])
    with t_in:
        e = st.text_input("Email", key="li_email")
        p = st.text_input("Password", type="password", key="li_pw")
        if st.button("Log in", type="primary", key="li_btn"):
            try:
                o, err = _officer_login(e.strip(), p)
            except ValueError:
                o, err = None, "Wrong email or password."
            if err:
                st.error(err)
            else:
                st.session_state["auth_user"] = o["email"]
                st.session_state["auth_info"] = o
                st.rerun()
    with t_up:
        n = st.text_input("Full name", key="su_name")
        e2 = st.text_input("Official email", key="su_email")
        dept = st.selectbox(
            "Department",
            ["TMA Sanitation", "TMA / Communication & Works", "TMA Street Lighting",
             "WASA / Public Health Engineering", "District Disaster Management", "Other"],
            key="su_dept",
        )
        dist = st.text_input("District", key="su_dist")
        p2 = st.text_input("Password (6 or more characters)", type="password", key="su_pw")
        if st.button("Create account", type="primary", key="su_btn"):
            if not (n.strip() and e2.strip() and dist.strip() and p2):
                st.error("Please fill every field.")
            else:
                try:
                    s = _officer_signup(n.strip(), e2.strip(), dept, dist.strip(), p2)
                    if s == "approved":
                        st.success("Account created. Open the link we emailed you to verify your email, then log in.")
                    else:
                        st.success("Account created. Verify your email. An admin will approve your account.")
                except ValueError as ex:
                    if "EMAIL_EXISTS" in str(ex):
                        st.error("This email already has an account. Use a different email.")
                    else:
                        st.error(f"Could not sign up: {ex}")
    st.stop()


login_gate()


@st.cache_data(ttl=30)
def load_reports():
    db = get_db()
    supports = {}
    for s in db.collection("supports").stream():
        rid = s.id.rsplit("_", 1)[0]
        supports[rid] = supports.get(rid, 0) + 1
    checks = {}
    for c in db.collection("repairChecks").stream():
        checks.setdefault((c.to_dict() or {}).get("reportId"), []).append(c.to_dict() or {})
    rows = []
    for d in db.collection("reports").stream():
        r = d.to_dict() or {}
        r["id"] = d.id
        r["supports"] = supports.get(d.id, 0)
        # Repair Verification: only answers given after the report was marked Resolved.
        since = r.get("statusUpdatedAt")
        yes = no = 0
        for v in checks.get(d.id, []):
            t = v.get("createdAt")
            if since is not None and t is not None and t < since:
                continue
            if v.get("fixed"):
                yes += 1
            else:
                no += 1
        r["repairYes"] = yes
        r["repairNo"] = no
        rows.append(r)
    return rows


def txt(v):
    return "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v)


def to_frame(rows):
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    for col in ["category", "status", "address", "description", "imageUrl", "latitude", "longitude",
                "userSeverity", "nearbySensitive", "rainForecastMm3d", "statusUpdatedAt", "reopenCount",
                "recurringCount", "statusHistory"]:
        if col not in df:
            df[col] = None
    if "isUrgent" not in df:
        df["isUrgent"] = False
    df["isUrgent"] = df["isUrgent"].fillna(False).astype(bool)
    df["status"] = df["status"].fillna("Submitted")
    df["category"] = df["category"].fillna("Unknown")
    df["createdAt"] = pd.to_datetime(df.get("createdAt"), utc=True, errors="coerce").dt.tz_convert(TZ)
    df["statusUpdatedAt"] = pd.to_datetime(df["statusUpdatedAt"], utc=True, errors="coerce").dt.tz_convert(TZ)
    df["supports"] = df["supports"].fillna(0).astype(int)
    df["reopenCount"] = pd.to_numeric(df["reopenCount"], errors="coerce").fillna(0)
    now = pd.Timestamp.now(tz=TZ)
    df["daysPending"] = (now - df["createdAt"]).dt.days
    df.loc[df["status"].isin(["Resolved", "Verified"]), "daysPending"] = None
    return df.sort_values("createdAt", ascending=False).reset_index(drop=True)


# ---------------- Header ----------------
top_l, top_r = st.columns([5, 1])
with top_l:
    st.title("AI Guardian Pakistan")
    st.caption("Authority dashboard. Live reports from the citizen app.")
with top_r:
    st.write("")
    if st.button("Refresh", width="stretch"):
        load_reports.clear()
        st.rerun()

db = get_db()
if db is None:
    st.error("serviceAccountKey.json was not found next to app.py.")
    st.info(
        "Firebase Console > Project settings > Service accounts > Generate new private key. "
        "Save the file as serviceAccountKey.json in this folder."
    )
    st.stop()

try:
    rows = load_reports()
except Exception as e:
    st.error(f"Could not read reports from Firestore: {e}")
    st.stop()

df = to_frame(rows)
if df.empty:
    st.info("No reports yet.")
    st.stop()

now = pd.Timestamp.now(tz=TZ)

# Extra columns calculated from the real reports (same rules as the app).
esc = [civic.escalation(r, now) for _, r in df.iterrows()]
df["escalation"] = [e[1] for e in esc]
df["escLevel"] = [e[0] for e in esc]
pr = [civic.priority(r, now) for _, r in df.iterrows()]
df["priorityScore"] = [p[0] for p in pr]
df["priorityLevel"] = [p[1] for p in pr]
groups, owner = civic.master_problems(df)
df["master"] = df["id"].map(owner)
rec = civic.recurring_counts(df)
df["recurring"] = df["id"].map(rec).fillna(0).astype(int)


def repair_text(r):
    y, n = int(r["repairYes"]) if pd.notna(r["repairYes"]) else 0, int(r["repairNo"]) if pd.notna(r["repairNo"]) else 0
    if r["status"] != "Resolved" or y + n == 0:
        return ""
    return f"{y} fixed / {n} not fixed"


df["repairCheck"] = df.apply(repair_text, axis=1)

# ---------------- Filters ----------------
with st.sidebar:
    st.header("Filters")
    cats = sorted(df["category"].dropna().unique().tolist())
    sel_cat = st.multiselect("Category", cats, default=cats)
    sel_status = st.multiselect("Status", STATUSES, default=STATUSES)
    only_urgent = st.checkbox("Urgent only")

view = df[df["category"].isin(sel_cat) & df["status"].isin(sel_status)]
if only_urgent:
    view = view[view["isUrgent"]]

# ---------------- KPIs ----------------
open_mask = ~df["status"].isin(["Resolved", "Verified"])
k1, k2, k3, k4, k5 = st.columns(5)
k1.metric("Total reports", len(df))
k2.metric("Open", int(open_mask.sum()))
k3.metric("Urgent (open)", int((df["isUrgent"] & open_mask).sum()))
k4.metric("Overdue (open)", int(((df["escLevel"] >= 2) & open_mask).sum()))
k5.metric("Resolved / Verified", int((~open_mask).sum()))

tab_reports, tab_master, tab_acc = st.tabs(["Reports", "Master problems", "Accountability"])

# ================= Reports =================
with tab_reports:
    st.subheader(f"Reports ({len(view)})")
    if view.empty:
        st.info("No reports match these filters.")
    else:
        table = pd.DataFrame(
            {
                "Reported": view["createdAt"].dt.strftime("%d %b %Y %H:%M"),
                "Category": view["category"],
                "Status": view["status"],
                "Priority": view["priorityScore"].astype(str) + " " + view["priorityLevel"],
                "Response": view["escalation"],
                "Urgent": view["isUrgent"].map({True: "Yes", False: ""}),
                "People affected": view["supports"],
                "Recurring": view["recurring"].map(lambda n: f"{n}x" if n else ""),
                "Master problem": view["master"].map(lambda n: f"#{int(n)}" if pd.notna(n) else ""),
                "Repair check": view["repairCheck"],
                "Days pending": view["daysPending"],
                "Address": view["address"],
            }
        )
        st.dataframe(table, width="stretch", hide_index=True, height=260)

        st.subheader("Map")
        geo = view.dropna(subset=["latitude", "longitude"])
        if geo.empty:
            st.info("No GPS data for these reports.")
        else:
            m = folium.Map(
                location=[geo["latitude"].mean(), geo["longitude"].mean()],
                zoom_start=13,
                tiles="OpenStreetMap",
            )
            for _, r in geo.iterrows():
                color = STATUS_COLORS.get(r["status"], "#0A5C3F")
                folium.CircleMarker(
                    [r["latitude"], r["longitude"]],
                    radius=9 if r["isUrgent"] else 7,
                    color=color,
                    fill=True,
                    fill_color=color,
                    fill_opacity=0.85,
                    tooltip=f'{r["category"]} | {r["status"]} | priority {r["priorityScore"]}',
                ).add_to(m)
            m.fit_bounds(
                [[geo["latitude"].min(), geo["longitude"].min()], [geo["latitude"].max(), geo["longitude"].max()]],
                padding=(30, 30),
                max_zoom=16,
            )
            st_folium(m, height=420, use_container_width=True, returned_objects=[])

        st.subheader("Report detail")

        def label(i):
            r = view.loc[i]
            when = r["createdAt"].strftime("%d %b %H:%M") if pd.notna(r["createdAt"]) else ""
            return f'{r["category"]} | {r["status"]} | {when} | {txt(r["address"])[:50]}'

        idx = st.selectbox("Choose a report", list(view.index), format_func=label)
        r = view.loc[idx]

        c1, c2 = st.columns([1, 2])
        with c1:
            if txt(r["imageUrl"]):
                st.image(r["imageUrl"], width="stretch")
            else:
                st.info("No photo.")
        with c2:
            st.markdown(f"**{r['category']}**  \nStatus: **{r['status']}**")
            st.write(txt(r["description"]) or "No description.")
            st.write(f"Address: {txt(r['address']) or 'Not available'}")
            if pd.notna(r["latitude"]) and pd.notna(r["longitude"]):
                st.markdown(
                    f"GPS: {r['latitude']:.5f}, {r['longitude']:.5f}  "
                    f"[Open in Google Maps](https://www.google.com/maps/search/?api=1&query={r['latitude']},{r['longitude']})"
                )
            st.write(f"People affected: {int(r['supports'])}")
            if pd.notna(r["daysPending"]):
                st.write(f"Pending: {int(r['daysPending'])} days")
            st.write(f"Priority: {r['priorityScore']}/100 ({r['priorityLevel']})")
            if r["escalation"]:
                st.write(f"Response: {r['escalation']}")
            if r["recurring"]:
                st.warning(f"Recurring problem: the same problem was marked Resolved {int(r['recurring'])} time(s) at this spot before.")
            if pd.notna(r["master"]):
                st.info(f"Part of master problem #{int(r['master'])} (see the Master problems tab).")
            if r["repairCheck"]:
                st.write(f"Citizens' repair check: {r['repairCheck']}")
            if r["reopenCount"] and r["reopenCount"] > 0:
                st.error(f"Reopened {int(r['reopenCount'])} time(s) because the reporter said it was not fixed.")

            st.markdown("---")
            cur = r["status"] if r["status"] in STATUSES else "Submitted"
            new_status = st.selectbox("Change status", STATUSES, index=STATUSES.index(cur), key=f"st_{r['id']}")
            if st.button("Save status", type="primary"):
                db.collection("reports").document(r["id"]).update(
                    {
                        "status": new_status,
                        "statusUpdatedAt": firestore.SERVER_TIMESTAMP,
                        "statusHistory": firestore.ArrayUnion(
                            [{"status": new_status, "at": datetime.datetime.now(datetime.timezone.utc)}]
                        ),
                    }
                )
                load_reports.clear()
                st.success("Status updated. The citizen app will show the new status.")
                st.rerun()

# ================= Master problems =================
with tab_master:
    st.subheader("Master problems")
    st.caption(
        f"{civic.MASTER_MIN_REPORTS} or more open reports of the same category within {civic.MASTER_RADIUS_M} m "
        "are one real problem seen by many people."
    )
    if not groups:
        st.info("No master problems right now.")
    for i, (cat, members) in enumerate(groups, start=1):
        ids = [m.id for m in members]
        part = df[df["id"].isin(ids)]
        oldest = part["createdAt"].min()
        with st.container(border=True):
            a, b, c, d = st.columns(4)
            a.markdown(f"**#{i} {cat}**")
            b.metric("Reports", len(part))
            c.metric("People affected", int(part["supports"].sum()) + part["userId"].nunique() if "userId" in part else int(part["supports"].sum()))
            d.metric("Waiting", civic.hours_text((now - oldest).total_seconds() / 3600))
            st.write(f"Highest priority: {int(part['priorityScore'].max())}/100 • "
                     f"Worst response status: {part.sort_values('escLevel', ascending=False)['escalation'].iloc[0]}")
            st.write(txt(part.iloc[0]["address"]))
            imgs = [u for u in part["imageUrl"].tolist() if txt(u)][:4]
            if imgs:
                st.image(imgs, width=120)

# ================= Accountability =================
with tab_acc:
    st.subheader("Accountability by department")
    st.caption(
        "Suggested department for each category, how many reports it has fixed, how fast, and how many are overdue. "
        "Response targets are project settings, not official government deadlines."
    )
    st.dataframe(civic.accountability(df, now), width="stretch", hide_index=True)