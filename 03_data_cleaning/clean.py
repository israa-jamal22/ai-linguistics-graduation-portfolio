"""
clean.py
Data Cleaning Pipeline for the Legal Termbase & Company Ledger datasets.

Cleans:
    dataset_A_legal_termbase_RAW.csv   (bilingual legal glossary)
    dataset_B_company_ledger_RAW.csv   (financial ledger)

Produces:
    dataset_A_legal_termbase_CLEAN.csv
    dataset_B_company_ledger_CLEAN.csv
    cleaning_report.md
    cleaning_pipeline.log

Run:
    python clean.py
(expects the two RAW csv files in the same folder as this script)
"""

# ==========================================================
# IMPORTS
# ==========================================================

import csv
import html
import html.entities as html_entities
import logging
import re
from pathlib import Path
from typing import Any, List, Tuple

import numpy as np
import pandas as pd


# ==========================================================
# LOGGING
# ==========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.FileHandler("cleaning_pipeline.log", mode="w", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)


# ==========================================================
# CONSTANTS
# ==========================================================

# Tokens that mean "no value" anywhere in either file.
MISSING_TOKENS = {
    "", " ", "nan", "NaN", "None", "none", "NULL", "null",
    "TBD", "tbd", "#REF!", "###", "N/A", "n/a",
}

# Category spellings -> canonical category (Dataset B)
CATEGORY_MAP = {
    "marketing": "Marketing", "mktg": "Marketing",
    "contractors": "Contractors",
    "revenue": "Revenue",
    "software": "Software",
    "rent": "Rent",
    "payroll": "Payroll",
    "banking": "Banking",
    "hosting": "Hosting",
    "supplies": "Supplies",
    "tax": "Tax",
    "equipment": "Equipment",
    "utilities": "Utilities",
    "services": "Services",
    "logistics": "Logistics",
    "misc": "Misc",
    "equity": "Equity",
}

# Legal domains that are acronyms, not ordinary words -- must not be
# Title-Cased ("ADR" -> "Adr" would be wrong).
DOMAIN_ACRONYMS = {
    "adr": "ADR", "ip": "IP", "nda": "NDA", "poa": "POA", "m&a": "M&A",
}

# Abbreviation -> full phrase, used only to build the duplicate-detection
# key for Dataset A (the CLEAN.csv keeps the original wording).
TERM_ABBREVIATIONS = {
    "nda": "non disclosure agreement",
    "ip": "intellectual property",
    "poa": "power of attorney",
}

# ------------------------------------------------------------
# DOCUMENTED ASSUMPTIONS
# The RAW ledger ends with a block of "#"-comment lines asking the
# analyst to explicitly resolve several judgment calls. Those lines are
# never treated as data (see read_raw_rows below); the decisions below
# are this pipeline's resolutions, and are quoted in cleaning_report.md.
# ------------------------------------------------------------
USD_TO_EGP_RATE = 50.0

ASSUMPTIONS = [
    (
        "Exchange rate",
        f"No exchange rate was supplied in the source data. A fixed rate "
        f"of 1 USD = {USD_TO_EGP_RATE:.2f} EGP is assumed for every USD row "
        f"when converting to EGP for the financial summary."
    ),
    (
        "Refunds (Category=Revenue, Type=Expense)",
        "Rows such as 'Refund - student withdrawal' are logged with "
        "Category=Revenue but Type=Expense. Their Amount is already "
        "negative (parsed from the '(1,400)' notation). These rows are "
        "reclassified to Type=Income so they correctly reduce reported "
        "revenue, instead of silently reducing reported expenses."
    ),
    (
        "Owner drawing (Category=Equity)",
        "An owner drawing is an equity distribution, not a business "
        "expense. The row is kept in the cleaned CSV for record-keeping, "
        "but excluded from the Income/Expense/Net Profit totals."
    ),
    (
        "Equipment purchase (Category=Equipment)",
        "Kept as an ordinary operating Expense (cash-basis treatment), "
        "since no depreciation schedule was supplied to capitalize it."
    ),
    (
        "Comma as thousands separator",
        "Comma characters inside numeric Amount cells are treated as "
        "thousands separators (e.g. '1,350' -> 1350), consistent with "
        "every other Amount value in the ledger, rather than as a "
        "decimal separator."
    ),
]


