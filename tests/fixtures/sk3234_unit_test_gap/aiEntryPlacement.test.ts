import {
  COMPACT_WINDOW_WIDTH,
  REGULAR_WINDOW_WIDTH,
  WIDE_WINDOW_WIDTH,
} from "~/test-utils/window-dimensions";
import { resolveAiEntryPlacement } from "./aiEntryPlacement";

const RESULTS_HEADER_OCCUPIED_WIDTH = 49 + 3 * 49 + 2 * 7;
const DEFAULT_TEXT_ENTRY_WIDTH = 150;
const LARGEST_TEXT_ENTRY_WIDTH = 420;

describe("resolveAiEntryPlacement", () => {
  it.each([
    ["compact", COMPACT_WINDOW_WIDTH, DEFAULT_TEXT_ENTRY_WIDTH, "inline"],
    ["compact", COMPACT_WINDOW_WIDTH, LARGEST_TEXT_ENTRY_WIDTH, "ownRow"],
    ["regular", REGULAR_WINDOW_WIDTH, DEFAULT_TEXT_ENTRY_WIDTH, "inline"],
    ["regular", REGULAR_WINDOW_WIDTH, LARGEST_TEXT_ENTRY_WIDTH, "inline"],
    ["wide", WIDE_WINDOW_WIDTH, DEFAULT_TEXT_ENTRY_WIDTH, "inline"],
    ["wide", WIDE_WINDOW_WIDTH, LARGEST_TEXT_ENTRY_WIDTH, "inline"],
  ] as const)(
    "places a %s row of width %d with a %dpt pill %s",
    (_sizeClass, rowWidth, entryWidth, expected) => {
      const placement = resolveAiEntryPlacement({
        rowWidth,
        occupiedWidth: RESULTS_HEADER_OCCUPIED_WIDTH,
        entryWidth,
      });

      expect(placement).toBe(expected);
    },
  );

  it("keeps the pill inline while it shows no label", () => {
    const placement = resolveAiEntryPlacement({
      rowWidth: 200,
      occupiedWidth: 190,
      entryWidth: null,
    });

    expect(placement).toBe("inline");
  });

  it("keeps the pill inline until the row has been measured", () => {
    const placement = resolveAiEntryPlacement({
      rowWidth: 0,
      occupiedWidth: 0,
      entryWidth: LARGEST_TEXT_ENTRY_WIDTH,
    });

    expect(placement).toBe("inline");
  });

  it("keeps a pill that exactly fills the remaining space inline", () => {
    const placement = resolveAiEntryPlacement({
      rowWidth: 300,
      occupiedWidth: 150,
      entryWidth: 150,
    });

    expect(placement).toBe("inline");
  });
});
