"""Read a builder's jobs from a spreadsheet, and write one back out.

One Excel workbook with a sheet per list (Jobs, Milestones, People, Subs, Bookings,
Lien waivers, Selections, Orders). Only Jobs is required; a CSV file is read as the
Jobs sheet. ``SHEETS`` is the whole format: the reader, the blank template, the
filled-in example and the guide on the import page all come from it.

Nothing is guessed. A value that can't be read is reported with its sheet and row, and
then nothing is imported. No Flask, storage or network here.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import subprocess
import sys
import threading
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

MAX_BYTES = 2 * 1024 * 1024
MAX_UNZIPPED = 30 * 1024 * 1024  # a small .xlsx can unpack to gigabytes
MAX_STRINGS = 8 * 1024 * 1024
MAX_PART = 2 * 1024 * 1024  # styles, workbook and other parts that are loaded whole
MAX_SHEETS = 40
TOO_BIG = "The file is larger than 2 MB. Remove pictures and old sheets, then try again."
MAX_ROWS = 3000
MAX_COLUMNS = 60
MAX_JOBS = 300
MAX_TEXT = 200
MAX_PROBLEMS = 40
DEFAULT_HOURS = 40


class ImportProblems(ValueError):
    """Everything a person has to fix before the file can be imported."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems[:3]))
        self.problems = problems


# ---------------------------------------------------------------------------
# The format


@dataclass(frozen=True)
class Column:
    key: str
    title: str
    kind: str = "text"
    required: bool = False
    also: tuple[str, ...] = ()
    note: str = ""


@dataclass(frozen=True)
class Sheet:
    key: str
    title: str
    about: str
    columns: tuple[Column, ...]
    also: tuple[str, ...] = ()


C = Column
SHEETS = (
    Sheet("jobs", "Jobs", "One row per job. The only sheet you need to start.", (
        C("id", "Job number", "job", True, ("job", "job #", "job no", "job id", "number", "project number", "project #")),
        C("name", "Job name", required=True, also=("name", "project", "project name")),
        C("pm", "Project manager", required=True, also=("pm", "run by", "manager", "assigned to")),
        C("stage", "Stage", "stage", also=("status", "phase"), note="Lead, Quote, Scheduled, In progress or Closeout. Finished and cancelled jobs are left out."),
        C("client", "Client", also=("customer", "homeowner", "buyer", "client name")),
        C("clientEmail", "Client email", "email", also=("customer email", "buyer email", "homeowner email", "email")),
        C("address", "Address", also=("site address", "job address", "location")),
        C("contract", "Contract", "money", also=("contract value", "contract amount", "contract price", "price", "value", "amount")),
        C("hoursThisWeek", "PM hours this week", "number", also=("hours this week", "hours", "pm hours")),
        C("lastClientUpdate", "Last client update", "past", also=("last update", "last contact"), note="After 4 days without one, an update is drafted."),
        C("quoteDue", "Quote due", "date", also=("quote due date", "bid due")),
        C("closing", "Closing date", "date", also=("closing", "close date")),
        C("permitId", "Permit number", also=("permit", "permit #", "permit no")),
        C("permitExpires", "Permit expires", "date", also=("permit expiration", "permit expiry")),
        C("permitEmail", "Permit office email", "email", also=("permit email",)),
        C("inspection", "Next inspection", also=("inspection",)),
        C("inspectionDate", "Inspection date", "date"),
        C("inspectionWho", "Who meets the inspector", also=("inspection who", "met by")),
        C("lot", "Lot", also=("community", "lot / community")),
        C("lender", "Lender", also=("bank", "construction lender"), note="With a lender, finished milestones become draw requests instead of invoices."),
        C("lenderEmail", "Lender email", "email", also=("bank email", "draw email")),
        C("slackChannel", "Slack channel", also=("slack", "channel")),
    ), ("job", "job list", "projects", "project list")),
    Sheet("milestones", "Milestones", "The schedule. Late dates, progress and billing come from here.", (
        C("job", "Job number", "job", True, ("job", "job #", "job no", "job id")),
        C("name", "Milestone", required=True, also=("name", "phase", "task", "step")),
        C("planned", "Planned", "date", True, ("planned date", "due", "due date", "date", "target", "finish")),
        C("done", "Done", "past", also=("done date", "completed", "date completed", "actual", "finished"), note="The date it was finished. Leave blank until then."),
        C("billPct", "Bill %", "percent", also=("bill percent", "billing %", "draw %", "percent", "%"), note="Share of the contract billed when it is done."),
        C("invoiced", "Billed", "yes", also=("invoiced", "billed?", "invoiced?", "drawn"), note="Yes or No. Blank means No, so a finished milestone gets an invoice draft."),
    ), ("schedule", "phases", "milestone")),
    Sheet("people", "People", "Project managers and the owner. Anyone who runs a job is added for you.", (
        C("name", "Name", required=True, also=("person", "full name")),
        C("role", "Role", "role", also=("title", "position"), note="Project manager, Superintendent or Owner."),
        C("hours", "Hours a week", "number", also=("capacity", "hours", "hours per week"), note=f"Blank means {DEFAULT_HOURS}."),
        C("slack", "Slack", also=("slack name", "slack handle")),
    ), ("team", "staff", "project managers")),
    Sheet("subs", "Subs", "Subcontractors and when their insurance ends.", (
        C("name", "Company", required=True, also=("sub", "name", "subcontractor", "company name", "trade partner", "vendor")),
        C("trade", "Trade", also=("type",)),
        C("contact", "Contact", also=("contact name",)),
        C("slack", "Slack channel", also=("slack", "channel")),
        C("coiExpires", "Insurance ends", "date", also=("coi expires", "coi", "insurance", "insurance expires", "coi expiration", "certificate expires")),
    ), ("subcontractors", "trades", "trade partners", "vendors")),
    Sheet("bookings", "Bookings", "Which sub is on which job, and when.", (
        C("sub", "Sub", required=True, also=("company", "subcontractor", "crew", "trade partner")),
        C("job", "Job number", "job", True, ("job", "job #", "job no", "job id")),
        C("date", "Date", "date", True, ("day", "start", "start date")),
        C("task", "Work", also=("task", "description", "scope")),
    ), ("crew", "crews", "sub schedule", "crew schedule")),
    Sheet("lienWaivers", "Lien waivers", "Waivers you need before a payment.", (
        C("sub", "Sub", required=True, also=("company", "subcontractor")),
        C("job", "Job number", "job", True, ("job", "job #", "job no", "job id")),
        C("received", "Received", "yes", also=("received?", "in")),
        C("neededFor", "Needed for", also=("for", "payment")),
    ), ("waivers", "lien waiver", "liens")),
    Sheet("selections", "Selections", "Choices the client still has to make.", (
        C("job", "Job number", "job", True, ("job", "job #", "job no", "job id")),
        C("item", "Selection", required=True, also=("item", "choice")),
        C("due", "Due", "date", True, ("due date", "needed by")),
        C("done", "Chosen", "yes", also=("done", "selected", "complete")),
    ), ("client selections", "buyer selections")),
    Sheet("orders", "Orders", "Long-lead materials and when they must be on site.", (
        C("job", "Job number", "job", True, ("job", "job #", "job no", "job id")),
        C("item", "Material", required=True, also=("item", "order", "product")),
        C("needBy", "Needed on site", "date", True, ("need by", "needed by", "on site by", "delivery date")),
        C("leadDays", "Lead time (days)", "days", True, ("lead days", "lead time", "days")),
        C("vendor", "Vendor", also=("supplier",)),
        C("vendorEmail", "Vendor email", "email", also=("supplier email",)),
        C("ordered", "Ordered", "yes", also=("ordered?", "placed")),
    ), ("materials", "long lead", "purchase orders")),
)
README = "Read me"


