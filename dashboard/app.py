"""Operational dashboard: run history, data quality and de-identified cohort aggregates only. No patient rows."""
import json
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # streamlit runs this file as a script
from config import storage  # noqa: E402
from config.settings import DATA_DIR, QUALITY_THRESHOLD  # noqa: E402
from processing.gold import GOLD_TABLES  # noqa: E402

STATUS_STYLE = {
    "succeeded": ("green", ":material/check_circle:"),
    "succeeded_with_quality_alerts": ("orange", ":material/warning:"),
    "failed": ("red", ":material/error:"),
    "running": ("blue", ":material/sync:"),
}

st.set_page_config(page_title="Healthcare Data Platform", page_icon=":material/monitor_heart:", layout="wide")

with st.container(horizontal=True, vertical_alignment="center"):
    st.title(":material/monitor_heart: Pipeline monitor", width="content")
    badge_slot = st.container(width="content")
st.caption("Synthetic data only. This view shows aggregates and never displays patient-level records.")


# DATA_DIR is a local folder or s3://bucket (read with your AWS credentials; see README). Cached briefly so
# reruns don't re-read every run record from S3.
@st.cache_data(ttl=60, max_entries=8, show_spinner=False)
def load_runs(location: str) -> list[dict]:
    store = storage.open_store(location)
    return [json.loads(store.read_bytes(k)) for k in store.list("runs/", ".json")]


@st.cache_data(ttl=60, max_entries=8, show_spinner=False)
def load_cohort(location: str):
    store = storage.open_store(location)
    key = GOLD_TABLES["cohort_summary"]
    return storage.read_parquet(store, key) if store.exists(key) else None


@st.cache_data(ttl=60, max_entries=8, show_spinner=False)
def load_alerts(location: str, last: int = 10) -> list[dict]:
    store = storage.open_store(location)
    if not store.exists("alerts.jsonl"):
        return []
    return [json.loads(line) for line in store.read_bytes("alerts.jsonl").decode().splitlines()[-last:]]


runs = load_runs(str(DATA_DIR))
if not runs:
    st.info("No pipeline runs yet. Run: python -m orchestration.pipeline --generate 1000",
            title="Nothing to show yet", icon=":material/hourglass_empty:")
    st.stop()

latest = runs[-1]
steps = {s["step"]: s for s in latest["steps"]}
quality = steps.get("silver", {}).get("result", {})
last_ok = next((r for r in reversed(runs) if r["status"].startswith("succeeded")), None)
color, icon = STATUS_STYLE.get(latest["status"], ("gray", ":material/help:"))
badge_slot.badge(latest["status"].replace("_", " "), icon=icon, color=color)

with st.container(horizontal=True):
    st.metric("Latest run", latest["status"], border=True)
    st.metric("Records in", f"{sum(q['rows_in'] for q in quality.values()):,}", border=True)
    st.metric("Valid", f"{sum(q['rows_valid'] for q in quality.values()):,}", border=True)
    st.metric("Rejected", f"{sum(q['rows_rejected'] for q in quality.values()):,}", border=True)
    if last_ok:
        age = pd.Timestamp.now(tz="UTC") - pd.Timestamp(last_ok["finished_at"])
        st.metric("Data freshness", f"{age.total_seconds() / 3600:.1f} h ago", border=True)
    else:
        st.metric("Data freshness", "never succeeded", border=True)

if latest["status"] == "failed":
    st.error(latest.get("error"), title="Latest run failed", icon=":material/error:")

quality_tab, cohort_tab, runs_tab, alerts_tab = st.tabs([
    ":material/fact_check: Data quality", ":material/groups: Cohort",
    ":material/history: Runs", ":material/notifications: Alerts",
])

