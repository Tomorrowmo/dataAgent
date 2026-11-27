'use client';

// A2A 调试台：扮演"其他智能体"，用钥匙按真实 A2A 协议调用本智能体。
// 效果图：pk/claude/A2A调试台效果图.html。钥匙只存在本标签页（sessionStorage），协议面板里不显示。

import { useCallback, useEffect, useRef, useState } from 'react';
import { ChevronRight, Paperclip, X, Loader2 } from 'lucide-react';
import ChartPanel, { type ChartSpec } from '@/components/ChartPanel';
import Markdown from '@/components/Markdown';
import ResizeHandle, { useResizableWidth } from '@/components/ResizeHandle';
import {
  type A2AEvent, type Artifact, type Card, type LogEntry, type Proto, TERMINAL,
  buildSend, directUrl, forLog, methodFor, normResult, readSSE, summarize,
} from '@/lib/a2aConsole';

type Turn = {
  id: number; question: string; fileName?: string; fileSize?: number;
  taskId?: string; state: string; startedAt: number; endedAt?: number;
  progress: { t: number; text: string }[]; answer: string; charts: ChartSpec[];
  tables: { filename: string; url: string }[]; suggestions: string[]; partial?: boolean; error?: string;
};

const KEY_STORE = 'a2a-console.key';
const STATE_CN: Record<string, { label: string; cls: string }> = {
  submitted: { label: '排队中', cls: 'text-ink-500' }, working: { label: '执行中', cls: 'text-brand-600' },
  completed: { label: '已完成', cls: 'text-success-700' }, failed: { label: '失败', cls: 'text-danger-700' },
  canceled: { label: '已取消', cls: 'text-ink-400' }, rejected: { label: '已拒绝', cls: 'text-warning-700' },
  'input-required': { label: '等待输入', cls: 'text-warning-700' },
};

function Seg<T extends string>({ value, options, onChange }: { value: T; options: [T, string][]; onChange: (v: T) => void }) {
  return (
    <span className="inline-flex rounded overflow-hidden ring-1 ring-ink-300">
      {options.map(([v, l]) => (
        <button key={v} type="button" onClick={() => onChange(v)}
          className={`px-2 py-0.5 text-xs ${value === v ? 'bg-brand-600 text-white' : 'bg-white text-ink-700 hover:bg-ink-50'}`}>{l}</button>
      ))}
    </span>
  );
}

function fmtTime(ms: number) {
  const d = new Date(ms);
  return d.toTimeString().slice(0, 8);
}

