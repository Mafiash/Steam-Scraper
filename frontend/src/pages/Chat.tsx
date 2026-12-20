import { FormEvent, KeyboardEvent, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { ChatMessage, ChatStatus, ChatStep, getChatStatus, sendChat } from "../api/client";
import ChatMarkdown from "../components/ChatMarkdown";
import { downloadAsPng } from "../exportImage";

interface UiMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  steps?: ChatStep[];
  model?: string;
  error?: boolean;
}

const STORAGE_KEY = "steam-scraper:chat";
const PREVIEW_ROWS = 8;

const SUGGESTIONS: { title: string; prompt: string }[] = [
  { title: "Find me a game", prompt: "Recommend me a game - ask me what I like first." },
  { title: "Games like Hades", prompt: "I loved Hades and Dead Cells. What should I play next? Budget around $15." },
  { title: "Best free games", prompt: "What are the best rated free-to-play games?" },
  { title: "Linux RPGs under $10", prompt: "Show me great RPGs under $10 that run on Linux." },
  { title: "Best rated genres", prompt: "Which genres have the best reviews? Only count games with at least 100 reviews." },
  { title: "Prices over the years", prompt: "How has the average game price changed by release year?" },
  { title: "What's in the data?", prompt: "Give me an overview of what's in the database." },
  { title: "Custom SQL question", prompt: "Which 10 games have the most positive reviews but cost more than $30?" },
];

function newId(): string {
  return Math.random().toString(36).slice(2);
}

function loadConversation(): UiMessage[] {
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY);
    return raw ? (JSON.parse(raw) as UiMessage[]) : [];
  } catch {
    return [];
  }
}

/** handle() in the API client throws "429 Too Many Requests: {"detail": "..."}" -
 * pull out the human-readable detail. */
function errorMessage(err: unknown): string {
  const text = err instanceof Error ? err.message : String(err);
  const json = text.indexOf("{");
  if (json !== -1) {
    try {
      const detail = (JSON.parse(text.slice(json)) as { detail?: unknown }).detail;
      if (typeof detail === "string") return detail;
    } catch {
      /* not JSON - fall through */
    }
  }
  return text;
}

function formatCell(value: string | number | boolean | null): string {
  if (value === null) return "—";
  if (typeof value === "number") return Number.isInteger(value) ? value.toLocaleString() : String(value);
  return String(value);
}

