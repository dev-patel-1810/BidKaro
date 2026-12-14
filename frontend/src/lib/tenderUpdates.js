/**
 * The in-place update feed applied to a page of tender cards.
 *
 * Discover and My Tenders poll `/tenders/updates` and patch their own rows by
 * id; neither reloads the list. A changed row keeps its position and gets the
 * fresh relevance/similarity/saved fields. A row that left the view is marked
 * `_removing` so the card can animate out before the page drops it.
 *
 * Only ids that are actually on the page are counted as removed. The feed is
 * company-wide, so it can name a card the current page never showed; counting
 * that one would make `total` drift down for every poll.
 */
export function mergeTenderUpdates(rows, updates) {
  const shown = new Set(rows.map((row) => row.id));
  const removed = new Set(
    (updates?.removed || []).filter((id) => shown.has(id)),
  );
  const patches = new Map((updates?.items || []).map((row) => [row.id, row]));
  if (!removed.size && !patches.size) {
    return { rows, removed };
  }
  const next = rows.map((row) => {
    if (removed.has(row.id)) return { ...row, _removing: true };
    const patch = patches.get(row.id);
    if (!patch) return row;
    return {
      ...row,
      relevance: patch.relevance ?? row.relevance,
      similarity:
        patch.similarity !== undefined ? patch.similarity : row.similarity,
      saved: patch.saved ?? row.saved,
      bidding: patch.bidding ?? row.bidding,
    };
  });
  return { rows: next, removed };
}
