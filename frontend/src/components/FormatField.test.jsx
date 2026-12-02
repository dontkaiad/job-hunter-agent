import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { FormatField } from "./DetailPanel.jsx";

const html = (detail) => renderToStaticMarkup(<FormatField detail={detail} />);

describe("FormatField (detail panel)", () => {
  it("is labelled «Формат», not «Удалёнка»", () => {
    const out = html({ work_format: "remote", remote: true });
    expect(out).toContain("Формат");
    expect(out).not.toContain("Удалёнка");
  });

  it("shows the four cases", () => {
    expect(html({ work_format: "hybrid", remote: true })).toContain("Гибрид");
    expect(html({ work_format: "remote", remote: true })).toContain(">да<");
    expect(html({ work_format: "office", remote: false })).toContain(">нет<");
    expect(html({ work_format: null, remote: true })).toContain(">да<");     // old card: the remote value
  });

  it("is absent when neither is known", () => {
    expect(html({ work_format: null, remote: null })).toBe("");
  });
});
