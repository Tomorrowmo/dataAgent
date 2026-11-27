// Tiny typed fetch wrapper. All requests go through Next.js' /api rewrite
// to the FastAPI backend; in production both run under the same origin.

type Json = Record<string, unknown> | unknown[] | string | number | boolean | null;

const TOKEN_KEY = 'numetrix.token';
// In-memory fallback when localStorage is unavailable / throws (e.g. Safari
// private mode, or storage blocked) — keeps auth working without crashing.
let memToken: string | null = null;

export function setToken(token: string | null) {
  memToken = token;
  if (typeof window === 'undefined') return;
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch { /* localStorage unavailable — memToken covers this session */ }
}

export function getToken(): string | null {
  if (memToken) return memToken;
  if (typeof window === 'undefined') return null;
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

// OIDC login/logout are browser redirects (not fetch) — full-page navigate to
// these. They go through the same /api rewrite to the FastAPI backend.
export const OIDC_LOGIN_URL = '/api/auth/oidc/login';
export const OIDC_LOGOUT_URL = '/api/auth/oidc/logout';

class ApiError extends Error {
  status: number;
  body: unknown;
  constructor(message: string, status: number, body: unknown) {
    super(message);
    this.status = status;
    this.body = body;
  }
}

async function request<T>(method: string, path: string, body?: Json | FormData): Promise<T> {
  const headers: Record<string, string> = {};
  const token = getToken();
  if (token) headers['Authorization'] = `Bearer ${token}`;
  let payload: BodyInit | undefined;
  if (body instanceof FormData) {
    payload = body;
  } else if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    payload = JSON.stringify(body);
  }
  const r = await fetch(`/api${path}`, { method, headers, body: payload });
  const text = await r.text();
  const parsed = text ? safeJSON(text) : null;
  if (!r.ok) {
    const detail = (parsed && typeof parsed === 'object' && 'detail' in (parsed as object))
      ? (parsed as { detail: unknown }).detail
      : text;
    throw new ApiError(typeof detail === 'string' ? detail : `HTTP ${r.status}`, r.status, parsed);
  }
  return parsed as T;
}

function safeJSON(s: string): unknown {
  try { return JSON.parse(s); } catch { return s; }
}

/** Download a file from an authenticated endpoint. A plain <a href> can't send
 *  the Bearer token, so fetch it with the token and save the Blob — every
 *  download is checked against the CURRENT logged-in owner (no bearer links). */
