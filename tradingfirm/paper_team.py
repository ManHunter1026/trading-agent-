"""One page for all paper records: every desk, and the team with an equal part of one account for each desk.

    python3 -m tradingfirm.paper_team paper_record india_lrs closing bargains daymodel

It only reads the records and writes README.md next to them, which GitHub shows on the branch's front page.
"""
from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

START = 100_000.0


def worst_drop(values: list[float]) -> float:
    peak, worst = START, 0.0
    for v in values:
        peak = max(peak, v)
        worst = max(worst, 1 - v / peak)
    return 100 * worst


def read(folder: Path) -> tuple[str, str, dict[str, float], dict[str, float]]:
    """Name and verdict of a desk, its value and SPY's by day."""
    status = (folder / "STATUS.md").read_text()
    title, verdict = re.search(r"^# .*?: (.+)$", status, re.M), re.search(r"^\*\*Verdict: (.+?)[.:*]", status, re.M)
    with (folder / "daily.csv").open(newline="") as f:
        rows = list(csv.DictReader(f))
    return (title[1] if title else folder.name, verdict[1] if verdict else "",
            {r["date"]: float(r["bot"]) for r in rows}, {r["date"]: float(r["spy"]) for r in rows})


def page(root: Path, desks: list[str]) -> str:
    records = {d: read(root / d) for d in desks if (root / d / "daily.csv").exists()}
    if not records:
        raise SystemExit(f"no records in {root}")
    days = sorted({day for _, _, value, _ in records.values() for day in value})
    team, now = [], dict.fromkeys(records, START)                      # a desk that has not started yet holds cash
    for day in days:
        now.update({d: value[day] for d, (_, _, value, _) in records.items() if day in value})
        team.append(sum(now.values()) / len(now))
    spy = max((r[3] for r in records.values()), key=len)               # from the desk that started first

    def row(name: str, since: str, sessions: int, values: list[float], verdict: str) -> str:
        return (f"| {name} | {since} | {sessions} | ${values[-1]:,.0f} | {100 * (values[-1] / START - 1):+.2f}% | "
                f"{worst_drop(values):.2f}% | {verdict} |")
    return "\n".join([
        "# Paper trading: the whole team", "",
        f"Simulated money, after costs. Updated through {days[-1]}. Click a folder above for one desk's full report.", "",
        "| Desk | Since | Sessions | Value of $100,000 | Return | Worst drop | Verdict |", "|---|---|---|---|---|---|---|",
        *(row(f"[{name}]({d}/STATUS.md)", min(value), len(value), list(value.values()), verdict)
          for d, (name, verdict, value, _) in records.items()),
        row("**Team: equal parts of one account**", days[0], len(days), team, ""),
        row("SPY, simply held", min(spy), len(spy), list(spy.values()), ""), "",
        "Taxes and currency costs are not included. Live trading is locked.", ""])


def main(argv: list[str]) -> int:
    root = Path(argv[0])
    (root / "README.md").write_text(page(root, argv[1:]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
