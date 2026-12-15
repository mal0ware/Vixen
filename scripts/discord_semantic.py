"""Search the Discord index by meaning, not exact words.

    python scripts/discord_semantic.py embed  --db PATH [--threads 4] [--batch 256]
    python scripts/discord_semantic.py search --db PATH "what people think about X"
                                              [--author X] [--since 2023-01-01] [--limit 20]

`embed` adds a vector for each message of three or more words that has none
yet, using a small CPU model (BAAI/bge-small-en-v1.5, 384 dimensions, about
130 MB) in batches with a capped thread count so it stays light next to
Blender. It can be stopped and rerun; it picks up where it left off.
"""

from __future__ import annotations

import argparse
import sqlite3

import numpy as np
from fastembed import TextEmbedding

MODEL = "BAAI/bge-small-en-v1.5"


def connect(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS vectors (id INTEGER PRIMARY KEY, v BLOB)")
    return db


def embed(args: argparse.Namespace) -> None:
    db = connect(args.db)
    model = TextEmbedding(MODEL, threads=args.threads)
    todo = db.execute(
        "SELECT m.id, m.content FROM messages m LEFT JOIN vectors v ON v.id = m.id "
        "WHERE v.id IS NULL AND length(m.content) - length(replace(m.content, ' ', '')) >= 2"
    ).fetchall()
    print(f"{len(todo)} messages to embed")
    for i in range(0, len(todo), args.batch):
        chunk = todo[i : i + args.batch]
        vecs = model.embed([t[:512] for _, t in chunk], batch_size=args.batch)
        db.executemany(
            "INSERT OR REPLACE INTO vectors VALUES (?, ?)",
            [
                (mid, v.astype(np.float16).tobytes())
                for (mid, _), v in zip(chunk, vecs, strict=True)
            ],
        )
        db.commit()
        if (i // args.batch) % 40 == 0:
            print(f"  {i + len(chunk)} / {len(todo)}", flush=True)
    print("done")


def search(args: argparse.Namespace) -> None:
    db = connect(args.db)
    sql = (
        "SELECT m.id, v.v FROM vectors v JOIN messages m ON m.id = v.id WHERE 1=1"
        + (" AND m.author LIKE ?" if args.author else "")
        + (" AND m.created_utc >= ?" if args.since else "")
        + (" AND m.created_utc < ?" if args.until else "")
    )
    params = [p for p in (f"%{args.author}%" if args.author else "", args.since, args.until) if p]
    rows = db.execute(sql, params).fetchall()
    if not rows:
        print("no vectors yet; run embed first")
        return
    ids = np.array([r[0] for r in rows])
    mat = np.frombuffer(b"".join(r[1] for r in rows), dtype=np.float16).reshape(len(rows), -1)
    q = next(iter(TextEmbedding(MODEL, threads=2).query_embed(args.query)))
    scores = mat.astype(np.float32) @ q.astype(np.float32)
    for idx in np.argsort(-scores)[: args.limit]:
        when, guild, chan, who, text, link = db.execute(
            "SELECT created_utc, guild, channel, author, content, link FROM messages WHERE id=?",
            (int(ids[idx]),),
        ).fetchone()
        print(f"{scores[idx]:.2f}  {when[:16]}  {guild} #{chan}  {who}: {text[:280]}\n      {link}")


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("embed")
    e.add_argument("--threads", type=int, default=4)
    e.add_argument("--batch", type=int, default=256)
    s = sub.add_parser("search")
    s.add_argument("query")
    for flag in ("--author", "--since", "--until"):
        s.add_argument(flag, default="")
    s.add_argument("--limit", type=int, default=20)
    for sp in (e, s):
        sp.add_argument("--db", required=True)
    args = p.parse_args()
    embed(args) if args.cmd == "embed" else search(args)


if __name__ == "__main__":
    main()
