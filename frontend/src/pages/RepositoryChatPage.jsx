import React, { useState, useRef, useEffect, useCallback } from 'react';
import { useParams, useOutletContext, useSearchParams } from 'react-router-dom';
import { useMutation } from '@tanstack/react-query';
import { chatApi } from '../api/chat';
import Header from '../components/common/Header';
import {
  Send,
  ShieldCheck,
  ShieldAlert,
  RotateCcw,
  Sparkles,
  FileCode,
  ChevronDown,
  ChevronUp,
  Loader2,
  MessageSquare,
  Plus,
  Trash2,
  Brain,
  History,
  PanelLeftClose,
  PanelLeftOpen,
} from 'lucide-react';
import PrathikshaAvatar from '../components/prathiksha/PrathikshaAvatar';
import { FormattedText } from '../components/prathiksha/ChatMessage';

const QUICK_PROMPTS = [
  'List all PRs and affected files with cited code',
  'Summarize this codebase architecture and files',
  'Which functions or API routes have the highest impact?',
  'Find tests covering core modules',
];

export default function RepositoryChatPage() {
  const { repoId } = useParams();
  const outletCtx = useOutletContext();
  const [searchParams, setSearchParams] = useSearchParams();
  const decodedRepo = decodeURIComponent(repoId || 'org/shop-repo');
  const [owner, repo] = decodedRepo.includes('/') ? decodedRepo.split('/') : ['org', decodedRepo];

  const makeWelcomeMessage = useCallback(
    (text) => ({
      role: 'assistant',
      content:
        text ||
        `Hello! I am your conversational repository impact assistant. Ask me anything about ${decodedRepo}'s architecture, callers, callee functions, Pull Requests, affected files, or tests.`,
      retrieval_evidence: [],
      is_verified: true,
    }),
    [decodedRepo]
  );

  const [conversationId, setConversationId] = useState(null);
  const [messages, setMessages] = useState([makeWelcomeMessage()]);
  const [inputQuery, setInputQuery] = useState('');
  const [expandedEvidenceIdx, setExpandedEvidenceIdx] = useState(null);

  // ChatGPT-style sidebar & multi-tier memory state
  const [showSidebar, setShowSidebar] = useState(true);
  const [savedChats, setSavedChats] = useState([]);
  const [persistentMemories, setPersistentMemories] = useState([]);
  const [newMemoryFact, setNewMemoryFact] = useState('');
  const [rollingSummary, setRollingSummary] = useState('');
  const [showSummaryBanner, setShowSummaryBanner] = useState(false);
  const [showMemoryPanel, setShowMemoryPanel] = useState(false);
  const [memoryStats, setMemoryStats] = useState({
    short_term_count: 0,
    short_term_limit: 20,
    total_messages: 0,
    has_summary: false,
    persistent_count: 0,
  });

  const messagesEndRef = useRef(null);
  const initialQuerySentRef = useRef(null);

  const refreshSidebarData = useCallback(async () => {
    try {
      if (typeof chatApi.listChats === 'function') {
        const chatsRes = await chatApi.listChats(owner, repo);
        setSavedChats(chatsRes?.chats || []);
      }
      if (typeof chatApi.getMemory === 'function') {
        const memRes = await chatApi.getMemory(owner, repo);
        const mems = memRes?.memories || [];
        setPersistentMemories(mems);
        setMemoryStats((prev) => ({ ...prev, persistent_count: mems.length }));
      }
    } catch (err) {
      console.warn('Could not load chat history/memory:', err);
    }
  }, [owner, repo]);

  useEffect(() => {
    refreshSidebarData();
  }, [refreshSidebarData]);

  const scrollToBottom = () => {
    if (typeof messagesEndRef.current?.scrollIntoView === 'function') {
      messagesEndRef.current.scrollIntoView({ behavior: 'smooth' });
    }
  };

  useEffect(() => {
    scrollToBottom();
  }, [messages]);

  const chatMutation = useMutation({
    mutationFn: (queryText) =>
      chatApi.ask(owner, repo, {
        query: queryText,
        conversation_id: conversationId,
      }),
    onSuccess: (data) => {
      if (data.conversation_id) {
        setConversationId(data.conversation_id);
      }
      if (data.rolling_summary !== undefined) {
        setRollingSummary(data.rolling_summary || '');
      }
      if (data.memory_stats) {
        setMemoryStats(data.memory_stats);
      }
      setMessages((prev) => [
        ...prev,
        {
          role: 'assistant',
          content: data.answer,
          is_verified: data.is_verified,
          retrieval_evidence: data.retrieval_evidence || [],
          identified_entities: data.identified_entities || [],
        },
      ]);
      refreshSidebarData();
    },
    onError: (err) => {
      setMessages((prev) => [
        ...prev,
        {
          role: 'assistant',
          content: `Error generating repository response: ${err.message}`,
          is_verified: false,
          isError: true,
        },
      ]);
    },
  });

  const handleSendMessage = (e) => {
    e?.preventDefault();
    if (!inputQuery.trim() || chatMutation.isPending) return;

    const query = inputQuery.trim();
    setInputQuery('');
    setMessages((prev) => [...prev, { role: 'user', content: query }]);
    chatMutation.mutate(query);
  };

  const triggerPrompt = (queryText) => {
    if (!queryText.trim() || chatMutation.isPending) return;
    setMessages((prev) => [...prev, { role: 'user', content: queryText }]);
    chatMutation.mutate(queryText);
  };

  useEffect(() => {
    const qParam = searchParams.get('q');
    if (qParam && initialQuerySentRef.current !== qParam) {
      initialQuerySentRef.current = qParam;
      setSearchParams({}, { replace: true });
      triggerPrompt(qParam);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams]);

  const handleNewConversation = () => {
    setConversationId(null);
    setRollingSummary('');
    setShowSummaryBanner(false);
    setMemoryStats((prev) => ({
      ...prev,
      short_term_count: 0,
      total_messages: 0,
      has_summary: false,
    }));
    setMessages([
      makeWelcomeMessage(
        `Started a new conversation session for ${decodedRepo}. Short-term context has been reset (persistent memory stays active).`
      ),
    ]);
  };

  const handleSelectConversation = async (cid) => {
    if (!cid || typeof chatApi.getHistory !== 'function') return;
    try {
      const data = await chatApi.getHistory(owner, repo, cid);
      setConversationId(cid);
      const loadedMsgs = (data?.messages || []).map((m) => ({
        role: m.role,
        content: m.content,
        is_verified: true,
        retrieval_evidence: [],
      }));
      setMessages(loadedMsgs.length > 0 ? loadedMsgs : [makeWelcomeMessage()]);
      setRollingSummary(data?.rolling_summary || '');
      if (data?.memory_stats) {
        setMemoryStats(data.memory_stats);
      }
    } catch (err) {
      console.error('Failed to load conversation:', err);
    }
  };

  const handleDeleteConversation = async (e, cid) => {
    e.stopPropagation();
    if (typeof chatApi.deleteChat !== 'function') return;
    try {
      await chatApi.deleteChat(owner, repo, cid);
      if (conversationId === cid) {
        handleNewConversation();
      }
      refreshSidebarData();
    } catch (err) {
      console.error('Failed to delete conversation:', err);
    }
  };

  const handleAddMemory = async (e) => {
    e?.preventDefault();
    if (!newMemoryFact.trim() || typeof chatApi.addMemory !== 'function') return;
    try {
      const res = await chatApi.addMemory(owner, repo, newMemoryFact.trim());
      setPersistentMemories(res?.memories || []);
      setMemoryStats((prev) => ({ ...prev, persistent_count: (res?.memories || []).length }));
      setNewMemoryFact('');
    } catch (err) {
      console.error('Failed to add memory:', err);
    }
  };

  const handleDeleteMemory = async (idx) => {
    if (typeof chatApi.deleteMemory !== 'function') return;
    try {
      const res = await chatApi.deleteMemory(owner, repo, idx);
      setPersistentMemories(res?.memories || []);
      setMemoryStats((prev) => ({ ...prev, persistent_count: (res?.memories || []).length }));
    } catch (err) {
      console.error('Failed to remove memory:', err);
    }
  };

  return (
    <div className="flex-1 flex flex-col min-w-0 h-screen overflow-hidden bg-[#F5FAFA]">
      <Header
        title="Ask Prathiksha — AI Intelligence Chat"
        subtitle={decodedRepo}
        breadcrumbs={['Repositories', decodedRepo, 'Ask Prathiksha']}
        onMenuToggle={outletCtx?.openMobileSidebar}
      />

      <div className="flex-1 flex min-h-0 overflow-hidden">
        {/* ChatGPT-style Left History & Persistent Memory Panel */}
        {showSidebar && (
          <aside className="hidden md:flex w-64 border-r border-[#E1ECEE] bg-white flex-col shrink-0 overflow-hidden">
            <div className="p-3 border-b border-[#E1ECEE]">
              <button
                onClick={handleNewConversation}
                className="w-full flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg bg-[#16B89A] hover:bg-[#087F70] text-white text-xs font-semibold shadow-sm transition-all cursor-pointer"
              >
                <Plus className="w-3.5 h-3.5" />
                <span>New Chat</span>
              </button>
            </div>

            {/* Saved Conversations */}
            <div className="flex-1 overflow-y-auto p-2.5 space-y-1">
              <div className="px-2 py-1 text-[10px] font-mono uppercase tracking-wider text-[#6B818B] font-bold flex items-center gap-1.5">
                <History className="w-3 h-3 text-[#16B89A]" />
                <span>Recent Chats ({savedChats.length})</span>
              </div>

              {savedChats.length > 0 ? (
                savedChats.map((chat) => {
                  const active = chat.conversation_id === conversationId;
                  return (
                    <div
                      key={chat.conversation_id}
                      onClick={() => handleSelectConversation(chat.conversation_id)}
                      className={`group flex items-center justify-between gap-1.5 px-2.5 py-2 rounded-lg text-xs cursor-pointer transition-colors ${
                        active
                          ? 'bg-[#DDF7EF] text-[#087F70] font-semibold border border-[#16B89A]/30'
                          : 'text-[#172B35] hover:bg-[#F5FAFA]'
                      }`}
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        <MessageSquare className="w-3.5 h-3.5 shrink-0 text-[#6B818B]" />
                        <div className="min-w-0">
                          <div className="truncate">{chat.title}</div>
                          <div className="text-[9px] font-mono text-[#6B818B]">
                            {chat.message_count} msgs {chat.has_summary ? '• summarized' : ''}
                          </div>
                        </div>
                      </div>
                      <button
                        onClick={(e) => handleDeleteConversation(e, chat.conversation_id)}
                        title="Delete chat"
                        className="opacity-0 group-hover:opacity-100 p-1 rounded text-[#6B818B] hover:text-rose-600 transition-opacity"
                      >
                        <Trash2 className="w-3 h-3" />
                      </button>
                    </div>
                  );
                })
              ) : (
                <div className="px-2 py-4 text-[11px] text-[#6B818B] font-mono italic">
                  No saved chats yet.
                </div>
              )}
            </div>

            {/* Persistent Memory Section */}
            <div className="border-t border-[#E1ECEE] p-3 bg-[#F5FAFA]/70 space-y-2 max-h-64 overflow-y-auto">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-mono uppercase tracking-wider text-[#087F70] font-bold flex items-center gap-1.5">
                  <Brain className="w-3.5 h-3.5 text-[#16B89A]" />
                  <span>Persistent Memory ({persistentMemories.length})</span>
                </span>
              </div>

              <form onSubmit={handleAddMemory} className="flex items-center gap-1">
                <input
                  type="text"
                  placeholder="Remember across chats..."
                  value={newMemoryFact}
                  onChange={(e) => setNewMemoryFact(e.target.value)}
                  className="flex-1 min-w-0 px-2 py-1 rounded bg-white border border-[#E1ECEE] text-[11px] text-[#172B35] placeholder-[#6B818B] focus:outline-none focus:border-[#16B89A]"
                />
                <button
                  type="submit"
                  className="px-2 py-1 rounded bg-[#16B89A] hover:bg-[#087F70] text-white text-[10px] font-semibold cursor-pointer"
                >
                  Save
                </button>
              </form>

              {persistentMemories.length > 0 && (
                <div className="space-y-1">
                  {persistentMemories.map((fact, idx) => (
                    <div
                      key={idx}
                      className="flex items-start justify-between gap-1.5 p-1.5 rounded bg-white border border-[#E1ECEE] text-[10px] text-[#172B35]"
                    >
                      <span className="leading-snug break-words">{fact}</span>
                      <button
                        onClick={() => handleDeleteMemory(idx)}
                        className="text-[#6B818B] hover:text-rose-600 shrink-0"
                        title="Forget"
                      >
                        <Trash2 className="w-3 h-3" />
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </aside>
        )}

        {/* Main Conversation Workspace */}
        <div className="flex-1 flex flex-col justify-between max-w-4xl w-full mx-auto p-4 sm:p-5 overflow-hidden">
          {/* Chat Actions & Multi-Tier Memory Status Bar */}
          <div className="flex flex-wrap items-center justify-between gap-2 pb-2.5 border-b border-[#E1ECEE] text-xs font-mono text-[#6B818B]">
            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={() => setShowSidebar((s) => !s)}
                className="hidden md:inline-flex items-center gap-1 px-2 py-1 rounded-lg bg-white border border-[#E1ECEE] text-[#172B35] hover:border-[#16B89A] cursor-pointer"
                title="Toggle chat history sidebar"
              >
                {showSidebar ? <PanelLeftClose className="w-3.5 h-3.5" /> : <PanelLeftOpen className="w-3.5 h-3.5" />}
              </button>

              <div className="flex items-center gap-1.5">
                <Sparkles className="w-3.5 h-3.5 text-[#16B89A]" />
                <span className="hidden sm:inline">Hybrid Graph RAG</span>
              </div>

              {/* Memory Telemetry Pills */}
              <span
                className="px-2 py-0.5 rounded-full bg-white border border-[#E1ECEE] text-[10px] text-[#172B35]"
                title="Recent verbatim messages kept in short-term memory"
              >
                Short-Term: {memoryStats.short_term_count}/{memoryStats.short_term_limit}
              </span>

              <button
                type="button"
                onClick={() => rollingSummary && setShowSummaryBanner((v) => !v)}
                className={`px-2 py-0.5 rounded-full border text-[10px] transition-colors ${
                  rollingSummary
                    ? 'bg-[#DDF7EF] border-[#16B89A]/40 text-[#087F70] font-semibold cursor-pointer'
                    : 'bg-white border-[#E1ECEE] text-[#6B818B]'
                }`}
                title="Auto-summarizes older messages after 20 messages"
              >
                {rollingSummary ? 'Summary: Active (View)' : 'Summary: Auto >20 msgs'}
              </button>

              <button
                type="button"
                onClick={() => setShowMemoryPanel((v) => !v)}
                className="px-2 py-0.5 rounded-full bg-[#E2F4FC] border border-[#55BDEB]/40 text-[10px] text-[#258FC7] font-semibold cursor-pointer"
                title="Cross-session persistent repository memory"
              >
                Memory: {persistentMemories.length} saved
              </button>
            </div>

            <button
              onClick={handleNewConversation}
              className="flex items-center gap-1 px-2.5 py-1 rounded-lg bg-white border border-[#E1ECEE] text-[#087F70] hover:border-[#16B89A] shadow-sm transition-colors cursor-pointer"
            >
              <RotateCcw className="w-3 h-3" />
              <span>New Chat</span>
            </button>
          </div>

          {/* Expandable Rolling Context Summary Banner */}
          {showSummaryBanner && rollingSummary && (
            <div className="mt-2.5 p-3 rounded-xl bg-[#DDF7EF]/50 border border-[#16B89A]/40 text-xs space-y-1">
              <div className="font-mono text-[10px] font-bold uppercase text-[#087F70] flex items-center justify-between">
                <span>Compressed Earlier Context Summary ({memoryStats.summarized_messages} older messages)</span>
                <button onClick={() => setShowSummaryBanner(false)} className="underline cursor-pointer">
                  Hide
                </button>
              </div>
              <div className="text-[11px] text-[#172B35] whitespace-pre-wrap leading-relaxed font-mono">
                {rollingSummary}
              </div>
            </div>
          )}

          {/* Mobile / Quick Persistent Memory Drawer */}
          {showMemoryPanel && (
            <div className="mt-2.5 p-3 rounded-xl bg-white border border-[#55BDEB]/40 text-xs space-y-2 shadow-sm">
              <div className="font-mono text-[10px] font-bold uppercase text-[#258FC7] flex items-center justify-between">
                <span>Persistent Repository Memory (Active Across All Chats)</span>
                <button onClick={() => setShowMemoryPanel(false)} className="underline cursor-pointer">
                  Close
                </button>
              </div>
              <form onSubmit={handleAddMemory} className="flex items-center gap-2">
                <input
                  type="text"
                  placeholder="Add a persistent fact or preference (or type 'remember: ...' in chat)"
                  value={newMemoryFact}
                  onChange={(e) => setNewMemoryFact(e.target.value)}
                  className="flex-1 px-2.5 py-1.5 rounded-lg bg-[#F5FAFA] border border-[#E1ECEE] text-xs text-[#172B35]"
                />
                <button
                  type="submit"
                  className="px-3 py-1.5 rounded-lg bg-[#16B89A] text-white text-xs font-semibold cursor-pointer"
                >
                  Save
                </button>
              </form>
              {persistentMemories.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {persistentMemories.map((fact, idx) => (
                    <span
                      key={idx}
                      className="inline-flex items-center gap-1.5 px-2 py-1 rounded-md bg-[#F5FAFA] border border-[#E1ECEE] text-[11px]"
                    >
                      <span>{fact}</span>
                      <button onClick={() => handleDeleteMemory(idx)} className="text-[#6B818B] hover:text-rose-600">
                        ×
                      </button>
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* Message Thread */}
          <div className="flex-1 overflow-y-auto py-4 space-y-4">
            {messages.map((msg, idx) => (
              <div
                key={idx}
                className={`flex gap-2.5 sm:gap-3.5 ${
                  msg.role === 'user' ? 'justify-end' : 'justify-start'
                }`}
              >
                {msg.role === 'assistant' && (
                  <PrathikshaAvatar size="sm" className="mt-0.5" />
                )}

                <div
                  className={`max-w-2xl rounded-xl p-3.5 sm:p-4 text-xs leading-relaxed space-y-2.5 shadow-sm ${
                    msg.role === 'user'
                      ? 'bg-[#16B89A] text-white font-medium rounded-tr-sm'
                      : 'bg-white border border-[#E1ECEE] text-[#172B35] rounded-tl-sm'
                  }`}
                >
                  {/* Verification Badge */}
                  {msg.role === 'assistant' && !msg.isError && (
                    <div
                      className={`flex items-center gap-1.5 text-[10px] font-mono font-medium pb-1.5 border-b border-[#E1ECEE] ${
                        msg.is_verified ? 'text-[#087F70]' : 'text-amber-700'
                      }`}
                    >
                      {msg.is_verified ? (
                        <>
                          <ShieldCheck className="w-3.5 h-3.5 text-[#16B89A]" />
                          <span>Grounded & Verified Evidence</span>
                        </>
                      ) : (
                        <>
                          <ShieldAlert className="w-3.5 h-3.5 text-amber-600" />
                          <span>Partial Evidence Match</span>
                        </>
                      )}
                    </div>
                  )}

                  {msg.role === 'user' ? (
                    <div className="whitespace-pre-wrap">{msg.content}</div>
                  ) : (
                    <FormattedText content={msg.content} />
                  )}

                  {/* Evidence References */}
                  {msg.retrieval_evidence && msg.retrieval_evidence.length > 0 && (
                    <div className="pt-2 border-t border-[#E1ECEE] space-y-2">
                      <button
                        onClick={() =>
                          setExpandedEvidenceIdx(expandedEvidenceIdx === idx ? null : idx)
                        }
                        className="flex items-center gap-1.5 text-[10px] font-mono text-[#087F70] hover:underline"
                      >
                        <FileCode className="w-3 h-3 text-[#16B89A]" />
                        <span>
                          {msg.retrieval_evidence.length} Code Grounding Evidence Sources
                        </span>
                        {expandedEvidenceIdx === idx ? (
                          <ChevronUp className="w-3 h-3 ml-1" />
                        ) : (
                          <ChevronDown className="w-3 h-3 ml-1" />
                        )}
                      </button>

                      {expandedEvidenceIdx === idx && (
                        <div className="space-y-1.5 pt-1">
                          {msg.retrieval_evidence.map((item, cIdx) => (
                            <div
                              key={cIdx}
                              className="p-2.5 rounded bg-[#F5FAFA] border border-[#E1ECEE] font-mono text-[10px] space-y-1 text-[#172B35]"
                            >
                              <div className="flex items-center justify-between text-[#087F70] font-bold">
                                <span>{item.file_path}</span>
                                <span className="text-[9px] text-[#6B818B]">
                                  {item.symbol_type} • lines {item.start_line}-{item.end_line}
                                </span>
                              </div>
                              <pre className="text-[10px] text-[#172B35] overflow-x-auto p-1.5 rounded bg-white border border-[#E1ECEE]">
                                <code>{item.content}</code>
                              </pre>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </div>
            ))}
            {chatMutation.isPending && (
              <div className="flex gap-2.5 sm:gap-3.5 justify-start">
                <PrathikshaAvatar size="sm" className="mt-0.5" />
                <div className="rounded-xl rounded-tl-sm px-4 py-3 bg-white border border-[#E1ECEE] text-xs text-[#6B818B] font-mono flex items-center gap-2 shadow-sm">
                  <Loader2 className="w-3.5 h-3.5 text-[#16B89A] animate-spin" />
                  <span>Searching codebase, PR reports & verifying citations...</span>
                </div>
              </div>
            )}
            <div ref={messagesEndRef} />
          </div>

          {/* Quick Prompt Chips */}
          <div className="flex flex-wrap items-center gap-1.5 pb-2.5">
            {QUICK_PROMPTS.map((prompt) => (
              <button
                key={prompt}
                type="button"
                onClick={() => triggerPrompt(prompt)}
                disabled={chatMutation.isPending}
                className="px-2.5 py-1 rounded-full bg-white hover:bg-[#DDF7EF]/60 border border-[#E1ECEE] hover:border-[#16B89A] text-[11px] font-medium text-[#172B35] hover:text-[#087F70] transition-colors cursor-pointer disabled:opacity-50"
              >
                {prompt}
              </button>
            ))}
          </div>

          {/* Input Form */}
          <form
            onSubmit={handleSendMessage}
            className="pt-3 border-t border-[#E1ECEE] flex items-center gap-2.5"
          >
            <input
              type="text"
              placeholder="Ask about functions, routes, callers, or PR blast radius..."
              value={inputQuery}
              onChange={(e) => setInputQuery(e.target.value)}
              disabled={chatMutation.isPending}
              className="flex-1 px-3.5 py-2.5 rounded-lg bg-white border border-[#E1ECEE] text-xs text-[#172B35] placeholder-[#6B818B] focus:outline-none focus:border-[#16B89A] shadow-sm"
            />

            <button
              type="submit"
              disabled={!inputQuery.trim() || chatMutation.isPending}
              className="inline-flex items-center gap-1.5 px-4 py-2.5 rounded-lg bg-[#16B89A] hover:bg-[#087F70] disabled:opacity-40 text-white text-xs font-semibold shadow-sm transition-all cursor-pointer"
            >
              <Send className="w-3.5 h-3.5" />
              <span>Send</span>
            </button>
          </form>
        </div>
      </div>
    </div>
  );
}
