import { fileViewId } from '@/lib/canvasIdentity'
import { useEffect, useState } from 'react'
import { useImageStore } from '@/stores/imageStore'
import { useVizStore } from '@/stores/vizStore'
import { VizTabs } from './VizTabs'
import { Dashboard } from './Dashboard'
import { CanvasHistory } from './CanvasHistory'
import { ResultGallery } from './ResultGallery'
import { ArtifactBody } from './ArtifactBody'
import { ProvenanceBar } from './ProvenanceBar'
import { ViewerControls } from '@/components/viewer/ViewerControls'
import { ImageActions } from '@/components/viewer/ImageActions'
import { deriveProvenance } from '@/lib/provenance'
import { groupArtifacts, type ArtifactGroup } from '@/lib/artifactGroups'
import type { VizArtifact } from '@/api/types'

/**
 * VizPanel = the Artifact Canvas: the "evidence" zone of the chat-drives /
 * canvas-holds / rail-watches layout. It holds the scientific objects APEXA
 * produces (plot, image, table) as stable, addressable things you can pin,
 * compare side-by-side, and trace back to what produced them (provenance footer).
 * A persistent header states that role and toggles between the open artifact
 * (Active) and the full session record (History) for reproducibility.
 */
export function VizPanel({ onFocus, focused = false }: { onFocus?: () => void; focused?: boolean }) {
  const { artifacts, openIds, activeId, setActive, closeTab, pinned, togglePin, compareIds, toggleCompare, clearCompare, revealRevision } =
    useVizStore()
  type CanvasView = 'active' | 'gallery' | 'history'
  const [choice, setChoice] = useState<{ view: CanvasView; revision: number }>({ view: 'active', revision: revealRevision })
  // Derive from the store revision so requests made while this canvas is hidden
  // still open Active when React resumes its effects and viewers.
  const view = choice.revision === revealRevision ? choice.view : 'active'
  const setView = (next: CanvasView) => setChoice({ view: next, revision: revealRevision })
  // Which sub-tab (output) the user last chose per task group, so switching away and
  // back keeps their view instead of snapping to the default output.
  const [subTabChoice, setSubTabChoice] = useState<Record<string, string>>({})

  // Nothing produced yet → the empty state explains the panel's purpose itself.
  if (artifacts.length === 0) return <Dashboard />

  const openArtifacts = openIds
    .map((id) => artifacts.find((a) => a.id === id))
    .filter((a): a is VizArtifact => !!a)
  const active = openArtifacts.find((a) => a.id === activeId) ?? openArtifacts[openArtifacts.length - 1]
  const compareArtifacts = compareIds
    .map((id) => artifacts.find((a) => a.id === id))
    .filter((a): a is VizArtifact => !!a)
  const inCompare = compareArtifacts.length === 2

  // One tab per TASK (chat turn), its outputs as sub-tabs inside. See artifactGroups.
  const { groups, activeGroupKey } = groupArtifacts(openArtifacts, {
    preferredActiveId: active?.id ?? activeId,
    lastMemberChoice: subTabChoice,
  })
  const activeGroup = groups.find((g) => g.key === activeGroupKey) ?? groups.at(-1) ?? null

  // Expand + Active/Gallery/History. In active view these ride on the second row
  // (next to the sub-tabs) so the top row is tabs-only and free to scroll full-width;
  // in gallery/history/empty there is no second row, so they stay in the header.
  const viewControls = (
    <>
      {onFocus && <ToolbarBtn active={focused} onClick={onFocus} title="Expand the canvas for inspection or presentation">
        {focused ? 'Restore' : 'Expand'}
      </ToolbarBtn>}
      <div style={{ display: 'flex', borderRadius: 7, overflow: 'hidden', border: '1px solid var(--apexa-border)' }}>
        <SegBtn active={view === 'active'} onClick={() => setView('active')} title="Inspect your open tasks">Active ({groups.length})</SegBtn>
        <SegBtn active={view === 'gallery'} onClick={() => setView('gallery')} title="Browse visual results and select a comparison">Gallery</SegBtn>
        <SegBtn active={view === 'history'} onClick={() => setView('history')} title="All session results, including closed tabs and favorites">History ({artifacts.length})</SegBtn>
      </div>
    </>
  )
  const controlsInHeader = !(view === 'active' && activeGroup)
  // The task-tab strip. In active view it renders BELOW the controls row (the controls
  // lead, tabs sit under them), so it is handed to ActiveView rather than the header.
  const taskTabs = activeGroup ? (
    <VizTabs
      artifacts={groups.map(g => ({ id: g.key, type: g.type, title: g.title, badge: g.members.length }))}
      activeId={activeGroup.key}
      onSelect={(key) => { const g = groups.find(x => x.key === key); if (g) setActive(g.activeMemberId) }}
      onClose={(key) => { const g = groups.find(x => x.key === key); if (g) for (const m of g.members) closeTab(m.id) }}
      bare
    />
  ) : null

  return (
    <div className="apexa-canvas" style={{ display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0, minWidth: 0, background: 'var(--apexa-surface)' }}>
      {/* Identity/controls row only in the non-active views (Gallery/History/empty).
          In active view ActiveView owns the chrome: controls row FIRST, then the task
          tabs below it, so no extra row is spent here. */}
      {controlsInHeader && (
        <div style={{
          display: 'flex', flexShrink: 0, alignItems: 'center', gap: 6,
          borderBottom: '1px solid var(--apexa-border)',
          background: 'linear-gradient(180deg, var(--apexa-surface-2), transparent)',
        }}>
          <span style={{ width: 3, alignSelf: 'center', height: 14, marginLeft: 8, borderRadius: 2, background: 'var(--apexa-accent-grad)', boxShadow: 'var(--apexa-glow)', flexShrink: 0 }} />
          <span style={{ flex: 1, fontSize: 11, fontWeight: 700, letterSpacing: 0.6, textTransform: 'uppercase', color: 'var(--apexa-text-2)' }}>Canvas</span>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, padding: '2px 8px', flexShrink: 0 }}>
            {viewControls}
          </div>
        </div>
      )}
      {/* Onboarding hint — only in the empty/browse states, never above a result. */}
      {(view !== 'active' || !activeGroup) && (
        <p className="shrink-0 border-b px-3 py-1.5 text-[10px]" style={{ margin: 0, color: 'var(--apexa-text-muted)', borderColor: 'var(--apexa-border)' }}>
          Each task opens one tab; its outputs are the chips inside. Closing a tab keeps it in History. Pin saves a favorite.
        </p>
      )}

      {view === 'gallery' ? (
        <ResultGallery onOpen={() => setView('active')} />
      ) : view === 'history' ? (
        <CanvasHistory onOpen={() => setView('active')} />
      ) : !activeGroup ? (
        <div style={{ padding: 24, color: 'var(--apexa-text-muted)', fontSize: 13 }}>
          All tabs closed. <button className="apexa-gallery-button" onClick={() => setView('history')}>Open History ({artifacts.length})</button> to reopen a result.
        </div>
      ) : (
      <ActiveView
        activeGroup={activeGroup}
        onSelectSubTab={(groupKey, memberId) => { setSubTabChoice(c => ({ ...c, [groupKey]: memberId })); setActive(memberId) }}
        pinned={pinned}
        togglePin={togglePin}
        compareIds={compareIds}
        toggleCompare={toggleCompare}
        clearCompare={clearCompare}
        compareArtifacts={compareArtifacts}
        inCompare={inCompare}
        viewControls={viewControls}
        taskTabs={taskTabs}
      />
      )}
    </div>
  )
}

