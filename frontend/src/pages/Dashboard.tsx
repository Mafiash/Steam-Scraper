import { useEffect, useMemo, useState } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import {
  clearWarehouse,
  DssCandidate,
  DssSignals,
  GameRow,
  getDssSignals,
  getGamePriceHistory,
  getPriceByYear,
  getSummaryStats,
  listGames,
  PriceHistoryPoint,
  SummaryStats,
  YearCohort,
} from "../api/client";

// A fixed-size slice rather than click-through pagination: simpler mental model for
// browsing, and search (server-side, not filtered from this slice) is the tool for
// finding something specific rather than paging deep into the whole warehouse.
const DISPLAY_LIMIT = 1000;
const SEARCH_DEBOUNCE_MS = 300;

const CHART_TOOLTIP_STYLE = {
  background: "var(--surface)",
  border: "1px solid var(--border)",
  borderRadius: 8,
  color: "var(--text)",
};

type SortKey = keyof GameRow;
type SortDir = "asc" | "desc";

const COLUMNS: { key: SortKey; label: string; numeric?: boolean }[] = [
  { key: "game_name", label: "Game" },
  { key: "genres", label: "Genres" },
  { key: "platform_combo", label: "Platform" },
  { key: "price_usd", label: "Price (USD)", numeric: true },
  { key: "discount_pct", label: "Discount %", numeric: true },
  { key: "peak_ccu", label: "Peak CCU", numeric: true },
  { key: "positive_reviews", label: "Positive", numeric: true },
  { key: "negative_reviews", label: "Negative", numeric: true },
  { key: "average_playtime_mins", label: "Avg playtime (min)", numeric: true },
  { key: "release_date", label: "Released" },
  { key: "snapshot_date", label: "Snapshot" },
];

const COLUMN_HELP: Record<SortKey, string> = {
  app_id: "Steam's numeric application ID for the game.",
  game_name: "The game's title as it appeared in the source file.",
  genres: "Genre tags assigned to the game, comma-separated.",
  platform_combo: "Which OS combination (Windows/Mac/Linux) this row's price applies to.",
  price_usd: "Listed price in USD at the time of this snapshot.",
  discount_pct: "Discount percentage active at the time of this snapshot.",
  peak_ccu: "Peak concurrent players recorded for the game.",
  positive_reviews: "Total count of positive user reviews.",
  negative_reviews: "Total count of negative user reviews.",
  average_playtime_mins: "Average playtime per player, in minutes.",
  release_date: "The game's original release date (an attribute of the game, not the snapshot).",
  snapshot_date: "The date this row's data was imported/observed - i.e. dim_date, not the release date.",
};

// Auto-compact for large headline numbers (dataviz stat-tile contract: 1,284 / 12.9K).
function formatCompact(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toLocaleString();
}

function formatCell(key: SortKey, value: GameRow[SortKey]): string {
  if (value === null || value === undefined || value === "") return "—";
  if (key === "price_usd") return `$${Number(value).toFixed(2)}`;
  if (key === "discount_pct") return `${value}%`;
  return String(value);
}

