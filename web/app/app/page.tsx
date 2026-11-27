'use client';

import { useEffect, useRef, useState } from 'react';
import Sidebar from '@/components/Sidebar';
import ChatView from '@/components/ChatView';
import DatasetsView from '@/components/DatasetsView';
import AlgorithmsView, { TemplatesView, type FocusAlgo } from '@/components/AlgorithmsView';
import SettingsView from '@/components/SettingsView';
import SkillsView from '@/components/SkillsView';
import AboutView from '@/components/AboutView';
import FeedbackButton from '@/components/FeedbackButton';
import FeedbackInbox from '@/components/FeedbackInbox';

type View = 'chat' | 'datasets' | 'algorithms' | 'templates' | 'skills' | 'feedback' | 'settings' | 'about';

export default function WorkspacePage() {
  const [view, setView] = useState<View>('chat');
  // Views with in-progress work (算法共创 conversation + code, a skill's AI
  // adjustments) stay MOUNTED once opened — switching tabs only hides them, so
  // nothing is lost and an in-flight AI edit keeps streaming. Like ChatView.
  const [opened, setOpened] = useState<Set<View>>(() => new Set<View>(['chat']));
  useEffect(() => { setOpened((s) => (s.has(view) ? s : new Set(s).add(view))); }, [view]);
  // a shared link like …/app#settings/a2a opens straight on that settings tab
  useEffect(() => {
    const h = window.location.hash;
    if (!h.startsWith('#settings')) return;
    const m = /^#settings\/(\w+)/.exec(h);
    if (m) { try { localStorage.setItem('rlab.settingsTab', m[1]); } catch { /* storage blocked */ } }
    setView('settings');
  }, []);
  // leaving 设置 → drop its #settings/<tab> from the address bar
  const prevView = useRef(view);
  useEffect(() => {
    if (prevView.current === 'settings' && view !== 'settings' && window.location.hash.startsWith('#settings')) {
      try { window.history.replaceState(null, '', `${window.location.pathname}${window.location.search}`); } catch { /* ignore */ }
    }
    prevView.current = view;
  }, [view]);
  const [activeConv, setActiveConv] = useState<number | null>(null);
  const [convVer, setConvVer] = useState(0);
  // A suggestion clicked in the datasets view that should be asked in chat:
  // jump to the chat tab and let ChatView pick it up (nonce makes repeat clicks
  // of the same prompt re-fire).
  const [pendingAsk, setPendingAsk] = useState<{ prompt: string; datasetId: number; nonce: number } | null>(null);
  // "查看完整表格" from chat's data preview → open the datasets tab on that dataset.
  const [focusDataset, setFocusDataset] = useState<{ id: number; nonce: number } | null>(null);
  // The dataset currently open in the datasets view — recorded as context when a
  // feedback note is dropped there.
  const [activeDataset, setActiveDataset] = useState<number | null>(null);
  // Bumped whenever the datasets view adds or deletes datasets. ChatView stays
  // mounted while hidden, so it needs an explicit nudge to re-read the list —
  // otherwise its top-right picker still offers datasets that were just deleted.
  const [dsVer, setDsVer] = useState(0);
  // "在编辑器中打开" on an AI-built tool in chat → 算法库 with its code editor open.
  const [focusAlgo, setFocusAlgo] = useState<FocusAlgo | null>(null);
  const [focusTpl, setFocusTpl] = useState<{ id: number; nonce: number } | null>(null);
  // 「在对话中使用」 from the library: prefill (not send) the chat box.
  const [pendingFill, setPendingFill] = useState<{ text: string; datasetId: number | null; nonce: number } | null>(null);

  // "回到现场" from the feedback inbox: reconstruct the in-app location from a
  // note's structured context (this is a SPA — the saved URL is always /app, so
  // we navigate by view + dataset/conversation, not by href).
  const jumpTo = (t: { view?: string; datasetId?: number | null; conversationId?: number | null }) => {
    if (t.datasetId != null) { setFocusDataset({ id: t.datasetId, nonce: Date.now() }); setView('datasets'); return; }
    if (t.conversationId != null) { setActiveConv(t.conversationId); setView('chat'); return; }
    if (t.view) setView(t.view as View);
  };

  return (
    <div className="flex h-screen">
      <Sidebar
        key={convVer}
        activeView={view}
        onChangeView={setView}
        activeConv={activeConv}
        onSelectConv={(id) => { setActiveConv(id); setView('chat'); }}
        onNewConv={() => { setActiveConv(null); setView('chat'); }}
        onConvDeleted={(id) => { if (activeConv === id) setActiveConv(null); }}
      />
      <main className="flex-1 min-w-0">
        {/* ChatView stays MOUNTED when you switch tabs (just hidden) so an
            in-flight conversation keeps streaming instead of being torn down
            and reloaded from the DB. */}
        <div className={`h-full ${view === 'chat' ? '' : 'hidden'}`}>
          <ChatView
            conversationId={activeConv}
            onConversationCreated={(id) => { setActiveConv(id); setConvVer((v) => v + 1); }}
            pendingAsk={pendingAsk}
            onGoSettings={() => setView('settings')}
            onViewDataset={(id) => { setFocusDataset({ id, nonce: Date.now() }); setView('datasets'); }}
            onOpenAlgorithm={(slug) => { setFocusAlgo({ slug, nonce: Date.now(), editor: true }); setView('algorithms'); }}
            onOpenInLibrary={(f) => { setFocusAlgo({ ...f, nonce: Date.now() }); setView('algorithms'); }}
            pendingFill={pendingFill}
            active={view === 'chat'}
            datasetsVersion={dsVer}
          />
        </div>
        {view === 'datasets' && (
          <DatasetsView
            onAsk={(prompt, datasetId) => {
              setActiveConv(null);  // start a fresh conversation for the suggestion
              setPendingAsk({ prompt, datasetId, nonce: Date.now() });
              setView('chat');
            }}
            onUseInChat={(datasetId) => { setActiveConv(null); setPendingFill({ text: '', datasetId, nonce: Date.now() }); setView('chat'); }}
            onGoSettings={() => setView('settings')}
            focusDataset={focusDataset}
            onBackToChat={() => setView('chat')}
            onActiveDataset={setActiveDataset}
            onDatasetsChanged={() => setDsVer((v) => v + 1)}
            onOpenConversation={(id) => { setActiveConv(id); setView('chat'); }}
            onOpenTemplate={(id) => { setFocusTpl({ id, nonce: Date.now() }); setView('templates'); }}
          />
        )}
        {opened.has('algorithms') && (
          <div className={`h-full ${view === 'algorithms' ? '' : 'hidden'}`}><AlgorithmsView focusAlgo={focusAlgo} active={view === 'algorithms'}
            onUseInChat={(text, datasetId) => { setPendingFill({ text, datasetId, nonce: Date.now() }); setView('chat'); }} /></div>
        )}
        {view === 'templates' && <TemplatesView focusTemplate={focusTpl} onRunInChat={(cid) => { setActiveConv(cid); setConvVer((v) => v + 1); setView('chat'); }} />}
        {opened.has('skills') && (
          <div className={`h-full ${view === 'skills' ? '' : 'hidden'}`}><SkillsView /></div>
        )}
        {view === 'feedback' && <FeedbackInbox onJump={jumpTo} />}
        {view === 'settings' && <SettingsView onOpenConversation={(id) => { setActiveConv(id); setView('chat'); }} />}
        {view === 'about' && <AboutView />}
      </main>
      <FeedbackButton view={view} conversationId={activeConv} datasetId={view === 'datasets' ? activeDataset : null} />
    </div>
  );
}