function SegBtn({ active, onClick, children, title }: { active: boolean; onClick: () => void; children: React.ReactNode; title: string }) {
  return (
    <button
      onClick={onClick}
      aria-pressed={active}
      title={title}
      style={{
        padding: '1px 8px', border: 'none', fontSize: 10.5, lineHeight: 1.4, cursor: 'pointer',
        background: active ? 'var(--apexa-accent-grad)' : 'var(--apexa-surface)',
        color: active ? '#fff' : 'var(--apexa-text-2)',
        boxShadow: active ? 'var(--apexa-glow)' : 'none',
      }}
    >{children}</button>
  )
}

function ActiveView({
  activeGroup, onSelectSubTab, pinned, togglePin,
  compareIds, toggleCompare, clearCompare, compareArtifacts, inCompare, viewControls, taskTabs,
}: {
  activeGroup: ArtifactGroup
  onSelectSubTab: (groupKey: string, memberId: string) => void
  pinned: string[]
  togglePin: (id: string) => void
  compareIds: string[]
  toggleCompare: (id: string) => void
  clearCompare: () => void
  compareArtifacts: VizArtifact[]
  inCompare: boolean
  viewControls: React.ReactNode
  taskTabs: React.ReactNode
}) {
  // The active OUTPUT inside the active task: the chosen sub-tab (fitted profile,
  // report.html, log, …). Everything below (pin/compare, body, controls) acts on it.
  const active = activeGroup.members.find(m => m.id === activeGroup.activeMemberId) ?? activeGroup.members[0]
  const isPinned = pinned.includes(active.id)
  const isComparing = compareIds.includes(active.id)
  const [controlsOpen, setControlsOpen] = useState(false)
  const setActiveImage = useImageStore(s => s.setActiveImage)
  const fileId = active.type === 'diffraction' ? (active.data as { fileId?: string }).fileId : undefined
  useEffect(() => {
    if (fileId) setActiveImage(fileId)
  }, [fileId, setActiveImage])

  const hasSubTabs = !inCompare && activeGroup.members.length > 1
  return (
    <>
      {/* The task tabs now live in the Canvas header (one merged row). This single
          row holds the task's output sub-tabs on the left and the pin/compare (and
          diffraction) actions on the right — so active view is just 2 thin rows. */}
      {!inCompare && (
        <div role="tablist" aria-label="Task outputs"
          className="flex shrink-0 items-center gap-1 px-2 py-px border-b"
          style={{ borderColor: 'var(--apexa-border)', background: 'var(--apexa-surface)' }}>
          <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto">
            {hasSubTabs && activeGroup.members.map(m => (
              <button key={m.id} role="tab" aria-selected={m.id === active.id}
                onClick={() => onSelectSubTab(activeGroup.key, m.id)}
                title={m.title}
                className="shrink-0 rounded-full px-2 py-0 text-[10.5px] leading-[1.5] transition-colors"
                style={{
                  background: m.id === active.id ? 'var(--apexa-accent-grad)' : 'var(--apexa-surface-2)',
                  color: m.id === active.id ? '#fff' : 'var(--apexa-text-2)',
                  boxShadow: m.id === active.id ? 'var(--apexa-glow)' : 'none',
                  maxWidth: 160, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
                }}>
                {subTabLabel(m)}
              </button>
            ))}
          </div>
          <div className="flex shrink-0 items-center gap-1">
            {active.type === 'diffraction' && fileId && (
              <ToolbarBtn active={false} onClick={() => {
                const image = useImageStore.getState().loadedImages.get(fileId ?? '')
                if (image) useVizStore.getState().addArtifact({ id: fileViewId('sequence', image.path), type: 'sequence', title: image.filename, data: { path: image.path }, sourceMessageId: active.sourceMessageId })
              }} title="Browse frames, apply dark/mask, inspect and simulate rings">Frames</ToolbarBtn>
            )}
            {active.type === 'diffraction' && fileId && (
              <ToolbarBtn active={controlsOpen} onClick={() => setControlsOpen(v => !v)} title="Show image contrast and analysis controls">
                {controlsOpen ? 'Hide' : 'Controls'}
              </ToolbarBtn>
            )}
            <ToolbarBtn active={isPinned} onClick={() => togglePin(active.id)} title={isPinned ? 'Remove from History favorites' : 'Save to History favorites; the tab can still be closed'}>
              {isPinned ? '★' : '☆'}
            </ToolbarBtn>
            <ToolbarBtn active={isComparing} onClick={() => toggleCompare(active.id)} title="Select this result, then another tab and Compare to view two results">
              ⧉{compareIds.length ? ` ${compareIds.length}/2` : ''}
            </ToolbarBtn>
            {/* The view controls (Expand, Active/Gallery/History) moved down here from
                the top row, which is now tabs-only. A thin divider separates the
                artifact actions from the canvas-wide controls. */}
            <span style={{ width: 1, alignSelf: 'stretch', margin: '2px 2px', background: 'var(--apexa-border)' }} />
            {viewControls}
          </div>
        </div>
      )}
      {inCompare && (
        <div className="flex shrink-0 items-center justify-end gap-1 px-2 py-px border-b" style={{ borderColor: 'var(--apexa-border)', background: 'var(--apexa-surface)' }}>
          <ToolbarBtn active={false} onClick={clearCompare} title="Exit compare view">✕ exit compare</ToolbarBtn>
          <span style={{ width: 1, alignSelf: 'stretch', margin: '2px 2px', background: 'var(--apexa-border)' }} />
          {viewControls}
        </div>
      )}
      {compareIds.length === 1 && <p className="shrink-0 px-3 py-1 text-[11px]" style={{ margin: 0, color: 'var(--apexa-text-muted)' }}>
        One result selected. Open another tab and choose Compare.
        <button className="apexa-gallery-button ml-2" onClick={clearCompare}>Clear selection</button>
      </p>}

      {/* Task tabs sit BELOW the controls row (controls lead, tabs under them). */}
      {!inCompare && taskTabs && (
        <div className="shrink-0 border-b" style={{ borderColor: 'var(--apexa-border)', background: 'var(--apexa-surface-2)' }}>
          {taskTabs}
        </div>
      )}

      {/* Body — single active artifact, or two-up compare */}
      <div className="apexa-canvas-body" role="tabpanel" id="canvas-active-view" aria-labelledby={`canvas-tab-${encodeURIComponent(activeGroup.key)}`}
        style={{ flex: 1, minHeight: 0, minWidth: 0, overflow: 'hidden', display: 'flex' }}>
        {inCompare ? (
          <div className="apexa-compare-grid">
            {compareArtifacts.map((a, i) => (
              <div
                key={a.id}
                style={{
                  minWidth: 0, minHeight: 320,
                  display: 'flex',
                  flexDirection: 'column',
                  overflow: 'hidden',
                  borderLeft: i === 1 ? '1px solid var(--apexa-border)' : undefined,
                }}
              >
                <div style={{ padding: '4px 10px', fontSize: 11, color: 'var(--apexa-text-muted)', borderBottom: '1px solid var(--apexa-border)' }}>
                  {a.title}
                </div>
                <div style={{ flex: 1, minHeight: 0, minWidth: 0, overflow: 'auto' }}>
                  <ArtifactBody artifact={a} />
                </div>
                <ProvenanceBar prov={deriveProvenance(a)} />
              </div>
            ))}
          </div>
        ) : (
          <>
            <div style={{ flex: 1, minHeight: 0, minWidth: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
              <div style={{ flex: 1, minHeight: 0, minWidth: 0, overflow: 'auto' }}>
                <ArtifactBody artifact={active} />
              </div>
              <ProvenanceBar prov={deriveProvenance(active)} />
            </div>

            {active.type === 'diffraction' && fileId && controlsOpen && (
              <div
                className="apexa-image-controls"
                style={{
                  width: 270,
                  flexShrink: 0,
                  borderLeft: '1px solid var(--apexa-border)',
                  background: 'var(--apexa-surface-2)',
                  overflowY: 'auto',
                }}
              >
                {/* Grounded asks + MIDAS-viewer launcher for the active image */}
                <ImageActions />
                {/* Contrast / colormap / radial profile */}
                <ViewerControls />
              </div>
            )}
          </>
        )}
      </div>
    </>
  )
}

// Short chip label for a task output. Prefer a filename for reports/files; else a
// type word; else the artifact title trimmed. Keeps the sub-tab row scannable.
function subTabLabel(a: VizArtifact): string {
  const data = (a.data ?? {}) as Record<string, unknown>
  if (a.type === 'html-report') {
    const p = typeof data.path === 'string' ? data.path : ''
    return p.split('/').pop() || 'report.html'
  }
  if (a.type === 'report') return a.title?.trim() || 'Report'
  const isDir = a.type === 'table' &&
    (a.title === 'Directory Listing' || data.canvas_role === 'directory-browser')
  if (isDir) return 'Files'
  const byType: Record<string, string> = {
    refinement: 'Refinement', plotly: 'Plot', diffraction: 'Detector',
    sequence: 'Frames', structure: 'Structure', image: 'Image', text: 'Log', table: 'Table',
  }
  return a.title?.trim() || byType[a.type] || 'Output'
}

function ToolbarBtn({
  active,
  onClick,
  title,
  children,
}: {
  active: boolean
  onClick: () => void
  title: string
  children: React.ReactNode
}) {
  return (
    <button
      onClick={onClick}
      aria-pressed={active}
      title={title}
      style={{
        padding: '1px 7px',
        borderRadius: 6,
        border: active ? '1px solid transparent' : '1px solid var(--apexa-border)',
        background: active ? 'var(--apexa-accent-grad)' : 'var(--apexa-surface)',
        color: active ? '#fff' : 'var(--apexa-text)',
        boxShadow: active ? 'var(--apexa-glow)' : 'none',
        fontSize: 10.5,
        lineHeight: 1.4,
        cursor: 'pointer',
        whiteSpace: 'nowrap',
      }}
    >
      {children}
    </button>
  )
}
