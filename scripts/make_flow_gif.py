"""Draws docs/orchestrator_flow.gif: one real orchestrator run, step by step (the trace is from the 2026-12-02 eval of the
chained example, qwen3.5:9b via Ollama, mock live data). Regenerate with:  .venv/bin/python scripts/make_flow_gif.py"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
W, H = 1100, 640
FONT = next((p for p in ("/System/Library/Fonts/Helvetica.ttc", "/Library/Fonts/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf") if Path(p).exists()), None)


def font(size, bold=False):
    if not FONT:
        return ImageFont.load_default()
    try:
        return ImageFont.truetype(FONT, size, index=1 if bold and FONT.endswith(".ttc") else 0)
    except OSError:
        return ImageFont.truetype(FONT, size)


F, FB, FS, FT = font(15), font(16, True), font(13), font(21, True)
BG, INK, MUTE = (255, 255, 255), (30, 41, 59), (100, 116, 139)
IND, GRN, AMB, LINE = (79, 70, 229), (22, 163, 74), (217, 119, 6), (203, 213, 225)
NODES = {  # x, y, w, h, title
    "you": (30, 250, 150, 70, "You"),
    "orch": (330, 190, 270, 190, "Orchestrator (LLM)"),
    "docs": (790, 95, 280, 110, "Documents agent"),
    "live": (790, 255, 280, 110, "Live info agent"),
    "itin": (790, 405, 280, 130, "Itinerary agent"),
    "ver": (330, 440, 270, 100, "Verifier (code)"),
}
CHIP = {"docs": "tool: search_docs", "live": "tool: search_places", "itin": "tool: write_itinerary"}


def wrap(d, text, fnt, width):
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if d.textlength(t, font=fnt) <= width:
            cur = t
        else:
            lines.append(cur)
            cur = w
    return lines + ([cur] if cur else [])


def arrow(d, a, b, color, width=3, dashed=False):
    (x1, y1), (x2, y2) = a, b
    if dashed:
        n = 14
        for i in range(0, n, 2):
            d.line([(x1 + (x2 - x1) * i / n, y1 + (y2 - y1) * i / n), (x1 + (x2 - x1) * (i + 1) / n, y1 + (y2 - y1) * (i + 1) / n)], fill=color, width=width)
    else:
        d.line([a, b], fill=color, width=width)
    import math
    ang = math.atan2(y2 - y1, x2 - x1)
    for s in (-0.45, 0.45):
        d.line([b, (x2 - 14 * math.cos(ang + s), y2 - 14 * math.sin(ang + s))], fill=color, width=width)


def frame(step, total, title, caption, state, edges, notes, question):
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([20, 14, W - 20, 64], 12, fill=(238, 242, 255), outline=(199, 210, 254))
    d.text((36, 28), "Question:", font=FB, fill=IND)
    d.text((120, 29), question, font=F, fill=INK)
    # edges first (under the boxes)
    centre = {k: (v[0] + v[2] / 2, v[1] + v[3] / 2) for k, v in NODES.items()}
    right = lambda k: (NODES[k][0] + NODES[k][2], centre[k][1])
    left = lambda k: (NODES[k][0], centre[k][1])
    base = [("you", "orch", (180, 285), (330, 285)), ("orch", "docs", (600, 250), (790, 150)), ("orch", "live", (600, 285), (790, 310)),
            ("orch", "itin", (600, 330), (790, 470)), ("orch", "ver", (465, 380), (465, 440))]
    for a, b, p, q in base:
        arrow(d, p, q, LINE, 2)
    for key, color in edges:
        a, b = key.split(">")
        for ba, bb, p, q in base:
            if (ba, bb) == (a, b):
                arrow(d, p, q, color, 4)
            elif (ba, bb) == (b, a):
                arrow(d, q, p, color, 4, dashed=True)
        if key == "ver>orch":
            pass
    for k, (x, y, w, h, name) in NODES.items():
        st = state.get(k, "idle")
        outline, fill = {"idle": (LINE, (248, 250, 252)), "active": (IND, (238, 242, 255)), "done": (GRN, (240, 253, 244))}[st]
        d.rounded_rectangle([x, y, x + w, y + h], 14, fill=fill, outline=outline, width=4 if st == "active" else 2)
        d.text((x + 14, y + 10), name, font=FB, fill=INK)
        if st == "done":
            d.text((x + w - 48, y + 11), "done", font=FS, fill=GRN)
        if k in CHIP:
            d.rounded_rectangle([x + 14, y + h - 30, x + 14 + d.textlength(CHIP[k], font=FS) + 16, y + h - 8], 8, fill=(226, 232, 240))
            d.text((x + 22, y + h - 27), CHIP[k], font=FS, fill=MUTE)
        yy = y + 38
        for ln in notes.get(k, []):
            for part in wrap(d, ln, FS, w - 28):
                d.text((x + 14, yy), part, font=FS, fill=INK)
                yy += 17
    # caption
    d.rounded_rectangle([20, 548, W - 20, 632], 12, fill=(248, 250, 252), outline=LINE)
    d.text((36, 553), f"Step {step}/{total}: {title}", font=FT, fill=IND)
    for i, part in enumerate(wrap(d, caption, F, W - 80)[:2]):
        d.text((36, 584 + i * 20), part, font=F, fill=INK)
    return im


Q = "Find a vegetarian restaurant near my hotel and add dinner there at 7 PM on 2 December 2026 to my itinerary."
STEPS = [
    ("You ask", "The message goes to the orchestrator, a model that has no facts of its own. Its only tools are the three specialists.",
     {"you": "active", "orch": "active"}, [("you>orch", IND)], {"you": ["one message,", "two jobs"], "orch": ["tools: ask_documents,", "ask_live,", "ask_itinerary(read|add)"]}, 1700),
    ("It plans: the hotel address comes first", "A place search needs an address, so it cannot do both jobs at once. Call 1 of 9 (8.5 s): ask_documents(\"What is the address of my hotel in Tokyo?\")",
     {"orch": "active", "docs": "active"}, [("orch>docs", IND)], {"orch": ["Plan: look up the hotel,", "then search near it,", "then add the dinner."], "docs": ["asked: hotel address"]}, 2600),
    ("Documents agent finds it", "search_docs is prefetched, so a fresh result is always in front of the model. Answer with a citation marker: 2-14-5 Kabukicho, Shinjuku-ku, Tokyo [1].",
     {"docs": "done", "orch": "active"}, [("docs>orch", GRN)], {"docs": ["2-14-5 Kabukicho,", "Shinjuku-ku, Tokyo [1]"], "orch": ["has the address"]}, 2600),
    ("Second call, now with the address", "The orchestrator writes the fact into the next request: ask_live(\"Find a vegetarian restaurant near 2-14-5 Kabukicho, Shinjuku-ku...\").",
     {"orch": "active", "live": "active", "docs": "done"}, [("orch>live", IND)], {"orch": ["puts the address into", "the live request"], "live": ["asked: vegetarian place", "near that address"]}, 2600),
    ("Live agent searches places", "search_places returns two vegetarian places (mock data): Falafel Garden Shinjuku 4.2 stars, Ain Soph. Journey Shinjuku 4.5 stars.",
     {"live": "done", "docs": "done", "orch": "active"}, [("live>orch", GRN)], {"live": ["Falafel Garden 4.2", "Ain Soph. Journey 4.5"], "orch": ["picks the best-rated:", "Ain Soph. Journey"]}, 2600),
    ("Third call: the change", "ask_itinerary(mode \"add\", \"Add dinner at Ain Soph. Journey Shinjuku on 2026-12-02 at 19:00\"). Mode add forces the first step to be write_itinerary.",
     {"orch": "active", "itin": "active", "docs": "done", "live": "done"}, [("orch>itin", IND)], {"orch": ["mode \"add\" =", "forced write"], "itin": ["asked: add dinner,", "2026-12-02 19:00"]}, 2600),
    ("Itinerary agent writes it", "write_itinerary succeeds, an undo id is stored, and the app emits itinerary_updated. This is the only place the plan can change.",
     {"itin": "done", "docs": "done", "live": "done", "orch": "active"}, [("itin>orch", GRN)], {"itin": ["created: Dinner at", "Ain Soph, 19:00", "(undo available)"], "orch": ["result says it", "changed"]}, 2600),
    ("Orchestrator answers", "It writes the final answer from the three results, keeping the [3] citation marker, and streams it. It may say the plan changed only because the result says so.",
     {"orch": "active", "docs": "done", "live": "done", "itin": "done"}, [("orch>ver", IND)], {"orch": ["I've added dinner at", "Ain Soph. Journey (best", "rated) for 2 Dec, 7 PM [3]"]}, 2600),
    ("Verifier checks it (no LLM)", "Code checks that each [n] marker is supported by its passage and that a claimed change really happened. Total: 9 LLM calls, about 96 s on a local 9B model.",
     {"ver": "done", "orch": "done", "docs": "done", "live": "done", "itin": "done"}, [], {"ver": ["citations ok", "plan really changed", "undo available"]}, 4200),
]
frames, durs, memo = [], [], {}
for i, (title, cap, state, edges, notes, ms) in enumerate(STEPS, 1):
    memo.update(notes)  # a box keeps what it last said, so finished agents still show their result
    frames.append(frame(i, len(STEPS), title, cap, state, edges, dict(memo), Q))
    durs.append(ms)
out = ROOT / "docs" / "orchestrator_flow.gif"
frames[0].save(out, save_all=True, append_images=frames[1:], duration=durs, loop=0, optimize=True, disposal=2)
print(f"wrote {out} ({out.stat().st_size // 1024} KB, {len(frames)} frames)")
