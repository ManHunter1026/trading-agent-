"""The one-page overview: every desk, and the team as equal parts of one account."""
import pytest

from tradingfirm.paper_team import main


def record(root, name, title, verdict, rows):
    (root / name).mkdir()
    (root / name / "STATUS.md").write_text(f"# Paper trading record: {title}\n\n**Verdict: {verdict}. Judge it later.**\n")
    (root / name / "daily.csv").write_text("date,bot,spy\n" + "".join(f"{d},{b},{s}\n" for d, b, s in rows))


def test_the_team_is_the_average_of_its_desks(tmp_path):
    record(tmp_path, "a", "first desk", "too early", [("2027-01-04", 110_000, 100_000), ("2027-01-05", 99_000, 101_000),
                                                     ("2027-01-06", 100_000, 102_000)])
    record(tmp_path, "b", "second desk", "drop it: it is losing money", [("2027-01-05", 95_000, 100_000)])   # started later, then stopped
    assert main([str(tmp_path), "a", "b", "not_there_yet"]) == 0
    page = (tmp_path / "README.md").read_text()
    assert "| [first desk](a/STATUS.md) | 2027-01-04 | 3 | $100,000 | +0.00% | 10.00% | too early |" in page
    assert "| [second desk](b/STATUS.md) | 2027-01-05 | 1 | $95,000 | -5.00% | 5.00% | drop it |" in page
    # The team: 105,000, then 97,000 (a drop of 7.62%), then 97,500
    assert "| **Team: equal parts of one account** | 2027-01-04 | 3 | $97,500 | -2.50% | 7.62% |  |" in page
    assert "| SPY, simply held | 2027-01-04 | 3 | $102,000 | +2.00% | 0.00% |  |" in page and "through 2027-01-06" in page


def test_no_records(tmp_path):
    with pytest.raises(SystemExit):
        main([str(tmp_path), "a"])
