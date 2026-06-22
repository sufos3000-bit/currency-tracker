"""
PoE2 Currency Tracker
=====================
Tracks real-time prices from poe.ninja and charts buy/sell windows
for selected currencies vs Divine Orb.

Usage:
    python poe2_tracker.py              # Fetch latest + show charts
    python poe2_tracker.py --watch      # Poll every 10 mins continuously
    python poe2_tracker.py --chart-only # Just plot existing data (no fetch)

Requirements:
    pip install requests matplotlib schedule
"""

import sqlite3
import requests
import schedule
import time
import argparse
import sys
from datetime import datetime, timedelta
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import matplotlib.gridspec as gridspec
from matplotlib.patches import FancyBboxPatch
import matplotlib.ticker as ticker


# ── Config ────────────────────────────────────────────────────────────────────

LEAGUE = "Standard"          # Change to current league name if needed, e.g. "Settlers"
DB_FILE = "poe2_prices.db"
POLL_INTERVAL_MINUTES = 10

# Currencies to track (must match poe.ninja names exactly)
TRACKED = {
    "Divine Orb":        "divine",
    "Chaos Orb":         "chaos",
    "Orb of Annulment":  "annul",
    "Greater Chaos Orb": "greater-chaos",
    "Fracturing Orb":    "fracturing",
}

# Buy/sell signal thresholds — tweak these to your taste
# Signal fires when price is X% below/above its rolling average
BUY_THRESHOLD  = -0.05   # price is 5%+ below average → good time to buy
SELL_THRESHOLD = +0.05   # price is 5%+ above average → good time to sell
ROLLING_WINDOW_HOURS = 6  # how many hours of history to average over


# ── Colours ───────────────────────────────────────────────────────────────────

COLOURS = {
    "Divine Orb":        "#FFD700",
    "Chaos Orb":         "#FF6B35",
    "Orb of Annulment":  "#A0D9EF",
    "Greater Chaos Orb": "#C084FC",
    "Fracturing Orb":    "#4ADE80",
}

BG       = "#1a1a2e"
BG_PANEL = "#16213e"
BG_PLOT  = "#0f3460"
FG       = "#e0e0e0"
GRID     = "#2a2a4a"
BUY_CLR  = "#22c55e"
SELL_CLR = "#ef4444"


# ── Database ──────────────────────────────────────────────────────────────────

def init_db():
    con = sqlite3.connect(DB_FILE)
    con.execute("""
        CREATE TABLE IF NOT EXISTS prices (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            fetched   TEXT NOT NULL,
            currency  TEXT NOT NULL,
            chaos_val REAL NOT NULL,
            divine_val REAL
        )
    """)
    con.commit()
    return con


def save_prices(con, prices: dict, divine_chaos: float):
    ts = datetime.utcnow().isoformat()
    rows = []
    for name, chaos_val in prices.items():
        divine_val = chaos_val / divine_chaos if divine_chaos else None
        rows.append((ts, name, chaos_val, divine_val))
    con.executemany(
        "INSERT INTO prices (fetched, currency, chaos_val, divine_val) VALUES (?,?,?,?)",
        rows
    )
    con.commit()
    print(f"[{ts}] Saved {len(rows)} price records.")


def load_history(con, currency: str, hours: int = 24):
    since = (datetime.utcnow() - timedelta(hours=hours)).isoformat()
    cur = con.execute(
        "SELECT fetched, chaos_val, divine_val FROM prices "
        "WHERE currency=? AND fetched>=? ORDER BY fetched",
        (currency, since)
    )
    rows = cur.fetchall()
    times      = [datetime.fromisoformat(r[0]) for r in rows]
    chaos_vals = [r[1] for r in rows]
    div_vals   = [r[2] for r in rows]
    return times, chaos_vals, div_vals


# ── API Fetch ─────────────────────────────────────────────────────────────────

def fetch_prices() -> dict:
    """
    Fetches currency prices from poe.ninja.
    Returns dict of {currency_name: chaos_equivalent}.
    """
    url = f"https://poe.ninja/api/data/currencyoverview?league={LEAGUE}&type=Currency"
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": "poe2-tracker/1.0"})
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"[ERROR] Failed to fetch prices: {e}")
        return {}

    results = {}
    name_to_chaos = {}

    # Build a lookup from poe.ninja response
    for line in data.get("lines", []):
        name = line.get("currencyTypeName", "")
        chaos_eq = line.get("chaosEquivalent", 0)
        name_to_chaos[name] = chaos_eq

    # Always include Chaos Orb as the baseline (= 1c)
    name_to_chaos["Chaos Orb"] = 1.0

    for display_name in TRACKED:
        if display_name in name_to_chaos:
            results[display_name] = name_to_chaos[display_name]
        else:
            print(f"[WARN] '{display_name}' not found in poe.ninja response. "
                  f"Check the name matches poe.ninja exactly.")

    return results


