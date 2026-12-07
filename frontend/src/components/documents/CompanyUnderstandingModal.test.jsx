import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { CompanyUnderstandingModal } from "./CompanyUnderstandingModal";
import { api } from "../../lib/api";

vi.mock("../../lib/api", () => ({
  api: { get: vi.fn(), patch: vi.fn() },
}));

vi.mock("../../contexts/ToastContext", () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn() }),
}));

const t = (key, options) => options?.defaultValue ?? key;

vi.mock("react-i18next", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useTranslation: () => ({ t }),
  };
});

const capability = {
  id: "cap-1",
  name: "Court record digitisation",
  description: "Scanning and indexing court files.",
  state: "proposed",
  page_index: 3,
  printed_label: "3",
  excerpt: "We digitise court records and back-file registers.",
  quote_verified: true,
  is_ocr: false,
  aliases: [],
  origin: "document",
};

const payload = {
  documents: [],
  capabilities: [capability],
  experiences: [],
  counts: {
    capabilities: 1,
    experiences: 0,
    confirmed_capabilities: 0,
    confirmed_experiences: 0,
  },
};

beforeEach(() => {
  api.get.mockReset();
  api.patch.mockReset();
  api.get.mockResolvedValue(payload);
  api.patch.mockResolvedValue({ ...capability, state: "confirmed" });
});

describe("CompanyUnderstandingModal", () => {
  it("confirms one capability in place and does not reload the panel", async () => {
    render(<CompanyUnderstandingModal open onClose={() => {}} />);

    await screen.findByText("Court record digitisation");
    expect(api.get).toHaveBeenCalledTimes(1);

    fireEvent.click(
      screen.getByRole("button", { name: "documents.understanding.confirm" }),
    );

    await waitFor(() => expect(api.patch).toHaveBeenCalledTimes(1));
    expect(api.patch).toHaveBeenCalledWith("/company/capabilities/cap-1", {
      state: "confirmed",
    });
    await waitFor(() =>
      expect(
        screen.queryByRole("button", {
          name: "documents.understanding.confirm",
        }),
      ).not.toBeInTheDocument(),
    );

    // A per-item confirmation changes only that row: reloading the whole panel
    // would reset its scroll position and re-read every document for nothing.
    expect(api.get).toHaveBeenCalledTimes(1);
  });
});