# ==========================================================
# LOW-LEVEL TEXT / ENCODING HELPERS
# ==========================================================

def fix_mojibake(text: Any) -> Any:
    """Repair UTF-8 text that was mis-decoded as Windows-1252 (mojibake)."""
    if not isinstance(text, str):
        return text
    try:
        if "Ø" in text or "Ù" in text:
            return text.encode("windows-1252").decode("utf-8")
    except Exception:
        pass
    return text


def clean_text(value: Any) -> Any:
    """Fix encoding, decode HTML entities, collapse whitespace, trim."""
    if pd.isna(value):
        return np.nan
    if not isinstance(value, str):
        return value

    value = fix_mojibake(value)
    value = html.unescape(value)
    value = re.sub(r"\s+", " ", value).strip()

    if value in MISSING_TOKENS:
        return np.nan
    return value


# ------------------------------------------------------------
# HTML-entity protection for delimiter splitting.
#
# Entities like "&nbsp;" end in a literal ";" which collides with the
# ";" field delimiter used in dataset A, shredding a field into extra
# columns during CSV splitting. A naive "&\w+;" pattern also matches
# incidental text such as "M&A;approved" (domain "M&A" followed by the
# real ";" delimiter) and would wrongly protect that delimiter too, so
# only genuine HTML5 entity names are protected.
# ------------------------------------------------------------
_KNOWN_ENTITY_NAMES = {n[:-1] for n in html_entities.html5 if n.endswith(";")}
_ENTITY_RE = re.compile(r"&(#\d+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]*);")
_ENTITY_PLACEHOLDER = "\x00"


def protect_html_entities(line: str) -> str:
    def _replace(match: "re.Match") -> str:
        name = match.group(1)
        if name.startswith("#") or name in _KNOWN_ENTITY_NAMES:
            return "&" + name + _ENTITY_PLACEHOLDER
        return match.group(0)
    return _ENTITY_RE.sub(_replace, line)


def restore_html_entities(row: List[str]) -> List[str]:
    return [v.replace(_ENTITY_PLACEHOLDER, ";") if isinstance(v, str) else v for v in row]


# ==========================================================
# DATE HANDLING
# ==========================================================

# Year-first dates (2025-03-01, 2025/3/1, 2024-1-9, ...) are unambiguous.
_ISO_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")


def standardize_date(value: Any) -> Any:
    """
    Convert mixed date formats (ISO, DD/MM/YYYY, 'March 4 2024', ...) into
    a single 'YYYY-MM-DD' string.

    IMPORTANT: pandas' dayfirst=True (needed for genuinely ambiguous
    formats like "01/03/2025") also reorders the day/month of
    *unambiguous* year-first ISO dates such as "2025-03-01" whenever both
    remaining numbers are <= 12 (silently turning it into 2025-01-03).
    ISO-style values are therefore parsed explicitly first; dayfirst is
    only applied to the remaining, genuinely ambiguous, non-ISO formats.
    This is a documented assumption: for formats like "03-01-2025" there
    is no way to recover the writer's intent from the string alone, so a
    single, consistent rule (day-before-month) is applied throughout.
    """
    if pd.isna(value):
        return pd.NaT

    value = str(value).strip()
    if value in MISSING_TOKENS:
        return pd.NaT

    iso_match = _ISO_DATE_RE.match(value)
    try:
        if iso_match:
            year, month, day = (int(part) for part in iso_match.groups())
            dt = pd.Timestamp(year=year, month=month, day=day)
        else:
            dt = pd.to_datetime(value, dayfirst=True, errors="raise")
        return dt.strftime("%Y-%m-%d")
    except Exception:
        logger.warning(f"Unrecognized date value: '{value}'")
        return pd.NaT


# ==========================================================
# NUMERIC HANDLING
# ==========================================================

