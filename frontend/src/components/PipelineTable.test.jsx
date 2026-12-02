import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, cleanup, fireEvent } from "@testing-library/react";
import React from "react";
import PipelineTable from "./PipelineTable.jsx";

const row = (id, verdict, extra = {}) => ({
  id,
  score: 70,
  role: `Role ${id}`,
  company: "Examplesoft",
  stack: [],
  salary: {},
  verdict,
  verdict_reason: `reason ${id}`,
  badges: [],
  ...extra,
});

describe("PipelineTable apply verdict", () => {
  afterEach(cleanup);

  it("mutes a «no» row but keeps it visible and clickable, in the server's order", () => {
    const onSelect = vi.fn();
    const items = [row(1, "yes"), row(2, "maybe"), row(3, "no", { badges: ["Part-time"] })];
    render(<PipelineTable items={items} selectedId={null} onSelect={onSelect} />);

    const rows = screen.getAllByRole("row").slice(1);
    expect(rows.map((r) => r.textContent.slice(r.textContent.indexOf("Role"), r.textContent.indexOf("Role") + 6)))
      .toEqual(["Role 1", "Role 2", "Role 3"]);
    expect(rows[2].className).toContain("row-verdict-no");
    expect(rows[0].className).not.toContain("row-verdict-no");
    expect(screen.getByText("под вопросом").getAttribute("title")).toBe("reason 2");
    expect(screen.getByText("Part-time")).toBeDefined();

    fireEvent.click(rows[2]);
    expect(onSelect).toHaveBeenCalledWith(3);
  });

  it("shows no verdict mark for a card without one", () => {
    render(<PipelineTable items={[row(1, null)]} selectedId={null} onSelect={() => {}} />);
    expect(screen.queryByText("да")).toBeNull();
    expect(screen.queryByText("нет")).toBeNull();
  });
});

describe("PipelineTable publication date", () => {
  afterEach(cleanup);

  it("labels the column «Опубликовано» and shows an em dash when the post date is unknown", () => {
    const items = [
      row(1, "yes", { published_at: "2026-11-20T23:30:00+00:00" }),
      row(2, "yes", { published_at: null }),
    ];
    render(<PipelineTable items={items} selectedId={null} onSelect={() => {}} />);
    expect(screen.getByText("Опубликовано")).toBeDefined();
    expect(screen.queryByText("Дата")).toBeNull();
    const rows = screen.getAllByRole("row").slice(1);
    const dateCell = (r) => r.querySelectorAll("td")[5].textContent;
    expect(dateCell(rows[0])).toBe("2026-11-20");   // the UTC calendar day of the post
    expect(dateCell(rows[1])).toBe("—");
  });
});