export default function A2AConsole() {
  const origin = typeof window !== 'undefined' ? window.location.origin : '';
  const [cardUrl, setCardUrl] = useState('');
  const [key, setKey] = useState('');
  const [card, setCard] = useState<Card | null>(null);
  const [connErr, setConnErr] = useState('');
  const [connecting, setConnecting] = useState(false);
  const [showSkills, setShowSkills] = useState(false);
  const [proto, setProto] = useState<Proto>('1.0');
  const [stream, setStream] = useState(true);
  const [tables, setTables] = useState<'all' | 'final' | 'none'>('all');
  const [tablesAs, setTablesAs] = useState<'files' | 'links'>('files');
  const [showOpts, setShowOpts] = useState(false);
  const [contextId, setContextId] = useState('');
  const [turns, setTurns] = useState<Turn[]>([]);
  const [input, setInput] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [sendErr, setSendErr] = useState('');
  const keyRef = useRef<HTMLInputElement>(null);
  const [log, setLog] = useState<LogEntry[]>([]);
  const [logFilter, setLogFilter] = useState<'all' | 'req' | 'ev'>('all');
  const [openLog, setOpenLog] = useState<Set<number>>(new Set());
  const [showRaw, setShowRaw] = useState(true);
  const [foldProg, setFoldProg] = useState<Set<number>>(new Set());
  const raw = useResizableWidth('a2a-console.raw', 400, 280, 760);
  const scrollRef = useRef<HTMLDivElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const logId = useRef(1);
  const turnId = useRef(1);

  useEffect(() => {
    setCardUrl(`${window.location.origin}/.well-known/agent-card.json`);
    try { setKey(sessionStorage.getItem(KEY_STORE) || ''); } catch { /* storage blocked */ }
  }, []);
  useEffect(() => { try { if (key) sessionStorage.setItem(KEY_STORE, key); } catch { /* storage blocked */ } }, [key]);
  useEffect(() => { scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: 'smooth' }); }, [turns]);

  const addLog = useCallback((e: Omit<LogEntry, 'id' | 'time'>) => {
    setLog((l) => [...l, { ...e, id: logId.current++, time: Date.now() }].slice(-500));
  }, []);

  const rpcUrl = (() => {
    const iface = card?.supportedInterfaces?.find((i) => (i.protocolVersion || '').startsWith(proto === '1.0' ? '1' : '0.3')) || card?.supportedInterfaces?.[0];
    return iface?.url || card?.url || '';
  })();

  async function connect() {
    setConnecting(true); setConnErr(''); setCard(null);
    addLog({ dir: 'out', kind: 'GET 名片', summary: cardUrl.split('/').pop() || cardUrl, json: { url: cardUrl }, isReq: true });
    try {
      const r = await fetch(cardUrl);
      if (r.status === 404) throw new Error('A2A 入口未开启（或地址不对）。管理员可在「设置 → A2A 对外访问」打开。');
      if (!r.ok) throw new Error(`读取名片失败：HTTP ${r.status}`);
      const c = await r.json() as Card;
      setCard(c);
      addLog({ dir: 'in', kind: '名片', summary: `${c.name} v${c.version ?? ''}`, json: c, isReq: false });
    } catch (e) {
      const msg = (e as Error).message;
      setConnErr(msg === 'Failed to fetch' ? '连不上这个地址：对方没开、地址不对，或对方不允许浏览器跨域访问。' : msg);
    } finally { setConnecting(false); }
  }
  useEffect(() => { if (cardUrl && !card && !connErr) connect(); /* eslint-disable-next-line react-hooks/exhaustive-deps */ }, [cardUrl]);

  function patchTurn(id: number, f: (t: Turn) => Turn) { setTurns((ts) => ts.map((t) => (t.id === id ? f(t) : t))); }

  function applyArtifact(t: Turn, a: Artifact, append: boolean): Turn {
    if (a.artifactId === 'answer') {
      const txt = a.parts.map((p) => p.text || '').join('');
      const md = (a.metadata || {}) as { suggestions?: string[]; partial?: boolean };
      return { ...t, answer: append ? t.answer + txt : txt, suggestions: md.suggestions ?? t.suggestions, partial: md.partial ?? t.partial };
    }
    if (a.artifactId === 'charts') {
      const specs = a.parts.map((p) => (p.data as { spec?: ChartSpec } | undefined)?.spec).filter(Boolean) as ChartSpec[];
      return { ...t, charts: append ? [...t.charts, ...specs] : specs };
    }
    if (a.artifactId === 'tables') {
      const files: { filename: string; url: string }[] = [];
      for (const p of a.parts) {
        if (p.url) files.push({ filename: p.filename || p.url.split('/').pop() || 'result.csv', url: p.url });
        const d = p.data as { files?: { filename: string; url: string }[] } | undefined;
        if (d?.files) files.push(...d.files.map((f) => ({ filename: f.filename, url: f.url })));
      }
      return { ...t, tables: append ? [...t.tables, ...files] : files };
    }
    return t;
  }

  function apply(id: number, ev: A2AEvent) {
    patchTurn(id, (t) => {
      const now = Date.now();
      if (ev.type === 'task') {
        let n: Turn = { ...t, taskId: ev.taskId, state: ev.state };
        for (const a of ev.artifacts) n = applyArtifact(n, a, false);
        if (ev.text && TERMINAL.has(ev.state) && ev.state !== 'completed') n.error = ev.text;
        if (TERMINAL.has(ev.state)) n.endedAt = n.endedAt ?? now;
        return n;
      }
      if (ev.type === 'status') {
        const n: Turn = { ...t, taskId: t.taskId || ev.taskId, state: ev.state };
        if (ev.text && !TERMINAL.has(ev.state)) n.progress = [...t.progress, { t: now - t.startedAt, text: ev.text }];
        if (ev.text && TERMINAL.has(ev.state) && ev.state !== 'completed') n.error = ev.text;
        if (TERMINAL.has(ev.state)) n.endedAt = now;
        return n;
      }
      if (ev.type === 'artifact') return applyArtifact(t, ev.artifact, ev.append);
      return { ...t, state: 'failed', error: ev.message, endedAt: now };
    });
    if (ev.type !== 'error' && 'contextId' in ev && ev.contextId) setContextId(ev.contextId);
  }

  async function rpc(method: string, params: unknown, expectStream: boolean, onEvent: (ev: A2AEvent) => void) {
    const body = { jsonrpc: '2.0', id: Date.now(), method, params };
    addLog({ dir: 'out', kind: method, summary: summaryOfRequest(method, params), json: forLog(body), isReq: true });
    const headers: Record<string, string> = { 'Content-Type': 'application/json', Authorization: `Bearer ${key}` };
    if (proto === '1.0') headers['A2A-Version'] = '1.0';
    const resp = await fetch(expectStream ? directUrl(rpcUrl) : rpcUrl, { method: 'POST', headers, body: JSON.stringify(body) });
    if (resp.status === 401) throw new Error('钥匙无效或已被吊销（HTTP 401）。');
    if (resp.status === 404) throw new Error('A2A 入口未开启（HTTP 404）。');
    if ((resp.headers.get('content-type') || '').includes('text/event-stream')) {
      for await (const msg of readSSE(resp)) handleMsg(msg, onEvent);
    } else {
      handleMsg(await resp.json(), onEvent);
    }
  }

  function handleMsg(msg: unknown, onEvent: (ev: A2AEvent) => void) {
    const m = msg as { result?: unknown; error?: { code?: number; message?: string } };
    if (m.error) {
      addLog({ dir: 'in', kind: 'error', summary: `${m.error.code ?? ''} ${m.error.message ?? ''}`, json: msg, isReq: false });
      onEvent({ type: 'error', code: m.error.code, message: m.error.message || '调用出错' });
      return;
    }
    const ev = normResult(m.result);
    const s = summarize(ev, msg);
    if (ev && ev.type === 'artifact' && ev.append && !ev.lastChunk) {
      // streamed answer text: fold consecutive deltas of one artifact into one entry
      const mk = `${ev.taskId}:${ev.artifact.artifactId}`;
      const n = ev.artifact.parts.map((x) => x.text || '').join('').length;
      setLog((l) => {
        const last = l[l.length - 1];
        if (last && last.merge === mk) {
          const count = (last.count || 1) + 1, chars = (last.chars || 0) + n;
          return [...l.slice(0, -1), { ...last, count, chars, time: Date.now(), json: forLog(msg),
            summary: `${ev.artifact.artifactId} · append ×${count} · 共 ${chars} 字` }];
        }
        return [...l, { id: logId.current++, dir: 'in' as const, kind: s.kind, summary: `${ev.artifact.artifactId} · append · ${n} 字`,
          time: Date.now(), json: forLog(msg), isReq: false, merge: mk, count: 1, chars: n }].slice(-500);
      });
    } else {
      addLog({ dir: 'in', kind: s.kind, summary: s.summary, json: forLog(msg), isReq: false });
    }
    if (ev) onEvent(ev);
  }

  async function send() {
    const text = input.trim();
    if (!text || busy || !card) return;
    if (!key) {
      // shown right above the input — the agent strip only shows errors when the card failed
      setSendErr('先在右上角填钥匙：管理员在主界面「设置 → A2A 对外访问 → 新建钥匙」生成，复制过来粘贴即可。');
      keyRef.current?.focus();
      return;
    }
    setSendErr('');
    let f: { name: string; type: string; b64: string } | null = null;
    if (file) {
      const buf = new Uint8Array(await file.arrayBuffer());
      let bin = '';
      for (let i = 0; i < buf.length; i += 0x8000) bin += String.fromCharCode(...buf.subarray(i, i + 0x8000));
      f = { name: file.name, type: file.name.toLowerCase().endsWith('.csv') ? 'text/csv' : file.type, b64: btoa(bin) };
    }
    const id = turnId.current++;
    setTurns((ts) => [...ts, { id, question: text, fileName: file?.name, fileSize: file?.size, state: 'submitted', startedAt: Date.now(),
      progress: [], answer: '', charts: [], tables: [], suggestions: [] }]);
    setInput(''); setFile(null); setBusy(true);
    try {
      const req = buildSend(text, f, { proto, stream, tables, tablesAs, contextId: contextId || undefined });
      await rpc(req.method, req.params, stream, (ev) => apply(id, ev));
    } catch (e) {
      const msg = (e as Error).message;
      apply(id, { type: 'error', message: msg === 'Failed to fetch' ? '连不上调用地址：后端没启动，或网络不通。' : msg });
      if (/401|钥匙/.test(msg)) setSendErr(msg + ' 请检查右上角的钥匙。');
    } finally {
      setBusy(false);
      patchTurn(id, (t) => (TERMINAL.has(t.state) ? t : { ...t, endedAt: t.endedAt ?? Date.now() }));
    }
  }

  async function taskCall(t: Turn, what: 'get' | 'cancel') {
    if (!t.taskId) return;
    try {
      await rpc(methodFor(proto, what), { id: t.taskId, ...(what === 'get' ? { historyLength: 0 } : {}) }, false, (ev) => apply(t.id, ev));
    } catch (e) { patchTurn(t.id, (x) => ({ ...x, error: (e as Error).message })); }
  }

  async function download(f: { filename: string; url: string }) {
    try {
      const r = await fetch(f.url, { headers: { Authorization: `Bearer ${key}` } });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const blob = await r.blob();
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob); a.download = f.filename;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    } catch (e) { alert(`下载失败：${(e as Error).message}`); }
  }

  const shownLog = log.filter((e) => logFilter === 'all' || (logFilter === 'req' ? e.isReq : !e.isReq));

  return (
    <div className="h-screen flex flex-col bg-ink-100 text-ink-900">
      {/* connection */}
      <div className="flex-none bg-white border-b border-ink-200 px-[18px] py-2.5 flex items-center gap-3.5">
        <h1 className="text-[15px] font-semibold whitespace-nowrap">A2A 调试台 <span className="ml-1.5 text-[11px] font-normal text-ink-500">模拟外部智能体调用</span></h1>
        <div className="flex-1 min-w-0 flex items-center gap-2">
          <label className="flex-[1.4] min-w-0 flex items-center h-[30px] rounded border border-ink-300 bg-white">
            <span className="px-2 h-full flex items-center text-[11px] text-ink-500 border-r border-ink-150 whitespace-nowrap">名片地址</span>
            <input value={cardUrl} onChange={(e) => setCardUrl(e.target.value)} className="flex-1 min-w-0 px-2 font-mono text-[12.5px] outline-none bg-transparent" />
          </label>
          <label className={`flex-1 min-w-0 flex items-center h-[30px] rounded border bg-white ${sendErr && !key ? 'border-danger-500 ring-2 ring-danger-100' : 'border-ink-300'}`}>
            <span className="px-2 h-full flex items-center text-[11px] text-ink-500 border-r border-ink-150 whitespace-nowrap">钥匙</span>
            <input ref={keyRef} type="password" value={key} onChange={(e) => { setKey(e.target.value.trim()); setSendErr(''); }}
              placeholder="a2a_…（设置 → A2A 对外访问 → 新建钥匙）"
              className="flex-1 min-w-0 px-2 font-mono text-[12.5px] outline-none bg-transparent" autoComplete="off" />
          </label>
          <button type="button" onClick={connect} disabled={connecting}
            className="h-[30px] px-3 rounded text-[13px] ring-1 ring-ink-300 bg-white text-ink-800 hover:bg-ink-50 whitespace-nowrap disabled:opacity-50">
            {connecting ? '连接中…' : card ? '重新连接' : '连接'}
          </button>
          <button type="button" onClick={() => setShowRaw((v) => !v)} className="h-[30px] px-2.5 rounded text-[13px] text-ink-600 hover:bg-ink-100 whitespace-nowrap">
            {showRaw ? '收起协议面板' : '协议面板'}
          </button>
        </div>
      </div>

      {/* agent strip */}
      <div className="flex-none bg-white border-b border-ink-200 px-[18px] py-2 flex items-center gap-3 text-[13px] min-h-[38px]">
        {card ? (<>
          <span className="w-[7px] h-[7px] rounded-full bg-success-600" />
          <b className="font-medium">{card.name}</b><span className="text-ink-500">v{card.version}</span>
          {(card.supportedInterfaces || []).map((i, n) => <span key={n} className="font-mono text-[11.5px] text-ink-600 px-1.5 rounded ring-1 ring-ink-200">A2A {i.protocolVersion}</span>)}
          {card.capabilities?.streaming && <span className="font-mono text-[11.5px] text-ink-600 px-1.5 rounded ring-1 ring-ink-200">流式</span>}
          <button type="button" onClick={() => setShowSkills((v) => !v)} className="text-xs text-brand-600 inline-flex items-center gap-0.5">
            {(card.skills || []).length} 项技能<ChevronRight className={`w-3 h-3 transition-transform ${showSkills ? 'rotate-90' : ''}`} />
          </button>
          <span className="flex-1" />
          <span className="text-xs text-ink-500 truncate">调用地址 <code className="font-mono">{rpcUrl}</code></span>
        </>) : connErr ? (
          <span className="text-danger-700 text-[13px]">{connErr}</span>
        ) : (
          <span className="text-ink-500 inline-flex items-center gap-1.5"><Loader2 className="w-3.5 h-3.5 animate-spin" />读取名片…</span>
        )}
      </div>
      {card && showSkills && (
        <div className="flex-none bg-white border-b border-ink-200 pl-[37px] pr-[18px] pb-2.5 text-xs text-ink-600 leading-7">
          {(card.skills || []).map((s) => (
            <div key={s.id}><b className="font-medium text-ink-800">{s.name}</b> — {s.description}
              {s.examples?.length ? <span className="text-ink-400"> · 例：{s.examples[0]}</span> : null}</div>
          ))}
        </div>
      )}

      <div className="flex-1 flex min-h-0">
        {/* conversation */}
        <div className="flex-1 min-w-0 flex flex-col">
          <div ref={scrollRef} className="flex-1 overflow-auto py-[18px]">
            <div className="max-w-[780px] mx-auto px-[22px]">
              {turns.length === 0 && (
                <div className="mt-16 text-center text-[13px] text-ink-500 leading-7">
                  以外部智能体的身份向本智能体提问。每一次调用都走真实的 A2A 协议，右侧能看到原始消息。<br />
                  {card?.skills?.[1]?.examples?.[0] && (
                    <button type="button" onClick={() => setInput(card!.skills![1].examples![0])} className="mt-2 text-brand-600 hover:underline">
                      试试：{card.skills[1].examples[0]}
                    </button>
                  )}
                </div>
              )}
              {turns.map((t) => {
                const st = t.state === 'completed' && t.partial ? { label: '部分完成', cls: 'text-warning-700' } : (STATE_CN[t.state] ?? { label: t.state, cls: 'text-ink-500' });
                const running = !TERMINAL.has(t.state) && !t.endedAt;
                const secs = (((t.endedAt ?? Date.now()) - t.startedAt) / 1000).toFixed(1);
                const folded = !foldProg.has(t.id) && t.progress.length > 2;
                const prog = folded ? t.progress.slice(-2) : t.progress;
                return (
                  <div key={t.id}>
                    <div className="flex justify-end mt-3.5">
                      <div className="max-w-[80%] bg-brand-600 text-white rounded-[10px_10px_2px_10px] px-3 py-2 leading-relaxed whitespace-pre-wrap">{t.question}</div>
                    </div>
                    {t.fileName && <div className="flex justify-end mt-1 font-mono text-[11.5px] text-ink-500">📎 {t.fileName} · {((t.fileSize || 0) / 1024).toFixed(1)} KB</div>}
                    <div className="mt-2.5 bg-white rounded-lg ring-1 ring-ink-200">
                      <div className="flex items-center gap-2.5 px-3.5 py-2 border-b border-ink-150 text-xs text-ink-500">
                        <span className={`inline-flex items-center gap-1.5 ${st.cls}`}>
                          <span className={`w-1.5 h-1.5 rounded-full bg-current ${running ? 'animate-pulse' : ''}`} />{st.label}
                        </span>
                        {t.taskId && <span>任务 <span className="font-mono">{t.taskId.slice(0, 8)}…</span></span>}
                        <span>{running ? `${secs}s` : `用时 ${secs}s`}</span>
                        <span className="flex-1" />
                        {running && t.taskId && <button type="button" onClick={() => taskCall(t, 'cancel')} className="h-[26px] px-2 rounded text-xs text-danger-700 hover:bg-danger-50">取消任务</button>}
                        {!running && t.taskId && <button type="button" onClick={() => taskCall(t, 'get')} className="h-[26px] px-2 rounded text-xs text-ink-600 hover:bg-ink-100">查询任务</button>}
                      </div>
                      <div className="px-3.5 pt-2.5 pb-3">
                        {prog.length > 0 && (
                          <div className="border-l-2 border-ink-150 pl-2.5 text-xs text-ink-500 leading-[1.85]">
                            {folded && <button type="button" onClick={() => setFoldProg((s) => new Set(s).add(t.id))} className="text-ink-400 hover:text-ink-600">… 前面还有 {t.progress.length - 2} 条进度 ▸</button>}
                            {prog.map((p, i) => <div key={i}><span className="font-mono text-ink-400 mr-1.5">{(p.t / 1000).toFixed(1)}s</span>{p.text}</div>)}
                          </div>
                        )}
                        {running && !t.answer && !prog.length && <div className="text-xs text-ink-500 inline-flex items-center gap-1.5"><Loader2 className="w-3.5 h-3.5 animate-spin" />等待对方响应…</div>}
                        {t.answer && <div className="mt-2.5 text-[14px] leading-[1.75] text-ink-700"><Markdown>{t.answer + (running ? ' ▍' : '')}</Markdown></div>}
                        {t.error && <div className={`mt-2 text-[13px] whitespace-pre-wrap ${t.state === 'canceled' ? 'text-ink-500' : 'text-danger-700'}`}>{t.error}</div>}
                        {t.charts.length > 0 && (
                          <div className="mt-3 pt-2.5 border-t border-ink-150">
                            <div className="text-xs text-ink-500 mb-1.5">图表 · {t.charts.length} 张</div>
                            <div className="space-y-2">{t.charts.map((c, i) => <ChartPanel key={i} spec={c} height={240} />)}</div>
                          </div>
                        )}
                        {t.tables.length > 0 && (
                          <div className="mt-3 pt-2.5 border-t border-ink-150">
                            <div className="text-xs text-ink-500 mb-1">结果表 · {t.tables.length} 个</div>
                            {t.tables.map((f, i) => (
                              <div key={i} className="flex items-center gap-2.5 py-1 border-t border-ink-100 first:border-t-0 text-[13px]">
                                <span className="flex-1 min-w-0 truncate font-mono text-[12.5px] text-ink-800">{f.filename}</span>
                                <button type="button" onClick={() => download(f)} className="text-xs text-brand-600 hover:underline">下载</button>
                              </div>
                            ))}
                          </div>
                        )}
                        {t.suggestions.length > 0 && !running && (
                          <div className="mt-2.5 text-[11.5px] text-ink-400">建议的下一步：
                            {t.suggestions.map((s, i) => <button key={i} type="button" onClick={() => setInput(s)} className="ml-1.5 text-ink-500 hover:text-brand-600">{s}{i < t.suggestions.length - 1 ? ' ·' : ''}</button>)}
                          </div>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>

          {/* composer */}
          <div className="flex-none pt-2.5 pb-3.5">
            <div className="max-w-[780px] mx-auto px-[22px]">
              {sendErr && (
                <div className="mb-2 px-3 py-2 rounded-md bg-danger-50 text-[13px] text-danger-700 flex items-start gap-2">
                  <span className="flex-1">{sendErr}</span>
                  <button type="button" onClick={() => setSendErr('')} className="shrink-0"><X className="w-3.5 h-3.5" /></button>
                </div>
              )}
              <div className="bg-white rounded-lg ring-1 ring-ink-300 px-2.5 py-2">
                <textarea value={input} onChange={(e) => setInput(e.target.value)} rows={2}
                  onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); send(); } }}
                  placeholder={card ? '用自然语言提问，可附带数据文件（Enter 发送，Shift+Enter 换行）' : '先连接'}
                  className="w-full resize-none outline-none text-[14px] text-ink-800" />
                <div className="flex items-center gap-2 flex-wrap">
                  <input ref={fileRef} type="file" className="hidden" onChange={(e) => { setFile(e.target.files?.[0] ?? null); e.target.value = ''; }} />
                  {file ? (
                    <span className="inline-flex items-center gap-1 font-mono text-[11.5px] text-ink-600 bg-ink-100 rounded px-1.5 py-0.5">
                      📎 {file.name} <button type="button" onClick={() => setFile(null)}><X className="w-3 h-3" /></button>
                    </span>
                  ) : (
                    <button type="button" onClick={() => fileRef.current?.click()} className="h-[26px] px-2 rounded text-xs text-ink-600 hover:bg-ink-100 inline-flex items-center gap-1">
                      <Paperclip className="w-3.5 h-3.5" />附加文件
                    </button>
                  )}
                  <span className="text-xs text-ink-500 inline-flex items-center gap-1.5">
                    {contextId ? <>上下文 <code className="font-mono text-ink-700">{contextId.slice(0, 8)}…</code> · 追问会接上前面的结果
                      <button type="button" onClick={() => setContextId('')} className="h-[24px] px-1.5 rounded text-ink-600 hover:bg-ink-100">新开上下文</button></>
                      : '新上下文 · 发送后由对方分配'}
                  </span>
                  <span className="flex-1" />
                  <button type="button" onClick={() => setShowOpts((v) => !v)} className="text-xs text-ink-500 inline-flex items-center gap-0.5">
                    选项<ChevronRight className={`w-3 h-3 transition-transform ${showOpts ? 'rotate-90' : ''}`} />
                  </button>
                  {!key && <span className="text-xs text-warning-700">需要先填钥匙</span>}
                  <button type="button" onClick={send} disabled={busy || !card || !input.trim()}
                    className="h-[30px] px-3.5 rounded text-[13px] bg-brand-600 text-white hover:bg-brand-700 disabled:opacity-40">{busy ? '调用中…' : '发送'}</button>
                </div>
                {showOpts && (
                  <div className="flex flex-wrap items-center gap-4 mt-2 text-xs text-ink-600">
                    <span className="inline-flex items-center gap-1.5">协议 <Seg value={proto} options={[['1.0', '1.0'], ['0.3', '0.3']]} onChange={setProto} /></span>
                    <span className="inline-flex items-center gap-1.5">调用方式 <Seg value={stream ? 's' : 'b'} options={[['s', '流式'], ['b', '阻塞']]} onChange={(v) => setStream(v === 's')} /></span>
                    <span className="inline-flex items-center gap-1.5">结果表 <Seg value={tables} options={[['all', '每一步'], ['final', '只要最终'], ['none', '不要']]} onChange={setTables} /></span>
                    <span className="inline-flex items-center gap-1.5">结果表形式 <Seg value={tablesAs} options={[['files', '文件'], ['links', '链接']]} onChange={setTablesAs} /></span>
                    <span className="text-hint">"链接"即不声明接收 CSV，模拟 Google ADK 这类调用方</span>
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>

        {/* protocol messages */}
        {showRaw && (
          <div className="relative flex-none bg-white border-l border-ink-200 flex flex-col min-w-0" style={{ width: raw.width }}>
            <ResizeHandle side="left" widthAt={(x) => window.innerWidth - x} onResize={(w) => raw.set(w)} onDone={() => raw.set(raw.current.current, true)} onReset={raw.reset} />
            <div className="flex-none flex items-center gap-2.5 px-3.5 py-2.5 border-b border-ink-150">
              <b className="text-[13px] font-medium">协议消息</b><span className="text-xs text-ink-500">{log.length} 条</span>
              <span className="flex-1" />
              <span className="flex gap-0.5 text-xs">
                {([['all', '全部'], ['req', '请求'], ['ev', '事件']] as const).map(([v, l]) => (
                  <button key={v} type="button" onClick={() => setLogFilter(v)}
                    className={`px-1.5 py-0.5 rounded ${logFilter === v ? 'bg-ink-100 text-ink-900' : 'text-ink-600'}`}>{l}</button>
                ))}
              </span>
              <button type="button" onClick={() => setLog([])} className="h-[26px] px-2 rounded text-xs text-ink-600 hover:bg-ink-100">清空</button>
            </div>
            <div className="flex-1 overflow-auto">
              {shownLog.map((e) => {
                const open = openLog.has(e.id);
                return (
                  <div key={e.id} className="border-b border-ink-100 px-3.5 py-1.5 hover:bg-ink-50 cursor-pointer"
                    onClick={() => setOpenLog((s) => { const n = new Set(s); if (n.has(e.id)) n.delete(e.id); else n.add(e.id); return n; })}>
                    <div className="flex items-center gap-2 font-mono text-xs">
                      <span className="w-3.5 text-ink-400">{e.dir === 'out' ? '→' : '←'}</span>
                      <span className={e.isReq ? 'text-brand-600' : e.kind === 'error' ? 'text-danger-700' : 'text-ink-800'}>{e.kind}</span>
                      <span className="flex-1 min-w-0 truncate font-sans text-ink-500">{e.summary}</span>
                      <span className="text-ink-400">{fmtTime(e.time)}</span>
                    </div>
                    {open && (
                      <div className="mt-1.5 relative" onClick={(ev) => ev.stopPropagation()}>
                        <button type="button" onClick={() => navigator.clipboard?.writeText(JSON.stringify(e.json, null, 2))}
                          className="absolute right-1.5 top-1.5 text-[11px] text-ink-500 hover:text-brand-600">复制</button>
                        <pre className="bg-ink-50 rounded p-2 font-mono text-[11.5px] leading-[1.55] text-ink-700 whitespace-pre-wrap break-all max-h-[300px] overflow-auto">
                          {JSON.stringify(e.json, null, 2)}
                        </pre>
                      </div>
                    )}
                  </div>
                );
              })}
              {log.length === 0 && <div className="p-4 text-xs text-ink-400">还没有消息。</div>}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

function summaryOfRequest(method: string, params: unknown): string {
  const p = params as { message?: { parts?: { text?: string; kind?: string; raw?: string; file?: unknown }[]; contextId?: string }; id?: string };
  if (p?.message) {
    const parts = p.message.parts || [];
    const text = parts.map((x) => x.text || '').join('').slice(0, 30);
    const files = parts.filter((x) => x.raw || x.file).length;
    return `${text}${files ? ` + ${files} 个文件` : ''}${p.message.contextId ? ` · contextId ${p.message.contextId.slice(0, 8)}` : ''}`;
  }
  if (p?.id) return `任务 ${String(p.id).slice(0, 8)}`;
  return method;
}
