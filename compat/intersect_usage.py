r"""
Join a script's resolved ESAPI usage (from UsageExtractor) against the version
catalogue, producing a precise per-script impact report.

This is the precise counterpart to screen_script.py. Because UsageExtractor
resolved each usage to its exact documentation-comment id, the match here is an
exact id-to-id join -- no name collisions, so line 31's `DoseValue.Dose` does
NOT get reported just because `PlanSetup.Dose` changed. Only symbols the script
*actually* uses, that *actually* changed, appear.

Reads:  a usage JSON (UsageExtractor) and a catalogue JSON (build_catalogue.py)
Writes: an impact report (stdout summary, and --out JSON)

Usage:
    python compat/intersect_usage.py \
        --usage compat/Example_DVH.usage.json \
        --catalogue compat/16.1_to_18.1.json \
        --out compat/Example_DVH.impacts.json
"""

import argparse
import json
import sys
from pathlib import Path

SEVERITY_ORDER = {"breaking": 0, "warning": 1, "safe": 2}


def main():
    p = argparse.ArgumentParser(description="Join resolved script usage against the compatibility catalogue.")
    p.add_argument("--usage", required=True, help="Usage JSON from UsageExtractor")
    p.add_argument("--catalogue", required=True, help="Catalogue JSON from build_catalogue.py")
    p.add_argument("--severities", default="breaking,warning",
                   help="Severities to report (default breaking,warning; 'all' for everything)")
    p.add_argument("--out", default=None, help="Write the impact report JSON here")
    args = p.parse_args()

    usage_path, cat_path = Path(args.usage), Path(args.catalogue)
    if not usage_path.exists():
        sys.exit(f"Usage file not found: {usage_path}")
    if not cat_path.exists():
        sys.exit(f"Catalogue not found: {cat_path}")

    usage = json.loads(usage_path.read_text(encoding="utf-8"))
    catalogue = json.loads(cat_path.read_text(encoding="utf-8"))

    if args.severities.strip().lower() == "all":
        wanted = None
    else:
        wanted = {s.strip() for s in args.severities.split(",") if s.strip()}

    # Index the catalogue by its exact id (the documentation-comment id, with prefix).
    # Note: signature changes are keyed by the OLD id, which is what a 16.1 script uses.
    cat_by_id = {ch["id"]: ch for ch in catalogue.get("changes", [])}

    # Map of used id -> usage record (locations).
    used_by_id = {s["id"]: s for s in usage.get("symbols", [])}

    impacts = []
    for uid, urec in used_by_id.items():
        ch = cat_by_id.get(uid)
        if ch is None:
            continue
        if wanted is not None and ch.get("severity") not in wanted:
            continue
        impacts.append({
            "id": ch["id"],
            "doc_id": ch.get("doc_id"),
            "kind": ch.get("kind"),
            "declaring_type": ch.get("declaring_type"),
            "change": ch.get("change"),
            "severity": ch.get("severity"),
            "source_compatible": ch.get("source_compatible"),
            "old": (ch.get("old") or {}).get("signature"),
            "new": (ch.get("new") or {}).get("signature"),
            "locations": urec.get("locations", []),
        })

    impacts.sort(key=lambda im: (SEVERITY_ORDER.get(im["severity"], 9), im["doc_id"] or ""))

    report = {
        "scripts": usage.get("scripts"),
        "from_version": catalogue.get("from_version"),
        "to_version": catalogue.get("to_version"),
        "severities_reported": sorted(wanted) if wanted else "all",
        "symbols_used": len(used_by_id),
        "impacts_found": len(impacts),
        "impacts": impacts,
    }

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[report] wrote {args.out}")

    print(f"\n--- impacts: {report['from_version']} -> {report['to_version']} ---")
    print(f"Script(s): {', '.join(report['scripts'] or [])}")
    print(f"ESAPI symbols used: {report['symbols_used']}")
    print(f"Impacts ({report['severities_reported']}): {report['impacts_found']}\n")
    for im in impacts:
        print(f"[{im['severity']}] {im['change']}: {im['doc_id']}")
        if im["old"]:
            print(f"    old: {im['old']}")
        if im["new"]:
            print(f"    new: {im['new']}")
        for loc in im["locations"]:
            print(f"    @ {loc['file']}:{loc['line']}")
        print()
    if not impacts:
        print("No used symbols changed at the reported severities. Script looks compatible.")


if __name__ == "__main__":
    main()
