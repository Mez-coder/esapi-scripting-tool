# ESAPI compatibility checking

Find out which of your 16.1 ESAPI scripts use API that changed in 18.1, without
needing a full 18.1 install. Two stages:

- **One-time setup** — build a catalogue of everything that changed between two
  API versions (from the version DLLs).
- **Per script** — resolve which ESAPI symbols a script actually uses (against
  the 16.1 DLLs you have) and join that against the catalogue. Exact, no
  name-collision noise.

## Prerequisites

- **.NET SDK** (for the two C# tools — you already have it).
- **Python 3** (`python` or `uv run`, either works).
- The **reference DLLs** for each version you care about, e.g.
  `references\v16.1_dll\` and `references\v18.1_dll\`, each containing
  `VMS.TPS.Common.Model.API.dll` and `VMS.TPS.Common.Model.Types.dll`.

All commands are run from the repo root.

---

## Stage 1 — build the catalogue (one-time per version pair)

**1a. Dump each version's API surface** (run once per version):

```
dotnet run --project .\compat\SurfaceExtractor -- --version 16.1 --out .\compat\surface_16.1.json ".\references\v16.1_dll\VMS.TPS.Common.Model.API.dll" ".\references\v16.1_dll\VMS.TPS.Common.Model.Types.dll"

dotnet run --project .\compat\SurfaceExtractor -- --version 18.1 --out .\compat\surface_18.1.json ".\references\v18.1_dll\VMS.TPS.Common.Model.API.dll" ".\references\v18.1_dll\VMS.TPS.Common.Model.Types.dll"
```

**1b. Diff the two surfaces into the catalogue:**

```
python .\compat\build_catalogue.py --from 16.1 --to 18.1
```

Produces `compat\16.1_to_18.1.json` and prints a severity summary
(`breaking` / `warning` / `safe`). You only redo this when a version's DLLs
change.

---

## Stage 2 — check a script (repeat per script)

**2a. Resolve the script's ESAPI usage** against the 16.1 DLLs. Pass *all* the
`.cs` files belonging to one script in a single call (a script can be several
files, e.g. a plugin plus its WPF code-behind):

```
dotnet run --project .\compat\UsageExtractor -- --refs ".\references\v16.1_dll" --out ".\compat\Example_DVH.usage.json" ".\test_scripts\Example_DVH.cs" ".\test_scripts\MainControl.xaml.cs"
```

(A non-zero `bind errors` count is expected and harmless — it's the WPF/XAML
generated members, which don't affect ESAPI resolution.)

**2b. Join usage against the catalogue:**

```
python .\compat\intersect_usage.py --usage ".\compat\Example_DVH.usage.json" --catalogue ".\compat\16.1_to_18.1.json" --out ".\compat\Example_DVH.impacts.json"
```

The report lists only symbols the script *uses* that *changed*, each with its
severity, old vs new signature, and source line(s). An empty report means the
script looks compatible. Add `--severities all` to also see safe/additive
matches; default is `breaking,warning`.

---

## Running over many scripts

For a folder of single-file scripts:

```powershell
$cat = ".\compat\16.1_to_18.1.json"
Get-ChildItem .\test_scripts\*.cs | ForEach-Object {
    $name = $_.BaseName
    dotnet run --project .\compat\UsageExtractor -- --refs ".\references\v16.1_dll" --out ".\compat\$name.usage.json" $_.FullName
    python .\compat\intersect_usage.py --usage ".\compat\$name.usage.json" --catalogue $cat --out ".\compat\$name.impacts.json"
}
```

For multi-file scripts, loop over their folders instead and pass each folder's
`.cs` files together in one `UsageExtractor` call (one logical script = one
usage file).

---

## Reading the output

- **`severity: breaking`** — won't compile against the target version; needs a fix.
- **`severity: warning`** — still compiles. Either a deprecation
  (`newly_obsolete`) or a `signature_changed` with `source_compatible: true`
  (an added optional parameter — existing calls are fine).
- **`source_compatible: true`** on a signature change means your existing calls
  still compile; it's flagged so you know the API moved, not because it breaks.

## Scope (what this does and doesn't catch)

This resolves usage against **16.1**, so it precisely catches *"you use
something that changed."* It cannot catch a break that only appears in the 18.1
type system with no 16.1-side footprint (rare `var`/implicit-conversion cases).
The authoritative check for those is compiling against a full 18.1 install
(`check_script.py`), which needs the complete 18.1 assembly set.
