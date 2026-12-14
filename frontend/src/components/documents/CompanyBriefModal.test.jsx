import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { CompanyBriefModal } from "./CompanyBriefModal";
import { api } from "../../lib/api";

vi.mock("../../lib/api", () => ({
  api: { get: vi.fn(), post: vi.fn() },
}));

vi.mock("../../contexts/ToastContext", () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn() }),
}));

const t = (key, options) => {
  if (key === "documents.brief.stored") return `Stored v${options.version}`;
  if (key === "documents.digest.version") return `Note v${options.version}`;
  if (key === "documents.digest.generatedAt") return `Generated ${options.date}`;
  if (key === "documents.digest.phrase") return `Matched ${options.phrase}`;
  if (key === "documents.digest.decided") return `Decided ${options.date}`;
  if (key === "documents.digest.expiry") return `Expires after ${options.days} days`;
  if (options?.defaultValue) return options.defaultValue;
  return key;
};

vi.mock("react-i18next", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useTranslation: () => ({ t }),
  };
});

const brief = {
  brief: {
    id: "brief-1",
    version: 4,
    source_kind: "human",
    payload: {
      summary: "Document scanning and digitisation.",
      core_terms: [{ term: "document scanning", role: "core" }],
      adjacent_terms: [],
      support_terms: [],
      generic_terms: [],
      projects: [],
      certifications: [],
      rules_version: "2026-12-01.1",
    },
  },
  terms: {},
  rules_version: "2026-12-01.1",
};

const digest = {
  digest: {
    id: "digest-1",
    version: 2,
    text: "Updated 3 December 2026. This note is written from two decisions.\n\nYou kept \"Court record digitisation\" (2 December 2026).",
  },
  decisions: [
    {
      tender_id: "tender-1",
      title: "Court record digitisation",
      verdict: "relevant",
      phrase: "document scanning",
      decided_at: "2026-12-02T10:00:00Z",
    },
  ],
  pending: { new: 1, expired: 0 },
  feedback_enabled: true,
  expiry_days: 182,
};

beforeEach(() => {
  api.get.mockReset();
  api.post.mockReset();
});

describe("CompanyBriefModal", () => {
  it("shows the learned note from real decisions and regenerates it", async () => {
    api.get.mockImplementation((path) => {
      if (path === "/company/brief") return Promise.resolve(brief);
      if (path === "/company/brief/versions") return Promise.resolve({ items: [] });
      if (path === "/company/digest") return Promise.resolve(digest);
      return Promise.reject(new Error(`unexpected ${path}`));
    });
    api.post.mockResolvedValue({
      ...digest,
      digest: { ...digest.digest, version: 3, text: "Regenerated note." },
      reopened: 2,
    });

    render(<CompanyBriefModal open onClose={() => {}} />);

    fireEvent.click(
      await screen.findByRole("button", {
        name: "documents.brief.tabs.learned",
      }),
    );

    expect(
      screen.getByText("Updated 3 December 2026. This note is written from two decisions."),
    ).toBeInTheDocument();
    expect(screen.getByText("Court record digitisation")).toBeInTheDocument();
    expect(screen.getByText(/Matched document scanning/)).toBeInTheDocument();
    expect(screen.getByText("Note v2")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "documents.digest.regenerate" }));

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/company/digest/generate", {}),
    );
    expect(await screen.findByText("Regenerated note.")).toBeInTheDocument();
  });

  it("says there is no note yet instead of inventing prose", async () => {
    api.get.mockImplementation((path) => {
      if (path === "/company/brief") return Promise.resolve(brief);
      if (path === "/company/brief/versions") return Promise.resolve({ items: [] });
      if (path === "/company/digest") {
        return Promise.resolve({
          digest: null,
          decisions: [],
          pending: { new: 0, expired: 0 },
          feedback_enabled: true,
          expiry_days: 182,
        });
      }
      return Promise.reject(new Error(`unexpected ${path}`));
    });

    render(<CompanyBriefModal open onClose={() => {}} />);
    fireEvent.click(
      await screen.findByRole("button", {
        name: "documents.brief.tabs.learned",
      }),
    );

    expect(
      screen.getByText("documents.digest.noDecisions"),
    ).toBeInTheDocument();
    expect(screen.queryByText("documents.digest.regenerate")).not.toBeInTheDocument();
  });
});