def clean_numeric(value: Any) -> float:
    """
    Parse numbers written as "1,350", "(540)", "-420", "USD 500",
    "approx 60" into a float. Comma is treated as a thousands separator
    (see ASSUMPTIONS: "Comma as thousands separator").
    """
    if pd.isna(value):
        return np.nan

    value = str(value).strip()
    if value in MISSING_TOKENS:
        return np.nan

    negative = False
    if value.startswith("(") and value.endswith(")"):
        negative = True
        value = value[1:-1]
    if value.startswith("-"):
        negative = True
        value = value[1:]

    value = value.replace(",", "")
    value = re.sub(r"[^\d.]", "", value)

    try:
        number = float(value)
        return -number if negative else number
    except Exception:
        return np.nan


def convert_to_egp(amount: float, currency: str) -> float:
    if pd.isna(amount):
        return np.nan
    if str(currency).strip().upper() == "USD":
        return amount * USD_TO_EGP_RATE
    return amount


# ==========================================================
# LEGAL-TERM NORMALIZATION (Dataset A duplicate detection)
# ==========================================================

def normalize_legal_term(term: Any) -> Any:
    """
    Build a whitespace-free duplicate-detection key so that near-dupes
    differing only in case, spacing, hyphenation, slashes, punctuation,
    or abbreviation (e.g. "NDA" vs "Non-Disclosure Agreement",
    "Trademark" vs "Trade Mark") collapse to the same key. The CLEAN.csv
    itself keeps the original, human-readable wording -- this key is
    only used internally to find duplicates.
    """
    if pd.isna(term):
        return np.nan
    term = clean_text(term)
    if pd.isna(term):
        return np.nan

    term = term.lower()
    term = re.sub(r"\(.*?\)", "", term)        # drop parenthetical notes
    term = term.replace("&", " and ")
    term = re.sub(r"[-/]", " ", term)           # hyphen/slash = word break

    words = [TERM_ABBREVIATIONS.get(w, w) for w in term.split()]
    term = " ".join(words)

    term = re.sub(r"[^a-z0-9 ]", "", term)       # drop remaining punctuation
    term = re.sub(r"\s+", "", term)              # spacing-insensitive key
    return term


# ==========================================================
# RAW FILE READER
# ==========================================================

def detect_dataset_type(columns: List[str]) -> str:
    cols = [c.lower() for c in columns]
    if "source_en" in cols:
        return "terminology"
    if "trans_id" in cols:
        return "financial"
    raise ValueError(f"Unrecognized column layout: {columns}")


