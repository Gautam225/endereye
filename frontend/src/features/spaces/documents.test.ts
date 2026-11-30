import { describe, expect, it } from "vitest";

import { describeProgress, documentsPollInterval, timeLeft } from "./documents";

describe("documentsPollInterval", () => {
  it("polls only while a document is still being read", () => {
    expect(documentsPollInterval([{ status: "ready" }, { status: "processing" }])).toBe(1500);
    expect(documentsPollInterval([{ status: "ready" }, { status: "failed" }])).toBe(false);
    expect(documentsPollInterval([])).toBe(false);
    expect(documentsPollInterval(undefined)).toBe(false);
  });
});

describe("timeLeft", () => {
  it("keeps the time rough", () => {
    expect(timeLeft(4)).toBe("a few seconds left");
    expect(timeLeft(40)).toBe("less than a minute left");
    expect(timeLeft(75)).toBe("about 1 min left");
    expect(timeLeft(180)).toBe("about 3 min left");
    expect(timeLeft(3 * 3600 + 20 * 60)).toBe("about 3 h 20 min left");
  });
});

describe("describeProgress", () => {
  it("says plainly that it is reading before anything is known", () => {
    expect(describeProgress(null)).toEqual({ text: "Reading…", fraction: null });
    expect(describeProgress({ stage: "reading", done: 0, total: 502, seconds_left: null })).toEqual(
      { text: "Reading…", fraction: 0 },
    );
  });

  it("shows the page and the time left while reading pages", () => {
    expect(
      describeProgress({ stage: "reading", done: 120, total: 502, seconds_left: 180 }),
    ).toEqual({ text: "Reading page 120 of 502 · about 3 min left", fraction: 120 / 502 });
  });

  it("counts charts and scans on their own, apart from the pages", () => {
    const { text, fraction } = describeProgress({
      stage: "pictures",
      done: 5,
      total: 35,
      seconds_left: 100,
    });
    expect(text).toBe("Reading charts and scans · 5 of 35 · about 2 min left");
    expect(fraction).toBeCloseTo(5 / 35);
  });

  it("has nothing to measure while making it searchable", () => {
    expect(
      describeProgress({ stage: "indexing", done: null, total: null, seconds_left: null }),
    ).toEqual({ text: "Making it searchable…", fraction: null });
  });

  it("never goes past the end", () => {
    expect(
      describeProgress({ stage: "reading", done: 600, total: 502, seconds_left: 0 }).fraction,
    ).toBe(1);
  });
});
