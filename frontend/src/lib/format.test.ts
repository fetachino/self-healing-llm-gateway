import { describe, expect, it } from "vitest";

import { ago, fmtCompact, fmtInt, fmtMs, fmtUsd, pct, shortId, titleCase } from "./format";

describe("formatters", () => {
  it("renders missing values consistently", () => {
    expect(fmtInt(null)).toBe("—");
    expect(fmtCompact(undefined)).toBe("—");
    expect(fmtUsd(null)).toBe("—");
    expect(fmtMs(null)).toBe("—");
    expect(pct(null)).toBe("—");
    expect(shortId(undefined)).toBe("—");
  });

  it("formats counts, money, latency and percentages", () => {
    expect(fmtInt(1234)).toBe("1,234");
    expect(fmtCompact(12345)).toBe("12.3K");
    expect(fmtUsd(0.12345, 4)).toBe("$0.1235");
    expect(fmtMs(8.25)).toBe("8.3 ms");
    expect(fmtMs(1250)).toBe("1.25 s");
    expect(pct(0.956)).toBe("95.6%");
  });

  it("shortens identifiers and humanizes names", () => {
    expect(shortId("1234567890abcdef")).toBe("12345678…");
    expect(titleCase("high_reliability")).toBe("High Reliability");
    expect(titleCase(null)).toBe("Unknown");
  });

  it("describes relative times", () => {
    expect(ago(new Date().toISOString())).toBe("just now");
    expect(ago(Date.now() - 65_000)).toBe("1m ago");
  });
});
