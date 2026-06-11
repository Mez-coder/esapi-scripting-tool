"""
Parse Varian's cached ESAPI documentation HTML into JSONL entries.

Reads:   cache/<version>/raw/*.html  (produced by 1_crawl.py)
Writes:  build/<version>/entries.jsonl

Each input page is one type. Each page produces:
  - one type entry (kind=class|struct|interface|enum)
  - many member entries (one per property, method, field, event, constructor, operator)

Usage:
    python extraction/2_parse.py --version 16.1
    python extraction/2_parse.py --version 16.1 --limit 5   # parse first 5 pages only
"""

import argparse
import json
import re
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional

from bs4 import BeautifulSoup, Tag, NavigableString

REPO_ROOT = Path(__file__).resolve().parent.parent
CACHE_ROOT = REPO_ROOT / "cache"
BUILD_ROOT = REPO_ROOT / "build"


# ---------------------------------------------------------------------------
# Schema. Mirrors what we agreed in the design discussion.
# ---------------------------------------------------------------------------
@dataclass
class Parameter:
    name: str
    type: str
    description: Optional[str] = None


@dataclass
class Entry:
    id: str                                 # fully-qualified doc-uid
    kind: str                               # class, struct, interface, enum, property, method, field, event, constructor, operator
    name: str
    declaring_type: Optional[str] = None    # short name, None for type-level entries
    namespace: Optional[str] = None
    assembly: Optional[str] = None
    signature: Optional[str] = None
    return_type: Optional[str] = None
    parameters: list[Parameter] = field(default_factory=list)
    summary: Optional[str] = None
    remarks: Optional[str] = None
    obsolete: bool = False
    obsolete_message: Optional[str] = None
    license_dependent: bool = False
    inherits_from: Optional[list[str]] = None        # ordered chain, types only
    derived_types: Optional[list[str]] = None        # types that inherit from this one
    implements: Optional[list[str]] = None
    inherited_members: Optional[list[str]] = None    # only on type entries
    see_also: list[str] = field(default_factory=list)         # internal Varian crefs
    see_also_external: list[str] = field(default_factory=list) # BCL / external crefs
    version: str = ""


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------
LICENSE_PREFIX_RE = re.compile(
    r"^\s*\[Availability of this (?:property|method|field|event|class) "
    r"depends on your Eclipse Scripting API license\]\s*"
)
OBSOLETE_ATTR_RE = re.compile(
    r"\[Obsolete(?:Attribute)?(?:\(\"(?P<msg>[^\"]*)\"[^)]*\))?\]"
)
INTERNAL_HREF_RE = re.compile(r"^VMS\.TPS\..+\.html$")


def text_of(el: Optional[Tag]) -> str:
    """Get cleaned text from an element."""
    if el is None:
        return ""
    return el.get_text(separator=" ", strip=True)


def normalize_type_string(s: str) -> str:
    """Tidy up generic type strings extracted from HTML tables.

    BeautifulSoup's text extraction inserts spaces at element boundaries, so
    'IEnumerable<Beam>' renders as 'IEnumerable < Beam >'. Collapse that.
    """
    if not s:
        return s
    # Remove spaces directly inside angle brackets.
    s = re.sub(r"\s*<\s*", "<", s)
    s = re.sub(r"\s*>\s*", ">", s)
    # Tidy up commas inside generics.
    s = re.sub(r"\s*,\s*", ", ", s)
    # Collapse any double-spaces that survived.
    s = re.sub(r"\s+", " ", s).strip()
    return s


def collect_xrefs(el: Tag) -> tuple[list[str], list[str]]:
    """Walk an element and pull out all <a class="xref"> targets.

    Returns (internal_refs, external_refs). Internal refs are Varian type
    docs; external refs are BCL or other external symbols (which appear as
    <span class="xref"> rather than <a>).
    """
    internal: set[str] = set()
    external: set[str] = set()

    for a in el.find_all("a", class_="xref"):
        href = a.get("href", "")
        if INTERNAL_HREF_RE.match(href):
            # Strip .html and any anchor fragment, store the doc-uid form.
            target = href.split("#", 1)[0].removesuffix(".html")
            internal.add(target)

    for sp in el.find_all("span", class_="xref"):
        txt = sp.get_text(strip=True)
        if txt:
            external.add(txt)

    return sorted(internal), sorted(external)


