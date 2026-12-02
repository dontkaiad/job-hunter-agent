import { describe, it, expect, vi } from "vitest";
import {
  scoreBand,
  salaryText,
  dateText,
  stackText,
  laneForStatus,
  actionsForStatus,
  LANES,
  workFormatText,
} from "./lib.js";
import { pipelineQuery, api, ApiError } from "./api.js";

describe("scoreBand", () => {
  it("classifies the four bands with a distinct borderline", () => {
    expect(scoreBand(90)).toBe("green");
    expect(scoreBand(75)).toBe("green");
    expect(scoreBand(74)).toBe("amber");
    expect(scoreBand(50)).toBe("amber");
    expect(scoreBand(49)).toBe("borderline");
    expect(scoreBand(40)).toBe("borderline");
    expect(scoreBand(39)).toBe("red");
    expect(scoreBand(null)).toBe("none");
    expect(scoreBand(undefined)).toBe("none");
  });
});

describe("salaryText", () => {
  it("prefers display, falls back to min-max, else em dash", () => {
    expect(salaryText({ display: "~290k ₽" })).toBe("~290k ₽");
    expect(salaryText({ min: 200, max: 300, currency: "RUB" })).toBe(
      "200–300 RUB"
    );
    expect(salaryText({ max: 300, currency: "USD" })).toBe("300 USD");
    expect(salaryText({})).toBe("—");
    expect(salaryText(null)).toBe("—");
  });
});

describe("dateText / stackText", () => {
  it("formats date and stack", () => {
    expect(dateText("2026-06-20T10:00:00Z")).toBe("2026-06-20");
    expect(dateText(null)).toBe("—");
    expect(stackText(["python", "fastapi"])).toBe("python, fastapi");
    expect(stackText([])).toBe("—");
  });
});

describe("laneForStatus", () => {
  it("maps statuses to their own lane, null otherwise", () => {
    expect(laneForStatus("surfaced")).toBe("surfaced");
    expect(laneForStatus("approved")).toBe("approved");
    expect(laneForStatus("researched")).toBe("approved");
    expect(laneForStatus("drafted")).toBe("approved");
    expect(laneForStatus("sent")).toBe("sent");
    // Each post-send funnel step gets its own lane, so stage is visible from
    // which section a vacancy sits in.
    expect(laneForStatus("screening")).toBe("screening");
    expect(laneForStatus("interview")).toBe("interview");
    expect(laneForStatus("offer")).toBe("offer");
    expect(laneForStatus("declined")).toBe("declined");
    expect(laneForStatus("rejected")).toBe(null);
    expect(laneForStatus("backlog")).toBe(null);
  });
});

describe("actionsForStatus", () => {
  it("returns per-state actions", () => {
    expect(actionsForStatus("surfaced").map((a) => a.action)).toEqual([
      "approve",
      "backlog",
      "reject",
    ]);
    expect(actionsForStatus("backlog").map((a) => a.action)).toEqual([
      "approve",
      "reject",
    ]);
    // «Отклонить» takes an optional reason + chips; «Пропустить» is gone.
    const reject = actionsForStatus("surfaced").find((a) => a.action === "reject");
    expect(reject).toMatchObject({ label: "Отклонить", needsReason: true, chips: true });
    expect(actionsForStatus("surfaced").map((a) => a.label)).not.toContain("Пропустить");
    // approved/researched fork: generate a draft, OR skip straight to sent
    // (T27/T28) when the vacancy doesn't need a cover letter — plus decline.
    expect(actionsForStatus("approved").map((a) => a.action)).toEqual([
      "draft",
      "sent",
      "decline",
    ]);
    expect(actionsForStatus("researched").map((a) => a.action)).toEqual([
      "draft",
      "sent",
      "decline",
    ]);
    expect(actionsForStatus("drafted").map((a) => a.action)).toEqual([
      "sent",
      "decline",
    ]);
    // Post-send funnel (mirrors states.py T13..T21).
    expect(actionsForStatus("sent").map((a) => a.action)).toEqual([
      "screening",
      "decline",
      "close",
    ]);
    expect(actionsForStatus("screening").map((a) => a.action)).toEqual([
      "interview",
      "decline",
      "close",
    ]);
    expect(actionsForStatus("interview").map((a) => a.action)).toEqual([
      "offer",
      "decline",
      "close",
    ]);
  });
});

