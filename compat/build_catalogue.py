"""
Diff two API surface dumps into a backwards-compatibility catalogue.

Reads:   compat/surface_<from>.json  and  compat/surface_<to>.json
         (each produced by the SurfaceExtractor C# tool)
Writes:  compat/<from>_to_<to>.json

This is Pillar B: a *script-independent* catalogue of everything that changed
between two API versions. It says nothing about any particular ESAPI script;
it is the same regardless of what you later check against it. The per-script
"which of these changes does my script actually touch" step (Pillar A) consumes
this file.

Each symbol is keyed by its XML documentation-comment id (e.g.
"M:VMS.TPS.Common.Model.API.PlanSetup.AddBeam(...)"). That id encodes the
parameter *types*, so:
  - changing a parameter's TYPE, or adding/removing a parameter, changes the id
    -> shows up as a removed id + an added id, which we reconcile into a single
       'signature_changed' entry by matching declaring-type + member name.
  - changing a parameter's NAME, or the RETURN type, leaves the id unchanged
    -> detected by comparing the structured fields of the same-id symbol.

We also strip the two-letter id prefix into `doc_id`, which is exactly the
`id` field used in build/<version>/entries.jsonl, so a consumer can attach the
human-readable documentation to any change without name-matching.

Usage:
    python compat/build_catalogue.py --from 16.1 --to 18.1
    python compat/build_catalogue.py --from 16.1 --to 18.1 --surface-dir compat
"""

import argparse
import json
import sys
from pathlib import Path
from collections import defaultdict

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPAT_ROOT = REPO_ROOT / "compat"

# Severity ranking, highest first, for sorting the output.
SEVERITY_ORDER = {"breaking": 0, "warning": 1, "safe": 2}

# Which change types are compile-breaking vs softer.
CHANGE_SEVERITY = {
    "removed": "breaking",
    "signature_changed": "breaking",
    "return_type_changed": "breaking",
    "kind_changed": "breaking",
    "accessibility_reduced": "breaking",
    "static_changed": "breaking",
    "newly_obsolete": "warning",
    "param_renamed": "warning",      # source-compatible unless named args are used
    "added": "safe",
}

# Accessibility ordering for detecting "narrowing" (a break for consumers).
ACCESS_RANK = {"public": 3, "protectedorinternal": 2, "protected": 1, "internal": 0, "private": -1}


def strip_prefix(doc_comment_id: str) -> str:
    """'M:VMS....AddBeam(...)' -> 'VMS....AddBeam(...)'. The result matches the
    `id` field in entries.jsonl (which carries no prefix)."""
    return doc_comment_id.split(":", 1)[1] if ":" in doc_comment_id else doc_comment_id


def member_key(sym: dict) -> tuple:
    """Identity for reconciling a removed id with an added id as the 'same
    member, different signature'. Uses declaring type + simple name + kind, all
    of which are stable when only the parameter list changes."""
    return (sym.get("declaringType"), sym.get("name"), sym.get("kind"))


def load_surface(path: Path) -> dict:
    if not path.exists():
        sys.exit(f"Surface dump not found: {path}. Run the SurfaceExtractor first.")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    by_id = {s["id"]: s for s in data.get("symbols", [])}
    return {"meta": data, "by_id": by_id}


def slim(sym: dict | None) -> dict | None:
    """The fields we carry into the catalogue for an old/new side."""
    if sym is None:
        return None
    out = {
        "kind": sym.get("kind"),
        "signature": sym.get("signature"),
    }
    for k in ("returnType", "accessibility", "isStatic", "isObsolete", "obsoleteMessage", "parameters"):
        if sym.get(k) not in (None, [], False):
            out[k] = sym.get(k)
    return out


def classify_same_id(old: dict, new: dict) -> list[dict]:
    """A symbol present in both versions under the same id. Return zero or more
    change records (a symbol can trip more than one, e.g. obsoleted AND return
    type changed)."""
    changes = []

    if old.get("kind") != new.get("kind"):
        changes.append({"change": "kind_changed"})

    if (old.get("returnType") or None) != (new.get("returnType") or None):
        changes.append({"change": "return_type_changed"})

    old_acc = ACCESS_RANK.get((old.get("accessibility") or "").lower(), 0)
    new_acc = ACCESS_RANK.get((new.get("accessibility") or "").lower(), 0)
    if new_acc < old_acc:
        changes.append({"change": "accessibility_reduced"})

    if bool(old.get("isStatic")) != bool(new.get("isStatic")):
        changes.append({"change": "static_changed"})

    if not old.get("isObsolete") and new.get("isObsolete"):
        changes.append({"change": "newly_obsolete"})

    # Parameter NAME change (types are identical, since the id matched).
    old_p = [p.get("name") for p in (old.get("parameters") or [])]
    new_p = [p.get("name") for p in (new.get("parameters") or [])]
    if old_p != new_p and len(old_p) == len(new_p):
        changes.append({"change": "param_renamed"})

    return changes