def words(value: Any) -> str:
    """'Job #' and 'job_#' and ' JOB  # ' are one heading."""
    return " ".join(re.sub(r"[_\-.:*()]+", " ", str(value)).lower().split())


SHEET_NAMES = {words(n): s for s in SHEETS for n in (*s.also, s.title)}

STAGE_NAMES = {"lead": "Lead", "quote": "Quote", "scheduled": "Scheduled", "in-progress": "In progress", "closeout": "Closeout"}
STAGES = {
    "lead": "lead", "new": "lead", "prospect": "lead", "inquiry": "lead",
    "quote": "quote", "quoted": "quote", "quoting": "quote", "estimate": "quote", "estimating": "quote", "bid": "quote", "bidding": "quote", "proposal": "quote",
    "scheduled": "scheduled", "sold": "scheduled", "signed": "scheduled", "won": "scheduled", "pre construction": "scheduled", "preconstruction": "scheduled",
    "in progress": "in-progress", "active": "in-progress", "open": "in-progress", "started": "in-progress", "under construction": "in-progress", "construction": "in-progress",
    "closeout": "closeout", "close out": "closeout", "punch": "closeout", "punch list": "closeout",
}
# Rows with these stages are finished work, so the morning check has nothing to do for them.
OVER = {"done", "complete", "completed", "closed", "finished", "lost", "cancelled", "canceled", "archived", "dead"}
ROLES = {"project manager": "Project manager", "pm": "Project manager", "superintendent": "Superintendent", "super": "Superintendent", "owner": "Owner"}
YES = {"yes", "y", "true", "x", "✓", "✔", "1", "done"}
NO = {"no", "n", "false", "0", "-", "–"}


# ---------------------------------------------------------------------------
# One cell at a time. Each reader returns a clean value or raises ValueError with what to fix.


