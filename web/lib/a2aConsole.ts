// A2A 调试台的协议层：扮演"其他智能体"，按真实 A2A 协议（JSON-RPC + SSE）调用。
// 1.0 与 0.3 两种格式在这里统一成同一种事件，页面只管显示。效果图：pk/claude/A2A调试台效果图.html

export type Proto = '1.0' | '0.3';

export type Part = { text?: string; data?: unknown; url?: string; filename?: string; mediaType?: string; raw?: string };
export type A2AEvent =
  | { type: 'task'; taskId: string; contextId: string; state: string; text: string; artifacts: Artifact[] }
  | { type: 'status'; taskId: string; contextId: string; state: string; text: string }
  | { type: 'artifact'; taskId: string; contextId: string; artifact: Artifact; append: boolean; lastChunk: boolean }
  | { type: 'error'; code?: number; message: string };
export type Artifact = { artifactId: string; name?: string; parts: Part[]; metadata?: Record<string, unknown> };

export type LogEntry = { id: number; dir: 'out' | 'in'; kind: string; summary: string; time: number; json: unknown; isReq: boolean;
  merge?: string; count?: number; chars?: number };

export type Card = {
  name: string; version?: string; description?: string;
  supportedInterfaces?: { url: string; protocolBinding?: string; protocolVersion?: string }[];
  url?: string; capabilities?: { streaming?: boolean };
  skills?: { id: string; name: string; description?: string; examples?: string[] }[];
};

export const TERMINAL = new Set(['completed', 'failed', 'canceled', 'rejected']);

// ── state names ────────────────────────────────────────────────────────────
export function normState(s: unknown): string {
  const v = String(s || '');
  if (v.startsWith('TASK_STATE_')) return v.slice(11).toLowerCase().replace('_', '-').replace('cancelled', 'canceled');
  return v.toLowerCase();
}

function textOf(parts: unknown): string {
  return (Array.isArray(parts) ? parts : []).map((p) => (p && typeof p === 'object' && 'text' in p ? String((p as { text: unknown }).text ?? '') : '')).join('');
}

function normPart(p: Record<string, unknown>): Part {
  if (p.kind === 'text' || ('text' in p && !p.kind)) return { text: String(p.text ?? '') };
  if (p.kind === 'data' || ('data' in p && !p.kind)) return { data: p.data, mediaType: p.mediaType as string | undefined };
  if (p.kind === 'file') {
    const f = (p.file || {}) as Record<string, unknown>;
    return { url: f.uri as string | undefined, raw: f.bytes as string | undefined, filename: f.name as string | undefined, mediaType: f.mimeType as string | undefined };
  }
  return { url: p.url as string | undefined, raw: p.raw as string | undefined, filename: p.filename as string | undefined, mediaType: p.mediaType as string | undefined };
}

function normArtifact(a: Record<string, unknown>): Artifact {
  return { artifactId: String(a.artifactId ?? ''), name: a.name as string | undefined, metadata: a.metadata as Record<string, unknown> | undefined,
    parts: (Array.isArray(a.parts) ? a.parts : []).map((p) => normPart(p as Record<string, unknown>)) };
}

/** One JSON-RPC result (1.0 StreamResponse / SendMessageResponse / Task, or 0.3 objects) → a common event. */
export function normResult(res: unknown): A2AEvent | null {
  if (!res || typeof res !== 'object') return null;
  const r = res as Record<string, unknown>;
  const task = (r.task || (r.kind === 'task' ? r : (('status' in r && 'id' in r && !r.kind) ? r : null))) as Record<string, unknown> | null;
  if (task) {
    const st = (task.status || {}) as Record<string, unknown>;
    return { type: 'task', taskId: String(task.id), contextId: String(task.contextId ?? ''), state: normState(st.state),
      text: textOf(((st.message || {}) as Record<string, unknown>).parts),
      artifacts: (Array.isArray(task.artifacts) ? task.artifacts : []).map((a) => normArtifact(a as Record<string, unknown>)) };
  }
  const su = (r.statusUpdate || (r.kind === 'status-update' ? r : null)) as Record<string, unknown> | null;
  if (su) {
    const st = (su.status || {}) as Record<string, unknown>;
    return { type: 'status', taskId: String(su.taskId), contextId: String(su.contextId ?? ''), state: normState(st.state),
      text: textOf(((st.message || {}) as Record<string, unknown>).parts) };
  }
  const au = (r.artifactUpdate || (r.kind === 'artifact-update' ? r : null)) as Record<string, unknown> | null;
  if (au) {
    return { type: 'artifact', taskId: String(au.taskId), contextId: String(au.contextId ?? ''),
      artifact: normArtifact((au.artifact || {}) as Record<string, unknown>), append: !!au.append, lastChunk: !!au.lastChunk };
  }
  return null;
}