def signature_source_compatible(old: dict, new: dict) -> bool | None:
    """For a reconciled signature change (same member, different parameter list),
    decide whether existing source calls still compile against the new version.

    True  -> the new parameter list is the old one with extra OPTIONAL parameters
             appended (e.g. AddExternalPlanSetup gained `... = null`); existing
             calls bind to the new overload with defaults, so source compiles.
    False -> a parameter was removed, retyped, reordered, or a required one added;
             existing calls won't compile.
    None  -> can't tell, because the surface dump predates the `optional` field.
             Treated conservatively as breaking by the caller.
    """
    old_p = old.get("parameters") or []
    new_p = new.get("parameters") or []
    old_types = [p.get("type") for p in old_p]
    new_types = [p.get("type") for p in new_p]

    # Old parameters must be an exact prefix (same types, same order) of new.
    if new_types[:len(old_types)] != old_types:
        return False
    extra = new_p[len(old_p):]
    if not extra:
        return False  # same-length-or-shorter reconciliation: not an additive change
    if any("optional" not in p for p in extra):
        return None   # optionality unknown (old surface dump) -> let caller be conservative
    return all(p.get("optional") for p in extra)


def build_catalogue(from_v: str, to_v: str, surface_dir: Path) -> dict:
    old = load_surface(surface_dir / f"surface_{from_v}.json")
    new = load_surface(surface_dir / f"surface_{to_v}.json")
    old_by_id, new_by_id = old["by_id"], new["by_id"]

    old_ids = set(old_by_id)
    new_ids = set(new_by_id)

    changes: list[dict] = []

    # --- Symbols present in both (same id): field-level changes ----------
    for sid in old_ids & new_ids:
        for ch in classify_same_id(old_by_id[sid], new_by_id[sid]):
            changes.append(_record(sid, old_by_id[sid], new_by_id[sid], ch["change"]))

    removed_ids = old_ids - new_ids
    added_ids = new_ids - old_ids

    # --- Reconcile removed<->added of the same member as signature change -
    # Group added symbols by member_key so we can match a removed overload to
    # its replacement(s) when only the parameter list changed.
    added_by_member: dict[tuple, list[str]] = defaultdict(list)
    for sid in added_ids:
        added_by_member[member_key(new_by_id[sid])].append(sid)

    consumed_added: set[str] = set()
    for sid in sorted(removed_ids):
        sym = old_by_id[sid]
        candidates = [a for a in added_by_member.get(member_key(sym), []) if a not in consumed_added]
        if candidates:
            # Treat as a signature change: same member, new parameter list(s).
            new_sym = new_by_id[candidates[0]]
            consumed_added.add(candidates[0])
            rec = _record(sid, sym, new_sym, "signature_changed")
            rec["new_id"] = new_sym["id"]
            # If the only change is appended optional parameters, existing source
            # still compiles -- downgrade from breaking to a warning.
            sc = signature_source_compatible(sym, new_sym)
            rec["source_compatible"] = sc
            if sc is True:
                rec["severity"] = "warning"
            changes.append(rec)
        else:
            changes.append(_record(sid, sym, None, "removed"))

    # --- Genuinely new symbols (not a reconciled signature change) -------
    for sid in sorted(added_ids - consumed_added):
        changes.append(_record(sid, None, new_by_id[sid], "added"))

    # --- Sort: breaking first, then by id --------------------------------
    changes.sort(key=lambda c: (SEVERITY_ORDER.get(c["severity"], 9), c["id"]))

    summary: dict[str, int] = defaultdict(int)
    for c in changes:
        summary[c["change"]] += 1

    by_severity: dict[str, int] = defaultdict(int)
    for c in changes:
        by_severity[c["severity"]] += 1

    return {
        "from_version": from_v,
        "to_version": to_v,
        "from_assemblies": old["meta"].get("assemblies"),
        "to_assemblies": new["meta"].get("assemblies"),
        "summary": {
            "total_changes": len(changes),
            "by_severity": {k: by_severity[k] for k in ("breaking", "warning", "safe") if k in by_severity},
            "by_type": dict(sorted(summary.items())),
        },
        "changes": changes,
    }


def _record(any_id: str, old: dict | None, new: dict | None, change: str) -> dict:
    """Assemble one catalogue entry."""
    src = old or new
    return {
        "id": any_id,
        "doc_id": strip_prefix(any_id),          # joins to entries.jsonl `id`
        "kind": src.get("kind"),
        "declaring_type": src.get("declaringType"),
        "namespace": src.get("ns"),
        "change": change,
        "severity": CHANGE_SEVERITY.get(change, "warning"),
        "old": slim(old),
        "new": slim(new),
    }


def main():
    parser = argparse.ArgumentParser(description="Diff two API surface dumps into a compatibility catalogue.")
    parser.add_argument("--from", dest="from_v", required=True, help="Baseline version, e.g. 16.1")
    parser.add_argument("--to", dest="to_v", required=True, help="Target version, e.g. 18.1")
    parser.add_argument("--surface-dir", default=str(COMPAT_ROOT),
                        help="Directory holding surface_<v>.json files (default: compat/)")
    parser.add_argument("--out", default=None, help="Output path (default: <surface-dir>/<from>_to_<to>.json)")
    args = parser.parse_args()

    surface_dir = Path(args.surface_dir)
    out_path = Path(args.out) if args.out else surface_dir / f"{args.from_v}_to_{args.to_v}.json"

    catalogue = build_catalogue(args.from_v, args.to_v, surface_dir)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(catalogue, f, indent=2, ensure_ascii=False)

    s = catalogue["summary"]
    print(f"Wrote {out_path}")
    print(f"Total changes: {s['total_changes']}")
    print("By severity:")
    for k, v in s.get("by_severity", {}).items():
        print(f"  {k:10s} {v}")
    print("By type:")
    for k, v in s["by_type"].items():
        print(f"  {k:24s} {v}")


if __name__ == "__main__":
    main()
