r"""
Check one ESAPI script project for compatibility with a target API version, by
compiling it against that version's DLLs and reading the compiler's diagnostics.

This is Pillar A. It does NOT try to reason about what might break -- it lets the
real C# compiler prove it. The approach:

  1. Take the project's own .csproj (which already builds correctly today) and
     write a generated copy with the VMS.TPS.* references redirected to the DLLs
     of the version we want to check against.
  2. Build that copy with MSBuild (a clean Rebuild, so nothing is skipped).
  3. Parse the `error CSxxxx` / `warning CSxxxx` diagnostics.
  4. (Optional) enrich each diagnostic with the matching entry from the
     16.1->18.1 catalogue (old vs new signature) so a downstream LLM has the
     full picture: the failing line, the compiler's message, and what changed.

Why drive MSBuild instead of compiling the .cs files directly: WPF projects have
XAML that is markup-compiled into generated code (InitializeComponent, x:Name
fields). MSBuild does that compile; a hand-rolled Roslyn compile would not, and
would emit spurious "X does not exist" errors unrelated to the version change.

BASELINE FIRST. Always run against the script's OWN version before the target:

    # control: must be clean, or the harness (not the script) is wrong
    python compat/check_script.py --project ...\Example_DVH.csproj \
        --version 16.1 --refs ...\references\v16.1_dll --expect-clean

    # the real check
    python compat/check_script.py --project ...\Example_DVH.csproj \
        --version 18.1 --refs ...\references\v18.1_dll \
        --catalogue compat\16.1_to_18.1.json --out compat\Example_DVH.18.1.json

Requires MSBuild (the Visual Studio / Build Tools one, with the .NET desktop
workload, since these are .NET Framework WPF projects). The script locates it
via vswhere automatically, or pass --msbuild.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
import xml.etree.ElementTree as ET

MSBUILD_NS = "http://schemas.microsoft.com/developer/msbuild/2003"

# MSBuild prints C# diagnostics as:   file(line,col): error CS1061: message [proj]
# and MSBuild-level ones (e.g. reference resolution) as: file : warning MSB3245: message
# The (line,col) is optional so we capture BOTH -- reference-resolution failures
# show up as MSB#### with no line/col, and missing those was hiding harness errors.
DIAG_RE = re.compile(
    r"^(?P<file>.+?)"
    r"(?:\((?P<line>\d+),(?P<col>\d+)\))?"
    r"\s*:\s+"
    r"(?P<sev>error|warning)\s+(?P<code>[A-Za-z]+\d+):\s+"
    r"(?P<msg>.*?)(?:\s+\[[^\]]*\])?$"
)

# Coarse meaning per C# diagnostic code, used only to hint the catalogue match.
CS_CODE_MEANING = {
    "CS1061": "member_missing",      # 'T' has no definition for 'M' (removed/renamed)
    "CS0117": "member_missing",      # 'T' has no definition for 'M' (static/enum)
    "CS1501": "overload_mismatch",   # no overload for 'M' takes N arguments
    "CS1503": "argument_type",       # argument N: cannot convert 'X' to 'Y'
    "CS1739": "argument_name",       # best overload has no parameter named 'p'
    "CS0029": "type_conversion",     # cannot implicitly convert 'X' to 'Y'
    "CS0266": "type_conversion",     # cannot implicitly convert (explicit cast needed)
    "CS0246": "type_missing",        # type or namespace 'T' not found
    "CS0234": "type_missing",        # 'M' does not exist in namespace 'N'
    "CS0619": "obsolete_error",      # 'M' is obsolete: '...' (treated as error)
    "CS0618": "obsolete_warning",    # 'M' is obsolete: '...' (warning)
}


# ---------------------------------------------------------------------------
# Step 1: write a copy of the .csproj with ESAPI references redirected.
# ---------------------------------------------------------------------------
def redirect_references(csproj: Path, refs_dir: Path, prefix: str) -> Path:
    """Write '<name>.compatcheck.csproj' next to the original, with the HintPath
    of every <Reference Include="<prefix>..."> pointed at refs_dir.

    The generated file lives in the SAME folder as the original so the relative
    <Compile>/<Page> source paths still resolve.
    """
    ET.register_namespace("", MSBUILD_NS)  # keep the default namespace clean on write
    tree = ET.parse(csproj)
    root = tree.getroot()

    ns = {"m": MSBUILD_NS}
    redirected = []
    for ref in root.findall(".//m:Reference", ns):
        include = ref.get("Include", "")
        # Include can be "VMS.TPS.Common.Model.API" or a full assembly display name.
        simple = include.split(",", 1)[0].strip()
        if not simple.startswith(prefix):
            continue
        target = (refs_dir / f"{simple}.dll").resolve()
        hint = ref.find("m:HintPath", ns)
        if hint is None:
            hint = ET.SubElement(ref, f"{{{MSBUILD_NS}}}HintPath")
        hint.text = str(target)
        # Make sure the redirected reference is NOT copied locally / is used as-is.
        priv = ref.find("m:Private", ns)
        if priv is None:
            priv = ET.SubElement(ref, f"{{{MSBUILD_NS}}}Private")
        priv.text = "False"
        redirected.append((simple, str(target)))

    if not redirected:
        sys.exit(f"No <Reference Include=\"{prefix}...\"> entries found in {csproj.name}; "
                 f"nothing to redirect. Is --redirect-prefix correct?")

    out = csproj.with_name(csproj.stem + ".compatcheck.csproj")
    tree.write(out, encoding="utf-8", xml_declaration=True)
    print(f"[refs] redirected {len(redirected)} reference(s) -> {refs_dir}")
    for name, path in redirected:
        exists = "ok" if Path(path).exists() else "MISSING!"
        print(f"       {name} -> {path}  [{exists}]")
    return out


# ---------------------------------------------------------------------------
# Step 2: locate + run MSBuild.
# ---------------------------------------------------------------------------
def locate_msbuild(explicit: str | None) -> str:
    if explicit:
        return explicit
    # Try vswhere (ships with VS Installer) to find the VS/Build Tools MSBuild,
    # which is the one that can build .NET Framework WPF projects.
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = Path(pf86) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if vswhere.exists():
        try:
            out = subprocess.run(
                [str(vswhere), "-latest", "-prerelease",
                 "-requires", "Microsoft.Component.MSBuild",
                 "-find", r"MSBuild\**\Bin\MSBuild.exe"],
                capture_output=True, text=True, check=False,
            ).stdout.strip().splitlines()
            if out:
                return out[0].strip()
        except Exception:
            pass
    # Last resort: hope it's on PATH.
    return "msbuild"


def run_msbuild(msbuild: str, csproj: Path, configuration: str, platform: str,
                out_dir: Path, verbose: bool = False) -> tuple[int, str]:
    """Clean-rebuild the project so the compiler actually runs (no incremental skip)."""
    obj_dir = out_dir / "obj"
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        msbuild, str(csproj),
        "/t:Rebuild",
        f"/p:Configuration={configuration}",
        f"/p:Platform={platform}",
        f"/p:OutputPath={out_dir}",
        f"/p:IntermediateOutputPath={obj_dir}{os.sep}",
        "/nologo",
        "/v:detailed" if verbose else "/v:minimal",
        "/clp:NoSummary",
    ]
    print(f"[build] {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        sys.exit(f"Could not run MSBuild at '{msbuild}'. Pass --msbuild with the full path "
                 f"to the Visual Studio MSBuild.exe.")
    return proc.returncode, (proc.stdout or "") + "\n" + (proc.stderr or "")


# ---------------------------------------------------------------------------
# Step 3: parse diagnostics.
# ---------------------------------------------------------------------------
def parse_diagnostics(output: str) -> list[dict]:
    seen = set()
    diags = []
    for raw in output.splitlines():
        line = raw.strip()
        m = DIAG_RE.match(line)
        if not m:
            continue
        code = m.group("code")
        if not code.upper().startswith("CS"):  # ignore MSBuild MSB* etc. as code-level diags
            # keep MSB errors too, but mark them; they usually mean harness trouble
            pass
        key = (m.group("file"), m.group("line"), m.group("col"), code, m.group("msg"))
        if key in seen:
            continue
        seen.add(key)
        diags.append({
            "severity": m.group("sev"),
            "code": code,
            "meaning": CS_CODE_MEANING.get(code.upper()),
            "file": os.path.basename(m.group("file").strip()),
            "line": int(m.group("line")) if m.group("line") else None,
            "col": int(m.group("col")) if m.group("col") else None,
            "message": m.group("msg").strip(),
            "identifiers": re.findall(r"'([^']+)'", m.group("msg")),
        })
    return diags


# ---------------------------------------------------------------------------
# Step 4: enrich diagnostics with the version catalogue.
# ---------------------------------------------------------------------------
def load_catalogue_index(catalogue_path: Path | None) -> dict | None:
    if catalogue_path is None:
        return None
    if not catalogue_path.exists():
        print(f"[catalogue] not found: {catalogue_path} (skipping enrichment)", file=sys.stderr)
        return None
    cat = json.loads(catalogue_path.read_text(encoding="utf-8"))

    type_kinds = {"class", "struct", "interface", "enum", "delegate"}
    by_member: dict[str, list[dict]] = {}            # 'Member' -> changes (members only)
    by_member_qualified: dict[str, list[dict]] = {}  # 'Type.Member' -> changes
    by_type_entry: dict[str, list[dict]] = {}        # 'Type' -> changes where the TYPE itself changed

    for ch in cat.get("changes", []):
        base = ch.get("doc_id", "").split("(", 1)[0]
        short = base.rsplit(".", 1)[-1]
        declaring = ch.get("declaring_type") or ""
        type_short = declaring.rsplit(".", 1)[-1] if declaring else ""

        if ch.get("kind") in type_kinds and not declaring:
            by_type_entry.setdefault(short, []).append(ch)         # the type itself
        else:
            by_member.setdefault(short, []).append(ch)             # a member
            if type_short:
                by_member_qualified.setdefault(f"{type_short}.{short}", []).append(ch)

    return {
        "by_member": by_member,
        "by_member_qualified": by_member_qualified,
        "by_type_entry": by_type_entry,
        "meta": {"from_version": cat.get("from_version"), "to_version": cat.get("to_version")},
    }


def enrich(diags: list[dict], index: dict | None) -> None:
    """Attach candidate catalogue changes to each diagnostic by the identifiers
    named in the compiler message. The compiler already proved the breakage is
    real, so this is enrichment (what changed + docs), not detection.

    Member-level diagnostics (CS1061, CS1501, ...) are matched on the *member*
    name -- never on the containing type name, which would drag in every change
    on that type. Only genuine 'type not found' diagnostics match by type name.
    """
    if index is None:
        return
    for d in diags:
        type_level = d.get("meaning") == "type_missing"
        hits: list[dict] = []
        seen_ids = set()
        for ident in d["identifiers"]:
            base = ident.split("(", 1)[0]
            parts = base.split(".")
            short = parts[-1]
            if type_level:
                cands = index["by_type_entry"].get(short, [])
            else:
                cands = []
                if len(parts) >= 2:
                    cands = index["by_member_qualified"].get(f"{parts[-2]}.{short}", [])
                if not cands:
                    cands = index["by_member"].get(short, [])
            for ch in cands:
                if ch["id"] in seen_ids:
                    continue
                seen_ids.add(ch["id"])
                hits.append({
                    "id": ch["id"],
                    "doc_id": ch["doc_id"],
                    "change": ch["change"],
                    "severity": ch["severity"],
                    "old": (ch.get("old") or {}).get("signature"),
                    "new": (ch.get("new") or {}).get("signature"),
                })
        if hits:
            d["catalogue_matches"] = hits


def detect_reference_failure(diags: list[dict], redirect_prefix: str) -> list[dict]:
    """Spot the signature of 'the swapped DLLs didn't resolve as references' --
    which produces harness noise, not real incompatibilities. Tells:
      - any MSBuild reference-resolution diagnostic (MSB3243/3245/3274/3277/...)
      - the redirected namespace root itself failing to resolve (CS0234/CS0246)
    """
    ns_root = redirect_prefix.rstrip(".").split(".")[0]  # e.g. 'VMS'
    suspects = []
    for d in diags:
        code = d["code"].upper()
        if code.startswith("MSB"):
            suspects.append(d)
        elif code in {"CS0234", "CS0246", "CS0400"} and ns_root and ns_root in d["message"]:
            suspects.append(d)
    return suspects


# ---------------------------------------------------------------------------
# Driver.
# ---------------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser(description="Check an ESAPI script project against a target API version.")
    p.add_argument("--project", required=True, help="Path to the script's .csproj")
    p.add_argument("--version", required=True, help="Version being checked against, e.g. 18.1 (label only)")
    p.add_argument("--refs", required=True, help="Directory containing that version's VMS.TPS.*.dll")
    p.add_argument("--catalogue", default=None, help="Path to the <from>_to_<to>.json catalogue (optional enrichment)")
    p.add_argument("--redirect-prefix", default="VMS.TPS.", help="Reference Include prefix to redirect (default VMS.TPS.)")
    p.add_argument("--configuration", default="Debug")
    p.add_argument("--platform", default="x64")
    p.add_argument("--msbuild", default=None, help="Full path to MSBuild.exe (else auto-located via vswhere)")
    p.add_argument("--out", default=None, help="Write the JSON report here (else just prints a summary)")
    p.add_argument("--expect-clean", action="store_true",
                   help="Baseline mode: exit non-zero if ANY error is found (use against the script's own version)")
    p.add_argument("--keep", action="store_true", help="Keep the generated .compatcheck.csproj and build output")
    p.add_argument("--verbose", action="store_true",
                   help="Build at detailed MSBuild verbosity (use to diagnose reference-resolution problems)")
    args = p.parse_args()

    csproj = Path(args.project).resolve()
    if not csproj.exists():
        sys.exit(f"Project not found: {csproj}")
    refs_dir = Path(args.refs).resolve()
    if not refs_dir.exists():
        sys.exit(f"Reference DLL directory not found: {refs_dir}")

    gen_csproj = redirect_references(csproj, refs_dir, args.redirect_prefix)
    out_dir = csproj.parent / "_compatcheck_build" / args.version
    msbuild = locate_msbuild(args.msbuild)

    rc, output = run_msbuild(msbuild, gen_csproj, args.configuration, args.platform, out_dir, args.verbose)
    diags = parse_diagnostics(output)
    index = load_catalogue_index(Path(args.catalogue)) if args.catalogue else None
    enrich(diags, index)

    errors = [d for d in diags if d["severity"] == "error"]
    warnings = [d for d in diags if d["severity"] == "warning"]
    ref_suspects = detect_reference_failure(diags, args.redirect_prefix)

    report = {
        "project": str(csproj),
        "checked_against_version": args.version,
        "refs_dir": str(refs_dir),
        "msbuild_returncode": rc,
        "summary": {"errors": len(errors), "warnings": len(warnings)},
        "reference_failure_suspected": bool(ref_suspects),
        "diagnostics": diags,
    }
    if index:
        report["catalogue"] = index["meta"]

    if not args.keep:
        try:
            gen_csproj.unlink()
        except OSError:
            pass

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[report] wrote {args.out}")

    print(f"\n--- {csproj.name} vs v{args.version} ---")
    print(f"MSBuild return code: {rc}")
    print(f"Errors:   {len(errors)}")
    print(f"Warnings: {len(warnings)}")

    # Show ALL diagnostics, including MSB-level ones (which carry no line/col).
    for d in errors[:60]:
        loc = f"{d['file']}({d['line']},{d['col']})" if d["line"] else d["file"]
        print(f"  [error {d['code']}] {loc}: {d['message']}")
        for h in d.get("catalogue_matches", []):
            print(f"        -> {h['change']} ({h['severity']}): {h['doc_id']}")
    for d in warnings[:60]:
        loc = f"{d['file']}({d['line']},{d['col']})" if d["line"] else d["file"]
        print(f"  [warning {d['code']}] {loc}: {d['message']}")
        for h in d.get("catalogue_matches", []):
            print(f"        -> {h['change']} ({h['severity']}): {h['doc_id']}")

    if ref_suspects:
        print("\n" + "=" * 78)
        print("REFERENCE-RESOLUTION PROBLEM SUSPECTED -- these are probably NOT real")
        print("API incompatibilities. The target DLLs don't appear to be resolving as")
        print("references (whole namespaces/core types are missing, or MSBuild emitted")
        print("reference warnings). Until the references resolve, downstream 'type not")
        print("found' errors are harness noise. Re-run with --verbose to see the full")
        print("ResolveAssemblyReferences detail, and check that --refs points at a")
        print("complete, consumable set of that version's assemblies (and their deps).")
        print("=" * 78)

    if args.expect_clean and len(errors) > 0:
        print("\nBASELINE FAILED: the script's own version produced errors, so the harness "
              "(references / platform / MSBuild) is misconfigured, not the script. Fix this "
              "before trusting any cross-version result.", file=sys.stderr)
        sys.exit(1)

    # Non-zero exit on real incompatibilities makes this usable in CI.
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