def read_raw_rows(filepath: Path) -> Tuple[pd.DataFrame, str]:
    """
    Read a RAW csv into a DataFrame, handling:
      - automatic delimiter detection (comma vs semicolon)
      - "#"-prefixed assumption/comment lines (skipped, logged)
      - the END_OF_EXPORT marker (everything after it is ignored)
      - HTML entities that would otherwise collide with the delimiter
      - rows using the wrong delimiter for one line
      - numbers with an embedded thousands-comma that split into an
        extra column (e.g. "1,350" -> two columns)
      - rows with one or more extra blank fields (dropped in preference
        to truncating real trailing data)
      - genuinely malformed rows (padded/truncated as a last resort, and
        logged as a warning so nothing is dropped silently)

    Every row keeps its original file line number in "_source_line" so
    it can be identified later in the report.
    """
    logger.info(f"Reading file: {filepath.name}")

    with open(filepath, "r", encoding="utf-8") as f:
        raw_lines = f.readlines()

    if not raw_lines:
        raise ValueError(f"{filepath.name} is empty.")

    header_line = raw_lines[0].strip()
    delimiter = ";" if header_line.count(";") > header_line.count(",") else ","
    logger.info(f"Detected delimiter: '{delimiter}'")

    header = next(csv.reader([header_line], delimiter=delimiter))
    dataset_type = detect_dataset_type(header)
    logger.info(f"Detected dataset type: {dataset_type}")

    expected_columns = len(header)
    rows: List[List[Any]] = []
    comments_skipped = 0

    for line_number, raw_line in enumerate(raw_lines[1:], start=2):
        line = raw_line.strip()

        if line == "":
            continue

        if "END_OF_EXPORT" in line:
            logger.info(f"END_OF_EXPORT marker found at line {line_number}; "
                        f"ignoring everything from this line onward.")
            break

        if line.startswith("#"):
            logger.info(f"Skipping assumption/comment line {line_number}: {line}")
            comments_skipped += 1
            continue

        protected = protect_html_entities(line)
        row = next(csv.reader([protected], delimiter=delimiter))
        repaired = False

        # --- perfect row -------------------------------------------------
        if len(row) == expected_columns:
            row = restore_html_entities(row)
            row.append(line_number)
            rows.append(row)
            continue

        # --- try the other delimiter for this single line ---------------
        if delimiter == ";":
            alt = next(csv.reader([protected], delimiter=","))
            if len(alt) == expected_columns:
                logger.info(f"Row {line_number}: repaired (used ',' instead of ';').")
                alt = restore_html_entities(alt)
                alt.append(line_number)
                rows.append(alt)
                repaired = True

        # --- try merging an embedded thousands-comma ---------------------
        if not repaired and delimiter == ",":
            fixed, i = [], 0
            while i < len(row):
                current = row[i].strip()
                nxt = row[i + 1].strip() if i < len(row) - 1 else ""
                if current.isdigit() and nxt.isdigit() and len(nxt) == 3:
                    merged = current + nxt
                    logger.info(
                        f"Row {line_number}: merged split number "
                        f"'{current},{nxt}' -> '{merged}'."
                    )
                    fixed.append(merged)
                    i += 2
                else:
                    fixed.append(current)
                    i += 1

            if len(fixed) == expected_columns:
                fixed = restore_html_entities(fixed)
                fixed.append(line_number)
                rows.append(fixed)
                repaired = True

        # --- too many fields: drop excess *blank* fields, not real data --
        if not repaired and len(row) > expected_columns:
            diff = len(row) - expected_columns
            empty_positions = [i for i, v in enumerate(row) if v.strip() == ""]
            if len(empty_positions) >= diff:
                drop = set(empty_positions[:diff])
                trimmed = [v for i, v in enumerate(row) if i not in drop]
                logger.info(
                    f"Row {line_number}: repaired (dropped {diff} extra "
                    f"blank field(s), trailing data preserved)."
                )
                trimmed = restore_html_entities(trimmed)
                trimmed.append(line_number)
                rows.append(trimmed)
                repaired = True

        # --- last resort: pad / truncate, but never drop the row ---------
        if not repaired:
            logger.warning(
                f"Row {line_number}: malformed (expected {expected_columns} "
                f"columns, found {len(row)}). Padding/truncating; row is kept."
            )
            while len(row) < expected_columns:
                row.append(np.nan)
            row = row[:expected_columns]
            row = restore_html_entities(row)
            row.append(line_number)
            rows.append(row)

    columns = header + ["_source_line"]
    df = pd.DataFrame(rows, columns=columns)
    df.replace(list(MISSING_TOKENS), np.nan, inplace=True)

    logger.info(
        f"{filepath.name}: loaded {len(df)} data row(s) "
        f"({comments_skipped} comment line(s) skipped)."
    )
    return df, dataset_type


# ==========================================================
# DATASET A - LEGAL TERMBASE
# ==========================================================

