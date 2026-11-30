import { cn } from '@/lib/cn'
import { useEffect, useRef, useState } from 'react'

/** A tab in the strip. One tab per TASK group, not per artifact — `id` is the group
 *  key, `type` drives the icon, `badge` shows how many outputs the task holds. */
export interface TabItem {
  id: string
  type: string
  title: string
  badge?: number
}

interface VizTabsProps {
  artifacts: TabItem[]
  activeId: string | null
  onSelect: (id: string) => void
  onClose: (id: string) => void
  /** `bare` drops the strip's own border/top-padding so it can sit INSIDE the
   *  Canvas header row (the tab strip and header are merged into one row). */
  bare?: boolean
}

export function VizTabs({ artifacts, activeId, onSelect, onClose, bare }: VizTabsProps) {
  const tabs = useRef(new Map<string, HTMLButtonElement>())
  useEffect(() => {
    // Reveal the chosen tab without stealing focus from chat or viewer controls.
    if (activeId) tabs.current.get(activeId)?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
  }, [activeId, artifacts.length])
  if (artifacts.length === 0) return null

  const close = (id: string, restoreFocus: boolean) => {
    const index = artifacts.findIndex(artifact => artifact.id === id)
    const neighbor = artifacts[index + 1] ?? artifacts[index - 1]
    onClose(id)
    if (restoreFocus && neighbor) tabs.current.get(neighbor.id)?.focus()
  }

  return (
    <div role="tablist" aria-label="Open results"
      className={cn('flex shrink-0 items-center gap-0.5 overflow-x-auto', bare ? 'px-1' : 'px-2 pt-1 border-b')}
      style={bare ? undefined : { borderColor: 'var(--apexa-border)', background: 'var(--apexa-surface-2)' }}>
      {/* Jump-to-task menu — lists every task tab (newest first) so you pick one
          directly instead of scrolling a long strip. */}
      <TabPicker artifacts={artifacts} activeId={activeId} onSelect={onSelect} onClose={id => close(id, false)} />
      {artifacts.map((a, index) => (
        <div
          key={a.id}
          className={cn(
            'group shrink-0 flex items-center gap-1 px-1 rounded-t-lg text-xs transition-colors',
            a.id === activeId ? 'border-b-2' : 'opacity-60 hover:opacity-100'
          )}
          style={{
            background: a.id === activeId ? 'var(--apexa-surface)' : 'transparent',
            borderBottomColor: 'var(--apexa-accent)',
            color: a.id === activeId ? 'var(--apexa-accent)' : 'var(--apexa-text-muted)',
          }}
          role="presentation"
        >
          <button type="button" ref={node => { if (node) tabs.current.set(a.id, node); else tabs.current.delete(a.id) }}
            className="flex min-w-0 items-center gap-1 rounded px-1.5 py-0.5 text-[11px]" title={a.title}
            role="tab" id={`canvas-tab-${encodeURIComponent(a.id)}`} aria-controls="canvas-active-view"
            aria-selected={a.id === activeId} tabIndex={a.id === activeId || (!activeId && index === 0) ? 0 : -1}
            onClick={() => onSelect(a.id)} onKeyDown={event => {
              const target = event.key === 'ArrowRight' ? (index + 1) % artifacts.length
                : event.key === 'ArrowLeft' ? (index - 1 + artifacts.length) % artifacts.length
                  : event.key === 'Home' ? 0 : event.key === 'End' ? artifacts.length - 1 : null
              if (target != null) {
                event.preventDefault()
                onSelect(artifacts[target].id)
                tabs.current.get(artifacts[target].id)?.focus()
              } else if (event.key === 'Delete') {
                event.preventDefault()
                close(a.id, true)
              }
            }}>
            <TypeIcon type={a.type} />
            <span className="max-w-[90px] truncate">{a.title}</span>
            {a.badge && a.badge > 1 ? (
              <span className="rounded-full px-1.5 text-[10px] leading-4"
                style={{ background: 'var(--apexa-surface-2)', color: 'var(--apexa-text-muted)' }}
                title={`${a.badge} outputs in this task`}>{a.badge}</span>
            ) : null}
          </button>
          <button
            type="button"
            aria-label={`Close ${a.title}`}
            title={`Close ${a.title}; keep it in History`}
            onClick={event => close(a.id, event.detail === 0)}
            className="rounded px-1 py-0.5 text-[11px] opacity-60 group-hover:opacity-100 focus-visible:opacity-100 transition-opacity"
          >
            x
          </button>
        </div>
      ))}
    </div>
  )
}