def collect_xrefs_excluding(el: Tag, exclude_classes: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """Like collect_xrefs but skips xrefs found inside elements with any of
    the given class names. Used for type-level collection so we don't
    duplicate inheritance/implements/inherited-members data into see_also."""
    internal: set[str] = set()
    external: set[str] = set()

    def in_excluded(node) -> bool:
        cur = node
        while cur is not None and isinstance(cur, Tag):
            classes = cur.get("class") or []
            # Also handle the DocFX 'classs="implements"' typo.
            extra = [cur.get("classs")] if cur.get("classs") else []
            if any(c in exclude_classes for c in (*classes, *extra)):
                return True
            cur = cur.parent
        return False

    for a in el.find_all("a", class_="xref"):
        if in_excluded(a):
            continue
        href = a.get("href", "")
        if INTERNAL_HREF_RE.match(href):
            target = href.split("#", 1)[0].removesuffix(".html")
            internal.add(target)

    for sp in el.find_all("span", class_="xref"):
        if in_excluded(sp):
            continue
        txt = sp.get_text(strip=True)
        if txt:
            external.add(txt)

    return sorted(internal), sorted(external)


def split_summary_and_obsolete(summary: str) -> tuple[str, bool, Optional[str], bool]:
    """Strip [Obsolete(...)] and [Availability ...] markers from a summary.

    Returns (cleaned_summary, obsolete, obsolete_message, license_dependent).
    """
    obsolete = False
    obsolete_msg: Optional[str] = None
    license_dep = False

    if summary is None:
        return "", False, None, False

    m = OBSOLETE_ATTR_RE.search(summary)
    if m:
        obsolete = True
        obsolete_msg = m.group("msg")
        summary = OBSOLETE_ATTR_RE.sub("", summary).strip()

    m = LICENSE_PREFIX_RE.match(summary)
    if m:
        license_dep = True
        summary = LICENSE_PREFIX_RE.sub("", summary).strip()

    return summary, obsolete, obsolete_msg, license_dep


def parse_signature_for_obsolete(sig: str) -> tuple[str, bool, Optional[str]]:
    """The Declaration code block sometimes carries [Obsolete(...)] above the
    actual C# signature. Split them out."""
    obsolete = False
    msg: Optional[str] = None

    lines = [ln for ln in sig.splitlines() if ln.strip()]
    cleaned: list[str] = []
    for ln in lines:
        m = OBSOLETE_ATTR_RE.search(ln)
        if m and not cleaned:
            obsolete = True
            msg = m.group("msg")
            continue
        cleaned.append(ln)
    return "\n".join(cleaned).strip(), obsolete, msg


def extract_return_type_from_signature(sig: str, kind: str) -> Optional[str]:
    """Pull the return / property type out of a C# signature line.

    Examples:
      'public IEnumerable<Beam> Beams { get; }'  -> 'IEnumerable<Beam>'
      'public string Id { get; set; }'           -> 'string'
      'public int? NumberOfFractions { get; }'   -> 'int?'
      'public void ClearCalculationModel(CalculationType calculationType)' -> 'void'
      'public Beam AddReferencePoint(bool target, ...)' -> 'Beam'
    """
    if not sig or kind in {"constructor", "field", "event"}:
        return None
    sig = sig.strip().splitlines()[-1].strip()  # last line if attributes preceded
    # Strip leading modifiers.
    modifiers = (
        "public", "private", "protected", "internal", "static",
        "virtual", "abstract", "sealed", "override", "readonly",
        "extern", "new", "async",
    )
    tokens = sig.split()
    while tokens and tokens[0] in modifiers:
        tokens.pop(0)
    if not tokens:
        return None

    if kind == "property":
        # Property: <type> <name> { get; ... }
        # Re-join then split on the property name (before the brace).
        rest = " ".join(tokens)
        brace = rest.find("{")
        if brace == -1:
            return None
        pre = rest[:brace].rstrip()
        # pre is "<type> <name>". The last whitespace-separated token outside
        # brackets is the name.
        return _take_type_before_last_identifier(pre)

    if kind in {"method", "operator"}:
        rest = " ".join(tokens)
        paren = rest.find("(")
        if paren == -1:
            return None
        pre = rest[:paren].rstrip()
        # pre is "<return_type> <name>".
        return _take_type_before_last_identifier(pre)

    return None


def _take_type_before_last_identifier(text: str) -> Optional[str]:
    """Given 'IEnumerable<Beam> Beams' return 'IEnumerable<Beam>'.

    Walk from the end, skipping characters until we hit a separator that's
    outside any angle-bracket nesting.
    """
    depth = 0
    for i in range(len(text) - 1, -1, -1):
        c = text[i]
        if c == ">":
            depth += 1
        elif c == "<":
            depth -= 1
        elif c == " " and depth == 0:
            return text[:i].rstrip()
    return text.strip() or None


# ---------------------------------------------------------------------------
# Parameter table parsing.
# ---------------------------------------------------------------------------
def parse_parameter_table(table: Tag) -> list[Parameter]:
    """Parse a 'Parameters' table into Parameter records.

    Expected columns: Type | Name | Description.
    """
    params: list[Parameter] = []
    body = table.find("tbody")
    if body is None:
        return params
    for tr in body.find_all("tr", recursive=False):
        cells = tr.find_all("td", recursive=False)
        if len(cells) < 2:
            continue
        type_str = normalize_type_string(text_of(cells[0]))
        name = text_of(cells[1]) if len(cells) >= 2 else ""
        desc = text_of(cells[2]) if len(cells) >= 3 else None
        params.append(Parameter(name=name, type=type_str, description=desc))
    return params


def find_section_table(member_root: list[Tag], heading_text: str) -> Optional[Tag]:
    """Among the elements between member <h4>s, find the table that follows a
    given <h5> heading (Parameters, Property Value, Returns, Field Value)."""
    found_heading = False
    for el in member_root:
        if not isinstance(el, Tag):
            continue
        if el.name == "h5" and heading_text.lower() in el.get_text(strip=True).lower():
            found_heading = True
            continue
        if found_heading:
            if el.name == "table":
                return el
            if el.name in {"h4", "h3", "h5"}:
                return None
    return None


def find_remarks(member_root: list[Tag]) -> Optional[str]:
    """Find a Remarks block within a member's elements."""
    for i, el in enumerate(member_root):
        if not isinstance(el, Tag):
            continue
        if el.name == "h5" and "remarks" in el.get_text(strip=True).lower():
            # The next div with class 'markdown' is the body.
            for nxt in member_root[i + 1:]:
                if isinstance(nxt, Tag) and nxt.name == "div" and "markdown" in (nxt.get("class") or []):
                    return text_of(nxt) or None
                if isinstance(nxt, Tag) and nxt.name in {"h4", "h3", "h5"}:
                    break
    return None


# ---------------------------------------------------------------------------
# Section walking.
# ---------------------------------------------------------------------------
SECTION_TO_KIND = {
    "constructors": "constructor",
    "fields": "field",
    "properties": "property",
    "methods": "method",
    "events": "event",
    "operators": "operator",
}


def slice_between(elements: list, start: int, stop_predicate) -> tuple[list, int]:
    """Return elements[start:next_stop] where next_stop is the first index
    (>= start) whose element matches stop_predicate. Also return that index."""
    j = start
    while j < len(elements) and not stop_predicate(elements[j]):
        j += 1
    return elements[start:j], j


def walk_members(article: Tag) -> list[tuple[str, Tag, list]]:
    """Walk the article body and yield (kind, h4_tag, member_elements) tuples.

    member_elements is the list of sibling elements between this <h4> and the
    next <h4> or <h3>.
    """
    out: list[tuple[str, Tag, list]] = []
    children = list(article.children)
    current_kind: Optional[str] = None

    # Walk linearly. h3 changes section, h4 starts a new member.
    i = 0
    while i < len(children):
        el = children[i]
        if isinstance(el, Tag) and el.name == "h3":
            sec_text = el.get_text(strip=True).lower().split()[0] if el.get_text(strip=True) else ""
            current_kind = SECTION_TO_KIND.get(sec_text)
            i += 1
            continue
        if isinstance(el, Tag) and el.name == "h4" and current_kind:
            def stop(e):
                return isinstance(e, Tag) and e.name in {"h3", "h4"}
            block, j = slice_between(children, i + 1, stop)
            out.append((current_kind, el, block))
            i = j
            continue
        i += 1

    return out


# ---------------------------------------------------------------------------
# Type-level extraction.
# ---------------------------------------------------------------------------
def parse_type_kind(article: Tag) -> str:
    """Class | Struct | Interface | Enum from the <h1>."""
    h1 = article.find("h1")
    if h1 is None:
        return "class"
    text = h1.get_text(strip=True).split()
    if not text:
        return "class"
    first = text[0].lower()
    return {"class": "class", "struct": "struct", "interface": "interface", "enum": "enum"}.get(first, "class")


def parse_inheritance(article: Tag) -> tuple[Optional[list[str]], list[str]]:
    """Read the Inheritance block. Return (chain_above_self, derived_types).

    The chain in the HTML is: level0 (root) ... levelN (self) ... level(N+1) (derived).
    We split at the level whose .xref is a <span> (no href) — that's `self`.
    """
    block = article.find("div", class_="inheritance")
    if block is None:
        return None, []

    chain: list[tuple[int, str, bool]] = []  # (level, name, is_self)
    for div in block.find_all("div", recursive=False):
        classes = div.get("class") or []
        level_class = next((c for c in classes if c.startswith("level")), None)
        if not level_class:
            continue
        level = int(level_class.removeprefix("level"))
        # If the type is a <span>, it's the self-row or an external (no-link) ref.
        # Self-row is identified by being the deepest with no children below it
        # being un-navigable... easier heuristic: it's the <span> whose level
        # is not 0 (level 0 is always System.Object as a span too).
        a = div.find("a", class_="xref")
        sp = div.find("span", class_="xref")
        name = (text_of(a) or text_of(sp)).strip()
        is_self = a is None and level > 0
        chain.append((level, name, is_self))

    # Find self.
    self_idx = next((i for i, (_, _, is_self) in enumerate(chain) if is_self), None)
    if self_idx is None:
        return None, []
    above = [name for _, name, _ in chain[:self_idx]]
    below = [name for _, name, _ in chain[self_idx + 1:]]
    return (above or None), below


def parse_implements(article: Tag) -> list[str]:
    """The Implements block. Note: typo in DocFX HTML — `classs` not `class`."""
    block = article.find("div", attrs={"classs": "implements"})
    if block is None:
        block = article.find("div", class_="implements")
    if block is None:
        return []
    items = []
    for d in block.find_all("div"):
        txt = text_of(d)
        if txt:
            items.append(txt)
    return items


def parse_inherited_members(article: Tag) -> list[str]:
    """Names of inherited members listed under 'Inherited Members'."""
    block = article.find("div", class_="inheritedMembers")
    if block is None:
        return []
    return [text_of(d) for d in block.find_all("div", recursive=False) if text_of(d)]


def parse_namespace_and_assembly(article: Tag) -> tuple[Optional[str], Optional[str]]:
    """The two <h6> blocks just above the Syntax heading."""
    namespace = None
    assembly = None
    for h6 in article.find_all("h6"):
        txt = h6.get_text(separator=" ", strip=True)
        if txt.lower().startswith("namespace"):
            # 'Namespace : VMS.TPS....'
            namespace = txt.split(":", 1)[1].strip() if ":" in txt else None
        elif txt.lower().startswith("assembly"):
            assembly = txt.split(":", 1)[1].strip() if ":" in txt else None
    return namespace, assembly


def parse_type_signature(article: Tag) -> Optional[str]:
    """The <pre><code> block right after the Syntax <h5>."""
    syntax_h5 = article.find("h5", id=lambda v: v and v.endswith("_syntax"))
    if syntax_h5 is None:
        return None
    sib = syntax_h5.find_next_sibling()
    if sib and sib.name == "div" and "codewrapper" in (sib.get("class") or []):
        code = sib.find("code")
        if code:
            return text_of(code)
    return None


# ---------------------------------------------------------------------------
# Page-level driver.
# ---------------------------------------------------------------------------
def parse_page(html: str, version: str) -> list[Entry]:
    """Parse one cached HTML page into Entry records."""
    soup = BeautifulSoup(html, "html.parser")
    article = soup.find("article", id="_content")
    if article is None:
        return []

    type_uid = article.get("data-uid")
    if not type_uid:
        return []

    # Skip namespace index pages structurally, regardless of filename. The
    # online crawler names them VMS.TPS.Common.Model.{API,Types}.html and the
    # CLI filters those out by name, but a local HTML dump may use different
    # filenames. A namespace page's <h1> reads "Namespace VMS.TPS...." and has
    # no member sections worth extracting.
    h1_first = ""
    h1_tag = article.find("h1")
    if h1_tag is not None:
        h1_words = h1_tag.get_text(strip=True).split()
        h1_first = h1_words[0].lower() if h1_words else ""
    if h1_first == "namespace":
        return []

    namespace, assembly = parse_namespace_and_assembly(article)
    type_kind = parse_type_kind(article)
    type_signature = parse_type_signature(article)
    inherits, derived = parse_inheritance(article)
    implements = parse_implements(article)
    inherited_members = parse_inherited_members(article)

    summary_div = article.find("div", class_="markdown level0 summary")
    summary_text, obsolete_t, obsolete_msg_t, license_dep_t = split_summary_and_obsolete(text_of(summary_div))
    sig_clean, obsolete_from_sig, obsolete_msg_from_sig = parse_signature_for_obsolete(type_signature or "")
    if obsolete_from_sig:
        obsolete_t = True
        obsolete_msg_t = obsolete_msg_from_sig
    type_signature = sig_clean or type_signature

    type_internal, type_external = collect_xrefs_excluding(
        article,
        exclude_classes=("inheritance", "implements", "inheritedMembers"),
    )
    # Self-references are not useful as see_also.
    type_internal = [x for x in type_internal if x != type_uid]

    # Type entry.
    short_name = type_uid.rsplit(".", 1)[-1]
    type_entry = Entry(
        id=type_uid,
        kind=type_kind,
        name=short_name,
        namespace=namespace,
        assembly=assembly,
        signature=type_signature,
        summary=summary_text or None,
        obsolete=obsolete_t,
        obsolete_message=obsolete_msg_t,
        license_dependent=license_dep_t,
        inherits_from=inherits,
        derived_types=derived or None,
        implements=implements or None,
        inherited_members=inherited_members or None,
        see_also=type_internal,
        see_also_external=type_external,
        version=version,
    )

    entries: list[Entry] = [type_entry]

    # Member entries.
    for kind, h4, member_block in walk_members(article):
        uid = h4.get("data-uid")
        if not uid:
            continue
        member_name = text_of(h4)

        # Summary lives in the next markdown level1 summary div within the block.
        summary_div_m = next(
            (e for e in member_block
             if isinstance(e, Tag) and e.name == "div" and "summary" in (e.get("class") or [])),
            None,
        )
        m_summary, m_obs, m_obs_msg, m_lic = split_summary_and_obsolete(text_of(summary_div_m))

        # Signature: codewrapper following the Declaration h5.
        signature = None
        for i, e in enumerate(member_block):
            if isinstance(e, Tag) and e.name == "h5" and "decla" in (text_of(e).lower()):
                for nxt in member_block[i + 1:]:
                    if isinstance(nxt, Tag) and nxt.name == "div" and "codewrapper" in (nxt.get("class") or []):
                        code = nxt.find("code")
                        if code:
                            signature = text_of(code)
                        break
                break

        if signature:
            sig_clean, sig_obs, sig_obs_msg = parse_signature_for_obsolete(signature)
            if sig_obs and not m_obs:
                m_obs = True
                m_obs_msg = sig_obs_msg
            signature = sig_clean

        # Parameters table (methods, constructors, operators).
        params: list[Parameter] = []
        ptable = find_section_table(member_block, "Parameters")
        if ptable is not None:
            params = parse_parameter_table(ptable)

        # Return / property / field value.
        return_type: Optional[str] = None
        rtable = (
            find_section_table(member_block, "Returns")
            or find_section_table(member_block, "Property Value")
            or find_section_table(member_block, "Field Value")
        )
        if rtable is not None:
            body = rtable.find("tbody")
            if body is not None:
                first = body.find("tr")
                if first is not None:
                    cells = first.find_all("td", recursive=False)
                    if cells:
                        return_type = normalize_type_string(text_of(cells[0]))
        if return_type is None and signature:
            return_type = extract_return_type_from_signature(signature, kind)

        # Remarks.
        remarks = None
        for i, e in enumerate(member_block):
            if isinstance(e, Tag) and e.name == "h5" and "remarks" == text_of(e).lower():
                for nxt in member_block[i + 1:]:
                    if isinstance(nxt, Tag) and nxt.name == "div" and "markdown" in (nxt.get("class") or []):
                        remarks = text_of(nxt) or None
                        break
                    if isinstance(nxt, Tag) and nxt.name in {"h4", "h3", "h5"}:
                        break
                break

        # Cross-references collected from this member's full block.
        m_internal: set[str] = set()
        m_external: set[str] = set()
        for e in member_block:
            if isinstance(e, Tag):
                ints, exts = collect_xrefs(e)
                m_internal.update(ints)
                m_external.update(exts)
        m_internal.discard(type_uid)
        m_internal_sorted = sorted(m_internal)
        m_external_sorted = sorted(m_external)

        # Operators count as methods kind-wise but we keep them under "operator"
        # for filterability.
        entries.append(Entry(
            id=uid,
            kind=kind,
            name=member_name,
            declaring_type=short_name,
            namespace=namespace,
            assembly=assembly,
            signature=signature,
            return_type=return_type,
            parameters=params,
            summary=m_summary or None,
            remarks=remarks,
            obsolete=m_obs,
            obsolete_message=m_obs_msg,
            license_dependent=m_lic,
            see_also=m_internal_sorted,
            see_also_external=m_external_sorted,
            version=version,
        ))

    return entries


# ---------------------------------------------------------------------------
# CLI.
# ---------------------------------------------------------------------------
def entry_to_jsonable(e: Entry) -> dict:
    d = asdict(e)
    # Drop None/empty optional fields to keep JSONL compact.
    drop_keys = [k for k, v in d.items() if v is None or v == [] or v == ""]
    for k in drop_keys:
        # Keep core identifying fields even if empty.
        if k in {"id", "kind", "name", "version"}:
            continue
        d.pop(k, None)
    return d


def main():
    parser = argparse.ArgumentParser(description="Parse cached ESAPI HTML into JSONL entries.")
    parser.add_argument("--version", required=True, help="Documentation version, e.g. 16.1")
    parser.add_argument("--limit", type=int, default=None, help="Parse only the first N pages (debug)")
    parser.add_argument(
        "--out", default=None,
        help="Output JSONL path (default: build/<version>/entries.jsonl)"
    )
    args = parser.parse_args()

    cache_dir = CACHE_ROOT / args.version / "raw"
    if not cache_dir.exists():
        sys.exit(f"Cache dir not found: {cache_dir}. Run 1_crawl.py first.")

    out_path = Path(args.out) if args.out else (BUILD_ROOT / args.version / "entries.jsonl")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    pages = sorted(cache_dir.glob("*.html"))
    # Skip namespace index pages.
    pages = [p for p in pages if not p.name in {
        "VMS.TPS.Common.Model.API.html",
        "VMS.TPS.Common.Model.Types.html",
    }]
    if args.limit:
        pages = pages[: args.limit]

    print(f"Parsing {len(pages)} pages from {cache_dir}")

    total_entries = 0
    type_counts: dict[str, int] = {}
    failed: list[tuple[str, str]] = []

    with open(out_path, "w", encoding="utf-8") as fout:
        for i, page in enumerate(pages, 1):
            try:
                html = page.read_text(encoding="utf-8")
                entries = parse_page(html, args.version)
            except Exception as e:
                failed.append((page.name, str(e)))
                continue

            for entry in entries:
                fout.write(json.dumps(entry_to_jsonable(entry), ensure_ascii=False) + "\n")
                total_entries += 1
                type_counts[entry.kind] = type_counts.get(entry.kind, 0) + 1

            if i % 50 == 0:
                print(f"  ...parsed {i}/{len(pages)} pages, {total_entries} entries so far")

    print(f"\n--- Summary ---")
    print(f"Pages parsed:    {len(pages) - len(failed)}/{len(pages)}")
    print(f"Total entries:   {total_entries}")
    print(f"By kind:")
    for kind, count in sorted(type_counts.items(), key=lambda kv: -kv[1]):
        print(f"  {kind:12s} {count}")
    if failed:
        print(f"\nFailed ({len(failed)}):")
        for name, err in failed[:10]:
            print(f"  {name}: {err}")
    print(f"\nWrote: {out_path}")


if __name__ == "__main__":
    main()