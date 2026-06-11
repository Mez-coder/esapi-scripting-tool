"""
ESAPI documentation MCP server.

Two tools:
  - esapi_lookup(name, version): deterministic exact/qualified/short-name match
  - esapi_search(query, kind, version, top_k): semantic search

Backing data per version:
  build/<version>/entries.jsonl    -- one entry per line
  build/<version>/embeddings.npy   -- (N, D) numpy array, row-aligned to JSONL
  build/<version>/lookup.json      -- precomputed name -> row indices

Versions are loaded lazily on first use and cached.
"""

import json
import os
import sys
from pathlib import Path
from typing import Optional

import numpy as np
import openai
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Paths and config.
# ---------------------------------------------------------------------------
SERVER_DIR = Path(__file__).resolve().parent
REPO_ROOT = SERVER_DIR.parent
BUILD_ROOT = REPO_ROOT / "build"
TEMPLATES_ROOT = REPO_ROOT / "templates"

DEFAULT_VERSION = "16.1"  # current production Eclipse version
EMBEDDING_MODEL = "text-embedding-3-small"

VALID_KINDS = {
    "class", "struct", "interface", "enum",
    "property", "method", "field", "event",
    "constructor", "operator",
}


# ---------------------------------------------------------------------------
# Per-version data store. Loaded lazily.
# ---------------------------------------------------------------------------
class VersionStore:
    def __init__(self, version: str):
        self.version = version
        self.entries: list[dict] = []
        self.embeddings: Optional[np.ndarray] = None
        self.lookup: dict = {}
        self._loaded = False

    def load(self) -> None:
        if self._loaded:
            return

        version_dir = BUILD_ROOT / self.version
        entries_path = version_dir / "entries.jsonl"
        embeddings_path = version_dir / "embeddings.npy"
        lookup_path = version_dir / "lookup.json"

        for p in (entries_path, embeddings_path, lookup_path):
            if not p.exists():
                raise FileNotFoundError(
                    f"Required file missing for version {self.version}: {p}. "
                    f"Run extraction/1_crawl.py, 2_parse.py, and 3_embed.py first."
                )

        with open(entries_path, "r", encoding="utf-8") as f:
            self.entries = [json.loads(line) for line in f if line.strip()]

        self.embeddings = np.load(embeddings_path)
        with open(lookup_path, "r", encoding="utf-8") as f:
            self.lookup = json.load(f)

        if len(self.entries) != self.embeddings.shape[0]:
            raise RuntimeError(
                f"Row count mismatch for version {self.version}: "
                f"{len(self.entries)} entries vs {self.embeddings.shape[0]} embeddings"
            )

        print(
            f"[v{self.version}] loaded {len(self.entries)} entries, "
            f"{self.embeddings.shape[1]}-dim embeddings",
            file=sys.stderr,
        )
        self._loaded = True


_version_stores: dict[str, VersionStore] = {}


def get_store(version: str) -> VersionStore:
    """Get (and lazily load) a version's store."""
    if version not in _version_stores:
        _version_stores[version] = VersionStore(version)
    store = _version_stores[version]
    store.load()
    return store


def available_versions() -> list[str]:
    """List the versions that have a complete build/<version>/ folder."""
    if not BUILD_ROOT.exists():
        return []
    out = []
    for child in BUILD_ROOT.iterdir():
        if not child.is_dir():
            continue
        needed = ("entries.jsonl", "embeddings.npy", "lookup.json")
        if all((child / n).exists() for n in needed):
            out.append(child.name)
    return sorted(out)


