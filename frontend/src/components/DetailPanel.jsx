import React, { useEffect, useRef, useState, useCallback } from "react";
import { api } from "../api.js";
import { actionsForStatus, REJECT_CHIPS, salaryText, VERDICT_LABELS, workFormatText } from "../lib.js";

// Side panel showing one item's full detail (GET /api/items/:id) plus the
// per-state action buttons (POST /api/items/:id/<action>). On a successful
// action it updates itself with the returned ItemDetail and calls onUpdated so
// the parent list can refresh the changed row. 409 -> a brief inline notice;
// 401 is handled in the api client (-> /login).
export default function DetailPanel({ itemId, onClose, onUpdated }) {
  const [detail, setDetail] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [notice, setNotice] = useState(null);
  const [busy, setBusy] = useState(false);
  const [declineReason, setDeclineReason] = useState("");
  // Which reason-taking action is open: null | "decline" | "reject".
  const [awaitingReason, setAwaitingReason] = useState(null);
  const [chips, setChips] = useState([]);
  const panelRef = useRef(null);

  const load = useCallback(async (id) => {
    setLoading(true);
    setError(null);
    setNotice(null);
    try {
      const d = await api.getItem(id);
      setDetail(d);
    } catch (e) {
      setError(e.status === 404 ? "Позиция не найдена" : "Ошибка загрузки");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (itemId != null) load(itemId);
  }, [itemId, load]);

  // Bring the panel into view when a row is opened. The panel is position:sticky
  // (stays visible while scrolling the list), but clicking a row far down would
  // otherwise leave the freshly-opened panel above the viewport — scroll it in.
  useEffect(() => {
    if (itemId != null && panelRef.current) {
      panelRef.current.scrollIntoView?.({ behavior: "smooth", block: "start" });
    }
  }, [itemId]);

  async function runAction(action, body = null) {
    setBusy(true);
    setNotice(null);
    try {
      const updated = await api.act(itemId, action, body);
      setDetail(updated);
      setAwaitingReason(null);
      setDeclineReason("");
      setChips([]);
      if (onUpdated) onUpdated(updated);
    } catch (e) {
      if (e.status === 409) {
        setNotice("Действие недоступно для текущего статуса");
      } else if (e.status === 404) {
        setNotice("Позиция не найдена");
      } else {
        setNotice("Ошибка выполнения действия");
      }
    } finally {
      setBusy(false);
    }
  }

  function handleActionClick(action, needsReason) {
    if (needsReason) {
      setAwaitingReason(action);
      setDeclineReason("");
      setChips([]);
    } else {
      runAction(action);
    }
  }

  function toggleChip(code) {
    setChips((cur) => (cur.includes(code) ? cur.filter((c) => c !== code) : [...cur, code]));
  }

  function cancelReason() {
    setAwaitingReason(null);
    setDeclineReason("");
    setChips([]);
  }

  // Submit the open reason box: decline -> { reason }, reject -> { reason, chips }.
  // Everything is optional; an empty reject sends {} (a plain «Отклонить»).
  function submitReason() {
    const reason = declineReason.trim();
    if (awaitingReason === "reject") {
      runAction("reject", { ...(reason && { reason }), chips });
    } else {
      runAction("decline", reason ? { reason } : null);
    }
  }

  if (itemId == null) return null;

  return (
    <aside className="detail-panel" ref={panelRef}>
      <div className="detail-head">
        <h2>Позиция #{itemId}</h2>
        <button type="button" className="btn" onClick={onClose}>
          Закрыть
        </button>
      </div>

      {loading && <div className="loading">Загрузка…</div>}
      {error && <div className="error">{error}</div>}

      {detail && (
        <div className="detail-body">
          <div className="detail-status">
            Статус: <strong>{detail.status}</strong>
            {detail.score != null && <span> · score {detail.score}</span>}
          </div>

          {/* Visible without opening the collapsed «Обоснование» */}
          {detail.verdict && (
            <div className="detail-field">
              <span className="detail-label">Откликаться</span>
              <span>
                <span className={`verdict verdict-${detail.verdict}`}>{VERDICT_LABELS[detail.verdict]}</span>
                {" "}{detail.verdict_reason}
              </span>
            </div>
          )}

          <DetailField label="Вакансия" value={detail.title} />
          <DetailField label="Компания" value={detail.company} />
          <DetailField
            label="Стек"
            value={detail.stack && detail.stack.join(", ")}
          />
          <DetailField label="Грейд" value={detail.seniority} />
          <DetailField label="Зарплата" value={salaryText(detail.salary)} />
          <FormatField detail={detail} />
          <DetailField label="Релокация" value={fmtBool(detail.relocation)} />
          <DetailField label="Локация" value={detail.location} />
          <DetailField
            label="Контакт"
            value={detail.contact}
          />
          {detail.source && detail.source.link && (
            <div className="detail-field">
              <span className="detail-label">Источник</span>
              <a href={detail.source.link} target="_blank" rel="noreferrer">
                {detail.source.channel || detail.source.link}
              </a>
            </div>
          )}

          {detail.geo_verdict && detail.geo_verdict !== "eligible" && (
            <div className="detail-field">
              <span className="detail-label">
                {detail.geo_verdict === "ineligible" ? "Отрезано по гео" : "гео?"}
              </span>
              <span>{detail.geo_reason}</span>
            </div>
          )}

          {/* Обоснование — перед текстом вакансии, свёрнуто */}
          <TextBlock label="Обоснование" value={detail.reasoning} collapsible />
          <CoveredRequirements pairs={detail.requirements_covered} />

          <VacancyText text={detail.raw_text} />

          <Actions
            status={detail.status}
            busy={busy}
            notice={notice}
            onAction={handleActionClick}
            awaitingReason={awaitingReason}
            reasonText={declineReason}
            onReasonTextChange={setDeclineReason}
            chips={chips}
            onToggleChip={toggleChip}
            onReasonSubmit={submitReason}
            onReasonCancel={cancelReason}
          />

          {/* Бенефиты — после действий, свёрнуто */}
          <ListBlock label="Бенефиты" items={detail.benefits} collapsible />

          {detail.draft_warning?.length > 0 && (
            <div className="detail-field">
              <span className="detail-label">Проверь черновик</span>
              <span>{detail.draft_warning.join("; ")}</span>
            </div>
          )}
          <TextBlock label="Отклик (draft)" value={detail.draft} copyable />

          <Research research={detail.research} />

          <History history={detail.history} />
        </div>
      )}
    </aside>
  );
}

export function FormatField({ detail }) {
  return <DetailField label="Формат" value={workFormatText(detail.work_format, detail.remote)} />;
}

function fmtBool(v) {
  if (v == null) return null;
  return v ? "да" : "нет";
}

function DetailField({ label, value }) {
  if (!value) return null;
  return (
    <div className="detail-field">
      <span className="detail-label">{label}</span>
      <span>{value}</span>
    </div>
  );
}

function Actions({
  status, busy, notice, onAction,
  awaitingReason, reasonText, onReasonTextChange, chips, onToggleChip, onReasonSubmit, onReasonCancel,
}) {
  const actions = actionsForStatus(status);
  return (
    <div className="actions">
      {actions.length === 0 && (
        <div className="muted">Нет доступных действий для статуса «{status}»</div>
      )}
      {!awaitingReason && actions.map((a) => (
        <button
          key={a.action}
          type="button"
          className="btn btn-action"
          data-action={a.action}
          disabled={busy}
          onClick={() => onAction(a.action, a.needsReason)}
        >
          {a.label}
        </button>
      ))}
      {awaitingReason && (
        <div className="decline-reason-box">
          {awaitingReason === "reject" && (
            <div className="reason-chips" role="group" aria-label="Причины отклонения">
              {REJECT_CHIPS.map((c) => (
                <button
                  key={c.code}
                  type="button"
                  className={"chip" + (chips.includes(c.code) ? " chip-on" : "")}
                  aria-pressed={chips.includes(c.code)}
                  data-chip={c.code}
                  disabled={busy}
                  onClick={() => onToggleChip(c.code)}
                >
                  {c.label}
                </button>
              ))}
            </div>
          )}
          <textarea
            className="decline-reason-input"
            placeholder="Причина отклонения (необязательно)"
            value={reasonText}
            onChange={(e) => onReasonTextChange(e.target.value)}
            rows={2}
            autoFocus
          />
          <div className="decline-reason-btns">
            <button type="button" className="btn btn-action" disabled={busy} onClick={onReasonSubmit}>
              {awaitingReason === "reject" ? "Отклонить" : "Подтвердить отклонение"}
            </button>
            <button type="button" className="btn" disabled={busy} onClick={onReasonCancel}>
              Отмена
            </button>
          </div>
        </div>
      )}
      {notice && <div className="notice">{notice}</div>}
    </div>
  );
}

function ListBlock({ label, items, collapsible = false }) {
  if (!items || items.length === 0) return null;
  const content = (
    <ul>
      {items.map((x, i) => (
        <li key={i}>{x}</li>
      ))}
    </ul>
  );
  if (collapsible) {
    return (
      <details className="vacancy">
        <summary className="vacancy-summary">{label}</summary>
        <div className="block" style={{ marginTop: 8 }}>{content}</div>
      </details>
    );
  }
  return (
    <div className="block">
      <h4>{label}</h4>
      {content}
    </div>
  );
}

function CopyButton({ text }) {
  const [copied, setCopied] = useState(false);
  function handleCopy() {
    navigator.clipboard.writeText(text).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    });
  }
  return (
    <button type="button" className="btn-copy" onClick={handleCopy}>
      {copied ? "Скопировано ✓" : "Скопировать"}
    </button>
  );
}

