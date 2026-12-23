import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { describe, it } from "node:test";

import { build } from "esbuild";

import { addDays } from "../src/agents/coordinator.js";
import { runSweep } from "../src/export/sweep.js";
import { PORTFOLIO, PORTFOLIO_YESTERDAY } from "../src/fixtures/portfolio.js";
import type { Portfolio } from "../src/portfolio/types.js";

const clone = (): Portfolio => structuredClone(PORTFOLIO);
const ids = (p: Portfolio) => new Map(runSweep({ data: p, before: null }).sweep.risks.map((r) => [r.key, r.id]));

describe("the check for imported jobs", () => {
  it("keeps an issue's id when other issues come and go around it", () => {
    const before = ids(PORTFOLIO);
    const p = clone();
    p.subs = p.subs.filter((s) => s.id !== "brightspark"); // was the first risk, so every D1-style id would shift
    p.bookings = p.bookings.filter((b) => b.subId !== "brightspark");
    const after = ids(p);
    assert.ok(after.size > 5);
    for (const [key, id] of after) if (before.has(key)) assert.equal(id, before.get(key), key);
  });

  it("gives a new id when the issue needs a fresh decision", () => {
    const before = ids(PORTFOLIO);
    const p = clone();
    p.jobs.find((j) => j.id === "J-1031")!.contract = 70000;
    p.jobs.find((j) => j.id === "J-1031")!.lastClientUpdate = "2026-03-06";
    const after = ids(p);
    assert.notEqual(after.get("invoice:J-1031:drywall"), before.get("invoice:J-1031:drywall"));
    assert.notEqual(after.get("client-update:J-1031"), before.get("client-update:J-1031"));
  });

  it("never lets an approval carry over to a different message", () => {
    const booked = (first: "J-1031" | "J-1036") => {
      const p = clone();
      p.bookings = [{ subId: "northfork", jobId: "J-1031", date: "2026-03-20", task: "A" }, { subId: "northfork", jobId: "J-1036", date: "2026-03-20", task: "B" }];
      for (const j of p.jobs) if (j.id === "J-1031" || j.id === "J-1036") j.milestones = [{ id: "m", name: "M", planned: j.id === first ? "2026-03-21" : "2026-03-25", done: null }];
      return ids(p).get("double-booking:northfork|2026-03-20");
    };
    assert.ok(booked("J-1031"));
    assert.notEqual(booked("J-1031"), booked("J-1036"));
    const p = clone();
    p.jobs.find((j) => j.id === "J-1050")!.selections!.push({ item: "Lighting", due: "2026-03-10", done: false });
    assert.notEqual(ids(p).get("selections:J-1050"), ids(PORTFOLIO).get("selections:J-1050"));
  });

  it("keeps two waivers from one sub apart, and does not renew a nudge for each booking", () => {
    const p = clone();
    p.lienWaivers = ["Rough-in draw", "Final payment"].map((neededFor) => ({ subId: "clearline", jobId: "J-1027", received: false, neededFor }));
    const both = ids(p);
    p.lienWaivers[0]!.received = true;
    assert.equal(ids(p).get("lien-waiver:clearline:J-1027:Final payment"), both.get("lien-waiver:clearline:J-1027:Final payment"));
    assert.notEqual(both.get("lien-waiver:clearline:J-1027:Rough-in draw"), both.get("lien-waiver:clearline:J-1027:Final payment"));
    const day = (today: string) => {
      const q = clone();
      q.today = today;
      q.bookings = ["2026-03-12", "2026-03-13"].map((date) => ({ subId: "brightspark", jobId: "J-1038", date, task: "Wiring" }));
      return ids(q).get("insurance:brightspark");
    };
    assert.equal(day("2026-03-12"), day("2026-03-13"));
  });

  it("states a fractional share exactly", () => {
    const p = clone();
    p.jobs.find((j) => j.id === "J-1031")!.milestones.find((m) => m.id === "drywall")!.billPct = 0.125;
    assert.match(runSweep({ data: p, before: null }).sweep.drafts.find((d) => d.subject.includes("Drywall"))!.body, /12\.5% of the \$62,000 contract: \$7,750/);
  });

  it("keeps ids from one morning to the next while nothing changed", () => {
    const p = clone();
    p.today = addDays(p.today, 1);
    const [before, after] = [ids(PORTFOLIO), ids(p)];
    assert.equal(after.get("late-milestone:J-1019"), before.get("late-milestone:J-1019"));
    assert.equal(after.get("client-update:J-1031"), before.get("client-update:J-1031"));
  });

  it("gives every item its own id and links each draft to its risk", () => {
    const { sweep } = runSweep({ data: PORTFOLIO, before: null });
    const all = [...sweep.risks, ...sweep.drafts].map((x) => x.id);
    assert.equal(new Set(all).size, all.length);
    const risks = new Set(sweep.risks.map((r) => r.id));
    assert.ok(sweep.drafts.every((d) => risks.has(d.riskId!)));
  });

  it("compares with yesterday only when there is a yesterday", () => {
    assert.equal(runSweep({ data: PORTFOLIO, before: null }).changes, null);
    assert.ok(runSweep({ data: PORTFOLIO, before: PORTFOLIO_YESTERDAY }).changes!.items.length > 0);
  });

  it("ships a bundle that matches the source", async () => {
    const committed = readFileSync("dashboard/sweep.mjs", "utf8");
    const script = (JSON.parse(readFileSync("package.json", "utf8")) as { scripts: Record<string, string> }).scripts["build:sweep"]!;
    const built = await build({
      entryPoints: ["src/export/sweep.ts"], bundle: true, platform: "node", format: "esm", target: "node20", write: false,
      define: { RUN_AS_SCRIPT: "true" }, banner: { js: /--banner:js="([^"]+)"/.exec(script)![1]! },
    });
    assert.equal(committed, built.outputFiles[0]!.text, "Run `npm run build:sweep` and commit dashboard/sweep.mjs.");
    const out = execFileSync("node", ["dashboard/sweep.mjs"], { input: JSON.stringify({ data: PORTFOLIO, before: null }), encoding: "utf8" });
    assert.deepEqual(JSON.parse(out), JSON.parse(JSON.stringify(runSweep({ data: PORTFOLIO, before: null }))));
  });
});

