import type { VizArtifact } from '@/api/types'

/**
 * One Canvas tab per TASK, not per artifact.
 *
 * Every tool call, directory open, and intermediate result used to open its own
 * sibling tab, so a single refinement scattered across "Active (34)". A task is the
 * cluster of artifacts a single chat turn produced — they already share
 * `sourceMessageId` — so we group on that and show ONE tab per task, with the task's
 * outputs (fitted profile, staged Le Bail, the final report.html, the log, …) as
 * sub-tabs INSIDE that panel.
 *
 * Pure/derived: this reads the flat artifact list and returns groups. No store
 * schema change — grouping is a view concern, history/provenance are untouched.
 */
export interface ArtifactGroup {
  key: string               // stable group id (task key); also the VizTabs tab id
  title: string             // human label, e.g. "Refinement: PbSO4"
  type: VizArtifact['type'] // dominant type (drives the tab icon)
  members: VizArtifact[]    // ordered: most-useful output first, report/log last
  activeMemberId: string    // which sub-tab shows by default / was last chosen
}

// Which artifact type "leads" a task — the one whose title names the group and
// whose icon the tab shows. Higher = more dominant.
const TYPE_RANK: Record<string, number> = {
  refinement: 100,
  report: 90,
  'html-report': 88,
  structure: 70,
  diffraction: 65,
  sequence: 64,
  plotly: 60,
  image: 55,
  table: 30,
  text: 10,
}

const rank = (t: string) => TYPE_RANK[t] ?? 40

// A directory/file-browser artifact is utility chrome, never the lead of a task.
const isDirectory = (a: VizArtifact) =>
  a.type === 'table' &&
  (a.title === 'Directory Listing' ||
    (a.data as Record<string, unknown> | null)?.canvas_role === 'directory-browser')

// Artifact types that are an actual RESULT worth a tab (a refinement, a report, a
// plot, a structure like CeO2.cif, a detector image, …). Everything else — directory
// listings, bare text/tool-chatter tables — is navigation chrome and should NOT create
// its own tab; it stays in History but never clutters the strip.
const RELEVANT_TYPES = new Set([
  'refinement', 'report', 'html-report', 'structure', 'diffraction', 'sequence', 'plotly', 'image',
])
const isRelevant = (a: VizArtifact): boolean => RELEVANT_TYPES.has(a.type) && !isDirectory(a)

/**
 * The task key. Artifacts from one chat turn share `sourceMessageId`. Artifacts
 * with no turn (manually opened files, restored viewers) get their own standalone
 * key so they don't all collapse into one confusing bucket.
 */
export function taskKeyOf(a: VizArtifact): string {
  if (a.sourceMessageId) return `turn:${a.sourceMessageId}`
  return `solo:${a.id}`
}

/** Order members within a group: lead output first (so it's the default sub-tab),
 *  reports/logs toward the end, directories last. Stable within equal rank by
 *  creation time so the strip doesn't reshuffle as late artifacts stream in. */
function orderMembers(members: VizArtifact[]): VizArtifact[] {
  return [...members].sort((a, b) => {
    const da = isDirectory(a) ? 1 : 0
    const db = isDirectory(b) ? 1 : 0
    if (da !== db) return da - db
    const r = rank(b.type) - rank(a.type)
    if (r !== 0) return r
    return (a.createdAt ?? 0) - (b.createdAt ?? 0)
  })
}

function groupTitle(lead: VizArtifact, size: number): string {
  // Prefer the lead artifact's own title (it usually names the sample/run).
  const base = lead.title?.trim()
  if (base) return base
  const label: Record<string, string> = {
    refinement: 'Refinement', report: 'Report', 'html-report': 'Report',
    structure: 'Structure', diffraction: 'Detector image', plotly: 'Plot',
    image: 'Image', table: size > 1 ? 'Files & results' : 'Files', text: 'Notes',
  }
  return label[lead.type] ?? 'Result'
}

/**
 * Group the OPEN artifacts into task panels, preserving the order tasks first
 * appeared. `preferredActive` (the store's activeId) selects both which group is
 * active and which sub-tab within it. `lastMemberChoice` remembers the sub-tab the
 * user last picked per group so switching tabs doesn't reset their view.
 */
export function groupArtifacts(
  openArtifacts: VizArtifact[],
  opts: { preferredActiveId?: string | null; lastMemberChoice?: Record<string, string> } = {},
): { groups: ArtifactGroup[]; activeGroupKey: string | null } {
  const byKey = new Map<string, VizArtifact[]>()
  for (const a of openArtifacts) {
    const k = taskKeyOf(a)
    const list = byKey.get(k)
    if (list) list.push(a)
    else byKey.set(k, [a])
  }

  const groups: ArtifactGroup[] = []
  for (const [key, rawMembers] of byKey) {
    // Only show tasks that produced a real result. A turn whose only artifacts are a
    // directory listing / plain text is navigation, not a result — skip its tab.
    if (!rawMembers.some(isRelevant)) continue
    // Sub-tabs are results only; drop directory listings / chatter from the chips.
    const members = orderMembers(rawMembers.filter(isRelevant))
    const lead = members[0]
    const chosen = opts.lastMemberChoice?.[key]
    const activeMemberId =
      (chosen && members.some(m => m.id === chosen) ? chosen : undefined) ??
      // If the store's active artifact is in this group, honor it.
      (opts.preferredActiveId && members.some(m => m.id === opts.preferredActiveId)
        ? opts.preferredActiveId : undefined) ??
      lead.id
    groups.push({
      key,
      title: groupTitle(lead, members.length),
      type: lead.type,
      members,
      activeMemberId,
    })
  }

  const activeGroupKey =
    (opts.preferredActiveId &&
      groups.find(g => g.members.some(m => m.id === opts.preferredActiveId))?.key) ||
    groups.at(-1)?.key ||
    null

  return { groups, activeGroupKey }
}