# ── Signal Detection ──────────────────────────────────────────────────────────

def get_signal(times, values, window_hours=ROLLING_WINDOW_HOURS):
    """
    Returns (signal, pct_deviation) where signal is 'BUY', 'SELL', or None.
    Compares the most recent value against a rolling average.
    """
    if len(values) < 2:
        return None, 0.0

    cutoff = datetime.utcnow() - timedelta(hours=window_hours)
    window_vals = [v for t, v in zip(times, values) if t >= cutoff]

    if not window_vals:
        window_vals = values

    avg = sum(window_vals) / len(window_vals)
    if avg == 0:
        return None, 0.0

    current = values[-1]
    pct = (current - avg) / avg

    if pct <= BUY_THRESHOLD:
        return "BUY", pct
    elif pct >= SELL_THRESHOLD:
        return "SELL", pct
    return None, pct


# ── Plotting ──────────────────────────────────────────────────────────────────

def apply_style():
    plt.rcParams.update({
        "figure.facecolor":  BG,
        "axes.facecolor":    BG_PLOT,
        "axes.edgecolor":    GRID,
        "axes.labelcolor":   FG,
        "xtick.color":       FG,
        "ytick.color":       FG,
        "grid.color":        GRID,
        "grid.linestyle":    "--",
        "grid.alpha":        0.5,
        "text.color":        FG,
        "font.family":       "monospace",
        "lines.linewidth":   2,
    })


def plot_currency(ax, con, currency: str, show_divine=True):
    times, chaos_vals, div_vals = load_history(con, currency, hours=24)

    if not times:
        ax.text(0.5, 0.5, f"No data yet for\n{currency}",
                ha="center", va="center", transform=ax.transAxes,
                color=FG, fontsize=11)
        ax.set_title(currency, color=COLOURS.get(currency, FG), fontsize=12, pad=10)
        return

    colour = COLOURS.get(currency, FG)
    vals   = div_vals if show_divine else chaos_vals
    label  = "Divine" if show_divine else "Chaos"

    # Fill None divine vals
    vals = [v if v is not None else 0 for v in vals]

    ax.plot(times, vals, color=colour, linewidth=2, zorder=3)
    ax.fill_between(times, vals, alpha=0.15, color=colour, zorder=2)

    # Rolling average line
    if len(vals) >= 2:
        cutoff = datetime.utcnow() - timedelta(hours=ROLLING_WINDOW_HOURS)
        window = [v for t, v in zip(times, vals) if t >= cutoff]
        if window:
            avg = sum(window) / len(window)
            ax.axhline(avg, color=colour, linestyle=":", alpha=0.5,
                       linewidth=1.2, label=f"{ROLLING_WINDOW_HOURS}h avg: {avg:.2f}")

    # Signal markers
    signal, pct = get_signal(times, vals)
    if times:
        last_t, last_v = times[-1], vals[-1]
        if signal == "BUY":
            ax.annotate(f"▲ BUY ({pct*100:+.1f}%)",
                        xy=(last_t, last_v),
                        xytext=(0, 12), textcoords="offset points",
                        color=BUY_CLR, fontsize=9, fontweight="bold",
                        ha="center",
                        arrowprops=dict(arrowstyle="->", color=BUY_CLR))
        elif signal == "SELL":
            ax.annotate(f"▼ SELL ({pct*100:+.1f}%)",
                        xy=(last_t, last_v),
                        xytext=(0, -18), textcoords="offset points",
                        color=SELL_CLR, fontsize=9, fontweight="bold",
                        ha="center",
                        arrowprops=dict(arrowstyle="->", color=SELL_CLR))

    # Styling
    ax.set_title(f"{currency}  [{last_v:.3f} {label}]" if times else currency,
                 color=colour, fontsize=11, pad=8)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator())
    ax.yaxis.set_major_formatter(ticker.FormatStrFormatter("%.3f"))
    ax.tick_params(axis="x", rotation=30, labelsize=8)
    ax.tick_params(axis="y", labelsize=8)
    ax.grid(True, zorder=1)
    ax.legend(fontsize=8, loc="upper left",
              facecolor=BG_PANEL, edgecolor=GRID, labelcolor=FG)
    plt.setp(ax.spines.values(), color=GRID)


