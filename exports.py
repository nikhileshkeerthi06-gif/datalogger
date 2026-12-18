"""Export logger data to CSV, Excel and PDF reports.

Examples (run from the project folder, with the venv active):
    python exports.py --db data/test.db --from "2026-12-09 06:00" --to "2026-12-09 12:00"
    python exports.py --db data/test.db --batch A --date 2026-12-09 --format pdf
    python exports.py --db data/test.db --from 2026-12-09 --to 2026-12-10 --low 44 --high 56

Times are local (TIMEZONE in .env, default Asia/Kolkata). A date without a time means
00:00:00 for --from and 23:59:59 for --to.

CSV and Excel contain every second. The PDF contains a summary, the gaps, the faults,
the out-of-limit periods and a table of minimum / average / maximum per interval
(one line per minute by default, made coarser automatically for very long ranges).
"""

import argparse
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    Image,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

load_dotenv()
SITE_NAME = os.environ.get("SITE_NAME", "Data Logger")
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Kolkata"))
_logo = Path(os.environ.get("LOGO_PATH", "assets/logo.png"))
LOGO_PATH = _logo if _logo.is_absolute() else Path(__file__).resolve().parent / _logo
FMT = "%Y-%m-%d %H:%M:%S"
EXCEL_MAX_ROWS = 1_048_575
PDF_MAX_DATA_ROWS = 1500
PDF_MAX_LIST_ROWS = 200
INTERVALS = [1, 5, 10, 30, 60, 300, 600, 900, 1800, 3600, 7200, 14400, 43200, 86400]
DATA_COLUMNS = ["Date", "Time", "Temperature", "Batch", "Batch date", "Status"]


# ------------------------------------------------------------------ helpers
def local_text(ts) -> str:
    return datetime.fromtimestamp(int(ts), TZ).strftime(FMT)


def parse_local(text: str, end: bool = False) -> int:
    """'2026-12-09', '2026-12-09 06:00' or '2026-12-09 06:00:30' -> epoch seconds."""
    text = text.strip()
    for pattern, date_only in (
        ("%Y-%m-%d %H:%M:%S", False),
        ("%Y-%m-%d %H:%M", False),
        ("%Y-%m-%d", True),
    ):
        try:
            dt = datetime.strptime(text, pattern)
        except ValueError:
            continue
        if date_only and end:
            dt = dt.replace(hour=23, minute=59, second=59)
        return int(dt.replace(tzinfo=TZ).timestamp())
    raise ValueError(
        f"Cannot read the time {text!r}. Use YYYY-MM-DD or YYYY-MM-DD HH:MM[:SS]."
    )


def duration_text(seconds: int) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} h {m:02d} min {s:02d} s"
    if m:
        return f"{m} min {s:02d} s"
    return f"{s} s"


def consecutive_runs(sub: pd.DataFrame) -> list:
    """Split a time-sorted subset into runs of consecutive seconds."""
    if sub.empty:
        return []
    group = (sub["ts"].diff().fillna(1) > 1).cumsum()
    return [part for _, part in sub.groupby(group)]


