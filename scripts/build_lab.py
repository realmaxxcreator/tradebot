"""Regenerate web/lab/files.json (the source code the browser lab runs and shows) from the repo.
Run after changing any code:  python scripts/build_lab.py"""
import json
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIRST = ["README.md", "docs/ACCEPTANCE.md", "docs/RUNBOOK.md", "docs/ARCHITECTURE.md", "docs/RESEARCH.md",
         "web/runner.py", "tradebot/config.py", "tradebot/risk.py", "tradebot/strategies/__init__.py",
         "tradebot/features.py", "tradebot/regime.py", "tradebot/engine.py", "tradebot/trader.py",
         "tradebot/paper.py", "tradebot/execution/brokers.py", "tradebot/execution/orders.py",
         "tradebot/execution/signed.py", "tradebot/data/collector.py", "tradebot/backtest.py",
         "tradebot/research.py", "tradebot/ml.py", "tradebot/reports.py", "tradebot/ops.py", "tradebot/__main__.py",
         "tradebot/db.py", "tradebot/data/binance.py", "tradebot/data/downloader.py", "tradebot/data/validation.py"]


def tracked() -> list[str]:
    try:
        out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    except Exception:
        out = [str(p.relative_to(ROOT)) for p in ROOT.rglob("*") if p.is_file() and ".git/" not in str(p)]
    return [f for f in out if not f.startswith("web/lab/") and "__pycache__" not in f and not f.startswith(".git/")]


files = tracked()
order = [f for f in FIRST if f in files] + sorted(f for f in files if f not in FIRST)
data = [{"path": f, "content": (ROOT / f).read_text()} for f in order]
(ROOT / "web/lab/files.json").write_text(json.dumps(data))
print(f"web/lab/files.json: {len(data)} files")
