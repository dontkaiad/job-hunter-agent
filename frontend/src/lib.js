// PURE display helpers — no I/O. Kept separate from the API client and the
// React components so they can be unit-tested directly.

import {
  SURFACED,
  APPROVED,
  RESEARCHED,
  DRAFTED,
  SENT,
  SCREENING,
  INTERVIEW,
  OFFER,
} from "./states.js";

// The surface threshold T (backend: Config.surface_threshold / SURFACE_THRESHOLD, 50 since
// 2026-11-09). Keep in sync with the server.
export const SURFACE_THRESHOLD = 50;

// Score band classification. The BORDERLINE band (T-10 .. T-1, i.e. 40-49) is deliberately a
// distinct colour (orange) from the amber surfaced band so sub-surface candidates read
// differently at a glance.
//   green      >= 75
//   amber      T .. 74      (50-74)
//   borderline T-10 .. T-1  (40-49, distinct orange)
//   red        < T-10       (< 40)
//   none       null/undefined score
export function scoreBand(score) {
  if (score == null || Number.isNaN(score)) return "none";
  if (score >= 75) return "green";
  if (score >= SURFACE_THRESHOLD) return "amber";
  if (score >= SURFACE_THRESHOLD - 10) return "borderline";
  return "red";
}

// Salary cell text: prefer the server's bot-card display string; else compose
// from min/max + currency; else em dash.
export function salaryText(salary) {
  if (!salary) return "—";
  if (salary.display) return salary.display;
  const { min, max, currency } = salary;
  const cur = currency ? ` ${currency}` : "";
  if (min != null && max != null) return `${min}–${max}${cur}`;
  if (max != null) return `${max}${cur}`;
  if (min != null) return `${min}${cur}`;
  return "—";
}

// Compact date (YYYY-MM-DD) from an ISO timestamp; em dash when absent/bad.
export function dateText(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toISOString().slice(0, 10);
}

export function stackText(stack) {
  if (!stack || !stack.length) return "—";
  return stack.join(", ");
}

// Which lane an item belongs to based on its status. Items in any other state
// (rejected/skipped/backlog/closed/discovered/...) return null and are not
// shown in the lanes unless a filter surfaces them in a flat list.
//
// Each post-send funnel step (sent/screening/interview/offer) gets its OWN
// lane so a vacancy's stage is visible from the section it sits in, rather
// than all of them piling into one "sent" bucket.
export function laneForStatus(status) {
  if (status === SURFACED) return "surfaced";
  if (status === APPROVED || status === RESEARCHED || status === DRAFTED)
    return "approved";
  if (status === SENT) return "sent";
  if (status === SCREENING) return "screening";
  if (status === INTERVIEW) return "interview";
  if (status === OFFER) return "offer";
  if (status === "declined") return "declined";
  return null;
}

// Ordered lane definitions for the kanban+table main view.
export const LANES = [
  { key: "surfaced", title: "Ожидают решения" },
  { key: "approved", title: "Одобрено" },
  { key: "sent", title: "Отправлено" },
  { key: "screening", title: "Ответили / скрининг" },
  { key: "interview", title: "Собес" },
  { key: "offer", title: "Оффер 🎉" },
  { key: "declined", title: "Отклонено" },
];

// Apply verdict (job_hunter/verdict.py): computed by the server, only for cards awaiting a decision;
// the server also sends them already ordered (yes, maybe, no, by score inside a group).
// The «Формат» line of a vacancy: «Гибрид» for a hybrid role, «да» for remote, «нет» for office. A card
// without work_format (an old extraction) shows the old remote value. Display only: the Remote filter and
// the stored remote flag are unchanged (a hybrid role still has remote = true).
export function workFormatText(workFormat, remote) {
  if (workFormat === "hybrid") return "Гибрид";
  if (workFormat === "remote") return "да";
  if (workFormat === "office") return "нет";
  if (remote == null) return null;
  return remote ? "да" : "нет";
}

export const VERDICT_LABELS = { yes: "да", maybe: "под вопросом", no: "нет" };

// Reason chips offered on «Отклонить» (codes match job_hunter/skip_reasons.py).
export const REJECT_CHIPS = [
  { code: "stale", label: "неактуальна" },
  { code: "geo", label: "не возьмут: гео/виза" },
  { code: "fit", label: "не мой профиль/стек" },
  { code: "seniority", label: "seniority" },
  { code: "pay", label: "зарплата" },
  { code: "other", label: "другое" },
];

// The per-state action buttons shown INSIDE the detail panel. Each entry is
// {action, label}; action maps 1:1 to a POST endpoint.
export function actionsForStatus(status) {
  switch (status) {
    case SURFACED:
      return [
        { action: "approve", label: "Одобрить" },
        { action: "backlog", label: "В бэклог" },
        { action: "reject", label: "Отклонить", needsReason: true, chips: true },
      ];
    case "backlog":
      return [
        { action: "approve", label: "Одобрить" },
        { action: "reject", label: "Отклонить", needsReason: true, chips: true },
      ];
    case APPROVED:
    case RESEARCHED:
      // Not every vacancy needs a generated cover letter — some are applied
      // to with just a form/resume. Fork here: generate a draft (T10/T11
      // chain, then T12 send) or skip straight to sent (T27/T28).
      return [
        { action: "draft", label: "Сгенерировать отклик" },
        { action: "sent", label: "Отправлено" },
        { action: "decline", label: "Отклонить", needsReason: true },
      ];
    case DRAFTED:
      return [
        { action: "sent", label: "Отметить отправленным" },
        { action: "decline", label: "Отклонить", needsReason: true },
      ];
    // Post-send response funnel (mirrors states.py T13..T21). decline/close are
    // available at every funnel stage; offer only after an interview.
    case SENT:
      return [
        { action: "screening", label: "Ответили / скрининг" },
        { action: "decline", label: "Отказ" },
        { action: "close", label: "Закрыть" },
      ];
    case SCREENING:
      return [
        { action: "interview", label: "Собес" },
        { action: "decline", label: "Отказ" },
        { action: "close", label: "Закрыть" },
      ];
    case INTERVIEW:
      return [
        { action: "offer", label: "Оффер 🎉" },
        { action: "decline", label: "Отказ" },
        { action: "close", label: "Закрыть" },
      ];
    case "declined":
    case "rejected":
      return [{ action: "approve", label: "Вернуть в работу" }];
    default:
      return [];
  }
}