def clean_dataset_a(df: pd.DataFrame, report: dict) -> pd.DataFrame:
    """Clean the legal terminology glossary and de-duplicate it."""
    logger.info("=" * 60)
    logger.info("Cleaning Dataset A (legal termbase)")
    logger.info("=" * 60)

    report["before"] = len(df)
    report["missing_before"] = int(df.isna().sum().sum())

    # --------------------------------------------------
    # Drop fully-placeholder rows (e.g. "###" in every column)
    # --------------------------------------------------
    non_id_cols = [c for c in df.columns if c not in ("id", "_source_line")]
    placeholder_mask = df[non_id_cols].isna().all(axis=1)
    if placeholder_mask.any():
        logger.info(f"Dropping {placeholder_mask.sum()} fully-empty placeholder row(s).")
    df = df[~placeholder_mask].copy()

    # --------------------------------------------------
    # Text columns: fix mojibake, decode entities, trim whitespace
    # --------------------------------------------------
    for col in ["source_en", "target_ar", "domain", "status", "translator", "notes"]:
        if col in df.columns:
            df[col] = df[col].apply(clean_text)

    # --------------------------------------------------
    # Standardize id -> zero-padded 3-digit string ("1" -> "001")
    # --------------------------------------------------
    def _std_id(x):
        if pd.isna(x):
            return x
        s = str(x).strip()
        return s.zfill(3) if s.replace(".", "", 1).isdigit() else s

    df["id"] = df["id"].apply(_std_id)

    # --------------------------------------------------
    # Standardize domain (acronym-aware) and status
    # --------------------------------------------------
    def _std_domain(x):
        if pd.isna(x):
            return x
        key = str(x).strip().lower()
        return DOMAIN_ACRONYMS.get(key, str(x).strip().title())

    df["domain"] = df["domain"].apply(_std_domain)
    df["status"] = df["status"].apply(
        lambda x: str(x).strip().lower() if pd.notna(x) else x
    )

    # --------------------------------------------------
    # Standardize last_edited date
    # --------------------------------------------------
    df["last_edited"] = df["last_edited"].apply(standardize_date)

    # --------------------------------------------------
    # Reject rows missing a critical field (no usable term pair)
    # --------------------------------------------------
    critical = ["source_en", "target_ar"]
    reject_mask = df[critical].isna().any(axis=1)

    for _, row in df[reject_mask].iterrows():
        report["rejected"].append({
            "row_num": row["_source_line"],
            "reason": "Missing source_en or target_ar",
        })
        logger.warning(
            f"Rejected row (source line {row['_source_line']}): "
            f"missing source_en or target_ar."
        )
    df = df[~reject_mask].copy()

    # --------------------------------------------------
    # De-duplicate: build a spacing/case/abbreviation-insensitive key,
    # keep the "approved" version when available, and the most recently
    # edited version otherwise.
    # --------------------------------------------------
    df["_dup_key"] = df["source_en"].apply(normalize_legal_term)
    df["_is_approved"] = df["status"].fillna("").eq("approved")

    df = df.sort_values(
        by=["_dup_key", "_is_approved", "last_edited"],
        ascending=[True, False, False],
    )

    before_dedup = len(df)
    df = df.drop_duplicates(subset=["_dup_key"], keep="first")
    report["duplicates"] = before_dedup - len(df)
    logger.info(f"Removed {report['duplicates']} duplicate/near-duplicate term row(s).")

    df = df.drop(columns=["_dup_key", "_is_approved", "_source_line"], errors="ignore")
    df = df.sort_values(by="id").reset_index(drop=True)

    report["after"] = len(df)
    report["missing_after"] = int(df.isna().sum().sum())
    logger.info(f"Dataset A cleaned: {report['after']} row(s) remaining.")
    return df


# ==========================================================
# DATASET B - COMPANY LEDGER
# ==========================================================

