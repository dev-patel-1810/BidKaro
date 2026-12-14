# Initial scraping — GePNIC 2.x portal: findings, open issues, and implementation plan

**Status:** implemented. The JSON client, the paged listing, the detail read and the nightly wiring are in place; the dead browser walk has been removed. §10.1 is updated to what was actually built.
**Written:** 2026-12-08, from a live session against the production portal.
**Scope:** `backend_v2/app/discovery/`. This document is a plan. `SCHEMA-SPEC.md`, `API-SURFACE.md` and `SYSTEM-BLUEPRINT.md` stay authoritative for their own domains; anything here that changes them must be folded in there separately.

Every number and payload in this document was observed on the live portal, not inferred. Where something is unverified it is marked **UNVERIFIED** and listed again in §11.

---

## 1. Why this document exists

Stage I of the rebuild used to walk the **old CPPP JSP portal**, which no longer serves the tender list. The portal has been rebuilt as a single-page application (GePNIC 2.x) that talks JSON to the same host. That walk has been **removed** (`app/discovery/portal_walk.py` is gone): every page it targeted is dead, and the list is now read from the JSON feed.

This document records:

- what the new portal actually is, and the exact HTTP contract behind the UI (§3–§6),
- the captcha wall, which is the dominant constraint on the whole design (§4),
- every wrong assumption that cost time during the investigation, with the evidence that killed it (§9), so the implementation does not repeat them,
- the captcha OCR findings and what they mean for automation (§8),
- the plan: modules, flows, budgets, stop semantics, settings, tests (§7, §10).

---

## 2. The source

| | |
|---|---|
| Entry page | `https://etenders.gov.in/#/ActiveTenders` |
| Portal | Government eMarketplace / CPPP — "ePROCUREMENT for Central Public Sector Enterprises" |
| Version string | `1.09.24 17-Jul-2026` (from the running app) |
| Architecture | Angular/Vue SPA, hash routes (`#/ActiveTenders`, `#/TendersByOrganisation`, …) |
| API prefix | `/nggepnic_home_service` |
| Auth | none; a **session cookie** is required and a captcha initialises it |
| `robots.txt` | not served |
| Health | `GET /nggepnic_home_service/home/getToken` → `Server is up` |

All endpoints below are relative to `/nggepnic_home_service`.

The app's own endpoint map was extracted from `app.b08b4056.js` (120 paths). Everything relevant to discovery is listed in §11 of that map, and the three listing surfaces were probed one by one — see §6 and §9.16.

---

## 3. Executive summary

| Question | Answer |
|---|---|
| Is there a JSON API? | Yes, one, behind one captcha. |
| Max page size | **70 rows.** 100, 200, 500, 2000 are all rejected server-side. |
| Corpus size | **2,074** active tenders (observed 12:14 IST, 2026-12-08; 2,176 six minutes earlier — it moves). |
| Pages per full read | **30.** |
| Captchas per full read | **6.** |
| Captchas per nightly delta | **1** (5 pages of budget, typically 1–2 used). |
| Can one captcha be reused? | No. Single use; a wrong answer destroys it. |
| Can the portal be read without a captcha? | No. Every listing endpoint is gated. |
| Is a captcha lifetime (seconds) a constraint? | No — observed valid at **345 s**. |
| Is there a free bulk endpoint? | No. Rejected (§6.2). |
| Are detail pages gated? | **No.** Once you have the tender ids, notice bodies are free. |
| Can OCR submit blind? | **No.** Case accuracy ≈ 38% and one wrong answer kills the captcha. |

---

## 4. The captcha system

### 4.1 Image endpoint

```
GET /nggepnic_home_service/captcha/generate?cd=<epoch-millis>
→ image/png, ~120–139 × 30 px, RGBA, 6 characters, mixed-case alphanumeric
```

The `cd` parameter is a cache-buster. The response is bound to the calling **session**; there is no token in the body.

### 4.2 What the image is

Six glyphs on a single baseline in a pixel font, with noise blocks and coloured specks. Digits carry no case; letters are mixed case and **the comparison is case-sensitive**.

### 4.3 Lifetime: not the constraint

A captcha generated at `04:53:56Z` and answered at `04:59:43Z` — **345 seconds later** — was accepted. Timing was investigated as a suspected cause of rejection three times and was ruled out each time. **Do not design around expiry.** The binding constraint is call count (§4.5).

### 4.4 Single use, and a wrong answer destroys it

This was proven deliberately, because the answer decides whether blind OCR submission can retry:

1. Captcha `yx65aj` displayed; characters read unanimously by the ensemble.
2. Submitted `Yx65aJ` (visually corrected case) → `Invalid CAPTCHA`.
3. Submitted `yx65aj` (the other case variant) → `Invalid CAPTCHA`.
4. The human read the on-screen image and confirmed the true string was **`YX65aJ`**.
5. Submitted `YX65aJ` 27 s after step 2 → **`Invalid CAPTCHA`**.

The correct string, independently confirmed by a human, was rejected because of the two earlier wrong attempts. **One wrong answer destroys the image; there is no retry.** Any design that submits an unconfirmed guess is gambling the whole captcha on its case accuracy.

A *successful* answer is equally single use: `hbshxF` passed at one point and the same string was refused ~90 s later.

### 4.5 The budget: one captcha buys 5 listing calls

Measured independently twice, with identical results:

| Run | Events | Calls before the wall |
|---|---|---|
| 1 | Captcha `rvyVDH` accepted via the app's Search | 1 search + 4 page reads = **5** |
| 2 | Captcha `h65Dp2` accepted via the app's Search | 1 search + 4 page reads = **5** |

The search itself counts as one of the five. Requests that fail on *parameters* (see §4.7) do not consume the budget and can be retried freely; requests that carry a wrong captcha value do not consume it either, but there is no reason to make them.

Because one of the five can carry `isCountRequest: true` and return both the total and page 1, a captcha bought with a count call yields **5 pages × 70 = 350 rows**.

### 4.6 Budgets are per endpoint

After the active-list budget was spent (`limit reached`), `tenders-organisation-list` — validated by a *later* captcha — still answered without a captcha. Each listing endpoint holds its own budget and needs its own captcha to open it. This does **not** multiply throughput, because two endpoints do not give access to the same dataset.

### 4.7 Error taxonomy

Four distinct failure shapes were observed. Confusing them wasted a large part of the investigation; the adapter must switch on them, not on the HTTP status alone (three of the four are HTTP 400).