describe("pipelineQuery", () => {
  it("omits any/empty values and serializes active filters", () => {
    expect(pipelineQuery({})).toBe("");
    expect(
      pipelineQuery({
        status: "surfaced",
        minScore: 50,
        maxScore: 60,
        remote: "true",
        processed: "false",
        q: "  python  ",
      })
    ).toBe(
      "?status=surfaced&min_score=50&max_score=60&remote=true&processed=false&q=python"
    );
    expect(pipelineQuery({ status: "all", remote: "any", q: "   " })).toBe("");
  });

  it("borderline view params: min_score=40&max_score=50 (half-open)", () => {
    // The BorderlineView calls api.listPipeline({ minScore: 40, maxScore: 50 }).
    // max_score=60 is half-open (score < 60), so score=60 is excluded. This is
    // the correct band for 40–49 distinct from the 50–74 amber.
    expect(pipelineQuery({ minScore: 40, maxScore: 50 })).toBe(
      "?min_score=40&max_score=50"
    );
  });

  it("minScore=0 is included (falsy-but-valid value)", () => {
    // 0 is a valid score (not empty/null), so it must NOT be omitted.
    expect(pipelineQuery({ minScore: 0 })).toBe("?min_score=0");
  });

  it("empty q omitted; whitespace-only q omitted", () => {
    expect(pipelineQuery({ q: "" })).toBe("");
    expect(pipelineQuery({ q: "   " })).toBe("");
  });
});

// ---------------------------------------------------------------------------
// TESTER-ADDED: missing coverage.
// ---------------------------------------------------------------------------

describe("scoreBand edge cases", () => {
  it("score=0 is red (not none)", () => {
    expect(scoreBand(0)).toBe("red");
  });

  it("score=100 is green", () => {
    expect(scoreBand(100)).toBe("green");
  });

  it("NaN is none", () => {
    expect(scoreBand(NaN)).toBe("none");
  });

  it("40-49 is DISTINCT from 50-74 (the whole point of the borderline band)", () => {
    const band40 = scoreBand(40);
    const band49 = scoreBand(49);
    const band50 = scoreBand(50);
    const band74 = scoreBand(74);
    // All borderline values must share one label, all amber another, and the two must differ.
    expect(band40).toBe("borderline");
    expect(band49).toBe("borderline");
    expect(band50).toBe("amber");
    expect(band74).toBe("amber");
    expect(band40).not.toBe(band50);
  });
});

describe("LANES titles", () => {
  it("has one lane per pipeline stage, including the post-send funnel", () => {
    expect(LANES).toHaveLength(7);
    expect(LANES[0]).toEqual({ key: "surfaced", title: "Ожидают решения" });
    expect(LANES[1]).toEqual({ key: "approved", title: "Одобрено" });
    expect(LANES[2]).toEqual({ key: "sent", title: "Отправлено" });
    expect(LANES[3]).toEqual({
      key: "screening",
      title: "Ответили / скрининг",
    });
    expect(LANES[4]).toEqual({ key: "interview", title: "Собес" });
    expect(LANES[5]).toEqual({ key: "offer", title: "Оффер 🎉" });
    expect(LANES[6]).toEqual({ key: "declined", title: "Отклонено" });
  });
});