def clean_dataset_b(df: pd.DataFrame, report: dict, financials: dict) -> pd.DataFrame:
    """Clean the financial ledger, de-duplicate it, and compute totals."""
    logger.info("=" * 60)
    logger.info("Cleaning Dataset B (company ledger)")
    logger.info("=" * 60)

    report["before"] = len(df)
    report["missing_before"] = int(df.isna().sum().sum())

    # --------------------------------------------------
    # Drop an accidentally re-embedded header row
    # --------------------------------------------------
    embedded_header_mask = df["Trans_ID"] == "Trans_ID"
    if embedded_header_mask.any():
        logger.info(f"Removed {embedded_header_mask.sum()} embedded duplicate header row(s).")
    report["embedded_headers_removed"] = int(embedded_header_mask.sum())
    df = df[~embedded_header_mask].copy()

    # --------------------------------------------------
    # Standardize Trans_ID casing ("tx-1004" -> "TX-1004")
    # --------------------------------------------------
    df["Trans_ID"] = df["Trans_ID"].apply(
        lambda x: str(x).strip().upper() if pd.notna(x) else x
    )

    # --------------------------------------------------
    # Text columns
    # --------------------------------------------------
    for col in ["Description", "Vendor", "Notes"]:
        if col in df.columns:
            df[col] = df[col].apply(clean_text)

    # --------------------------------------------------
    # Standardize Category (unify "Marketing"/"Mktg" etc.)
    # --------------------------------------------------
    df["Category"] = df["Category"].apply(
        lambda x: CATEGORY_MAP.get(str(x).strip().lower(), str(x).strip().title())
        if pd.notna(x) else x
    )

    # --------------------------------------------------
    # Standardize Type and Currency
    # --------------------------------------------------
    df["Type"] = df["Type"].apply(lambda x: str(x).strip().title() if pd.notna(x) else x)
    df["Currency"] = df["Currency"].apply(lambda x: str(x).strip().upper() if pd.notna(x) else x)

    # --------------------------------------------------
    # ASSUMPTION: reclassify refunds (Category=Revenue, Type=Expense)
    # as Income, so they reduce revenue rather than expenses.
    # --------------------------------------------------
    refund_mask = (df["Category"] == "Revenue") & (df["Type"] == "Expense")
    if refund_mask.any():
        logger.info(
            f"Reclassifying {refund_mask.sum()} refund row(s) "
            f"(Category=Revenue, Type=Expense) as Type=Income."
        )
        df.loc[refund_mask, "Type"] = "Income"

    # --------------------------------------------------
    # Clean Amount and Date
    # --------------------------------------------------
    df["Amount"] = df["Amount"].apply(clean_numeric)
    df["Date"] = df["Date"].apply(standardize_date)

    # --------------------------------------------------
    # Reject rows missing a critical field
    # --------------------------------------------------
    critical = ["Date", "Amount"]
    reject_mask = df[critical].isna().any(axis=1)

    for _, row in df[reject_mask].iterrows():
        report["rejected"].append({
            "row_num": row["_source_line"],
            "reason": "Missing Date or Amount",
        })
        logger.warning(
            f"Rejected row (source line {row['_source_line']}): "
            f"missing Date or Amount."
        )
    df = df[~reject_mask].copy()

    # --------------------------------------------------
    # De-duplicate on (Date, Amount, normalized vendor, normalized
    # description) so exact and near-exact duplicates (case/whitespace)
    # are both caught.
    # --------------------------------------------------
    def _norm(s: pd.Series, truncate: int = None) -> pd.Series:
        s = s.fillna("").str.lower().str.replace(r"[^a-z0-9]", "", regex=True)
        return s.str[:truncate] if truncate else s

    df["_desc_key"] = _norm(df["Description"], truncate=20)
    df["_vendor_key"] = _norm(df["Vendor"])

    before_dedup = len(df)
    df = df.drop_duplicates(
        subset=["Date", "Amount", "_vendor_key", "_desc_key"], keep="first"
    )
    report["duplicates"] = before_dedup - len(df)
    logger.info(f"Removed {report['duplicates']} duplicate/near-duplicate ledger row(s).")

    # --------------------------------------------------
    # Financial summary (EGP)
    # ASSUMPTION: owner drawings (Category=Equity) are excluded from the
    # operating Income/Expense totals, but remain in the CLEAN.csv.
    # --------------------------------------------------
    df["_amount_egp"] = df.apply(
        lambda r: convert_to_egp(r["Amount"], r["Currency"]), axis=1
    )

    operating_mask = df["Category"] != "Equity"
    excluded = int((~operating_mask).sum())
    if excluded:
        logger.info(
            f"Excluding {excluded} Equity-category row(s) (owner drawing) "
            f"from Income/Expense totals (kept in the CLEAN.csv)."
        )

    income = df.loc[(df["Type"] == "Income") & operating_mask, "_amount_egp"].sum()
    expenses = df.loc[(df["Type"] == "Expense") & operating_mask, "_amount_egp"].sum()

    financials["income"] = round(float(income), 2)
    financials["expenses"] = round(float(expenses), 2)
    financials["net_profit"] = round(float(income - expenses), 2)

    df = df.drop(
        columns=["_desc_key", "_vendor_key", "_amount_egp", "_source_line"],
        errors="ignore",
    )
    df = df.sort_values(by=["Date", "Trans_ID"]).reset_index(drop=True)

    report["after"] = len(df)
    report["missing_after"] = int(df.isna().sum().sum())
    logger.info(f"Dataset B cleaned: {report['after']} row(s) remaining.")
    return df


