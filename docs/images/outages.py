#!/usr/bin/env python3
"""Draws outages.svg from the table in the README.

    python3 docs/images/outages.py

Run it after changing the table. A unit test compares the two.
"""

import re
from pathlib import Path

HERE = Path(__file__).parent
README = HERE.parent.parent / "README.md"
CHART = HERE / "outages.svg"

WIDTH, TOP, ROW, BAR = 840, 72, 29, 15
AXIS = 326  # where the bars begin
LONGEST = 420

HEAD = """\
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" \
aria-labelledby="title">
  <title id="title">Seconds without sending, for each kind of failure</title>
  <style>
    svg {{ --back: #f6f8fa; --edge: #d1d9e0; --ink: #1f2328; --soft: #59636e; --bar: #0969da }}
    @media (prefers-color-scheme: dark) {{
      svg {{ --back: #151b23; --edge: #3d444d; --ink: #f0f6fc; --soft: #9198a1; --bar: #4493f8 }}
    }}
    text {{ font: 14px -apple-system, "Segoe UI", "Noto Sans", Helvetica, Arial, sans-serif; \
fill: var(--ink) }}
    .title {{ font-size: 16px; font-weight: 600 }}
    .event {{ text-anchor: end }}
    .value {{ font-weight: 600; font-variant-numeric: tabular-nums }}
    path {{ fill: var(--bar) }}
    line {{ stroke: var(--soft) }}
  </style>
  <rect x=".5" y=".5" width="{card_width}" height="{card_height}" rx="14" fill="var(--back)" \
stroke="var(--edge)"/>
  <text class="title" x="28" y="42">For how long no mail could be sent</text>
"""


def outages(readme):
    """Name and seconds of every row, in the order of the table."""
    return [
        (name, int(seconds))
        for name, seconds in re.findall(r"^\| ([^|]+) \| (\d+) s \| \d+ s \|", readme, re.M)
    ]


def draw(rows):
    height = TOP + ROW * len(rows) + 22
    parts = [HEAD.format(width=WIDTH, height=height, card_width=WIDTH - 1, card_height=height - 1)]
    scale = LONGEST / max(seconds for _, seconds in rows)
    for index, (name, seconds) in enumerate(rows):
        y = TOP + index * ROW
        length = max(round(seconds * scale), 2)
        curve = min(4, length)
        parts.append(
            f'  <text class="event" x="{AXIS - 12}" y="{y + 12}">{name}</text>\n'
            f'  <path d="M{AXIS} {y}h{length - curve}q{curve} 0 {curve} {curve}v{BAR - 2 * curve}'
            f'q0 {curve} -{curve} {curve}h-{length - curve}z"/>\n'
            f'  <text class="value" x="{AXIS + length + 9}" y="{y + 12}">{seconds} s</text>\n'
        )
    bottom = TOP + ROW * (len(rows) - 1) + BAR
    parts.append(f'  <line x1="{AXIS}" y1="{TOP - 7}" x2="{AXIS}" y2="{bottom + 7}"/>\n</svg>\n')
    return "".join(parts)


if __name__ == "__main__":
    CHART.write_text(draw(outages(README.read_text())))
