"""APEXA architecture figure -> docs/assets/architecture.{pdf,png,svg}.

Every number on the figure comes from docs/assets/architecture_counts.csv, which
`--refresh` regenerates from the repository itself:
  * tools per server  = `@mcp.tool` decorators in each file listed in servers.config
  * technique capsules = knowledge_base/capsules/<dir> with README.md + ENVELOPE.md
  * skills             = .agents/skills/<dir>/SKILL.md
  * core / meta tools  = len(CORE_TOOLS) / len(META_TOOLS) in apexa_toolsurface.py

    python docs/assets/architecture.py --refresh   # recount, then draw
    python docs/assets/architecture.py             # draw from the committed CSV
"""
from __future__ import annotations

import ast
import csv
import re
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
matplotlib.rcParams.update({
    "svg.fonttype": "none",          # SVG text stays editable text (Inkscape)
    "pdf.fonttype": 42,
    "font.family": "sans-serif",
    "font.sans-serif": ["Arial", "Helvetica", "DejaVu Sans"],
    "text.color": "black",
})
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch  # noqa: E402

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
CSV = HERE / "architecture_counts.csv"
BASE = HERE / "architecture"

# What each server owns (labels only; counts come from the CSV).
SERVER_LABEL = {
    "core": ("core", "files · shell\nSSH · batch jobs\nprocesses · logbook"),
    "midas": ("midas", "calibrate · integrate\nFF / NF / PF-HEDM\nclassify · plan"),
    "motor": ("motor", "EPICS motors"),
    "alignment": ("alignment", "beamline alignment"),
    "gsas2": ("gsas2", "powder refinement\n(GSAS-II)"),
    "tomo": ("tomo", "tomography"),
    "synthesis": ("synthesis", "in-situ synthesis\nseries"),
    "bcdi": ("bcdi", "Bragg CDI\n(cohere)"),
}


def refresh() -> None:
    rows = []
    for line in (ROOT / "servers.config").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        name, path = (s.strip() for s in line.split(":", 1))
        n = len(re.findall(r"^@mcp\.tool", (ROOT / path).read_text(), flags=re.M))
        rows.append(("server", name, n))
    caps = [d for d in (ROOT / "knowledge_base" / "capsules").iterdir()
            if d.is_dir() and (d / "README.md").exists() and (d / "ENVELOPE.md").exists()]
    skills = [d for d in (ROOT / ".agents" / "skills").iterdir() if (d / "SKILL.md").exists()]
    rows += [("knowledge", "capsules", len(caps)), ("knowledge", "skills", len(skills))]
    tree = ast.parse((ROOT / "apexa_toolsurface.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") in ("CORE_TOOLS", "META_TOOLS"):
            rows.append(("surface", node.target.id.lower(), len(node.value.elts)))
    with CSV.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["kind", "name", "count"])
        w.writerows(rows)


def load():
    servers, know = [], {}
    with CSV.open() as fh:
        for r in csv.DictReader(fh):
            if r["kind"] == "server":
                servers.append((r["name"], int(r["count"])))
            else:
                know[r["name"]] = int(r["count"])
    return servers, know


INK, MUTED = "#1d232a", "#5b6670"
TEAL, TEAL_BG = "#0e7c86", "#e3f1f2"
COPPER, COPPER_BG = "#a8612a", "#f6ebe1"
GREEN, GREEN_BG = "#1f5f3f", "#e2efe6"
GREY_BG = "#eef0f2"
RED = "#b3261e"


def box(ax, x, y, w, h, fc, ec, lw=1.6, r=0.012):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle=f"round,pad=0,rounding_size={r}",
                                fc=fc, ec=ec, lw=lw))


def arrow(ax, x0, y0, x1, y1, color=INK, ls="-", lw=1.6):
    ax.add_patch(FancyArrowPatch((x0, y0), (x1, y1), arrowstyle="-|>", mutation_scale=13,
                                 color=color, lw=lw, linestyle=ls, shrinkA=0, shrinkB=0))