export async function downloadFile(path: string, fallbackName = 'download'): Promise<void> {
  const headers: Record<string, string> = {};
  const token = getToken();
  if (token) headers['Authorization'] = `Bearer ${token}`;
  const r = await fetch(`/api${path}`, { headers });
  if (!r.ok) {
    const text = await r.text();
    const parsed = text ? safeJSON(text) : null;
    const detail = parsed && typeof parsed === 'object' && 'detail' in (parsed as object) ? (parsed as { detail: unknown }).detail : text;
    throw new ApiError(typeof detail === 'string' ? detail : `HTTP ${r.status}`, r.status, parsed);
  }
  const cd = r.headers.get('content-disposition') || '';
  const star = /filename\*=UTF-8''([^;]+)/i.exec(cd);
  const plain = /filename="([^"]+)"/i.exec(cd);
  const name = star ? decodeURIComponent(star[1]) : plain ? plain[1] : fallbackName;
  const url = URL.createObjectURL(await r.blob());
  const a = document.createElement('a');
  a.href = url; a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export const api = {
  signup: (email: string, password: string, name: string) =>
    request<{ access_token: string; user_id: number; email: string; name: string }>(
      'POST', '/auth/signup', { email, password, name }),
  login: (email: string, password: string) =>
    request<{ access_token: string; user_id: number; email: string; name: string }>(
      'POST', '/auth/login', { email, password }),
  me: () => request<{
    id: number; email: string; name: string; is_admin: boolean;
    has_llm_key: boolean; llm_available: boolean; llm_base_url: string; llm_model: string;
  }>('GET', '/auth/me'),
  saveLLMConfig: (api_key: string, base_url: string, model: string) =>
    request<{ ok: boolean; has_llm_key: boolean; llm_base_url: string; llm_model: string }>(
      'PUT', '/auth/llm-key', { api_key, base_url, model }),
  /** Version, changelog and linked documents for the「关于」panel. Public + warmup-open. */
  about: () => request<AboutInfo>('GET', '/about'),
  /** Whether login is delegated to the 统一认证中心 (OIDC). Drives the SSO button. */
  oidcConfig: () => request<{ enabled: boolean }>('GET', '/auth/oidc/config'),

  listDatasets: () => request<Dataset[]>('GET', '/datasets'),
  /** Home-page example questions (admin-maintained; `tabs: null` = built-in defaults). */
  getHomeExamples: () => request<{ tabs: import('./homeExamples').ExampleTab[] | null }>('GET', '/home/examples'),
  putHomeExamples: (tabs: import('./homeExamples').ExampleTab[] | null) =>
    request<{ tabs: import('./homeExamples').ExampleTab[] | null }>('PUT', '/home/examples', { tabs }),
  homeExampleRuns: () => request<{ id: number; code: string; slug: string; label: string; created_at: string | null; rows: number; columns: string[] }[]>('GET', '/home/examples/runs'),
  homeExampleSnapshot: (run_id: number, x: string, ys: string[], title?: string) =>
    request<import('./homeExamples').ExampleSnapshot>('POST', '/home/examples/snapshot', { run_id, x, ys, title }),
  getDataset: (id: number) => request<Dataset>('GET', `/datasets/${id}`),
  uploadDataset: (file: File, name?: string, description?: string) => {
    const fd = new FormData();
    fd.append('file', file);
    if (name) fd.append('name', name);
    if (description) fd.append('description', description);
    return request<UploadResp>('POST', '/datasets', fd);
  },
  // Attach an image to the NEXT chat message (a chart/plot/diagram to analyze).
  // Returns a ref passed back to streamChat as image_ref.
  uploadChatImage: (file: File) => {
    const fd = new FormData();
    fd.append('file', file);
    return request<{ ref: string; name: string; ext: string }>('POST', '/chat/upload-image', fd);
  },
  // Deleting a dataset takes its whole derived subtree with it; pass dryRun to
  // find out how much that is before actually destroying anything.
  deleteDataset: (id: number, dryRun = false) =>
    request<{
      ok: boolean; count: number; descendants: number; kept_hit: number;
      freed_bytes: number; deleted: { id: number; name: string; kind: string; kept: boolean }[];
    }>('DELETE', `/datasets/${id}${dryRun ? '?dry_run=true' : ''}`),
  /** Keep a derived/intermediate dataset — promote it to a first-class source dataset. */
  promoteDataset: (id: number) => request<Dataset>('POST', `/datasets/${id}/promote`),
  /** Pin/unpin a derived dataset in place so auto-GC won't reclaim it. */
  keepDataset: (id: number, kept = true) => request<Dataset>('POST', `/datasets/${id}/keep`, { kept }),
  /** Instant, FREE deterministic first-read of a dataset (no LLM): what it is,
   *  grounded facts, and suggested next actions. Shown right after import. */
  profileDataset: (id: number) => request<DatasetProfile>('GET', `/datasets/${id}/profile`),
  /** Plain-language AI explanation of a dataset / analysis result. */
  explainDataset: (id: number) => request<{ explanation: string }>('POST', `/datasets/${id}/explain`),
  /** Reclaim un-kept intermediate datasets. dry_run previews the count. */
  /** 「清理中间结果」: dry_run counts; otherwise cleans every un-kept, unprotected intermediate now. */
  gcDatasets: (dry_run = false) =>
    request<{ count: number; cleaned?: { id: number; name: string }[]; freed_bytes?: number; failed?: number; dry_run?: boolean }>(
      'POST', `/datasets/gc?dry_run=${dry_run ? 'true' : 'false'}`),
  /** 「即将清理」 reminder list + the retention policy in force. */
  retentionList: () => request<{ items: RetentionItem[]; policy: RetentionPolicy }>('GET', '/datasets/retention'),
  retentionAct: (ids: number[], action: 'keep' | 'extend' | 'clean' | 'ack') =>
    request<{ ok: boolean; count: number }>('POST', '/datasets/retention', { ids, action }),
  retentionPolicy: () => request<RetentionPolicy>('GET', '/datasets/retention/policy'),
  setRetentionPolicy: (p: Partial<RetentionPolicy>) => request<RetentionPolicy>('PUT', '/datasets/retention/policy', p),

  // A2A (Agent2Agent) external access — admins only.
  a2aSettings: () => request<A2ASettings>('GET', '/a2a/settings'),
  setA2ASettings: (p: Partial<Omit<A2ASettings, 'detected_url'>>) => request<A2ASettings & { canceled_queued: number }>('PUT', '/a2a/settings', p),
  a2aKeys: () => request<A2AKey[]>('GET', '/a2a/keys'),
  createA2AKey: (name: string, user_id: number) => request<A2AKey & { key: string }>('POST', '/a2a/keys', { name, user_id }),
  revokeA2AKey: (id: number) => request<{ ok: boolean }>('DELETE', `/a2a/keys/${id}`),
  a2aTasks: (limit = 20) => request<A2ATaskRow[]>('GET', `/a2a/tasks?limit=${limit}`),
  a2aUsers: () => request<A2AUser[]>('GET', '/a2a/users'),
  /** 「产生于」: the run behind a dataset and whether it can be re-run / reproduced. */
  datasetProvenance: (id: number) => request<DatasetProvenance>('GET', `/datasets/${id}/provenance`),
  datasetRerun: (id: number) => request<RunAgain>('POST', `/datasets/${id}/rerun`),
  datasetReproduce: (id: number) => request<RunAgain>('POST', `/datasets/${id}/reproduce`),
  /** Run an algorithm and save its table output as a derived dataset (with lineage). */
  runToDataset: (slug: string, params: Record<string, unknown>, dataset_id: number) =>
    request<{ id: number; name: string; rows: number; columns: number }>(
      'POST', '/algorithms/run-to-dataset', { slug, params, dataset_id }),

  /** @deprecated — replaced by streamParserGenerate. */
  generateParser: (staging_path: string, extension: string) =>
    request<ParserProposal>('POST', '/datasets/generate-parser', { staging_path, extension }),
  approveParser: (body: {
    staging_path: string;
    extension: string;
    code: string;
    meta?: Record<string, unknown>;
    name?: string;
    description?: string;
  }) => request<Dataset>('POST', '/datasets/approve-parser', body),
  listAdapters: () => request<FormatAdapter[]>('GET', '/datasets/adapters'),
  deleteAdapter: (id: number) => request<{ ok: boolean }>('DELETE', `/datasets/adapters/${id}`),

  listAlgorithms: (opts?: { category?: string; source?: string }) => {
    const qs = new URLSearchParams();
    if (opts?.category) qs.set('category', opts.category);
    if (opts?.source) qs.set('source', opts.source);
    const q = qs.toString();
    return request<Algorithm[]>('GET', `/algorithms${q ? `?${q}` : ''}`);
  },
  testAlgorithm: (code: string, params: Record<string, unknown>, dataset_id?: number) =>
    request<TestResult>('POST', '/algorithms/test', { code, params, dataset_id }),
  saveAlgorithm: (body: {
    code: string;
    name?: string;
    slug?: string;
    category?: string;
    description?: string;
    source?: 'user' | 'ai';
    params_schema?: Record<string, unknown>;
    test_report?: Record<string, unknown>;
    is_public?: boolean;
    /** Re-run in the sandbox on the server (with dataset_id / params) and refuse to save unless it passes. */
    verify?: boolean;
    dataset_id?: number;
    params?: Record<string, unknown>;
    note?: string;
  }) => request<Algorithm>('POST', '/algorithms/save', body),
  generateAlgorithm: (description: string, dataset_id?: number) =>
    request<GenerationResult>('POST', '/algorithms/generate', { description, dataset_id }),
  /** Auto-correct a pasted snippet / uploaded .py into a conformant tool
   *  (top-level META + run(df, **params), sandbox-safe imports), then sandbox-test it. */
  autofixAlgorithm: (code: string, dataset_id?: number, instruction?: string, error?: string) =>
    request<GenerationResult>('POST', '/algorithms/autofix', { code, dataset_id, instruction: instruction ?? '', error: error ?? '' }),
  /** 代码编辑器: source of a custom algorithm (editable when it's yours). */
  algorithmSource: (id: number) => request<AlgoSource>('GET', `/algorithms/${id}/source`),
  /** META of a code draft, read statically on the server (never executed). */
  /** Can this code join the platform? Static checklist, nothing is executed. */
  checkAlgorithm: (code: string) => request<{ ok: boolean; items: AdmissionItem[] }>('POST', '/algorithms/check', { code }),
  algorithmMeta: (code: string) =>
    request<{ ok: boolean; meta: Record<string, unknown>; error?: string }>('POST', '/algorithms/meta', { code }),
  algorithmVersions: (id: number) => request<AlgoVersion[]>('GET', `/algorithms/${id}/versions`),
  /** Save edited code as a new version. The server re-runs it in the sandbox;
   *  ok=false (nothing saved) carries the validation / execution details. */
  updateAlgorithm: (id: number, body: { code: string; note?: string; dataset_id?: number; params?: Record<string, unknown> }) =>
    request<UpdateAlgoResult>('PUT', `/algorithms/${id}`, body),
  deleteAlgorithm: (id: number) => request<{ ok: boolean }>('DELETE', `/algorithms/${id}`),
  /** Read-only source of a built-in algorithm. */
  builtinSource: (slug: string) =>
    request<{ slug: string; name: string; code: string; file: string; line: number; entry: string }>(
      'GET', `/algorithms/builtin-source/${encodeURIComponent(slug)}`),
  /** Code for a new custom algorithm copied from a built-in (not saved yet). */
  forkBuiltin: (slug: string) => request<{ code: string }>('POST', '/algorithms/fork-builtin', { slug }),

  /** Skills: the user's skill packages (SKILL.md + scripts + references). */
  listSkills: () => request<Skill[]>('GET', '/skills'),
  /** Upload a .zip of a skill folder (or a SKILL.md) → a DRAFT with an AI-drafted card. */
  importSkill: (file: File) => {
    const fd = new FormData();
    fd.append('file', file);
    return request<Skill & { card_source?: 'ai' | 'fallback' }>('POST', '/skills/import', fd);
  },
  /** Save edits to the card and/or confirm (status "active") / disable a skill. */
  updateSkill: (id: number, body: { config?: SkillCard; status?: 'active' | 'disabled' }) =>
    request<Skill>('PUT', `/skills/${id}`, body),
  /** Plain-language edit of the card, applied by AI and saved immediately. */
  adjustSkill: (id: number, instruction: string) =>
    request<{ reply: string; skill: Skill }>('POST', `/skills/${id}/adjust`, { instruction }),
  regenerateSkillCard: (id: number) => request<Skill & { card_source?: 'ai' | 'fallback' }>('POST', `/skills/${id}/regenerate`),
  deleteSkill: (id: number) => request<{ ok: boolean }>('DELETE', `/skills/${id}`),
  runAlgorithm: (slug: string, params: Record<string, unknown>, dataset_id?: number) =>
    request<RunResult>('POST', '/algorithms/run', { slug, params, dataset_id }),
  /** Let AI rewrite an existing tool from a plain-language instruction (add/adjust
   *  a parameter or capability). Returns a fresh generation bundle; the draft's
   *  code + params are updated server-side when the rewrite passes its tests. */
  refineTool: (slug: string, instruction: string, dataset_id?: number) =>
    request<GenerationResult>('POST', '/algorithms/refine', { slug, instruction, dataset_id }),
  /** Keep (verify) or discard (delete) an AI-generated tool the agent auto-registered.
   *  On keep, optional edits make it a general/reusable tool (name, description,
   *  curated params schema). */
  confirmGeneratedTool: (slug: string, keep: boolean, edits?: { name?: string; description?: string; category?: string; params_schema?: Record<string, ParamSpec> }) =>
    request<{ ok: boolean; kept: boolean; slug: string; name?: string }>(
      'POST', '/algorithms/confirm-generated', { slug, keep, ...(edits || {}) }),

  cleanApprove: (dataset_id: number, code: string, name?: string) =>
    request<Dataset>('POST', '/datasets/clean-approve', { dataset_id, code, name }),
  /** Ask the LLM to suggest sensible params for an algorithm + dataset (+ optional NL intent). Fills the form; user still runs. */
  suggestParams: (slug: string, dataset_id?: number, intent?: string) =>
    request<{ params: Record<string, unknown>; explanations: Record<string, string>; note: string }>(
      'POST', '/algorithms/suggest-params', { slug, dataset_id, intent }),
  /** Explain a tool-execution error in plain Chinese (why + how to fix). */
  explainError: (slug: string, error: string, params: Record<string, unknown>, dataset_id?: number) =>
    request<{ explanation: string }>('POST', '/algorithms/explain-error', { slug, error, params, dataset_id }),
  /** Explain why an uploaded-but-unsaved algorithm failed its test (code + error,
   *  no slug needed — used by the upload view's "用人话解释" button). */
  explainTestError: (code: string, error: string, dataset_id?: number) =>
    request<{ explanation: string; hints?: { cause: string; fatal: boolean }[] }>(
      'POST', '/algorithms/explain-test-error', { code, error, dataset_id }),
  /** Interpret an algorithm result in plain Chinese. */
  explainResult: (slug: string, params: Record<string, unknown>, summary: Record<string, unknown>, dataset_id?: number) =>
    request<{ explanation: string }>('POST', '/algorithms/explain-result', { slug, params, summary, dataset_id }),
  /** Save a subset of a dataset as a new derived dataset: either explicit
   *  selected row indices, or server-side filters + sort + limit applied to the
   *  FULL dataset. */
  saveSubset: (id: number, body: {
    name?: string;
    row_indices?: number[];
    filters?: { column: string; op: string; value: unknown }[];
    sort?: { column: string; desc: boolean };
    limit?: number;
  }) => request<Dataset>('POST', `/datasets/${id}/subset`, body),
  /** Fetch the first N rows of a dataset on demand (more than the stored 10-row head). */
  datasetPreview: (id: number, limit = 50) =>
    request<{ columns: string[]; rows: Record<string, unknown>[]; total: number; shown: number }>(
      'GET', `/datasets/${id}/preview?limit=${limit}`),
  /** Preview a single-run result file by its id (owner-checked on the server). */
  previewArtifact: (id: number, limit = 500) =>
    request<{ columns: string[]; rows: Record<string, unknown>[]; total: number; shown: number }>(
      'GET', `/artifacts/${id}/preview?limit=${limit}`),
  /** Can a past chat turn's algorithm steps be re-run on the original data? */
  chatRerunCheck: (convId: number, msgId: number) =>
    request<{ ok: boolean; reason: string | null; steps: number }>('GET', `/chat/conversations/${convId}/messages/${msgId}/rerun`),
  /** Re-run them; returns the new assistant message appended to the conversation. */
  chatRerun: (convId: number, msgId: number) =>
    request<ChatMessage>('POST', `/chat/conversations/${convId}/messages/${msgId}/rerun`),
  /** 3D point-cloud geometry (X/Y/Z + a field's values) for mesh/CGNS datasets. */
  datasetPoints3d: (id: number, color?: string, maxPoints = 80000) =>
    request<Points3D>('GET', `/datasets/${id}/points3d?max_points=${maxPoints}${color ? `&color=${encodeURIComponent(color)}` : ''}`),
  /** One field's values (same downsample) for re-coloring the 3D view. */
  datasetColumn: (id: number, name: string, maxPoints = 80000) =>
    request<{ name: string; values: (number | null)[]; cmin: number; cmax: number }>(
      'GET', `/datasets/${id}/column?name=${encodeURIComponent(name)}&max_points=${maxPoints}`),

  createTemplate: (name: string, steps: TemplateStep[], description = '', graph?: FlowGraph) =>
    request<FlowTemplate>('POST', '/templates', { name, steps, description, graph: graph ?? {} }),
  listTemplates: () => request<FlowTemplate[]>('GET', '/templates'),
  deleteTemplate: (id: number) => request<{ ok: boolean }>('DELETE', `/templates/${id}`),
  updateTemplate: (id: number, body: { name?: string; description?: string; steps?: TemplateStep[]; graph?: FlowGraph; upgrade_versions?: boolean }) =>
    request<FlowTemplate>('PUT', `/templates/${id}`, body),
  /** Run a flow without the AI and write the outcome into a conversation (new one when omitted). */
  runTemplateInChat: (id: number, dataset_id: number, conversation_id?: number | null) =>
    request<{ conversation_id: number; message_id: number; status: string }>('POST', `/templates/${id}/run-in-chat`, { dataset_id, conversation_id: conversation_id ?? null }),
  runTemplate: (id: number, dataset_id: number, save_result = true, param_overrides?: Record<string, Record<string, unknown>>) =>
    request<TemplateRunResult>('POST', `/templates/${id}/run`, { dataset_id, save_result, param_overrides: param_overrides ?? {} }),

  listConversations: () => request<Conversation[]>('GET', '/chat/conversations'),
  createConversation: (title?: string, dataset_id?: number) =>
    request<Conversation>('POST', '/chat/conversations', { title, dataset_id }),
  renameConversation: (id: number, title: string) =>
    request<Conversation>('PATCH', `/chat/conversations/${id}`, { title }),
  deleteConversation: (id: number) =>
    request<{ ok: boolean }>('DELETE', `/chat/conversations/${id}`),
  listMessages: (id: number) => request<ChatMessage[]>('GET', `/chat/conversations/${id}/messages`),
  /** Cross-turn pipeline head per dataset (for the chat continuation chip). */
  getPipeline: (id: number) =>
    request<{ pipeline_state: Record<string, { head_id: number; head_name: string; steps: number }> }>(
      'GET', `/chat/conversations/${id}/pipeline`),
  /** Clear cross-turn pipeline state → next message starts from original data. */
  resetPipeline: (id: number) => request<{ ok: boolean }>('POST', `/chat/conversations/${id}/reset-pipeline`),

  /** Drop an in-the-moment feedback note with the context it happened in. */
  submitFeedback: (body: {
    text: string;
    kind: FeedbackKind;
    view?: string;
    conversation_id?: number | null;
    dataset_id?: number | null;
    run_id?: number | null;
    context?: Record<string, unknown>;
    screenshot_b64?: string | null;
  }) => request<Feedback>('POST', '/feedback', {
    text: body.text,
    kind: body.kind,
    view: body.view ?? '',
    conversation_id: body.conversation_id ?? null,
    dataset_id: body.dataset_id ?? null,
    run_id: body.run_id ?? null,
    context: body.context ?? {},
    screenshot_b64: body.screenshot_b64 ?? null,
  }),
  listFeedback: () => request<Feedback[]>('GET', '/feedback'),
  /** Triage a note: new → triaged → done, or re-bucket its kind. */
  updateFeedback: (id: number, body: { status?: string; kind?: FeedbackKind }) =>
    request<Feedback>('PATCH', `/feedback/${id}`, body),

  /** Promote a correction into a reusable column-meaning rule (expert knowledge
   *  sedimentation). Pass feedback_id to auto-close that note. */
  createMapping: (body: { pattern: string; role: string; label?: string; note?: string; match_type?: string; is_public?: boolean; feedback_id?: number }) =>
    request<MappingRule>('POST', '/mappings', body),
  listMappings: () => request<MappingRule[]>('GET', '/mappings'),
  deleteMapping: (id: number) => request<{ ok: boolean }>('DELETE', `/mappings/${id}`),
  /** Consult: what do the visible rules say about these column names. */
  applyMappings: (columns: string[]) =>
    request<{ matches: MappingMatch[] }>('POST', '/mappings/apply', { columns }),
};

