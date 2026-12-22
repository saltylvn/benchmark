import type { ProseModel } from "../types.js";

/**
 * A model may restyle prose. It may not change a fact. This guard pulls every
 * hard fact out of the deterministic draft (times, money, job and case ids,
 * dates, weekdays, phone numbers, other numbers, channels, emails) and every
 * name, and rejects a rewrite that drops one, changes one, or adds a new one.
 * A rejected rewrite falls back to the draft, so a doubtful case is rejected.
 *
 * It checks which facts appear, not what is said about them: swapping two people
 * already in the draft, or dropping a "not", is not caught. A person still approves.
 */

/** In order: text claimed by one pattern is not read again by the ones below it. */
const PATTERNS: { kind: string; re: RegExp }[] = [
  { kind: "email", re: /\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b/g },
  { kind: "channel", re: /(?<![\w#])#[a-z0-9][a-z0-9-]*/g },
  { kind: "id", re: /\b(?:J|COI|INSP|PC)-\d{3,4}(?:-\d{4})?\b/g },
  { kind: "phone", re: /(?<!\d)(?:\+?1[ .-]?)?(?:\(\d{3}\) ?|\d{3}[ .-])\d{3}[ .-]\d{4}\b/g },
  { kind: "time", re: /\b(?:[01]?\d|2[0-3]):[0-5]\d(?: ?[ap]\.?m\b)?|\b(?:1[0-2]|[1-9]) ?[ap]\.?m\b/gi },
  { kind: "money", re: /\$\d{1,3}(?:,\d{3})*(?:\.\d{2})?\b/g },
  { kind: "date", re: /\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? \d{1,2}\b/g },
  { kind: "percent", re: /\b\d{1,3}%/g },
  { kind: "weekday", re: /\b(?:Mon(?:day)?|Tue(?:s(?:day)?)?|Wed(?:nesday)?|Thu(?:rs?(?:day)?)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?)\b/g },
  { kind: "day", re: /\b(?:today|tonight|tomorrow|yesterday)\b/gi },
  { kind: "number", re: /\d+(?:[.,/-]\d+)*|\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b/gi },
];

const NUMBER_WORDS = ["two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve"];

export interface Fact {
  kind: string;
  value: string;
}

function normalize(kind: string, value: string): string {
  if (kind === "date") {
    // "March 12" and "Mar 12" are the same date.
    const [month, day] = value.replace(".", "").split(" ");
    return `${month!.slice(0, 3)} ${day}`;
  }
  const lower = value.toLowerCase();
  if (kind === "weekday") return lower.slice(0, 3);
  if (kind === "phone") return lower.replace(/\D/g, "").slice(-10);
  if (kind === "time") {
    // "9 am", "9:00 AM" and "09:00am" are the same time. "9:00" and "9:00 pm" are not.
    const [, hour, minute, half] = /^(\d+)(?::(\d+))? ?([ap])?/.exec(lower)!;
    return `${hour!.padStart(2, "0")}:${minute ?? "00"}${half ? `${half}m` : ""}`;
  }
  if (kind === "number") {
    const word = NUMBER_WORDS.indexOf(lower);
    return word < 0 ? lower : String(word + 2);
  }
  return lower;
}

/** The facts in a text, and what is left of the text once they are taken out. */
function scan(text: string): { facts: Fact[]; rest: string } {
  const seen = new Map<string, Fact>();
  let rest = text;
  for (const { kind, re } of PATTERNS) {
    rest = rest.replace(re, (match) => {
      const value = normalize(kind, match);
      seen.set(`${kind}:${value}`, { kind, value });
      return "0"; // Keeps the place, so the next word is not mistaken for the start of a sentence.
    });
  }
  return { facts: [...seen.values()], rest };
}

export function extractFacts(text: string): Fact[] {
  return scan(text).facts;
}

/**
 * Words that often open a sentence and are not names. Any other capitalized
 * word counts as a name, so a missing entry costs a rewrite, never a fact.
 */
const OPENERS = new Set(
  ("a all also an and any are as at because before best both but by call can could crew crews do does each every expect for from give good he hello her here hey hi his how " +
    "if in is it its just keep let may move my need no not note notes nothing now on once one or our please regards reply send she should so some still thank thanks that the their " +
    "them then there these they this those to until we what when where which who why will with would yes you your")
    .split(" "),
);

const WORD = /[\p{L}][\p{L}\p{N}]*(?:['’][\p{L}]+)?/gu;

const bare = (word: string) => word.toLowerCase().replace(/['’].*$/, "");

/** Every word in the text, and the capitalized ones that read as names. */
function words(rest: string): { all: Set<string>; names: Set<string> } {
  const all = new Set<string>();
  const names = new Set<string>();
  for (const match of rest.matchAll(WORD)) {
    const word = bare(match[0]);
    all.add(word);
    if (!/^\p{Lu}/u.test(match[0]) || word === "i") continue;
    const opens = /(?:^|[.!?:;\n•–—-])[\s"“(]*$/u.test(rest.slice(0, match.index));
    if (!opens || !OPENERS.has(word)) names.add(word);
  }
  return { all, names };
}

const absent = (names: Set<string>, from: Set<string>): Fact[] =>
  [...names].filter((name) => !from.has(name)).map((value) => ({ kind: "name", value }));

export interface GuardResult {
  text: string;
  accepted: boolean;
  missing: Fact[];
  added: Fact[];
  reason?: string;
}

/** Longest a rewrite may grow before it is treated as invention, as a multiple of the draft. */
export const MAX_GROWTH = 1.6;

export function guardRewrite(draft: string, rewrite: string): GuardResult {
  const candidate = rewrite.trim();
  if (!candidate) return { text: draft, accepted: false, missing: [], added: [], reason: "empty rewrite" };
  if (candidate.length > draft.length * MAX_GROWTH + 40) {
    return { text: draft, accepted: false, missing: [], added: [], reason: "rewrite grew too long" };
  }
  const key = (f: Fact) => `${f.kind}:${f.value}`;
  const { facts: before, rest: draftRest } = scan(draft);
  const { facts: after, rest: candidateRest } = scan(candidate);
  const draftWords = words(draftRest);
  const candidateWords = words(candidateRest);
  const afterKeys = new Set(after.map(key));
  const beforeKeys = new Set(before.map(key));
  const missing = [...before.filter((f) => !afterKeys.has(key(f))), ...absent(draftWords.names, candidateWords.all)];
  const added = [...after.filter((f) => !beforeKeys.has(key(f))), ...absent(candidateWords.names, draftWords.all)];
  if (missing.length || added.length) {
    const parts = [
      missing.length ? `dropped ${missing.map((f) => f.value).join(", ")}` : "",
      added.length ? `added ${added.map((f) => f.value).join(", ")}` : "",
    ].filter(Boolean);
    return { text: draft, accepted: false, missing, added, reason: parts.join("; ") };
  }
  return { text: candidate, accepted: true, missing: [], added: [] };
}

export interface GuardLog {
  kind: string;
  accepted: boolean;
  reason?: string;
}

/** Wrap any prose model so every rewrite passes the fact guard. */
export function guarded(model: ProseModel, log: GuardLog[] = []): ProseModel & { log: GuardLog[] } {
  return {
    name: model.name,
    log,
    async polish(input) {
      let rewrite: string;
      try {
        rewrite = await model.polish(input);
      } catch {
        log.push({ kind: input.kind, accepted: false, reason: "model call failed" });
        return input.draft;
      }
      if (rewrite === input.draft) return input.draft;
      const result = guardRewrite(input.draft, rewrite);
      log.push({ kind: input.kind, accepted: result.accepted, reason: result.reason });
      return result.text;
    },
  };
}