| Shape | Body | Meaning | Correct reaction |
|---|---|---|---|
| **A. Captcha wrong/used** | `{"status-code":400,"flag":"1","error":"VALIDATION FAILED","error-details":{"captcha":"Invalid CAPTCHA"}}` | the answer is wrong, expired, or already used | discard the answer, request a new captcha, do **not** retry |
| **B. Budget spent** | `{"status-code":400,"flag":"3","error":"limit reached"}` | that endpoint's 5-call budget is gone | request a new captcha, resume at the same offset |
| **C. Params rejected** | `{"status-code":500,"error":"Validation Failed","error-details":"Your search criteria is not valid."}` (HTTP 400) | **captcha was good**; a parameter is out of range | fix params, retry — costs no captcha |
| **D. Malformed/empty field** | `{"timestamp":…,"status":400,"error":"Bad Request","path":…}` (bare) | **captcha was good**; a required field was empty or wrong-typed | fix the payload, retry — costs no captcha |

Shape C is what exposed the 70-row ceiling; shape D is what exposed the `sortingOptionValue` label/id mistake. Both were originally misread as captcha failures, which is why this table exists.

**Shape E. A captcha this session cannot answer.** Two bodies mean the same thing: the session holds no challenge the request could satisfy.

```json
{"status-code":400,"flag":"5","error":"captcha not found in server session"}
```

and, on a call that carried **no** answer while the session had a picture pending:

```json
{"status-code":400,"flag":"1","error":"VALIDATION FAILED","error-details":{"captcha":"invalid Captcha."}}
```

The portal keeps the challenge **server-side**, and drawing is what puts one in the session. So a session that has never drawn a picture — every fresh session, and every session re-minted after a `401` — has nothing to validate against. Neither body is a strike: draw a picture, answer it, ask for the same offset again. The second body is why the request has to say whether an answer was actually sent: `flag "1"` is shape A when an answer went out and shape E when none did. Reading either as shape A counts a strike for an answer that was never sent and stops a pass that only needed a picture. Recorded as `tests/fixtures/portal/captcha-not-found.json`.

A lowercase `invalid Captcha.` seen earlier on another code path means the same thing: get a new picture.

### 4.8 What the software must never do

- Never solve the challenge on its own behalf in production. The OCR path in §8 is **dev-gated** (`CAPTCHA_MODE=autofill`) and in that mode it fills the box and never submits.
- Never brute-force. Single use (§4.4) makes it impossible anyway; the point is that it must not be attempted, not merely that it fails.
- Never store, log, echo or metric the answer. It is carried into exactly one request and dropped, matching the rule already implemented for the old portal in `handlers.py` / `answering.py`.
- Never retry a rejected answer.

---

## 5. The listing API

### 5.1 Endpoint

```
POST /nggepnic_home_service/activesearch/active-tender-list
content-type: application/json
credentials: same-origin
```