# ==========================================================
# VALIDATION
# ==========================================================

def validate_clean_file(path: Path, name: str) -> None:
    """Run acceptance-criteria checks on a finished CLEAN.csv."""
    logger.info("-" * 60)
    logger.info(f"Validating {name} ({path.name})")

    df = pd.read_csv(path)
    logger.info(f"Rows: {len(df)}")

    dup_rows = int(df.duplicated().sum())
    logger.info("No duplicate rows." if dup_rows == 0 else f"WARNING: {dup_rows} duplicate row(s) remain.")

    date_cols = [c for c in df.columns if "date" in c.lower() or "edited" in c.lower()]
    for col in date_cols:
        bad = df[col].dropna().astype(str)
        bad = bad[~bad.str.match(r"^\d{4}-\d{2}-\d{2}$")]
        if len(bad) == 0:
            logger.info(f"'{col}' is fully standardized to YYYY-MM-DD.")
        else:
            logger.warning(f"'{col}' has {len(bad)} non-standard value(s).")

    missing = int(df.isna().sum().sum())
    logger.info(f"Remaining missing cells: {missing} (optional fields left blank on purpose).")


# ==========================================================
# REPORT GENERATION
# ==========================================================

def write_report(report_a: dict, report_b: dict, financials: dict) -> None:
    logger.info("Generating cleaning_report.md ...")

    lines = ["# Data Cleaning Report", ""]

    # --- Dataset A -------------------------------------------------
    lines += [
        "## Dataset A - Legal Terminology (`dataset_A_legal_termbase_CLEAN.csv`)",
        "",
        f"- Rows before cleaning: **{report_a['before']}**",
        f"- Rows after cleaning: **{report_a['after']}**",
        f"- Duplicate/near-duplicate rows removed: **{report_a['duplicates']}**",
        f"- Rows rejected (missing critical field): **{len(report_a['rejected'])}**",
        f"- Missing values before / after: {report_a['missing_before']} / {report_a['missing_after']}",
        "",
        "### Rejected rows",
    ]
    if report_a["rejected"]:
        for item in report_a["rejected"]:
            lines.append(f"- Source line {item['row_num']}: {item['reason']}")
    else:
        lines.append("- None")
    lines.append("")

    # --- Dataset B -------------------------------------------------
    lines += [
        "---",
        "",
        "## Dataset B - Company Ledger (`dataset_B_company_ledger_CLEAN.csv`)",
        "",
        f"- Rows before cleaning: **{report_b['before']}**",
        f"- Embedded duplicate header row(s) removed: **{report_b.get('embedded_headers_removed', 0)}**",
        f"- Rows after cleaning: **{report_b['after']}**",
        f"- Duplicate/near-duplicate rows removed: **{report_b['duplicates']}**",
        f"- Rows rejected (missing critical field): **{len(report_b['rejected'])}**",
        f"- Missing values before / after: {report_b['missing_before']} / {report_b['missing_after']}",
        "",
        "### Rejected rows",
    ]
    if report_b["rejected"]:
        for item in report_b["rejected"]:
            lines.append(f"- Source line {item['row_num']}: {item['reason']}")
    else:
        lines.append("- None")
    lines.append("")

    # --- Assumptions -------------------------------------------------
    lines += ["---", "", "## Assumptions & Decisions", ""]
    for title, text in ASSUMPTIONS:
        lines.append(f"**{title}.** {text}")
        lines.append("")

    # --- Financial summary -------------------------------------------
    lines += [
        "---",
        "",
        "## Financial Summary (from the cleaned ledger)",
        "",
        f"- Exchange rate used: 1 USD = {USD_TO_EGP_RATE:.2f} EGP",
        f"- Total Income: **{financials['income']:,.2f} EGP**",
        f"- Total Expenses: **{financials['expenses']:,.2f} EGP**",
        f"- Net Profit: **{financials['net_profit']:,.2f} EGP**",
        "",
        "(Owner drawing is excluded from this summary -- see Assumptions above "
        "-- but the row itself is kept in the cleaned CSV.)",
        "",
        "---",
        "",
        "## Cleaning Steps Applied",
        "",
        "- Fixed mojibake (UTF-8 text mis-decoded as Windows-1252).",
        "- Decoded HTML entities (e.g. `&nbsp;`) without letting them collide "
        "with the field delimiter.",
        "- Standardized all dates to `YYYY-MM-DD`.",
        "- Parsed numeric Amount cells (thousands separators, parentheses "
        "for negatives, stray currency text).",
        "- Unified inconsistent categories/domains/status/currency casing.",
        "- Removed an accidentally re-embedded header row from the ledger.",
        "- Skipped `#`-prefixed assumption/comment lines (never treated as data).",
        "- Rejected and logged rows missing a critical field "
        "(`source_en`/`target_ar` for A, `Date`/`Amount` for B).",
        "- Removed exact and near-exact duplicates (case, spacing, "
        "hyphenation, abbreviation-insensitive).",
        "- Converted all financial amounts to EGP for the summary above.",
    ]

    Path("cleaning_report.md").write_text("\n".join(lines), encoding="utf-8")
    logger.info("cleaning_report.md written.")


