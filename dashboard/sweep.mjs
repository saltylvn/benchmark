// Built from src/export/sweep.ts by npm run build:sweep. Do not edit.

// src/export/sweep.ts
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

// src/portfolio/types.ts
var STAGES = [
  { id: "lead", label: "Lead" },
  { id: "quote", label: "Quote" },
  { id: "scheduled", label: "Scheduled" },
  { id: "in-progress", label: "In progress" },
  { id: "closeout", label: "Closeout" }
];

// src/agents/changes.ts
var STATUS_RANK = { "on-track": 0, "at-risk": 1, behind: 2 };
var STATUS_LABEL = { "on-track": "on track", "at-risk": "at risk", behind: "behind" };
var STAGE_RANK = new Map(STAGES.map((s, i) => [s.id, i]));
var STAGE_LABEL = new Map(STAGES.map((s) => [s.id, s.label.toLowerCase()]));
var TONE_RANK = { worse: 0, better: 1, news: 2 };
function diffSweeps(prev, curr) {
  const out = [];
  const before = new Map(prev.statuses.map((s) => [s.jobId, s]));
  const after = new Map(curr.statuses.map((s) => [s.jobId, s]));
  const names = new Map([...prev.workload, ...curr.workload].map((w) => [w.personId, w.name]));
  const who = (id) => (names.get(id) ?? id).split(" ")[0];
  const label = (s) => `${s.jobId} ${s.name}`;
  for (const s of curr.statuses) {
    const was = before.get(s.jobId);
    if (!was) {
      out.push({ kind: "job-new", tone: "news", jobId: s.jobId, owner: s.pm, title: `New job: ${label(s)}`, detail: `${who(s.pm)} owns it. Stage: ${STAGE_LABEL.get(s.stage)}.` });
      continue;
    }
    if (was.stage !== s.stage) {
      const forward = (STAGE_RANK.get(s.stage) ?? 0) > (STAGE_RANK.get(was.stage) ?? 0);
      out.push({
        kind: "stage",
        tone: forward ? "better" : "worse",
        jobId: s.jobId,
        owner: s.pm,
        title: `${label(s)} moved to ${STAGE_LABEL.get(s.stage)}`,
        detail: `Was ${STAGE_LABEL.get(was.stage)}.`
      });
    }
    if (was.pm !== s.pm) {
      out.push({ kind: "handoff", tone: "news", jobId: s.jobId, owner: s.pm, title: `${label(s)} handed to ${who(s.pm)}`, detail: `${who(was.pm)} had it.` });
    }
    const doneBefore = new Set(was.milestones.filter((m) => m.done).map((m) => m.id));
    for (const m of s.milestones.filter((x) => x.done && !doneBefore.has(x.id))) {
      out.push({
        kind: "milestone-done",
        tone: "better",
        jobId: s.jobId,
        owner: s.pm,
        title: `${m.name} done on ${label(s)}`,
        detail: `Now ${s.percent}% complete, up from ${was.percent}%.`
      });
    }
    if (was.status !== s.status) {
      const worse = STATUS_RANK[s.status] > STATUS_RANK[was.status];
      out.push({
        kind: "status",
        tone: worse ? "worse" : "better",
        jobId: s.jobId,
        owner: s.pm,
        title: `${label(s)} now ${STATUS_LABEL[s.status]}`,
        detail: `Was ${STATUS_LABEL[was.status]}. ${s.reason}`
      });
    }
  }
  for (const s of prev.statuses) {
    if (!after.has(s.jobId)) {
      out.push({ kind: "job-gone", tone: "news", jobId: s.jobId, owner: s.pm, title: `${label(s)} is off the board`, detail: `It was ${s.percent}% complete.` });
    }
  }
  const oldRisks = new Map(prev.risks.map((r) => [r.key, r]));
  const newRisks = new Map(curr.risks.map((r) => [r.key, r]));
  for (const r of curr.risks) {
    const was = oldRisks.get(r.key);
    if (!was) {
      out.push({ kind: "risk-new", tone: r.level === "blocked" ? "worse" : "news", jobId: r.jobId, owner: r.owner, title: r.title, detail: r.detail });
    } else if (was.level !== r.level) {
      const up = r.level === "blocked";
      out.push({
        kind: up ? "risk-escalated" : "risk-eased",
        tone: up ? "worse" : "better",
        jobId: r.jobId,
        owner: r.owner,
        title: `${up ? "Now blocked" : "No longer blocked"}: ${r.title}`,
        detail: r.detail
      });
    }
  }
  for (const r of prev.risks) {
    if (!newRisks.has(r.key)) out.push(cleared(r));
  }
  const items = out.map((c, i) => ({ c, i })).sort((a, b) => TONE_RANK[a.c.tone] - TONE_RANK[b.c.tone] || (a.c.jobId ?? "~").localeCompare(b.c.jobId ?? "~") || a.i - b.i).map(({ c }, i) => ({ id: `C${i + 1}`, ...c }));
  const counts = { worse: 0, better: 0, news: 0 };
  for (const c of items) counts[c.tone] += 1;
  return { since: prev.today, today: curr.today, counts, items };
}
function cleared(r) {
  return { kind: "risk-cleared", tone: "better", jobId: r.jobId, owner: r.owner, title: `Cleared: ${r.title}`, detail: "The morning sweep no longer finds it." };
}

