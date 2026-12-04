# -*- coding: utf-8 -*-
"""Optional zero-dependency local semantic hybrid retrieval plugin (`O10 / M4+`).

Stores derived L2-normalized float32 embeddings in `$LYDITE_HOME/entries.db`
(`entry_embeddings`, Option A) via `lyd maintain --embed`, while keeping lossless
JSONL exports free of derived vectors and allowing `?mode=ro` post-filter RRF
fusion with silent pure-FTS5 fallback whenever unconfigured or offline.
"""

from __future__ import annotations

import hashlib
import json
import math
import operator
import os
import sqlite3
import struct
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Sequence

from lydite import entry_schema as ES

ENV_URL = "LYDITE_EMBED_URL"
ENV_MODEL = "LYDITE_EMBED_MODEL"
ENV_API_KEY = "LYDITE_EMBED_API_KEY"
ENV_TIMEOUT = "LYDITE_EMBED_TIMEOUT"
ENV_AUTO_SYNC = "LYDITE_EMBED_AUTO_SYNC"

CONFIG_FILENAME = "config.json"
DEFAULT_TIMEOUT = 10.0
DEFAULT_MIN_SIM = 0.25
_SQLITE_IN_CHUNK = 450

EmbedFn = Callable[[list[str]], list[list[float]]]


def _parse_timeout(raw: object) -> float:
    if raw is None or raw == "":
        return DEFAULT_TIMEOUT
    try:
        val = float(raw)
        return val if math.isfinite(val) and val > 0.0 else DEFAULT_TIMEOUT
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT


def _parse_optional_bool(raw: object) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    return None


def config_path(root: Path | str | None = None) -> Path:
    """Return `$LYDITE_HOME/config.json`."""
    from lydite import store

    data_root = Path(root) if root is not None else store.default_data_root()
    return data_root / CONFIG_FILENAME


def load_file_config(root: Path | str | None = None) -> dict:
    """Read the persisted `embedding` section from `$LYDITE_HOME/config.json` (read-only)."""
    path = config_path(root)
    try:
        if not path.is_file():
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    emb = raw.get("embedding")
    return dict(emb) if isinstance(emb, dict) else {}


