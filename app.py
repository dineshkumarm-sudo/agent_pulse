import streamlit as st
import pandas as pd
import re
import datetime
import plotly.express as px
import plotly.graph_objects as go
from pathlib import Path

from src.gsheets_client import get_gsheet_client, analyze_project_productivity
from src.agent_logic import ask_agent_pulse, collate_coo_report
from src.project_config import PROJECT_SHEETS, PROJECT_NAMES, PRODUCTIVITY_ALERT_THRESHOLDS, PCCG_DELIVERY_SHEET_URL
from src.ui_theme import apply_agent_pulse_theme


st.set_page_config(page_title="Agent Pulse", page_icon="⚡", layout="wide")
apply_agent_pulse_theme()

# Center cell contents and headers in Streamlit's table and dataframe views.
st.markdown("""
<style>
div[data-testid="stDataFrame"] [role="gridcell"] > *,
div[data-testid="stDataFrame"] [role="columnheader"] > *,
div[data-testid="stTable"] th,
div[data-testid="stTable"] td {
    text-align: center !important;
    justify-content: center !important;
}
div[data-testid="stDataFrame"] [role="gridcell"] {
    text-align: center !important;
}
</style>
""", unsafe_allow_html=True)



# ============================================================
# HELPERS
# ============================================================

def normalize_column_name(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def find_column(df, candidates):
    # Keep the first occurrence when headers normalize to the same name.
    # Some trackers contain duplicate columns such as "Date" and "Date_2";
    # the primary column appears first, while later duplicates may be blank.
    normalized = {}
    for col in df.columns:
        normalized.setdefault(normalize_column_name(col), col)
    for candidate in candidates:
        key = normalize_column_name(candidate)
        if key in normalized:
            return normalized[key]
    return None


def parse_productivity(series):
    return pd.to_numeric(
        series.astype(str)
        .str.replace("%", "", regex=False)
        .str.replace(",", "", regex=False)
        .str.strip(),
        errors="coerce",
    )


def parse_date_series(series):
    """Parse tracker dates safely across mixed formats and spreadsheet serials.

    Parse values individually and build the final Series once. This avoids
    pandas datetime-array assignment issues across differing datetime
    resolutions (notably newer pandas versions).
    """
    parsed_values = []

    for value in series:
        if pd.isna(value) or str(value).strip() == "":
            parsed_values.append(pd.NaT)
            continue

        # Native Python / pandas datetime values.
        if isinstance(value, (datetime.datetime, pd.Timestamp, datetime.date)):
            try:
                parsed_values.append(pd.Timestamp(value))
            except (TypeError, ValueError, OverflowError, pd.errors.OutOfBoundsDatetime):
                parsed_values.append(pd.NaT)
            continue

        # Excel / Google Sheets serial date values.
        try:
            numeric_value = float(str(value).strip().replace(",", ""))
        except (TypeError, ValueError):
            numeric_value = None

        if numeric_value is not None and 20000 <= numeric_value <= 80000:
            try:
                parsed_values.append(
                    pd.Timestamp("1899-12-30") + pd.to_timedelta(numeric_value, unit="D")
                )
                continue
            except (TypeError, ValueError, OverflowError, pd.errors.OutOfBoundsDatetime):
                parsed_values.append(pd.NaT)
                continue

        # Mixed text formats: try day-first, then month-first. Scalar parsing
        # prevents one unusual value from breaking the entire tracker.
        text_value = str(value).strip()
        parsed_value = pd.NaT
        for day_first in (True, False):
            try:
                candidate = pd.to_datetime(
                    text_value, format="mixed", errors="coerce", dayfirst=day_first
                )
                if not pd.isna(candidate):
                    parsed_value = pd.Timestamp(candidate)
                    break
            except (TypeError, ValueError, OverflowError, pd.errors.OutOfBoundsDatetime):
                continue
        parsed_values.append(parsed_value)

    return pd.Series(pd.to_datetime(parsed_values, errors="coerce"), index=series.index)


def parse_pccg_delivery_dates(series, year_series=None):
    """Parse PCCG dates, including ordinal dates like '26th-Oct' with a separate Year column."""
    values = series.fillna("").astype(str).str.strip()
    # Strip ordinal suffixes so pandas can parse values such as 1st-Jan and 26th-Oct.
    values = values.str.replace(r"(?i)(\d{1,2})(st|nd|rd|th)\b", r"\1", regex=True)

    # The delivery sheet stores some dates without a year, with the year in another column.
    if year_series is not None:
        years = year_series.fillna("").astype(str).str.strip()
        has_year = values.str.contains(r"\b\d{4}\b", regex=True)
        values = values.where(has_year | years.eq(""), values + "-" + years)

    parsed_day_first = pd.to_datetime(values, errors="coerce", dayfirst=True)
    parsed_month_first = pd.to_datetime(values, errors="coerce", dayfirst=False)

    # Prefer the interpretation that successfully parses more rows. Google Sheets
    # may expose dates in either DD/MM/YYYY or MM/DD/YYYY format.
    if parsed_month_first.notna().sum() > parsed_day_first.notna().sum():
        return parsed_month_first
    return parsed_day_first


def parse_count(series):
    return pd.to_numeric(
        series.astype(str)
        .str.replace(",", "", regex=False)
        .str.replace("hours", "", case=False, regex=False)
        .str.replace("hrs", "", case=False, regex=False)
        .str.strip(),
        errors="coerce",
    )


def find_hours_column(df):
    """Use the exact source column specified for Superbreakers."""
    return find_column(df, ["SB Hrs Worked"])


def calculate_productivity(df):
    """
    Productivity is the sum of each activity's target achievement, adjusted
    for actual hours worked. Targets double for every additional 4 hours.
    Formula: ((New Listings / 20) + (Listing Update / 25)) / (Hours / 4) * 100.
    """
    result = df.copy()

    # These are the exact column headers confirmed for this tracker.
    new_col = find_column(result, ["New Listings"])
    existing_col = find_column(result, ["Listing Update"])
    hours_col = find_hours_column(result)

    missing = []
    if new_col is None:
        missing.append("New Listings")
    if existing_col is None:
        missing.append("Listing Update")
    if hours_col is None:
        missing.append("Hours worked column")

    if missing:
        available = ", ".join(str(c) for c in result.columns)
        return (
            result,
            False,
            "Could not calculate productivity. Missing: "
            + ", ".join(missing)
            + ". Available sheet columns: "
            + available,
        )

    new_count = parse_count(result[new_col])
    existing_count = parse_count(result[existing_col])
    hours = parse_count(result[hours_col])

    valid_counts = new_count.notna() & existing_count.notna()
    valid_hours = hours.notna() & hours.gt(0)

    total_target_achievement = (new_count / 20) + (existing_count / 25)
    productivity = total_target_achievement * (4 / hours.where(valid_hours)) * 100
    productivity = productivity.where(valid_counts & valid_hours)

    result["Productivity (%)"] = productivity.round(2)

    return (
        result,
        True,
        f"Calculated using New Listings: {new_col}; Listing Update: "
        f"{existing_col}; Hours: {hours_col}.",
    )


def productivity_cell_style(value):
    try:
        percentage = float(value)
    except (TypeError, ValueError):
        return ""
    if pd.isna(percentage):
        return ""
    if percentage < 90:
        return "background-color: #FDE2E2; color: #B91C1C; font-weight: bold;"
    if percentage < 100:
        return "background-color: #FFEDD5; color: #9A3412; font-weight: bold;"
    return ""


def style_productivity_table(df):
    if df is None or df.empty or "Productivity (%)" not in df.columns:
        return df
    return (
        df.style
        .format({"Productivity (%)": "{:.2f}%"}, na_rep="N/A")
        .set_properties(**{"text-align": "center"})
        .map(productivity_cell_style, subset=["Productivity (%)"])
    )


def dataframe_for_download(df):
    result = df.copy()
    if "Productivity (%)" in result.columns:
        result["Productivity (%)"] = result["Productivity (%)"].apply(
            lambda value: "N/A" if pd.isna(value) else f"{float(value):.2f}%"
        )
    return result


@st.cache_data(ttl=300, show_spinner=False)
def fetch_sheet_safely(url, sheet_name="Daily_Tracker"):
    """Read a tracker once and reuse it for five minutes to avoid Sheets API quota spikes."""
    client = get_gsheet_client()
    match = re.search(r"/d/([a-zA-Z0-9-_]+)", url)
    sheet = client.open_by_key(match.group(1)) if match else client.open_by_url(url)

    # Prefer the exact worksheet tab named in the URL, when supplied.
    gid_match = re.search(r"(?:[?&#])gid=(\d+)", url)
    if gid_match:
        worksheet = sheet.get_worksheet_by_id(int(gid_match.group(1)))
    else:
        try:
            worksheet = sheet.worksheet(sheet_name)
        except Exception:
            worksheet = sheet.get_worksheet(0)
    # Uno Clean's Daily Tracker contains extra blank/duplicate-header columns.
    # Read the raw grid and retain only named columns so gspread header validation
    # does not block an otherwise readable tracker.
    if worksheet.title.strip().casefold() == "daily tracker":
        values = worksheet.get_all_values()
        if not values:
            return pd.DataFrame()
        headers = [str(value).strip() for value in values[0]]
        keep_indices = [i for i, header in enumerate(headers) if header]
        clean_headers = []
        seen = {}
        for i in keep_indices:
            header = headers[i]
            seen[header] = seen.get(header, 0) + 1
            clean_headers.append(header if seen[header] == 1 else f"{header}_{seen[header]}")
        rows = []
        for row in values[1:]:
            padded = row + [""] * max(0, len(headers) - len(row))
            rows.append([padded[i] for i in keep_indices])
        return pd.DataFrame(rows, columns=clean_headers)
    return pd.DataFrame(worksheet.get_all_records())

@st.cache_data(ttl=300, show_spinner=False)
def fetch_pccg_delivery_safely(url):
    """Read PCCG delivery data while tolerating blank or duplicate worksheet headers."""
    client = get_gsheet_client()
    match = re.search(r"/d/([a-zA-Z0-9-_]+)", url)
    sheet = client.open_by_key(match.group(1)) if match else client.open_by_url(url)

    # Delivery records are specifically maintained in this named tab.
    # Do not rely on gid=0: that may point to a different worksheet.
    try:
        worksheet = sheet.worksheet("High Prio - RC")
    except Exception as exc:
        available_tabs = ", ".join(ws.title for ws in sheet.worksheets())
        raise ValueError(
            "Could not find the required delivery tab 'High Prio - RC'. "
            f"Available tabs: {available_tabs}"
        ) from exc

    values = worksheet.get_all_values()
    if not values:
        empty_df = pd.DataFrame()
        empty_df.attrs["worksheet_title"] = worksheet.title
        empty_df.attrs["spreadsheet_title"] = sheet.title
        return empty_df

    # get_all_records() fails when the sheet has blank headers or duplicate
    # empty strings. Build the DataFrame directly and ignore blank-header columns.
    headers = [str(value).strip() for value in values[0]]
    keep_indices = [i for i, header in enumerate(headers) if header]
    clean_headers = []
    seen = {}
    for i in keep_indices:
        header = headers[i]
        seen[header] = seen.get(header, 0) + 1
        clean_headers.append(header if seen[header] == 1 else f"{header}_{seen[header]}")

    rows = []
    for row in values[1:]:
        padded = row + [""] * max(0, len(headers) - len(row))
        rows.append([padded[i] for i in keep_indices])
    result = pd.DataFrame(rows, columns=clean_headers)
    result.attrs["worksheet_title"] = worksheet.title
    result.attrs["spreadsheet_title"] = sheet.title
    return result


def summarize_pccg_deliveries(delivery_df):
    """Count delivery records by Delivered on date after Status and Completed By filters."""
    if delivery_df is None or delivery_df.empty:
        return pd.DataFrame(columns=["_delivery_date", "Delivered SKUs"])

    date_col = find_column(delivery_df, ["Delivered on"])
    completed_by_col = find_column(delivery_df, ["Completed By"])
    status_col = find_column(delivery_df, ["Status"])
    priority_col = find_column(delivery_df, ["Priority"])

    required = {
        "Delivered on": date_col,
        "Completed By": completed_by_col,
        "Status": status_col,
    }
    missing = [name for name, col in required.items() if col is None]
    if missing:
        raise ValueError("PCCG delivery sheet is missing required columns: " + ", ".join(missing))

    work = delivery_df.copy()
    year_col = find_column(work, ["Year"])
    delivery_dates = parse_pccg_delivery_dates(work[date_col], work[year_col] if year_col else None).dt.normalize()
    completed_by = work[completed_by_col].fillna("").astype(str).str.strip().str.casefold()
    statuses = work[status_col].fillna("").astype(str).str.strip().str.casefold()

    # Count only rows where both conditions match on that same row.
    valid = completed_by.eq("vserve") & statuses.eq("delivered") & delivery_dates.notna()
    work = work.loc[valid].copy()
    work["_delivery_date"] = delivery_dates.loc[valid]

    if work.empty:
        return pd.DataFrame(columns=["_delivery_date", "Delivered SKUs"])

    # Each qualifying row is one delivery. Repeated dates therefore count multiple times.
    totals = work.groupby("_delivery_date").size().rename("Delivered SKUs").reset_index()
    if priority_col is not None:
        raw_priority = work[priority_col].fillna("Unspecified").astype(str).str.strip()
        normalized_priority = raw_priority.str.casefold().str.replace(r"[_-]+", " ", regex=True).str.replace(r"\s+", " ", regex=True).str.strip()

        # Map source variations to the three dashboard groups while retaining any
        # other priority labels in the underlying summary for accurate total counts.
        priority_aliases = {
            "urgent": "Urgent",
            "high": "High Priority",
            "high priority": "High Priority",
            "high prio": "High Priority",
            "standard": "Standard",
        }
        # Handle source labels that contain extra descriptors, punctuation, or suffixes.
        mapped_priority = normalized_priority.map(priority_aliases)
        mapped_priority = mapped_priority.mask(normalized_priority.str.contains(r"\burgent\b", regex=True), "Urgent")
        mapped_priority = mapped_priority.mask(normalized_priority.str.contains(r"\bhigh\b", regex=True), "High Priority")
        mapped_priority = mapped_priority.mask(normalized_priority.str.contains(r"\bstandard\b", regex=True), "Standard")
        work["_priority"] = mapped_priority.fillna(
            raw_priority.where(raw_priority.ne(""), "Unspecified")
        )
        priority_counts = (
            work.groupby(["_delivery_date", "_priority"]).size()
            .unstack(fill_value=0)
            .add_prefix("Priority: ")
            .reset_index()
        )
        return totals.merge(priority_counts, on="_delivery_date", how="left")
    return totals



def summarize_pccg_volume_in_hand(delivery_df, first_sheet_row=12413):
    """Count pending PCCG SKUs from worksheet row 12413 onward, grouped by priority."""
    empty = {"total": 0, "Urgent": 0, "High Priority": 0, "Standard": 0}
    if delivery_df is None or delivery_df.empty:
        return empty

    # DataFrame row 0 represents worksheet row 2 because row 1 contains headers.
    first_data_index = max(0, int(first_sheet_row) - 2)
    work = delivery_df.iloc[first_data_index:].copy()
    sku_col = find_column(work, ["Product Model (SKU)"])
    completed_by_col = find_column(work, ["Completed By"])
    status_col = find_column(work, ["Status"])
    priority_col = find_column(work, ["Priority"])
    if sku_col is None or completed_by_col is None or status_col is None:
        raise ValueError("PCCG delivery sheet must contain 'Product Model (SKU)', 'Completed By', and 'Status' columns.")

    sku = work[sku_col].fillna("").astype(str).str.strip()
    completed_by = work[completed_by_col].fillna("").astype(str).str.strip().str.casefold()
    status = work[status_col].fillna("").astype(str).str.strip().str.casefold()
    valid = (
        sku.ne("")
        & (completed_by.eq("") | completed_by.eq("vserve"))
        & (status.eq("") | status.eq("in progress"))
    )
    pending = work.loc[valid].copy()
    result = dict(empty)
    result["total"] = int(len(pending))

    if priority_col is not None and not pending.empty:
        raw_priority = pending[priority_col].fillna("").astype(str).str.strip()
        normalized = (
            raw_priority.str.casefold()
            .str.replace(r"[_-]+", " ", regex=True)
            .str.replace(r"\s+", " ", regex=True)
            .str.strip()
        )
        urgent = normalized.str.contains(r"\burgent\b", regex=True)
        high = normalized.str.contains(r"\bhigh\b", regex=True)
        standard = normalized.str.contains(r"\bstandard\b", regex=True)
        result["Urgent"] = int(urgent.sum())
        result["High Priority"] = int((~urgent & high).sum())
        result["Standard"] = int((~urgent & ~high & standard).sum())
    return result


def get_last_week_data(df, date_col):
    dates = parse_date_series(df[date_col])
    today = pd.Timestamp.today().normalize()
    this_monday = today - pd.Timedelta(days=today.weekday())
    previous_monday = this_monday - pd.Timedelta(days=7)
    mask = (dates >= previous_monday) & (dates < this_monday)
    result = df.loc[mask].copy()
    note = (
        f"Previous calendar week: {previous_monday:%d %b %Y} to "
        f"{this_monday - pd.Timedelta(days=1):%d %b %Y}."
    )
    return result, note


def build_productivity_chart(df, alert_threshold=90):
    """Plot daily New Listings and Listing Updates with both counts in each hover tooltip."""
    date_col = find_column(df, ["Date", "Work Date", "Log Date"])
    new_col = find_column(df, ["New Listings", "New Listing"])
    update_col = find_column(df, ["Listing Update"])
    if not date_col or (not new_col and not update_col):
        st.warning("Activity chart needs a date column and at least one listing activity column.")
        return

    chart_df = df.copy()
    chart_df["_date"] = parse_date_series(chart_df[date_col]).dt.normalize()
    chart_df["_new"] = parse_count(chart_df[new_col]).fillna(0) if new_col else 0
    chart_df["_updates"] = parse_count(chart_df[update_col]).fillna(0) if update_col else 0
    chart_df = chart_df.dropna(subset=["_date"])
    if chart_df.empty:
        st.info("No dated activity records are available for this period.")
        return

    # Aggregate by date so the hover values represent all activity on that date.
    daily = chart_df.groupby("_date", as_index=False)[["_new", "_updates"]].sum()
    daily = daily.sort_values("_date")
    hover_data = daily[["_new", "_updates"]].to_numpy()

    fig = px.line(
        daily, x="_date", y="_new", markers=True,
        custom_data=["_new", "_updates"],
        labels={"_date": "Date", "_new": "New Listings"},
    )
    fig.update_traces(
        name="New Listings",
        hovertemplate=(
            "<b>Date: %{x|%d %b %Y}</b><br>"
            "New Listings: %{customdata[0]:,.0f}<br>"
            "Listing Updates: %{customdata[1]:,.0f}<extra></extra>"
        ),
    )
    fig.add_scatter(
        x=daily["_date"], y=daily["_updates"], mode="lines+markers",
        name="Listing Updates",
        customdata=hover_data,
        hovertemplate=(
            "<b>Date: %{x|%d %b %Y}</b><br>"
            "New Listings: %{customdata[0]:,.0f}<br>"
            "Listing Updates: %{customdata[1]:,.0f}<extra></extra>"
        ),
    )
    fig.update_layout(
        xaxis_title="Date", yaxis_title="Number of listings",
        hovermode="closest", legend_title="Activity",
        margin=dict(l=20, r=20, t=20, b=20),
    )
    st.plotly_chart(fig, use_container_width=True)

def build_daily_alerts(df, threshold=90):
    if df.empty or "Productivity (%)" not in df.columns:
        return pd.DataFrame()
    numeric = parse_productivity(df["Productivity (%)"])
    alerts = df.loc[numeric.notna() & (numeric < threshold)].copy()
    if not alerts.empty:
        alerts["Productivity (%)"] = numeric.loc[alerts.index].round(2)
    return alerts



def normalize_uno_clean_tasks(df):
    """Expand compound Uno Clean task/count cells into one record per task."""
    if df is None or df.empty:
        return pd.DataFrame(), pd.DataFrame()

    task_col = find_column(df, ["Task"])
    count_col = find_column(df, ["SKUs/Count", "SKUs Count", "Count"])
    if task_col is None or count_col is None:
        return pd.DataFrame(), pd.DataFrame([{
            "Issue": "Required Task or SKUs/Count column is missing",
            "Source Rows": len(df),
            "Task Values": "",
            "Count Values": "",
        }])

    normalized_rows = []
    review_rows = []

    for source_index, source_row in df.iterrows():
        raw_tasks = "" if pd.isna(source_row[task_col]) else str(source_row[task_col]).strip()
        raw_counts = "" if pd.isna(source_row[count_col]) else str(source_row[count_col]).strip()

        if not raw_tasks and not raw_counts:
            continue

        tasks = [part.strip() for part in raw_tasks.split("+") if part.strip()]
        count_parts = [part.strip() for part in raw_counts.split("+") if part.strip()]

        parsed_counts = []
        invalid_count = False
        for part in count_parts:
            numeric = pd.to_numeric(part.replace(",", ""), errors="coerce")
            if pd.isna(numeric):
                invalid_count = True
                break
            parsed_counts.append(float(numeric))

        if not tasks or invalid_count or len(tasks) != len(parsed_counts):
            review_rows.append({
                "Source Row": source_index + 2,
                "Issue": (
                    "Task/count component mismatch"
                    if not invalid_count
                    else "A count component is not numeric"
                ),
                "Task Values": raw_tasks,
                "Count Values": raw_counts,
                "Task Components": len(tasks),
                "Count Components": len(count_parts),
            })
            continue

        for task_name, completed_count in zip(tasks, parsed_counts):
            record = source_row.to_dict()
            record["Individual Task"] = task_name
            record["Completed Count"] = completed_count
            record["Source Row"] = source_index + 2
            normalized_rows.append(record)

    return pd.DataFrame(normalized_rows), pd.DataFrame(review_rows)


def render_uno_clean_dashboard(df):
    """Show normalized task-level production without multiplying source hours."""
    st.markdown("### 📋 Uno Clean · Task-Level Production")
    st.caption(
        "Compound Task and SKUs/Count entries are split positionally into individual task records. "
        "Production hours remain at the original source-entry level."
    )

    if df.empty:
        st.info("No tracker records match the selected date filters.")
        return

    normalized, review = normalize_uno_clean_tasks(df)

    if normalized.empty and review.empty:
        st.info("No task/count entries were available to normalize in this period.")
        return

    if not normalized.empty:
        task_summary = (
            normalized.groupby("Individual Task", as_index=False)["Completed Count"]
            .sum()
            .sort_values("Completed Count", ascending=False)
        )
        total_completions = float(normalized["Completed Count"].sum())
        kpi1, kpi2 = st.columns(2)
        kpi1.metric("Task Completions", f"{total_completions:,.0f}")
        kpi2.metric("Normalized Task Records", f"{len(normalized):,}")

        st.markdown("#### Task Breakdown")
        st.dataframe(task_summary, use_container_width=True, hide_index=True)

        brand_col = find_column(normalized, ["Brand"])
        if brand_col is not None:
            brand_summary = (
                normalized.groupby([brand_col, "Individual Task"], as_index=False)["Completed Count"]
                .sum()
                .sort_values([brand_col, "Completed Count"], ascending=[True, False])
            )
            st.markdown("#### Brand-wise Task Breakdown")
            st.dataframe(brand_summary, use_container_width=True, hide_index=True)

        preferred_columns = [
            find_column(normalized, ["Date"]),
            find_column(normalized, ["Agent"]),
            brand_col,
            "Individual Task",
            "Completed Count",
            find_column(normalized, ["Prod. HRS", "Production Hours"]),
            find_column(normalized, ["Remarks"]),
            "Source Row",
        ]
        detail_columns = list(dict.fromkeys(col for col in preferred_columns if col))
        detail_df = normalized[detail_columns].copy()
        st.markdown("#### Individual Task Records")
        st.dataframe(detail_df, use_container_width=True, hide_index=True)

        st.download_button(
            "Download normalized Uno Clean task data as CSV",
            data=normalized.to_csv(index=False).encode("utf-8"),
            file_name="uno_clean_normalized_tasks.csv",
            mime="text/csv",
            key="uno_clean_normalized_download",
        )

        st.caption(
            "Task Completions are the sum of the task-level counts. They are not necessarily unique SKUs, "
            "because the same product may be processed through more than one task."
        )

    if not review.empty:
        st.warning(
            f"{len(review):,} source row(s) could not be split safely because task and count components "
            "did not match or a count was not numeric. These rows have been excluded from task totals."
        )
        st.markdown("#### Rows Requiring Review")
        st.dataframe(review, use_container_width=True, hide_index=True)
        st.download_button(
            "Download rows requiring review as CSV",
            data=review.to_csv(index=False).encode("utf-8"),
            file_name="uno_clean_rows_requiring_review.csv",
            mime="text/csv",
            key="uno_clean_review_download",
        )

    with st.expander("View original source tracker rows"):
        st.dataframe(df, use_container_width=True, hide_index=True)
        st.download_button(
            "Download original Uno Clean tracker data as CSV",
            data=df.to_csv(index=False).encode("utf-8"),
            file_name="uno_clean_daily_tracker.csv",
            mime="text/csv",
            key="uno_clean_source_download",
        )

def render_our_shopee_dashboard(df):
    """Render file-based production tracking, ageing alerts, and period summaries."""
    st.markdown("### Our Shopee · File Delivery Dashboard")
    st.caption("Track input files, production deadlines, delivered volumes, and ageing work in progress.")

    if df.empty:
        st.warning("The Our Shopee tracker returned no records. Check the worksheet and service-account access.")
        return

    def get_col(candidates):
        return find_column(df, candidates)

    aliases = {
        "supplier": ["Supplier Name", "Supplier"],
        "file": ["Client File Name", "Client Filename", "File Name", "Client File"],
        "received": ["Input Received Date", "Received Date", "Input Date"],
        "input_skus": ["Input SKU Count", "Input SKUs", "SKU Count", "Received SKU Count"],
        "start": ["Production Start Date", "Production Started Date", "Start Date"],
        "delivery": ["Delivery Date", "Delivered Date", "Date Delivered"],
        "delivered_skus": ["Delivered SKU Count", "Delivered SKUs", "SKU Delivered", "Output SKU Count"],
        "remarks": ["Remarks", "Remark", "Comments", "Notes"],
    }
    cols = {key: get_col(options) for key, options in aliases.items()}
    required = ["file", "received", "input_skus", "start", "delivered_skus"]
    missing = [aliases[key][0] for key in required if cols[key] is None]
    if missing:
        st.error("Some required columns could not be identified: " + ", ".join(missing))
        st.write("Columns found in the tracker:", list(df.columns))
        st.info("Rename the columns to match the requested labels, or share the exact header names so the mapping can be adjusted.")
        st.dataframe(df, use_container_width=True, hide_index=True)
        return

    work = pd.DataFrame(index=df.index)
    for key, col in cols.items():
        work[key] = df[col] if col is not None else ""
    for key in ["received", "start", "delivery"]:
        work[key] = pd.to_datetime(work[key], errors="coerce", dayfirst=True)
    for key in ["input_skus", "delivered_skus"]:
        work[key] = pd.to_numeric(
            work[key].astype(str).str.replace(",", "", regex=False).str.strip(),
            errors="coerce"
        ).fillna(0)
    work["file"] = work["file"].fillna("").astype(str).str.strip()
    work["supplier"] = work["supplier"].fillna("").astype(str).str.strip()
    work["remarks"] = work["remarks"].fillna("").astype(str)
    work["remaining_skus"] = (work["input_skus"] - work["delivered_skus"]).clip(lower=0)
    work["target_days"] = (work["input_skus"] / 100).apply(lambda value: int(value) if value == int(value) else int(value) + 1)
    # The delivery clock starts from Production Start Date, not Input Received Date.
    work["due_date"] = work["start"] + pd.to_timedelta(work["target_days"], unit="D")
    today = pd.Timestamp.now(tz="Asia/Kolkata").tz_localize(None).normalize()

    def status_for(row):
        # A recorded delivery date means the file has been delivered/closed,
        # even when the delivered SKU count is lower because of duplicates or paused SKUs.
        if pd.notna(row["delivery"]):
            return "Delivered (delivery recorded)"
        if row["input_skus"] > 0 and row["delivered_skus"] >= row["input_skus"]:
            return "Delivered"
        if pd.isna(row["start"]):
            return "Awaiting production start"
        if pd.notna(row["due_date"]) and row["due_date"] < today:
            return "Overdue"
        return "In progress"

    work["Status"] = work.apply(status_for, axis=1)
    work["Days Until Due"] = work["due_date"].apply(
        lambda value: (value - today).days if pd.notna(value) else pd.NA
    )
    work["due_date_display"] = work["due_date"].dt.strftime("%d %b %Y").fillna("—")
    # Our Shopee reporting weeks are month-based. Week 1 starts on the 1st.
    # If the month starts Friday-Sunday, Week 1 includes the short opening
    # weekend and the following full Monday-Sunday week.
    def month_week_number(value):
        if pd.isna(value):
            return pd.NA
        month_start = pd.Timestamp(value.year, value.month, 1)
        weekday = month_start.weekday()  # Monday=0 ... Sunday=6
        days_to_sunday = (6 - weekday) % 7
        if weekday >= 4:
            first_week_end = month_start + pd.Timedelta(days=days_to_sunday + 7)
        else:
            first_week_end = month_start + pd.Timedelta(days=days_to_sunday)
        date_value = pd.Timestamp(value).normalize()
        if date_value <= first_week_end:
            return 1
        return 2 + int((date_value - (first_week_end + pd.Timedelta(days=1))).days // 7)

    work["received_week_number"] = work["received"].apply(month_week_number)
    work["delivered_week_number"] = work["delivery"].apply(month_week_number)
    work["received_month"] = work["received"].dt.strftime("%Y-%m").fillna("")
    work["delivered_month"] = work["delivery"].dt.strftime("%Y-%m").fillna("")

    total_inputs = int(work["input_skus"].sum())
    total_delivered = int(work["delivered_skus"].sum())
    overdue = work[work["Status"] == "Overdue"]
    open_work = work[work["Status"].isin(["Overdue", "In progress", "Awaiting production start"])]

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Input Files", int((work["file"] != "").sum()))
    k2.metric("Input SKU Volume", f"{total_inputs:,}")
    k3.metric("Delivered SKU Volume", f"{total_delivered:,}")
    k4.metric("Overdue Files", len(overdue))

    st.markdown("#### 🔔 Delivery Alerts")
    if not overdue.empty:
        st.warning(f"{len(overdue)} file(s) are past their target delivery date and are not fully delivered.")
        alert_view = overdue[["supplier", "file", "input_skus", "delivered_skus", "remaining_skus", "start", "due_date_display", "remarks"]].copy()
        for sku_col in ["input_skus", "delivered_skus", "remaining_skus"]:
            alert_view[sku_col] = alert_view[sku_col].fillna(0).astype(int)
        alert_view["start"] = pd.to_datetime(alert_view["start"], errors="coerce").dt.strftime("%d %b %Y").fillna("")
        alert_view.columns = ["Supplier Name", "Client File Name", "Input SKU Count", "Delivered SKU Count", "Remaining SKUs", "Production Start Date", "Target Delivery Date", "Remarks"]
        st.dataframe(
            alert_view.style.map(
                lambda _: "background-color: #FDE2E2; color: #991B1B; font-weight: bold;"
            , subset=["Client File Name"]),
            use_container_width=True, hide_index=True
        )
    else:
        st.success("No overdue files based on the current tracker data.")
    st.markdown("#### 📊 Inputs & Deliveries")
    st.caption("Filter by year, month, and week. Week 1 starts on the 1st; when a month starts Friday-Sunday, Week 1 closes on the Sunday of the following week. Subsequent weeks run Monday-Sunday.")

    year_values = sorted(
        set(work["received"].dropna().dt.year.astype(int).tolist())
        | set(work["delivery"].dropna().dt.year.astype(int).tolist()),
        reverse=True,
    )
    f1, f2, f3 = st.columns(3)
    selected_year = f1.selectbox("Year", ["All"] + year_values, index=0, key="os_summary_year")
    month_options = ["All"] + [f"{m:02d} - {pd.Timestamp(2000, m, 1):%B}" for m in range(1, 13)]
    selected_month = f2.selectbox("Month", month_options, index=0, key="os_summary_month")
    period_type = st.radio("Summary view", ["Monthly", "Weekly"], horizontal=True, key="os_summary_period_type")

    selected_work = work.copy()
    if selected_year != "All":
        selected_work = selected_work[
            selected_work["received"].dt.year.eq(selected_year)
            | selected_work["delivery"].dt.year.eq(selected_year)
        ]
    if selected_month != "All":
        month_number = int(selected_month[:2])
        selected_work = selected_work[
            selected_work["received"].dt.month.eq(month_number)
            | selected_work["delivery"].dt.month.eq(month_number)
        ]

    if period_type == "Weekly":
        # Keep the week selector scoped to the selected year/month.
        week_values = set()
        for date_col, number_col in [
            ("received", "received_week_number"),
            ("delivery", "delivered_week_number"),
        ]:
            valid_rows = selected_work[selected_work[date_col].notna()]
            for _, row in valid_rows.iterrows():
                month_label = row[date_col].strftime("%B")
                week_label = f"Week {int(row[number_col])}"
                label = week_label if selected_month != "All" else f"{month_label} - {week_label}"
                week_values.add((row[date_col].year, row[date_col].month, int(row[number_col]), label))
        week_options = ["All"] + [item[3] for item in sorted(week_values, key=lambda x: (x[0], x[1], x[2]))]
        selected_week = f3.selectbox("Week", week_options, index=0, key="os_summary_week")
        if selected_week != "All":
            selected_keys = {
                (year, month, week)
                for year, month, week, label in week_values if label == selected_week
            }
            received_mask = selected_work.apply(
                lambda row: pd.notna(row["received"]) and
                (row["received"].year, row["received"].month, int(row["received_week_number"])) in selected_keys,
                axis=1,
            )
            delivered_mask = selected_work.apply(
                lambda row: pd.notna(row["delivery"]) and
                (row["delivery"].year, row["delivery"].month, int(row["delivered_week_number"])) in selected_keys,
                axis=1,
            )
            selected_work = selected_work[received_mask | delivered_mask]

        summary_rows = []
        group_keys = set()
        for date_col, number_col in [
            ("received", "received_week_number"),
            ("delivery", "delivered_week_number"),
        ]:
            for _, row in selected_work[selected_work[date_col].notna()].iterrows():
                group_keys.add((row[date_col].year, row[date_col].month, int(row[number_col])))
        for year, month, week_number in sorted(group_keys):
            inputs = selected_work[
                selected_work["received"].notna()
                & selected_work["received"].apply(lambda d: d.year == year and d.month == month)
                & selected_work["received_week_number"].eq(week_number)
            ]
            outputs = selected_work[
                selected_work["delivery"].notna()
                & selected_work["delivery"].apply(lambda d: d.year == year and d.month == month)
                & selected_work["delivered_week_number"].eq(week_number)
            ]
            month_name = pd.Timestamp(year, month, 1).strftime("%B")
            row_label = f"Week {week_number}" if selected_month != "All" else f"{month_name} - Week {week_number}"
            summary_rows.append({
                "Week": row_label,
                "Input Files": int((inputs["file"] != "").sum()),
                "Input SKU Count": int(inputs["input_skus"].sum()),
                "Delivered Files": int((outputs["delivered_skus"] > 0).sum()),
                "Delivered SKU Count": int(outputs["delivered_skus"].sum()),
                "_sort": (year, month, week_number),
            })
        first_column = "Week"
    else:
        # Monthly view does not display or apply a week selector.
        if "os_summary_week" in st.session_state:
            st.session_state["os_summary_week"] = "All"
        summary_rows = []
        period_keys = sorted(
            set(selected_work["received_month"].loc[selected_work["received_month"] != ""])
            | set(selected_work["delivered_month"].loc[selected_work["delivered_month"] != ""])
        )
        for period in period_keys:
            inputs = selected_work[selected_work["received_month"] == period]
            outputs = selected_work[selected_work["delivered_month"] == period]
            summary_rows.append({
                "Month": pd.to_datetime(period + "-01").strftime("%B %Y"),
                "Input Files": int((inputs["file"] != "").sum()),
                "Input SKU Count": int(inputs["input_skus"].sum()),
                "Delivered Files": int((outputs["delivered_skus"] > 0).sum()),
                "Delivered SKU Count": int(outputs["delivered_skus"].sum()),
                "_sort": period,
            })
        first_column = "Month"

    if summary_rows:
        summary = pd.DataFrame(summary_rows).sort_values("_sort").drop(columns="_sort")
        total_row = {first_column: "TOTAL"}
        total_row.update({
            "Input Files": int(summary["Input Files"].sum()),
            "Input SKU Count": int(summary["Input SKU Count"].sum()),
            "Delivered Files": int(summary["Delivered Files"].sum()),
            "Delivered SKU Count": int(summary["Delivered SKU Count"].sum()),
        })
        st.dataframe(pd.concat([summary, pd.DataFrame([total_row])], ignore_index=True), use_container_width=True, hide_index=True)
    else:
        st.info("No input or delivery records match the selected filters.")

    st.markdown("#### ✨ Monthly Highlights")
    current_month = today.strftime("%Y-%m")
    current_month_work = work[
        (work["delivered_month"] == current_month)
        & work["delivery"].notna()
        & (work["delivered_skus"] > 0)
    ].copy()
    highlight_candidates = current_month_work
    if not highlight_candidates.empty:
        top_delivery = highlight_candidates.sort_values(
            ["delivered_skus", "delivery"], ascending=[False, True]
        ).iloc[0]
        h1, h2 = st.columns(2)
        with h1:
            with st.container(border=True):
                st.caption("🏆 Highest delivery")
                st.markdown(f"**{top_delivery['file'] or 'Unnamed file'}**")
                st.metric("Delivered SKUs", f"{int(top_delivery['delivered_skus']):,}")
                st.caption(pd.Timestamp(top_delivery["delivery"]).strftime("%d %b %Y"))
        highlight_candidates["delivery_days"] = (
            highlight_candidates["delivery"].dt.normalize()
            - highlight_candidates["start"].dt.normalize()
        ).dt.days
        quickest_candidates = highlight_candidates[
            highlight_candidates["start"].notna()
            & highlight_candidates["delivery"].notna()
            & (highlight_candidates["delivery_days"] >= 0)
        ].copy()
        if not quickest_candidates.empty:
            quickest = quickest_candidates.sort_values(
                ["delivery_days", "delivery", "delivered_skus"],
                ascending=[True, True, False],
            ).iloc[0]
            with h2:
                with st.container(border=True):
                    st.caption("⚡ Quickest delivery")
                    st.markdown(f"**{quickest['file'] or 'Unnamed file'}**")
                    duration = int(quickest["delivery_days"])
                    st.metric("Turnaround", "Same day" if duration == 0 else f"{duration} day(s)")
                    st.caption(
                        f"Started {quickest['start']:%d %b %Y} · Delivered {quickest['delivery']:%d %b %Y}"
                    )
        else:
            with h2:
                with st.container(border=True):
                    st.caption("⚡ Quickest delivery")
                    st.info("No valid production start and delivery date pairs are available yet.")
    else:
        st.info("Monthly highlights will appear once files have delivery dates and delivered SKU counts.")

    # Keep open files as compact individual file cards at the bottom of the page.
    st.markdown("#### 📂 View All Open Files")
    if not open_work.empty:
        st.caption(f"{len(open_work)} file(s) are still in progress or awaiting a production start.")
        for _, row in open_work.sort_values(["due_date", "received"], na_position="last").iterrows():
            with st.container(border=True):
                title = str(row["file"]).strip() or "Unnamed client file"
                st.markdown(f"**{title}**")
                card1, card2 = st.columns(2)
                card1.caption("Input Received Date")
                card1.write(row["received"].strftime("%d %b %Y") if pd.notna(row["received"]) else "—")
                card2.caption("SKUs · Input / Delivered")
                card2.write(f"{int(row['input_skus']):,} / {int(row['delivered_skus']):,}")
                st.caption("Remarks")
                remarks = str(row["remarks"]).strip()
                st.write(remarks if remarks else "No remarks")
    else:
        st.success("No open files at the moment.")


# ============================================================
# SIDEBAR, PROJECT DIRECTORY AND NOTIFICATION SETTINGS
# ============================================================


st.sidebar.title("⚡ Agent Pulse")
st.sidebar.caption("TRACKER OPERATIONS INTELLIGENCE")

PROJECT_LOGOS = {
    "Superbreakers": "assets/project_icons/superbreakers.webp",
    "Our Shopee": "assets/project_icons/our_shopee.webp",
    "PCCG": "assets/project_icons/pccg.webp",
    "Uno Clean": "assets/project_icons/uno_clean.webp",
}

# Initialize the active project before rendering sidebar buttons so the default
# project receives the same selected styling on the very first app load.
if "selected_project" not in st.session_state or st.session_state["selected_project"] not in PROJECT_SHEETS:
    st.session_state["selected_project"] = list(PROJECT_SHEETS.keys())[0]

def set_selected_project(project_name):
    """Update selection before Streamlit reruns so styling matches the chosen project."""
    st.session_state["selected_project"] = project_name


with st.sidebar.expander("🗂️  Project Directory", expanded=True):
    for project_name in PROJECT_NAMES:
        icon_col, project_col = st.columns([0.24, 0.76], vertical_alignment="center")
        logo_path = PROJECT_LOGOS.get(project_name)

        if logo_path:
            # Resolve project icons relative to app.py, not the process working
            # directory. Streamlit Cloud can launch the app from a different
            # working directory, which otherwise makes valid assets appear missing.
            absolute_logo_path = Path(__file__).resolve().parent / logo_path
            try:
                if absolute_logo_path.is_file():
                    icon_col.image(str(absolute_logo_path), width=44)
                else:
                    icon_col.markdown("🟢" if project_name in PROJECT_SHEETS else "⚪")
            except Exception:
                icon_col.markdown("🟢" if project_name in PROJECT_SHEETS else "⚪")
        else:
            icon_col.markdown("🟢" if project_name in PROJECT_SHEETS else "⚪")

        if project_name in PROJECT_SHEETS:
            project_col.button(
                project_name,
                key=f"project_pick_{project_name}",
                use_container_width=True,
                type="primary" if st.session_state.get("selected_project") == project_name else "secondary",
                on_click=set_selected_project,
                args=(project_name,),
            )
        else:
            project_col.markdown(f"**{project_name}**")
            project_col.caption("Tracker connection pending")

selected_project = st.session_state["selected_project"]
sheet_url = PROJECT_SHEETS[selected_project]

df_raw = pd.DataFrame()
sheet_error = None
try:
    df_raw = fetch_sheet_safely(sheet_url)
except Exception as exc:
    sheet_error = f"{type(exc).__name__}: {exc}"

pccg_delivery_df = pd.DataFrame()
pccg_delivery_error = None
if selected_project == "PCCG":
    try:
        pccg_delivery_df = fetch_pccg_delivery_safely(PCCG_DELIVERY_SHEET_URL)
    except Exception as exc:
        pccg_delivery_error = f"{type(exc).__name__}: {exc}"

# Safe default used by AI chat and tracker analysis before dashboard filters render.
df_filtered = df_raw.copy()


# Keep general dashboard spacing and component styling without the AI hero/chat.



# ============================================================
# PRODUCTIVITY CALCULATION
# ============================================================

calculation_ok = False
calculation_note = ""
if not df_filtered.empty and selected_project not in ("Our Shopee", "PCCG", "Uno Clean"):
    df_filtered, calculation_ok, calculation_note = calculate_productivity(df_filtered)
    if not calculation_ok:
        st.warning(calculation_note)


# ============================================================
# NOTIFICATION CENTER
# ============================================================

st.markdown(f"""<div style="padding: 0 0 .5rem 0;"><div style="font-size:.78rem;font-weight:750;letter-spacing:.12em;text-transform:uppercase;color:#3977ED;">AGENT PULSE · PROJECT OVERVIEW</div><div style="font-size:2rem;font-weight:800;letter-spacing:-.04em;color:#20264B;margin-top:.15rem;">{selected_project}</div><div style="font-size:.95rem;color:#68718A;">Operational performance, delivery status, and team productivity</div></div>""", unsafe_allow_html=True)
st.markdown("### 👀 At a Glance")

# Keep the current-month New Listings count in the Notification Center.
dashboard_date_col = find_column(df_raw, ["Date", "Work Date", "Log Date"])
all_dates = parse_date_series(df_raw[dashboard_date_col]) if dashboard_date_col else pd.Series(pd.NaT, index=df_raw.index)
month_start_now = pd.Timestamp.now(tz="Asia/Kolkata").tz_localize(None).normalize().replace(day=1)
next_month_start_now = month_start_now + pd.offsets.MonthBegin(1)
current_month_df = df_raw.loc[(all_dates >= month_start_now) & (all_dates < next_month_start_now)]
current_month_new_col = find_column(current_month_df, ["New Listings", "New Listing"])
current_month_new = parse_count(current_month_df[current_month_new_col]).sum() if current_month_new_col else 0
if selected_project not in ("Our Shopee", "Uno Clean"):
    st.caption(f"New Listings Done This Month: {current_month_new:,.0f}")

# PCCG pending volume is sourced from delivery-sheet rows 12413 onward.
if selected_project == "PCCG":
    try:
        volume_in_hand = summarize_pccg_volume_in_hand(pccg_delivery_df)
        st.markdown("#### 📦 Volume in Hand · PCCG")
        hand1, hand2, hand3, hand4 = st.columns(4)
        hand1.metric("Volume in Hand", f"{volume_in_hand['total']:,}")
        hand2.metric("🔴 Urgent", f"{volume_in_hand['Urgent']:,}")
        hand3.metric("🟣 High Priority", f"{volume_in_hand['High Priority']:,}")
        hand4.metric("🔵 Standard", f"{volume_in_hand['Standard']:,}")
    except Exception as exc:
        st.warning(f"PCCG volume in hand could not be calculated: {type(exc).__name__}: {exc}")

threshold = PRODUCTIVITY_ALERT_THRESHOLDS.get(selected_project)
if not df_raw.empty and threshold is not None:
    notification_df = df_raw.copy()
    notification_df, notification_calculation_ok, _ = calculate_productivity(notification_df)
    notification_date_col = find_column(notification_df, ["Date", "Work Date", "Log Date"])
    if selected_project == "Superbreakers" and notification_date_col:
        notification_dates = parse_date_series(notification_df[notification_date_col])
        now_local = pd.Timestamp.now(tz="Asia/Kolkata").tz_localize(None).normalize()
        month_start = now_local.replace(day=1)
        next_month_start = month_start + pd.offsets.MonthBegin(1)
        notification_df = notification_df.loc[
            (notification_dates >= month_start) & (notification_dates < next_month_start)
        ].copy()
    if not notification_calculation_ok:
        st.info("Productivity alerts are unavailable until the required source columns are found.")
    else:
        current_prod = parse_productivity(notification_df["Productivity (%)"])
        low_prod_rows = notification_df.loc[current_prod.notna() & (current_prod < threshold)].copy()
        if low_prod_rows.empty:
            if selected_project == "Superbreakers":
                st.success(f"All clear — no productivity entries below {threshold}% for {datetime.datetime.now().strftime('%B %Y')}.")
            else:
                st.success(f"All clear — no productivity entries below {threshold}% in the currently filtered {selected_project} data.")
        else:
            period_note = f" for {datetime.datetime.now().strftime('%B %Y')}" if selected_project == "Superbreakers" else f" for {selected_project}"
            st.warning(f"{len(low_prod_rows)} productivity alert(s): entries below {threshold}%{period_note}.")
            show_cols = [c for c in [
                find_column(low_prod_rows, ["Date", "Work Date", "Log Date"]),
                find_column(low_prod_rows, ["Name", "Agent Name", "Employee Name", "Team Member"]),
                find_column(low_prod_rows, ["New Listings", "New Listing"]),
                find_column(low_prod_rows, ["Listing Update"]), find_hours_column(low_prod_rows), "Productivity (%)"
            ] if c and c in low_prod_rows.columns]
            st.dataframe(style_productivity_table(low_prod_rows[show_cols]), use_container_width=True, hide_index=True)
elif threshold is None and selected_project not in ("Our Shopee", "Uno Clean"):
    st.info("Productivity alerts for this project will be configured when its tracker rules are provided.")
else:
    st.info("Load tracker data to see project notifications.")

# Render the Our Shopee dashboard below the Notification Center.
if selected_project == "Our Shopee":
    if sheet_error:
        st.error(f"Google Sheets connection error: {sheet_error}")
    render_our_shopee_dashboard(df_raw)


if selected_project != "Our Shopee":
    # ============================================================
    # DASHBOARD FILTERS
    # ============================================================

    st.markdown("### 🎛️ Dashboard Filters")
    if selected_project == "PCCG":
        report_type = st.radio(
            "Report Type", ["Monthly Report", "Weekly Report"],
            index=0, horizontal=True, key="pccg_report_type",
        )
    else:
        report_type = st.selectbox("Report Type", ["Monthly Report", "Weekly Report"], index=0, key="dashboard_report_type")
    if sheet_error:
        st.error(f"Google Sheets error: {sheet_error}")

    # Uno Clean must use the first, primary Date column from Daily Tracker.
    # The source contains duplicate Date headers in its extra columns; never
    # allow a later duplicate to shadow the actual production date.
    if selected_project == "Uno Clean" and not df_raw.empty:
        date_candidates = [
            col for col in df_raw.columns
            if normalize_column_name(col) in {"date", "workdate", "logdate"}
        ]
        date_col = date_candidates[0] if date_candidates else None
    else:
        date_col = find_column(df_raw, ["Date", "Work Date", "Log Date"])

    if not df_raw.empty and date_col:
        filter_dates = parse_date_series(df_raw[date_col])
        filter_base = df_raw.copy()
        filter_base["_AP_DATE"] = filter_dates
        today_local = pd.Timestamp.now(tz="Asia/Kolkata").tz_localize(None).normalize()

        # Determine the reporting year exclusively from the parsed Date field.
        # Month and Week are labels only and are never used to infer the year.
        if selected_project == "Uno Clean":
            current_year = today_local.year
            valid_date_mask = filter_base["_AP_DATE"].notna()
            year_mask = valid_date_mask & (filter_base["_AP_DATE"].dt.year == current_year)
            filter_base = filter_base.loc[year_mask].copy()
            st.caption(
                f"Uno Clean: {int(valid_date_mask.sum()):,} records have readable dates; "
                f"{len(filter_base):,} records are dated {current_year}. "
                f"Year is determined from the Date column; older and undated records are excluded."
            )

        valid_dates = filter_base["_AP_DATE"].dropna()
        current_monday = today_local - pd.Timedelta(days=today_local.weekday())
        current_sunday_exclusive = current_monday + pd.Timedelta(days=7)

        available_years = sorted(valid_dates.dt.year.unique().tolist())
        years = [str(y) for y in available_years]
        if not years:
            years = [str(today_local.year)]
        default_year = str(today_local.year) if str(today_local.year) in years else years[-1]
        filter_col1, filter_col2, filter_col3 = st.columns(3)
        with filter_col1:
            selected_year = st.selectbox("Year", years, index=years.index(default_year), key="dashboard_year")
        months_for_year = sorted(valid_dates[valid_dates.dt.year == int(selected_year)].dt.month.unique().tolist())
        month_labels = {int(m): pd.Timestamp(year=int(selected_year), month=int(m), day=1).strftime("%B") for m in months_for_year}
        month_options = ["All"] + [month_labels[m] for m in months_for_year]
        current_month_label = today_local.strftime("%B")
        default_month = current_month_label if int(selected_year) == today_local.year and current_month_label in month_options else "All"
        with filter_col2:
            selected_month = st.selectbox("Month", month_options, index=month_options.index(default_month), key="dashboard_month")

        week_source = filter_base[filter_base["_AP_DATE"].dt.year == int(selected_year)].copy()
        if selected_month != "All":
            selected_month_number = next((m for m, label in month_labels.items() if label == selected_month), None)
            if selected_month_number is not None:
                week_source = week_source[week_source["_AP_DATE"].dt.month == selected_month_number]

        # Week 1 begins on the month's first calendar day and ends on that Sunday.
        # Each following week runs Monday through Sunday, never crossing into another month.
        week_periods = []
        week_lookup = {}
        for month_number in sorted(week_source["_AP_DATE"].dt.month.dropna().unique().tolist()):
            month_dates = week_source.loc[week_source["_AP_DATE"].dt.month == month_number, "_AP_DATE"]
            month_start = pd.Timestamp(year=int(selected_year), month=int(month_number), day=1)
            next_month_start = month_start + pd.offsets.MonthBegin(1)
            first_sunday_exclusive = month_start + pd.Timedelta(days=(6 - month_start.weekday()) % 7 + 1)
            # Generate every calendar week in the month, even if no tracker row exists for a week.
            period_starts = [month_start]
            next_period_start = first_sunday_exclusive
            while next_period_start < next_month_start:
                period_starts.append(next_period_start)
                next_period_start += pd.Timedelta(days=7)
            for week_number, period_start in enumerate(period_starts, start=1):
                period_end = min(
                    first_sunday_exclusive if week_number == 1 else period_start + pd.Timedelta(days=7),
                    next_month_start,
                )
                month_name = month_start.strftime("%B")
                label = f"Week {week_number}" if selected_month != "All" else f"{month_name} - Week {week_number}"
                week_periods.append((label, period_start, period_end, month_number))
                week_lookup[label] = (period_start, period_end)

        # PCCG already records the reporting week in its source sheet. Use that
        # field directly so selecting Week 4 cannot overlap with Week 5 date ranges.
        pccg_week_col = find_column(filter_base, ["Week"]) if selected_project == "PCCG" else None
        if pccg_week_col:
            week_source = filter_base[filter_base["_AP_DATE"].dt.year == int(selected_year)].copy()
            if selected_month != "All":
                week_source = week_source[week_source["_AP_DATE"].dt.month == selected_month_number]
            raw_pccg_week_values = week_source[pccg_week_col].dropna().astype(str).str.strip().unique().tolist()
            def normalize_pccg_week(value):
                # Display PCCG source values consistently, e.g. "Week1" as "Week 1".
                return re.sub(r"(?i)^\\s*week\\s*(\\d+)\\s*$", r"Week \\1", str(value).strip())
            pccg_week_values = sorted(
                {normalize_pccg_week(value) for value in raw_pccg_week_values},
                key=lambda value: (int(re.search(r"(\\d+)", value).group(1)), value.lower())
                if re.search(r"(\\d+)", value) else (10**6, value.lower())
            )
            week_options = ["All"] + pccg_week_values
            week_lookup = {}
        else:
            week_options = ["All"] + [period[0] for period in week_periods]
        current_month_start = today_local.replace(day=1)
        current_first_sunday_exclusive = current_month_start + pd.Timedelta(days=(6 - current_month_start.weekday()) % 7 + 1)
        if today_local < current_first_sunday_exclusive:
            current_period_start = current_month_start
        else:
            current_period_start = today_local - pd.Timedelta(days=today_local.weekday())
        current_week_number = 1 + sum(
            1 for _, start, _, month_number in week_periods
            if month_number == today_local.month and start < current_period_start
        )
        current_week_label = (
            f"Week {current_week_number}" if selected_month != "All"
            else f"{today_local.strftime('%B')} - Week {current_week_number}"
        )
        default_week = current_week_label if current_week_label in week_options else "All"
        show_week_filter = (
            report_type == "Weekly Report"
            if selected_project == "Uno Clean"
            else (selected_project != "PCCG" or report_type == "Weekly Report")
        )
        if show_week_filter:
            with filter_col3:
                selected_week = st.selectbox("Week", week_options, index=week_options.index(default_week), key="dashboard_week")
        else:
            selected_week = "All"

        date_mask = filter_base["_AP_DATE"].dt.year == int(selected_year)
        if selected_month != "All":
            date_mask &= filter_base["_AP_DATE"].dt.month == selected_month_number
        if report_type == "Weekly Report" and selected_week != "All":
            if selected_project == "PCCG" and pccg_week_col:
                date_mask &= (
                    filter_base[pccg_week_col].astype(str).map(normalize_pccg_week).str.casefold()
                    == selected_week.strip().casefold()
                )
            else:
                selected_week_start, selected_week_end = week_lookup[selected_week]
                date_mask &= (
                    (filter_base["_AP_DATE"] >= selected_week_start)
                    & (filter_base["_AP_DATE"] < selected_week_end)
                )
        df_filtered = filter_base.loc[date_mask].drop(columns=["_AP_DATE"]).copy()
        st.caption("The report type and date filters control both the productivity table and listing chart. Monthly reports use the selected year/month; weekly reports also apply the selected week.")
    elif not df_raw.empty:
        if selected_project == "Uno Clean":
            st.warning("Uno Clean records cannot be included because a valid Date column is required to enforce the current-year-only rule.")
            df_filtered = pd.DataFrame()
        else:
            st.warning("A Date column was not found, so Year / Month / Week filters cannot be applied.")
            df_filtered = df_raw.copy()
    else:
        df_filtered = pd.DataFrame()



    # ============================================================
    # DASHBOARD METRICS, TABLE AND CHART
    # ============================================================

    if selected_project == "PCCG" and not df_filtered.empty:
        dashboard_df = df_filtered.copy()
        production_col = find_column(dashboard_df, ["Production / Image Count"])
        hours_col = find_column(dashboard_df, ["Production Hours PCCG"])
        date_display_col = find_column(dashboard_df, ["Date", "Work Date", "Log Date"])
        missing = [
            label for label, col in [
                ("Production / Image Count", production_col),
                ("Production Hours PCCG", hours_col),
                ("Date", date_display_col),
            ] if col is None
        ]
        if missing:
            st.error("PCCG productivity cannot be calculated. Missing required columns: " + ", ".join(missing))
            st.caption("Columns found: " + ", ".join(str(col) for col in dashboard_df.columns))
            st.dataframe(dashboard_df, use_container_width=True, hide_index=True)
        else:
            production = parse_count(dashboard_df[production_col])
            hours = parse_count(dashboard_df[hours_col])
            valid_hours = hours.gt(0)
            dashboard_df["Productivity (%)"] = (
                production / (hours.where(valid_hours) / 8 * 10) * 100
            ).where(production.notna() & valid_hours).round(2)

            total_volume = production.fillna(0).sum()
            total_hours = hours.fillna(0).sum()
            average_productivity = (
                total_volume / (total_hours / 8 * 10) * 100
                if total_hours > 0 else None
            )

            st.markdown("### 📋 PCCG Productivity Table")
            st.caption("Target: 10 production counts per 8 working hours. Productivity is calculated against actual hours recorded.")
            display_columns = [
                col for col in [
                    find_column(dashboard_df, ["Month"]),
                    find_column(dashboard_df, ["Week"]),
                    date_display_col,
                    production_col,
                    hours_col,
                    "Productivity (%)",
                ] if col
            ]
            table_df = dashboard_df[display_columns].copy()

            # Summary tiles are based on the currently filtered productivity period.
            total_volume_delivered = 0
            priority_totals = {"Urgent": 0, "High Priority": 0, "Standard": 0}

            # Match delivery counts to the exact productivity-table date. Delivery
            # counts are filtered by Delivered on, Completed By=Vserve, and
            # Status=Delivered on the same source row.
            if pccg_delivery_error:
                st.warning(f"PCCG delivery data could not be loaded: {pccg_delivery_error}")
            else:
                try:
                    delivery_summary = summarize_pccg_deliveries(pccg_delivery_df)

                    table_df["_match_date"] = parse_date_series(table_df[date_display_col]).dt.normalize()
                    if not delivery_summary.empty:
                        table_df = table_df.merge(
                            delivery_summary,
                            left_on="_match_date",
                            right_on="_delivery_date",
                            how="left",
                        )
                    else:
                        table_df["Delivered SKUs"] = 0
                    if "Delivered SKUs" not in table_df.columns:
                        table_df["Delivered SKUs"] = 0
                    count_cols = [
                        col for col in table_df.columns
                        if col == "Delivered SKUs" or col.startswith("Priority: ")
                    ]
                    for count_col in count_cols:
                        table_df[count_col] = pd.to_numeric(table_df[count_col], errors="coerce").fillna(0).astype(int)

                    # Keep the combined delivered total on the productivity table,
                    # but calculate priority tiles directly from the source delivery summary
                    # for the currently selected productivity dates.
                    total_volume_delivered = int(table_df["Delivered SKUs"].sum())
                    selected_delivery_dates = set(
                        parse_date_series(table_df[date_display_col]).dt.normalize().dropna()
                    )
                    if not delivery_summary.empty and "_delivery_date" in delivery_summary.columns:
                        period_deliveries = delivery_summary[
                            delivery_summary["_delivery_date"].isin(selected_delivery_dates)
                        ]
                        for priority_name in priority_totals:
                            priority_col_name = f"Priority: {priority_name}"
                            if priority_col_name in period_deliveries.columns:
                                priority_totals[priority_name] = int(
                                    pd.to_numeric(period_deliveries[priority_col_name], errors="coerce").fillna(0).sum()
                                )

                    table_df = table_df.drop(
                        columns=[col for col in ["_match_date", "_delivery_date"] if col in table_df.columns]
                    )
                    # Show only the combined delivery total; priority columns are
                    # breakdowns of the same deliveries and should not be displayed separately.
                    priority_columns = [col for col in table_df.columns if col.startswith("Priority: ")]
                    table_df = table_df.drop(columns=priority_columns, errors="ignore")
                    if "Delivered SKUs" in table_df.columns and "Delivered SKUs" not in display_columns:
                        display_columns.append("Delivered SKUs")
                except Exception as exc:
                    st.warning(f"PCCG delivery counts could not be calculated: {type(exc).__name__}: {exc}")
                    table_df["Delivered SKUs"] = "N/A"

            table_df["Productivity (%)"] = table_df["Productivity (%)"].map(
                lambda value: "N/A" if pd.isna(value) else f"{value:.2f}%"
            )
            total_row = {col: "" for col in display_columns}
            total_row[date_display_col] = "TOTAL"
            total_row[production_col] = f"{total_volume:,.0f}"
            total_row[hours_col] = f"{total_hours:,.2f}".rstrip("0").rstrip(".")
            total_row["Productivity (%)"] = f"{average_productivity:.2f}%" if average_productivity is not None else "N/A"
            if "Delivered SKUs" in display_columns:
                total_row["Delivered SKUs"] = f"{pd.to_numeric(table_df['Delivered SKUs'], errors='coerce').fillna(0).sum():,.0f}"
            table_df = pd.concat([table_df, pd.DataFrame([total_row])], ignore_index=True)
            st.dataframe(table_df, use_container_width=True, hide_index=True)
            st.download_button(
                "Download PCCG productivity as CSV",
                data=table_df.to_csv(index=False).encode("utf-8"),
                file_name="pccg_productivity.csv",
                mime="text/csv",
                key="pccg_productivity_download",
            )

            volume_kpi1, volume_kpi2 = st.columns(2)
            volume_kpi1.metric("📦 Total Volume Completed", f"{total_volume:,.0f}")
            volume_kpi2.metric("🚚 Total Volume Delivered", f"{total_volume_delivered:,.0f}")

            priority_kpi1, priority_kpi2, priority_kpi3 = st.columns(3)
            priority_kpi1.metric("🔴 Urgent", f"{priority_totals['Urgent']:,}")
            priority_kpi2.metric("🟣 High Priority", f"{priority_totals['High Priority']:,}")
            priority_kpi3.metric("🔵 Standard", f"{priority_totals['Standard']:,}")

    elif selected_project == "Uno Clean":
        render_uno_clean_dashboard(df_filtered)

    elif selected_project != "Our Shopee" and not df_filtered.empty:
        dashboard_df = df_filtered.copy()
        dashboard_df, dashboard_calculation_ok, dashboard_calculation_note = calculate_productivity(dashboard_df)
        if dashboard_df.empty:
            st.info("No records match the selected Year / Month / Week filters.")
        elif dashboard_calculation_ok:
            st.markdown("### 📋 Productivity Table")
            st.caption(
                "Red = below 90% | Orange = 90% to below 100% | No warning highlight = "
                "100% or above | N/A = zero/missing hours or missing listing counts."
            )

            # Resolve the source columns and totals before building the TOTAL row.
            new_col = find_column(dashboard_df, ["New Listings", "New Listing"])
            existing_col = find_column(dashboard_df, ["Listing Update"])
            hours_col = find_hours_column(dashboard_df)
            total_new = parse_count(dashboard_df[new_col]).sum() if new_col else 0
            total_updates = parse_count(dashboard_df[existing_col]).sum() if existing_col else 0

            # Show productivity percentage in the Superbreakers table and CSV.
            date_display_col = find_column(dashboard_df, ["Date", "Work Date", "Log Date"])
            display_columns = [col for col in [date_display_col, new_col, existing_col, hours_col] if col]
            show_productivity = selected_project == "Superbreakers"
            if show_productivity:
                display_columns.append("Productivity (%)")
            table_df = dashboard_df[display_columns].copy()
            # Superbreakers only: blank/invalid source dates should display as blank,
            # not as pandas NaT. Do not alter date handling for other projects.
            if selected_project == "Superbreakers" and date_display_col:
                parsed_display_dates = parse_date_series(table_df[date_display_col])
                table_df[date_display_col] = parsed_display_dates.dt.strftime("%d-%b-%Y").fillna("")
            total_row = {col: "" for col in display_columns}
            if date_display_col:
                total_row[date_display_col] = "TOTAL"
            for col in [new_col, existing_col, hours_col]:
                if col and col in table_df.columns:
                    total_row[col] = f"{parse_count(table_df[col]).sum():,.0f}"
            if show_productivity:
                total_hours = parse_count(table_df[hours_col]).sum() if hours_col else 0
                if total_hours > 0:
                    total_productivity = (
                        (total_new / 20) + (total_updates / 25)
                    ) * (4 / total_hours) * 100
                    total_row["Productivity (%)"] = f"{total_productivity:.2f}%"
                else:
                    total_row["Productivity (%)"] = "N/A"
                table_df["Productivity (%)"] = parse_productivity(
                    table_df["Productivity (%)"]
                ).map(lambda value: "N/A" if pd.isna(value) else f"{value:.2f}%")
            table_df = pd.concat([table_df, pd.DataFrame([total_row])], ignore_index=True)
            st.dataframe(
                table_df.style.set_properties(**{"text-align": "center"}),
                use_container_width=True,
                hide_index=True,
            )
            st.download_button(
                "Download dashboard data as CSV",
                data=table_df.to_csv(index=False).encode("utf-8"),
                file_name="agent_pulse_productivity.csv",
                mime="text/csv", key="dashboard_productivity_download",
            )

            st.markdown("### Listing Activity Chart")
            build_productivity_chart(dashboard_df, PRODUCTIVITY_ALERT_THRESHOLDS.get(selected_project, 90))

            numeric_prod = parse_productivity(dashboard_df["Productivity (%)"])
            valid_prod = numeric_prod.dropna()

            # Exactly three summary tiles below the chart, reflecting the selected filters.
            kpi1, kpi2, kpi3 = st.columns(3)
            kpi1.metric("Average Productivity", f"{valid_prod.mean():.2f}%" if not valid_prod.empty else "N/A")
            kpi2.metric("New Listings", f"{total_new:,.0f}")
            kpi3.metric("Listing Updates", f"{total_updates:,.0f}")




        else:
            st.info(
                "The tracker data is available, but productivity cannot be calculated until the required source columns are found. "
                + dashboard_calculation_note
            )
            st.dataframe(dashboard_df, use_container_width=True, hide_index=True)
    elif selected_project != "Our Shopee":
        st.info("Select a project and adjust the filters to view the dashboard.")
