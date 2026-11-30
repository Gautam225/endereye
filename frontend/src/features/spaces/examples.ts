import type { KnowledgeItem, RecheckResult } from "./types";

/** How many example queries no longer run on the space's data. */
export function brokenExamples(items: Pick<KnowledgeItem, "kind" | "check_error">[]): number {
  return items.filter((item) => item.kind === "example_sql" && item.check_error !== null).length;
}

/** What to say after the example queries were run again by hand. */
export function recheckSummary({ checked, broken }: RecheckResult): string {
  if (checked === 0) return "There are no example queries to check.";
  const all = checked === 1 ? "The example query" : `All ${checked} example queries`;
  if (broken === 0) return `${all} still ${checked === 1 ? "runs" : "run"}.`;
  const of = checked === 1 ? "1 example query" : `${broken} of ${checked} example queries`;
  return `${of} no longer ${broken === 1 ? "runs" : "run"} and ${
    broken === 1 ? "is" : "are"
  } not shown to the AI.`;
}