def text(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)  # Excel stores 1042 as 1042.0
    if isinstance(value, datetime):
        value = value.date().isoformat()
    # One line, with no angle brackets: names end up in Slack messages, where <!channel> would ping everyone.
    clean = " ".join("".join(c if c.isprintable() else " " for c in str(value)).replace("<", "").replace(">", "").split())
    if len(clean) > MAX_TEXT:
        raise ValueError(f"is longer than {MAX_TEXT} characters")
    return clean


def job_number(value: Any) -> str:
    clean = text(value).replace("/", "-").replace("\\", "-")  # it becomes part of a web address
    if not any(c.isalnum() for c in clean) or len(clean) > 30:
        raise ValueError(f"“{clean[:40]}” is not a job number. Use up to 30 letters and digits")
    return clean


_DATES = ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d-%b-%Y", "%d-%b-%y")


def day(value: Any) -> str:
    found: date | None = None
    if isinstance(value, datetime):
        found = value.date()
    elif isinstance(value, date):
        found = value
    elif isinstance(value, str):
        raw = value.strip()
        raw = re.sub(r"[ T]\d{1,2}:\d{2}.*$", "", raw)
        for pattern in _DATES:
            try:
                found = datetime.strptime(raw, pattern).date()
                break
            except ValueError:
                continue
    if found is None:
        raise ValueError(f"“{str(value)[:40]}” is not a date. Write it like 3/14/2027")
    if not 2000 <= found.year <= 2100:
        raise ValueError(f"has the year {found.year}")
    return found.isoformat()


def number(value: Any) -> float:
    if isinstance(value, str):
        value = value.strip().replace("$", "").replace(",", "")
    try:
        out = math.nan if isinstance(value, (bool, date)) else float(value)
    except (TypeError, ValueError):
        out = math.nan
    if not math.isfinite(out):
        raise ValueError(f"“{str(value)[:40]}” is not a number")
    if out < 0:
        raise ValueError("can't be negative")
    if out > 1e10:
        raise ValueError("is too large")
    return out


def tidy(value: float) -> int | float:
    return int(value) if value == int(value) else round(value, 2)


def percent(value: Any) -> float:
    """'20%', 20 and Excel's 0.2 all mean 20%."""
    written = isinstance(value, str) and value.strip().endswith("%")
    n = number(value.strip()[:-1] if written else value)
    share = n / 100 if written or n > 1 else n
    if share > 1:
        raise ValueError("is more than 100%")
    return round(share, 6)


def yes(value: Any) -> bool:
    if isinstance(value, (date, datetime)):
        return True  # a date under "Ordered" means it was
    word = words(text(value)) or "-"
    if word in YES:
        return True
    if word in NO:
        return False
    raise ValueError(f"“{text(value)[:40]}” should be Yes or No")


def email(value: Any) -> str:
    clean = text(value).removeprefix("mailto:")
    if not re.fullmatch(r"[^\s@,;:\"'()\\]+@[^\s@,;:\"'()\\]+\.[^\s@,;:\"'()\\]+", clean):
        raise ValueError(f"“{clean[:60]}” is not one email address")
    return clean


def stage(value: Any) -> str:
    word = words(text(value))
    if word in OVER:
        return "over"
    if word not in STAGES:
        raise ValueError(f"“{text(value)[:40]}” is not a stage. Use {', '.join(STAGE_NAMES.values())}, or Complete")
    return STAGES[word]


def role(value: Any) -> str:
    word = words(text(value))
    if word not in ROLES:
        raise ValueError(f"“{text(value)[:40]}” is not a role. Use Project manager, Superintendent or Owner")
    return ROLES[word]


def days(value: Any) -> int:
    n = number(re.sub(r"\s*days?$", "", value.strip(), flags=re.I) if isinstance(value, str) else value)
    if n != int(n) or n > 730:
        raise ValueError("should be a whole number of days, up to 730")
    return int(n)


READERS: dict[str, Callable[[Any], Any]] = {
    "text": text, "job": job_number, "date": day, "past": day, "number": lambda v: tidy(number(v)), "money": lambda v: round(number(v)),
    "percent": percent, "yes": yes, "email": email, "stage": stage, "role": role, "days": days,
}


# ---------------------------------------------------------------------------
# Files into rows

Rows = list[tuple[int, dict[str, Any]]]


def _blank(value: Any) -> bool:
    return value is None or isinstance(value, str) and not value.strip()


def _take(source: Iterable[Iterable[Any]]) -> list[tuple[Any, ...]]:
    """Rows up to just past the limit. Formatted but empty rows keep their number and don't count."""
    rows: list[tuple[Any, ...]] = []
    filled = 0
    for row in source:
        cells = tuple(row)[:MAX_COLUMNS]
        has_data = any(not _blank(c) for c in cells)
        rows.append(cells if has_data else ())
        filled += has_data
        if filled > MAX_ROWS + 10 or len(rows) > 100_000:
            break
    return rows