function TextBlock({ label, value, copyable = false, collapsible = false }) {
  if (!value) return null;
  if (collapsible) {
    return (
      <details className="vacancy">
        <summary className="vacancy-summary">{label}</summary>
        <pre className="text-block vacancy-text" style={{ marginTop: 0 }}>{value}</pre>
      </details>
    );
  }
  return (
    <div className="block">
      <h4 className="block-head">
        {label}
        {copyable && <CopyButton text={value} />}
      </h4>
      <pre className="text-block">{value}</pre>
    </div>
  );
}

// What backs «Указано в профиле: N из M»: each covered requirement with the profile line the model
// cited, folded, so a wrong pairing can be seen.
export function CoveredRequirements({ pairs }) {
  if (!pairs || pairs.length === 0) return null;
  return (
    <details className="vacancy">
      <summary className="vacancy-summary">
        Указано в профиле: что чем подтверждено ({pairs.length})
      </summary>
      <ul className="text-block vacancy-text" style={{ marginTop: 0 }}>
        {pairs.map((p, i) => (
          <li key={i}>
            «{p.quote}» → {p.profile_line}
          </li>
        ))}
      </ul>
    </details>
  );
}

// Full ingested posting text (work_items.raw_text, already returned by the
// detail API). Collapsible <details> so a long post never blows up the panel;
// open by default since reading the posting is the point. The <pre> reuses
// .text-block (theme + pre-wrap preserves the post's newlines) and caps its
// height with an internal scroll, which also behaves inside the mobile sheet.
function VacancyText({ text }) {
  if (!text) return null;
  return (
    <details className="vacancy" open>
      <summary className="vacancy-summary">Текст вакансии</summary>
      <pre className="text-block vacancy-text">{text}</pre>
    </details>
  );
}