# ------------------------------------------------------------------- data
def load_data(
    db_path, start_ts=None, end_ts=None, batch=None, batch_date=None
) -> pd.DataFrame:
    """Read the readings table (opened read-only) and add local Date / Time columns."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        cols = [row[1] for row in con.execute("PRAGMA table_info(readings)")]
        if len(cols) < 7:
            raise SystemExit("The readings table does not have the expected 7 columns.")
        c_ts, c_temp, c_batch, c_bdate, c_status = (
            cols[0],
            cols[3],
            cols[4],
            cols[5],
            cols[6],
        )
        sql = (
            f'SELECT "{c_ts}" AS ts, "{c_temp}" AS temp, "{c_batch}" AS batch, '
            f'"{c_bdate}" AS batch_date, "{c_status}" AS status FROM readings '
            f'WHERE "{c_ts}" BETWEEN ? AND ?'
        )
        params = [
            start_ts if start_ts is not None else 0,
            end_ts if end_ts is not None else 4_102_444_800,
        ]
        if batch:
            sql += f' AND "{c_batch}" = ?'
            params.append(batch.upper())
        if batch_date:
            sql += f' AND "{c_bdate}" = ?'
            params.append(batch_date)
        df = pd.read_sql_query(sql + f' ORDER BY "{c_ts}"', con, params=params)
    finally:
        con.close()
    if df.empty:
        return df
    stamp = pd.to_datetime(df["ts"], unit="s", utc=True).dt.tz_convert(TZ)
    df["Date"] = stamp.dt.strftime("%Y-%m-%d")
    df["Time"] = stamp.dt.strftime("%H:%M:%S")
    return df


def find_gaps(df, start_ts, end_ts, edges) -> list:
    """Missing seconds as (first, last) pairs. edges=True also checks the range ends."""
    ts = df["ts"].to_numpy()
    gaps = [
        (int(ts[j]) + 1, int(ts[j + 1]) - 1) for j in np.nonzero(np.diff(ts) > 1)[0]
    ]
    if edges:
        if ts[0] > start_ts:
            gaps.insert(0, (start_ts, int(ts[0]) - 1))
        if ts[-1] < end_ts:
            gaps.append((int(ts[-1]) + 1, end_ts))
    return gaps


def analyse(df, start_ts, end_ts, edges, low=None, high=None) -> dict:
    """Everything the report shows, as plain Python data."""
    valid = df[df["temp"].notna()]
    expected = end_ts - start_ts + 1
    gaps = find_gaps(df, start_ts, end_ts, edges)
    missing = sum(b - a + 1 for a, b in gaps)

    faults = []
    for part in consecutive_runs(df[df["temp"].isna()]):
        reasons = ", ".join(sorted({str(s) for s in part["status"].unique()}))
        faults.append(
            (int(part["ts"].iloc[0]), int(part["ts"].iloc[-1]), len(part), reasons)
        )

    limits = []
    for label, mask, pick in (
        ("HIGH", valid["temp"] > high if high is not None else None, "max"),
        ("LOW", valid["temp"] < low if low is not None else None, "min"),
    ):
        if mask is None:
            continue
        for part in consecutive_runs(valid[mask]):
            extreme = part["temp"].max() if pick == "max" else part["temp"].min()
            limits.append(
                (
                    label,
                    int(part["ts"].iloc[0]),
                    int(part["ts"].iloc[-1]),
                    len(part),
                    float(extreme),
                )
            )
    limits.sort(key=lambda row: row[1])

    summary = {
        "start": start_ts,
        "end": end_ts,
        "expected": expected,
        "rows": len(df),
        "valid": len(valid),
        "missing": missing,
        "fault_seconds": int(df["temp"].isna().sum()),
        "coverage": 100.0 * len(df) / expected if expected else 0.0,
        "min": None,
        "max": None,
        "avg": None,
        "min_ts": None,
        "max_ts": None,
    }
    if len(valid):
        summary.update(
            min=float(valid["temp"].min()),
            max=float(valid["temp"].max()),
            avg=float(valid["temp"].mean()),
            min_ts=int(valid.loc[valid["temp"].idxmin(), "ts"]),
            max_ts=int(valid.loc[valid["temp"].idxmax(), "ts"]),
        )
    return {"summary": summary, "gaps": gaps, "faults": faults, "limits": limits}


def summary_rows(info, meta) -> list:
    s = info["summary"]

    def num(value, ts=None):
        if value is None:
            return "no valid readings"
        return f"{value:.1f} C" + (f"  (at {local_text(ts)})" if ts else "")

    rows = [
        ("Site", SITE_NAME),
        ("From", local_text(s["start"])),
        ("To", local_text(s["end"])),
    ]
    if meta.get("batch"):
        rows.append(
            (
                "Batch",
                meta["batch"].upper()
                + (f"  on {meta['batch_date']}" if meta.get("batch_date") else ""),
            )
        )
    rows += [
        ("Seconds in range", f"{s['expected']:,}"),
        ("Readings stored", f"{s['rows']:,}  ({s['coverage']:.2f} % of the range)"),
        ("Valid temperatures", f"{s['valid']:,}"),
        ("Seconds with a fault (no valid reading)", f"{s['fault_seconds']:,}"),
        ("Seconds with no data (gaps)", f"{s['missing']:,}"),
        ("Minimum", num(s["min"], s["min_ts"])),
        ("Maximum", num(s["max"], s["max_ts"])),
        ("Average", num(s["avg"])),
    ]
    if meta.get("low") is not None or meta.get("high") is not None:
        rows.append(
            ("Limits used", f"low {meta.get('low')} C, high {meta.get('high')} C")
        )
    return rows


# --------------------------------------------------------------- CSV / Excel
def data_frame_out(df) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "Date": df["Date"],
            "Time": df["Time"],
            "Temperature": df["temp"].round(1),
            "Batch": df["batch"],
            "Batch date": df["batch_date"],
            "Status": df["status"],
        },
        columns=DATA_COLUMNS,
    )


def gap_table(info) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "From": local_text(a),
                "To": local_text(b),
                "Length": duration_text(b - a + 1),
                "Seconds": b - a + 1,
            }
            for a, b in info["gaps"]
        ],
        columns=["From", "To", "Length", "Seconds"],
    )


def fault_table(info) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "From": local_text(a),
                "To": local_text(b),
                "Length": duration_text(n),
                "Reason": why,
            }
            for a, b, n, why in info["faults"]
        ],
        columns=["From", "To", "Length", "Reason"],
    )


def limit_table(info) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "Type": k,
                "From": local_text(a),
                "To": local_text(b),
                "Length": duration_text(n),
                "Extreme (C)": round(x, 1),
            }
            for k, a, b, n, x in info["limits"]
        ],
        columns=["Type", "From", "To", "Length", "Extreme (C)"],
    )


def write_csv(path, df):
    data_frame_out(df).to_csv(path, index=False, encoding="utf-8-sig")


def write_excel(path, df, info, meta):
    if len(df) > EXCEL_MAX_ROWS:
        raise SystemExit(
            f"{len(df):,} rows do not fit in one Excel sheet "
            f"(limit {EXCEL_MAX_ROWS:,}). Use a shorter range or the CSV."
        )
    sheets = {
        "Data": data_frame_out(df),
        "Summary": pd.DataFrame(summary_rows(info, meta), columns=["Item", "Value"]),
        "Gaps": gap_table(info),
        "Faults": fault_table(info),
    }
    if meta.get("low") is not None or meta.get("high") is not None:
        sheets["Out of limits"] = limit_table(info)
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        for name, frame in sheets.items():
            frame.to_excel(writer, sheet_name=name, index=False)
            sheet = writer.sheets[name]
            sheet.freeze_panes = "A2"
            for column in sheet.columns:
                width = max(
                    len(str(cell.value)) if cell.value is not None else 0
                    for cell in column[:200]
                )
                sheet.column_dimensions[column[0].column_letter].width = min(
                    max(width + 2, 10), 70
                )


# ---------------------------------------------------------------------- PDF
def pick_interval(span_seconds, wanted) -> int:
    for interval in INTERVALS:
        if interval >= wanted and span_seconds / interval <= PDF_MAX_DATA_ROWS:
            return interval
    return INTERVALS[-1]


def interval_rows(df, start_ts, interval) -> list:
    valid = df[df["temp"].notna()]
    if valid.empty:
        return []
    bucket = (valid["ts"] - start_ts) // interval
    agg = valid.groupby(bucket).agg(
        first=("ts", "min"),
        n=("temp", "size"),
        lo=("temp", "min"),
        mean=("temp", "mean"),
        hi=("temp", "max"),
    )
    rows = []
    for row in agg.itertuples():
        when = local_text(row.first)
        rows.append(
            [
                when[:10],
                when[11:],
                f"{row.lo:.1f}",
                f"{row.mean:.1f}",
                f"{row.hi:.1f}",
                str(row.n),
            ]
        )
    return rows


def _table(data, widths, header_color="#1f4e79"):
    table = Table(data, colWidths=widths, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(header_color)),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                (
                    "ROWBACKGROUNDS",
                    (0, 1),
                    (-1, -1),
                    [colors.white, colors.HexColor("#eef3f8")],
                ),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    return table


def _header_block(styles, start_ts, end_ts):
    """Company name, report title and period, with the logo on the left if it exists."""
    texts = [
        Paragraph(SITE_NAME, styles["Heading1"]),
        Paragraph("Temperature Report", styles["Heading2"]),
        Paragraph(f"{local_text(start_ts)} to {local_text(end_ts)}", styles["Normal"]),
        Paragraph(f"Generated {datetime.now(TZ).strftime(FMT)}", styles["Normal"]),
    ]
    if not LOGO_PATH.is_file():
        return texts
    width, height = ImageReader(str(LOGO_PATH)).getSize()
    logo = Image(str(LOGO_PATH), width=32 * mm, height=32 * mm * height / width)
    block = Table([[logo, texts]], colWidths=[38 * mm, 142 * mm])
    block.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return [block]


def write_pdf(path, df, info, meta, interval_wanted=60):
    styles = getSampleStyleSheet()
    s = info["summary"]
    story = [
        *_header_block(styles, s["start"], s["end"]),
        Spacer(1, 6 * mm),
        Paragraph("Summary", styles["Heading2"]),
    ]
    summary = [
        [Paragraph(str(k), styles["BodyText"]), Paragraph(str(v), styles["BodyText"])]
        for k, v in summary_rows(info, meta)
    ]
    story.append(_table([["Item", "Value"], *summary], [70 * mm, 105 * mm]))

    def listing(title, header, rows, widths):
        story.extend([Spacer(1, 6 * mm), Paragraph(title, styles["Heading2"])])
        if not rows:
            story.append(Paragraph("None.", styles["Normal"]))
            return
        shown = rows[:PDF_MAX_LIST_ROWS]
        story.append(_table([header, *shown], widths))
        if len(rows) > len(shown):
            story.append(
                Paragraph(
                    f"... and {len(rows) - len(shown)} more. The Excel file lists all of them.",
                    styles["Italic"],
                )
            )

    listing(
        f"Gaps - no data ({len(info['gaps'])})",
        ["From", "To", "Length"],
        [
            [local_text(a), local_text(b), duration_text(b - a + 1)]
            for a, b in info["gaps"]
        ],
        [50 * mm, 50 * mm, 40 * mm],
    )
    listing(
        f"Faults - no valid reading ({len(info['faults'])})",
        ["From", "To", "Length", "Reason"],
        [
            [local_text(a), local_text(b), duration_text(n), why]
            for a, b, n, why in info["faults"]
        ],
        [45 * mm, 45 * mm, 30 * mm, 45 * mm],
    )
    if meta.get("low") is not None or meta.get("high") is not None:
        listing(
            f"Out of limits ({len(info['limits'])})",
            ["Type", "From", "To", "Length", "Extreme"],
            [
                [k, local_text(a), local_text(b), duration_text(n), f"{x:.1f} C"]
                for k, a, b, n, x in info["limits"]
            ],
            [18 * mm, 42 * mm, 42 * mm, 30 * mm, 25 * mm],
        )

    interval = pick_interval(s["end"] - s["start"] + 1, interval_wanted)
    rows = interval_rows(df, s["start"], interval)
    label = "every second" if interval == 1 else f"per {duration_text(interval)}"
    story.extend(
        [
            Spacer(1, 6 * mm),
            Paragraph(f"Temperature readings, {label}", styles["Heading2"]),
        ]
    )
    if interval != interval_wanted:
        story.append(
            Paragraph(
                f"The interval was widened from {duration_text(interval_wanted)} "
                "to keep the report readable. CSV and Excel hold every second.",
                styles["Italic"],
            )
        )
    if rows:
        story.append(
            _table(
                [["Date", "Time", "Min (C)", "Avg (C)", "Max (C)", "Readings"], *rows],
                [30 * mm, 28 * mm, 25 * mm, 25 * mm, 25 * mm, 25 * mm],
            )
        )
    else:
        story.append(Paragraph("No valid readings in this range.", styles["Normal"]))

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.drawString(
            15 * mm,
            8 * mm,
            f"{SITE_NAME} - {local_text(s['start'])} to {local_text(s['end'])}",
        )
        canvas.drawRightString(A4[0] - 15 * mm, 8 * mm, f"Page {doc.page}")
        canvas.restoreState()

    SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=16 * mm,
        title=f"{SITE_NAME} report",
    ).build(story, onFirstPage=footer, onLaterPages=footer)


# --------------------------------------------------------------------- main
def build_report(
    db,
    start=None,
    end=None,
    batch=None,
    batch_date=None,
    formats=("csv", "xlsx", "pdf"),
    out_dir="reports",
    low=None,
    high=None,
    pdf_interval=60,
) -> dict:
    """Create the requested files and return {'files': [...], 'summary': {...}}."""
    start_ts = parse_local(start) if start else None
    end_ts = parse_local(end, end=True) if end else None
    df = load_data(db, start_ts, end_ts, batch, batch_date)
    if df.empty:
        raise SystemExit("No readings found for that range / batch.")
    explicit = start_ts is not None and end_ts is not None
    if start_ts is None:
        start_ts = int(df["ts"].iloc[0])
    if end_ts is None:
        end_ts = int(df["ts"].iloc[-1])
    # With a batch filter the data are not one block of time, so gaps are only found inside.
    edges = explicit and not (batch or batch_date)
    info = analyse(df, start_ts, end_ts, edges, low, high)
    meta = {"batch": batch, "batch_date": batch_date, "low": low, "high": high}

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    first = datetime.fromtimestamp(start_ts, TZ)
    last = datetime.fromtimestamp(end_ts, TZ)
    tag = f"{first:%Y%m%d-%H%M%S}_to_{last:%Y%m%d-%H%M%S}"
    if batch:
        tag += f"_batch{batch.upper()}"
    stem = out / f"report_{tag}"
    files = []
    if "csv" in formats:
        write_csv(f"{stem}.csv", df)
        files.append(f"{stem}.csv")
    if "xlsx" in formats:
        write_excel(f"{stem}.xlsx", df, info, meta)
        files.append(f"{stem}.xlsx")
    if "pdf" in formats:
        write_pdf(f"{stem}.pdf", df, info, meta, pdf_interval)
        files.append(f"{stem}.pdf")
    return {"files": files, "summary": info["summary"], "info": info}


def main():
    ap = argparse.ArgumentParser(description="Export logger data to CSV, Excel and PDF")
    ap.add_argument(
        "--db", default="data/test.db", help="database file (default data/test.db)"
    )
    ap.add_argument("--from", dest="start", help='start, e.g. "2026-12-09 06:00"')
    ap.add_argument("--to", dest="end", help='end, e.g. "2026-12-09 12:00"')
    ap.add_argument(
        "--batch", choices=["A", "B", "C", "a", "b", "c"], help="only this batch"
    )
    ap.add_argument(
        "--date", dest="batch_date", help="batch date YYYY-MM-DD (with --batch)"
    )
    ap.add_argument("--format", choices=["csv", "xlsx", "pdf", "all"], default="all")
    ap.add_argument("--out", default="reports", help="output folder (default reports)")
    ap.add_argument(
        "--low", type=float, help="low limit in C, lists out-of-limit periods"
    )
    ap.add_argument("--high", type=float, help="high limit in C")
    ap.add_argument(
        "--pdf-interval", type=int, default=60, help="seconds per PDF line (default 60)"
    )
    args = ap.parse_args()
    if not Path(args.db).exists():
        sys.exit(f"Database not found: {args.db}")
    formats = ("csv", "xlsx", "pdf") if args.format == "all" else (args.format,)
    try:
        result = build_report(
            args.db,
            args.start,
            args.end,
            args.batch,
            args.batch_date,
            formats,
            args.out,
            args.low,
            args.high,
            args.pdf_interval,
        )
    except ValueError as err:
        sys.exit(str(err))
    s = result["summary"]
    print(f"Range: {local_text(s['start'])} -> {local_text(s['end'])}")
    print(
        f"Readings: {s['rows']:,} of {s['expected']:,} seconds ({s['coverage']:.2f} %), "
        f"missing {s['missing']:,} s, faults {s['fault_seconds']:,} s"
    )
    if s["min"] is not None:
        print(f"Min {s['min']:.1f} C   Max {s['max']:.1f} C   Avg {s['avg']:.1f} C")
    for name in result["files"]:
        print(f"Wrote {name}")


if __name__ == "__main__":
    main()