def _open(data: bytes) -> dict[str, list[tuple[Any, ...]]]:
    """Every sheet's cells, by sheet name."""
    if len(data) > MAX_BYTES:
        raise ImportProblems([TOO_BIG])
    if data[:4] == b"PK\x03\x04":
        return _open_excel(data)
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ImportProblems(["This is an older .xls file, or it has a password. In Excel choose File, Save As, and pick Excel Workbook (.xlsx) with no password."])
    if b"\x00" in data[:4096] and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise ImportProblems(["This is not a spreadsheet. Upload an Excel workbook (.xlsx) or a CSV file."])
    for encoding in ("utf-16",) if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "cp1252"):
        try:
            content = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ImportProblems(["The file's text could not be read. Save it as an Excel workbook (.xlsx) and try again."])
    head = content[:2000]
    delimiter = max(",;\t", key=head.count)
    try:
        rows = _take(csv.reader(io.StringIO(content), delimiter=delimiter))
    except csv.Error as error:
        raise ImportProblems(["The CSV file is damaged. Save it again, or use an Excel workbook (.xlsx)."]) from error
    return {"Jobs": rows}


def _open_excel(data: bytes) -> dict[str, list[tuple[Any, ...]]]:
    import openpyxl  # only needed while a workbook is being read or written

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            parts = z.infolist()
            loaded = [i for i in parts if i.filename.lower().endswith((".xml", ".rels")) and "/worksheets/sheet" not in i.filename.lower()]
            if sum(i.file_size for i in parts) > MAX_UNZIPPED or any(i.file_size > (MAX_STRINGS if "sharedstrings" in i.filename.lower() else MAX_PART) for i in loaded):
                raise ImportProblems(["The workbook is too large once opened. Copy just the job lists into a new workbook."])
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
        if len(book.worksheets) > MAX_SHEETS:
            raise ImportProblems([f"The workbook has more than {MAX_SHEETS} sheets. Copy just the job lists into a new workbook."])
        shown = [sheet for sheet in book.worksheets if sheet.sheet_state == "visible"]
        out: dict[str, list[tuple[Any, ...]]] = {}
        for sheet in shown:
            if words(sheet.title) not in SHEET_NAMES and len(shown) > 1:
                out[sheet.title] = []  # reported as not used, never read
                continue
            sheet.reset_dimensions()  # some programs record the wrong size
            out[sheet.title] = _take(sheet.iter_rows(max_col=MAX_COLUMNS, values_only=True))
        book.close()
        return out
    except ImportProblems:
        raise
    except Exception as error:  # openpyxl raises many types on a damaged file, and none of them help the person
        raise ImportProblems(["The workbook could not be opened. Open it in Excel, save it again as .xlsx, and retry."]) from error


@dataclass
class Reading:
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def problem(self, sheet: Sheet, row: int, message: str) -> None:
        self.problems.append(f"{sheet.title}, row {row}: {message}.")


def _header(sheet: Sheet, rows: list[tuple[Any, ...]]) -> tuple[int, dict[int, Column]] | None:
    """The first of the top rows that names the most known columns. People often put a title above it."""
    lookup = {words(name): c for c in sheet.columns for name in (*c.also, c.title)}
    best: tuple[int, dict[int, Column]] | None = None
    for at, row in enumerate(rows[:10]):
        found: dict[int, Column] = {}
        for exact in (True, False):  # a column with the real name wins over one that only resembles it
            for i, cell in enumerate(row):
                column = None if _blank(cell) else lookup.get(words(cell))
                if column and column not in found.values() and i not in found and (not exact or words(cell) == words(column.title)):
                    found[i] = column
        if found and (best is None or len(found) > len(best[1])):
            best = (at, found)
    return best


def _rows(sheet: Sheet, cells: list[tuple[Any, ...]], out: Reading, today: str) -> Rows:
    header = _header(sheet, cells)
    if header is None:
        if any(not _blank(c) for row in cells for c in row):
            out.problems.append(f"{sheet.title}: no column headings were found. The first row should name the columns, starting with {sheet.columns[0].title}.")
        return []
    at, columns = header
    missing = [c.title for c in sheet.columns if c.required and c not in columns.values()]
    if missing:
        out.problems.append(f"{sheet.title}: add {'a column' if len(missing) == 1 else 'columns'} named {' and '.join(missing)}.")
        return []
    ignored = [text(c)[:40] for i, c in enumerate(cells[at]) if i not in columns and not _blank(c) and len(str(c)) <= MAX_TEXT]
    if ignored:
        out.notes.append(f"{sheet.title}: these columns were not used: {', '.join(ignored[:12])}.")
    body = cells[at + 1 :]
    if sum(1 for row in body if row) > MAX_ROWS:
        out.problems.append(f"{sheet.title}: more than {MAX_ROWS:,} rows. Keep only current work in the file.")
        return []
    rows: Rows = []
    for n, row in enumerate(body, start=at + 2):
        if all(_blank(c) for c in row):
            continue
        values: dict[str, Any] = {}
        for i, column in columns.items():
            cell = row[i] if i < len(row) else None
            if _blank(cell):
                if column.required:
                    out.problem(sheet, n, f"{column.title} is empty")
                continue
            if isinstance(cell, str) and re.fullmatch(r"#(REF!|N/A|VALUE!|NAME\?|DIV/0!|NULL!|NUM!|ERROR!)", cell.strip()):
                out.problem(sheet, n, f"{column.title} has a formula error, {cell.strip()}")
                continue
            try:
                value = READERS[column.kind](cell)
                if column.kind == "past" and value > today:
                    raise ValueError(f"is in the future, {value}. Leave it blank until it happens")
                values[column.key] = value
            except ValueError as error:
                message = str(error)
                out.problem(sheet, n, f"{column.title}: {message}" if message.startswith("“") else f"{column.title} {message}")
        rows.append((n, values))
    return rows


