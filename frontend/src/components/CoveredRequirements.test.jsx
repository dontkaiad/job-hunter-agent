import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { CoveredRequirements } from "./DetailPanel.jsx";

describe("CoveredRequirements", () => {
  it("shows every pair, folded", () => {
    const html = renderToStaticMarkup(
      <CoveredRequirements pairs={[{ quote: "SQL basics", profile_line: "PostgreSQL schema design" }]} />,
    );
    expect(html).toContain("<details");
    expect(html).not.toContain("open");
    expect(html).toContain("«SQL basics» → PostgreSQL schema design");
    expect(html).toContain("(1)");
  });

  it("is absent when nothing is covered", () => {
    expect(renderToStaticMarkup(<CoveredRequirements pairs={[]} />)).toBe("");
    expect(renderToStaticMarkup(<CoveredRequirements pairs={undefined} />)).toBe("");
  });
});