// src/agents/coordinator.ts
var DAY_MS = 864e5;
var RULES = {
  /** Warn this many days before a sub's insurance certificate lapses. */
  coiWarnDays: 14,
  /** Warn this many days before a permit expires. */
  permitWarnDays: 21,
  /** A client without an update for this many days gets a drafted note. */
  clientUpdateDays: 4,
  /** Hours over capacity share that count as heavy. */
  heavyShare: 0.9,
  lightShare: 0.5,
  /** Buyer selections due within this many days get a drafted reminder. */
  selectionWarnDays: 7,
  /** Warn this many days before the last day to place a long-lead order. */
  orderWarnDays: 5,
  /** Days a closing needs after the last milestone (final inspection, CO, walkthrough). */
  closingBufferDays: 14
};
function daysBetween(from, to) {
  return Math.round((Date.parse(`${to}T00:00:00Z`) - Date.parse(`${from}T00:00:00Z`)) / DAY_MS);
}
function money(amount) {
  return `$${Math.round(amount).toLocaleString("en-US")}`;
}
function addDays(iso, days) {
  const d = /* @__PURE__ */ new Date(`${iso}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}
function waitingOnBuyer(j, item, today) {
  const word = item.toLowerCase();
  return (j.selections ?? []).some((x) => !x.done && x.item.toLowerCase().includes(word) && daysBetween(today, x.due) <= RULES.selectionWarnDays);
}
function when(days) {
  if (days === 0) return "today";
  if (days === 1) return "tomorrow";
  return days > 0 ? `in ${days} days` : `${-days} day${days === -1 ? "" : "s"} ago`;
}
function shortDate(iso) {
  const d = /* @__PURE__ */ new Date(`${iso}T00:00:00Z`);
  return d.toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" });
}
function nextLine(status, today) {
  const next = status.nextMilestone;
  if (!next) return "";
  if (daysBetween(next.planned, today) > 0) {
    return `Next up is ${next.name.toLowerCase()}. It is running behind the original plan, and I will confirm a new date with you this week.`;
  }
  return `Next up is ${next.name.toLowerCase()}, planned for ${shortDate(next.planned)}.`;
}
function jobStatus(job, today, risks) {
  const milestones = job.milestones.map((m) => {
    const late = m.done === null && daysBetween(m.planned, today) > 0 ? daysBetween(m.planned, today) : 0;
    const slipped = m.done !== null ? Math.max(0, daysBetween(m.planned, m.done)) : late;
    return { ...m, state: m.done ? "done" : late > 0 ? "late" : "upcoming", daysLate: slipped };
  });
  const weights = milestones.map((m) => m.billPct ?? 1 / milestones.length);
  const total = weights.reduce((a, b) => a + b, 0) || 1;
  const done = milestones.reduce((sum, m, i) => sum + (m.done ? weights[i] : 0), 0);
  const percent = Math.round(done / total * 100);
  const lateNow = milestones.filter((m) => m.state === "late");
  const daysLate = Math.max(0, ...lateNow.map((m) => m.daysLate));
  const blocked = risks.filter((r) => r.jobId === job.id && r.level === "blocked");
  const next = milestones.find((m) => !m.done) ?? null;
  let status = "on-track";
  let reason = next ? `Next: ${next.name} ${shortDate(next.planned)}.` : milestones.length ? "All milestones done." : "No milestones listed yet.";
  if (lateNow.length > 0) {
    status = "behind";
    reason = `${lateNow[0].name} is ${daysLate} day${daysLate === 1 ? "" : "s"} late.`;
  } else if (blocked.length > 0) {
    status = "at-risk";
    reason = blocked[0].title;
  }
  return {
    jobId: job.id,
    name: job.name,
    pm: job.pm,
    stage: job.stage,
    percent,
    status,
    reason,
    daysLate,
    nextMilestone: next ? { name: next.name, planned: next.planned } : null,
    milestones
  };
}
function sweepPortfolio(p) {
  const risks = [];
  const drafts = [];
  const steps = [];
  const job = (id) => p.jobs.find((j) => j.id === id);
  const person = (id) => p.people.find((x) => x.id === id);
  const add = (r) => {
    const risk = { ...r, id: `R${risks.length + 1}` };
    risks.push(risk);
    return risk;
  };
  const draft = (d) => drafts.push({ ...d, id: `D${drafts.length + 1}`, status: "draft" });
  let found = 0;
  for (const sub of p.subs) {
    const upcoming = p.bookings.filter((b) => b.subId === sub.id && daysBetween(p.today, b.date) >= 0);
    if (upcoming.length === 0) continue;
    const first = upcoming[0];
    const owner = job(first.jobId).pm;
    if (!sub.coiExpires) {
      found += 1;
      const r = add({
        key: `insurance:${sub.id}`,
        kind: "insurance",
        level: "watch",
        jobId: first.jobId,
        owner,
        title: `No insurance certificate on file for ${sub.name}`,
        detail: `Booked ${first.task.toLowerCase()} on ${first.jobId} ${shortDate(first.date)}, and no end date is recorded.`,
        due: first.date
      });
      draft({
        kind: "slack",
        riskId: r.id,
        owner,
        to: sub.slack || sub.name,
        jobId: first.jobId,
        task: "subNudge",
        subject: `Insurance certificate for ${first.jobId}`,
        body: `Hi ${sub.contact.replace(" (FAKE)", "")}, we don't have a current certificate of insurance on file for you. Can you send it before ${shortDate(first.date)} (${first.task.toLowerCase()} on ${first.jobId})? Thanks.`
      });
      continue;
    }
    const left = daysBetween(p.today, sub.coiExpires);
    if (left < 0 || daysBetween(sub.coiExpires, first.date) > 0) {
      found += 1;
      const r = add({
        key: `insurance:${sub.id}`,
        kind: "insurance",
        level: "blocked",
        jobId: first.jobId,
        owner,
        title: `${sub.name} insurance ${left < 0 ? "expired" : "lapses before their work"}`,
        detail: `Certificate ${left < 0 ? `expired ${shortDate(sub.coiExpires)}` : `ends ${shortDate(sub.coiExpires)}`}. Booked ${first.task.toLowerCase()} on ${first.jobId} ${shortDate(first.date)}. Not cleared to work.`,
        due: first.date
      });
      draft({
        kind: "slack",
        riskId: r.id,
        owner,
        to: sub.slack || sub.name,
        jobId: first.jobId,
        task: "subNudge",
        subject: `Insurance certificate for ${first.jobId}`,
        body: `Hi ${sub.contact.replace(" (FAKE)", "")}, we need a current certificate of insurance before ${shortDate(first.date)} (${first.task.toLowerCase()} on ${first.jobId}). Can you send it today? Thanks.`
      });
    } else if (left <= RULES.coiWarnDays) {
      found += 1;
      const r = add({
        key: `insurance:${sub.id}`,
        kind: "insurance",
        level: "watch",
        jobId: first.jobId,
        owner,
        title: `${sub.name} insurance ends ${when(left)}`,
        detail: `Certificate ends ${shortDate(sub.coiExpires)}. Next booking ${first.jobId} ${shortDate(first.date)}.`,
        due: sub.coiExpires
      });
      draft({
        kind: "slack",
        riskId: r.id,
        owner,
        to: sub.slack || sub.name,
        jobId: first.jobId,
        task: "subNudge",
        subject: "Insurance renewal",
        body: `Hi ${sub.contact.replace(" (FAKE)", "")}, your certificate of insurance on file ends ${shortDate(sub.coiExpires)}. Please send the renewal before then so ${first.jobId} stays on schedule.`
      });
    }
  }
  steps.push({ agent: "coordinator", check: "Insurance certificates for booked subs", looked: p.subs.length, found });
  found = 0;
  for (const j of p.jobs) {
    if (j.permit) {
      const left = daysBetween(p.today, j.permit.expires);
      const unfinished = j.milestones.some((m) => !m.done && daysBetween(j.permit.expires, m.planned) > 0);
      if (left <= RULES.permitWarnDays && unfinished) {
        found += 1;
        const r = add({
          key: `permit:${j.id}`,
          kind: "permit",
          level: left <= 7 ? "blocked" : "watch",
          jobId: j.id,
          owner: j.pm,
          title: `Permit ${j.permit.id} ${left < 0 ? "expired" : "expires"} ${when(left)}`,
          detail: `Work on ${j.name} is planned past ${shortDate(j.permit.expires)}. ${left < 0 ? "Work can't continue until it is renewed." : "File the extension now."}`,
          due: j.permit.expires
        });
        draft({
          kind: "email",
          riskId: r.id,
          owner: j.pm,
          to: j.permit.officeEmail ?? "",
          jobId: j.id,
          task: "permitCheck",
          subject: `Extension request, permit ${j.permit.id}, ${j.address}`,
          body: `Hello,

We are requesting an extension for permit ${j.permit.id} at ${j.address}. It ${left < 0 ? "expired" : "expires"} ${shortDate(j.permit.expires)} and work is scheduled through ${shortDate(j.milestones.at(-1).planned)}.

Thank you,
${person(j.pm).name}
${p.company}`
        });
      }
    }
    if (j.inspection && daysBetween(p.today, j.inspection.date) >= 0 && daysBetween(p.today, j.inspection.date) <= 2) {
      found += 1;
      add({
        key: `inspection:${j.id}`,
        kind: "inspection",
        level: "watch",
        jobId: j.id,
        owner: j.pm,
        title: `${j.inspection.name} ${daysBetween(p.today, j.inspection.date) === 0 ? "today" : shortDate(j.inspection.date)}`,
        detail: j.inspection.who ? `${j.inspection.who} meets the inspector.` : "Nobody is assigned to meet the inspector yet.",
        due: j.inspection.date
      });
    }
  }
  steps.push({ agent: "coordinator", check: "Permits and inspections", looked: p.jobs.length, found });
  found = 0;
  for (const w of p.lienWaivers.filter((x) => !x.received)) {
    found += 1;
    const j = job(w.jobId);
    const sub = p.subs.find((s) => s.id === w.subId);
    const final = j.milestones.find((m) => !m.done && m.billPct);
    const held = final ? j.contract * (final.billPct ?? 0) : 0;
    const r = add({
      key: `lien-waiver:${w.subId}:${j.id}:${w.neededFor}`,
      kind: "lien-waiver",
      level: "blocked",
      jobId: j.id,
      owner: j.pm,
      title: `${sub.name} lien waiver missing`,
      detail: `${w.neededFor} on ${j.name}${held ? ` (${money(held)})` : ""} cannot be collected until it arrives.`,
      due: final?.planned
    });
    draft({
      kind: "slack",
      riskId: r.id,
      owner: j.pm,
      to: sub.slack || sub.name,
      jobId: j.id,
      task: "lienChase",
      subject: `Lien waiver for ${j.id}`,
      body: `Hi ${sub.contact.replace(" (FAKE)", "")}, we still need your ${/^final/i.test(w.neededFor) ? "final lien waiver" : `lien waiver (${w.neededFor.toLowerCase()})`} for ${j.name} (${j.id}) so we can ${/^final/i.test(w.neededFor) ? "close out" : "release payment"}. Could you send it by tomorrow?`
    });
  }
  steps.push({ agent: "coordinator", check: "Lien waivers before final payments", looked: p.lienWaivers.length, found });
  found = 0;
  for (const j of p.jobs) {
    for (const m of j.milestones.filter((x) => x.done && x.billPct && !x.invoiced)) {
      found += 1;
      const amount = j.contract * m.billPct;
      const pct = Number((m.billPct * 100).toFixed(2));
      if (j.lender) {
        const r = add({
          key: `draw:${j.id}:${m.id}`,
          kind: "draw",
          level: "watch",
          jobId: j.id,
          owner: j.pm,
          title: `${j.name}: ${m.name} done, draw not requested`,
          detail: `${pct}% of ${money(j.contract)} = ${money(amount)} from ${j.lender.name}.`
        });
        draft({
          kind: "invoice",
          riskId: r.id,
          owner: j.pm,
          to: j.lender.email,
          jobId: j.id,
          amount,
          task: "drawRequest",
          subject: `Draw request: ${j.name}, ${m.name}`,
          body: `Hello,

Please process a draw for ${j.name}, ${j.address}. ${m.name} was completed ${shortDate(m.done)}. This draw is ${pct}% of the ${money(j.contract)} contract: ${money(amount)}.

Let us know when the draw inspection is scheduled and we will meet the inspector on site.

${person(j.pm).name}
${p.company}`
        });
      } else {
        const r = add({
          key: `invoice:${j.id}:${m.id}`,
          kind: "invoice",
          level: "watch",
          jobId: j.id,
          owner: j.pm,
          title: `${j.name}: ${m.name} done, not billed`,
          detail: `${pct}% of ${money(j.contract)} = ${money(amount)} ready to invoice.`
        });
        draft({
          kind: "invoice",
          riskId: r.id,
          owner: j.pm,
          to: j.clientEmail,
          jobId: j.id,
          amount,
          task: "invoiceDraft",
          subject: `Invoice: ${j.name}, ${m.name}`,
          body: `${m.name} was completed ${shortDate(m.done)}. Progress billing ${pct}% of the ${money(j.contract)} contract: ${money(amount)}.`
        });
      }
    }
  }
  steps.push({ agent: "coordinator", check: "Completed milestones not yet drawn or billed", looked: p.jobs.length, found });
  found = 0;
  for (const j of p.jobs.filter((x) => x.stage !== "lead" && x.lastClientUpdate)) {
    const quiet = daysBetween(j.lastClientUpdate, p.today);
    if (quiet < RULES.clientUpdateDays) continue;
    found += 1;
    const status = jobStatus(j, p.today, []);
    const r = add({
      key: `client-update:${j.id}`,
      kind: "client-update",
      level: "watch",
      jobId: j.id,
      owner: j.pm,
      title: `${j.client} has not heard from us in ${quiet} days`,
      detail: `${j.name} is ${status.percent}% complete. ${status.reason}`
    });
    const done = status.milestones.filter((m) => m.done).map((m) => m.name.toLowerCase());
    draft({
      kind: "email",
      riskId: r.id,
      owner: j.pm,
      to: j.clientEmail,
      jobId: j.id,
      task: "clientUpdate",
      subject: `${j.name} update`,
      body: `Hi ${j.client.split(" ")[0]},

Quick update on ${j.name}: ${done.length ? `${done.join(", ")} ${done.length === 1 ? "is" : "are"} done` : "work is underway"}, and we are ${status.percent}% through the project. ${nextLine(status, p.today)}

I will send the next update when that is complete.

${person(j.pm).name}`
    });
  }
  steps.push({ agent: "coordinator", check: "Clients waiting on an update", looked: p.jobs.length, found });
  found = 0;
  const seen = /* @__PURE__ */ new Map();
  for (const b of p.bookings.filter((x) => daysBetween(p.today, x.date) >= 0)) {
    const key = `${b.subId}|${b.date}`;
    seen.set(key, [...seen.get(key) ?? [], b]);
  }
  for (const [key, list] of seen) {
    if (new Set(list.map((x) => x.jobId)).size < 2) continue;
    found += 1;
    const sub = p.subs.find((s) => s.id === key.split("|")[0]);
    const [a, b] = [job(list[0].jobId), job(list.find((x) => x.jobId !== list[0].jobId).jobId)];
    const nextOpen = (j) => j.milestones.find((m) => !m.done)?.planned ?? "9999-12-31";
    const later = nextOpen(b) < nextOpen(a) ? a : nextOpen(a) < nextOpen(b) ? b : b;
    const keep = later === a ? b : a;
    const r = add({
      key: `double-booking:${key}`,
      kind: "double-booking",
      level: "blocked",
      jobId: later.id,
      owner: later.pm,
      title: `${sub.name} booked on two jobs ${shortDate(list[0].date)}`,
      detail: `${keep.id} (${person(keep.pm).name}) and ${later.id} (${person(later.pm).name}). ${keep.name} has the earlier milestone, so it keeps the crew.`,
      due: list[0].date
    });
    draft({
      kind: "slack",
      riskId: r.id,
      owner: later.pm,
      to: `${person(keep.pm).slack} ${person(later.pm).slack}`,
      jobId: later.id,
      task: "conflictResolution",
      subject: `${sub.name} double-booked`,
      body: `${sub.name} is booked on ${keep.id} and ${later.id} on ${shortDate(list[0].date)}. Proposal: ${keep.id} keeps the crew (earlier milestone), ${later.id} moves to the next open day. Reply here to confirm.`
    });
  }
  steps.push({ agent: "coordinator", check: "Subs booked on two jobs the same day", looked: p.bookings.length, found });
  found = 0;
  for (const j of p.jobs.filter((x) => x.quoteDue && daysBetween(p.today, x.quoteDue) <= 1)) {
    const left = daysBetween(p.today, j.quoteDue);
    if (left < 0 && j.stage !== "lead" && j.stage !== "quote") continue;
    found += 1;
    add({
      key: `quote-due:${j.id}`,
      kind: "quote-due",
      level: "watch",
      jobId: j.id,
      owner: j.pm,
      title: `Quote for ${j.name} ${left < 0 ? "was due" : "due"} ${when(left)}`,
      detail: `${money(j.contract)} estimate for ${j.client}.`,
      due: j.quoteDue
    });
  }
  steps.push({ agent: "coordinator", check: "Quotes due in the next day", looked: p.jobs.length, found });
  found = 0;
  for (const j of p.jobs) {
    const pending = (j.selections ?? []).filter((x) => !x.done && daysBetween(p.today, x.due) <= RULES.selectionWarnDays).sort((a, b) => a.due.localeCompare(b.due));
    if (pending.length === 0) continue;
    found += 1;
    const overdue = pending.filter((x) => daysBetween(p.today, x.due) < 0);
    const buyer = j.client.replace(" (FAKE)", "").split(" ")[0];
    const r = add({
      key: `selections:${j.id}`,
      kind: "selections",
      level: overdue.length ? "blocked" : "watch",
      jobId: j.id,
      owner: j.pm,
      title: `${j.name}: ${pending.length} buyer selection${pending.length === 1 ? "" : "s"} ${overdue.length ? "overdue" : "due this week"}`,
      detail: pending.map((x) => `${x.item} (${daysBetween(p.today, x.due) < 0 ? "was due" : "due"} ${shortDate(x.due)})`).join(", ") + ". Orders and crews wait on these.",
      due: pending[0].due
    });
    draft({
      kind: "email",
      riskId: r.id,
      owner: j.pm,
      to: j.clientEmail,
      jobId: j.id,
      task: "selectionNudge",
      subject: `${j.name}: selections needed to stay on schedule`,
      body: `Hi ${buyer},

To keep your home on schedule we need these selections from you:
${pending.map((x) => `- ${x.item}: ${daysBetween(p.today, x.due) < 0 ? `was due ${shortDate(x.due)}` : `due ${shortDate(x.due)}`}`).join("\n")}

Reply with your choices or pick a time at the design center, and I will place the orders the same day.

${person(j.pm).name}`
    });
  }
  steps.push({ agent: "coordinator", check: "Buyer selections due or overdue", looked: p.jobs.length, found });
  found = 0;
  for (const j of p.jobs) {
    for (const o of (j.orders ?? []).filter((x) => !x.ordered)) {
      const orderBy = addDays(o.needBy, -o.leadDays);
      const left = daysBetween(p.today, orderBy);
      if (left > RULES.orderWarnDays) continue;
      found += 1;
      const arrives = addDays(p.today, o.leadDays);
      const r = add({
        key: `order:${j.id}:${o.item}`,
        kind: "order",
        level: left < 0 ? "blocked" : "watch",
        jobId: j.id,
        owner: j.pm,
        title: left < 0 ? `${o.item} for ${j.name} not ordered: arrives ${-left} days late` : `Order ${o.item.toLowerCase()} for ${j.name} by ${shortDate(orderBy)}`,
        detail: `${o.leadDays}-day lead time from ${o.vendor}. Needed on site ${shortDate(o.needBy)}. Ordered today it arrives ${shortDate(arrives)}.${waitingOnBuyer(j, o.item, p.today) ? " The buyer's selection for it is still open." : ""}`,
        due: orderBy
      });
      draft({
        kind: "email",
        riskId: r.id,
        owner: j.pm,
        to: o.vendorEmail,
        jobId: j.id,
        task: "orderCheck",
        subject: `Order: ${o.item}, ${j.name}`,
        body: `Hello,

Please confirm price and earliest delivery for ${o.item.toLowerCase()} for ${j.name}, ${j.address}. We need delivery on site by ${shortDate(o.needBy)}. If that date is not possible, tell us the soonest you can deliver.

${person(j.pm).name}
${p.company}`
      });
    }
  }
  steps.push({ agent: "coordinator", check: "Long-lead orders against their need-by dates", looked: p.jobs.length, found });
  found = 0;
  const ownerPerson = p.people.find((x) => x.role === "Owner");
  for (const j of p.jobs.filter((x) => x.closing && x.milestones.some((m) => !m.done))) {
    const status = jobStatus(j, p.today, []);
    const last = j.milestones.at(-1);
    const projected = addDays(last.planned, status.daysLate);
    const room = daysBetween(projected, j.closing);
    if (room >= RULES.closingBufferDays) continue;
    found += 1;
    const r = add({
      key: `closing:${j.id}`,
      kind: "closing",
      level: room < 0 ? "blocked" : "watch",
      jobId: j.id,
      owner: j.pm,
      title: `${j.name} closing ${shortDate(j.closing)} at risk`,
      detail: `${last.name} projects to ${shortDate(projected)}${status.daysLate ? ` (${status.daysLate} days behind)` : ""}, leaving ${Math.max(room, 0)} of the ${RULES.closingBufferDays} days a closing needs.`,
      due: j.closing
    });
    draft({
      kind: "slack",
      riskId: r.id,
      owner: j.pm,
      to: [ownerPerson?.slack, person(j.pm).slack].filter(Boolean).join(" "),
      jobId: j.id,
      task: "closingCheck",
      subject: `Closing at risk: ${j.id}`,
      body: `${j.name} (${j.id}) projects to finish ${shortDate(projected)}; closing is ${shortDate(j.closing)}. Options: add a crew to ${status.nextMilestone?.name.toLowerCase() ?? "the next phase"}, or agree a new closing date with the buyer and lender this week. Reply with a call and I will draft the note.`
    });
  }
  steps.push({ agent: "coordinator", check: "Closing dates against the schedule", looked: p.jobs.length, found });
  const statuses = p.jobs.map((j) => jobStatus(j, p.today, risks));
  for (const s of statuses.filter((x) => x.status === "behind")) {
    add({
      key: `late-milestone:${s.jobId}`,
      kind: "late-milestone",
      level: "blocked",
      jobId: s.jobId,
      owner: s.pm,
      title: `${s.name} is behind`,
      detail: s.reason
    });
  }
  const workload = p.people.filter((x) => x.role === "Project manager").map((x) => {
    const jobs = p.jobs.filter((j) => j.pm === x.id);
    const hours = jobs.reduce((sum, j) => sum + j.hoursThisWeek, 0);
    const share = hours / x.capacityHours;
    return {
      personId: x.id,
      name: x.name,
      jobs: jobs.map((j) => j.id),
      hours,
      capacity: x.capacityHours,
      openRisks: risks.filter((r) => r.owner === x.id).length,
      load: share >= RULES.heavyShare ? "heavy" : share < RULES.lightShare ? "light" : "ok"
    };
  });
  found = 0;
  const heaviest = [...workload].sort((a, b) => b.hours / b.capacity - a.hours / a.capacity)[0];
  const lightest = [...workload].sort((a, b) => a.hours / a.capacity - b.hours / b.capacity)[0];
  if (heaviest.load === "heavy" && lightest.load === "light") {
    const movable = p.jobs.filter((j) => j.pm === heaviest.personId && (j.stage === "lead" || j.stage === "quote")).sort((a, b) => a.hoursThisWeek - b.hoursThisWeek)[0];
    if (movable) {
      found += 1;
      const r = add({
        key: `workload:${heaviest.personId}`,
        kind: "workload",
        level: "watch",
        owner: heaviest.personId,
        jobId: movable.id,
        title: `${heaviest.name} is at ${heaviest.hours} of ${heaviest.capacity} hours`,
        detail: `${lightest.name} has ${lightest.capacity - lightest.hours} hours free. ${movable.name} is early-stage and easy to hand over.`
      });
      draft({
        kind: "reassign",
        riskId: r.id,
        owner: heaviest.personId,
        to: `${person(heaviest.personId).slack} ${person(lightest.personId).slack}`,
        jobId: movable.id,
        task: "reassign",
        subject: `Hand ${movable.id} to ${lightest.name}`,
        body: `Proposal: ${lightest.name} takes ${movable.name} (${movable.id}, ${movable.hoursThisWeek} h this week). ${heaviest.name} drops to ${heaviest.hours - movable.hoursThisWeek} h; ${lightest.name} goes to ${lightest.hours + movable.hoursThisWeek} h.`
      });
    }
  }
  steps.push({ agent: "coordinator", check: "PM workload against capacity", looked: workload.length, found });
  return {
    today: p.today,
    company: p.company,
    statuses,
    risks,
    drafts,
    workload,
    steps,
    digest: buildDigest(p, statuses, risks, drafts)
  };
}
function buildDigest(p, statuses, risks, drafts) {
  const count = (s) => statuses.filter((x) => x.status === s).length;
  const name = (id) => p.people.find((x) => x.id === id)?.name.split(" ")[0] ?? id;
  const lines = [
    `*${p.company} \xB7 morning status, ${shortDate(p.today)}*`,
    `${statuses.length} jobs: ${count("on-track")} on track, ${count("at-risk")} at risk, ${count("behind")} behind. ${drafts.length} drafts waiting for approval.`,
    "",
    ...STAGES.flatMap((stage) => {
      const rows = statuses.filter((s) => s.stage === stage.id);
      if (rows.length === 0) return [];
      return [
        `_${stage.label}_`,
        ...rows.map((s) => `\u2022 ${s.jobId} ${s.name} (${name(s.pm)}) ${s.percent}% \xB7 ${s.status.replace("-", " ")} \xB7 ${s.reason}`)
      ];
    }),
    "",
    "*Blocked*",
    ...risks.filter((r) => r.level === "blocked").map((r) => `\u2022 ${r.title} \u2192 ${name(r.owner)}`)
  ];
  return lines.join("\n");
}