# ---------------------------------------------------------------------------
# Rows into the Portfolio the Coordinator checks (src/portfolio/types.ts)


def slug(name: str) -> str:
    """An id that stays the same from one import to the next."""
    return "-".join("".join(c if c.isalnum() else " " for c in name.lower()).split())


class _Ids:
    """Different names that shorten to the same id get -2, -3."""

    def __init__(self, prefix: str = ""):
        self.prefix, self.by_name, self.taken = prefix, {}, set()

    def add(self, name: str) -> str:
        base = self.prefix + (slug(name) or "x")
        out, n = base, 2
        while out in self.taken:
            out, n = f"{base}-{n}", n + 1
        self.taken.add(out)
        self.by_name[words(name)] = out
        return out

    def get(self, name: str) -> str | None:
        return self.by_name.get(words(name))


def read_workbook(data: bytes, company: str, today: str) -> tuple[dict[str, Any], list[str]]:
    """The portfolio in ``data``, without its date, and notes on what was assumed. Raises ImportProblems."""
    cells = _open(data)
    out = Reading()
    found: dict[str, list[tuple[Any, ...]]] = {}
    unused = []
    for title, rows in cells.items():
        sheet = SHEET_NAMES.get(words(title))
        if sheet and sheet.key not in found:
            found[sheet.key] = rows
        elif words(title) != words(README):
            unused.append(title)
    if "jobs" not in found:
        if len(unused) == 1 and not found:
            found["jobs"] = cells[unused.pop()]  # one sheet with any name is the job list
        else:
            raise ImportProblems(["There is no sheet named Jobs. Name the sheet that lists your jobs “Jobs”."])
    if unused:
        out.notes.append(f"These sheets were not used: {', '.join(t[:40] for t in unused[:12])}.")
    rows = {s.key: _rows(s, found[s.key], out, today) if s.key in found else [] for s in SHEETS}
    portfolio = _portfolio(rows, company, out)
    if out.problems:
        more = len(out.problems) - MAX_PROBLEMS
        raise ImportProblems(out.problems[:MAX_PROBLEMS] + ([f"And {more} more."] if more > 0 else []))
    return portfolio, out.notes


