'use client';

// 设置 → A2A 对外访问（管理员）。效果图：pk/claude/A2A设置效果图.html
// 关键内容（开关、接入地址、钥匙）默认显示；「最近调用」「高级设置」默认折叠。

import { useCallback, useEffect, useMemo, useState } from 'react';
import { ChevronRight, Copy, Check, Plus, AlertTriangle } from 'lucide-react';
import { api, type A2AKey, type A2ASettings as Settings, type A2ATaskRow, type A2AUser } from '@/lib/api';
import { Hint } from '@/components/ui';

function Switch({ on, onChange, small = false, disabled = false }: { on: boolean; onChange: (v: boolean) => void; small?: boolean; disabled?: boolean }) {
  const w = small ? 'w-[30px] h-[17px]' : 'w-9 h-5';
  const k = small ? 'w-[13px] h-[13px]' : 'w-4 h-4';
  const x = small ? (on ? 'translate-x-[15px]' : 'translate-x-[2px]') : (on ? 'translate-x-[18px]' : 'translate-x-[2px]');
  return (
    <button type="button" role="switch" aria-checked={on} disabled={disabled} onClick={() => onChange(!on)}
      className={`relative shrink-0 rounded-full transition-colors ${w} ${on ? 'bg-brand-600' : 'bg-ink-300'} disabled:opacity-50`}>
      <span className={`absolute top-1/2 -translate-y-1/2 left-0 rounded-full bg-white shadow-sm transition-transform ${k} ${x}`} />
    </button>
  );
}

function CopyBtn({ text, label = '复制', className = '' }: { text: string; label?: string; className?: string }) {
  const [done, setDone] = useState(false);
  return (
    <button type="button" className={`h-7 px-2.5 rounded text-[13px] inline-flex items-center gap-1 text-ink-600 hover:bg-ink-150 ${className}`}
      onClick={async () => { try { await navigator.clipboard.writeText(text); setDone(true); setTimeout(() => setDone(false), 1200); } catch { /* ignore */ } }}>
      {done ? <Check className="w-3.5 h-3.5 text-success-600" /> : <Copy className="w-3.5 h-3.5" />}{done ? '已复制' : label}
    </button>
  );
}