export type ChangelogEntry = {
  version: string;
  date: string;
  title: string;
  summary?: string;
  /** bucket name (新增 / 优化 / 修复 …) → list of change descriptions */
  changes: Record<string, string[]>;
};
export type AboutDoc = { key: string; title: string; subtitle: string; view: string; download: string; filename: string };
export type AboutInfo = {
  version: string;
  product: string;
  product_note: string;
  changelog: ChangelogEntry[];
  documents: AboutDoc[];
};

export type MappingRule = {
  id: number;
  pattern: string;
  match_type: string;
  role: string;
  label: string;
  note: string;
  source: string;
  feedback_id: number | null;
  is_public: boolean;
  hit_count: number;
  created_at: string;
};
export type MappingMatch = { column: string; role: string; label: string; rule_id: number; source: string; match_type: string };

export type FeedbackKind = 'cannot' | 'wrong' | 'distrust' | 'idea';
export type Feedback = {
  id: number;
  kind: FeedbackKind;
  text: string;
  view: string;
  conversation_id: number | null;
  dataset_id: number | null;
  run_id: number | null;
  context: Record<string, unknown>;
  status: string;
  created_at: string;
  has_screenshot: boolean;
};

/** Authenticated fetch of a feedback screenshot → object URL for an <img src>.
 *  (An <img> tag can't send the bearer header, so we fetch the blob ourselves.)
 *  Caller should URL.revokeObjectURL when done. */