def _portfolio(rows: dict[str, Rows], company: str, out: Reading) -> dict[str, Any]:
    sheet = {s.key: s for s in SHEETS}

    people_ids = _Ids("p-")  # never the same as "all", "mine" or a teammate's email
    people: dict[str, dict[str, Any]] = {}

    def person(name: str, job_role: str = "Project manager", hours: float = DEFAULT_HOURS, slack: str = "") -> str:
        pid = people_ids.add(name)
        people[pid] = {"id": pid, "name": name, "role": job_role, "slack": slack or name, "capacityHours": hours}
        return pid

    for n, r in rows["people"]:
        if "name" not in r:
            continue
        if people_ids.get(r["name"]):
            out.problem(sheet["people"], n, f"{r['name']} is listed twice")
            continue
        if r.get("hours") == 0 and r.get("role", "Project manager") == "Project manager":
            out.problem(sheet["people"], n, "Hours a week can't be 0 for a project manager")
        person(r["name"], r.get("role", "Project manager"), r.get("hours", DEFAULT_HOURS), r.get("slack", ""))

    jobs: dict[str, dict[str, Any]] = {}
    known: dict[str, str] = {}  # job number as typed in any case -> job number
    over: set[str] = set()
    added, no_stage = [], 0
    for n, r in rows["jobs"]:
        if "id" not in r:
            continue
        jid, key = r["id"], r["id"].lower()
        if key in known or key in over:
            out.problem(sheet["jobs"], n, f"job {jid} is listed twice")
            continue
        if r.get("stage") == "over":
            over.add(key)
            continue
        known[key] = jid
        if "name" not in r or "pm" not in r:
            continue  # already reported
        pm = people_ids.get(r["pm"])
        if pm is None:
            pm = person(r["pm"])
            added.append(r["pm"])
        elif people[pm]["role"] != "Project manager":
            # An owner or superintendent who runs a job carries its work, so they count as its PM.
            people[pm]["role"] = "Project manager"
            people[pm]["capacityHours"] = people[pm]["capacityHours"] or DEFAULT_HOURS
        no_stage += "stage" not in r
        for a, b in (("permitId", "permitExpires"), ("inspection", "inspectionDate")):
            if (a in r) != (b in r):
                titles = {c.key: c.title for c in sheet["jobs"].columns}
                have, need = (a, b) if a in r else (b, a)
                out.problem(sheet["jobs"], n, f"{titles[have]} is filled in, so {titles[need]} is needed too")
        job: dict[str, Any] = {
            "id": jid, "name": r["name"], "address": r.get("address", ""), "client": r.get("client") or "Client",
            "clientEmail": r.get("clientEmail", ""), "pm": pm, "stage": r.get("stage", "in-progress"), "contract": r.get("contract", 0),
            "hoursThisWeek": r.get("hoursThisWeek", 0), "lastClientUpdate": r.get("lastClientUpdate", ""), "slackChannel": r.get("slackChannel", ""), "milestones": [],
        }
        if "permitId" in r and "permitExpires" in r:
            job["permit"] = {"id": r["permitId"], "expires": r["permitExpires"], **({"officeEmail": r["permitEmail"]} if "permitEmail" in r else {})}
        if "inspection" in r and "inspectionDate" in r:
            job["inspection"] = {"name": r["inspection"], "date": r["inspectionDate"], **({"who": r["inspectionWho"]} if "inspectionWho" in r else {})}
        if "lender" in r:
            job["lender"] = {"name": r["lender"], "email": r.get("lenderEmail", "")}
        job.update({k: r[k] for k in ("quoteDue", "closing", "lot") if k in r})
        jobs[jid] = job
    if len(jobs) > MAX_JOBS:
        out.problems.append(f"Jobs: {len(jobs)} open jobs, and the limit is {MAX_JOBS}.")
    if not jobs and not out.problems:
        out.problems.append("Jobs: no open jobs were found. Finished and cancelled jobs are left out.")

    def job_of(key: str, n: int, r: dict[str, Any]) -> dict[str, Any] | None:
        """The job a row belongs to. Rows for finished jobs are dropped with them."""
        if "job" not in r or r["job"].lower() in over:
            return None
        if r["job"].lower() not in known:
            out.problem(sheet[key], n, f"job {r['job']} is not on the Jobs sheet")
            return None
        return jobs.get(known[r["job"].lower()])

    steps: dict[str, _Ids] = {}
    for n, r in rows["milestones"]:
        job = job_of("milestones", n, r)
        if job is None or "name" not in r or "planned" not in r:
            continue
        ids = steps.setdefault(job["id"], _Ids())
        if ids.get(r["name"]):
            out.problem(sheet["milestones"], n, f"{r['name']} is listed twice for job {job['id']}. Give each one its own name")
            continue
        m = {"id": ids.add(r["name"]), "name": r["name"], "planned": r["planned"], "done": r.get("done")}
        if r.get("billPct"):
            m.update(billPct=r["billPct"], invoiced=r.get("invoiced", False))
        job["milestones"].append(m)
    for job in jobs.values():
        job["milestones"].sort(key=lambda m: m["planned"])
        billed = sum(m.get("billPct", 0) for m in job["milestones"])
        if billed and not job["contract"]:
            out.problems.append(f"Jobs: job {job['id']} needs a Contract, because its milestones have a Bill %.")
        if billed > 1.0001:
            out.problems.append(f"Milestones: Bill % for job {job['id']} adds up to {billed * 100:.4g}%. It can't be more than 100%.")

    sub_ids = _Ids("s-")
    subs = []
    for n, r in rows["subs"]:
        if "name" not in r:
            continue
        if sub_ids.get(r["name"]):
            out.problem(sheet["subs"], n, f"{r['name']} is listed twice")
            continue
        subs.append({
            "id": sub_ids.add(r["name"]), "name": r["name"], "trade": r.get("trade", ""), "contact": r.get("contact") or r["name"],
            "slack": r.get("slack", ""), "coiExpires": r.get("coiExpires", ""),
        })

    def sub_of(key: str, n: int, r: dict[str, Any]) -> str | None:
        if "sub" not in r:
            return None
        found = sub_ids.get(r["sub"])
        if found is None:
            out.problem(sheet[key], n, f"{r['sub']} is not on the Subs sheet")
        return found

    bookings, waivers = [], []
    for n, r in rows["bookings"]:
        job, sub = job_of("bookings", n, r), sub_of("bookings", n, r)
        if job and sub and "date" in r:
            bookings.append({"subId": sub, "jobId": job["id"], "date": r["date"], "task": r.get("task") or "Work"})
    for n, r in rows["lienWaivers"]:
        job, sub = job_of("lienWaivers", n, r), sub_of("lienWaivers", n, r)
        if job and sub:
            waivers.append({"subId": sub, "jobId": job["id"], "received": r.get("received", False), "neededFor": r.get("neededFor") or "Final payment"})
    for n, r in rows["selections"]:
        job = job_of("selections", n, r)
        if job and "item" in r and "due" in r:
            job.setdefault("selections", []).append({"item": r["item"], "due": r["due"], "done": r.get("done", False)})
    for n, r in rows["orders"]:
        job = job_of("orders", n, r)
        if job and all(k in r for k in ("item", "needBy", "leadDays")):
            job.setdefault("orders", []).append({
                "item": r["item"], "vendor": r.get("vendor") or "the vendor", "vendorEmail": r.get("vendorEmail", ""),
                "leadDays": r["leadDays"], "needBy": r["needBy"], "ordered": r.get("ordered", False),
            })

    if added:
        out.notes.append(f"Added as project managers with {DEFAULT_HOURS} hours a week, because they run jobs: {', '.join(added[:12])}.")
    if no_stage:
        out.notes.append(f"{no_stage} job{'' if no_stage == 1 else 's'} had no stage and {'is' if no_stage == 1 else 'are'} treated as In progress.")
    if over:
        out.notes.append(f"{len(over)} finished or cancelled job{'' if len(over) == 1 else 's'} left out.")
    for label, missing in (
        ("no milestones, so nothing can be late on them", [j["id"] for j in jobs.values() if not j["milestones"]]),
        ("no last client update, so quiet clients can't be spotted", [j["id"] for j in jobs.values() if not j["lastClientUpdate"] and j["stage"] != "lead"]),
        ("no client email, so their drafts have no address", [j["id"] for j in jobs.values() if not j["clientEmail"]]),
    ):
        if missing:
            shown = ", ".join(missing[:8]) + (f" and {len(missing) - 8} more" if len(missing) > 8 else "")
            out.notes.append(f"{len(missing)} job{' has' if len(missing) == 1 else 's have'} {label}: {shown}.")
    return {
        "company": company, "people": list(people.values()), "jobs": list(jobs.values()), "subs": subs,
        "bookings": sorted(bookings, key=lambda b: b["date"]), "lienWaivers": waivers,
    }


