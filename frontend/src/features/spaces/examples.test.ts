import { describe, expect, it } from "vitest";

import { brokenExamples, recheckSummary } from "./examples";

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