export async function fetchFeedbackScreenshot(id: number): Promise<string> {
  const token = getToken();
  const r = await fetch(`/api/feedback/${id}/screenshot`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  });
  if (!r.ok) throw new Error(`screenshot HTTP ${r.status}`);
  const blob = await r.blob();
  return URL.createObjectURL(blob);
}

export type Dataset = {
  id: number;
  name: string;
  description: string;
  filename: string;
  file_format: string;
  rows: number;
  columns: number;
  size_bytes: number;
  schema: {
    columns?: { name: string; dtype: string; n_unique?: number; n_missing?: number }[];
    head?: Record<string, unknown>[];
  };
  kind?: 'source' | 'derived';
  derived_from?: number | null;
  lineage?: { from?: number; from_name?: string; op?: { slug?: string; label?: string; params?: Record<string, unknown> } };
  kept?: boolean;
  /** active | cleaned (file removed by retention; the row stays for provenance) */
  state?: 'active' | 'cleaned';
  created_at?: string | null;
  expires_at?: string | null;
  cleaned_at?: string | null;
  run_id?: number | null;
  origin?: {
    code?: string; entry?: 'chat' | 'library' | 'flow'; run_id?: number;
    algorithm?: { slug: string; label: string; version?: number | null };
    conversation?: { id: number | null; title?: string | null; exists?: boolean };
    template?: { id: number; name?: string | null; exists?: boolean };
  };
};