with quality_tab:
    if not quality:
        st.info("The latest run has no Silver quality report.", icon=":material/info:")
    else:
        with st.container(border=True):
            st.subheader("Quality by table")
            q = pd.DataFrame(quality.values())
            st.dataframe(
                q[["table", "rows_in", "rows_valid", "rows_rejected", "duplicates_removed", "quality_score"]],
                hide_index=True, alt="Rows in, valid, rejected and duplicates removed per Silver table",
                column_config={
                    "table": "Table", "rows_in": "Rows in", "rows_valid": "Valid", "rows_rejected": "Rejected",
                    "duplicates_removed": "Duplicates removed",
                    "quality_score": st.column_config.ProgressColumn("Quality score", min_value=0, max_value=1, format="percent"),
                },
            )
            st.caption(f"Alert threshold: quality score below {QUALITY_THRESHOLD:.0%}")

        left, right = st.columns(2)
        with left.container(border=True, height="stretch"):
            st.subheader("Rejection reasons")
            reasons = pd.DataFrame([{"table": t, "reason": r, "rows": n}
                                    for t, v in quality.items() for r, n in v["reject_reasons"].items()])
            if reasons.empty:
                st.success("No rows were quarantined.", icon=":material/check_circle:")
            else:
                st.bar_chart(reasons, x="reason", y="rows", color="table", horizontal=True,
                             x_label="Quarantined rows", y_label="", alt="Quarantined rows by rejection reason and table")
        with right.container(border=True, height="stretch"):
            st.subheader("Missing required fields")
            missing = pd.DataFrame([{"field": f"{t}.{col}", "missing": pct / 100}
                                    for t, v in quality.items() for col, pct in v["missing_pct"].items()])
            missing = missing[missing["missing"] > 0]
            if missing.empty:
                st.success("No required fields are missing.", icon=":material/check_circle:")
            else:
                st.dataframe(missing, hide_index=True, alt="Share of source rows missing each required field",
                             column_config={"field": "Field", "missing": st.column_config.ProgressColumn(
                                 "Missing (% of source rows)", min_value=0, max_value=1, format="percent")})

with cohort_tab:
    cohort = load_cohort(str(DATA_DIR))
    if cohort is None:
        st.info("No Gold cohort summary yet.", icon=":material/info:")
    else:
        cohort = cohort.astype({"age_band": str})
        with st.container(border=True):
            st.subheader("Diabetes prevalence by age band and sex")
            st.bar_chart(cohort.dropna(subset=["diabetes_prevalence"]), x="age_band", y="diabetes_prevalence",
                         color="sex", stack=False, x_label="Age band", y_label="Prevalence",
                         alt="Diabetes prevalence by age band, split by sex")
        with st.container(border=True):
            st.subheader("Cohort summary (Gold, de-identified)")
            st.dataframe(cohort, hide_index=True, alt="Patients, diabetes cases, prevalence and mean BMI per cohort cell",
                         column_config={
                             "age_band": "Age band", "sex": "Sex", "patients": "Patients", "diabetes": "Diabetes cases",
                             "bmi_mean": st.column_config.NumberColumn("Mean BMI", format="%.1f"),
                             "diabetes_prevalence": st.column_config.ProgressColumn(
                                 "Diabetes prevalence", min_value=0, max_value=1, format="percent"),
                         })
            st.caption("Cells with fewer than 5 patients or cases are suppressed (blank).")

with runs_tab:
    left, right = st.columns(2)
    with left.container(border=True, height="stretch"):
        st.subheader("Steps in the latest run")
        rows_by_step = {"silver": sum(q["rows_in"] for q in quality.values())}
        st.dataframe(pd.DataFrame([{
            "step": s["step"], "status": s["status"], "seconds": s["seconds"],
            "rows/sec": round(rows_by_step[s["step"]] / s["seconds"]) if s["step"] in rows_by_step and s["seconds"] else None,
        } for s in latest["steps"]]), hide_index=True, alt="Status, duration and throughput of each step in the latest run")
    history = pd.DataFrame([{"run_id": r["run_id"], "status": r["status"], "seconds": r.get("duration_seconds"),
                             "started_at": pd.Timestamp(r["started_at"])} for r in reversed(runs)])
    with right.container(border=True, height="stretch"):
        st.subheader("Run duration over time")
        st.line_chart(history, x="started_at", y="seconds", x_label="Started", y_label="Seconds",
                      alt="Pipeline run duration in seconds over time")
    with st.container(border=True):
        st.subheader("Run history")
        st.dataframe(history, hide_index=True, alt="All pipeline runs, newest first",
                     column_config={"run_id": "Run", "status": "Status", "seconds": "Seconds",
                                    "started_at": st.column_config.DatetimeColumn("Started (UTC)", format="YYYY-MM-DD HH:mm")})

with alerts_tab:
    alerts = load_alerts(str(DATA_DIR))
    if not alerts:
        st.success("No alerts raised.", icon=":material/notifications_off:")
    else:
        st.subheader("Recent alerts")
        st.dataframe(pd.DataFrame(alerts[::-1]), hide_index=True, alt="The 10 most recent pipeline alerts, newest first")