// ── requests ───────────────────────────────────────────────────────────────
export type SendOpts = { proto: Proto; stream: boolean; tables: 'all' | 'final' | 'none'; tablesAs: 'files' | 'links'; contextId?: string };

export function buildSend(text: string, file: { name: string; type: string; b64: string } | null, o: SendOpts) {
  const modes = ['text/markdown', 'text/plain', 'application/json', ...(o.tablesAs === 'files' ? ['text/csv'] : [])];
  const metadata = o.tables === 'all' ? undefined : { result_tables: o.tables };
  const mid = (globalThis.crypto && 'randomUUID' in globalThis.crypto) ? globalThis.crypto.randomUUID() : String(Date.now());
  if (o.proto === '1.0') {
    const parts: Record<string, unknown>[] = [{ text }];
    if (file) parts.push({ raw: file.b64, filename: file.name, mediaType: file.type || 'application/octet-stream' });
    return { method: o.stream ? 'SendStreamingMessage' : 'SendMessage',
      params: { message: { messageId: mid, role: 'ROLE_USER', parts, ...(o.contextId ? { contextId: o.contextId } : {}), ...(metadata ? { metadata } : {}) },
        configuration: { acceptedOutputModes: modes } } };
  }
  const parts: Record<string, unknown>[] = [{ kind: 'text', text }];
  if (file) parts.push({ kind: 'file', file: { bytes: file.b64, name: file.name, mimeType: file.type || 'application/octet-stream' } });
  return { method: o.stream ? 'message/stream' : 'message/send',
    params: { message: { kind: 'message', messageId: mid, role: 'user', parts, ...(o.contextId ? { contextId: o.contextId } : {}), ...(metadata ? { metadata } : {}) },
      configuration: { acceptedOutputModes: modes, blocking: true } } };
}

export function methodFor(proto: Proto, what: 'get' | 'cancel'): string {
  if (proto === '1.0') return what === 'get' ? 'GetTask' : 'CancelTask';
  return what === 'get' ? 'tasks/get' : 'tasks/cancel';
}

/** What the protocol panel shows: file contents folded, the key never shown. */
export function forLog(body: unknown): unknown {
  return JSON.parse(JSON.stringify(body, (k, v) => {
    if ((k === 'raw' || k === 'bytes') && typeof v === 'string' && v.length > 80) return `(base64 · ${(v.length * 0.75 / 1024).toFixed(1)} KB)`;
    if (k === 'data' && v && typeof v === 'object' && 'spec' in (v as object)) return { ...(v as object), spec: '(图表规格，已折叠)' };
    return v;
  }));
}

export function summarize(ev: A2AEvent | null, raw: unknown): { kind: string; summary: string } {
  if (!ev) {
    const e = (raw as { error?: { code?: number; message?: string } })?.error;
    return e ? { kind: 'error', summary: `${e.code ?? ''} ${e.message ?? ''}` } : { kind: 'result', summary: '' };
  }
  if (ev.type === 'task') return { kind: 'task', summary: `${ev.taskId.slice(0, 8)} · ${ev.state.toUpperCase()}${ev.artifacts.length ? ` · ${ev.artifacts.length} 个交付物` : ''}` };
  if (ev.type === 'status') return { kind: 'statusUpdate', summary: `${ev.state.toUpperCase()}${ev.text ? ' · ' + ev.text : ''}` };
  if (ev.type === 'artifact') {
    const n = ev.artifact.parts.length;
    const t = ev.artifact.parts.map((p) => p.text || '').join('');
    return { kind: 'artifactUpdate', summary: `${ev.artifact.artifactId}${ev.append ? ' · append' : ''}${t ? ` · ${t.length} 字` : ` · ${n} 项`}${ev.lastChunk ? ' · lastChunk' : ''}` };
  }
  return { kind: 'error', summary: ev.message };
}

/** In development the Next proxy (port 3000) buffers SSE — talk to the backend directly, like the chat page. */
export function directUrl(url: string): string {
  try {
    const u = new URL(url, window.location.href);
    if (u.origin === window.location.origin && window.location.port === '3000') {
      u.port = '8077';
      return u.toString();
    }
    return u.toString();
  } catch { return url; }
}

export async function* readSSE(resp: Response): AsyncGenerator<unknown> {
  if (!resp.body) return;
  const reader = resp.body.getReader();
  const dec = new TextDecoder();
  let buf = '';
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf('\n\n')) >= 0) {
      const block = buf.slice(0, i);
      buf = buf.slice(i + 2);
      const data = block.split('\n').filter((l) => l.startsWith('data:')).map((l) => l.slice(5).trim()).join('');
      if (data) { try { yield JSON.parse(data); } catch { /* keep-alive / garbage */ } }
    }
  }
}
