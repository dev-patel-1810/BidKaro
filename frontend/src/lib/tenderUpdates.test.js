import { describe, expect, it } from "vitest";

import { mergeTenderUpdates } from "./tenderUpdates";

const rows = [
  {
    id: "a",
    saved: false,
    bidding: false,
    relevance: { score: 80, match_score: 80, ai_state: "pending" },
    similarity: null,
  },
  {
    id: "b",
    saved: true,
    bidding: false,
    relevance: { score: 40, match_score: 40, ai_state: "kept" },
    similarity: null,
  },
];

describe("mergeTenderUpdates", () => {
  it("patches a card in place and keeps the fields the feed omits", () => {
    const { rows: next, removed } = mergeTenderUpdates(rows, {
      items: [
        {
          id: "a",
          relevance: { score: 40, match_score: 40, ai_state: "hidden" },
          saved: true,
        },
      ],
      removed: [],
    });

    expect(removed.size).toBe(0);
    expect(next).toHaveLength(2);
    expect(next[0]).toMatchObject({
      id: "a",
      saved: true,
      bidding: false,
      similarity: null,
      relevance: { score: 40, ai_state: "hidden" },
    });
    // A row the feed does not mention is left exactly as it was.
    expect(next[1]).toBe(rows[1]);
  });

  it("marks a removed card so it can animate out, without dropping it yet", () => {
    const { rows: next, removed } = mergeTenderUpdates(rows, {
      items: [],
      removed: ["b"],
    });

    expect([...removed]).toEqual(["b"]);
    expect(next).toHaveLength(2);
    expect(next[1]._removing).toBe(true);
    expect(next[0]._removing).toBeUndefined();
  });

  it("ignores a removal for a card this page never showed", () => {
    // The feed is company-wide; counting a card that is not on the page would
    // decrement the total on every poll.
    const { rows: next, removed } = mergeTenderUpdates(rows, {
      items: [],
      removed: ["elsewhere"],
    });

    expect(removed.size).toBe(0);
    expect(next).toBe(rows);
  });
});
