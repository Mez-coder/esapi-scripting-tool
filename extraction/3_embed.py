"""
Embed parsed ESAPI entries and build a lookup index.

Reads:   build/<version>/entries.jsonl  (produced by 2_parse.py)
Writes:  build/<version>/embeddings.npy  (numpy array, one row per entry)
         build/<version>/lookup.json     (id -> row_index, plus secondary indices)

The composed embedding text for each entry is:

    {kind} {declaring_type}.{name}
    {signature}
    {summary}
    {remarks}

All four lines optional except the first. The fully-qualified name carries
lexical signal; the summary carries semantic signal.

Usage:
    python extraction/3_embed.py --version 16.1
    python extraction/3_embed.py --version 16.1 --resume   # skip if outputs exist
    python extraction/3_embed.py --version 16.1 --dry-run  # compose text but don't call OpenAI

Requires:
    pip install openai numpy tqdm
    Set OPENAI_API_KEY (env var or .env at repo root)
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

import numpy as np
import openai
from tqdm import tqdm

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_ROOT = REPO_ROOT / "build"

EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_DIM = 1536
BATCH_SIZE = 100


def load_env() -> None:
    """Load OPENAI_API_KEY from .env at repo root if present."""
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _strip_parens(name: str) -> str:
    """Drop the parameter list from a member name like 'Foo(Bar, Baz)' -> 'Foo'."""
    paren = name.find("(")
    return name[:paren] if paren != -1 else name


# Splits CamelCase / PascalCase identifiers into space-separated words.
# Handles consecutive capitals (acronyms): 'GetDVHCumulativeData' -> 'Get DVH Cumulative Data'.
# Two passes: insert a space before any capital that follows a lowercase letter or digit;
# then insert a space between an acronym and a following capitalised word
# (e.g. 'DVHCumulative' -> 'DVH Cumulative').
_CAMEL_PASS_1 = re.compile(r"(?<=[a-z0-9])([A-Z])")
_CAMEL_PASS_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")


def split_camel_case(name: str) -> str:
    """Split a CamelCase identifier into space-separated words.

    Examples:
      GetDVHCumulativeData -> Get DVH Cumulative Data
      ControlPoints        -> Control Points
      VVector              -> VVector  (single token, no internal lowercase)
      ID                   -> ID
    """
    if not name:
        return name
    s = _CAMEL_PASS_1.sub(r" \1", name)
    s = _CAMEL_PASS_2.sub(r"\1 \2", s)
    return s.strip()


def _short_type_name(qualified: str) -> str:
    """Get the short tail of a qualified type. 'System.Boolean' -> 'Boolean'.

    Strips namespace prefixes and any generic argument list, e.g.
    'System.Collections.Generic.IEnumerable<Beam>' -> 'IEnumerable'.
    """
    if not qualified:
        return qualified
    # Strip generics first.
    bare = qualified.split("<", 1)[0]
    # Then take the last dotted component.
    return bare.rsplit(".", 1)[-1]


def compose_paraphrase(entry: dict) -> Optional[str]:
    """Build a natural-language paraphrase line for an entry.

    The goal is to surface a phrase a human would actually type. CamelCase
    identifiers like 'GetDVHCumulativeData' are tokenised poorly by embedding
    models; spelling them out as 'Get DVH Cumulative Data' makes individual
    words available for semantic match.

    For methods and constructors, we also append 'for a {FirstParamType}'
    so queries like 'DVH for a structure' have a literal anchor.

    Returns None if there's nothing useful to add.
    """
    kind = entry.get("kind", "")
    name = entry.get("name", "")
    short = _strip_parens(name)
    if not short:
        return None

    spelled = split_camel_case(short)

    # For methods/constructors, append the first parameter's type as
    # 'for a {Type}' so queries like 'DVH for a structure' have an anchor.
    if kind in {"method", "constructor"}:
        params = entry.get("parameters") or []
        if params:
            first_type = _short_type_name(params[0].get("type", ""))
            if first_type:
                return f"{spelled} for a {first_type}"
        return spelled

    # For properties / fields, just the spelled-out name.
    return spelled


def compose_embed_text(entry: dict) -> str:
    """Build the text we embed for an entry.

    Layout:
        {kind} {DeclaringType.Name}              <- short header, no params
        {paraphrase}                              <- CamelCase split, query-shaped
        Signature: {signature}
        Returns: {return_type}                    <- spelled out for natural-language match
        Parameters: {type1} {name1}, {type2} {name2}, ...   <- types/names only, no prose
        Summary: {summary}
        Remarks: {remarks}

    Notes on what we deliberately exclude:
      - Prose parameter descriptions: previously included, dropped because
        they bloat the embedding without containing query-shaped phrasing.
      - The redundant param signature in the header: duplicates the
        signature line and dilutes the prose signal.
    """
    kind = entry.get("kind", "")
    name = entry.get("name", "")
    declaring = entry.get("declaring_type")

    short_name = _strip_parens(name) if declaring else name

    if declaring:
        header = f"{kind} {declaring}.{short_name}"
    else:
        header = f"{kind} {short_name}"

    parts: list[str] = [header]

    paraphrase = compose_paraphrase(entry)
    if paraphrase and paraphrase != short_name:
        # Skip if the paraphrase didn't add anything (e.g. single-token names).
        if declaring:
            declaring_split = split_camel_case(declaring)
            parts.append(f"{declaring_split}: {paraphrase}")
        else:
            parts.append(paraphrase)

    if entry.get("signature"):
        parts.append(f"Signature: {entry['signature']}")

    return_type = entry.get("return_type")
    if return_type and kind not in {"constructor", "class", "struct", "interface", "enum"}:
        parts.append(f"Returns: {return_type}")

    # Keep parameter names and types but drop prose descriptions.
    params = entry.get("parameters") or []
    if params:
        param_strs = []
        for p in params:
            ptype = p.get("type", "")
            pname = p.get("name", "")
            param_strs.append(f"{ptype} {pname}".strip())
        if param_strs:
            parts.append("Parameters: " + ", ".join(param_strs))

    if entry.get("summary"):
        parts.append(f"Summary: {entry['summary']}")
    if entry.get("remarks"):
        parts.append(f"Remarks: {entry['remarks']}")

    return "\n".join(parts)


def load_entries(path: Path) -> list[dict]:
    """Load all entries from JSONL."""
    entries: list[dict] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            entries.append(json.loads(line))
    return entries


def embed_batch(texts: list[str], model: str) -> list[list[float]]:
    """Embed a single batch with retry-on-failure for individual items."""
    try:
        response = openai.embeddings.create(
            model=model,
            input=texts,
            encoding_format="float",
        )
        return [item.embedding for item in response.data]
    except Exception as e:
        # Fall back to one-by-one to isolate the bad input(s).
        print(f"\n  Batch failed ({e}); retrying items individually...", file=sys.stderr)
        out: list[list[float]] = []
        for text in texts:
            try:
                response = openai.embeddings.create(
                    model=model,
                    input=[text],
                    encoding_format="float",
                )
                out.append(response.data[0].embedding)
                time.sleep(0.2)
            except Exception as e2:
                print(f"    Failed to embed '{text[:60]}...': {e2}", file=sys.stderr)
                out.append([0.0] * EMBEDDING_DIM)
        return out


def embed_all(texts: list[str], model: str, batch_size: int) -> np.ndarray:
    """Embed every text in order, returning a numpy array of shape (N, D)."""
    all_vectors: list[list[float]] = []
    total = len(texts)
    for i in tqdm(range(0, total, batch_size), desc="Embedding"):
        batch = texts[i : i + batch_size]
        vectors = embed_batch(batch, model)
        all_vectors.extend(vectors)
        time.sleep(0.1)  # gentle pacing
    return np.array(all_vectors, dtype=np.float32)


def build_lookup(entries: list[dict]) -> dict:
    """Build the lookup tables.

    Three indices:
      - by_id:           fully-qualified id -> row_index (1:1)
      - by_qualified:    'DeclaringType.Name' -> [row_indices]   (members only)
      - by_short_name:   'Name' -> [row_indices]                  (everything)
    Multi-value indices are lists because of overloads (multiple methods with
    the same name) and shared short names across types.
    """
    by_id: dict[str, int] = {}
    by_qualified: dict[str, list[int]] = {}
    by_short_name: dict[str, list[int]] = {}

    for idx, entry in enumerate(entries):
        eid = entry["id"]
        name = entry.get("name", "")
        declaring = entry.get("declaring_type")

        by_id[eid] = idx
        by_short_name.setdefault(name, []).append(idx)
        if declaring:
            qualified = f"{declaring}.{name}"
            by_qualified.setdefault(qualified, []).append(idx)
        else:
            # Type-level entries also get indexed by their short name in by_qualified
            # so a query for 'PlanSetup' resolves to the type entry directly.
            by_qualified.setdefault(name, []).append(idx)

    return {
        "by_id": by_id,
        "by_qualified": by_qualified,
        "by_short_name": by_short_name,
        "embedding_model": EMBEDDING_MODEL,
        "embedding_dim": EMBEDDING_DIM,
    }


def main():
    parser = argparse.ArgumentParser(description="Embed ESAPI entries and build lookup indices.")
    parser.add_argument("--version", required=True, help="Documentation version, e.g. 16.1")
    parser.add_argument("--model", default=EMBEDDING_MODEL, help="OpenAI embedding model")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    parser.add_argument("--resume", action="store_true",
                        help="Skip embedding if outputs already exist")
    parser.add_argument("--dry-run", action="store_true",
                        help="Compose embedding texts and write lookup, but skip OpenAI calls")
    args = parser.parse_args()

    load_env()

    entries_path = BUILD_ROOT / args.version / "entries.jsonl"
    if not entries_path.exists():
        sys.exit(f"Entries file not found: {entries_path}. Run 2_parse.py first.")

    embeddings_path = BUILD_ROOT / args.version / "embeddings.npy"
    lookup_path = BUILD_ROOT / args.version / "lookup.json"
    embed_text_preview = BUILD_ROOT / args.version / "embed_texts.preview.txt"

    if args.resume and embeddings_path.exists() and lookup_path.exists():
        print(f"Outputs already present at {embeddings_path.parent}, skipping (--resume).")
        return

    print(f"Loading entries from {entries_path}")
    entries = load_entries(entries_path)
    print(f"Loaded {len(entries)} entries")

    # Compose the texts.
    texts = [compose_embed_text(e) for e in entries]

    # Write a small preview file so we can sanity-check what's being embedded.
    with open(embed_text_preview, "w", encoding="utf-8") as f:
        for i, (entry, text) in enumerate(zip(entries[:20], texts[:20])):
            f.write(f"--- [{i}] {entry['id']} ---\n{text}\n\n")
    print(f"Preview of first 20 embedding texts: {embed_text_preview}")

    # Build lookup independently of embeddings, so dry-run still produces it.
    lookup = build_lookup(entries)
    with open(lookup_path, "w", encoding="utf-8") as f:
        json.dump(lookup, f, indent=2)
    print(f"Wrote lookup: {lookup_path}")

    if args.dry_run:
        print("Dry run; skipping OpenAI calls.")
        return

    # Check API key.
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        sys.exit(
            "OPENAI_API_KEY not set. Either export it or put it in .env at the repo root."
        )
    openai.api_key = api_key

    print(f"Embedding {len(texts)} entries with {args.model} (batch size {args.batch_size})")
    embeddings = embed_all(texts, args.model, args.batch_size)
    print(f"Embeddings shape: {embeddings.shape}")

    np.save(embeddings_path, embeddings)
    print(f"Wrote embeddings: {embeddings_path}")

    # Sanity check: every row should have non-zero norm (zero rows mean failed embeds).
    norms = np.linalg.norm(embeddings, axis=1)
    n_zero = int((norms == 0).sum())
    if n_zero:
        print(f"WARNING: {n_zero} entries have zero-vector embeddings (failed during API call).")
    print(f"Min norm: {norms.min():.4f}, Max norm: {norms.max():.4f}, Mean: {norms.mean():.4f}")


if __name__ == "__main__":
    main()