// research may be a dict (with summary / sourced_facts) or a string or null.
function Research({ research }) {
  if (!research) return null;
  if (typeof research === "string") {
    return <TextBlock label="Research" value={research} />;
  }
  const summary = research.summary;
  const facts = research.sourced_facts || research.facts;
  return (
    <div className="block">
      <h4>Research</h4>
      {summary && <p>{summary}</p>}
      {Array.isArray(facts) && facts.length > 0 && (
        <ul>
          {facts.map((f, i) => (
            <li key={i}>{typeof f === "string" ? f : JSON.stringify(f)}</li>
          ))}
        </ul>
      )}
      {!summary && !facts && (
        <pre className="text-block">{JSON.stringify(research, null, 2)}</pre>
      )}
    </div>
  );
}

function History({ history }) {
  if (!history || history.length === 0) return null;
  return (
    <div className="block">
      <h4>История</h4>
      <ul className="history">
        {history.map((t, i) => (
          <li key={i}>
            <span className="hist-states">
              {t.from_state || "∅"} → {t.to_state || "∅"}
            </span>
            <span className="hist-meta">
              {t.kind} · {t.actor}
              {t.created_at ? ` · ${t.created_at}` : ""}
            </span>
            {t.reason && <span className="hist-reason"> — {t.reason}</span>}
          </li>
        ))}
      </ul>
    </div>
  );
}