/** A suggested next action; `slug` maps to a recipe (→ chat) or in-view action. */
export type ProfileSuggestion = { slug: string; why: string };

/** Deterministic first-read of a dataset (see /datasets/{id}/profile). */
export type DatasetProfile = {
  kind: 'mesh' | 'timeseries' | 'wide_numeric' | 'grouped' | 'tabular';
  headline: string;
  facts: string[];
  roles: Partial<Record<'numeric' | 'datetime' | 'categorical' | 'text' | 'coord' | 'bool', string[]>>;
  missing: { name: string; pct: number }[];
  suggestions: ProfileSuggestion[];
  /** Expert column-meaning rules that fired on this dataset (the consult result). */
  semantic?: { column: string; role: string; label: string; rule_id: number; source: string; match_type: string }[];
};

export type Algorithm = {
  slug: string;
  name: string;
  category: string;
  description: string;
  source: 'builtin' | 'user' | 'ai';
  params_schema: Record<string, ParamSpec>;
  returns: string;
  verified: boolean;
  id?: number;
  /** Current version (custom / AI algorithms). Flows pin one. */
  version?: number | null;
};

export type SkillCard = {
  name: string; summary: string; when_to_use: string[]; inputs: string[]; steps: string[];
  outputs: string[]; tools: { file: string; purpose: string }[]; cautions: string[];
  /** How much of the skill can run on this platform (AI-assessed at import). */
  platform_fit?: { level: 'full' | 'partial' | 'low' | ''; summary: string; missing: string[] };
};