function DssList({
  title,
  blurb,
  candidates,
  onSelect,
}: {
  title: string;
  blurb: string;
  candidates: DssCandidate[];
  onSelect: (appId: string, name: string | null) => void;
}) {
  return (
    <div>
      <h3 style={{ margin: "0 0 4px", fontSize: "0.95rem" }}>{title}</h3>
      <p className="muted" style={{ marginTop: 0, marginBottom: 10 }}>
        {blurb}
      </p>
      {candidates.length === 0 ? (
        <p className="muted">No games currently match this rule.</p>
      ) : (
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>Game</th>
                <th>Price (USD)</th>
                <th>Review score</th>
                <th>Peak CCU</th>
              </tr>
            </thead>
            <tbody>
              {candidates.map((c) => (
                <tr key={c.app_id} onClick={() => onSelect(c.app_id, c.game_name)}>
                  <td>{c.game_name ?? c.app_id}</td>
                  <td className="numeric">${c.price_usd.toFixed(2)}</td>
                  <td className="numeric">
                    {c.review_score === null ? "—" : `${c.review_score.toFixed(0)}%`}
                  </td>
                  <td className="numeric">{c.peak_ccu?.toLocaleString() ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function HelpModal({ onClose }: { onClose: () => void }) {
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") onClose();
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h2>Column guide</h2>
          <button className="modal-close" onClick={onClose}>
            Close
          </button>
        </div>
        <dl className="help-list">
          {COLUMNS.map((col) => (
            <div key={col.key}>
              <dt>{col.label}</dt>
              <dd>{COLUMN_HELP[col.key]}</dd>
            </div>
          ))}
        </dl>
      </div>
    </div>
  );
}

function ConfirmClearModal({
  busy,
  error,
  onConfirm,
  onCancel,
}: {
  busy: boolean;
  error: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape" && !busy) onCancel();
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [busy, onCancel]);

  return (
    <div className="modal-backdrop" onClick={busy ? undefined : onCancel}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h2>Clear database?</h2>
          <button className="modal-close" onClick={onCancel} disabled={busy}>
            Close
          </button>
        </div>
        <p className="muted">
          This permanently deletes every game, genre, and price snapshot from the warehouse
          (dim_game, dim_genre, bridge_game_genre, fact_game). Uploaded source files and the
          generated ETL code archive in <code>generated_etl/</code> are not affected. This
          cannot be undone.
        </p>
        {error && <div className="error-box">{error}</div>}
        <div style={{ display: "flex", justifyContent: "flex-end", gap: 10, marginTop: 20 }}>
          <button className="btn btn-ghost" onClick={onCancel} disabled={busy}>
            Cancel
          </button>
          <button className="btn btn-danger" onClick={onConfirm} disabled={busy}>
            {busy ? "Clearing..." : "Clear database"}
          </button>
        </div>
      </div>
    </div>
  );
}

export default function Dashboard() {
  const [rows, setRows] = useState<GameRow[]>([]);
  const [total, setTotal] = useState(0);
  const [tableLoading, setTableLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);

  const [searchInput, setSearchInput] = useState("");
  const [search, setSearch] = useState("");

  // Newest-first by default rather than alphabetical, so whatever you just loaded
  // shows up first instead of buried under older rows.
  const [sortKey, setSortKey] = useState<SortKey>("snapshot_date");
  const [sortDir, setSortDir] = useState<SortDir>("desc");

  const [showHelp, setShowHelp] = useState(false);
  const [showConfirmClear, setShowConfirmClear] = useState(false);
  const [clearing, setClearing] = useState(false);
  const [clearError, setClearError] = useState<string | null>(null);

  const [selectedGame, setSelectedGame] = useState<{ appId: string; name: string | null } | null>(null);
  const [priceHistory, setPriceHistory] = useState<PriceHistoryPoint[]>([]);
  const [priceHistoryLoading, setPriceHistoryLoading] = useState(false);

  const [yearCohorts, setYearCohorts] = useState<YearCohort[]>([]);
  const [summary, setSummary] = useState<SummaryStats | null>(null);
  const [dss, setDss] = useState<DssSignals | null>(null);

  // Debounce the search box - it drives a server request, not a client-side filter,
  // so firing one per keystroke against a warehouse this size would be wasteful.
  useEffect(() => {
    const id = window.setTimeout(() => setSearch(searchInput.trim()), SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(id);
  }, [searchInput]);

  useEffect(() => {
    setTableLoading(true);
    listGames({ q: search || undefined, sort: sortKey, dir: sortDir, limit: DISPLAY_LIMIT, offset: 0 })
      .then((page) => {
        setRows(page.rows);
        setTotal(page.total);
      })
      .catch((err) => setError((err as Error).message))
      .finally(() => {
        setTableLoading(false);
        setLoaded(true);
      });
  }, [search, sortKey, sortDir]);

  useEffect(() => {
    getPriceByYear()
      .then(setYearCohorts)
      .catch(() => {
        /* the table above already surfaces load errors; this chart just stays empty */
      });
    getSummaryStats()
      .then(setSummary)
      .catch(() => {
        /* same - non-fatal, the tile row just stays empty */
      });
    getDssSignals()
      .then(setDss)
      .catch(() => {
        /* same - non-fatal, the decision-support card just stays empty */
      });
  }, []);

  async function handleClear() {
    setClearing(true);
    setClearError(null);
    try {
      await clearWarehouse();
      setRows([]);
      setTotal(0);
      setYearCohorts([]);
      setSummary(null);
      setDss(null);
      setSelectedGame(null);
      setPriceHistory([]);
      setShowConfirmClear(false);
    } catch (err) {
      setClearError((err as Error).message);
    } finally {
      setClearing(false);
    }
  }

  function toggleSort(key: SortKey) {
    if (key === sortKey) {
      setSortDir((dir) => (dir === "asc" ? "desc" : "asc"));
    } else {
      setSortKey(key);
      setSortDir("asc");
    }
  }

  function selectGame(appId: string, name: string | null) {
    setSelectedGame({ appId, name });
    setPriceHistoryLoading(true);
    getGamePriceHistory(appId)
      .then(setPriceHistory)
      .catch((err) => setError((err as Error).message))
      .finally(() => setPriceHistoryLoading(false));
  }

  const priceHistoryChartData = useMemo(
    () =>
      priceHistory
        .filter((p) => p.snapshot_date)
        .map((p) => ({ date: p.snapshot_date as string, price: p.price_usd }))
        .sort((a, b) => a.date.localeCompare(b.date)),
    [priceHistory]
  );

  const knowsAnyData = loaded && (rows.length > 0 || Boolean(search));

  return (
    <div className="page">
      <div className="page-header" style={{ display: "flex", justifyContent: "space-between", gap: 16 }}>
        <div>
          <h1>Warehouse contents</h1>
          <p>Every fact_game row currently in the SQLite warehouse, joined against its dimensions.</p>
        </div>
        <button
          className="btn btn-danger"
          onClick={() => setShowConfirmClear(true)}
          disabled={!knowsAnyData}
          style={{ height: "fit-content", whiteSpace: "nowrap" }}
        >
          Clear database
        </button>
      </div>

      {error && <div className="error-box">{error}</div>}

      {loaded && !error && rows.length === 0 && !search && (
        <div className="card">
          <p className="muted">No data yet — upload a file and run the ETL to populate the warehouse.</p>
        </div>
      )}

      {(rows.length > 0 || search || yearCohorts.length > 0) && (
        <>
          {summary && (
            <div className="card">
              <h2 style={{ marginTop: 0 }}>Warehouse at a glance</h2>
              <div className="result-grid">
                <div className="result-tile">
                  <div className="result-tile-value">{formatCompact(summary.total_games)}</div>
                  <div className="result-tile-label">Games in warehouse</div>
                </div>
                <div className="result-tile">
                  <div className="result-tile-value">
                    {summary.avg_price === null ? "—" : `$${summary.avg_price.toFixed(2)}`}
                  </div>
                  <div className="result-tile-label">Average price</div>
                </div>
                <div className="result-tile">
                  <div className="result-tile-value">
                    {summary.pct_free === null ? "—" : `${summary.pct_free.toFixed(0)}%`}
                  </div>
                  <div className="result-tile-label">Free to play</div>
                </div>
                <div className="result-tile">
                  <div className="result-tile-value">
                    {summary.positive_review_rate === null
                      ? "—"
                      : `${summary.positive_review_rate.toFixed(0)}%`}
                  </div>
                  <div className="result-tile-label">Positive review rate</div>
                </div>
                <div className="result-tile">
                  <div className="result-tile-value">
                    {summary.avg_playtime_mins === null
                      ? "—"
                      : `${(summary.avg_playtime_mins / 60).toFixed(1)} hrs`}
                  </div>
                  <div className="result-tile-label">Average playtime</div>
                </div>
                <div className="result-tile">
                  <div className="result-tile-value">{summary.top_genre ?? "—"}</div>
                  <div className="result-tile-label">Most common genre</div>
                </div>
              </div>
            </div>
          )}

          {dss && (dss.discount_candidates.length > 0 || dss.reprice_candidates.length > 0) && (
            <div className="card">
              <h2 style={{ marginTop: 0 }}>Decision support</h2>
              <p className="muted">
                Rule-based signals, not just descriptive stats: games priced above the
                warehouse average with no discount currently active, split by whether their
                review score suggests a discount would pay off or the price itself is the
                problem. Both need at least 50 reviews to qualify. Click a row for its price
                history.
              </p>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(320px, 1fr))", gap: 24 }}>
                <DssList
                  title="Discount candidates"
                  blurb="Well-reviewed (≥75% positive) and undiscounted — a discount here is likely to convert reception into sales. Ranked by peak concurrent players."
                  candidates={dss.discount_candidates}
                  onSelect={selectGame}
                />
                <DssList
                  title="Reprice candidates"
                  blurb="Poorly-reviewed (<50% positive), priced above average, and undiscounted — the price itself looks like the problem, not the lack of a sale. Ranked by review volume."
                  candidates={dss.reprice_candidates}
                  onSelect={selectGame}
                />
              </div>
            </div>
          )}

          <div className="card">
            <h2 style={{ marginTop: 0 }}>Price &amp; discount by release-year cohort</h2>
            <p className="muted">
              The dataset is a single snapshot, not a price history — this is the trend view
              that actually works on one-time-import data: games grouped by release year,
              averaged across the whole warehouse (computed server-side, not from the table
              below). Hover a bar for the exact averages and cohort size.
            </p>

            {yearCohorts.length === 0 && (
              <p className="muted">No games with both a price and a parseable release date yet.</p>
            )}
            {yearCohorts.length > 0 && (
              <ResponsiveContainer width="100%" height={320}>
                <BarChart data={yearCohorts}>
                  <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" />
                  <XAxis dataKey="year" stroke="var(--text-muted)" />
                  <YAxis stroke="var(--text-muted)" width={56} />
                  <Tooltip
                    contentStyle={CHART_TOOLTIP_STYLE}
                    formatter={(value: number, name: string) => {
                      if (name === "avg_price") return [`$${value.toFixed(2)}`, "Avg price"];
                      if (name === "avg_discount") return [`${value.toFixed(0)}%`, "Avg discount"];
                      return [value, name];
                    }}
                    labelFormatter={(year: number) => {
                      const bucket = yearCohorts.find((c) => c.year === year);
                      return `${year} (${bucket?.count ?? 0} game${bucket?.count === 1 ? "" : "s"})`;
                    }}
                  />
                  <Legend
                    formatter={(name: string) => (name === "avg_price" ? "Avg price (USD)" : "Avg discount %")}
                  />
                  <Bar dataKey="avg_price" fill="#4f46e5" radius={[4, 4, 0, 0]} />
                  <Bar dataKey="avg_discount" fill="#f97316" radius={[4, 4, 0, 0]} />
                </BarChart>
              </ResponsiveContainer>
            )}
          </div>

          <div className="card">
            <h2 style={{ marginTop: 0 }}>
              Price history{selectedGame?.name ? ` — ${selectedGame.name}` : ""}
            </h2>
            <p className="muted">
              Per-game trend across repeated ETL runs. With a one-off dataset import this will
              usually show a single point — it becomes useful once the warehouse holds more
              than one snapshot for the same game (see the "otwarte pytania" section of the
              brief on adding periodic Steam API snapshots).
            </p>

            {!selectedGame && (
              <p className="muted">Click a row in the table below to see that game's price over time.</p>
            )}
            {selectedGame && priceHistoryLoading && <p className="muted">Loading...</p>}
            {selectedGame && !priceHistoryLoading && priceHistoryChartData.length === 0 && (
              <p className="muted">No priced snapshots recorded for this game yet.</p>
            )}
            {selectedGame && !priceHistoryLoading && priceHistoryChartData.length === 1 && (
              <p className="muted">
                Only one snapshot recorded so far ({priceHistoryChartData[0].date}, $
                {priceHistoryChartData[0].price.toFixed(2)}). Run the ETL again on a later date to
                build a trend.
              </p>
            )}
            {priceHistoryChartData.length > 0 && (
              <ResponsiveContainer width="100%" height={280}>
                <LineChart data={priceHistoryChartData}>
                  <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" />
                  <XAxis dataKey="date" stroke="var(--text-muted)" />
                  <YAxis stroke="var(--text-muted)" width={56} />
                  <Tooltip
                    contentStyle={CHART_TOOLTIP_STYLE}
                    formatter={(value: number, name: string) =>
                      name === "price" ? [`$${value.toFixed(2)}`, "Price"] : [value, name]
                    }
                  />
                  <Line
                    type="monotone"
                    dataKey="price"
                    stroke="#4f46e5"
                    strokeWidth={2}
                    dot={{ r: 4 }}
                    activeDot={{ r: 6 }}
                    name="price"
                  />
                </LineChart>
              </ResponsiveContainer>
            )}
          </div>

          <div className="card">
            <div className="toolbar">
              <input
                className="search-input"
                type="text"
                placeholder="Filter by game name (starts with)..."
                value={searchInput}
                onChange={(e) => setSearchInput(e.target.value)}
              />
              <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
                <span className="row-count">
                  {tableLoading ? "Loading..." : `Showing ${rows.length} of ${total} row${total === 1 ? "" : "s"}`}
                </span>
                <button className="help-btn" onClick={() => setShowHelp(true)}>
                  What do these columns mean?
                </button>
              </div>
            </div>

            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    {COLUMNS.map((col) => (
                      <th
                        key={col.key}
                        className={sortKey === col.key ? "sorted" : ""}
                        onClick={() => toggleSort(col.key)}
                      >
                        {col.label}
                        {sortKey === col.key && (
                          <span className="sort-arrow">{sortDir === "asc" ? "↑" : "↓"}</span>
                        )}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {rows.map((row, i) => (
                    <tr
                      key={`${row.app_id}-${row.platform_combo}-${row.snapshot_date}-${i}`}
                      className={row.app_id === selectedGame?.appId ? "selected" : ""}
                      onClick={() => selectGame(row.app_id, row.game_name)}
                    >
                      {COLUMNS.map((col) => (
                        <td key={col.key} className={col.numeric ? "numeric" : ""}>
                          {formatCell(col.key, row[col.key])}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </>
      )}

      {showHelp && <HelpModal onClose={() => setShowHelp(false)} />}
      {showConfirmClear && (
        <ConfirmClearModal
          busy={clearing}
          error={clearError}
          onConfirm={handleClear}
          onCancel={() => setShowConfirmClear(false)}
        />
      )}
    </div>
  );
}
