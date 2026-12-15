"""Loader for Discord's data package: no network, no Discord token, no fastembed."""

import importlib.util
import sqlite3
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "discord_export"
spec = importlib.util.spec_from_file_location(
    "discord_export_load", ROOT / "scripts" / "discord_export_load.py"
)
loader = importlib.util.module_from_spec(spec)
sys.modules["discord_export_load"] = loader
spec.loader.exec_module(loader)

DM, GUILD, GROUP = 200000000000000001, 200000000000000002, 300000000000000003
ME = 111111111111111111


def make_zip(dest: Path, prefix: str = "") -> Path:
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(FIXTURE.rglob("*")):
            if p.is_file():
                zf.write(p, prefix + p.relative_to(FIXTURE).as_posix())
    return dest


def load(db: Path, export: Path, *extra: str) -> int:
    return loader.main(["--db", str(db), "--export", str(export), *extra])


def rows(db: Path) -> list[tuple]:
    with sqlite3.connect(db) as c:
        return c.execute("SELECT * FROM messages ORDER BY id").fetchall()


def test_loads_folder(tmp_path, capsys):
    db = tmp_path / "idx.db"
    assert load(db, FIXTURE) == 0
    out = capsys.readouterr().out
    assert "3 channel(s), 7 message(s), 7 new row(s)" in out
    assert "1 skipped" in out

    got = {r[0]: r for r in rows(db)}
    assert len(got) == 7
    assert all(r[5] == ME and r[6] == "fixtureuser" for r in got.values())

    dm = got[1000000000000000001]
    assert dm[1:5] == (0, "Direct Messages", DM, "DM with friendo")
    assert dm[7] == "2024-03-01T12:00:00+00:00"
    assert dm[11] == f"https://discord.com/channels/@me/{DM}/1000000000000000001"

    assert got[1000000000000000002][8] == "café ☕ naïve 日本語 🦊"
    assert got[1000000000000000003][8] == "" and got[1000000000000000003][9] == 2

    g = got[1000000000000000004]
    assert g[1:5] == (900000000000000001, "Fixture Guild", GUILD, "general")
    assert g[7] == "2024-04-02T06:30:00+00:00"  # +02:00 converted to UTC
    assert g[11] == f"https://discord.com/channels/900000000000000001/{GUILD}/1000000000000000004"

    grp = got[1000000000000000007]
    assert grp[1:5] == (0, "Group DM", GROUP, "the gang")
    assert grp[8] == "two\nlines ünïcödé" and grp[9] == 1
    assert got[1000000000000000006][7] == "2020-05-01T10:00:00.123000+00:00"

    with sqlite3.connect(db) as c:
        assert c.execute("SELECT path, messages, new_rows, skipped FROM imports").fetchall() == [
            (str(FIXTURE.resolve()), 7, 7, 1)
        ]
        assert c.execute("SELECT COUNT(*), MAX(last_id) FROM channels").fetchone() == (3, None)


def test_fts_finds_words(tmp_path):
    db = tmp_path / "idx.db"
    load(db, FIXTURE)
    with sqlite3.connect(db) as c:
        q = (
            "SELECT m.id FROM messages_fts f JOIN messages m ON m.id = f.rowid "
            "WHERE messages_fts MATCH ?"
        )
        assert c.execute(q, ("pineapple",)).fetchall()
        hit = c.execute(q, ("friday",)).fetchall()
        assert hit == [(1000000000000000005,)]
        assert c.execute(q, ("cafe",)).fetchall()


def test_rerun_is_idempotent(tmp_path, capsys):
    db = tmp_path / "idx.db"
    load(db, FIXTURE)
    capsys.readouterr()
    load(db, FIXTURE)
    assert "0 new row(s), 7 already indexed" in capsys.readouterr().out
    assert len(rows(db)) == 7
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM messages_fts").fetchone() == (7,)
        assert [r[0] for r in c.execute("SELECT new_rows FROM imports ORDER BY id")] == [7, 0]


def test_does_not_overwrite_bot_indexed_row(tmp_path):
    db = tmp_path / "idx.db"
    conn = loader.connect(str(db))
    conn.execute(
        loader.INSERT_MESSAGE,
        (1000000000000000004, 1, "G", GUILD, "general", ME, "bot-view", "t", "x", 0, 5, "l"),
    )
    conn.commit()
    conn.close()
    load(db, FIXTURE)
    got = {r[0]: r for r in rows(db)}
    assert got[1000000000000000004][6] == "bot-view" and got[1000000000000000004][10] == 5
    assert len(got) == 7


def test_dry_run_writes_nothing(tmp_path, capsys):
    db = tmp_path / "idx.db"
    assert load(db, FIXTURE, "--dry-run") == 0
    assert not db.exists()
    assert "dry run: 3 channel(s), 7 message(s), 7 new row(s)" in capsys.readouterr().out

    load(db, FIXTURE)
    before = db.read_bytes()
    capsys.readouterr()
    load(db, FIXTURE, "--dry-run")
    assert "0 new row(s)" in capsys.readouterr().out
    assert db.read_bytes() == before


@pytest.mark.parametrize("prefix", ["", "package/"])
def test_zip_matches_folder(tmp_path, prefix):
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    load(a, FIXTURE)
    load(b, make_zip(tmp_path / "package.zip", prefix))
    assert rows(a) == rows(b) and len(rows(a)) == 7


def test_malformed_rows_skipped(tmp_path):
    data = loader.load_export(FIXTURE)
    assert data.skipped == 1
    assert "this row is malformed" not in [r[8] for r in data.rows]


def test_author_name_override_and_missing_files(tmp_path):
    data = loader.load_export(FIXTURE, author_name="Mal")
    assert {r[6] for r in data.rows} == {"Mal"}

    empty = tmp_path / "empty"
    (empty / "Messages" / "c5").mkdir(parents=True)
    (empty / "Messages" / "c5" / "messages.json").write_text("not json", encoding="utf-8")
    data = loader.load_export(empty)
    assert data.author_id is None and data.rows == [] and data.skipped == 1
    assert data.channels[0].name == "DM 5"


def test_missing_export_is_an_error(tmp_path):
    assert load(tmp_path / "x.db", tmp_path / "nope.zip") == 2
    assert not (tmp_path / "x.db").exists()


def test_corrupt_zip_member_is_skipped_not_fatal(tmp_path):
    """A damaged file inside the package is skipped; the rest still loads."""
    zpath = make_zip(tmp_path / "package.zip")
    with zipfile.ZipFile(zpath) as z:
        info = next(i for i in z.infolist() if i.filename.endswith("messages.json"))
    data = bytearray(zpath.read_bytes())
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    for i in range(start, start + min(info.compress_size, 40)):
        data[i] ^= 0xFF
    zpath.write_bytes(bytes(data))
    whole = loader.load_export(FIXTURE)
    damaged = loader.load_export(zpath)  # must not raise
    assert 0 < len(damaged.rows) < len(whole.rows)
