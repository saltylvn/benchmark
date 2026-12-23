# The team workspace

Sign in and you land on `/work`. The Coordinator still decides what is on the list each morning. The workspace is where the team deals with it together. Demo visitors get their own private copy that nobody else sees.

## What a team can do

| Page | What it is for |
| --- | --- |
| **Work** | The shared list, filtered to your items or the whole team. Open one to read the draft, edit it, hand it to someone with a note, approve it or move it to later. Search covers drafts and notes too. |
| **Jobs** | Every job, worst first. Each job page has its open items, what has happened so far, the next two weeks, milestones and contacts. |
| **People** | Each PM's load, who can sign in, and what each person may do. |
| **Activity** | What is new for you, then every approval, edit, handoff and note, with who and when. |

Open pages check for changes every 15 seconds. If you are typing, or the item on screen would change, the page waits and offers a **Show the latest** button instead. That button keeps what you typed.

## How people hear about work

When someone hands you an item, the count beside **Activity** goes up, the browser tab shows it, and the item is marked in your list with who sent it. Opening the item shows their note and clears the alert. You also hear when a teammate notes, approves, moves or sends something you hold or have worked on, so whoever handed it over knows it was dealt with.

A person who shares a project manager's name is asked on their first visit whether they are that person. Until someone says yes, work under that name is marked "hasn't signed in".

## From approved to sent

Benchmark does not send email. An approved email or invoice moves to **To send** and stays in its holder's count until someone presses **Mark as sent**. An approval can be undone until the message is in Slack or marked sent, and "sent" can be taken back too.

## The rules it keeps

- **You approve the words you read.** If a teammate edits a draft after you opened it, or the list was updated and that item is now something else, your approval is refused until you see the new version. The Overview page and the automation API follow the same rule.
- **Amounts are locked.** Invoices and draw requests can't be reworded, because code computes the amount.
- **Nothing posts twice.** A second approval changes nothing. If Slack gives no clear answer, the item is held until someone looks in the channel and says whether the message is there.
- **A message in Slack is final.** Everything else can be undone by someone who can approve.
- **Unsaved words are never dropped quietly.** Pressing another button while an edit or note is unsaved asks first. If two people edit one draft, the second keeps their words in the editor, with the first person's version shown above.
- **Email still leaves from your own mailbox.** After approval, **Open in my mail app** fills in the message. Benchmark does not send it.

## Approve from Slack

The morning brief posts to Slack, and its six most urgent open items follow in that message's thread. Each shows the full draft with **Approve** and **Later** buttons. Setup is in [DEPLOY.md](DEPLOY.md#approve-from-slack).

- **Same people, same rules.** Benchmark looks up the Slack account's email and applies the sign-in list and roles below. Members can press Later but not Approve. Guests from another company's workspace can do neither.
- **You approve the words you read.** If the draft changed after it was posted, the press is refused and the message is redrawn with the new version.
- **A message stays up to date when you press it.** An approval made on the website shows in Slack only when someone next presses that message. Nothing is approved or posted twice.
- **Later can be undone.** The message keeps its Approve button.
- **Undo is on the website.** An approved email or invoice can be undone there. The old Slack message still says approved, and the item can come back with fresh buttons in the next morning brief if it is among the six most urgent.
- **An unclear answer from Slack holds the item.** The message says so and drops its buttons until someone checks the channel and settles it on the website.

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

- Editing jobs in the app. They come from the sample builder, or from your spreadsheet: see [IMPORT.md](IMPORT.md).
- Carrying holds and the To send list from one sample day to the next. The sample list starts fresh each day it is exported. Imported jobs do carry over.
- Several companies in one deployment, or more than one server worker.
- Sending email or changing calendars.
- Email, phone or Slack notifications. Alerts show inside the app and on its browser tab.
- Editing a draft inside Slack. Each message links to the item in Benchmark.