def draw() -> None:
    servers, know = load()
    total = sum(n for _, n in servers)
    fig = plt.figure(figsize=(10.0, 8.6))
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")

    # 1. Interfaces
    labels = ["CLI", "Web workspace / desktop window", "Gradio (experimental)"]
    xs = [0.10, 0.36, 0.70]
    ws = [0.20, 0.30, 0.22]
    for x, w, t in zip(xs, ws, labels):
        box(ax, x, 0.915, w, 0.055, "white", INK, lw=1.3)
        ax.text(x + w / 2, 0.9425, t, ha="center", va="center", fontsize=10.5)
        arrow(ax, x + w / 2, 0.915, 0.5, 0.86 if t.startswith("Web") else 0.862)

    # 2. Agent loop
    box(ax, 0.22, 0.745, 0.56, 0.115, TEAL_BG, TEAL, lw=2.2)
    ax.text(0.5, 0.832, "Agent loop  (LLM)", ha="center", va="center", fontsize=14,
            color=TEAL, weight="bold")
    ax.text(0.5, 0.80, "Argo /v1: structured tool calls every turn  ·  Claude · GPT · Gemini",
            ha="center", va="center", fontsize=9.5, style="italic")
    ax.text(0.5, 0.772, f"starts with {know.get('core_tools', 0)} core + {know.get('meta_tools', 0)} "
                        "search/load tools; loads the rest on demand",
            ha="center", va="center", fontsize=9.5, style="italic")

    # Knowledge, beside the agent
    box(ax, 0.815, 0.745, 0.165, 0.115, COPPER_BG, COPPER, lw=1.6)
    ax.text(0.8975, 0.835, "Knowledge", ha="center", va="center", fontsize=11, color=COPPER,
            weight="bold")
    ax.text(0.8975, 0.786, f"{know.get('capsules', 0)} technique capsules\n"
                           f"{know.get('skills', 0)} workflow skills\nhandbook RAG",
            ha="center", va="center", fontsize=8.8, linespacing=1.35)
    arrow(ax, 0.815, 0.80, 0.782, 0.80, color=COPPER)

    # 3. Deterministic layer
    arrow(ax, 0.47, 0.745, 0.47, 0.685)
    ax.text(0.485, 0.716, "tool call", ha="left", va="center", fontsize=9.5)
    arrow(ax, 0.60, 0.685, 0.60, 0.745, color=RED, ls=(0, (4, 3)))
    ax.text(0.615, 0.716, "refused → \"NOT run\"; correction", ha="left", va="center",
            fontsize=9.5, color=RED)
    box(ax, 0.06, 0.435, 0.88, 0.25, GREEN_BG, GREEN, lw=3.0)
    ax.text(0.5, 0.655, "DETERMINISTIC TOOL LAYER", ha="center", va="center", fontsize=15,
            color=GREEN, weight="bold")
    ax.text(0.5, 0.627, "one execution chokepoint: integrity enforced in code, not in the prompt",
            ha="center", va="center", fontsize=10, color=GREEN, style="italic")
    left = ["ledger: no result without an executed tool call",
            "human approval: delete · stop process · submit job",
            "raw data write-protected; network tier + scope gate"]
    right = ["handbook lint before a run, output verifiers after",
             "honest status: stale or empty output is never \"success\"",
             "reports lead with a verdict (PASS / LOOK / FAIL)"]
    for col, items in ((0.085, left), (0.52, right)):
        for k, t in enumerate(items):
            ax.text(col, 0.585 - 0.052 * k, "•  " + t, ha="left", va="top", fontsize=9.6,
                    linespacing=1.2)

    # 4. MCP servers
    ax.text(0.5, 0.232, f"{len(servers)} MCP servers  ·  {total} tools", ha="center", va="center",
            fontsize=10.5, style="italic")
    n = len(servers)
    gap = 0.012
    w = (0.88 - gap * (n - 1)) / n
    for i, (name, cnt) in enumerate(servers):
        x = 0.06 + i * (w + gap)
        title, sub = SERVER_LABEL.get(name, (name, ""))
        box(ax, x, 0.255, w, 0.13, GREY_BG, INK, lw=1.4)
        ax.text(x + w / 2, 0.36, title, ha="center", va="center", fontsize=11, weight="bold")
        ax.text(x + w / 2, 0.333, f"{cnt} tools", ha="center", va="center", fontsize=9.5)
        ax.text(x + w / 2, 0.286, sub, ha="center", va="center", fontsize=7.2, color=MUTED,
                linespacing=1.2)
        arrow(ax, x + w / 2, 0.435, x + w / 2, 0.385, lw=1.2)

    # 5. Resources
    res = ["Beamline data hosts\n(SSH, fail-closed locality)", "Native MIDAS env\nCPU / GPU",
           "GSAS-II · TomoPy ·\ncohere · synthesis", "EPICS IOC\n(motors)",
           "Batch queues\nPBS · Slurm · ALCF"]
    rw = (0.88 - 0.015 * 4) / 5
    for i, t in enumerate(res):
        x = 0.06 + i * (rw + 0.015)
        box(ax, x, 0.085, rw, 0.11, "#f8f5ef", "#7a5a2e", lw=1.4)
        ax.text(x + rw / 2, 0.14, t, ha="center", va="center", fontsize=9, linespacing=1.3)
    arrow(ax, 0.5, 0.215, 0.5, 0.195, lw=1.4)
    ax.text(0.5, 0.045, "real detector data in, manifest-logged results out", ha="center",
            va="center", fontsize=10, style="italic", color="#5a4524")

    fig.savefig(str(BASE) + ".pdf")
    fig.savefig(str(BASE) + ".png", dpi=300)
    fig.savefig(str(BASE) + ".svg", format="svg")


if __name__ == "__main__":
    if "--refresh" in sys.argv or not CSV.exists():
        refresh()
    draw()
