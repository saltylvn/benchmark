# The team workspace

Sign in and you land on `/work`. The Coordinator still decides what is on the list each morning. The workspace is where the team deals with it together. Demo visitors get their own private copy that nobody else sees.

## What a team can do

| Page | What it is for |
| --- | --- |
| **Work** | The shared list, filtered to your items or the whole team. Open one to read the draft, edit it, hand it to someone, add a note, approve it or move it to later. |
| **Jobs** | Every job, worst first. Each job page has its open items, next two weeks, milestones and contacts. |
| **People** | Each PM's load, who can sign in, and what each person may do. |
| **Activity** | Every approval, edit, handoff and note, with who and when. |

Open pages check for changes every 15 seconds. If you are typing, the page waits and offers a **Show the latest** button instead.

## The rules it keeps

- **You approve the words you read.** If a teammate edits a draft after you opened it, your approval is refused until you see the new version. The Overview page and the automation API follow the same rule.
- **Amounts are locked.** Invoices and draw requests can't be reworded, because code computes the amount.
- **Approvals are final.** A second approval changes nothing and posts nothing. Items moved to later can be reopened.
- **Email still leaves from your own mailbox.** After approval, **Open in my mail app** fills in the message. Benchmark does not send it.

## Approve from Slack

The morning brief posts to Slack, and its six most urgent open items follow in that message's thread. Each shows the full draft with **Approve** and **Later** buttons. Setup is in [DEPLOY.md](DEPLOY.md#approve-from-slack).

- **Same people, same rules.** Benchmark looks up the Slack account's email and applies the sign-in list and roles below. Members can press Later but not Approve. Guests from another company's workspace can do neither.
- **You approve the words you read.** If the draft changed after it was posted, the press is refused and the message is redrawn with the new version.
- **A message stays up to date when you press it.** An approval made on the website shows in Slack only when someone next presses that message. Nothing is approved or posted twice.
- **Later can be undone.** The message keeps its Approve button.

Everyone in the Slack channel can read these drafts, including invoice amounts, so use an internal channel.

## Set who can approve

| Setting | Effect |
| --- | --- |
| `ALLOWED_EMAILS` or `ALLOWED_EMAIL_DOMAINS` | Who can sign in. With neither set, any Google or Slack account can. Removing someone ends their access on their next click. |
| `ADMIN_EMAILS` | Who chooses roles, on the People page. New people start as members, who can prepare work but not approve it. With this unset, everyone who signs in can approve. |

Each person can say whose jobs they run on the People page. That decides what **My work** shows.

## Keep work after a restart

Render's free plan wipes the disk each time the site sleeps or redeploys. Set `DATABASE_URL` to any Postgres address and approvals, notes, edits and roles are kept there, in one row of a table named `benchmark_state` that the app creates.

`psycopg` is the one library this adds. It is the maintained Postgres driver for Python and is loaded only when `DATABASE_URL` is set. An ORM and migrations were skipped because the whole state is one small document.

To run the database tests locally, set `TEST_DATABASE_URL` to an empty test database. The tests erase it.

## Not doing

- Real job data. The list still comes from the sample builder until an import exists.
- Several companies in one deployment, or more than one server worker.
- Sending email or changing calendars.
- Email or push notifications for handoffs and notes.
- Editing a draft inside Slack. Each message links to the item in Benchmark.
