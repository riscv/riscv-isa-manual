#!/usr/bin/env python3
"""Create the normative rules of standards documents from their tag files.

Every normative tag (an AsciiDoc anchor whose name starts with "norm:") is one normative rule.
The rule's name is the tag's name without the "norm:" prefix. The tags.rb Asciidoctor backend
writes the tag files. The text of a rule is the AsciiDoc source of its tag.

The JSON output lists the rules (see norm-rules-schema.json). The AsciiDoc output shows
them in the section structure of the documents. Convert it with Asciidoctor, the
external_xrefs.rb extension, and the extensions of the standards documents, such as their
inline macros.
"""

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass

NORM_PREFIX = "norm:"

# AsciiDoc section level of a chapter. Level 0 sections are parts (e.g., the volumes of a book).
CHAPTER_LEVEL = 1

# The AsciiDoc output has a heading for each section down to this level. It shows the rules of
# deeper sections under their section at this level.
TABLE_LEVEL = 2


@dataclass(frozen=True)
class Section:
    # Unique key for the section (titles such as "Introduction" can repeat).
    key: str
    level: int
    title: str
    # Document order.
    order: int


@dataclass(frozen=True)
class Rule:
    name: str
    text: str
    chapter_name: str
    # The sections of the rule, from the outermost down to TABLE_LEVEL.
    sections: tuple[Section, ...]
    tag_filename: str
    url: str


def fail(msg: str):
    sys.exit(f"create_normative_rules.py: ERROR: {msg}")


def tag_sections(tag_fname: str, root: dict) -> dict[str, tuple[str, tuple[Section, ...]]]:
    """Map each tag to its chapter title and its sections down to TABLE_LEVEL.

    The chapter is the nearest enclosing section of level CHAPTER_LEVEL. A tag outside any chapter (e.g., directly in a
    part or in the preamble) uses its nearest enclosing section.
    """
    result: dict[str, tuple[str, tuple[Section, ...]]] = {}
    order = 0

    def walk(section: dict, path: tuple[Section, ...], chapter: str, nearest: str):
        nonlocal order
        if section is not root:
            nearest = section["title"]
            if section["level"] == CHAPTER_LEVEL:
                chapter = section["title"]
            if section["level"] <= TABLE_LEVEL:
                order += 1
                path = (*path, Section(f"{tag_fname}#{section['id']}", section["level"], section["title"], order))
        for tag in section["tags"]:
            result[tag] = (chapter or nearest, path)
        for child in section["children"]:
            walk(child, path, chapter, nearest)

    walk(root, (), "", "")
    return result


def load_rules(tag_fnames: list[str], urls: dict[str, str]) -> list[Rule]:
    """Return the rules of the tag files, in the order of the files and in document order in each file."""
    rules: list[Rule] = []
    tag2fname: dict[str, str] = {}
    for tag_fname in tag_fnames:
        if tag_fname not in urls:
            fail(f"No -tag2url for tag file {tag_fname}")
        with open(tag_fname, encoding="utf-8") as f:
            data = json.load(f)
        sections = tag_sections(tag_fname, data["sections"])
        for tag, text in data["tags"].items():
            if not tag.startswith(NORM_PREFIX):
                fail(f"Tag {tag} in {tag_fname} doesn't start with {NORM_PREFIX!r}")
            if tag in tag2fname:
                fail(f"Tag {tag} in {tag_fname} is also in {tag2fname[tag]}")
            tag2fname[tag] = tag_fname
            chapter_name, path = sections[tag]
            rules.append(Rule(tag.removeprefix(NORM_PREFIX), text, chapter_name, path, tag_fname, urls[tag_fname]))
    return rules


def to_json(rules: list[Rule]) -> str:
    entries = [
        {
            "name": r.name,
            "chapter_name": r.chapter_name,
            "text": r.text,
            "tag_filename": r.tag_filename,
            "stds_doc_url": r.url,
        }
        for r in rules
    ]
    return json.dumps({"normative_rules": entries}, indent=2, ensure_ascii=False) + "\n"


def count(n: int) -> str:
    return f"{n} Normative Rule{'' if n == 1 else 's'}"