# ---------------------------------------------------------------------------
# The same format, written out


def rows_of(portfolio: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """A portfolio as the rows of each sheet."""
    people = {p["id"]: p["name"] for p in portfolio["people"]}
    subs = {s["id"]: s["name"] for s in portfolio["subs"]}
    jobs = portfolio["jobs"]

    def job_row(j: dict[str, Any]) -> dict[str, Any]:
        permit, inspection, lender = j.get("permit") or {}, j.get("inspection") or {}, j.get("lender") or {}
        return {
            **j, "pm": people[j["pm"]], "stage": STAGE_NAMES[j["stage"]],
            "permitId": permit.get("id"), "permitExpires": permit.get("expires"), "permitEmail": permit.get("officeEmail"),
            "inspection": inspection.get("name"), "inspectionDate": inspection.get("date"), "inspectionWho": inspection.get("who"),
            "lender": lender.get("name"), "lenderEmail": lender.get("email"),
        }

    return {
        "jobs": [job_row(j) for j in jobs],
        "milestones": [{**m, "job": j["id"]} for j in jobs for m in j["milestones"]],
        "people": [{**p, "hours": p["capacityHours"]} for p in portfolio["people"]],
        "subs": portfolio["subs"],
        "bookings": [{**b, "sub": subs[b["subId"]], "job": b["jobId"]} for b in portfolio["bookings"]],
        "lienWaivers": [{**w, "sub": subs[w["subId"]], "job": w["jobId"]} for w in portfolio["lienWaivers"]],
        "selections": [{**s, "job": j["id"]} for j in jobs for s in j.get("selections") or []],
        "orders": [{**o, "job": j["id"]} for j in jobs for o in j.get("orders") or []],
    }


def write_workbook(portfolio: dict[str, Any] | None = None) -> bytes:
    """A workbook in the import format: a blank template, or one filled in from ``portfolio``."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    filled = rows_of(portfolio) if portfolio else {}
    book = Workbook()
    guide = book.active
    guide.title = README
    guide.column_dimensions["A"].width, guide.column_dimensions["B"].width, guide.column_dimensions["C"].width = 18, 26, 90
    guide.append(["Fill in Jobs first. Every other sheet is optional, and you can add to it later. Dark headings are required."])
    guide.append([])
    guide.append(["Sheet", "Column", "What goes in it"])
    for cell in guide[3]:
        cell.font = Font(bold=True)
    for s in SHEETS:
        guide.append([s.title, "", s.about])
        guide.cell(guide.max_row, 1).font = Font(bold=True)
        for c in s.columns:
            if c.note or c.required:
                guide.append(["", c.title, " ".join(x for x in ("Required." if c.required else "", c.note) if x)])

    for s in SHEETS:
        page = book.create_sheet(s.title)
        page.freeze_panes = "A2"
        for i, c in enumerate(s.columns, start=1):
            head = page.cell(1, i, c.title)
            head.font = Font(bold=True, color="FFFFFF" if c.required else "221F1A")
            head.fill = PatternFill("solid", fgColor="221F1A" if c.required else "E4DECF")
            head.alignment = Alignment(vertical="center")
            letter = get_column_letter(i)
            page.column_dimensions[letter].width = max(len(c.title) + 3, 26 if c.kind in ("text", "email") else 13)
            options = {"yes": ["Yes", "No"], "stage": [*STAGE_NAMES.values(), "Complete"], "role": sorted(set(ROLES.values()))}.get(c.kind)
            if options:
                rule = DataValidation(type="list", formula1=f'"{",".join(options)}"', allow_blank=True)
                page.add_data_validation(rule)
                rule.add(f"{letter}2:{letter}{MAX_ROWS}")
        for n, row in enumerate(filled.get(s.key, []), start=2):
            for i, c in enumerate(s.columns, start=1):
                _write(page.cell(n, i), c.kind, row.get(c.key))
    book.active = 1 if portfolio else 0
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def _write(cell: Any, kind: str, value: Any) -> None:
    if value is None or value == "":
        return
    if kind in ("date", "past"):
        cell.value, cell.number_format = date.fromisoformat(value), "m/d/yyyy"
    elif kind == "yes":
        cell.value = "Yes" if value else "No"
    elif kind in ("number", "days", "money", "percent"):
        cell.value = value
        cell.number_format = {"money": "$#,##0", "percent": "0.##%"}.get(kind, "General")
    else:
        cell.value = value
        cell.data_type = "s"  # a name that starts with "=" stays a name, never a formula


def shift(portfolio: dict[str, Any], by: int) -> dict[str, Any]:
    """The same portfolio with every date moved by ``by`` days, so the example always looks current."""
    from datetime import timedelta

    def move(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: move(v) for k, v in value.items()}
        if isinstance(value, list):
            return [move(v) for v in value]
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return (date.fromisoformat(value) + timedelta(days=by)).isoformat()
        return value

    return move(portfolio)


def summary(portfolio: dict[str, Any]) -> str:
    def count(n: int, one: str) -> str:
        return f"{n} {one}{'' if n == 1 else 's'}"

    parts: Iterable[str] = (
        count(len(portfolio["jobs"]), "job"),
        count(sum(len(j["milestones"]) for j in portfolio["jobs"]), "milestone"),
        count(len(portfolio["subs"]), "sub"),
        count(len(portfolio["bookings"]), "booking"),
    )
    return ", ".join(parts)


# ---------------------------------------------------------------------------
# Reading a file someone uploaded. A few kilobytes can be built to unpack into gigabytes of
# cells, so it happens in a separate process that the system stops at a fixed memory and time.

READ_MEMORY = 400 * 1024 * 1024
READ_SECONDS = 20
_reading = threading.Lock()


def read_upload(data: bytes, company: str, today: str) -> tuple[dict[str, Any], list[str]]:
    """``read_workbook`` for a file from outside."""
    if len(data) > MAX_BYTES:
        raise ImportProblems([TOO_BIG])
    failed = ImportProblems(["This file takes too much time or memory to read. Copy just the job lists into a new workbook, then try again."])
    root = str(Path(__file__).resolve().parent.parent)
    with _reading:  # one at a time, so several uploads can't add up
        try:
            done = subprocess.run(
                [sys.executable, "-m", "dashboard.importer", company, today], input=data, capture_output=True, timeout=READ_SECONDS + 5,
                cwd=root, env={"PATH": os.environ.get("PATH", ""), "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
            )
            result = json.loads(done.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
            raise failed from error
    if "problems" in result:
        raise ImportProblems(result["problems"])
    return result["portfolio"], result["notes"]


def _limit() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (READ_SECONDS, READ_SECONDS))
        resource.setrlimit(resource.RLIMIT_AS, (READ_MEMORY, READ_MEMORY))
    except (ImportError, OSError, ValueError):
        pass  # not every system has both limits; the timeout still applies


if __name__ == "__main__":
    _limit()
    try:
        portfolio, notes = read_workbook(sys.stdin.buffer.read(), sys.argv[1], sys.argv[2])
        answer: dict[str, Any] = {"portfolio": portfolio, "notes": notes}
    except ImportProblems as error:
        answer = {"problems": error.problems}
    sys.stdout.write(json.dumps(answer))