export type Skill = {
  id: number; slug: string; name: string; description: string;
  status: 'draft' | 'active' | 'disabled';
  /** Platform-provided (seeded for everyone): can be disabled, not deleted. */
  is_default: boolean;
  config: SkillCard;
  references: { path: string; chars: number }[];
  /** kind "tool" = registered as a sandboxed platform tool; "reference" = kept as
   *  reference for the agent only (CLI / network / non-conformant). */
  scripts: { path: string; ok: boolean; errors: string[]; tool_slug: string; kind?: 'tool' | 'reference'; note?: string; chars?: number }[];
  source_filename: string; instructions: string;
  created_at: string | null; updated_at: string | null;
};

export type AlgoSource = {
  id: number; slug: string; name: string; category: string; description: string;
  source: 'user' | 'ai'; code: string; params_schema: Record<string, ParamSpec>;
  version: number; verified: boolean; test_report: Record<string, unknown>;
  editable: boolean; updated_at: string | null;
};

export type AlgoVersion = {
  version: number; name: string; note: string; code: string; verified: boolean; current: boolean; created_at: string | null;
};

export type UpdateAlgoResult = {
  ok: boolean;
  stage?: 'validation' | 'meta' | 'sandbox';
  error?: string;
  note?: string;
  version?: number;
  algorithm?: Algorithm;
  validation?: TestResult['validation'];
  execution?: RunResult;
};

export type ParamSpec = {
  type?: string;
  default?: unknown;
  required?: boolean;
  description?: string;
  enum?: string[];
  items?: string;
  minimum?: number;
  maximum?: number;
};

export type RunResult = {
  status: 'ok' | 'error';
  error: string;
  duration_ms: number;
  summary: Record<string, unknown>;
  logs: string;
  /** Owner-scoped result file id — preview / export via /api/artifacts/{id}/… */
  artifact_id?: number | null;
  result_rows: number;
  run_id?: number;
};

export type TestResult = {
  validation: { ok: boolean; errors: string[]; imports: string[]; has_run?: boolean; has_meta?: boolean };
  execution: RunResult;
  meta?: Record<string, unknown>;
  /** Failed run → one actionable category: 参数 / 数据 / 代码 / 规范 / 超时. */
  diagnosis?: RunDiagnosis | null;
};

export type RunDiagnosis = {
  category: 'param' | 'data' | 'code' | 'rule' | 'timeout';
  title: string; detail: string; action: string; line: number;
};

export type AdmissionItem = { key: string; label: string; ok: boolean; detail: string; level: 'required' | 'recommended' | 'optional' };

export type GenerationResult = {
  code: string;
  meta: Record<string, unknown>;
  tests: { case: number; status: string; error: string; duration_ms: number; summary: Record<string, unknown> }[];
  all_tests_passed: boolean;
};

export type Conversation = { id: number; title: string; dataset_id: number | null; created_at?: string | null; source?: string };

export type A2ASettings = { enabled: boolean; public_url: string; allow_private_urls: boolean; show_thought: boolean; detected_url: string };
export type A2AKey = { id: number; name: string; prefix: string; user_id: number; user: string; user_email: string;
  created_at: string; last_used_at: string | null; revoked: boolean };
export type A2AUser = { id: number; email: string; name: string; llm_ready: boolean };
export type A2ATaskRow = { id: string; context_id: string; conversation_id: number; key: string; state: string; text: string;
  status_text: string; protocol: string; attempt: number; created_at: string; duration_s: number | null; partial: boolean;
  owner_id: number; owner: string; queue_position: number | null };

export type TemplateStep = {
  action: string; slug?: string; params?: Record<string, unknown>; label?: string;
  /** Pinned algorithm (custom / AI) — filled by the server when omitted. */
  algorithm_id?: number | null; version?: number | null;
  /** Explicit input: the start dataset, or the output of an earlier step (index). */
  input?: 'start' | number | null;
  output_role?: 'data' | 'report' | null;
};
export type FlowGraphNode = { id: string; slug?: string; params?: Record<string, unknown>; label?: string; kind?: 'input' | 'step'; position: { x: number; y: number } };
export type FlowGraphEdge = { source: string; target: string };
/** Params promoted to "fill at replay time": the user is prompted for these in a
 *  form before the pipeline runs, instead of them being baked into the template.
 *  `stepIndex`/`slug`/`label`/`default` are stamped at save so a standalone run
 *  page (mini-program) needs no canvas/topo logic to build the form + overrides. */
export type FlowRuntimeParam = { nodeId: string; param: string; stepIndex?: number; slug?: string; label?: string; default?: unknown };
export type FlowGraph = { nodes?: FlowGraphNode[]; edges?: FlowGraphEdge[]; runtime?: FlowRuntimeParam[] };
export type FlowTemplate = { id: number; name: string; description: string; steps: TemplateStep[]; n_steps: number; graph?: FlowGraph;
  /** Steps whose pinned algorithm version is behind the current one. */
  newer_versions?: { i: number; label: string; pinned: number; current: number }[] };
export type TemplateRunResult = {
  steps: { i: number; label: string; slug?: string; status: string; error?: string; rows?: number; summary?: Record<string, unknown>; dataset_id?: number; report?: boolean }[];
  final: { rows: number; columns: string[]; preview: Record<string, unknown>[] };
  derived_chain?: { id: number; name: string; label: string; rows: number; columns: number; report?: boolean }[];
  new_dataset?: { id: number; name: string; rows: number; columns: number } | null;
};

export type ChatMessage = { id: number; role: string; content: string; meta: Record<string, unknown> };

export type Points3D = {
  n: number; total: number;
  x: number[]; y: number[]; z: number[];
  fields: string[]; color_field: string | null;
  color: (number | null)[] | null; cmin: number; cmax: number;
};

