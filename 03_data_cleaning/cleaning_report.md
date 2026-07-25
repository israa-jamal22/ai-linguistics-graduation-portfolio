# Data Cleaning Report

## Dataset A - Legal Terminology (`dataset_A_legal_termbase_CLEAN.csv`)

- Rows before cleaning: **103**
- Rows after cleaning: **84**
- Duplicate/near-duplicate rows removed: **17**
- Rows rejected (missing critical field): **2**
- Missing values before / after: 94 / 78

### Rejected rows
- Source line 18: Missing source_en or target_ar
- Source line 91: Missing source_en or target_ar

---

## Dataset B - Company Ledger (`dataset_B_company_ledger_CLEAN.csv`)

- Rows before cleaning: **51**
- Embedded duplicate header row(s) removed: **1**
- Rows after cleaning: **41**
- Duplicate/near-duplicate rows removed: **4**
- Rows rejected (missing critical field): **5**
- Missing values before / after: 43 / 34

### Rejected rows
- Source line 11: Missing Date or Amount
- Source line 24: Missing Date or Amount
- Source line 39: Missing Date or Amount
- Source line 47: Missing Date or Amount
- Source line 51: Missing Date or Amount

---

## Assumptions & Decisions

**Exchange rate.** No exchange rate was supplied in the source data. A fixed rate of 1 USD = 50.00 EGP is assumed for every USD row when converting to EGP for the financial summary.

**Refunds (Category=Revenue, Type=Expense).** Rows such as 'Refund - student withdrawal' are logged with Category=Revenue but Type=Expense. Their Amount is already negative (parsed from the '(1,400)' notation). These rows are reclassified to Type=Income so they correctly reduce reported revenue, instead of silently reducing reported expenses.

**Owner drawing (Category=Equity).** An owner drawing is an equity distribution, not a business expense. The row is kept in the cleaned CSV for record-keeping, but excluded from the Income/Expense/Net Profit totals.

**Equipment purchase (Category=Equipment).** Kept as an ordinary operating Expense (cash-basis treatment), since no depreciation schedule was supplied to capitalize it.

**Comma as thousands separator.** Comma characters inside numeric Amount cells are treated as thousands separators (e.g. '1,350' -> 1350), consistent with every other Amount value in the ledger, rather than as a decimal separator.

---

## Financial Summary (from the cleaned ledger)

- Exchange rate used: 1 USD = 50.00 EGP
- Total Income: **329,530.00 EGP**
- Total Expenses: **215,715.00 EGP**
- Net Profit: **113,815.00 EGP**

(Owner drawing is excluded from this summary -- see Assumptions above -- but the row itself is kept in the cleaned CSV.)

---

## Cleaning Steps Applied

- Fixed mojibake (UTF-8 text mis-decoded as Windows-1252).
- Decoded HTML entities (e.g. `&nbsp;`) without letting them collide with the field delimiter.
- Standardized all dates to `YYYY-MM-DD`.
- Parsed numeric Amount cells (thousands separators, parentheses for negatives, stray currency text).
- Unified inconsistent categories/domains/status/currency casing.
- Removed an accidentally re-embedded header row from the ledger.
- Skipped `#`-prefixed assumption/comment lines (never treated as data).
- Rejected and logged rows missing a critical field (`source_en`/`target_ar` for A, `Date`/`Amount` for B).
- Removed exact and near-exact duplicates (case, spacing, hyphenation, abbreviation-insensitive).
- Converted all financial amounts to EGP for the summary above.