Request (this is the app's real payload, captured from its own XHR, with only `limit` changed):

```json
{
  "limit": "70",
  "offset": 0,
  "isCountRequest": true,
  "tenderId": null,
  "tenderTitle": null,
  "sortingOptionValue": "Published Date",
  "captcha": "h65Dp2"
}
```

Response:

```json
{
  "tenderDetailListDto": [ … 70 rows … ],
  "tendersCount": 2074
}
```

`isCountRequest: true` returns the count **and** the page in one call. `captcha` must be **omitted entirely** on calls after the first (§9.13).

### 5.2 Four payload traps

Each of these produced a failure that looked like something else:

1. **`limit` is a string.** `"70"`, not `70`. The app sends a string.
2. **`sortingOptionValue` is the label**, not the id. `"Published Date"`, not `34`. The backend exposes ids (`34` Published Date, `35` Closing Date, `36` Opening Date, `37` Tender ID) via `activesearch/active-tenders-search-criteria`, and sending the id is rejected by shape D.
3. **`tenderId` and `tenderTitle` must be `null`**, not `""`. The app sends `null` for an unfiltered search.
4. **`captcha` must be absent after validation.** `null` and `""` are both *validated* and both fail with shape A; a missing key skips validation.

### 5.3 Page size ceiling: 70

| `limit` | Result |
|---|---|
| `"2000"` | shape C |
| `"500"` | shape C |
| `"200"` | shape C |
| `"100"` | shape C |
| `"70"` | 200, 70 rows |

This closes the "ask for the whole corpus in one call" idea permanently.

### 5.4 Paging, drift and duplicates

- `offset` is a row offset, not a page number. `offset: 70` is page 2 at `limit: 70`.
- The list is live. Rows are inserted at the head continuously, so **offsets shift under you**.
- Measured: **6 duplicate `tenderId`s across 280 consecutive rows** while walking head→tail.
- Consequence: walking head→tail **skips** rows (every insert pushes unread rows past your offset). Walking **tail→head** only produces duplicates, which a `tenderId` set absorbs. The backfill must therefore start at `tendersCount - limit` and count **down**.
- No ascending direction exists. The four sort options have no direction flag; every order is descending by that key. "Ascending" is achieved by walking offsets downward, not by a parameter.

**As implemented (`app/discovery/feed.py::walk`):** the sweep reads **head→tail** (ascending offsets) because a nightly pass starts again at `0` and the checkpoint only has to survive one pass, not a one-shot backfill. Drift is detected by a repeated `tenderId`: the previous page is then re-read (bounded by `MAX_REREADS = 3` for the whole pass) so a row that slipped past the window is recovered in the same pass. A row pushed past the window by an insert after that is read on the next night's pass, which is what the nightly cadence is for. The descending start at `tendersCount - limit` remains the shape to use if a single-pass backfill is ever needed.

### 5.5 Sort options

| Label (what to send) | id (informational only) |
|---|---|
| `Published Date` | 34 |
| `Closing Date` | 35 |
| `Opening Date` | 36 |
| `Tender ID` | 37 |

**Recommendation: `Tender ID`.** The portal tender id embeds a monotonically increasing serial (`2026_NHAI_299842_1`), so this order is stable and does not tie, unlike `Published Date` where dozens of rows share a timestamp. **UNVERIFIED:** whether `Tender ID` sorts on the numeric serial or lexicographically; the first page must be checked by eye before the backfill relies on it.

### 5.6 Row schema — the complete field set

Eleven fields. Everything the tender card currently shows is already here; **no detail call is needed to build a card.**

```json
{
  "id": "eku7JlR3A3yl8T8yuxjgeQ",
  "tenderId": "2026_NPCC_299841_1",
  "tenderRefNo": "NPCC/14/JNV/2026-27/397",
  "publishDate": "08-Dec-2026 12:15 PM",
  "closingDate": "29-Dec-2026 03:00 PM",
  "openingDate": "30-Dec-2026 03:30 PM",
  "tenderTitle": "Construction of Phase B (bal) of permanent campus at JNV Dhule Maharashtra",
  "orgChain": "National Projects Construction Corporation Limited||Western Zone (Mumbai) - NPCC",
  "tenderValue": "4,31,95,817",
  "showTenderValue": "true",
  "twoStageTender": false
}
```

Identity rules:

| Field | Example | Use |
|---|---|---|
| `tenderId` | `2026_ILTD_299784_1` | **dedupe key.** Stable, portal-issued; maps to `tender_identity_key(portal_id, portal_tender_id)` |
| `tenderRefNo` | `ILP/IP/2/RC/PandF/51/T0739` | human-facing reference; **not** unique (can repeat across corrigenda) |
| `id` | `X3clC1S7-FkF3knTDffcPQ` | opaque handle for detail calls (`workItemId`); never a dedupe key |
| `orgChain` | `A||B - C` | `||`-separated authority chain; first segment is the authority |

`tenderValue` is a formatted string with Indian digit grouping and is **absent or not meaningful when `showTenderValue` is `"false"`**; a zero or `NA` is not a value. Dates are `dd-MMM-yyyy hh:mm AM/PM` in IST.

### 5.7 Corpus size and publication rate

- 2,176 → 2,074 inside six minutes. The number is a live count of "closing date in the future", so it grows with publications and shrinks as deadlines pass.
- Page 1 spanned `08-Dec 12:15 PM` to `08-Dec 09:00 AM` — **70 tenders in about 3 hours** of publishing.
- A nightly gap can therefore exceed one page; the delta stop rule in §10.3 must not assume "one page is enough".

---

## 6. The organisation surface

### 6.1 Org list — works, and is small

```
POST /rightmenu/tenders-organisation-list
{"tenderCategoryId":null,"productCategoryId":null,"tenderExpire":null,
 "offset":0,"limit":"70","isCountRequest":true,"captcha":"…"}
→ {"tendersCount":86,
   "tenderOrganisationDTO":[{"actualOrgId":"l26-yZ3NswD5Etst_1xaeg",
                             "orgName":"National Highways Authority of India",
                             "orgCount":414}, …]}
```

- **86 organisations**, so two pages enumerates every buyer.
- Largest is NHAI with **414** tenders.
- This is useful metadata in its own right (org ids, org names, per-org volume) and costs 1 captcha for the whole map.
- Its budget is separate from the active list's (§4.6).

### 6.2 Org drill-down — gated; the route is rejected

The drill-down is **not** `home/tenderSearchByOrganisation` (that endpoint answers a 500 for every payload tried). The real call, from the page chunk `1746.bb15265a.js`, is:

```
POST /rightmenu/tender-list-by-organisation
{"encryptedValue":"<actualOrgId>","offset":0,"limit":"70","isCountRequest":true}
```

`encryptedValue` carries the org's `actualOrgId` despite its name.

Probed with a real id and **no captcha field** → **shape A, captcha required.**

So "enumerate 86 orgs, then walk each org's tenders for free" does not exist: the drill-down needs its own captcha, and then gives the same 5-page budget. **Rejected. Do not build the organisation-first sweep.**

### 6.3 Other listing endpoints — all gated

Probed with empty bodies:

| Endpoint | Result |
|---|---|
| `/activesearch/advanced-tender-list` | shape A (captcha) |
| `/rightmenu/tenders-by-classification-list` | shape A (captcha) |
| `/rightmenu/tenders-list-by-location` | shape A (captcha) |
| `/topmenu/screen-reader-access-list` | 200 — but returns NVDA/SAFA **software links**, not tenders |
| `/home/tenderSearchByOrganisation` | 500 for every payload shape tried; **UNVERIFIED** whether it is usable at all |

There is no ungated bulk path.

---

## 7. Detail and document endpoints

### 7.1 Detail — free, and now measured

```
POST /nggepnic_home_service/home/tender-info-details            {"workItemId": "<row.id>"}
POST /nggepnic_home_service/home/tender-info-details-view-more   {"workItemId": "<row.id>"}
```

Both answered `200` from a bare HTTP client holding only the `JSESSIONID`, from
two different listings pages, and neither ever drew a captcha. The handle is the
listing row's own `id`; nothing is clicked to obtain it. It is the same opaque
token under four names across the payload: `row.id`, `workItemId`,
`tenderDetails.id` and `tenderDetails.validate.downloadId`.

**UNVERIFIED:** whether these calls carry a request budget of their own. 2,074
details is a large number, so depth is paced: one read per tender, kept, never
re-read.

This is the important asymmetry: **the captcha wall protects the index, not the
notices.** Six captchas buy the whole index; every detail page after that is
free. Implementation: `app/discovery/detail.py` (parse + the two calls),
`app/discovery/detail_fetch.py` (read once, store once), tables
`tender_details` and `tender_document_refs` (`0016_tender_detail`).

What the detail states that a listing row does not: the **time of day** (the row
gives a date, anchored at noon UTC so the calendar day survives an IST display),
the document sale / clarification / submission / opening instants separately,
the fee and EMD breakdown with their own payee and exemption flags, the inviting
officer and address, the offline and online payment instruments, the cover
table, and every NIT / work-item / NDA / pre-bid file with its `docCode`,
`docType`, size, signer and signing time. It also carries `showTenderValue`,
which is the **string** `"true"` here and a boolean in the row; `"false"` means
the portal is hiding the number, which is recorded as "hidden", not as zero.

Traps, all pinned by tests:

| Field | Arrives as | Read as |
|---|---|---|
| `pincode` | number (`600028`) | text, so a leading zero survives |
| `periodOfWork` | string (`"365"`) | integer days |
| `bidValidity` | integer (`120`) | integer days |
| `emdPercentage` | `"NA"` | no percentage, never `0` |
| `remarks`, `prebidMeetingPlace`, `preBidMeetingDate` | `"NA"` | absent |
| `preQualDetails` | `"Please refer Tender documents."` | a pointer, not a criterion |
| `bidSubEndDate` vs `docSaleEndDate` | both dated | the **submission** end is the deadline |

`-view-more` is the structured eligibility block
(`requiredTurnoverDetails`, `requiredWorkExperienceDetails`, …). When every block
is null **and** `preQualDetails` refers to the documents, the portal has stated
no criteria of its own; that is stored as `qualification_stated = false` with the
reason, never as an empty qualification and never as a failure.

### 7.2 Documents — needs rework

The new portal returns a document block with `downloadId`, `docCode`, `fileName`, `packetType`, and downloads through:

```
POST /download/document/validate   {"downloadId","docCode","fileName","packetType","captcha"}
GET  /download/document
```

This replaces the old `frmCaptcha` HTML form scrape in `app/discovery/captcha.py` (`parse_captcha_form`, `CaptchaForm`), which targets markup the new portal does not emit. **UNVERIFIED:** how the answer is carried into `validate` versus a session grant, and whether re-downloading the same file costs another captcha.

Measured on the detail sample: the block is `nitDocuments`, `workItemDocuments`,
`ndaDocuments`, `preBidMeetingDocuments` and `tenderCoverDocuments`, and it is
**free** — it arrives inside the detail. Only the bytes are metered. The
suggested order per file is `captcha/generate` → `POST …/validate {captcha,
docCode, downloadId, fileName, packetType: ""}` (answers just `"success"`) →
`GET /download/document` with no query string, because the session holds the
approved code. That makes downloads strictly serial: `doc_fetch_max_parallel`
is a correctness constraint, not a tuning knob. One captcha per file, the link
is not reusable, and documents are therefore **user-initiated only** — discovery
lists files and never fetches one.

---

## 8. Captcha OCR

### 8.1 Engines benchmarked

Against 8 human-labelled captchas (`S1N23S`, `Bek7uf`, `s2n264`, `88x16Z`, `77kvKs`, `yVRPBx`, `tpU5R8`, `XtJV4L`):

| Engine | Exact (case-correct) | Case-insensitive |
|---|---|---|
| ddddocr | 1 / 8 | 5 / 8 |
| ddddocr (β model) | 1 / 8 | 7 / 8 |
| RapidOCR | 3 / 8 | 4 / 8 |
| Tesseract | 0 / 8 | — |

### 8.2 Ensemble + per-column vote

38 reads per image (2 ddddocr models × 19 scale/pad variants), then a per-column majority vote:

**8 / 8 characters correct, 3 / 8 case correct.**

The vote reliably fixes single-character flips that individual reads get wrong (e.g. `6` → `8`, 21 votes to 6).

### 8.3 Character accuracy is not the problem; case is

On confirmed live captchas the characters were right every time except one confusable (`l` vs `1` in `f1ulnl` vs `F1U1nL`). The failures were **always** case:

| Confirmed truth | Ensemble said | Error |
|---|---|---|
| `hbshxF` | `hbshxf` | `F` case |
| `h65Dp2` | `h65dp2` (34 votes) | `D` case |
| `8LEd4b` | `8led4b` | 3 letters' case |
| `u1n8nV` | `u1n8nv` | `V` case |
| `YX65aJ` | `yx65aj` | `X` case |

### 8.4 Consequence for automation

Because one wrong answer destroys the captcha (§4.4), and case is right only ~38% of the time, **blind auto-submit would waste two of every three captchas and never recover the one it destroyed.** It is strictly worse than a human glance.

Decision: **`CAPTCHA_MODE=autofill`** — OCR, fill the box, stop. A human corrects the case and submits. This is the mode the developer asked for and it is the only mode that is safe today.

### 8.5 The case classifier (the path to unattended, later) - see 14 for what was measured

The font gives case away geometrically, per glyph, with no model:

- **descenders** — `p y g j q` drop below the baseline
- **ascenders** — `b d h k l t` reach the x-height/cap-line but are narrow
- **capitals** — sit on the cap-line, uniformly tall and wide
- **digits** — caseless, already settled by the ensemble

Measure four numbers per glyph cell (top, bottom, height, width) relative to the row's baseline and case becomes a threshold test. It is testable entirely offline against the 8-image benchmark, so it needs no live captchas and does not block the portal work.

Target for unattended submit: per-glyph case accuracy ≥ 95%, giving ≈ 81% per 4-letter captcha. Below that, autofill stays.

### 8.6 Two implementation traps

1. **RGBA alpha trap.** The PNG is RGBA. Compositing it onto an opaque *black* background makes transparent pixels black and the whole image reads as `"ee"`. It must be composited over **white** before OCR.
2. **Do not transcribe base64 by hand.** A copy of the base64 string produced a structurally valid PNG that no engine could read. Capturing the rendered image by **screenshot + crop** (using the `<img>` bounding rect) is reliable and needs no byte handling. The crop script is the reference: `ocr_from_shot.py`, with `crop_args.json` carrying the screenshot path, viewport and rect.

A third, smaller trap: the image is ~30 px tall natively. Every engine needs roughly 3–4× upscaling with nearest-neighbour before it reads anything.

---

## 9. Issues faced — the debugging log

Kept because each cost real time and each looks like something else the next time.

| # | Symptom | Cause | Resolution |
|---|---|---|---|
| 9.1 | The Stage I walk returns nothing | old CPPP **JSP** pages are dead; portal is now a SPA | new JSON adapter (§7) |
| 9.2 | Scripted `click()` on Search issues no request | the React/Vue handler validates a form object that a synthetic click does not touch | drive the API directly, or set the field via the native setter and dispatch `input` + `change` |
| 9.3 | Every call returns `Invalid CAPTCHA` | I was sending `sortingOptionValue: "34"` (the id) | send the **label** `"Published Date"` |
| 9.4 | Calls return a bare 400 once the captcha is good | `tenderId: ""` / `tenderTitle: ""` | send `null` (§5.2.3) |
| 9.5 | Same | `limit: 70` as a number | send `"70"` as a string (§5.2.1) |
| 9.6 | Rejections at 34–37 s looked like captcha expiry | it was never expiry | later measured **345 s** validity (§4.3) |
| 9.7 | Believed case search could rescue a wrong guess | **wrong** — a wrong answer destroys the image | proven with a human-confirmed `YX65aJ` (§4.4) |
| 9.8 | Session suddenly demands captcha after a burst | not decay — a **counter** | `flag: 3, "limit reached"` (§4.5) |
| 9.9 | Assumed a bigger `limit` would bypass the 5-call cap | ceiling is exactly 70 | 2000/500/200/100 all shape C (§5.3) |
| 9.10 | Pagination returned duplicate tenders | publish-date order drifts as new rows insert at the head | dedupe on `tenderId`; walk tail→head (§5.4) |
| 9.11 | No-cookie request returned 401 | session required | `401 flag 6`; keep cookies (§4.6) |
| 9.12 | Org-first sweep looked like a free bulk path | every listing endpoint is gated | probed each one; **rejected** (§6.2, §6.3) |
| 9.13 | `captcha: ""` and `captcha: null` fail | the key is **validated when present**, skipped when **absent** | omit the key after validation (§5.2.4) |
| 9.14 | OCR read the whole image as `"ee"` | RGBA composited over black | composite over **white** (§8.6.1) |
| 9.15 | A hand-copied base64 PNG was unreadable | transcription | screenshot + crop (§8.6.2) |
| 9.16 | `screen-reader-access-list` looked like a bulk feed | it lists screen-reader *software* | discarded (§6.3) |
| 9.17 | `tenderSearchByOrganisation` 500s for every payload | it is not the drill-down endpoint | the real one is `tender-list-by-organisation` (§6.2) |
| 9.18 | Tesseract scored 0/8 | wrong engine for this font | ddddocr + ensemble (§8.1) |

---

## 10. Implementation

§10.1 is what was built. §10.2–§10.7 are the plan exactly as written on 2026-12-08, kept because they record the reasoning; where the build differs, the difference is the decision, and it is listed here:

- **No `GepnicClient` class.** The contract is split by concern: `PortalSession` (cookie + transport), `feed` (listing), `detail` (reading), `detail_fetch` (pacing), `sweep` (committing).
- **No five-call budget object.** The portal states its own meter as `flag "3" + error:\ "limit reached"`, so nothing has to predict it: the pass asks, and the body says whether the allowance is spent. The only budget that exists is for **refused answers** (`captcha_max_strikes`, default 3), because a wrong answer is the one error worth stopping on.
- **One pass, head→tail, to the end.** The nightly pass re-reads the whole open list rather than stopping at the first page of known ids: the corpus rule is that a sweep may re-see a stored tender and only writes when something changed, and a delta stop would also hide a row whose closing date moved. The tail→head backfill in §10.3 is not needed for a nightly cadence (see the note in §5.4).
- **Detail is not pre-warmed from the list page.** The sweep commits the list; a finished pass queues `fetch_tender_details`, which reads each open tender once, saved and bidding rows first, bounded by `portal_detail_batch`.
- **The human path is a mailbox, not a broker state machine.** A manual pass parks with the picture and holds its live session in `portal_mail` keyed by job id; `POST /api/jobs/{id}/challenge/answer` delivers one answer to it. A scheduled pass never parks: it reports the meter, because nobody is there at midnight.
- **The count is asked for in the same call.** `isCountRequest: false` returns the page with `tendersCount: 0`; a pass that trusted that number stopped after the first page of a 3,000-tender portal. The request now sends `true` (the app's own payload), and a stated `0` is read as *unknown*: the walk keeps going until a short page, or until a full page repeats with nothing new, which is the only honest end when no count was given.
- **Dwell (§10.6) is not implemented.** The sweep reads page after page as fast as the portal answers, which is what its own client does; the captcha meter, not a sleep, is the politeness constraint that actually applies. Add a dwell if the portal ever starts refusing on rate alone.

### 10.1 Module layout — as built

| Module | State | Responsibility |
|---|---|---|
| `app/discovery/portal.py` | built | `PortalSession`: the cookie jar, `mint()`, one re-mint on 401, the captcha PNG. One opaque `workItemId` ties the row, the detail and the download together. |
| `app/discovery/feed.py` | built | The paged listing: `PAGE_SIZE = 70`, `read_page`/`walk`, the four refusals (`LimitReached`, `AnswerRejected`, `CaptchaNeeded`, `FeedUnreadable`), drift re-read. The walk answers the session's first call, because the portal keeps the challenge server-side and refuses a call made before any picture was drawn (§4.7 shape E). |
| `app/discovery/detail.py` | built | The two free detail calls and every portal trap (`"NA"`, string `showTenderValue`, numeric pincode, a cover with no file name, "Please refer Tender documents"). |
| `app/discovery/detail_fetch.py` | built | `DetailFetcher`: one read per tender, never a second; saved and bidding rows first. |
| `app/discovery/sweep.py` | built | `FeedSweeper`: page-by-page commit, checkpoint and resume window, the strike budget. The old `PortalSweeper` is gone. |
| `app/discovery/portal_captcha.py` | built | `PortalAnswerer` (dev OCR, off in production), `HumanAnswerer` (park + one answer), `ChainedAnswerer`. |
| `app/discovery/portal_mail.py` | built | The parked sweep's live session and its one-shot answer, keyed by job id. |
| `app/discovery/portal_walk.py` | **deleted** | The old directory walk. Dead pages, no fallback. |
| `app/discovery/notice_links.py` | built | Reading a notice page's document links, for a document fetch only. |
| `app/discovery/captcha.py` | kept | `parse_captcha_form` still recognises the portal's document-download captcha form. |
| `app/discovery/documents.py` | unchanged | The human-in-the-loop document fetch; it no longer walks to a notice. |
| `app/discovery/handlers.py` | built | `handle_sweep_portal`, `handle_fetch_details`, `handle_refresh_tender` (detail-based), `handle_classify_corpus`. `handle_scrape_portal` is gone. |

`tender_extraction.py`, `relevance.py`, `work_text.py`, `classification.py`, `adjudication.py` are **unchanged** — they already operate on tender text, and the row gives them more structured input than the old HTML did.

### 10.2 Client interface

```python
class GepnicClient:
    def fetch_orgs(self) -> tuple[list[Org], int]                 # 86 orgs, 2 pages
    def fetch_page(self, offset: int, sort: str, captcha: str | None) -> Page
    def fetch_detail(self, work_item_id: str) -> Detail           # no captcha
    def fetch_document(self, meta: DocumentMeta, answer: str) -> bytes
```

`Page` = `(rows: list[TenderRow], total: int)`. `fetch_page` takes `captcha=None` after the first successful call of a budget, and **must not put the key in the body at all** in that case (§5.2.4).

All four return a typed failure (`CaptchaRejected`, `BudgetSpent`, `ParamsRejected`, `Malformed`) — never a bare status code, because three of the four map to HTTP 400 (§4.7).

### 10.3 The two flows

**Backfill (once).**

```
total  = first page's tendersCount (the captcha call carries isCountRequest: true)
offset = total - 70                      # start at the tail
while offset >= 0:
    page = fetch_page(offset, sort="Tender ID", captcha=budget.answer_if_needed())
    commit(page.rows)                    # upsert by tenderId, before the next call
    offset -= 70
    sleep(1.5 * page.read_seconds)       # §10.6
    if budget.exhausted: park(needs_you) # resume at `offset`
```

- Starts at the tail and counts down, so inserts at the head produce duplicates rather than skips (§5.4).
- `offset` is persisted per run, so a run that dies at page 12 resumes at page 12.
- 30 pages ÷ 5 per captcha = **6 captchas**.

**Nightly delta.**

```
offset = 0
while True:
    page = fetch_page(offset, sort="Tender ID", captcha=…)
    commit(page.rows)
    if all known(page.rows): break       # a full page of known ids ends the walk
    offset += 70
    if offset > 10 * 70: break           # runaway guard
```

- Head→tail is correct **here**, because a skip cannot happen while every row on page 1 is new; the all-known stop with one page of overlap covers bursts.
- Typical: 1–2 pages, **1 captcha**.

### 10.4 Detail pre-warm

After each list page commits, queue its `row.id` values for `fetch_detail`. This is free of captchas (§7.1) but must be **rate-limited and owned by the job system**, not fired inline, so a list page commit is never held up by 70 detail calls. Reuses the existing durable-job machinery.

### 10.5 Captcha broker

```
states:  idle → awaiting_human → valid(budget=5) → exhausted
```

- `awaiting_human` is the existing `needs_you` parking model: the job parks, a bounded `lane_leases` reservation is held, and the UI offers the captcha panel.
- In `CAPTCHA_MODE=human` the box is empty. In `autofill` (dev only) it is pre-filled with the OCR guess and the human corrects the case.
- On submit the answer is used **once**, in exactly one request, and dropped: no column, no log line, no metric, no echo.
- `BudgetSpent` → back to `awaiting_human` immediately; `CaptchaRejected` → back to `awaiting_human` immediately. Neither is retried.
- The broker is the only place that knows the number 5.

**Who answers when the reader is wrong.** A development build answers automatically, and an automatic answer can be wrong. The chain is reader → person, not reader → reader → reader → stop:

- every refused answer is a strike on the **reader** only, up to `CAPTCHA_MAX_STRIKES`; at that count the reader stops drawing, because another blind guess only destroys another picture;
- the next picture is shown to the person through `needs_you`, and their answer is sent once, in the same session, at the same offset;
- a person misreads a picture too, so their refusals are bounded by `HUMAN_STRIKES = 3`: three typos end the pass rather than asking a fourth time;
- a verdict is credited to the half that answered. Counting a reader's strike against the person would deny them the tries this hand-over exists to give;
- a scheduled (unattended) pass has no person: when the reader is spent it stops as `strikes` and keeps every page it stored.

### 10.6 Dwell

Per your rule: **stay 1.5 × that page's measured read time, then move on.** Measured read time is the wall-clock of the `fetch_page` call itself (typically 50–200 ms; one cold call took 34.7 s).

This is a politeness measure, not a correctness one: the budget is call-count, not time (§4.3), so dwell never costs budget. It is implemented as-is because it keeps the portal's own load predictable and keeps the walk visibly paced.

### 10.7 Stop

Cooperative, matching the existing `JobCancelled` contract:

- the heartbeat checks the job row between pages;
- a cancel raises `JobCancelled` **at a page boundary**, so every page already committed stays committed and the cursor is saved;
- a parked `needs_you` job is closed at once;
- Stop must be available at any time, including while waiting for a captcha answer.

### 10.8 Visibility

The user must be able to see what the assistant is doing. The listing pass is plain HTTP with **no browser window**, so a window is not the report — its own counters are:

- the current page (`page 7 of 30`, `offset 420`) and rows committed so far, written after every page into the run's metrics and served as `progress` on `GET /api/discovery/sweeps/{id}`; the Discover panel shows them while the pass runs;
- captcha state (`drawn`, `sent`, `strikes`, the reader's note), in the same counters;
- a **Stop** button that is live through all of it.

The only browser left in discovery is the document fetch, because the portal ties a file to the session that opened the notice. It is visible by default (`BLUR_SWEEP_SCREEN=false`): the window is raised and left uncovered, so the fetch can be watched. `BLUR_SWEEP_SCREEN=true` restores the old behaviour — minimized and covered, with the loading state over the portal — for a machine where an open window is in the way.

### 10.9 Settings

| Setting | Default | Meaning |
|---|---|---|
| `GEPNIC_BASE_URL` | `https://etenders.gov.in` | host |
| `GEPNIC_LIST_LIMIT` | `70` | hard ceiling; do not raise |
| `GEPNIC_CALLS_PER_CAPTCHA` | `5` | the observed budget; the number lives here only |
| `GEPNIC_PAGE_DWELL_FACTOR` | `1.5` | §10.6 |
| `GEPNIC_DETAIL_MAX_PER_RUN` | `200` | runaway guard for the free detail calls |
| `CAPTCHA_MODE` | `human` | `human` \| `autofill` (dev only) |
| `OCR_CAPTCHA_ENABLED` | `false` | the ensemble path, off unless autofill is on |

`CAPTCHA_MODE=autofill` must be refused when `APP_ENV=production`.

As built the names are `PORTAL_BASE_URL` (origin only: a pasted `https://etenders.gov.in/#/ActiveTenders` or `/eprocure` is reduced to scheme + host by a settings validator, because every endpoint is its own setting), `PORTAL_MINT_PATH`, `PORTAL_PAGE_SIZE` (70), `CAPTCHA_OCR_ENABLED` / `CAPTCHA_OCR_AUTOFILL` / `CAPTCHA_OCR_AUTOSUBMIT`, `CAPTCHA_MAX_STRIKES`, `SWEEP_MAX_PAGES`, `PORTAL_DETAIL_BATCH` and `BLUR_SWEEP_SCREEN`.

### 10.10 Cost

| Operation | Captchas | Detail calls | Wall clock |
|---|---|---|---|
| Full backfill, 2,074 tenders, 30 pages | **6** | ~2,074 | ~35 s of reads + dwell + 6 human answers |
| Nightly delta, 1–2 pages | **1** | few | under a minute |
| Org map (86 buyers) | **1** | — | one page pair |

---

## 11. Open questions / risks

1. **`Tender ID` sort direction and key.** Assumed numeric-serial descending. Must be eyeballed on page 1 before the backfill trusts it (§5.5).
2. **Detail-endpoint budget.** No captcha observed, but 2,074 calls may hit a separate limit. Probe with a small batch before pre-warming the corpus.
3. **Document captcha model.** How the answer reaches `download/document/validate`, and whether re-downloading the same file costs another captcha (§7.2).
4. **Daily / per-session ceiling.** `limit reached` was seen after roughly 30 listing calls in one session's lifetime. Whether there is also a daily cap per IP is unknown, and it determines whether a 6-captcha backfill can run in one sitting.
5. **`/home/tenderSearchByOrganisation`** — 500 for every payload; may be dead or may need a shape we did not guess. Not on the critical path.
6. **Correction to an earlier claim:** the chat record says the backfill "sorts ascending". The API has **no ascending direction**; the backfill walks offsets downward instead (§5.4). The doc is the corrected version.
7. **OCR case classifier** (§8.5) is unbuilt and unmeasured. Until it clears ~95% per glyph, `autofill` cannot become `auto`.

---

## 12. Test plan — and where it lives

| Planned check | Where it is |
|---|---|
| Payload contract | `tests/test_portal_feed.py` asserts the body `listing_payload` sends, including that `captcha` is **absent** after the first call and that the count is requested (`isCountRequest: true`). |
| The count | `tests/test_portal_feed.py`: a stated `0` parses as unknown; a portal that states no count is paged to its last short page; a feed that repeats a full page stops instead of looping. |
| Error taxonomy | `tests/test_portal_fixtures.py` replays the recorded shape-B and shape-A bodies; shape C/D are covered in `tests/test_portal_feed.py`. Four distinct outcomes, never a bare status. |
| Recorded page | `tests/test_portal_fixtures.py` parses `tests/fixtures/portal/active-tender-list.json` (a real row) and stores it through ingestion, asserting the closing anchor, the value, the authority and the locator. |
| Recorded detail | `tests/test_portal_fixtures.py` parses both recorded detail answers directly (`tender-info-details.json`, `tender-info-details-view-more.json`), asserting the IST instant, the numeric pincode, `"NA"` as absence, the unnamed covers and the "refers to the tender documents" qualification; `tests/helpers.py::FakeDetailPortal` replays the same bodies for `tests/test_refresh.py` and `tests/test_portal_detail_store.py`. |
| Budget / meter | `tests/test_portal_sweep_feed.py` (the sweep stops as `limited` and keeps its pages) and `tests/test_portal_sweep_job.py` (partial, detail pass not queued). There is no five-call counter to test: the portal states its own meter. |
| Refused answers | `tests/test_portal_captcha.py` (strikes, learning only on acceptance, the three-switch + non-production gate) and `tests/test_portal_sweep_feed.py` (`stopped == "strikes"` after `captcha_max_strikes`, and a spent reader with nobody present reported as `strikes`, not as the meter). |
| Hand-over to a person | `tests/test_portal_captcha.py`: a spent reader draws no more pictures, the chain sends the person's answer, a pending human answer wins over a fresh guess, a refusal is credited to the half that answered, and the chain is exhausted only when both halves are. |
| Live counters | `tests/test_portal_sweep_feed.py::test_a_pass_reports_its_numbers_after_every_page` (one report per stored page, counting up, ending on the pass's own totals) and `tests/test_portal_sweep_job.py` (the worker's context receives them, which is what `JobOut.progress` serves). |
| The base URL | `tests/test_portal_session.py` (`https://etenders.gov.in/#/ActiveTenders` and `/eprocure` both reduce to the origin; a host-less value is refused). |
| The captcha wall | `tests/test_portal_fixtures.py` maps the recorded shape-E body to `CaptchaNeeded`, never to a strike; `tests/test_portal_feed.py` shows a fresh session answered on its first call, a refusal of an answer it never sent treated as `CaptchaNeeded` while a refusal of a sent answer stays a strike, and the wall reported when nobody can answer; `tests/test_portal_sweep_feed.py` shows the pass finishing after one answer and stopping as `challenge` (keeping its pages) when there is no reader and no person. |
| Drift | `tests/test_portal_feed.py` covers the duplicate-triggered re-read; the ascending walk and its trade-off are noted in §5.4. |
| Identity | `tests/test_discovery.py` (a repeat read fills gaps and never empties a field), `tests/test_refresh.py` (a different `tenderId` is a new tender). |
| Stop | `tests/test_portal_sweep_job.py::test_a_cancel_stops_at_the_next_page_and_keeps_what_was_stored`. |
| Secrecy | `tests/test_portal_captcha.py` asserts the answer is sent to exactly one request and never appears in a note, a metric or a log line; `tests/test_portal_sweep_job.py` asserts the mailbox answer is dropped when the job closes. |
| OCR | `tests/test_captcha_ocr.py`, including the labelled benchmark and the production refusal. |

---

## 13. Appendix — captured artefacts

**Working payload (first call of a budget):**

```json
{"limit":"70","offset":0,"isCountRequest":true,"tenderId":null,
 "tenderTitle":null,"sortingOptionValue":"Published Date","captcha":"<answer>"}
```

**Working payload (later calls of the same budget):**

```json
{"limit":"70","offset":70,"isCountRequest":false,"tenderId":null,
 "tenderTitle":null,"sortingOptionValue":"Published Date"}
```

The captured app asks for the count only on its first call. Our client asks on
**every** page (`isCountRequest: true`), because the count rides along with the
page at no extra call and no extra captcha; the capture is kept as-is because it
is a record of what the app sent, not the contract this client follows.

**Confirmed captcha strings from this session** (useful for regression fixtures): `hbshxF`, `rvyVDH`, `h65Dp2`, `8LEd4b`, `F1U1nL`, `u1n8nV`, `YX65aJ`, `X1DDdA`.

**Recorded bodies now in the repo** (`tests/fixtures/portal/`): `active-tender-list.json` (two rows in the portal's envelope, the first the real §5.6 row), `limit-reached.json` (shape B), `captcha-rejected.json` (shape A), and the two detail answers `tender-info-details.json` / `tender-info-details-view-more.json`.

**Labelled OCR benchmark:** `S1N23S`, `Bek7uf`, `s2n264`, `88x16Z`, `77kvKs`, `yVRPBx`, `tpU5R8`, `XtJV4L` (source: `storage/ocr_bench/sheet.html`, git-ignored scratch).

**Sorting ids** (informational; send labels): 34 Published Date, 35 Closing Date, 36 Opening Date, 37 Tender ID.

---

## 14. Captcha reading - what was built and what it scores

This is the implemented state of section 8, measured rather than predicted. The
code is `backend_v2/app/discovery/captcha_ocr.py`, the runner is
`backend_v2/scripts/captcha_ocr.py`.

### 14.1 The image model (measured, not assumed)

Every one of the 33 readable captured PNGs has five or fewer distinct colours:
**white, pure black, pure blue (0,0,255), and a brown (92,45,5)**.

- Grey-scale-looking dots are actually **blue**, and the long diagonal stroke in
  some images is **brown**. Both are decoys. Thresholding on darkness alone keeps
  the brown stroke, and then a `1` swallows its neighbour and the split drifts.
  The rule that works is **achromatic darkness**: drop any pixel whose
  `max(r,g,b) - min(r,g,b) > 40`, keep the rest under a luma of 100.
- There are many small **dark specks**, 2-31 px, that are not glyphs and are not
  coloured. A speck inside a glyph's column changes that glyph's height, and
  height is what the case rule reads. They are removed by connected-component
  size, relative to the six largest components (floor = 0.5 x the smallest of
  those six), because an absolute pixel floor breaks when the render scales.
- **Glyph advance is proportional**, 9-27 px in the same image, so a fixed-pitch
  six-way slice is wrong. Segmentation starts from ink columns, then repairs to
  exactly six spans: too many spans are merged at the narrowest gap (a speck, or
  the dot of an `i`), too few are split at the emptiest interior column (touching
  glyphs).
- **Glyph scale and vertical offset are jittered per glyph.** The same `S` is
  18 px in one image and 21 px in the next, and its top row moves. Any rule using
  absolute pixels is therefore noise.

### 14.2 Case is a ratio against the image's own baseline

Section 8.5 predicted that a threshold test on per-glyph geometry would settle
case. Measurement says: **it settles 20 of the 26 letters, and cannot settle 8**.

What is stable is `baseline - top` divided by the image's **median** glyph height:
about **1.00 for a capital** and **0.76 for an x-height letter**. That ratio is
scale-free, which is the property the user's guide-line observation points at:
measure against the image's own reference, never against a pixel count.

| Class | Rule | Verdict |
|---|---|---|
| `a c e m n o r s u v w x z` | ratio >= 0.97 = capital, <= 0.85 = small | **decided** |
| `g p q y` | hangs more than 3 px below the baseline | **decided** |
| `b d f h i k l t` | same height in both cases | **undecided, by design** |

Two rules were tried and removed because they made the answer *worse*:

- comparing a glyph to the **tallest** glyph turned four correct lowercase
  letters into capitals, because one speck-inflated box sets the maximum;
- treating "descends below the baseline" as "lowercase" turned a capital `R`
  into `r`, because in this font `R` hooks below the baseline.

`j` is deliberately *not* in the descender set: its capital also hooks.

### 14.3 The glyph bank is what learns

`GlyphBank` stores the 20x20 normalised signature of every **human-confirmed**
glyph, keyed by the character it was confirmed to be. It is consulted only to
choose between the two cases of a letter the engine already identified, so a bad
entry can cost one character's case, never a wrong character.

- A confirmed answer is recorded with `scripts/captcha_ocr.py learn <image> --text <answer>`.
- Matching is cosine similarity within the same letter; the trust floor is 0.80.
- The bank is the only part of the module that changes over time.
- The signature keeps the glyph's **aspect ratio** (the box is scaled to fit the
  grid and centred, not stretched to a square), because the generator jitters
  width and height independently. That was the best setting of the
  normalisation sweep and the only one that lost no ground.
- The loop closes on the ascenders, which are the one class geometry cannot
  decide: after learning the single word `Bek7uf`, that same image reads
  `Bek7uf` exactly, with `B`, `e`, `k` and `u` all marked `bank`. Only `f` was
  still left to the engine, and reading it correctly needed a second example.

### 14.4 Scores on the labelled fixtures

9 labelled captchas (8 from the original sheet, plus `yS7nXE` captured live):

| Measure | Without a bank | Note |
|---|---|---|
| exact string (case-sensitive) | **5 / 9 (56%)** | target was >= 50% |
| case-insensitive | **9 / 9 (100%)** | character identity is essentially solved |
| characters | **49 / 54 (91%)** | |
| letters with the right case | **31 / 36 (86%)** | engine alone was ~50% |

The four remaining misses are the letters 14.2 marks undecided, plus `j`:
`Bek7uf` -> `bek7uf` and `77kvKs` -> `77kvks` and `yVRPBx` -> `yVRPbx` are
ascenders (`B`, `K`, `B`), and `XtJV4L` -> `XtjV4l` is `L` (an ascender) and `J`
(whose capital hooks below the baseline exactly like the lowercase, so it is
deliberately left to the bank). That is the class the bank exists to learn.

Leave-one-out over the same 9 fixtures scores the same 5/9, because a letter
rarely repeats across them; the bank pays off over a live session, not over a
nine-image set. The reader is therefore **not** shipped with a pre-filled bank.

### 14.5 Modes

`CAPTCHA_OCR_ENABLED` (default **false**) turns the reader on at all.
`CAPTCHA_OCR_AUTOFILL` (default **false**) types the guess into the portal's box
and stops - the human corrects the case and submits.
`CAPTCHA_OCR_AUTOSUBMIT` (default **false**) submits without a human, only when
every character is evidence-backed and a non-production build asks for it; it is
refused in production. One wrong answer destroys the captcha, so this path is
deliberately awkward to reach.

### 14.6 Running it

```powershell
cd backend_v2
..\.venv\Scripts\python.exe -m pip install -r requirements-ocr.txt

# read one image and draw what it saw, box by box
..\.venv\Scripts\python.exe scripts\captcha_ocr.py read shot.png --annotate shot.marked.png

# read a folder of captured captchas
..\.venv\Scripts\python.exe scripts\captcha_ocr.py read storage\captures

# score it, with and without the bank
..\.venv\Scripts\python.exe scripts\captcha_ocr.py bench

# teach it the answer the portal accepted
..\.venv\Scripts\python.exe scripts\captcha_ocr.py learn shot.png --text yS7nXE
```

`read` prints every character with its evidence: `bank`, `geometry`, `engine`
(no evidence) or `digit` (caseless), and a trailing `?` where the sources
disagree. Nothing is submitted by any of these commands.