def save_file_config(
    root: Path | str | None = None,
    *,
    url: str | None = None,
    model: str | None = None,
    api_key_env: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    auto_sync: bool = True,
    clear: bool = False,
) -> dict:
    """Atomically persist or clear the `embedding` section in `$LYDITE_HOME/config.json`."""
    path = config_path(root)
    existing: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}

    if clear:
        existing.pop("embedding", None)
    else:
        clean_url = (url or "").strip()
        clean_model = (model or "").strip()
        if not clean_url or not clean_model:
            raise ValueError("both embedding url and model are required")
        _resolve_embed_endpoint(clean_url)
        clean_key_env = (api_key_env or "").strip()
        eff_timeout = _parse_timeout(timeout)
        existing["embedding"] = {
            "url": clean_url,
            "model": clean_model,
            "api_key_env": clean_key_env,
            "timeout": eff_timeout,
            "auto_sync": bool(auto_sync),
        }

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(existing, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise

    return get_config(root=root)


def get_config(
    root: Path | str | None = None,
    *,
    url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    timeout: float | None = None,
) -> dict:
    """Resolve embedding settings: explicit args > env vars > `$LYDITE_HOME/config.json`."""
    file_cfg = load_file_config(root)

    env_url = os.environ.get(ENV_URL, "").strip()
    env_model = os.environ.get(ENV_MODEL, "").strip()
    env_key = os.environ.get(ENV_API_KEY, "").strip()
    env_timeout = os.environ.get(ENV_TIMEOUT, "").strip()
    env_auto_sync = _parse_optional_bool(os.environ.get(ENV_AUTO_SYNC, ""))

    file_url = str(file_cfg.get("url") or "").strip()
    file_model = str(file_cfg.get("model") or "").strip()
    file_key_env = str(file_cfg.get("api_key_env") or "").strip()
    file_timeout = file_cfg.get("timeout")
    file_auto_sync = _parse_optional_bool(file_cfg.get("auto_sync"))

    eff_url = (url if url is not None else (env_url or file_url)).strip()
    eff_model = (model if model is not None else (env_model or file_model)).strip()
    if api_key is not None:
        eff_key = api_key.strip()
    elif env_key:
        eff_key = env_key
    elif file_key_env:
        eff_key = os.environ.get(file_key_env, "").strip()
    else:
        eff_key = ""

    if timeout is not None and math.isfinite(float(timeout)) and float(timeout) > 0.0:
        eff_timeout = float(timeout)
    elif env_timeout:
        eff_timeout = _parse_timeout(env_timeout)
    elif file_timeout is not None:
        eff_timeout = _parse_timeout(file_timeout)
    else:
        eff_timeout = DEFAULT_TIMEOUT

    enabled = bool(eff_url and eff_model)
    if url is not None or model is not None:
        source = "arg" if enabled else "none"
    elif env_url or env_model:
        source = "env" if enabled else "none"
    elif file_url or file_model:
        source = "config" if enabled else "none"
    else:
        source = "none"

    if env_auto_sync is not None:
        eff_auto_sync = env_auto_sync
    elif file_auto_sync is not None:
        eff_auto_sync = file_auto_sync
    else:
        eff_auto_sync = bool(source == "config")

    return {
        "url": eff_url,
        "model": eff_model,
        "api_key": eff_key,
        "api_key_env": file_key_env,
        "timeout": eff_timeout,
        "auto_sync": eff_auto_sync,
        "source": source,
        "config_path": str(config_path(root)),
        "enabled": enabled,
    }


def is_configured(root: Path | str | None = None) -> bool:
    """Return True when embedding URL and model are configured via env or `config.json`."""
    return bool(get_config(root=root)["enabled"])


def should_auto_sync(root: Path | str | None = None) -> bool:
    """Return True when embeddings are configured and automatic sync is enabled."""
    cfg = get_config(root=root)
    return bool(cfg["enabled"] and cfg["auto_sync"])


def _row_get(row: sqlite3.Row | dict, key: str, default: object = "") -> object:
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def embedding_text_for_row(row: sqlite3.Row | dict) -> str:
    """Build canonical text to embed for one entry row."""
    kind = str(_row_get(row, "kind", "") or "").strip()
    name = str(_row_get(row, "name", "") or "").strip()
    text = str(_row_get(row, "text", "") or "").strip()
    why = str(_row_get(row, "why", "") or "").strip()

    head = f"[{kind}:{name}]" if name else f"[{kind}]"
    parts = [f"{head} {text}".strip()]
    if why:
        parts.append(f"why: {why}")

    payload_obj = _row_get(row, "payload", None)
    if payload_obj is None:
        raw_pj = _row_get(row, "payload_json", None)
        if isinstance(raw_pj, str) and raw_pj.strip():
            try:
                payload_obj = json.loads(raw_pj)
            except json.JSONDecodeError:
                payload_obj = None
    if isinstance(payload_obj, dict):
        trigger = str(payload_obj.get("trigger") or "").strip()
        if trigger:
            parts.append(f"trigger: {trigger}")
        steps = [str(s).strip() for s in (payload_obj.get("steps") or []) if str(s).strip()]
        if steps:
            parts.append("steps: " + "; ".join(steps))
    return "\n".join(parts)


def content_sha256(embed_text: str) -> str:
    return hashlib.sha256(embed_text.encode("utf-8")).hexdigest()


def normalize_vector(vec: Sequence[float]) -> tuple[float, ...]:
    """Convert raw numeric sequence to an L2-normalized tuple, or empty tuple if invalid."""
    if not isinstance(vec, (list, tuple)) or not vec:
        return ()
    try:
        floats = [float(x) for x in vec]
    except (TypeError, ValueError):
        return ()
    if any(not math.isfinite(x) for x in floats):
        return ()
    norm_sq = sum(x * x for x in floats)
    if norm_sq <= 0.0:
        return ()
    inv = 1.0 / math.sqrt(norm_sq)
    return tuple(x * inv for x in floats)


def pack_unit_vector(unit_vec: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(unit_vec)}f", *unit_vec)


def unpack_vector(blob: bytes, dim: int) -> tuple[float, ...]:
    return struct.unpack(f"<{dim}f", blob)


def dot_unit(q_vec: Sequence[float], e_vec: Sequence[float]) -> float:
    return float(sum(map(operator.mul, q_vec, e_vec)))


def _resolve_embed_endpoint(raw_url: str) -> tuple[str, str]:
    parsed = urllib.parse.urlsplit(raw_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"unsupported embedding endpoint URL: {raw_url!r}")
    path = parsed.path or ""
    clean_path = path.rstrip("/")
    if clean_path.endswith("/api/embed"):
        mode = "ollama_embed"
        eff_path = clean_path
    elif clean_path.endswith("/embeddings"):
        mode = "openai"
        eff_path = clean_path
    elif clean_path.endswith("/v1"):
        mode = "openai"
        eff_path = clean_path + "/embeddings"
    elif clean_path == "":
        mode = "openai"
        eff_path = "/v1/embeddings"
    else:
        mode = "openai"
        eff_path = clean_path
    eff_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, eff_path, parsed.query, ""))
    return eff_url, mode


