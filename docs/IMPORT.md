# Import your own jobs

Open **Jobs → Import your jobs** in the workspace (`/work/import`) and upload an Excel workbook (`.xlsx`) or a CSV. From then on the morning check runs on your jobs, with that day's date. Demo visitors can try it too: their import is private to their browser session and is never saved to disk.

The page has three files to start from: a **blank template**, a **filled-in example** with dates around today, and, once you have imported, **your jobs as they are now** to change and upload again.

## The spreadsheet

| Sheet | Needed? | What the check gets from it |
| --- | --- | --- |
| **Jobs** | Yes: Job number, Job name, Project manager | Quiet clients, permits, inspections, quotes, closings |
| **Milestones** | No | Late work, percent complete, invoices and draw requests |
| **People** | No | Workload. Anyone who runs a job is added with 40 hours a week |
| **Subs**, **Bookings** | No | Insurance that lapses before the work, double-booked crews |
| **Lien waivers**, **Selections**, **Orders** | No | Payments held up, client choices, long-lead materials |

- A file with one sheet is read as the job list, whatever the sheet is called. A CSV is always the job list.
- Common names for a column work too, such as *Customer* for *Client*. The import page lists every column.
- Dates are read the US way: `3/4/2027` is March 4.
- **Billed** left blank means *No*, so a finished milestone gets an invoice draft. Fill it in for work you have already billed.
- Jobs marked Complete, Closed, Lost or Cancelled are left out, along with their rows.

If anything can't be read, nothing is imported, and the page lists each problem by sheet and row. Notes on what was assumed stay on the import page.

## What carries over from day to day

| What | How long it lasts |
| --- | --- |
| Handoffs, notes and edited drafts | Until the item itself changes |
| An approval | 7 days. If the spreadsheet still shows the problem after that, it comes back |
| An approved email | It stays under **To send** until someone marks it sent. The 7 days start then |
| An approved invoice or draw request | For good, so the same amount is never asked for twice |
| Moved to later | Until the next morning |

An item is the same item while its facts are the same. If a new import changes what a draft says, it needs a fresh approval. The exceptions are client updates, insurance reminders and closing dates, whose wording moves with the calendar.

If an approved invoice's amount or milestone name changes, a new invoice appears that names the approved one, because only you know whether it is the same work.

## Who can import

Approvers and admins. Import stays off for signed-in teammates until `ALLOWED_EMAILS` or `ALLOWED_EMAIL_DOMAINS` is set, because without them anyone with a Google or Slack account can sign in and would see your clients.

On Render's free plan, set `DATABASE_URL` as well, or the import is wiped each time the site restarts.

## How it works

The rules stay in one place. `npm run build:sweep` bundles the TypeScript Coordinator into `dashboard/sweep.mjs`, and the dashboard runs it with Node once per day and per import. Render's Python runtime [includes Node](https://render.com/docs/native-runtimes). A test fails if the bundle is out of date.

Each upload is read in a separate process with a memory and time limit, since a small workbook can be built to unpack into gigabytes.

`openpyxl` is the maintained library for reading and writing `.xlsx` files. pandas was skipped as far larger than this needs. `tzdata` only supplies time zone data.

## Not doing

- Merging two files, or editing jobs in the app. The spreadsheet is the source, and each upload replaces the list.
- Live sync with Google Sheets, Procore or Buildertrend.
- Several companies on one site.
