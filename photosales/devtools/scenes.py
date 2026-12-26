"""見本用のイラスト。実在の人物は使わない。"""

import random

SKIN = ["#D9A27C", "#E8BC98", "#B97E58", "#F0CBA8"]
SHIRT = ["#FFFFFF", "#F6F1E1", "#DCEBF5"]
CAP = ["#D63A2E", "#2C6FB7", "#F2B705", "#3C8A57"]


def _child(r, x, y, s):
    skin, shirt, cap = r.choice(SKIN), r.choice(SHIRT), r.choice(CAP)
    up = r.choice([-1, 1])
    return f"""<g transform="translate({x} {y}) scale({s})">
<path d="M-6 0 L-{r.randint(6, 16)} 26 M6 0 L{r.randint(6, 16)} 26" stroke="{skin}" stroke-width="7" stroke-linecap="round"/>
<path d="M-8 -26 L-{r.randint(16, 24)} {-26 + up * 18} M8 -26 L{r.randint(16, 24)} {-26 - up * 18}" stroke="{skin}" stroke-width="6" stroke-linecap="round"/>
<rect x="-11" y="-34" width="22" height="28" rx="6" fill="{shirt}"/><rect x="-11" y="-10" width="22" height="13" rx="4" fill="#27405E"/>
<circle cx="0" cy="-46" r="12" fill="{skin}"/><path d="M-13 -48 a13 13 0 0 1 26 0 z" fill="{cap}"/><rect x="6" y="-50" width="13" height="4" rx="2" fill="{cap}"/>
</g>"""


def _yard(r, w, h):
    y = int(h * r.uniform(.42, .56))
    flags = "".join(
        f'<rect x="{i * w / 9 + 8:.0f}" y="{h * .06 + 14 * (1 - abs(i - 4.5) / 4.5):.0f}" width="26" height="18" '
        f'fill="{r.choice(CAP + ["#FFFFFF"])}"/>' for i in range(9)
    )
    return f"""<rect width="{w}" height="{h}" fill="{r.choice(["#A9D5EA", "#BFE0EE", "#9CCBE4"])}"/>
<path d="M0 {y - 20} q{w / 4} -46 {w / 2} -10 t{w / 2} -6 V{h} H0 z" fill="#5E8F5A"/>
<rect y="{y}" width="{w}" height="{h}" fill="#D8B98A"/>{flags}
<path d="M0 {h * .86} Q{w / 2} {h * .74} {w} {h * .88}" stroke="#FFFFFF" stroke-width="6" fill="none"/>"""


def _hall(r, w, h):
    y = int(h * .62)
    return f"""<rect width="{w}" height="{h}" fill="#F3E3C3"/><rect y="{y}" width="{w}" height="{h}" fill="#B98754"/>
<path d="M0 0 H{w} V{h * .12} Q{w / 2} {h * .24} 0 {h * .12} z" fill="#8E2F3C"/>
<path d="M0 0 H{w * .13} Q{w * .1} {h * .4} {w * .03} {y} H0 z M{w} 0 H{w * .87} Q{w * .9} {h * .4} {w * .97} {y} H{w} z" fill="#A53A49"/>"""


def scene(seed, *, kind="yard"):
    """SVGの文字列。3枚に1枚は縦長にする。"""
    r = random.Random(seed)
    w, h = (400, 600) if seed % 3 == 0 else (600, 400)
    body = (_yard if kind == "yard" else _hall)(r, w, h)
    n = r.randint(1, 4)
    scale = h / 400 * r.uniform(1.3, 1.9) / (1 + n * .08)
    kids = "".join(
        _child(r, w * (i + .5) / n + r.randint(-14, 14), h * r.uniform(.76, .88), round(scale, 2)) for i in range(n)
    )
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="{w * 4}" height="{h * 4}" viewBox="0 0 {w} {h}">{body}{kids}</svg>'
