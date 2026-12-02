import { describe, expect, it } from "vitest";

import { brokenExamples, recheckSummary, usageSummary } from "./examples";

describe("usageSummary", () => {
  it("says how much an example has been used", () => {
    expect(usageSummary({ shown_count: 0, used_count: 0 }, null)).toBe("Not used yet");
    expect(usageSummary({ shown_count: 1, used_count: 0 }, null)).toBe(
      "Shown 1 time, never run as is",
    );
    expect(usageSummary({ shown_count: 4, used_count: 1 }, "2 days ago")).toBe(
      "Shown 4 times, run as is 1 time · last 2 days ago",
    );
  });
});

describe("brokenExamples", () => {
  it("counts only example queries that no longer run", () => {
    expect(
      brokenExamples([
        { kind: "example_sql", check_error: "no table sales" },
        { kind: "example_sql", check_error: null },
        { kind: "instruction", check_error: null },
      ]),
    ).toBe(1);
    expect(brokenExamples([])).toBe(0);
  });
});

describe("recheckSummary", () => {
  it("says what was found", () => {
    expect(recheckSummary({ checked: 0, broken: 0 })).toBe(
      "There are no example queries to check.",
    );
    expect(recheckSummary({ checked: 1, broken: 0 })).toBe("The example query still runs.");
    expect(recheckSummary({ checked: 5, broken: 0 })).toBe("All 5 example queries still run.");
    expect(recheckSummary({ checked: 5, broken: 2 })).toBe(
      "2 of 5 example queries no longer run and are not shown to the AI.",
    );
    expect(recheckSummary({ checked: 1, broken: 1 })).toBe(
      "1 example query no longer runs and is not shown to the AI.",
    );
  });
});
