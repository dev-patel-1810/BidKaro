"""The document links a notice page states.

The listing read no longer happens in a browser, but a *document* fetch still
opens a page and needs to know what it links to. That reading is a page
question, so it lives here rather than in the walk it used to be part of: the
walk is gone, the question is not.

Only a link that names a file (``download``, ``.pdf``, ``.zip``, an attachment)
counts. A portal's navigation bar carries the word "document" in places, and a
link that does not say what it holds is noise.
"""

from __future__ import annotations

_DOCUMENT_LINKS_JS = """
() => {
  const results = [];
  const seen = new Set();
  const FILE = /([^'\"\\s()<>]*\\.(?:zip|pdf|xls|xlsx|doc|docx)(?:\\?[^'\"\\s]*)?)/i;

  const classify = (hay) => {
    const h = hay.toLowerCase();
    if (/\\.zip\\b|\\bzip\\b/.test(h)) return 'zip';
    if (/\\.pdf\\b|\\bpdf\\b/.test(h)) return 'pdf';
    if (/\\.(xls|xlsx|doc|docx)\\b/.test(h)) return 'file';
    return 'unknown';
  };

  const absolute = (value) => {
    try { return new URL(value, document.baseURI).href; }
    catch (e) { return value; }
  };

  const elements = Array.from(document.querySelectorAll(
    'a, button, input[type=button], input[type=submit], [onclick]'
  ));
  for (const el of elements) {
    const rawHref = el.getAttribute('href') || '';
    const label = ((el.textContent || el.value || '') + '').trim().replace(/\\s+/g, ' ').slice(0, 200);
    const onclick = (el.getAttribute('onclick') || '').slice(0, 500);
    const hay = rawHref + ' ' + label + ' ' + onclick;
    const names = /\\bdownload\\b|\\.zip\\b|\\.pdf\\b|\\bzip\\b|\\bpdf\\b|tender\\s*(file|document)|attachment/i.test(hay);
    if (!names) continue;

    let raw = '';
    let url = '';
    // A file named in the address or in the click handler comes first.
    const hit = (rawHref + ' ' + onclick).match(FILE);
    if (hit && hit[1]) {
      raw = hit[1];
      url = absolute(raw);
    }
    // Otherwise the link itself is the download page.
    if (!url && rawHref && !/^(javascript:|#|mailto:|tel:)/i.test(rawHref.trim())) {
      raw = rawHref.trim();
      url = absolute(raw);
    }
    if (!url) continue;

    const key = url + '|' + label;
    if (seen.has(key)) continue;
    seen.add(key);
    results.push({url: url, raw: raw, label: label, kind: classify(hay)});
  }
  return results.slice(0, 40);
}
"""


def document_links(page) -> list[dict]:
    """Read the document links off a notice page.

    A missing link list is not an error: a notice with no published document
    simply has none.
    """

    try:
        found = page.evaluate(_DOCUMENT_LINKS_JS)
    except Exception:  # noqa: BLE001 - a page without links is normal
        return []
    if not isinstance(found, list):
        return []
    links: list[dict] = []
    for item in found:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        kind = str(item.get("kind") or "unknown")
        links.append(
            {
                "url": url[:2000],
                "label": str(item.get("label") or "")[:200],
                "kind": kind if kind in {"zip", "pdf", "file", "unknown"} else "unknown",
                "raw": str(item.get("raw") or "")[:2000] or None,
            }
        )
    return links