// src/export/sweep.ts
function episode(r, p, sweep) {
  const draft = sweep.drafts.find((d) => d.riskId === r.id);
  const job = p.jobs.find((j) => j.id === r.jobId);
  const known = [r.key, r.level];
  switch (r.kind) {
    // Money is asked for once per amount, however the rest of the draft reads.
    case "invoice":
    case "draw":
      return [...known, String(draft?.amount)];
    // These drafts are reworded as days pass, so they are known by the fact behind them.
    case "insurance":
      return [...known, p.subs.find((s) => r.key === `insurance:${s.id}`)?.coiExpires ?? ""];
    case "client-update":
      return [...known, job?.lastClientUpdate ?? ""];
    case "closing":
      return [...known, job?.closing ?? "", job?.milestones.find((m) => !m.done)?.name ?? ""];
    case "late-milestone":
      return [...known, sweep.statuses.find((s) => s.jobId === r.jobId)?.nextMilestone?.name ?? ""];
    default:
      return [...known, r.due ?? "", draft?.to ?? "", draft?.body ?? ""];
  }
}
function withStableIds(sweep, p) {
  const taken = /* @__PURE__ */ new Set();
  const ids = /* @__PURE__ */ new Map();
  for (const r of sweep.risks) {
    const base = createHash("sha256").update(JSON.stringify(episode(r, p, sweep))).digest("hex").slice(0, 12);
    let id = base;
    for (let n = 2; taken.has(id); n += 1) id = `${base}-${n}`;
    taken.add(id);
    ids.set(r.id, id);
  }
  return {
    ...sweep,
    risks: sweep.risks.map((r) => ({ ...r, id: `R-${ids.get(r.id)}` })),
    drafts: sweep.drafts.map((d) => ({ ...d, id: `D-${ids.get(d.riskId)}`, riskId: `R-${ids.get(d.riskId)}` }))
  };
}
function runSweep({ data, before }) {
  const sweep = sweepPortfolio(data);
  return {
    sweep: withStableIds(sweep, data),
    changes: before ? diffSweeps(sweepPortfolio(before), sweep) : null
  };
}
if (true) {
  process.stdout.write(JSON.stringify(runSweep(JSON.parse(readFileSync(0, "utf8")))));
}
export {
  runSweep,
  withStableIds
};