def _http_post_json(url: str, payload: dict, *, api_key: str = "", timeout: float = DEFAULT_TIMEOUT) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("embedding response JSON must be an object")
    return data


def embed_texts(
    texts: Sequence[str],
    *,
    url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    timeout: float | None = None,
) -> list[list[float]]:
    """Call OpenAI-compatible `/v1/embeddings` or Ollama `/api/embed` using stdlib only."""
    items = [str(t) for t in texts]
    if not items:
        return []
    cfg = get_config(url=url, model=model, api_key=api_key, timeout=timeout)
    if not cfg["url"] or not cfg["model"]:
        raise ValueError("embedding endpoint URL and model must both be configured")

    eff_url, mode = _resolve_embed_endpoint(cfg["url"])
    data = _http_post_json(
        eff_url,
        {"model": cfg["model"], "input": items},
        api_key=cfg["api_key"],
        timeout=cfg["timeout"],
    )
    if isinstance(data.get("embeddings"), list):
        vecs = data["embeddings"]
    elif isinstance(data.get("data"), list):
        rows = sorted(
            (r for r in data["data"] if isinstance(r, dict)),
            key=lambda r: int(r.get("index", 0)),
        )
        vecs = [r.get("embedding") for r in rows]
    elif isinstance(data.get("embedding"), list):
        vecs = [data["embedding"]]
    else:
        raise ValueError("unrecognized embedding response schema")

    if len(vecs) != len(items) or any(not isinstance(v, list) or not v for v in vecs):
        raise ValueError(f"embedding count mismatch: expected {len(items)}, got {len(vecs)}")
    return vecs


def has_embeddings_table(con: sqlite3.Connection) -> bool:
    return (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entry_embeddings'"
        ).fetchone()
        is not None
    )