function StepCard({ step }: { step: ChatStep }) {
  const [showAll, setShowAll] = useState(false);
  const rows = showAll ? step.rows : step.rows.slice(0, PREVIEW_ROWS);
  return (
    <div className={`chat-step${step.error ? " chat-step-error" : ""}`}>
      <div className="chat-step-header">
        <span className="chat-step-tool">{step.tool}</span>
        <span className="chat-step-label">{step.label}</span>
        <span className="chat-step-time">{Math.round(step.elapsed_ms)} ms</span>
      </div>
      {step.sql && <pre className="code-block chat-step-sql">{step.sql}</pre>}
      {step.error && <div className="chat-step-message">{step.error}</div>}
      {step.columns.length > 0 && step.rows.length > 0 && (
        <>
          <div className="table-wrap chat-step-table">
            <table className="data-table">
              <thead>
                <tr>
                  {step.columns.map((col) => (
                    <th key={col}>{col}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {rows.map((row, i) => (
                  <tr key={i}>
                    {row.map((cell, j) => (
                      <td key={j} className={typeof cell === "number" ? "numeric" : undefined}>
                        {formatCell(cell)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {step.rows.length > PREVIEW_ROWS && (
            <button className="chat-link-btn" data-export="skip" onClick={() => setShowAll((v) => !v)} type="button">
              {showAll ? "Show fewer rows" : `Show all ${step.rows.length} rows`}
            </button>
          )}
          {step.row_count > step.rows.length && (
            <span className="muted chat-step-note">
              {" "}
              (query returned {step.row_count.toLocaleString()} rows)
            </span>
          )}
        </>
      )}
    </div>
  );
}

function StepsPanel({ steps }: { steps: ChatStep[] }) {
  const failed = steps.filter((s) => s.error).length;
  return (
    <details className="chat-steps">
      <summary>
        {steps.length} action{steps.length === 1 ? "" : "s"} on the database
        {failed > 0 && <span className="chat-steps-failed"> · {failed} retried</span>}
      </summary>
      {steps.map((step, i) => (
        <StepCard key={i} step={step} />
      ))}
    </details>
  );
}

export default function Chat() {
  const [messages, setMessages] = useState<UiMessage[]>(loadConversation);
  const [input, setInput] = useState("");
  const [pending, setPending] = useState(false);
  const [status, setStatus] = useState<ChatStatus | null>(null);
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState<string | null>(null);
  const threadRef = useRef<HTMLDivElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    getChatStatus()
      .then(setStatus)
      .catch(() => setStatus(null));
  }, []);

  useEffect(() => {
    try {
      sessionStorage.setItem(STORAGE_KEY, JSON.stringify(messages));
    } catch {
      /* storage full/disabled - the conversation just won't survive a reload */
    }
    bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages, pending]);

  // Runs after the render that switched the thread to its export layout (title shown,
  // inner scroll areas expanded), so the image gets that layout.
  useEffect(() => {
    if (!exporting || !threadRef.current) return;
    const stamp = new Date().toLocaleString("sv-SE").slice(0, 16).replace(" ", "_").replace(":", "-");
    downloadAsPng(threadRef.current, `steam-assistant_${stamp}.png`)
      .catch((err) => setExportError(`Could not save the image: ${errorMessage(err)}`))
      .finally(() => setExporting(false));
  }, [exporting]);

  async function ask(history: UiMessage[]) {
    setPending(true);
    const payload: ChatMessage[] = history
      .filter((m) => !m.error)
      .map((m) => ({ role: m.role, content: m.content }));
    try {
      const res = await sendChat(payload);
      setMessages([...history, { id: newId(), role: "assistant", content: res.reply, steps: res.steps, model: res.model }]);
    } catch (err) {
      setMessages([...history, { id: newId(), role: "assistant", content: errorMessage(err), error: true }]);
    } finally {
      setPending(false);
      inputRef.current?.focus();
    }
  }

  function send(text: string) {
    const content = text.trim();
    if (!content || pending) return;
    setInput("");
    ask([...messages.filter((m) => !m.error), { id: newId(), role: "user", content }]);
  }

  function retry() {
    ask(messages.filter((m) => !m.error));
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    send(input);
  }

  function onKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send(input);
    }
  }

  const empty = messages.length === 0;
  const lastIsError = messages.length > 0 && messages[messages.length - 1].error;

  return (
    <div className="page chat-page">
      <div className="chat-header">
        <div>
          <h1>Steam Assistant</h1>
          <p className="muted" style={{ margin: 0 }}>
            Ask about the data or get game recommendations - it runs the queries for you.
          </p>
        </div>
        <div className="chat-header-actions">
          {status && (
            <span className={`badge ${status.ready ? "badge-neutral" : "badge-warning"}`} title={`Model: ${status.model}`}>
              {status.ready ? `${status.games.toLocaleString()} games · ${status.model}` : "No data loaded"}
            </span>
          )}
          {!empty && (
            <>
              <button
                className="btn btn-ghost"
                type="button"
                title="Saves the whole conversation. Actions you have opened are included."
                onClick={() => {
                  setExportError(null);
                  setExporting(true);
                }}
                disabled={pending || exporting}
              >
                {exporting ? "Saving..." : "Save as PNG"}
              </button>
              <button
                className="btn btn-ghost"
                type="button"
                onClick={() => setMessages([])}
                disabled={pending || exporting}
              >
                New chat
              </button>
            </>
          )}
        </div>
      </div>

      {status && !status.ready && (
        <div className="chat-banner">
          The warehouse is empty, so there's nothing to query yet. <Link to="/">Upload games.csv or games.json</Link>{" "}
          and run the ETL first.
        </div>
      )}

      {exportError && <div className="chat-banner">{exportError}</div>}

      <div className="card chat-window">
        <div className="chat-scroll">
          <div ref={threadRef} className={`chat-messages${exporting ? " chat-exporting" : ""}`}>
            {exporting && (
              <div className="chat-export-title">
                <strong>Steam Assistant</strong>
                <span className="muted">{new Date().toLocaleString()}</span>
              </div>
            )}
            {empty && (
              <div className="chat-welcome">
                <h2>What would you like to know?</h2>
                <p className="muted">
                  I can recommend games based on what you like, compare genres and prices, look up any game,
                  or answer custom questions with SQL - read-only, so the data is always safe.
                </p>
                <div className="chat-suggestions">
                  {SUGGESTIONS.map((s) => (
                    <button key={s.title} className="chat-suggestion" type="button" onClick={() => send(s.prompt)}>
                      <span className="chat-suggestion-title">{s.title}</span>
                      <span className="chat-suggestion-prompt">{s.prompt}</span>
                    </button>
                  ))}
                </div>
              </div>
            )}

            {messages.map((m) =>
              m.role === "user" ? (
                <div key={m.id} className="chat-row chat-row-user">
                  <div className="chat-bubble chat-bubble-user">{m.content}</div>
                </div>
              ) : (
                <div key={m.id} className="chat-row chat-row-assistant">
                  <div className="chat-assistant-body">
                    {m.steps && m.steps.length > 0 && <StepsPanel steps={m.steps} />}
                    {m.error ? (
                      <div className="error-box chat-error">
                        {m.content}
                        <div>
                          <button className="btn btn-ghost chat-retry" data-export="skip" type="button" onClick={retry} disabled={pending}>
                            Try again
                          </button>
                        </div>
                      </div>
                    ) : (
                      <div className="chat-bubble chat-bubble-assistant">
                        <ChatMarkdown text={m.content} />
                      </div>
                    )}
                  </div>
                </div>
              ),
            )}

            {pending && (
              <div className="chat-row chat-row-assistant">
                <div className="chat-bubble chat-bubble-assistant chat-typing">
                  <span className="chat-dot" />
                  <span className="chat-dot" />
                  <span className="chat-dot" />
                  <span className="muted">Thinking and querying the warehouse…</span>
                </div>
              </div>
            )}
            <div ref={bottomRef} />
          </div>
        </div>

        <form className="chat-composer" onSubmit={onSubmit}>
          <textarea
            ref={inputRef}
            className="chat-input"
            placeholder={lastIsError ? "Try again, or ask something else…" : "Ask about games, genres, prices… (Enter to send, Shift+Enter for a new line)"}
            value={input}
            rows={1}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={onKeyDown}
            disabled={pending}
            autoFocus
          />
          <button className="btn" type="submit" disabled={pending || !input.trim()}>
            Send
          </button>
        </form>
      </div>
    </div>
  );
}
