import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen } from "@testing-library/react";

import { Modal } from "./Modal";

function advance(ms = 40) {
  act(() => {
    vi.advanceTimersByTime(ms);
  });
}

describe("Modal", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("focuses its close button once when it opens, without scrolling", () => {
    const focus = vi.spyOn(HTMLElement.prototype, "focus");
    const { rerender } = render(
      <Modal open onClose={() => {}} title="Terms">
        Body
      </Modal>,
    );
    advance();

    expect(focus).toHaveBeenCalledTimes(1);
    expect(focus).toHaveBeenCalledWith({ preventScroll: true });

    // A parent passing a fresh inline callback is a plain re-render, not a new
    // opening: re-focusing here would scroll the dialog back to the top while
    // a person is reading it.
    rerender(
      <Modal open onClose={() => {}} title="Terms">
        Body
      </Modal>,
    );
    advance();

    expect(focus).toHaveBeenCalledTimes(1);
  });

  it("focuses again only after it is closed and reopened", () => {
    const focus = vi.spyOn(HTMLElement.prototype, "focus");
    const { rerender } = render(
      <Modal open onClose={() => {}} title="Terms">
        Body
      </Modal>,
    );
    advance();
    expect(focus).toHaveBeenCalledTimes(1);

    rerender(
      <Modal open={false} onClose={() => {}} title="Terms">
        Body
      </Modal>,
    );
    rerender(
      <Modal open onClose={() => {}} title="Terms">
        Body
      </Modal>,
    );
    advance();

    expect(focus).toHaveBeenCalledTimes(2);
  });

  it("closes with the latest callback when Escape is pressed", () => {
    const first = vi.fn();
    const second = vi.fn();
    const { rerender } = render(
      <Modal open onClose={first} title="Terms">
        Body
      </Modal>,
    );
    rerender(
      <Modal open onClose={second} title="Terms">
        Body
      </Modal>,
    );

    act(() => {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    });

    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledTimes(1);
  });

  it("keeps its content mounted and closes from its own button", () => {
    const onClose = vi.fn();
    render(
      <Modal open onClose={onClose} title="Terms">
        Read me
      </Modal>,
    );

    expect(screen.getByText("Read me")).toBeInTheDocument();
    screen.getByRole("button", { name: "Close" }).click();
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
