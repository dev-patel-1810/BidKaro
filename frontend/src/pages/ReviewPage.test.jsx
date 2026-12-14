import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ReviewPage } from "./ReviewPage";
import { api } from "../lib/api";

vi.mock("../lib/api", () => ({
  api: { get: vi.fn(), post: vi.fn() },
}));

vi.mock("../contexts/ToastContext", () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn() }),
}));

vi.mock("react-i18next", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useTranslation: () => ({
      t: (key, options) => {
        if (options?.defaultValue) return options.defaultValue;
        if (key === "review.aiState") {
          return `AI: ${options.state}`;
        }
        if (key.startsWith("review.aiStates.")) {
          return options?.defaultValue || key.split(".").pop();
        }
        if (key === "review.rulesTier") {
          return `Rules tier ${options.tier}`;
        }
        if (key === "review.counts") {
          return `${options.hidden} rules · ${options.ai} ai · ${options.pending} pending`;
        }
        if (key === "review.matched") {
          return `Matched: ${options.terms}`;
        }
        return key;
      },
    }),
  };
});

const row = {
  id: "tender-1",
  title: "Supply of uniforms to the Road Transport Office",
  authority: "Road Transport Office",
  reference: "RTO/2027/1",
  location: "Kerala",
  closing_at: "2027-01-10T12:00:00Z",
  tier: 7,
  rules_tier: 7,
  bucket: "hidden",
  rules_bucket: "hidden",
  matched_terms: [],
  reasons: ["No declared word describes the work."],
  ai_state: "pending",
  suggested_phrase: "Supply of uniforms",
};

function renderPage() {
  return render(
    <MemoryRouter>
      <ReviewPage />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  api.get.mockReset();
  api.post.mockReset();
});

describe("ReviewPage", () => {
  it("says the surface is off when the API answers 404", async () => {
    api.get.mockRejectedValueOnce({ status: 404, message: "Not found." });

    renderPage();

    expect(await screen.findByText("review.disabledTitle")).toBeInTheDocument();
    expect(screen.getByText("review.disabledBody")).toBeInTheDocument();
    expect(api.get).toHaveBeenCalledWith("/review/status");
  });

  it("lists a rules rejection and asks for the missing phrase", async () => {
    api.get.mockImplementation((path) => {
      if (path === "/review/status") return Promise.resolve({ enabled: true });
      return Promise.resolve({
        tab: "rejected_rules",
        counts: { rejected_rules: 1, rejected_ai: 0, pending: 0 },
        items: [row],
        total: 1,
      });
    });
    api.post.mockResolvedValue({ tender_id: "tender-1" });

    renderPage();

    expect(await screen.findByText(row.title)).toBeInTheDocument();
    expect(screen.getByText("1 rules · 0 ai · 0 pending")).toBeInTheDocument();
    expect(screen.getByText("review.note")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "review.relevant" }));
    expect(screen.getByText("review.relevantTitle")).toBeInTheDocument();
    // The suggested phrase is the notice's own wording, not an invention.
    expect(screen.getByDisplayValue("Supply of uniforms")).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "review.confirmRelevant" }),
    );

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/review/tender-1/relevant", {
        phrase: "Supply of uniforms",
      }),
    );
  });

  it("confirms a rejection without inventing a phrase", async () => {
    api.get.mockImplementation((path) => {
      if (path === "/review/status") return Promise.resolve({ enabled: true });
      return Promise.resolve({
        tab: "rejected_ai",
        counts: { rejected_rules: 0, rejected_ai: 1, pending: 0 },
        items: [{ ...row, ai_state: "hidden", rules_bucket: "possible" }],
        total: 1,
      });
    });
    api.post.mockResolvedValue({ tender_id: "tender-1", dismissed: true });

    renderPage();

    expect(await screen.findByText(row.title)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "review.notRelevant" }));
    expect(screen.getByText("review.notRelevantTitle")).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "review.confirmNotRelevant" }),
    );

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/review/tender-1/not-relevant", {
        phrase: undefined,
      }),
    );
  });
});
