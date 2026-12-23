import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

import { diffSweeps } from "../agents/changes.js";
import type { Changes } from "../agents/changes.js";
import { sweepPortfolio } from "../agents/coordinator.js";
import type { Portfolio, Risk, Sweep } from "../portfolio/types.js";

/**
 * The morning check for imported jobs. The Python dashboard runs the bundled copy
 * (`npm run build:sweep` writes dashboard/sweep.mjs), so a builder's own data goes
 * through the same rules as the sample: one JSON document in, one out.
 */

export interface SweepInput {
  data: Portfolio;
  /** The same jobs as they stood yesterday, or null when there is nothing to compare with. */
  before: Portfolio | null;
}

export interface SweepOutput {
  sweep: Sweep;
  changes: Changes | null;
}

/** What turns a known issue into a new one that needs a fresh decision. */
function episode(r: Risk, p: Portfolio, sweep: Sweep): string[] {
  const amount = sweep.drafts.find((d) => d.riskId === r.id)?.amount;
  const parts = [r.key, r.level, r.due ?? "", amount === undefined ? "" : String(amount)];
  if (r.kind === "client-update") parts.push(p.jobs.find((j) => j.id === r.jobId)!.lastClientUpdate);
  if (r.kind === "late-milestone") parts.push(sweep.statuses.find((s) => s.jobId === r.jobId)!.nextMilestone?.name ?? "");
  return parts;
}

/**
 * Real data is swept again every day and after every import, so "D1" would mean a
 * different draft each time and a saved approval could land on the wrong one.
 * These ids name the issue itself instead.
 */
export function withStableIds(sweep: Sweep, p: Portfolio): Sweep {
  const taken = new Set<string>();
  const ids = new Map<string, string>();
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
    drafts: sweep.drafts.map((d) => ({ ...d, id: `D-${ids.get(d.riskId!)}`, riskId: `R-${ids.get(d.riskId!)}` })),
  };
}

export function runSweep({ data, before }: SweepInput): SweepOutput {
  const sweep = sweepPortfolio(data);
  return {
    sweep: withStableIds(sweep, data),
    changes: before ? diffSweeps(sweepPortfolio(before), sweep) : null,
  };
}

/** Set by the bundler, so importing this file in a test does not wait on stdin. */
declare const RUN_AS_SCRIPT: boolean | undefined;

if (typeof RUN_AS_SCRIPT !== "undefined" && RUN_AS_SCRIPT) {
  process.stdout.write(JSON.stringify(runSweep(JSON.parse(readFileSync(0, "utf8")) as SweepInput)));
}
