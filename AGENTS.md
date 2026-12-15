# AGENTS.md

Lightweight, pure-Python quantitative backtesting and signal-generation lab for spot crypto swing trading (designed to deploy later on $0 free-tier servers with Malaysian exchange fee constraints).

## Commands
- Activate env (Windows): `.\.venv\Scripts\Activate.ps1`
- Fetch/refresh cached data: `python src/fetch_data.py`
- Run backtest: `python src/backtest.py`
- Inspect latest results: read `results/latest_summary.json` and `results/latest_trades.csv`

## Engineering Principles (High Freedom, Strict Correctness)
- **Think like a quant, not a script generator.** You have full freedom to propose new market-structure features, regime filters, exit mechanics, or architectural improvements when backed by evidence from real backtest outputs.
- **Pure Python & lightweight runtime.** Stick to the Python standard library + `requests` unless a dependency provides overwhelming value that still fits a low-RAM free-tier host.
- **No silent assumptions.** State every assumption explicitly (fill model, fee tier, stop-loss ordering inside a candle, timezone).
- **Secrets hygiene.** Never write API keys, tokens, or credentials into `AGENTS.md`, `config.json`, or committed files. Use `.env` only.

## Non-Negotiable Quant Guardrails
1. **Zero Lookahead Bias:** Indicators and trade signals may ONLY use fully closed candles. When mapping 4H context onto 15m bars, only reference 4H bars whose `close_time` is strictly before or equal to the current 15m candle's `close_time`.
2. **Conservative Intra-Candle Fill Order:** If both stop-loss and take-profit prices fall inside the same candle's `[low, high]` range, assume **stop-loss hit first** unless lower-timeframe data proves otherwise.
3. **Real Costs Always Included:** Every reported net return, win rate, and Profit Factor MUST include entry/exit exchange fees and slippage from `config.json`. Never present gross (pre-fee) returns as final performance.
4. **Anti-Overfitting Rule:** Never tune thresholds solely to maximize total return on one coin. Require consistent behavior across multiple pairs, inspect out-of-sample splits (e.g., first 60 days vs. last 30 days), and flag low trade counts (fewer than 30 total trades = statistically weak).
5. **Explainable Signals:** Every simulated or live trade MUST record the exact numerical reasoning (macro regime, swept level, wick ratio, volume multiple, POC/VAH/VAL, VWAP bands, and confluence score).

## Iterative Feedback Loop Protocol
Whenever the user provides real backtest results (`results/latest_summary.json`, `results/latest_trades.csv`, or terminal output):
1. **Audit First:** Read `notes/RESEARCH_LOG.md` and `config.json` before proposing changes. Check trade count, fee drag, win rate vs. average R, max drawdown, and per-coin breakdown.
2. **Diagnose Real Failure Modes:** Inspect the actual losing trades in `results/latest_trades.csv` to identify *why* they lost (e.g., stopped out by wick noise before bouncing, swept during macro downtrend, TP1 killed by fees, Playbook A vs. Playbook B divergence).
3. **Propose Controlled Refinements:** Suggest 1-2 targeted hypotheses with clear rationale and expected trade-offs (e.g., "widening stop buffer by 0.25x ATR may cut premature stop-outs but reduce R:R"). Ask before making sweeping multi-variable rewrites unless requested.
4. **Log Every Cycle:** After code/config updates and a new run, record the before-vs-after metrics in `notes/RESEARCH_LOG.md` so we never repeat failed ideas.

## Code Delivery Protocol
- **Small Edits (1 to ~20 lines):** State exact relative path, `Replace this exact block:` (verbatim original), and `With this block:`.
- **Large Edits (> ~20 lines):** State exact relative path, `Replace from exact start line:` and `through exact end line:`, followed by `With this block:`.
- **Nested Code Fences:** When outputting or editing Markdown files (including `AGENTS.md`) that contain triple-backtick code blocks, always wrap the outer code block in four backticks or four tildes so inner fences never close the block prematurely.
- **No Line Numbers:** Never cite line numbers in edit instructions (they drift).
- **Full Files:** Output complete files only for brand-new files or > ~60% rewrites. Never use `# ... rest of code ...` truncation comments.
- **Paced Multi-File Delivery:** Split large multi-file overhauls into clean phases so no file is truncated or rushed.
- **Terminal Commands:** Batch PowerShell-safe commands (`python`, `git`) into one copyable block. Never fabricate test results, expose secrets, or run destructive git commands without intent.