# ---------------------------------------------------------------------------
# Formatting.
# ---------------------------------------------------------------------------
def format_entry(entry: dict, *, brief: bool = False) -> str:
    """Render one entry as a readable block of text for the LLM."""
    lines: list[str] = []
    lines.append(f"id: {entry['id']}")
    lines.append(f"kind: {entry['kind']}")

    if entry.get("declaring_type"):
        lines.append(f"declaring_type: {entry['declaring_type']}")
    if entry.get("namespace"):
        lines.append(f"namespace: {entry['namespace']}")

    if entry.get("signature"):
        lines.append(f"signature: {entry['signature']}")
    if entry.get("return_type"):
        lines.append(f"return_type: {entry['return_type']}")

    params = entry.get("parameters") or []
    if params:
        lines.append("parameters:")
        for p in params:
            desc = f" -- {p['description']}" if p.get("description") else ""
            lines.append(f"  - {p['type']} {p['name']}{desc}")

    if entry.get("summary"):
        lines.append(f"summary: {entry['summary']}")
    if entry.get("remarks"):
        lines.append(f"remarks: {entry['remarks']}")

    if entry.get("obsolete"):
        msg = entry.get("obsolete_message") or "(no message)"
        lines.append(f"OBSOLETE: {msg}")
    if entry.get("license_dependent"):
        lines.append("license_dependent: true (availability depends on ESAPI license)")

    if not brief:
        if entry.get("inherits_from"):
            lines.append(f"inherits_from: {' -> '.join(entry['inherits_from'])}")
        if entry.get("derived_types"):
            lines.append(f"derived_types: {', '.join(entry['derived_types'])}")
        if entry.get("implements"):
            lines.append(f"implements: {', '.join(entry['implements'])}")
        if entry.get("see_also"):
            lines.append(f"see_also: {', '.join(entry['see_also'])}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Lookup logic.
# ---------------------------------------------------------------------------
def resolve_name(store: VersionStore, name: str) -> list[int]:
    """Resolve a query string to row indices, in priority order:

    1. Exact id match in by_id (fully-qualified, e.g. VMS.TPS....PlanSetup.Beams)
    2. Qualified match in by_qualified (e.g. PlanSetup.Beams)
    3. Short-name match in by_short_name (e.g. Beams) -- may return many

    Returns a list because qualified/short-name lookups can be ambiguous
    (overloads, repeated names across types).
    """
    by_id = store.lookup["by_id"]
    by_qualified = store.lookup["by_qualified"]
    by_short = store.lookup["by_short_name"]

    if name in by_id:
        return [by_id[name]]
    if name in by_qualified:
        return list(by_qualified[name])
    if name in by_short:
        return list(by_short[name])
    return []


# ---------------------------------------------------------------------------
# Search logic.
# ---------------------------------------------------------------------------
def get_query_embedding(query: str, model: str = EMBEDDING_MODEL) -> np.ndarray:
    """Embed a query and return a unit-norm vector of shape (1, D)."""
    response = openai.embeddings.create(
        model=model,
        input=[query],
        encoding_format="float",
    )
    vec = np.array(response.data[0].embedding, dtype=np.float32).reshape(1, -1)
    return vec


def semantic_search(
    store: VersionStore,
    query: str,
    *,
    kind: Optional[str] = None,
    top_k: int = 8,
) -> list[tuple[int, float]]:
    """Cosine similarity search.

    Both stored and query embeddings are L2-normalised by OpenAI, so we can
    use a plain dot product. Returns list of (row_index, similarity).
    """
    q = get_query_embedding(query)
    # Normalise defensively in case a future model doesn't pre-normalise.
    q_norm = q / (np.linalg.norm(q, axis=1, keepdims=True) + 1e-12)
    sims = (store.embeddings @ q_norm.T).flatten()

    if kind:
        mask = np.array(
            [e.get("kind") == kind for e in store.entries],
            dtype=bool,
        )
        # Use -inf for masked-out entries so they don't show up in argpartition.
        sims = np.where(mask, sims, -np.inf)

    # argpartition is faster than full sort for top-k.
    n = len(store.entries)
    k = min(top_k, n)
    if k <= 0:
        return []
    top_idx = np.argpartition(-sims, k - 1)[:k]
    # Sort the top-k by similarity descending.
    top_idx = top_idx[np.argsort(-sims[top_idx])]
    return [(int(i), float(sims[i])) for i in top_idx if sims[i] > -np.inf]


# ---------------------------------------------------------------------------
# MCP server and tools.
# ---------------------------------------------------------------------------
mcp = FastMCP("esapi-docs")


@mcp.tool()
async def esapi_lookup(name: str, version: str = DEFAULT_VERSION) -> str:
    """
    Deterministic lookup for a known ESAPI symbol. Use this when you already
    know the API name — it is faster and more precise than esapi_search.

    Resolution order (first match wins):
      1. Fully-qualified id   e.g. 'VMS.TPS.Common.Model.API.PlanSetup.Beams'
      2. Qualified short name e.g. 'PlanSetup.Beams'
      3. Bare short name      e.g. 'Beams' (may return many results)

    Args:
        name: API name to look up.
        version: ESAPI version (default '16.1').

    Returns:
        Formatted entry text. If multiple entries match (e.g. method overloads,
        or a short name shared across types), all are returned.
    """
    try:
        store = get_store(version)
    except FileNotFoundError as e:
        return f"Error: {e}"

    indices = resolve_name(store, name)
    if not indices:
        versions_avail = ", ".join(available_versions()) or "none"
        return (
            f"No entry found for '{name}' in version {version}. "
            f"Available versions: {versions_avail}.\n"
            f"If you meant a semantic question, try esapi_search instead."
        )

    parts = [f"Found {len(indices)} entry/entries for '{name}' (v{version}):\n"]
    for idx in indices:
        parts.append(format_entry(store.entries[idx]))
        parts.append("")  # blank line between
    return "\n".join(parts).rstrip()


@mcp.tool()
async def esapi_search(
    query: str,
    kind: Optional[str] = None,
    version: str = DEFAULT_VERSION,
    top_k: int = 5,
) -> str:
    """
    Semantic search over ESAPI documentation. Use this when you don't know the
    exact symbol — for example, 'how do I get DVH data' or 'what controls
    collimator rotation'.

    Args:
        query: Natural-language question.
        kind: Optional filter, one of:
              class, struct, interface, enum,
              property, method, field, event, constructor, operator.
        version: ESAPI version (default '16.1').
        top_k: Number of results to return (default 5).

    Returns:
        Formatted top-k results with similarity scores.
    """
    if not openai.api_key and not os.getenv("OPENAI_API_KEY"):
        return "Error: OPENAI_API_KEY is not configured on the server."

    if kind is not None and kind not in VALID_KINDS:
        return (
            f"Error: invalid kind '{kind}'. Must be one of: "
            f"{', '.join(sorted(VALID_KINDS))}, or omit for no filter."
        )

    try:
        store = get_store(version)
    except FileNotFoundError as e:
        return f"Error: {e}"

    try:
        results = semantic_search(store, query, kind=kind, top_k=top_k)
    except Exception as e:
        return f"Error during search: {e}"

    if not results:
        return f"No results for '{query}' (v{version}, kind={kind})."

    parts = [
        f"Found {len(results)} result(s) for '{query}' "
        f"(v{version}{', kind=' + kind if kind else ''}):\n"
    ]
    for idx, score in results:
        parts.append(f"--- similarity {score:.3f} ---")
        parts.append(format_entry(store.entries[idx], brief=True))
        parts.append("")
    return "\n".join(parts).rstrip()


# ---------------------------------------------------------------------------
# Optional diagnostics tool. Useful while iterating.
# ---------------------------------------------------------------------------
@mcp.tool()
async def esapi_status() -> str:
    """Report which versions are available and how many entries each has."""
    versions = available_versions()
    if not versions:
        return f"No built versions found under {BUILD_ROOT}."
    lines = [f"Available versions ({len(versions)}):"]
    for v in versions:
        try:
            store = get_store(v)
            lines.append(f"  v{v}: {len(store.entries)} entries")
        except Exception as e:
            lines.append(f"  v{v}: failed to load ({e})")

    api_key = os.getenv("OPENAI_API_KEY")
    if api_key:
        lines.append(f"OpenAI API key configured (ends ...{api_key[-4:]})")
    else:
        lines.append("OpenAI API key NOT configured -- search will fail")

    lines.append(f"Build root: {BUILD_ROOT}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# ESAPI script templates.
# ---------------------------------------------------------------------------
# Map of template_type -> {description, files: {extension: content}}.
# Loaded lazily on first use.
_templates: Optional[dict] = None

TEMPLATE_DESCRIPTIONS = {
    "single_file": "Single C# file script for simple ESAPI operations",
    "binary_plugin": "Binary plugin with .cs and .csproj files for compiled ESAPI plugins",
    "executable_script": "Executable script with .cs and .csproj files for standalone ESAPI applications",
}


def load_templates() -> dict:
    """Load every file under templates/ for each known template type.

    Layout expected:
        templates/
        ├── single_file.cs (and optionally .csproj)
        ├── binary_plugin.cs
        ├── binary_plugin.csproj
        ├── executable_script.cs
        └── executable_script.csproj
    """
    global _templates
    if _templates is not None:
        return _templates

    _templates = {}
    if not TEMPLATES_ROOT.exists():
        print(f"Warning: templates dir not found at {TEMPLATES_ROOT}", file=sys.stderr)
        return _templates

    for template_type, description in TEMPLATE_DESCRIPTIONS.items():
        files: dict[str, str] = {}
        # Load any file matching <template_type>.* in the templates directory.
        for path in TEMPLATES_ROOT.glob(f"{template_type}.*"):
            ext = path.suffix.lstrip(".")  # e.g. 'cs', 'csproj'
            try:
                files[ext] = path.read_text(encoding="utf-8")
            except Exception as e:
                print(f"Warning: failed to read {path}: {e}", file=sys.stderr)
        if files:
            _templates[template_type] = {
                "description": description,
                "files": files,
            }

    print(f"Loaded templates: {list(_templates.keys())}", file=sys.stderr)
    return _templates


@mcp.tool()
async def get_esapi_template(script_type: str = "single_file") -> str:
    """
    Get an ESAPI script template (C# source plus project file where applicable).

    Use this when starting a new ESAPI script and you want a working scaffold
    rather than writing one from scratch.

    Args:
        script_type: Template to retrieve. Options:
            - "single_file"        : simple single C# file script
            - "binary_plugin"      : binary plugin with .cs and .csproj
            - "executable_script"  : executable script with .cs and .csproj
            - "list"               : show all available template types

    Returns:
        The template files concatenated, with each file labelled.
    """
    templates = load_templates()

    if script_type.lower() == "list":
        if not templates:
            return f"No templates available (looked in {TEMPLATES_ROOT})."
        lines = ["Available ESAPI script templates:\n"]
        for name, data in templates.items():
            exts = ", ".join(sorted(data["files"].keys()))
            lines.append(f"- {name}: {data['description']}")
            lines.append(f"    files: {exts}")
        return "\n".join(lines)

    if script_type not in templates:
        available = ", ".join(templates.keys()) or "none"
        return (
            f"Template '{script_type}' not found. Available: {available}. "
            f"Use script_type='list' to see descriptions."
        )

    data = templates[script_type]
    parts = [
        f"ESAPI {script_type.replace('_', ' ').title()} Template",
        f"Description: {data['description']}",
        "",
    ]
    for ext, content in sorted(data["files"].items()):
        parts.append(f"--- {script_type}.{ext} ---")
        parts.append(content)
        parts.append("")
    return "\n".join(parts).rstrip()


# ---------------------------------------------------------------------------
# Entry point.
# ---------------------------------------------------------------------------
def load_env() -> None:
    """Load .env from the repo root if present."""
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


if __name__ == "__main__":
    print("Starting ESAPI docs MCP server...", file=sys.stderr)
    load_env()

    api_key = os.getenv("OPENAI_API_KEY")
    if api_key:
        print(f"OpenAI API key loaded (ends ...{api_key[-4:]})", file=sys.stderr)
        openai.api_key = api_key
    else:
        print("WARNING: OPENAI_API_KEY not set; esapi_search will fail.", file=sys.stderr)

    versions = available_versions()
    if not versions:
        print(
            f"No built versions found under {BUILD_ROOT}. "
            f"Run extraction/1_crawl.py, 2_parse.py, and 3_embed.py first.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Eagerly load the default version so first request is fast.
    if DEFAULT_VERSION in versions:
        try:
            get_store(DEFAULT_VERSION)
        except Exception as e:
            print(f"Warning: failed to preload v{DEFAULT_VERSION}: {e}", file=sys.stderr)

    # Eagerly load templates so any missing-files issues show up at startup.
    load_templates()

    print(f"Available versions: {', '.join(versions)}", file=sys.stderr)
    print("Server ready.", file=sys.stderr)
    mcp.run(transport="stdio")