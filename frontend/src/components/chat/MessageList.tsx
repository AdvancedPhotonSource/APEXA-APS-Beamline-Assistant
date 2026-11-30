import { useEffect, useRef, useState } from 'react'
import { useChatStore } from '@/stores/chatStore'
import { MessageBubble } from './MessageBubble'
import { TypingIndicator } from './TypingIndicator'
import { useVizStore } from '@/stores/vizStore'
import { suggestedWorkflows, workflowPrompt } from '@/lib/workflowCatalog'
import { ApexaLogo } from '@/components/ui/ApexaLogo'

export function MessageList() {
  const sessionId = useChatStore(s => s.currentSessionId)
  return <SessionMessages key={sessionId} />
}

export const CHAT_PAGE_SIZE = 60

function SessionMessages() {
  const messages = useChatStore((s) => s.messages)
  const isLoading = useChatStore((s) => s.isLoading)
  const bottomRef = useRef<HTMLDivElement>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  const followBottom = useRef(true)
  // The chat reads as ONE continuous conversation — no page bar, no "66–125 of 125".
  // We still bound the rendered DOM for performance (heavy Markdown/tool cards): only
  // the newest `visibleCount` messages are mounted, and scrolling to the top loads an
  // older batch (classic chat "load earlier"). visibleCount only ever grows within a
  // session; it resets per session because the component is keyed by sessionId.
  const [visibleCount, setVisibleCount] = useState(CHAT_PAGE_SIZE)
  const start = Math.max(0, messages.length - visibleCount)
  const hasOlder = start > 0

  const loadOlder = () => {
    const el = scrollRef.current
    const prevHeight = el?.scrollHeight ?? 0
    setVisibleCount((c) => Math.min(messages.length, c + CHAT_PAGE_SIZE))
    // Keep the viewport anchored on the same message after older ones mount above.
    requestAnimationFrame(() => {
      if (el) el.scrollTop += el.scrollHeight - prevHeight
    })
  }

  useEffect(() => {
    if (followBottom.current) bottomRef.current?.scrollIntoView({ behavior: 'instant' })
  }, [messages.length, isLoading])

  if (messages.length === 0 && !isLoading) {
    return <WelcomeScreen />
  }

  return (
    <div ref={scrollRef} data-testid="chat-scroll" onScroll={e => {
      const el = e.currentTarget
      followBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 100
      // Near the top with older messages still unmounted → load the previous batch.
      if (el.scrollTop < 120 && hasOlder) loadOlder()
    }} style={{ flex: 1, minHeight: 0, overflowY: 'auto', overflowX: 'hidden' }}>
      {hasOlder && <div className="flex justify-center p-2">
        <button className="apexa-gallery-button" onClick={loadOlder} aria-label="Load earlier messages">
          Load earlier messages
        </button>
      </div>}
      <div className="w-full min-w-0">
        {messages.slice(start).map((msg) => (
          <MessageBubble key={msg.id} message={msg} />
        ))}
        <TypingIndicator />
        <div ref={bottomRef} />
      </div>
    </div>
  )
}

function WelcomeScreen() {
  const sendMessage = useChatStore((s) => s.sendMessage)
  const selectedType = useVizStore(s => s.artifacts.find(a => a.id === s.activeId)?.type)
  const examples = suggestedWorkflows(selectedType)

  return (
    <div className="apexa-chat-welcome flex-1 min-h-0 overflow-y-auto px-5 py-6 animate-fade-in">
      <div className="flex min-h-full flex-col items-center justify-center">
      <div className="relative mb-4 flex items-center gap-2">
        <ApexaLogo decorative />
        <div className="text-xl font-bold tracking-tight"
          style={{
            background: 'var(--apexa-accent-grad)',
            WebkitBackgroundClip: 'text',
            WebkitTextFillColor: 'transparent',
          }}>
          APEXA
        </div>
        <div className="absolute -inset-4 rounded-full opacity-20 blur-2xl"
          style={{ background: 'var(--apexa-app-glow)' }} />
      </div>

      <p className="text-sm text-center max-w-md mb-8 leading-relaxed" style={{ color: 'var(--apexa-text-muted)' }}>
        Open your data, inspect its metadata, then choose an analysis.
        Images, structures and results appear in the Canvas beside this conversation.
      </p>

      <div className="apexa-chat-examples grid gap-2.5 max-w-4xl w-full">
        {examples.map((ex, i) => (
          <button
            key={ex.id}
            onClick={() => sendMessage(workflowPrompt(ex))}
            className="group text-left p-3.5 rounded-xl border transition-all duration-200 animate-fade-in"
            style={{
              animationDelay: `${i * 60}ms`,
              animationFillMode: 'backwards',
              borderColor: 'var(--apexa-border)',
              background: 'var(--apexa-surface)',
              color: 'var(--apexa-text-2)',
            }}
            onMouseEnter={(e) => {
              e.currentTarget.style.borderColor = '#3b82f6'
              e.currentTarget.style.boxShadow = '0 0 20px rgba(59,130,246,0.12)'
              e.currentTarget.style.transform = 'translateY(-2px)'
            }}
            onMouseLeave={(e) => {
              e.currentTarget.style.borderColor = 'var(--apexa-border)'
              e.currentTarget.style.boxShadow = 'none'
              e.currentTarget.style.transform = 'none'
            }}
          >
            <div className="flex items-center gap-2 mb-1">
              <span className="text-[10px] font-semibold uppercase tracking-wider opacity-70">{ex.inspectOnly ? 'Inspect / review' : 'Prepare a plan'}</span>
            </div>
            <div className="text-[12px] leading-snug opacity-80 group-hover:opacity-100 transition-opacity">
              <span className="block font-semibold mb-1">{ex.name}</span>
              {ex.description}
            </div>
          </button>
        ))}
      </div>

      <div className="mt-6 text-center text-[11px]" style={{ color: 'var(--apexa-text-muted)' }}>
        Open Data to browse files, Analyze for more techniques, or attach a file below.
      </div>
      </div>
    </div>
  )
}
