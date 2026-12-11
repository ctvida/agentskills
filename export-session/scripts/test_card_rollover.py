import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("se", Path(__file__).with_name("session-exporter.py"))
se = importlib.util.module_from_spec(spec); spec.loader.exec_module(se)


def test_rollover_keeps_newest_dated_section(tmp_path, monkeypatch):
    monkeypatch.setattr(se, "CARD_BYTES", 200)
    card = tmp_path / "_index.md"
    card.write_text("---\nnext_action: x\n---\n# c\n\n## State (2026-12-08)\nnew\n\n"
                    "## State (2026-12-01)\n" + "old\n" * 60 + "\n## Judgment calls\nkeep\n")
    (tmp_path / "findings.md").write_text("# f\n\nintro\n\n## State (2026-11-01)\nolder\n")
    assert se.rollover_card(card) == []
    c, f = card.read_text(), (tmp_path / "findings.md").read_text()
    assert "2026-12-08" in c and "2026-12-01" not in c and "## Judgment calls\nkeep" in c
    assert f.index("2026-12-01") < f.index("2026-11-01") and "intro" in f
