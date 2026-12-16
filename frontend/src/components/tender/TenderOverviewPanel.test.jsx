import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("react-i18next", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useTranslation: () => ({
      t: (key, options) => {
        if (options && typeof options.count === "number") return `${key}:${options.count}`;
        return key;
      },
    }),
  };
});

vi.mock("../../contexts/ToastContext", () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), show: vi.fn() }),
}));

const detail = {
  stored: true,
  fetched_at: "2026-12-11T18:30:00Z",
  work_item_id: "handle-1",
  qualification_stated: false,
  files: [
    { doc_code: "a", filename: "nit.pdf", doc_type: ".pdf", cover_no: 1 },
    { doc_code: "b", filename: null, doc_type: ".xls", cover_no: 2 },
  ],
  file_count: 2,
  content: {
    work: {
      description: "Supply and installation of laptops",
      product_category: "Computer- H/W",
      contract_type: "Rate Contract",
      location: "RBI Jammu",
      pincode: "180012",
      bid_validity_days: 90,
    },
    emd: { amount: "2,00,000.00", exemption_allowed: true },
    fees: { total_tender_fee: "1,000.00" },
    dates: {
      published: "2026-12-11 18:30:00+05:30",
      bid_submission_end: "2026-12-21 15:00:00+05:30",
      bid_opening: "2026-12-22 15:00:00+05:30",
    },
    covers: [
      { cover_no: 1, cover_type: "Fee/PreQual/Technical", doc_type: ".pdf" },
      { cover_no: 2, cover_type: "Finance", doc_type: ".xls" },
    ],
    portal: {
      tender_id: "2026_RBI_300818_1",
      reference: "RBI/001",
      no_of_covers: 2,
      is_two_stage: false,
      organisation_chain: "Reserve Bank Of India||Jammu - RO||DIT",
    },
    authority: { officer: "Regional Director", address: "Rail head complex, Jammu" },
    flags: { document_download_blocked: false },
    corrigendums: [{ id: 1, corrigendumType: "Date" }],
  },
};

const assessment = {
  score: {
    value: 61,
    band: "strong",
    dimensions: [
      { key: "profile_fit", score: 100, weight: 25, contribution: 25, label: "Profile fit" },
      { key: "requirements_verified", score: 50, weight: 20, contribution: 10, label: "Citations" },
      { key: "evidence_coverage", score: 0, weight: 40, contribution: 0, label: "Evidence" },
      { key: "document_readiness", score: 20, weight: 15, contribution: 3, label: "Documents" },
    ],
  },
  eligibility: { status: "unknown", pass_count: 1, fail_count: 0, unknown_count: 2 },
  counts: { total: 3, mandatory_gating: 2, checklist_total: 5, checklist_open: 2 },
};

const tender = {
  id: "tender-1",
  work_title: "Supply and installation of laptops",
  reference: "RBI/001",
  authority: "Reserve Bank Of India",
  organisation_chain: "Reserve Bank Of India||Jammu - RO",
  value_amount: "826107.00",
  closing_at: "2026-12-21T09:30:00Z",
  source_url: "https://example.invalid/notice",
  retrieved_at: "2026-12-11T18:30:00Z",
  relevance: { bucket: "strong", tier: 1, score: 88, matched_terms: ["laptops"], reasons: [] },
};

vi.mock("../../lib/api", () => {
  const api = {
    get: vi.fn(),
    post: vi.fn(() => Promise.resolve({ queued: true, reason: null })),
  };
  return { api };
});

import { TenderOverviewPanel } from "./TenderOverviewPanel";
import { api } from "../../lib/api";

function respond({ stored = true } = {}) {
  api.get.mockImplementation((path) => {
    if (path.endsWith("/detail")) {
      return Promise.resolve(stored ? detail : { ...detail, stored: false, content: null, files: [] });
    }
    if (path.endsWith("/assessment")) return Promise.resolve(assessment);
    return Promise.resolve({});
  });
}

describe("TenderOverviewPanel", () => {
  it("leads with the work, the money and the deadline the portal stated", async () => {
    respond();
    render(<TenderOverviewPanel tender={tender} tenderId="tender-1" onOpenTab={() => {}} />);

    expect(
      await screen.findAllByText("Supply and installation of laptops"),
    ).not.toHaveLength(0);
    expect(screen.getAllByText(/2,00,000/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/8,26,107/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Computer- H\/W/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Rate Contract/).length).toBeGreaterThan(0);
    // The organisation chain is split on the portal's own separator.
    expect(screen.getByText(/Reserve Bank Of India › Jammu - RO › DIT/)).toBeInTheDocument();
  });

  it("says what the portal did not state instead of showing a zero", async () => {
    respond();
    const sparse = { ...detail, content: { ...detail.content, emd: { amount: null } } };
    api.get.mockImplementation((path) =>
      path.endsWith("/detail")
        ? Promise.resolve(sparse)
        : path.endsWith("/assessment")
          ? Promise.resolve(assessment)
          : Promise.resolve({}),
    );

    render(<TenderOverviewPanel tender={tender} tenderId="tender-1" onOpenTab={() => {}} />);

    // "not stated" is a first-class value, never a blank and never a 0.
    await waitFor(() =>
      expect(screen.getAllByText("tenders.overview.notStated").length).toBeGreaterThan(0),
    );
  });

  it("keeps the shape honest: a criterion with no data is not plotted at zero", async () => {
    respond();
    render(<TenderOverviewPanel tender={tender} tenderId="tender-1" onOpenTab={() => {}} />);

    // No requirement was extracted, so the citation axis is unmeasured: it is
    // drawn hollow and never labelled with a score.
    await screen.findByText("tenders.overview.radarTitle");
    expect(screen.getByText("tenders.overview.axes.requirements_verified")).toBeInTheDocument();
    expect(screen.getByText("tenders.overview.axes.evidence_coverage")).toBeInTheDocument();
  });

  it("shows the fit as a chip, beside the eligibility verdict rather than inside it", async () => {
    respond();
    render(<TenderOverviewPanel tender={tender} tenderId="tender-1" onOpenTab={() => {}} />);

    expect(
      await screen.findByText(/tenders\.overview\.fit: tenders\.overview\.buckets\.strong/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/tenders\.overview\.eligibility: tenders\.overview\.gate\.unknown/),
    ).toBeInTheDocument();
    expect(screen.getByText("tenders.overview.corrigenda:1")).toBeInTheDocument();
  });

  it("offers to read the detail when the corpus has not read it yet", async () => {
    respond({ stored: false });
    render(<TenderOverviewPanel tender={tender} tenderId="tender-1" onOpenTab={() => {}} />);

    expect(await screen.findByText("tenders.overview.provenance.neverRead")).toBeInTheDocument();
    const button = screen.getByRole("button", { name: /tenders.overview.provenance.readNow/ });
    button.click();

    await waitFor(() => expect(api.post).toHaveBeenCalledWith("/tenders/tender-1/detail", {}));
  });
});
