import { fireEvent, render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PortfolioCard } from "@/components/futures/PortfolioCard";

function view() {
  return render(
    <PortfolioCard balance={1234.5} pnlToday={42.5} onOpenDetails={vi.fn()} />,
  );
}

describe("PortfolioCard privacy toggles", () => {
  it("starts with both numbers masked", () => {
    const { getAllByText } = view();

    // Two masked values, one per field.
    expect(getAllByText("*****")).toHaveLength(2);
  });

  it("reveals the balance without touching the PNL", () => {
    const { getByLabelText, getByText, getAllByText } = view();

    fireEvent.click(getByLabelText("Hiện số dư"));

    expect(getByText("1,234.50")).toBeInTheDocument();
    // The PNL eye still reads "Show PNL" — it is still masked.
    expect(getByLabelText("Hiện PNL")).toBeInTheDocument();
    expect(getAllByText("*****")).toHaveLength(1);
  });

  it("reveals the PNL without touching the balance", () => {
    const { getByLabelText, getByText, getAllByText } = view();

    fireEvent.click(getByLabelText("Hiện PNL"));

    expect(getByText("+42.50")).toBeInTheDocument();
    expect(getByLabelText("Hiện số dư")).toBeInTheDocument();
    expect(getAllByText("*****")).toHaveLength(1);
  });
});