function ago(iso: string | null): string {
  if (!iso) return '从未';
  const t = new Date(iso).getTime();
  const s = (Date.now() - t) / 1000;
  if (s < 60) return '刚刚';
  if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
  const d = new Date(t);
  const today = new Date();
  if (d.toDateString() === today.toDateString()) return d.toTimeString().slice(0, 5);
  const y = new Date(today.getTime() - 86400000);
  if (d.toDateString() === y.toDateString()) return `昨天 ${d.toTimeString().slice(0, 5)}`;
  return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

const STATE: Record<string, { label: string; cls: string }> = {
  working: { label: '执行中', cls: 'text-brand-600' },
  submitted: { label: '排队', cls: 'text-ink-500' },
  completed: { label: '完成', cls: 'text-success-700' },
  failed: { label: '失败', cls: 'text-danger-700' },
  canceled: { label: '已取消', cls: 'text-ink-400' },
  rejected: { label: '已拒绝', cls: 'text-warning-700' },
};

function StateDot({ row }: { row: A2ATaskRow }) {
  const st = row.state === 'completed' && row.partial ? { label: '部分完成', cls: 'text-warning-700' } : (STATE[row.state] ?? { label: row.state, cls: 'text-ink-500' });
  const label = row.state === 'submitted' && row.queue_position != null ? `排队 #${row.queue_position}` : st.label;
  const tip = row.status_text || (row.partial ? '分析没有全部完成，已用完成的步骤给出结论' : '');
  return (
    <span title={tip} className={`inline-flex items-center gap-1.5 text-xs ${st.cls}`}>
      <span className={`w-1.5 h-1.5 rounded-full bg-current ${row.state === 'working' ? 'animate-pulse' : ''}`} />{label}
    </span>
  );
}

export default function A2ASettings({ onOpenConversation, onEnabledChange }: {
  onOpenConversation?: (id: number) => void; onEnabledChange?: (enabled: boolean) => void;
}) {
  const [st, setSt] = useState<Settings | null>(null);
  const [keys, setKeys] = useState<A2AKey[]>([]);
  const [users, setUsers] = useState<A2AUser[]>([]);
  const [tasks, setTasks] = useState<A2ATaskRow[]>([]);
  const [meId, setMeId] = useState<number | null>(null);
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);
  const [showNew, setShowNew] = useState(false);
  const [newName, setNewName] = useState('');
  const [newUser, setNewUser] = useState<number | ''>('');
  const [fresh, setFresh] = useState<{ key: string; name: string } | null>(null);
  const [openRecent, setOpenRecent] = useState(false);
  const [openAdv, setOpenAdv] = useState(false);
  const [publicUrl, setPublicUrl] = useState('');

  const loadAll = useCallback(async () => {
    try {
      const [s, k, u, t] = await Promise.all([api.a2aSettings(), api.a2aKeys(), api.a2aUsers(), api.a2aTasks(20)]);
      setSt(s); setKeys(k); setUsers(u); setTasks(t); setPublicUrl(s.public_url); onEnabledChange?.(s.enabled);
    } catch (e) { setErr((e as Error).message); }
  }, []);
  useEffect(() => { loadAll(); api.me().then((m) => setMeId(m.id)).catch(() => {}); }, [loadAll]);

  // 最近调用：展开且有未结束的任务时，每 5 秒刷新一次
  const active = tasks.some((t) => t.state === 'working' || t.state === 'submitted');
  useEffect(() => {
    if (!openRecent || !st?.enabled) return;
    const id = setInterval(() => { api.a2aTasks(20).then(setTasks).catch(() => {}); }, 5000);
    return () => clearInterval(id);
  }, [openRecent, st?.enabled]);

  const origin = typeof window !== 'undefined' ? window.location.origin : '';
  const base = (st?.public_url || origin).replace(/\/$/, '');
  const cardUrl = `${base}/.well-known/agent-card.json`;
  const looksLocal = !st?.public_url && /\/\/(127\.0\.0\.1|localhost)(:|\/|$)/.test(origin);

  const counts = useMemo(() => {
    const w = tasks.filter((t) => t.state === 'working').length;
    const q = tasks.filter((t) => t.state === 'submitted').length;
    return [`${tasks.length} 条`, w ? `${w} 条执行中` : '', q ? `${q} 条排队` : ''].filter(Boolean).join(' · ');
  }, [tasks]);

  async function save(p: Partial<Omit<Settings, 'detected_url'>>, confirmMsg?: string) {
    if (confirmMsg && !confirm(confirmMsg)) return;
    setBusy(true); setErr('');
    try {
      const r = await api.setA2ASettings(p);
      setSt(r); setPublicUrl(r.public_url); onEnabledChange?.(r.enabled);
      if (r.canceled_queued) api.a2aTasks(20).then(setTasks).catch(() => {});
    } catch (e) { setErr((e as Error).message); }
    finally { setBusy(false); }
  }

  function toggleMain(v: boolean) {
    if (v) { save({ enabled: true }); return; }
    const queued = tasks.filter((t) => t.state === 'submitted').length;
    save({ enabled: false }, `关闭后，外部智能体将无法访问本智能体。${queued ? `\n排队中的 ${queued} 个任务会被取消。` : ''}\n正在执行的任务会跑完。确定关闭？`);
  }

  async function createKey() {
    const u = users.find((x) => x.id === newUser);
    if (!newName.trim() || !u) { setErr('请填写名称并选择绑定的账号'); return; }
    if (!u.llm_ready && !confirm(`「${u.name || u.email}」还没有配置大模型，对方调用时会失败。仍然生成？`)) return;
    setBusy(true); setErr('');
    try {
      const r = await api.createA2AKey(newName.trim(), u.id);
      setFresh({ key: r.key, name: r.name });
      setShowNew(false); setNewName(''); setNewUser('');
      setKeys(await api.a2aKeys());
    } catch (e) { setErr((e as Error).message); }
    finally { setBusy(false); }
  }

  async function revoke(k: A2AKey) {
    if (!confirm(`吊销钥匙「${k.name}」？使用这把钥匙的智能体将立即无法调用。`)) return;
    try { await api.revokeA2AKey(k.id); setKeys(await api.a2aKeys()); } catch (e) { setErr((e as Error).message); }
  }

  if (!st) return err ? <div className="mt-5 text-sm text-danger-700">{err}</div> : null;
  const sec = 'px-5 py-4 border-t border-ink-150';

  return (
    <div className="bg-white rounded-md border border-ink-200 mt-5">
      {/* header */}
      <div className="px-5 py-4 flex items-start gap-4">
        <div className="flex-1 min-w-0">
          <h3 className="font-medium flex items-center gap-2">A2A 对外访问 <span className="text-[11px] px-1.5 rounded bg-ink-100 text-ink-600 font-medium">管理员</span></h3>
          <p className="mt-1 text-[13px] leading-relaxed text-ink-600">开启后，其他智能体（我们自己的或客户的）可以通过 A2A 协议调用本智能体：提交数据和问题，拿回结论、图表和结果表。</p>
        </div>
        <label className="flex items-center gap-2 text-[13px] text-ink-600 shrink-0 cursor-pointer select-none">
          {st.enabled ? '已开启' : '已关闭'}<Switch on={st.enabled} onChange={toggleMain} disabled={busy} />
        </label>
      </div>
      {!st.enabled && (
        <p className="mx-5 mb-4 -mt-1 pl-2.5 border-l-2 border-ink-200 text-xs leading-relaxed text-ink-500">
          关闭时，名片地址和调用地址都返回 404，外部看不到这个智能体。关闭那一刻正在执行的任务会跑完，排队中的任务取消并告知调用方。已发放的钥匙保留，重新开启后继续有效。
        </p>
      )}
      {err && <div className="mx-5 mb-3 text-xs text-danger-700 flex items-center gap-1.5"><AlertTriangle className="w-3.5 h-3.5" />{err}</div>}

      {st.enabled && (<>
        {/* address */}
        <div className={sec}>
          <div className="flex items-center justify-between mb-1.5">
            <span className="text-xs text-ink-500">接入地址（名片）</span>
            <span className="text-xs text-hint">把它和一把钥匙发给对方即可接入</span>
          </div>
          <div className="flex items-center h-[34px] rounded bg-ink-100 pl-2.5 pr-1 gap-2">
            <code className="flex-1 min-w-0 font-mono text-[13px] text-ink-800 truncate">{cardUrl}</code>
            <CopyBtn text={cardUrl} />
            <a href="/a2a-console" target="_blank" rel="noreferrer"
              className="h-7 px-2.5 rounded text-[13px] inline-flex items-center text-brand-600 hover:bg-ink-150 whitespace-nowrap">打开调试台</a>
          </div>
          <div className="flex gap-1.5 mt-2 flex-wrap">
            {['A2A 1.0', 'A2A 0.3', 'JSON-RPC', '流式'].map((x) => <span key={x} className="font-mono text-xs text-ink-600 px-1.5 rounded ring-1 ring-ink-200">{x}</span>)}
          </div>
          {looksLocal && <Hint className="mt-2">当前是本机地址，其他机器上的智能体访问不到。部署后在「高级设置」里填写对外地址。</Hint>}
        </div>

        {/* keys */}
        <div className={sec}>
          <div className="flex items-center justify-between mb-1.5 gap-3">
            <span className="text-xs text-ink-500 truncate">钥匙 · 每把绑定一个账号，调用时用这个账号的数据和大模型</span>
            <button type="button" onClick={() => { setShowNew(true); setFresh(null); }}
              className="h-7 px-2.5 rounded text-[13px] inline-flex items-center gap-1 ring-1 ring-ink-300 text-ink-800 hover:bg-ink-50 shrink-0">
              <Plus className="w-3.5 h-3.5" />新建钥匙
            </button>
          </div>
          {showNew && (
            <div className="grid grid-cols-[1fr_1fr_auto_auto] gap-2 items-center mt-2.5">
              <input value={newName} onChange={(e) => setNewName(e.target.value)} placeholder="名称，例如：客户工作流平台"
                className="h-[30px] min-w-0 border border-ink-300 rounded px-2 text-[13px] focus:outline-none focus:border-brand-500" />
              <select value={newUser} onChange={(e) => setNewUser(e.target.value ? Number(e.target.value) : '')}
                className="h-[30px] min-w-0 border border-ink-300 rounded px-1.5 text-[13px] bg-white">
                <option value="">选择绑定的账号</option>
                {users.map((u) => <option key={u.id} value={u.id}>{u.name || u.email}（{u.email}）· {u.llm_ready ? '大模型已配置' : '未配置大模型'}</option>)}
              </select>
              <button type="button" disabled={busy} onClick={createKey} className="h-7 px-3 rounded text-[13px] bg-brand-600 text-white hover:bg-brand-700 disabled:opacity-50">生成</button>
              <button type="button" onClick={() => setShowNew(false)} className="h-7 px-2.5 rounded text-[13px] text-ink-600 hover:bg-ink-150">取消</button>
            </div>
          )}
          {fresh && (
            <div className="mt-3 rounded bg-warning-50 px-3 py-2.5">
              <div className="flex items-center gap-2">
                <code className="flex-1 min-w-0 font-mono text-[13px] text-ink-900 truncate" title={fresh.key}>{fresh.key}</code>
                <CopyBtn text={fresh.key} className="ring-1 ring-ink-300 bg-white" />
              </div>
              <p className="mt-1.5 text-xs leading-relaxed text-warning-700">「{fresh.name}」的完整钥匙只显示这一次，关掉后无法再查看。丢了就吊销，再新建一把。</p>
            </div>
          )}
          {keys.length === 0 ? (
            <p className="mt-3 text-[13px] text-ink-500">还没有钥匙。新建一把发给对方，对方才能调用。</p>
          ) : (
            <table className="w-full mt-2.5 text-[13px] table-fixed border-collapse">
              <colgroup><col className="w-[30%]" /><col className="w-[24%]" /><col className="w-[16%]" /><col className="w-[18%]" /><col className="w-[12%]" /></colgroup>
              <thead><tr className="text-left text-xs text-ink-400">
                <th className="font-normal pb-1.5 border-b border-ink-150">名称</th><th className="font-normal pb-1.5 border-b border-ink-150">绑定账号</th>
                <th className="font-normal pb-1.5 border-b border-ink-150">钥匙</th><th className="font-normal pb-1.5 border-b border-ink-150">最近使用</th><th className="border-b border-ink-150" />
              </tr></thead>
              <tbody>
                {keys.map((k) => (
                  <tr key={k.id} className={`border-b border-ink-150 last:border-0 ${k.revoked ? 'text-ink-400' : 'text-ink-700'}`}>
                    <td className={`py-2 pr-2 truncate ${k.revoked ? 'line-through' : ''}`} title={k.name}>{k.name}</td>
                    <td className="py-2 pr-2 truncate" title={k.user_email}>{k.user}</td>
                    <td className="py-2 pr-2 font-mono text-xs text-ink-500 truncate">{k.prefix}…</td>
                    <td className="py-2 pr-2 truncate">{ago(k.last_used_at)}</td>
                    <td className="py-2 text-right">
                      {k.revoked ? <span className="text-xs">已吊销</span>
                        : <button type="button" onClick={() => revoke(k)} className="h-7 px-2 rounded text-[13px] text-danger-700 hover:bg-danger-50">吊销</button>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>

        {/* recent calls */}
        <div className={sec}>
          <button type="button" onClick={() => { setOpenRecent((v) => !v); if (!openRecent) api.a2aTasks(20).then(setTasks).catch(() => {}); }}
            className="flex items-center gap-2 select-none w-full text-left">
            <ChevronRight className={`w-3.5 h-3.5 text-ink-400 transition-transform ${openRecent ? 'rotate-90' : ''}`} />
            <span className="text-sm font-medium">最近调用</span>
            <span className="text-xs text-ink-500">{tasks.length ? counts : '暂无'}</span>
            {active && <span className="w-1.5 h-1.5 rounded-full bg-brand-600 animate-pulse" />}
          </button>
          {openRecent && (
            <div className="mt-3">
              {tasks.length === 0 ? <p className="text-[13px] text-ink-500">还没有外部智能体调用过。</p> : (
                <div className="max-h-[236px] overflow-auto">
                  <table className="w-full text-[13px] table-fixed border-collapse">
                    <colgroup><col className="w-[13%]" /><col className="w-[18%]" /><col className="w-[31%]" /><col className="w-[14%]" /><col className="w-[9%]" /><col className="w-[15%]" /></colgroup>
                    <thead className="sticky top-0 bg-white"><tr className="text-left text-xs text-ink-400">
                      {['时间', '来源', '问题', '状态', '耗时', '会话'].map((h, i) => <th key={i} className="font-normal pb-1.5 border-b border-ink-150">{h}</th>)}
                    </tr></thead>
                    <tbody>
                      {tasks.map((t) => (
                        <tr key={t.id} className="border-b border-ink-150 last:border-0 text-ink-700">
                          <td className="py-2 pr-2 font-mono text-xs text-ink-500">{ago(t.created_at)}</td>
                          <td className="py-2 pr-2 truncate" title={t.key}>{t.key || '—'}</td>
                          <td className="py-2 pr-2 truncate text-ink-800" title={t.text}>{t.text || '（只有文件）'}</td>
                          <td className="py-2 pr-2"><StateDot row={t} /></td>
                          <td className="py-2 pr-2 font-mono text-xs text-ink-500">{t.duration_s != null ? `${t.duration_s}s` : '—'}</td>
                          <td className="py-2 truncate">
                            {t.owner_id === meId && onOpenConversation
                              ? <button type="button" onClick={() => onOpenConversation(t.conversation_id)} className="text-xs text-brand-600 hover:underline">打开</button>
                              : <span className="text-xs text-ink-500" title={`会话在「${t.owner}」的账号下，用该账号登录可查看`}>{t.owner || '—'}</span>}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              <Hint className="mt-2">每个调用都是绑定账号里的一个普通会话（「会话」列显示所属账号），用该账号登录能看到完整过程，也能停止正在执行的任务。</Hint>
            </div>
          )}
        </div>

        {/* advanced */}
        <div className={sec}>
          <button type="button" onClick={() => setOpenAdv((v) => !v)} className="flex items-center gap-2 select-none w-full text-left">
            <ChevronRight className={`w-3.5 h-3.5 text-ink-400 transition-transform ${openAdv ? 'rotate-90' : ''}`} />
            <span className="text-sm font-medium">高级设置</span>
            <span className="text-xs text-ink-500">
              {st.public_url ? '已填写对外地址' : '对外地址自动识别'} · {st.allow_private_urls ? '允许内网链接' : '不允许内网链接'}{st.show_thought ? ' · 推送思考过程' : ''}
            </span>
          </button>
          {openAdv && (
            <div className="mt-3 flex flex-col gap-4">
              <div>
                <div className="text-[13px] text-ink-800">对外地址</div>
                <Hint>放在反向代理或网关后面时填写。留空则按访问地址自动识别，当前识别为 <code className="font-mono">{origin}</code></Hint>
                <div className="flex gap-2 mt-1.5">
                  <input value={publicUrl} onChange={(e) => setPublicUrl(e.target.value)} placeholder="https://cortex.example.com"
                    className="flex-1 min-w-0 h-[30px] border border-ink-300 rounded px-2 font-mono text-[13px] focus:outline-none focus:border-brand-500" />
                  <button type="button" disabled={busy || publicUrl.trim() === st.public_url} onClick={() => save({ public_url: publicUrl.trim() })}
                    className="h-[30px] px-3 rounded text-[13px] bg-brand-600 text-white hover:bg-brand-700 disabled:opacity-40">保存</button>
                </div>
              </div>
              <div className="flex gap-4 items-start">
                <div className="flex-1"><div className="text-[13px] text-ink-800">允许内网文件链接</div>
                  <Hint>对方用链接传文件时，默认拒绝指向内网地址的链接，防止被当作跳板访问内网。调用方也在内网时再打开。</Hint></div>
                <Switch small on={st.allow_private_urls} onChange={(v) => save({ allow_private_urls: v })} disabled={busy} />
              </div>
              <div className="flex gap-4 items-start">
                <div className="flex-1"><div className="text-[13px] text-ink-800">向调用方推送思考过程</div>
                  <Hint>默认只推进度和结论。联调排查时可以打开。</Hint></div>
                <Switch small on={st.show_thought} onChange={(v) => save({ show_thought: v })} disabled={busy} />
              </div>
            </div>
          )}
        </div>
      </>)}
    </div>
  );
}