/** A compact "▾ N" button that opens a menu of every task tab (newest first), so a
 *  long strip stays navigable — click an entry to jump to that task; × closes it. */
function TabPicker({ artifacts, activeId, onSelect, onClose }: {
  artifacts: TabItem[]; activeId: string | null
  onSelect: (id: string) => void; onClose: (id: string) => void
}) {
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!open) return
    const onDoc = (e: MouseEvent) => { if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false) }
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false) }
    document.addEventListener('mousedown', onDoc); document.addEventListener('keydown', onKey)
    return () => { document.removeEventListener('mousedown', onDoc); document.removeEventListener('keydown', onKey) }
  }, [open])
  if (artifacts.length < 2) return null  // nothing to jump between

  return (
    <div ref={ref} className="relative shrink-0">
      <button type="button" onClick={() => setOpen(o => !o)} aria-haspopup="menu" aria-expanded={open}
        title="Jump to a task"
        className="flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px]"
        style={{ border: '1px solid var(--apexa-border)', background: 'var(--apexa-surface-2)', color: 'var(--apexa-text-2)' }}>
        <span style={{ fontSize: 9 }}>▾</span>{artifacts.length}
      </button>
      {open && (
        <div role="menu" className="absolute left-0 z-20 mt-1 max-h-[60vh] w-64 overflow-auto rounded-lg py-1 shadow-lg"
          style={{ background: 'var(--apexa-surface)', border: '1px solid var(--apexa-border)', boxShadow: 'var(--apexa-elev-2, 0 8px 24px rgba(0,0,0,0.2))' }}>
          {/* Newest first — the opposite of the left-to-right strip order. */}
          {[...artifacts].reverse().map(a => (
            <div key={a.id} role="menuitem"
              className={cn('group flex items-center gap-2 px-2 py-1 text-xs cursor-pointer')}
              style={{ background: a.id === activeId ? 'var(--apexa-surface-2)' : 'transparent',
                color: a.id === activeId ? 'var(--apexa-accent)' : 'var(--apexa-text)' }}
              onClick={() => { onSelect(a.id); setOpen(false) }}>
              <TypeIcon type={a.type} />
              <span className="min-w-0 flex-1 truncate" title={a.title}>{a.title}</span>
              {a.badge && a.badge > 1 ? <span className="shrink-0 text-[10px]" style={{ color: 'var(--apexa-text-muted)' }}>{a.badge}</span> : null}
              <button type="button" aria-label={`Close ${a.title}`} title={`Close ${a.title}; keep it in History`}
                className="shrink-0 rounded px-1 opacity-0 group-hover:opacity-70 hover:opacity-100"
                onClick={e => { e.stopPropagation(); onClose(a.id) }}>x</button>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

function TypeIcon({ type }: { type: string }) {
  const className = 'w-3 h-3'
  switch (type) {
    case 'plotly':
      return (
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" className={className}>
          <polyline points="22 12 18 12 15 21 9 3 6 12 2 12" />
        </svg>
      )
    case 'refinement':
      return (
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" className={className}>
          <path d="M3 17l5-5 4 3 8-9" /><path d="M15 6h5v5" /><path d="M3 21h18" />
        </svg>
      )
    case 'diffraction':
      return (
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" className={className}>
          <circle cx="12" cy="12" r="10" /><circle cx="12" cy="12" r="6" /><circle cx="12" cy="12" r="2" />
        </svg>
      )
    case 'html-report':
    case 'report':
      return (
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" className={className}>
          <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
          <polyline points="14 2 14 8 20 8" />
          <line x1="8" y1="13" x2="16" y2="13" /><line x1="8" y1="17" x2="13" y2="17" />
        </svg>
      )
    case 'image':
      return (
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" className={className}>
          <rect x="3" y="3" width="18" height="18" rx="2" ry="2" />
          <circle cx="8.5" cy="8.5" r="1.5" />
          <polyline points="21 15 16 10 5 21" />
        </svg>
      )
    default:
      return (
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" className={className}>
          <rect x="3" y="3" width="18" height="18" rx="2" ry="2" />
        </svg>
      )
  }
}
