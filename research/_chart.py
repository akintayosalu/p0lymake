"""House style for the report's static figures (light background, fixed series colours).

Colours are fixed in order and never encode good or bad; a zero line shows the sign.
Figures are 1600 x 900 px at 160 dpi.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import matplotlib as mpl
from matplotlib.axes import Axes
from matplotlib.figure import Figure

__all__ = [
    "COLORS",
    "SECONDARY",
    "TEXT",
    "new_figure",
    "save",
    "style_axes",
    "subtitle",
    "zero_line",
]

COLORS = ("#257de0", "#f47230", "#00b894", "#6a4ce2")
TEXT = "#191919"
SECONDARY = "#666666"
GRID = "#e5e5e5"
DPI = 160
SIZE = (1600 / DPI, 900 / DPI)

mpl.rcParams.update(
    {
        "font.size": 10,
        "font.family": "DejaVu Sans",
        "text.color": TEXT,
        "axes.labelcolor": TEXT,
        "axes.titlecolor": TEXT,
        "axes.titlesize": 11,
        "axes.edgecolor": "#cccccc",
        "axes.linewidth": 0.8,
        "xtick.color": SECONDARY,
        "ytick.color": SECONDARY,
        "figure.facecolor": "white",
        "axes.facecolor": "white",
        "savefig.facecolor": "white",
        "legend.frameon": False,
        "lines.linewidth": 2,
        "text.parse_math": False,
    }
)


def new_figure(title: str, ncols: int = 1) -> tuple[Figure, list[Axes]]:
    """A figure with ``ncols`` side-by-side axes and a finding-style title."""
    fig = Figure(figsize=SIZE, dpi=DPI, layout="constrained")
    axes = [fig.add_subplot(1, ncols, i + 1) for i in range(ncols)]
    for ax in axes:
        style_axes(ax)
    fig.suptitle(
        textwrap.fill(title, 90), fontsize=14, fontweight="bold", color=TEXT, x=0.01, ha="left"
    )
    return fig, axes


def subtitle(ax: Axes, text: str) -> None:
    """A secondary-colour note above ``ax``, wrapped to the panel's width."""
    width = max(40, int(ax.get_position().width * 140))
    ax.set_title(textwrap.fill(text, width), loc="left", color=SECONDARY, fontsize=10)


def style_axes(ax: Axes) -> None:
    ax.grid(True, color=GRID, linewidth=0.7)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)


def zero_line(ax: Axes, horizontal: bool = True) -> None:
    if horizontal:
        ax.axhline(0, color=SECONDARY, linewidth=1, zorder=1)
    else:
        ax.axvline(0, color=SECONDARY, linewidth=1, zorder=1)


def save(fig: Figure, out_dir: Path, name: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{name}.png"
    fig.savefig(path, dpi=DPI)
    return path