describe("actionsForStatus — match backend transitions", () => {
  it("sent state offers the post-send funnel (screening/decline/close)", () => {
    // The old deterministic T13 sent->closed is gone; SENT now has manual exits.
    expect(actionsForStatus("sent").map((a) => a.action)).toEqual([
      "screening",
      "decline",
      "close",
    ]);
  });

  it("skipped/closed/offer return empty (actually terminal states)", () => {
    expect(actionsForStatus("skipped")).toEqual([]);
    expect(actionsForStatus("closed")).toEqual([]);
    expect(actionsForStatus("offer")).toEqual([]);
  });

  it("rejected/declined are re-approvable (T25/T26), not terminal", () => {
    expect(actionsForStatus("rejected").map((a) => a.action)).toEqual([
      "approve",
    ]);
    expect(actionsForStatus("declined").map((a) => a.action)).toEqual([
      "approve",
    ]);
  });

  it("offer is only reachable after interview (not from sent/screening)", () => {
    expect(actionsForStatus("sent").map((a) => a.action)).not.toContain("offer");
    expect(actionsForStatus("screening").map((a) => a.action)).not.toContain(
      "offer",
    );
    expect(actionsForStatus("interview").map((a) => a.action)).toContain("offer");
  });

  it("drafted returns [sent, decline] (T12 drafted->sent, T24 drafted->declined)", () => {
    const actions = actionsForStatus("drafted").map((a) => a.action);
    expect(actions).toEqual(["sent", "decline"]);
  });

  it("backlog has no 'backlog' action (cannot self-loop)", () => {
    const actions = actionsForStatus("backlog").map((a) => a.action);
    expect(actions).not.toContain("backlog");
  });

  it("surfaced does NOT offer 'draft' directly (must approve first)", () => {
    // The backend T11/T10 chain only runs from approved/researched.
    // Offering 'draft' from surfaced would cause a 409 on the backend.
    const actions = actionsForStatus("surfaced").map((a) => a.action);
    expect(actions).not.toContain("draft");
    expect(actions).not.toContain("sent");
  });
});

describe("api.js 401 redirect handler", () => {
  it("redirects to /login on a 401 response", async () => {
    // Mock fetch to return a 401.
    const mockLocation = { href: "" };
    const originalLocation = Object.getOwnPropertyDescriptor(
      globalThis,
      "location"
    );
    Object.defineProperty(globalThis, "location", {
      value: mockLocation,
      writable: true,
      configurable: true,
    });
    global.fetch = vi.fn().mockResolvedValue({
      status: 401,
      ok: false,
      text: async () => "",
    });

    // The call should throw (to stop callers) and set window.location.href.
    await expect(api.listPipeline({})).rejects.toThrow();
    expect(mockLocation.href).toBe("/login");

    // Restore.
    if (originalLocation) {
      Object.defineProperty(globalThis, "location", originalLocation);
    }
    vi.restoreAllMocks();
  });
});

describe("api.js 409 does NOT redirect (surfaces to caller)", () => {
  it("throws ApiError with status 409, does not redirect to /login", async () => {
    const mockHref = { href: "" };
    const orig = Object.getOwnPropertyDescriptor(globalThis, "location");
    Object.defineProperty(globalThis, "location", {
      value: mockHref,
      writable: true,
      configurable: true,
    });
    global.fetch = vi.fn().mockResolvedValue({
      status: 409,
      ok: false,
      statusText: "Conflict",
      text: async () => JSON.stringify({ detail: "cannot approve from sent" }),
    });

    await expect(api.act(1, "approve")).rejects.toMatchObject({ status: 409 });
    // Must NOT redirect.
    expect(mockHref.href).toBe("");

    if (orig) Object.defineProperty(globalThis, "location", orig);
    vi.restoreAllMocks();
  });
});

describe("workFormatText", () => {
  it("says «Гибрид» for hybrid even though a hybrid role has remote = true", () => {
    expect(workFormatText("hybrid", true)).toBe("Гибрид");
  });
  it("remote -> да, office -> нет (work_format wins over the old flag)", () => {
    expect(workFormatText("remote", true)).toBe("да");
    expect(workFormatText("office", false)).toBe("нет");
    expect(workFormatText("office", true)).toBe("нет");
  });
  it("an old card without work_format shows the old remote value", () => {
    expect(workFormatText(null, true)).toBe("да");
    expect(workFormatText(undefined, false)).toBe("нет");
    expect(workFormatText(null, null)).toBeNull();
  });
});