# ==========================================================
# MAIN
# ==========================================================

def main() -> None:
    logger.info("=" * 60)
    logger.info("STARTING DATA CLEANING PIPELINE")
    logger.info("=" * 60)

    report_a = {"before": 0, "after": 0, "duplicates": 0,
                "missing_before": 0, "missing_after": 0, "rejected": []}
    report_b = {"before": 0, "after": 0, "duplicates": 0,
                "missing_before": 0, "missing_after": 0, "rejected": []}
    financials = {"income": 0.0, "expenses": 0.0, "net_profit": 0.0}

    files = [
        ("dataset_A_legal_termbase_RAW.csv", "dataset_A_legal_termbase_CLEAN.csv"),
        ("dataset_B_company_ledger_RAW.csv", "dataset_B_company_ledger_CLEAN.csv"),
    ]

    for raw_name, clean_name in files:
        raw_path = Path(raw_name)
        if not raw_path.exists():
            logger.error(f"Input file not found: {raw_name}")
            continue

        df_raw, dataset_type = read_raw_rows(raw_path)

        if dataset_type == "terminology":
            df_clean = clean_dataset_a(df_raw, report_a)
        else:
            df_clean = clean_dataset_b(df_raw, report_b, financials)

        df_clean.to_csv(clean_name, index=False, encoding="utf-8")
        logger.info(f"Saved: {clean_name}")

        validate_clean_file(Path(clean_name), dataset_type)

    write_report(report_a, report_b, financials)

    print("\n" + "=" * 60)
    print("DATA CLEANING PIPELINE COMPLETE")
    print("=" * 60)
    print(f"\nDataset A: {report_a['before']} -> {report_a['after']} rows "
          f"({report_a['duplicates']} duplicates removed, "
          f"{len(report_a['rejected'])} rejected)")
    print(f"Dataset B: {report_b['before']} -> {report_b['after']} rows "
          f"({report_b['duplicates']} duplicates removed, "
          f"{len(report_b['rejected'])} rejected)")
    print(f"\nIncome:      {financials['income']:>14,.2f} EGP")
    print(f"Expenses:    {financials['expenses']:>14,.2f} EGP")
    print(f"Net Profit:  {financials['net_profit']:>14,.2f} EGP")
    print("\nFiles written:")
    print("  - dataset_A_legal_termbase_CLEAN.csv")
    print("  - dataset_B_company_ledger_CLEAN.csv")
    print("  - cleaning_report.md")
    print("  - cleaning_pipeline.log")

    logger.info("=" * 60)
    logger.info("PIPELINE FINISHED SUCCESSFULLY")
    logger.info("=" * 60)


if __name__ == "__main__":
    main()
