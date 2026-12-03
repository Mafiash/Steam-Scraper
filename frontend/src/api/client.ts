// Relative by default: same-origin in production (FastAPI serves the built frontend and
// /api together) and proxied to the backend by the Vite dev server (see vite.config.ts).
const API_BASE = import.meta.env.VITE_API_BASE ?? "/api";

export interface UploadResponse {
  file_id: string;
  filename: string;
  detected_format: string;
}

export interface ETLAttemptLog {
  attempt: number;
  status?: string;
  error?: string;
  code?: string;
}

export interface FieldMapping {
  source: string;
  target: string;
  note: string;
}

export interface ETLJobStatus {
  job_id: string;
  file_id: string;
  status: string;
  generated_code?: string;
  logs: ETLAttemptLog[];
  result?: Record<string, unknown>;
  error?: string;
  current_step?: string;
  mapping?: FieldMapping[];
}

export interface GameRow {
  app_id: string;
  game_name: string | null;
  release_date: string | null;
  platform_combo: string | null;
  price_usd: number | null;
  discount_pct: number | null;
  peak_ccu: number | null;
  positive_reviews: number | null;
  negative_reviews: number | null;
  average_playtime_mins: number | null;
  snapshot_date: string | null;
  genres: string | null;
}

async function handle<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`${res.status} ${res.statusText}: ${text}`);
  }
  return res.json() as Promise<T>;
}

export function uploadFile(file: File): Promise<UploadResponse> {
  const form = new FormData();
  form.append("file", file);
  return fetch(`${API_BASE}/upload`, { method: "POST", body: form }).then(handle<UploadResponse>);
}

export function runEtl(fileId: string): Promise<ETLJobStatus> {
  return fetch(`${API_BASE}/etl/run/${fileId}`, { method: "POST" }).then(handle<ETLJobStatus>);
}

export function getEtlStatus(jobId: string): Promise<ETLJobStatus> {
  return fetch(`${API_BASE}/etl/status/${jobId}`).then(handle<ETLJobStatus>);
}

export interface GamesPage {
  rows: GameRow[];
  total: number;
}

export function listGames(params: {
  q?: string;
  sort?: string;
  dir?: "asc" | "desc";
  limit?: number;
  offset?: number;
}): Promise<GamesPage> {
  const usp = new URLSearchParams();
  if (params.q) usp.set("q", params.q);
  if (params.sort) usp.set("sort", params.sort);
  if (params.dir) usp.set("dir", params.dir);
  if (params.limit !== undefined) usp.set("limit", String(params.limit));
  if (params.offset !== undefined) usp.set("offset", String(params.offset));
  return fetch(`${API_BASE}/games?${usp.toString()}`).then(handle<GamesPage>);
}

export interface YearCohort {
  year: number;
  avg_price: number;
  avg_discount: number;
  count: number;
}

export function getPriceByYear(): Promise<YearCohort[]> {
  return fetch(`${API_BASE}/analytics/price-by-year`).then(handle<YearCohort[]>);
}

export interface SummaryStats {
  total_games: number;
  avg_price: number | null;
  pct_free: number | null;
  positive_review_rate: number | null;
  avg_playtime_mins: number | null;
  top_genre: string | null;
}

export function getSummaryStats(): Promise<SummaryStats> {
  return fetch(`${API_BASE}/analytics/summary`).then(handle<SummaryStats>);
}

export interface DssCandidate {
  app_id: string;
  game_name: string | null;
  price_usd: number;
  discount_pct: number | null;
  peak_ccu: number | null;
  positive_reviews: number | null;
  negative_reviews: number | null;
  review_score: number | null;
}

export interface DssSignals {
  discount_candidates: DssCandidate[];
  reprice_candidates: DssCandidate[];
}

export function getDssSignals(): Promise<DssSignals> {
  return fetch(`${API_BASE}/analytics/dss`).then(handle<DssSignals>);
}

export interface SchemaColumn {
  name: string;
  type: string;
  key: string;
}

export interface SchemaTable {
  name: string;
  kind: "dimension" | "fact" | "bridge";
  columns: SchemaColumn[];
  row_count: number;
}

export function getSchema(): Promise<SchemaTable[]> {
  return fetch(`${API_BASE}/schema`).then(handle<SchemaTable[]>);
}

export interface SqlQueryResult {
  columns: string[];
  rows: (string | number | null)[][];
  row_count: number;
  truncated: boolean;
  elapsed_ms: number;
}

export function runSqlQuery(sql: string): Promise<SqlQueryResult> {
  return fetch(`${API_BASE}/sql/query`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sql }),
  }).then(handle<SqlQueryResult>);
}

export interface PriceHistoryPoint {
  price_usd: number;
  discount_pct: number | null;
  platform_combo: string | null;
  snapshot_date: string | null;
}

export function getGamePriceHistory(appId: string): Promise<PriceHistoryPoint[]> {
  return fetch(`${API_BASE}/games/${encodeURIComponent(appId)}/history`).then(
    handle<PriceHistoryPoint[]>
  );
}

export function clearWarehouse(): Promise<{ status: string }> {
  return fetch(`${API_BASE}/warehouse`, { method: "DELETE" }).then(handle<{ status: string }>);
}

export interface GeminiUsage {
  date: string;
  count: number;
  budget: number;
  remaining: number;
  chat_count?: number;
  chat_budget?: number;
  chat_remaining?: number;
}

export function getGeminiUsage(): Promise<GeminiUsage> {
  return fetch(`${API_BASE}/gemini-usage`).then(handle<GeminiUsage>);
}

export interface FormatError {
  type: string;
  count: number;
}

export interface FormatStats {
  runs: number;
  successes: number;
  success_rate: number | null;
  avg_attempts: number | null;
  top_errors: FormatError[];
}

export type FormatComparison = Record<string, FormatStats>;

export function getFormatComparison(): Promise<FormatComparison> {
  return fetch(`${API_BASE}/etl/format-comparison`).then(handle<FormatComparison>);
}

export interface ApiKeyStatus {
  source: "override" | "env" | "none";
  masked: string | null;
}

export function getApiKeyStatus(): Promise<ApiKeyStatus> {
  return fetch(`${API_BASE}/settings/api-key`).then(handle<ApiKeyStatus>);
}

export function setApiKey(apiKey: string): Promise<ApiKeyStatus> {
  return fetch(`${API_BASE}/settings/api-key`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ api_key: apiKey }),
  }).then(handle<ApiKeyStatus>);
}

export function clearApiKey(): Promise<ApiKeyStatus> {
  return fetch(`${API_BASE}/settings/api-key`, { method: "DELETE" }).then(handle<ApiKeyStatus>);
}

export type ChatRole = "user" | "assistant";

export interface ChatMessage {
  role: ChatRole;
  content: string;
}

/** One tool the assistant ran while answering - shown under its reply. */
export interface ChatStep {
  tool: string;
  label: string;
  args: Record<string, unknown>;
  sql: string | null;
  columns: string[];
  rows: (string | number | boolean | null)[][];
  row_count: number;
  error: string | null;
  elapsed_ms: number;
}

export interface ChatResponse {
  reply: string;
  steps: ChatStep[];
  model: string;
}

export interface ChatStatus {
  ready: boolean;
  games: number;
  model: string;
}

export function sendChat(messages: ChatMessage[]): Promise<ChatResponse> {
  return fetch(`${API_BASE}/chat`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ messages }),
  }).then(handle<ChatResponse>);
}

export function getChatStatus(): Promise<ChatStatus> {
  return fetch(`${API_BASE}/chat/status`).then(handle<ChatStatus>);
}