export type UploadResp = {
  status: 'ok' | 'needs_parser';
  dataset?: Dataset;
  datasets?: Dataset[]; // multi-sheet Excel → one dataset per worksheet
  needs_parser?: {
    staging_path: string;
    extension: string;
    filename: string;
    size_bytes: number;
    display_name?: string | null;
    description?: string;
  };
};

export type ParserProposal = {
  status: 'ok' | 'error';
  error: string;
  duration_ms: number;
  code: string;
  meta: Record<string, unknown>;
  result_rows: number;
  summary: Record<string, unknown>;
  preview: Record<string, unknown>[];
  staging_path: string;
};

export type FormatAdapter = {
  id: number;
  extension: string;
  name: string;
  description: string;
  is_verified: boolean;
  sample_size_bytes: number;
};

export type ParserEvent =
  | { event: 'attempt_start'; n: number; max: number }
  | { event: 'token'; n: number; delta: string }
  | { event: 'code_ready'; n: number; duration_ms: number; code: string; meta: Record<string, unknown>; size: number }
  | { event: 'validated'; n: number; imports: string[] }
  | { event: 'attempt_failed'; n: number; stage: string; duration_ms?: number; error: string }
  | { event: 'success'; n: number; duration_ms: number; code: string; meta: Record<string, unknown>; summary: Record<string, unknown>; result_rows: number; result_path?: string; preview: Record<string, unknown>[]; staging_path: string }
  | { event: 'give_up'; attempts: number; errors: string[]; last_code?: string }
  | { event: 'fatal'; error: string };

export async function streamParserGenerate(
  staging_path: string,
  extension: string,
  onEvent: (e: ParserEvent) => void,
): Promise<void> {
  const token = getToken();
  const r = await fetch('/api/datasets/generate-parser', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify({ staging_path, extension }),
  });
  if (!r.ok || !r.body) {
    const text = await r.text();
    throw new Error(`HTTP ${r.status}: ${text.slice(0, 300)}`);
  }
  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf('\n\n')) >= 0) {
      const block = buf.slice(0, i).trim();
      buf = buf.slice(i + 2);
      if (block.startsWith('data:')) {
        try { onEvent(JSON.parse(block.slice(5).trim())); } catch { /* ignore */ }
      }
    }
  }
}

/** Stream the AI data-cleaner for a messy dataset. Reuses the parser event shape. */
export async function streamDatasetClean(
  datasetId: number,
  onEvent: (e: ParserEvent) => void,
): Promise<void> {
  const token = getToken();
  const r = await fetch(`/api/datasets/${datasetId}/clean`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) },
  });
  if (!r.ok || !r.body) {
    const text = await r.text();
    throw new Error(`HTTP ${r.status}: ${text.slice(0, 300)}`);
  }
  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf('\n\n')) >= 0) {
      const block = buf.slice(0, i).trim();
      buf = buf.slice(i + 2);
      if (block.startsWith('data:')) {
        try { onEvent(JSON.parse(block.slice(5).trim())); } catch { /* ignore */ }
      }
    }
  }
}

export type WordReportOptions =
  | { mode: 'trial' | 'direct' }
  | { mode: 'imported'; template_ref: string };

export type WordTemplate = {
  ref: string;
  name: string;
  page_width_mm: number;
  page_height_mm: number;
  body_font: string | null;
  body_font_pt: number | null;
};

export function uploadWordTemplate(file: File) {
  const form = new FormData();
  form.append('file', file);
  return request<WordTemplate>('POST', '/chat/word-report/templates', form);
}

export async function streamChat(
  convId: number,
  message: string,
  dataset_id: number | null,
  onEvent: (e: { kind: string; payload: Record<string, unknown> }) => void,
  dataset_ids?: number[],
  signal?: AbortSignal,
  image_ref?: string | null,
  skill_ids?: number[],
  pin_input?: boolean,   // the user picked the input data on a 输入选择 card
  word_report?: WordReportOptions,
): Promise<void> {
  const token = getToken();
  // SSE must bypass the Next dev rewrites proxy — it BUFFERS streaming responses,
  // so the whole answer would arrive at once instead of token-by-token. In dev
  // (port 3000) hit the backend directly (CORS allows :3000); in prod the app is
  // same-origin / behind a streaming-capable proxy, so stay relative.
  const base = (typeof window !== 'undefined' && window.location.port === '3000')
    ? `${window.location.protocol}//${window.location.hostname}:8077` : '';
  const r = await fetch(`${base}/api/chat/conversations/${convId}/send`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify({ message, dataset_id, dataset_ids, image_ref: image_ref ?? undefined, skill_ids, pin_input: pin_input || undefined, word_report }),
    signal,
  });
  if (!r.ok || !r.body) {
    const text = await r.text();
    throw new Error(`chat HTTP ${r.status}: ${text}`);
  }
  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let nlIdx;
    while ((nlIdx = buf.indexOf('\n\n')) >= 0) {
      const block = buf.slice(0, nlIdx).trim();
      buf = buf.slice(nlIdx + 2);
      if (block.startsWith('data:')) {
        const payload = block.slice(5).trim();
        try {
          onEvent(JSON.parse(payload));
        } catch {
          /* ignore */
        }
      }
    }
  }
}

/** Re-attach to a conversation's turn that is still generating (it runs on the
 *  server independent of the browser): replays its events so far, then follows.
 *  Resolves false when nothing is running. */