def show_charts(con):
    apply_style()

    n = len(TRACKED)
    cols = 2
    rows = (n + 1) // cols + 1   # +1 row for the summary banner

    fig = plt.figure(figsize=(14, 4 * rows), facecolor=BG)
    fig.suptitle(
        "PoE2 Currency Tracker  ·  vs Divine Orb  ·  Last 24h",
        fontsize=16, color=FG, fontweight="bold", y=0.98
    )

    # Summary bar at top
    ax_summary = fig.add_subplot(rows, 1, 1)
    ax_summary.set_facecolor(BG_PANEL)
    ax_summary.axis("off")

    summary_parts = []
    for name in TRACKED:
        times, chaos_vals, div_vals = load_history(con, name, hours=24)
        if times:
            signal, pct = get_signal(times, div_vals if name != "Chaos Orb" else chaos_vals)
            colour = BUY_CLR if signal == "BUY" else SELL_CLR if signal == "SELL" else FG
            icon   = "▲" if signal == "BUY" else "▼" if signal == "SELL" else "●"
            last   = (div_vals if name != "Chaos Orb" else chaos_vals)[-1] or 0
            summary_parts.append((icon, name, last, pct, colour))

    x_pos = 0.02
    for icon, name, last, pct, colour in summary_parts:
        short = name.replace(" Orb", "").replace("Greater ", "Gr. ")
        ax_summary.text(
            x_pos, 0.55,
            f"{icon} {short}",
            transform=ax_summary.transAxes,
            color=colour, fontsize=10, fontweight="bold", va="center"
        )
        ax_summary.text(
            x_pos, 0.15,
            f"{last:.3f} div  ({pct*100:+.1f}%)",
            transform=ax_summary.transAxes,
            color=FG, fontsize=8, va="center"
        )
        x_pos += 1 / len(summary_parts)

    ax_summary.set_title(
        f"Last updated: {datetime.utcnow().strftime('%Y-%m-%d %H:%M')} UTC  "
        f"| Buy threshold: {BUY_THRESHOLD*100:+.0f}%  "
        f"| Sell threshold: {SELL_THRESHOLD*100:+.0f}%  "
        f"| Window: {ROLLING_WINDOW_HOURS}h",
        color=FG, fontsize=8, pad=4, loc="right"
    )

    # Individual currency plots
    gs = gridspec.GridSpec(rows, cols, figure=fig,
                           top=0.90, bottom=0.05,
                           hspace=0.55, wspace=0.35)

    for i, currency in enumerate(TRACKED):
        row = 1 + i // cols
        col = i % cols
        ax = fig.add_subplot(gs[row, col])
        # Show Divine value for everything except Chaos Orb itself
        show_divine = (currency != "Chaos Orb")
        plot_currency(ax, con, currency, show_divine=show_divine)

    plt.show()


# ── Main Loop ─────────────────────────────────────────────────────────────────

def fetch_and_store(con):
    print(f"\n[{datetime.utcnow().strftime('%H:%M:%S')}] Fetching prices from poe.ninja...")
    prices = fetch_prices()
    if not prices:
        print("No prices returned. Check your league name or internet connection.")
        return

    divine_chaos = prices.get("Divine Orb", 0)
    if divine_chaos:
        print(f"  Divine Orb = {divine_chaos:.2f}c")

    for name, val in prices.items():
        if name != "Divine Orb":
            div_val = val / divine_chaos if divine_chaos else 0
            print(f"  {name:<28} {val:>8.3f}c  ({div_val:.4f} div)")

    save_prices(con, prices, divine_chaos)


def main():
    global LEAGUE
    parser = argparse.ArgumentParser(description="PoE2 Currency Tracker")
    parser.add_argument("--watch",      action="store_true",
                        help=f"Poll poe.ninja every {POLL_INTERVAL_MINUTES} minutes continuously")
    parser.add_argument("--chart-only", action="store_true",
                        help="Show charts from stored data without fetching new prices")
    parser.add_argument("--league",     default=None,
                        help=f"League name (default: {LEAGUE})")
    parser.add_argument("--hours",      type=int, default=24,
                        help="Hours of history to display (default: 24)")
    args = parser.parse_args()

    if args.league:
        LEAGUE = args.league

    con = init_db()

    if args.chart_only:
        show_charts(con)
        return

    # Always do an immediate fetch
    fetch_and_store(con)
    show_charts(con)

    if args.watch:
        print(f"\n[WATCH] Polling every {POLL_INTERVAL_MINUTES} minutes. Press Ctrl+C to stop.")
        schedule.every(POLL_INTERVAL_MINUTES).minutes.do(fetch_and_store, con)
        try:
            while True:
                schedule.run_pending()
                time.sleep(30)
        except KeyboardInterrupt:
            print("\nStopped.")
        finally:
            con.close()
    else:
        con.close()


if __name__ == "__main__":
    main()