def to_adoc(rules: list[Rule], layout: str = "table") -> str:
    """Show the rules in the section structure of their documents.

    layout="table" puts each section's rules in a two-column table (used for HTML).
    layout="blocks" puts each rule in document flow under a discrete heading so asciidoctor-pdf
    can split multi-page rules and tagged tables across page boundaries.
    """
    files = list(dict.fromkeys(r.tag_filename for r in rules))
    groups: dict[tuple[Section, ...], list[Rule]] = {}
    for r in rules:
        groups.setdefault(r.sections, []).append(r)
    # A section's own rules come before its subsections, also if the document has them after the subsections.
    order = sorted(groups, key=lambda p: (files.index(groups[p][0].tag_filename), p[-1].order if p else 0))
    counts = Counter(s for r in rules for s in r.sections)

    lines = ["= Normative Rules", ":doctype: book", ":toc: left", f":toclevels: {TABLE_LEVEL}", ":data-uri:",
             ":source-highlighter: rouge"]
    urls = {r.url for r in rules}
    if layout == "blocks":
        if len(urls) > 1:
            fail("layout='blocks' requires all rules to share one -tag2url document URL")
        if urls:
            lines.append(f":external-xrefs-url: {next(iter(urls))}")
    lines.append("")

    if layout == "table":
        # Rule text can contain tables, so use a table delimiter that is longer than any line
        # of "=" in the text, and a cell separator other than "|".
        longest = max((len(ln) for r in rules for ln in r.text.splitlines() if ln.strip("|!=") == ""), default=0)
        delimiter = "|" + "=" * max(4, longest)
        # Rule names have no spaces, so let them break anywhere in HTML. Otherwise long names make the name column too wide.
        lines += ["ifdef::backend-html5[]", "++++",
                  "<style>table.norm-rules > tbody > tr > td:first-child { overflow-wrap: anywhere; }</style>",
                  "++++", "endif::[]", ""]

    lines += [count(len(rules)), ""]
    previous: tuple[Section, ...] = ()
    for path in order:
        # Add the headings of the sections that the previous group is not in.
        same = next((i for i, (a, b) in enumerate(zip(path, previous)) if a != b), min(len(path), len(previous)))
        for section in path[same:]:
            # A level 0 section is a part of the book.
            lines += [f"{'=' * (section.level + 1)} {section.title}", "", count(counts[section]), ""]
        previous = path

        if layout == "table":
            lines += ['[.norm-rules,cols="1,4",options="header",separator=¦]', delimiter, "¦Name ¦Text", ""]
            for r in groups[path]:
                lines += [
                    # The name links to the rule in the standards document.
                    f"¦[[{r.name}]]link:{r.url}#{NORM_PREFIX}{r.name}[{r.name}]",
                    # Cross references in the text link to the standards document.
                    f"a¦:external-xrefs-url: {r.url}",
                    "",
                    r.text or "(No text available)",
                    "",
                ]
            lines += [delimiter, ""]
        else:
            section_rules = groups[path]
            for idx, r in enumerate(section_rules):
                lines += [
                    "[discrete]",
                    f"==== [[{r.name}]]link:{r.url}#{NORM_PREFIX}{r.name}[{r.name}]",
                    "",
                    r.text or "(No text available)",
                    "",
                ]
                if idx + 1 < len(section_rules):
                    lines += ["'''", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Create the normative rules of standards documents from their tag files.")
    parser.add_argument("-j", action="store_const", const="json", dest="output", default="json",
                        help="Write JSON (default)")
    parser.add_argument("--adoc", action="store_const", const="adoc", dest="output",
                        help="Write AsciiDoc, to convert to HTML/PDF with Asciidoctor")
    parser.add_argument("--layout", choices=("table", "blocks"), default="table",
                        help="AsciiDoc layout: 'table' (default, for HTML) or 'blocks' (for PDF)")
    parser.add_argument("-t", action="append", dest="tag_fnames", metavar="fname", required=True,
                        help="Tag file (JSON) from the tags.rb backend")
    parser.add_argument("-tag2url", action="append", nargs=2, dest="urls", metavar=("tag-fname", "url"), required=True,
                        help="URL of the standards document of a tag file")
    parser.add_argument("output_fname", help="Output filename")
    args = parser.parse_args()

    rules = load_rules(args.tag_fnames, dict(args.urls))
    rendered = to_json(rules) if args.output == "json" else to_adoc(rules, layout=args.layout)
    with open(args.output_fname, "w", encoding="utf-8") as f:
        f.write(rendered)


if __name__ == "__main__":
    main()