export async function attachTurn(
  convId: number,
  onEvent: (e: { kind: string; payload: Record<string, unknown> }) => void,
  signal?: AbortSignal,
): Promise<boolean> {
  const token = getToken();
  const base = (typeof window !== 'undefined' && window.location.port === '3000')
    ? `${window.location.protocol}//${window.location.hostname}:8077` : '';
  const r = await fetch(`${base}/api/chat/conversations/${convId}/live`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {}, signal,
  });
  if (r.status === 204 || !r.body) return false;
  if (!r.ok) throw new Error(`live HTTP ${r.status}`);
  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let nl;
    while ((nl = buf.indexOf('\n\n')) >= 0) {
      const block = buf.slice(0, nl).trim();
      buf = buf.slice(nl + 2);
      if (block.startsWith('data:')) { try { onEvent(JSON.parse(block.slice(5).trim())); } catch { /* ignore */ } }
    }
  }
  return true;
}

/** The 停止 button: end the conversation's running turn on the server (its partial answer is saved). */
export async function stopTurn(convId: number): Promise<void> {
  const token = getToken();
  const base = (typeof window !== 'undefined' && window.location.port === '3000')
    ? `${window.location.protocol}//${window.location.hostname}:8077` : '';
  await fetch(`${base}/api/chat/conversations/${convId}/stop`, {
    method: 'POST', headers: token ? { Authorization: `Bearer ${token}` } : {},
  }).catch(() => {});
}

/** One turn of the 算法共创 studio (AI writes / adjusts an algorithm by chat).
 *  Events: plan | progress (codegen stage) | ask | answer | result | error. */
export type StudioEvent =
  | { kind: 'plan'; reply: string }
  | { kind: 'progress'; stage: string; attempt?: number; reason?: string; name?: string; passed?: boolean }
  | { kind: 'ask'; question: string; options: string[] }
  | { kind: 'answer'; reply: string }
  | { kind: 'result'; code: string; meta: Record<string, unknown>; tests: GenerationResult['tests']; all_tests_passed: boolean; attempts: number; final_error: string }
  | { kind: 'error'; message: string };

export async function streamStudio(
  body: { messages: { role: 'user' | 'assistant'; content: string }[]; code: string; dataset_id?: number; last_error?: string; mode?: 'fix' },
  onEvent: (e: StudioEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const token = getToken();
  // Same as streamChat: bypass the buffering dev proxy so stages arrive live.
  const base = (typeof window !== 'undefined' && window.location.port === '3000')
    ? `${window.location.protocol}//${window.location.hostname}:8077` : '';
  const r = await fetch(`${base}/api/algorithms/studio`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) },
    body: JSON.stringify(body),
    signal,
  });
  if (!r.ok || !r.body) {
    const text = await r.text();
    let msg = text;
    try { msg = JSON.parse(text).detail ?? text; } catch { /* keep text */ }
    throw new Error(String(msg));
  }
  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let nlIdx;
    while ((nlIdx = buf.indexOf('\n\n')) >= 0) {
      const block = buf.slice(0, nlIdx).trim();
      buf = buf.slice(nlIdx + 2);
      if (block.startsWith('data:')) {
        try { onEvent(JSON.parse(block.slice(5).trim())); } catch { /* ignore */ }
      }
    }
  }
}

/** Import a skill package with live progress (received → extracted → skill_md →
 *  scripts → references → ai_reading → card → saved | error). */
export type SkillImportEvent =
  | { stage: 'received'; filename: string; size: number }
  | { stage: 'extracted'; count: number; files: string[] }
  | { stage: 'skill_md'; name: string; description: string; chars: number }
  | { stage: 'scripts'; items: { path: string; kind: 'tool' | 'reference'; note: string }[] }
  | { stage: 'references'; items: { path: string; chars: number }[] }
  | { stage: 'ai_reading'; configured: boolean; msg: string }
  | { stage: 'card'; source: 'ai' | 'fallback'; fit?: SkillCard['platform_fit'] }
  | { stage: 'saved'; skill: Skill & { card_source?: 'ai' | 'fallback' } }
  | { stage: 'error'; message: string };

export async function importSkillStream(file: File, onEvent: (e: SkillImportEvent) => void): Promise<void> {
  const token = getToken();
  const base = (typeof window !== 'undefined' && window.location.port === '3000')
    ? `${window.location.protocol}//${window.location.hostname}:8077` : '';
  const fd = new FormData();
  fd.append('file', file);
  const r = await fetch(`${base}/api/skills/import-stream`, {
    method: 'POST', headers: token ? { Authorization: `Bearer ${token}` } : {}, body: fd,
  });
  if (!r.ok || !r.body) {
    const text = await r.text();
    let msg = text;
    try { msg = JSON.parse(text).detail ?? text; } catch { /* keep text */ }
    throw new Error(String(msg));
  }
  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf('\n\n')) >= 0) {
      const block = buf.slice(0, i).trim();
      buf = buf.slice(i + 2);
      if (block.startsWith('data:')) { try { onEvent(JSON.parse(block.slice(5).trim())); } catch { /* ignore */ } }
    }
  }
}

export type RetentionItem = { id: number; name: string; days_left: number; acked: boolean; size_bytes: number };
export type RetentionPolicy = { retention_days: number; notice_days: number; max_days: number };
export type DatasetProvenance = {
  run: null | {
    id: number; label: string; slug: string; source: string; version?: number | null; app_version?: string;
    params: Record<string, unknown>; status: string; duration_ms: number; output_role?: string | null;
    input: { id: number; name: string; state?: string } | null; created_at?: string | null;
  };
  origin?: { code: string; entry: string; created_at?: string | null;
    conversation?: { id: number | null; title: string; exists: boolean }; template?: { id: number; name: string; exists: boolean } };
  actions?: { rerun: boolean; rerun_reason: string | null; reproduce: boolean; reproduce_reason: string | null; warning: string | null };
};
export type RunAgain = { run_id: number; code: string; status: string; error?: string; dataset_id: number | null; warning?: string | null };
