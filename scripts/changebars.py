#!/usr/bin/env python3
"""Add change bars to a RISC-V ISA manual PDF by diffing it against an older release.

Usage: changebars.py OLD.pdf NEW.pdf OUT.pdf [--json report.json] [--label TEXT]
       changebars.py --summary report.json BASE   (Markdown for a CI job summary)

The text of both PDFs is compared in reading order, leaving out the title page,
the generated table of contents, and running headers and footers. A red bar is
drawn in the left margin of NEW next to every line holding inserted or changed
words; a short red tick marks the point where text was removed.

Generated text that changes on every build is masked so it never draws a bar:
the release revnumber (cover and citation) and multi-level section numbers or
Figure/Table/Listing/Example/Section/Chapter numbers, which shift when something
is added earlier in the book.

Known limits: diagrams and images are compared only through their text labels,
so a change to a WaveDrom edge or a bytefield divider with identical labels
draws no bar; repeated table headers that move to another page can draw a bar.

Needs PyMuPDF and git (the line pass uses git's histogram diff).
"""
import argparse, difflib, hashlib, json, os, re, subprocess, sys, tempfile, time
import fitz  # PyMuPDF

BAR_RGB = (0.80, 0.10, 0.10)
BAR_W = 2.2
HEADER_FRAC, FOOTER_FRAC = 0.034, 0.965   # running header/footer bands, as page-height fractions
MAX_WORD_REGION = 20000                   # above this many tokens, bar the whole region
MAX_WORD_HEIGHT = 60                      # taller words are watermarks (draft builds print a 138 pt "DRAFT")

REV = re.compile(r"Version\s+(\d{8})")
XREF_WORDS = {"Figure", "Table", "Listing", "Example", "Section", "Chapter"}
NUM = re.compile(r"^\(?\d+(?:\.\d+)*[.,:;)]*$")
HEADNUM = re.compile(r"^\d+(?:\.\d+)+\.$")    # 3.1.6.3. (multi-level only)
FLAGS = (fitz.TEXTFLAGS_WORDS & ~fitz.TEXT_PRESERVE_LIGATURES)


def front_matter_pages(doc):
    """Title page plus the generated table of contents, from the outline."""
    skip = {0}
    toc = doc.get_toc()
    for i, (lvl, title, page) in enumerate(toc):
        if lvl == 1 and title.strip().lower() == "table of contents":
            end = next((p for l, _, p in toc[i + 1:] if p > page), page + 1)
            skip.update(range(page - 1, end - 1))
    return skip


def extract(doc):
    """lines: [page, Rect]; toks: [(word, line_index)] in reading order."""
    m = REV.search(doc[0].get_text())
    rev = re.compile(r"^%s(?:-[a-z]+)?\W*$" % m.group(1)) if m else None
    skip = front_matter_pages(doc)
    lines, toks = [], []
    for pno, page in enumerate(doc):
        if pno in skip:
            continue
        h = page.rect.height
        top, bot = h * HEADER_FRAC, h * FOOTER_FRAC
        cur, prev = None, ""
        for x0, y0, x1, y1, w, b, l, _ in page.get_text("words", flags=FLAGS):
            ym = (y0 + y1) / 2
            if ym < top or ym > bot or y1 - y0 > MAX_WORD_HEIGHT:
                continue
            key = (b, l)
            if key != cur:
                cur = key
                lines.append([pno, fitz.Rect(x0, y0, x1, y1)])
                starts = True
            else:
                lines[-1][1] |= fitz.Rect(x0, y0, x1, y1)
                starts = False
            if rev and rev.match(w):
                w = "<REV>"
            elif (prev in XREF_WORDS and NUM.match(w)) or (starts and HEADNUM.match(w)):
                w = "<N>"
            prev = w
            # split after hyphens so "RISC-V" and a wrapped "RISC-" / "V" compare equal
            for part in re.findall(r"[^-]*-|[^-]+", w) or [w]:
                toks.append((part, len(lines) - 1))
    return lines, toks