def _chunks(items: list[str], size: int = _SQLITE_IN_CHUNK):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def sync_embeddings(
    root: Path | str | None,
    *,
    project: str | None = None,
    embed_fn: EmbedFn | None = None,
    model: str | None = None,
    url: str | None = None,
    api_key: str | None = None,
    batch_size: int = 32,
    timeout: float | None = None,
) -> dict:
    """Build or update cached vectors ONLY for currently `confirmed` entries."""
    from lydite import store

    data_root = Path(root or store.default_data_root())
    cfg = get_config(root=data_root, url=url, model=model, api_key=api_key, timeout=timeout)
    eff_model = cfg["model"] or ("custom" if embed_fn is not None else "")
    enabled = bool(eff_model and (embed_fn is not None or cfg["url"]))
    if not enabled:
        return {
            "enabled": False,
            "db_exists": False,
            "model": eff_model,
            "checked": 0,
            "embedded": 0,
            "skipped_unchanged": 0,
            "pruned": 0,
            "errors": 0,
            "error_message": "",
        }

    db = store.db_path(data_root)
    if not db.is_file():
        return {
            "enabled": True,
            "db_exists": False,
            "model": eff_model,
            "checked": 0,
            "embedded": 0,
            "skipped_unchanged": 0,
            "pruned": 0,
            "errors": 0,
            "error_message": "",
        }

    eff_batch = max(1, int(batch_size))
    runner: EmbedFn = (
        embed_fn
        if embed_fn is not None
        else (
            lambda batch: embed_texts(
                batch,
                url=cfg["url"],
                model=eff_model,
                api_key=cfg["api_key"],
                timeout=cfg["timeout"],
            )
        )
    )

    with store.write_lock(data_root):
        con = store._connect_rw(db)
        try:
            store._ensure_schema(con)
            if project is not None:
                conf_rows = con.execute(
                    "SELECT id, kind, name, text, why, project, payload_json "
                    "FROM entries WHERE state = 'confirmed' AND project = ? ORDER BY id ASC",
                    (project,),
                ).fetchall()
                existing_rows = con.execute(
                    "SELECT ee.entry_id, ee.content_sha256, e.project "
                    "FROM entry_embeddings ee LEFT JOIN entries e ON e.id = ee.entry_id "
                    "WHERE ee.model = ?",
                    (eff_model,),
                ).fetchall()
            else:
                conf_rows = con.execute(
                    "SELECT id, kind, name, text, why, project, payload_json "
                    "FROM entries WHERE state = 'confirmed' ORDER BY id ASC"
                ).fetchall()
                existing_rows = con.execute(
                    "SELECT entry_id, content_sha256, '' AS project "
                    "FROM entry_embeddings WHERE model = ?",
                    (eff_model,),
                ).fetchall()

            confirmed_by_id: dict[str, tuple[str, str]] = {}
            for r in conf_rows:
                etext = embedding_text_for_row(r)
                confirmed_by_id[r["id"]] = (etext, content_sha256(etext))

            existing_sha: dict[str, str] = {}
            prune_ids: list[str] = []
            for er in existing_rows:
                eid = er["entry_id"]
                existing_sha[eid] = er["content_sha256"]
                if eid not in confirmed_by_id:
                    if project is None or er["project"] is None or er["project"] == project:
                        prune_ids.append(eid)

            to_embed: list[tuple[str, str, str]] = []
            skipped_unchanged = 0
            for eid, (etext, csha) in confirmed_by_id.items():
                if existing_sha.get(eid) == csha:
                    skipped_unchanged += 1
                else:
                    to_embed.append((eid, etext, csha))

            upserts: list[tuple[str, str, int, str, bytes, str]] = []
            errors = 0
            error_message = ""
            now_ts = ES.now_utc()

            for start in range(0, len(to_embed), eff_batch):
                chunk = to_embed[start : start + eff_batch]
                try:
                    raw_vecs = runner([c[1] for c in chunk])
                except (urllib.error.URLError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                    errors += len(chunk)
                    error_message = str(exc)
                    break
                if len(raw_vecs) != len(chunk):
                    errors += len(chunk)
                    error_message = f"embedding count mismatch: expected {len(chunk)}, got {len(raw_vecs)}"
                    break
                for (eid, _etext, csha), raw_vec in zip(chunk, raw_vecs):
                    unit = normalize_vector(raw_vec)
                    if not unit:
                        errors += 1
                        error_message = f"invalid/zero embedding vector returned for {eid}"
                        continue
                    upserts.append(
                        (eid, eff_model, len(unit), csha, pack_unit_vector(unit), now_ts)
                    )

            con.execute("BEGIN IMMEDIATE")
            try:
                for batch_ids in _chunks(prune_ids):
                    ph = ", ".join("?" for _ in batch_ids)
                    con.execute(
                        f"DELETE FROM entry_embeddings WHERE model = ? AND entry_id IN ({ph})",
                        [eff_model, *batch_ids],
                    )
                if upserts:
                    con.executemany(
                        "INSERT INTO entry_embeddings(entry_id, model, dim, content_sha256, vector_blob, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(entry_id, model) DO UPDATE SET "
                        "dim = excluded.dim, content_sha256 = excluded.content_sha256, "
                        "vector_blob = excluded.vector_blob, updated_at = excluded.updated_at",
                        upserts,
                    )
                con.execute("COMMIT")
            except Exception:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.DatabaseError:
                    pass
                raise

            return {
                "enabled": True,
                "db_exists": True,
                "model": eff_model,
                "checked": len(conf_rows),
                "embedded": len(upserts),
                "skipped_unchanged": skipped_unchanged,
                "pruned": len(prune_ids),
                "errors": errors,
                "error_message": error_message,
            }
        finally:
            con.close()


def vector_rank_candidates_ro(
    con: sqlite3.Connection,
    candidate_ids: Sequence[str],
    query: str,
    *,
    root: Path | str | None = None,
    embed_fn: EmbedFn | None = None,
    model: str | None = None,
    url: str | None = None,
    api_key: str | None = None,
    timeout: float | None = None,
    min_sim: float = DEFAULT_MIN_SIM,
    fallback_info: dict | None = None,
) -> list[tuple[str, float]]:
    """Read-only cosine similarity ranking strictly over pre-authorized `candidate_ids`."""
    q = (query or "").strip()
    if not q or not candidate_ids or not has_embeddings_table(con):
        return []

    cfg = get_config(root=root, url=url, model=model, api_key=api_key, timeout=timeout)
    eff_model = cfg["model"] or ("custom" if embed_fn is not None else "")
    if not eff_model or (embed_fn is None and not cfg["url"]):
        return []

    unique_ids = list(dict.fromkeys(str(cid) for cid in candidate_ids if cid))
    if not unique_ids:
        return []

    cached_rows: list[sqlite3.Row] = []
    for batch in _chunks(unique_ids):
        ph = ", ".join("?" for _ in batch)
        cached_rows.extend(
            con.execute(
                f"SELECT entry_id, dim, vector_blob FROM entry_embeddings "
                f"WHERE model = ? AND entry_id IN ({ph})",
                [eff_model, *batch],
            ).fetchall()
        )
    if not cached_rows:
        return []

    try:
        raw_vecs = (
            embed_fn([q])
            if embed_fn is not None
            else embed_texts(
                [q],
                url=cfg["url"],
                model=eff_model,
                api_key=cfg["api_key"],
                timeout=cfg["timeout"],
            )
        )
    except (urllib.error.URLError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
        if fallback_info is not None:
            fallback_info["fallback"] = True
            fallback_info["error"] = str(exc)
        else:
            sys.stderr.write(
                f"[lydite] vector search error ({exc}); fell back to FTS5\n"
            )
        return []

    if not raw_vecs:
        if fallback_info is not None:
            fallback_info["fallback"] = True
            fallback_info["error"] = "embedding provider returned empty vector list"
        return []
    q_unit = normalize_vector(raw_vecs[0])
    if not q_unit:
        if fallback_info is not None:
            fallback_info["fallback"] = True
            fallback_info["error"] = "embedding provider returned invalid/zero vector"
        return []
    q_dim = len(q_unit)

    scored: list[tuple[str, float]] = []
    for row in cached_rows:
        dim = int(row["dim"])
        blob = row["vector_blob"]
        if dim != q_dim or not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) != dim * 4:
            continue
        e_vec = unpack_vector(bytes(blob), dim)
        sim = dot_unit(q_unit, e_vec)
        if sim >= min_sim:
            scored.append((row["entry_id"], sim))

    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored


def rrf_fuse(
    lexical_ids: Sequence[str],
    vector_ranked: Sequence[tuple[str, float]],
    *,
    strict_count: int | None = None,
    k: int = 60,
    fallback_weight: float = 0.7,
) -> list[tuple[str, float]]:
    """Fuse lexical ranks and vector similarity ranks via Reciprocal Rank Fusion."""
    lex_rank: dict[str, int] = {}
    for idx, eid in enumerate(lexical_ids, start=1):
        if eid not in lex_rank:
            lex_rank[eid] = idx

    vec_rank: dict[str, int] = {}
    vec_sim: dict[str, float] = {}
    for idx, (eid, sim) in enumerate(vector_ranked, start=1):
        if eid not in vec_rank:
            vec_rank[eid] = idx
            vec_sim[eid] = sim

    all_ids = list(dict.fromkeys([*lex_rank.keys(), *vec_rank.keys()]))
    fused: list[tuple[str, float, int, int, float]] = []
    for eid in all_ids:
        score = 0.0
        r_lex = lex_rank.get(eid)
        r_vec = vec_rank.get(eid)
        if r_lex is not None:
            w = 1.0 if (strict_count is None or r_lex <= strict_count) else fallback_weight
            score += w / (k + r_lex)
        if r_vec is not None:
            score += 1.0 / (k + r_vec)
        has_lex = 1 if r_lex is not None else 0
        lex_tie = -(r_lex if r_lex is not None else 10**9)
        fused.append((eid, score, has_lex, lex_tie, vec_sim.get(eid, 0.0)))

    fused.sort(key=lambda it: (-it[1], -it[2], -it[3], -it[4], it[0]))
    return [(eid, score) for eid, score, *_ in fused]