describe("real-world gaps and dates", () => {
  const sweep = (change: (p: Portfolio) => void) => {
    const p = clone();
    change(p);
    return runSweep({ data: p, before: null }).sweep;
  };

  it("does not call two tasks on one job a double booking, or flag one that is over", () => {
    const s = sweep((p) => {
      p.bookings = [
        { subId: "clearline", jobId: "J-1031", date: "2026-03-18", task: "Sink" },
        { subId: "clearline", jobId: "J-1031", date: "2026-03-18", task: "Shower" },
        { subId: "northfork", jobId: "J-1031", date: "2026-03-02", task: "A" },
        { subId: "northfork", jobId: "J-1036", date: "2026-03-02", task: "B" },
      ];
    });
    assert.equal(s.risks.filter((r) => r.kind === "double-booking").length, 0);
  });

  it("asks for a certificate that was never recorded", () => {
    const s = sweep((p) => { p.subs.find((x) => x.id === "clearline")!.coiExpires = ""; });
    const risk = s.risks.find((r) => r.key === "insurance:clearline")!;
    assert.equal(risk.level, "watch");
    assert.match(risk.title, /No insurance certificate/);
    assert.ok(s.drafts.some((d) => d.riskId === risk.id));
  });

  it("says when a permit has already expired, and never invents an office address", () => {
    const s = sweep((p) => { p.jobs.find((x) => x.id === "J-1019")!.permit = { id: "PC-1", expires: "2026-03-10" }; });
    const risk = s.risks.find((r) => r.key === "permit:J-1019")!;
    assert.equal(risk.title, "Permit PC-1 expired 2 days ago");
    assert.equal(s.drafts.find((d) => d.riskId === risk.id)!.to, "");
  });

  it("keeps an overdue quote on the list until the job moves on", () => {
    const quote = (stage: "quote" | "scheduled") => sweep((p) => { const j = p.jobs.find((x) => x.id === "J-1042")!; j.quoteDue = "2026-03-09"; j.stage = stage; })
      .risks.find((r) => r.key === "quote-due:J-1042");
    assert.equal(quote("quote")!.title, "Quote for Rivera kitchen was due 3 days ago");
    assert.equal(quote("scheduled"), undefined);
  });

  it("copes with a job that has only a name", () => {
    const s = sweep((p) => {
      p.jobs = [{ ...p.jobs[1]!, milestones: [], lastClientUpdate: "", contract: 0, hoursThisWeek: 0 }];
      p.bookings = []; p.lienWaivers = []; p.subs = [];
    });
    assert.equal(s.risks.length, 0);
    assert.equal(s.statuses[0]!.reason, "No milestones listed yet.");
    assert.doesNotMatch(JSON.stringify(s), /NaN|undefined|Invalid/);
  });
});