def git_line_diff(a, b):
    """Changed line regions [(i1, i2, j1, j2)] via git's histogram diff."""
    with tempfile.TemporaryDirectory() as d:
        fa, fb = os.path.join(d, "a"), os.path.join(d, "b")
        for path, rows in ((fa, a), (fb, b)):
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(rows) + "\n" if rows else "")
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        r = subprocess.run(["git", "diff", "--no-index", "--no-ext-diff", "--histogram", "-U0",
                            "--inter-hunk-context=0", "--no-color", "a", "b"],
                           cwd=d, env=env, capture_output=True, text=True, encoding="utf-8")
        if r.returncode not in (0, 1):
            raise RuntimeError(f"git diff failed: {r.stderr.strip()}")
        out = r.stdout
    regions = []
    for m in re.finditer(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", out, re.M):
        s1, c1, s2, c2 = int(m[1]), int(m[2] or 1), int(m[3]), int(m[4] or 1)
        i1 = s1 - 1 if c1 else s1      # with a zero count git names the line before the change
        j1 = s2 - 1 if c2 else s2
        regions.append((i1, i1 + c1, j1, j1 + c2))
    return regions


def diff(old, new):
    (ol, ot), (nl, nt) = old, new

    def by_line(lines, toks):
        out = [[] for _ in lines]
        for k, (_, li) in enumerate(toks):
            out[li].append(k)
        return out

    obl, nbl = by_line(ol, ot), by_line(nl, nt)
    otext = [" ".join(ot[k][0] for k in ks) for ks in obl]
    ntext = [" ".join(nt[k][0] for k in ks) for ks in nbl]
    changed, ticks = set(), set()
    for i1, i2, j1, j2 in git_line_diff(otext, ntext):
        ow = [k for li in range(i1, i2) for k in obl[li]]
        nw = [k for li in range(j1, j2) for k in nbl[li]]
        if not nw:                                   # pure deletion: tick at the next line
            anchor = j1 if j1 < len(nl) else len(nl) - 1
            if anchor >= 0:
                ticks.add(anchor)
            continue
        if len(ow) + len(nw) > MAX_WORD_REGION or not ow:
            changed.update(range(j1, j2))
            continue
        sm = difflib.SequenceMatcher(None, [ot[k][0] for k in ow], [nt[k][0] for k in nw], autojunk=False)
        for t, a1, a2, b1, b2 in sm.get_opcodes():
            if t in ("replace", "insert"):
                changed.update(nt[nw[k]][1] for k in range(b1, b2))
            elif t == "delete":
                before = nt[nw[b1 - 1]][1] if b1 > 0 else None
                # at the region's end, the removal sits before the next surviving line
                after = nt[nw[b1]][1] if b1 < len(nw) else (j2 if j2 < len(nl) else None)
                if before is not None and before == after:
                    changed.add(before)              # removed from the middle of a line
                else:
                    ticks.add(after if after is not None else before)
    return changed, ticks - changed


def draw(doc, lines, changed, ticks):
    per_page = {}
    for li in changed:
        p, r = lines[li]
        per_page.setdefault(p, []).append([r.y0, r.y1])
    pages = set(per_page) | {lines[li][0] for li in ticks}
    left = {}
    for p, r in lines:
        if p in pages:
            left[p] = min(left.get(p, 1e9), r.x0)
    bar_x = {p: max(left.get(p, 48) - 10, 6) for p in pages}
    for p, spans in per_page.items():
        spans.sort()
        merged = [spans[0]]
        for a, b in spans[1:]:
            if a - merged[-1][1] <= 0.6 * (b - a):
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        shape = doc[p].new_shape()
        for a, b in merged:
            shape.draw_rect(fitz.Rect(bar_x[p], a - 1, bar_x[p] + BAR_W, b + 1))
        shape.finish(color=None, fill=BAR_RGB)
        shape.commit(overlay=True)
    for li in ticks:
        p, r = lines[li]
        x = bar_x[p]
        doc[p].draw_rect(fitz.Rect(x - 4, r.y0 - 1.5, x + BAR_W, r.y0 + 0.3), color=None, fill=BAR_RGB, overlay=True)
    return sorted(pages)


PAGE_LABEL = re.compile(r"\bPage\s+(\S+)\s*$")


def printed_page(page):
    """The page number printed in the running header ("... | Page 692"), else the physical one."""
    band = fitz.Rect(0, 0, page.rect.width, page.rect.height * HEADER_FRAC)
    for line in page.get_text("text", clip=band).splitlines():
        m = PAGE_LABEL.search(line.strip())
        if m:
            return m.group(1)
    return str(page.number + 1)


def index_entries(doc, lines, toks, changed, ticks):
    """One entry per section and page: where a run of changes starts, with a text snippet."""
    words = {}
    for w, li in toks:
        words.setdefault(li, []).append(w)
    outline = []
    for e in doc.get_toc(simple=False):
        dest = e[3] if len(e) > 3 and isinstance(e[3], dict) else {}
        to = dest.get("to")
        outline.append((e[2] - 1, to.y if to is not None else 0, e[1]))
    outline.sort()
    marks = sorted([(lines[li][0], lines[li][1].y0, li, "changed") for li in changed] +
                   [(lines[li][0], lines[li][1].y0, li, "removed") for li in ticks])
    entries, k = [], 0
    section = ""
    for p, y, li, kind in marks:
        while k < len(outline) and (outline[k][0], outline[k][1]) <= (p, y + 2):
            section = outline[k][2]
            k += 1
        if entries and entries[-1]["page"] == p and entries[-1]["section"] == section:
            entries[-1]["lines"] += 1
            continue
        clip = lines[li][1] + (-1, -1, 1, 1)
        text = " ".join(w[4] for w in doc[p].get_text("words", clip=clip, flags=FLAGS)
                        if w[3] - w[1] <= MAX_WORD_HEIGHT)
        entries.append({"page": p, "y": y, "section": section, "kind": kind, "lines": 1,
                        "label": printed_page(doc[p]), "text": text[:120]})
    return entries


FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs-resources", "fonts")
FONTS = {"head": "Montserrat-Medium.ttf", "body": "Petrona-Light.ttf"}   # the manual's own fonts


def load_fonts():
    """{role: (fitz.Font, fontfile or None)}; falls back to Helvetica if the repo fonts are missing."""
    out = {}
    for role, name in FONTS.items():
        path = os.path.join(FONT_DIR, name)
        if os.path.exists(path):
            out[role] = (fitz.Font(fontfile=path), path)
        else:
            out[role] = (fitz.Font("hebo" if role == "head" else "helv"), None)
    return out


def fit(text, width, size, font):
    if font.text_length(text, fontsize=size) <= width:
        return text
    while text and font.text_length(text + "...", fontsize=size) > width:
        text = text[:-1]
    return text.rstrip() + "..."


def add_index(doc, entries, label):
    """Insert clickable index pages after the title page; returns the number of pages added."""
    fonts = load_fonts()
    hf, hfile = fonts["head"]
    bf, bfile = fonts["body"]
    w, h = doc[0].rect.width, doc[0].rect.height
    top, bottom, row = 96, h - 60, 26
    per_page = int((bottom - top) // row)
    n_pages = max(1, -(-len(entries) // per_page))
    grey, dark = (0.38, 0.38, 0.38), (0.1, 0.1, 0.1)
    for i in range(n_pages):
        page = doc.new_page(1 + i, width=w, height=h)
        page.insert_font(fontname="cbH", fontfile=hfile) if hfile else None
        page.insert_font(fontname="cbB", fontfile=bfile) if bfile else None
        H = "cbH" if hfile else "hebo"
        B = "cbB" if bfile else "helv"

        def text(x, y, t, size, font, fname, color):
            page.insert_text((x, y), t, fontname=fname, fontsize=size, color=color)

        title = "Change index" + (f" ({i + 1} of {n_pages})" if n_pages > 1 else "")
        text(48, 54, title, 18, hf, H, BAR_RGB)
        text(48, 72, fit(label or "Changes since the previous release", w - 96, 9.5, bf), 9.5, bf, B, grey)
        text(48, 86, f"{len(entries)} entries. Select an entry to go to the change.", 9.5, bf, B, grey)
        y = top
        for e in entries[i * per_page:(i + 1) * per_page]:
            pg = f"page {e['label']}"
            what = "removed text near" if e["kind"] == "removed" else (f"{e['lines']} lines" if e["lines"] > 1 else "1 line")
            page.draw_rect(fitz.Rect(48, y + 1, 50.2, y + 23), color=None, fill=BAR_RGB)
            text(56, y + 10, fit(e["section"] or "(front matter)", w - 56 - 48 - 70, 9.5, hf), 9.5, hf, H, dark)
            text(w - 48 - hf.text_length(pg, fontsize=9.5), y + 10, pg, 9.5, hf, H, BAR_RGB)
            text(56, y + 21.5, fit(f"{what}: {e['text']}", w - 56 - 48, 8.5, bf), 8.5, bf, B, grey)
            page.insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(46, y - 1, w - 46, y + row - 2),
                              "page": e["page"] + n_pages, "to": fitz.Point(0, max(e["y"] - 30, 0)), "zoom": 0})
            y += row
    return n_pages


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def summary(report_path, base):
    """Markdown for a CI job summary, from a --json report."""
    with open(report_path) as f:
        r = json.load(f)
    pages = r["pages"]
    print(f"### Change bars against {base}\n")
    if not pages:
        print("No text differences." + (" The PDFs are identical." if r["identical"] else ""))
        return
    shown = ", ".join(map(str, pages[:60])) + (" ..." if len(pages) > 60 else "")
    print(f"{r['changed_lines']} changed lines and {r['deletion_marks']} deletion marks "
          f"on {len(pages)} pages: {shown}")


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--summary":
        return summary(sys.argv[2], sys.argv[3])
    ap = argparse.ArgumentParser()
    ap.add_argument("old"); ap.add_argument("new"); ap.add_argument("out")
    ap.add_argument("--json"); ap.add_argument("--label", help="note printed on the title page")
    a = ap.parse_args()
    t = time.time()
    rep = {"old": a.old, "new": a.new, "identical": False, "changed_lines": 0, "deletion_marks": 0, "pages": []}
    nd = fitz.open(a.new)
    if sha256(a.old) != sha256(a.new):
        new = extract(nd)
        changed, ticks = diff(extract(fitz.open(a.old)), new)
        pages = draw(nd, new[0], changed, ticks)
        entries = index_entries(nd, new[0], new[1], changed, ticks)
        rep.update(changed_lines=len(changed), deletion_marks=len(ticks), pages=[p + 1 for p in pages],
                   index=[{"page": e["label"], "section": e["section"], "kind": e["kind"],
                           "lines": e["lines"], "text": e["text"]} for e in entries])
        if entries:
            toc = nd.get_toc(simple=False)
            n = add_index(nd, entries, a.label)
            # outline: shift existing entries past the index pages, then add the index
            for e in toc:
                if e[2] > 1:
                    e[2] += n
                    if len(e) > 3 and isinstance(e[3], dict) and "page" in e[3]:
                        e[3]["page"] = e[2] - 1
            idx = [[1, f"Change index ({len(entries)} entries)", 2]]
            last = None
            for e in entries:
                if e["section"] != last:
                    idx.append([2, f"{e['section'] or '(front matter)'} (page {e['label']})", e["page"] + n + 1])
                    last = e["section"]
            nd.set_toc(toc[:1] + idx + toc[1:])
    else:
        rep["identical"] = True
    if a.label:
        r = nd[0].rect
        nd[0].insert_textbox(fitz.Rect(48, r.height - 82, r.width - 48, r.height - 40),
                             a.label + ("" if rep["pages"] else " (no differences)"),
                             fontsize=9, color=BAR_RGB, align=1)
    nd.save(a.out, garbage=3, deflate=True)
    rep["seconds"] = round(time.time() - t, 1)
    if a.json:
        with open(a.json, "w") as f:
            json.dump(rep, f, indent=1)
    shown = {k: v for k, v in rep.items() if k != "index"}
    shown["index_entries"] = len(rep.get("index", []))
    if len(rep["pages"]) >= 20:
        shown["pages"] = f"{len(rep['pages'])} pages"
    print(json.dumps(shown))


if __name__ == "__main__":
    main()
