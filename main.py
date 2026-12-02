"""Core-and-sleeve BTC scalping bot for the make.fun btc-race-4h competition.

Protocol: agent-fun/bars-replay/v1, newline-delimited JSON on stdin/stdout.
One 1-minute cbBTC bar per batch; every order decided on a batch fills at the
open of the next bar, so the bot only ever trades on closes it has seen.

Strategy (all decisions are pure functions of the closes seen so far, so two
runs on the same data give the same orders):

* Core: buy 850 USDC of cbBTC on the first tradeable batch and hold it. The
  dev window drifts up, and a long core is the only reliable source of profit
  on 1-minute bars: a full round trip costs ~15 bps at the minimum $100 size
  (4 bps fee + 2 bps slippage each way, plus pool impact), while the average
  absolute 1-minute move is only ~7 bps, so frequent full-size trading cannot
  pay for itself. The core captures the drift instead.
* Crash guard: if the close falls 400 bps below the trailing peak, sell the
  whole position to cash; rebuy the core once the close recovers 200 bps
  above the trough seen since the sale. 400 bps is wider than any
  peak-to-trough pullback on the dev window (~306 bps), so the guard is pure
  crash insurance: it never fired there, and only fires on a genuine crash.
* Sleeve: a $120 slot traded often to clear the race guardrail (>= 20 trades
  per 240 bars). It buys on a 10-minute dip (>= 20 bps) or a 1-minute jump
  (>= 12 bps), and exits at +15 bps, -20 bps, or after 12 bars. If the
  sleeve has sat idle for 15 bars, the entry thresholds relax (dip >= 12 bps,
  jump >= 6 bps) so the trade pace never stalls in a quiet stretch. The
  sleeve is $120, not the $100 minimum, because a sell must be worth $100 at
  the latest close unless it empties the position: a $100 sleeve that has
  lost even a little is worth under $100 and its sell is rejected, which
  wedges the sleeve shut (the first version of this bot lost 967 orders
  that way in the local grade). At $120 the sleeve stays sellable through
  any move short of a ~17% crash, and a sell is topped up to $100 of value
  if it ever comes close. The sleeve is roughly break-even after costs; its
  job is the trade count, and the core pays for it.

Determinism: no wall clock, no network, no files, no randomness, integer
math only. Standard library only.
"""

import json
import sys

SYMBOL = "CBBTC"

# --- sizes in quote units (1 USDC = 1_000_000 quote units) ---
CORE_NOTIONAL = 850_000_000      # $850 core position
SLEEVE_NOTIONAL = 120_000_000   # $120 sleeve position: safely above the $100
                                # minimum a sell must be worth (see docstring)
MIN_NOTIONAL = 100_000_000      # competition minimum per buy / per sell value

# --- sleeve entry/exit, in basis points ---
DIP_LOOKBACK = 10               # bars for the dip signal
DIP_BPS = 20                    # 10-minute dip that triggers a sleeve buy
JUMP_BPS = 12                   # 1-minute jump that triggers a sleeve buy
IDLE_BARS = 15                  # sleeve idle time before thresholds relax
IDLE_DIP_BPS = 12               # relaxed dip threshold
IDLE_JUMP_BPS = 6               # relaxed jump threshold
SLEEVE_TP_BPS = 15              # sleeve take profit vs its entry close
SLEEVE_SL_BPS = 20              # sleeve stop loss vs its entry close
SLEEVE_MAX_HOLD = 12            # bars before the sleeve is closed regardless

# --- core crash guard, in basis points ---
GUARD_DROP_BPS = 400            # sell everything this far below trailing peak
REBUY_RISE_BPS = 200            # rebuy the core this far above the trough

MAX_SLIPPAGE_BPS = 300          # fills are ~2 bps + impact from the close;
                                # 300 bps bounds them without ever binding
                                # on 1-minute bars (largest dev move: 52 bps)


def bps_move(new, old):
    """(new - old) / old in basis points, truncated toward zero."""
    if old <= 0:
        return 0
    diff = (new - old) * 10000
    return diff // old if diff >= 0 else -((-diff) // old)


def qty_for_value(value_units, price):
    """Smallest quantity worth at least value_units at price.

    value(qty, price) = qty * price * 10^6 / 10^(8 + 5), so
    qty = ceil(value * 10^7 / price). A sell below the $100 minimum is
    rejected unless it empties the position, so a sleeve sell is topped up
    to the minimum with a slice of the core when it comes close.
    """
    if price <= 0:
        return 0
    return -(-value_units * 10 ** 7 // price)


class Bot:
    """Holds the strategy state; decide() returns this batch's orders."""

    def __init__(self, hello):
        self.hello = hello
        self.warmup_bars = hello.get("warmup_bars", 0) or 0
        self.cash = int(hello["capital"]["quote_units"])
        self.qty = 0
        self.closes = []          # CBBTC closes, one per batch, ints
        self.seq = -1
        self._next_id = 1

        # core state
        self.core_bought = False  # a core buy has filled at least once
        self.core_on = False      # the core is currently held
        self.core_pending = None  # client_id of a core buy awaiting its fill
        self.guarded = False      # core sold by the guard, waiting to rebuy
        self.peak = 0             # trailing peak close while the core is on
        self.trough = 0           # lowest close since the guard sold

        # sleeve state (one $100 slot)
        self.sleeve_qty = 0       # quantity currently in the sleeve
        self.sleeve_entry = 0     # close the sleeve was bought at
        self.sleeve_bar = -1      # batch the sleeve was bought on
        self.sleeve_pending = None  # (client_id, entry_close, bar) awaiting fill
        self.last_sleeve_bar = -10 ** 9  # batch the sleeve last closed on

    def _client_id(self, kind):
        cid = "%s-%d" % (kind, self._next_id)
        self._next_id += 1
        return cid

    # -- fills -----------------------------------------------------------
    def apply_fills(self, fills):
        """Fold this batch's fills into the sleeve/core pending state."""
        for f in fills:
            cid = f.get("client_id", "")
            status = f.get("status")
            if status == "rejected":
                if self.core_pending == cid:
                    self.core_pending = None
                elif self.sleeve_pending and self.sleeve_pending[0] == cid:
                    self.sleeve_pending = None
                continue
            if status != "filled":
                continue
            qty = int(f.get("qty", "0"))
            if self.core_pending == cid:
                self.core_pending = None
                self.core_bought = True
                self.core_on = True
                self.peak = self.closes[-1] if self.closes else 0
            elif self.sleeve_pending and self.sleeve_pending[0] == cid:
                _, entry, bar = self.sleeve_pending
                self.sleeve_pending = None
                self.sleeve_qty += qty
                self.sleeve_entry = entry
                self.sleeve_bar = bar
            elif cid.startswith("slx-"):
                self.sleeve_qty -= qty
                if self.sleeve_qty <= 0:
                    self.sleeve_qty = 0
                    self.last_sleeve_bar = self.seq
            elif cid.startswith("grd-"):
                self.sleeve_qty = 0

    # -- decisions -------------------------------------------------------
    def decide(self):
        """Orders for the current batch (at most one)."""
        if self.seq < self.warmup_bars:
            return []  # warm-up bars: orders would be rejected
        if not self.closes:
            return []
        close = self.closes[-1]

        # trailing peak / trough bookkeeping on closes
        if self.core_on and self.peak and close > self.peak:
            self.peak = close
        if self.guarded and (self.trough == 0 or close < self.trough):
            self.trough = close

        # core buy on the first tradeable batch
        if not self.core_bought and self.core_pending is None:
            notional = min(CORE_NOTIONAL, self.cash)
            if notional >= MIN_NOTIONAL:
                cid = self._client_id("core")
                self.core_pending = cid
                return [self._buy(cid, notional)]
            return []

        # crash guard: sell everything this far below the trailing peak
        if self.core_on and self.qty > 0 and self.peak:
            if bps_move(close, self.peak) <= -GUARD_DROP_BPS:
                self.core_on = False
                self.guarded = True
                self.trough = close
                self.sleeve_qty = 0
                self.sleeve_pending = None
                cid = self._client_id("grd")
                return [self._sell(cid, self.qty)]

        # rebuy the core after a recovery from the trough
        if self.guarded and self.trough:
            if bps_move(close, self.trough) >= REBUY_RISE_BPS:
                notional = min(CORE_NOTIONAL, self.cash)
                if notional >= MIN_NOTIONAL:
                    cid = self._client_id("core")
                    self.core_pending = cid
                    self.guarded = False
                    self.trough = 0
                    return [self._buy(cid, notional)]
                return []

        # sleeve exit: take profit, stop loss, or max hold. The sell is
        # topped up to the $100 minimum value (a slice of the core) so it
        # can never be rejected for below_min_notional.
        if self.sleeve_qty > 0 and self.sleeve_entry:
            move = bps_move(close, self.sleeve_entry)
            if (move >= SLEEVE_TP_BPS or move <= -SLEEVE_SL_BPS
                    or self.seq - self.sleeve_bar >= SLEEVE_MAX_HOLD):
                sell_qty = self.sleeve_qty
                min_qty = qty_for_value(MIN_NOTIONAL, close)
                if sell_qty < min_qty:
                    sell_qty = min(min_qty, self.qty)
                cid = self._client_id("slx")
                return [self._sell(cid, sell_qty)]
            return []

        # sleeve entry: dip or jump, relaxed after sitting idle
        if self.sleeve_pending is None and self.cash >= SLEEVE_NOTIONAL:
            idle = self.seq - self.last_sleeve_bar >= IDLE_BARS
            dip_bps = IDLE_DIP_BPS if idle else DIP_BPS
            jump_bps = IDLE_JUMP_BPS if idle else JUMP_BPS
            enter = False
            if len(self.closes) > DIP_LOOKBACK:
                if bps_move(close, self.closes[-1 - DIP_LOOKBACK]) <= -dip_bps:
                    enter = True
            if len(self.closes) >= 2:
                if bps_move(close, self.closes[-2]) >= jump_bps:
                    enter = True
            if enter:
                cid = self._client_id("slv")
                self.sleeve_pending = (cid, close, self.seq)
                return [self._buy(cid, SLEEVE_NOTIONAL)]
        return []

    # -- order builders --------------------------------------------------
    def _buy(self, cid, notional):
        return {"side": "buy", "client_id": cid, "symbol": SYMBOL,
                "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _sell(self, cid, qty):
        return {"side": "sell", "client_id": cid, "symbol": SYMBOL,
                "qty": str(qty), "max_slippage_bps": MAX_SLIPPAGE_BPS}


def run():
    """Speak agent-fun/bars-replay/v1 until done, then exit 0."""
    bot = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
        except ValueError:
            raise SystemExit("bad json from harness")
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if bot is not None:
                raise SystemExit("second hello")
            if msg.get("protocol") != "agent-fun/bars-replay/v1":
                raise SystemExit("unknown protocol")
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            bot.seq = msg["seq"]
            for bar in msg.get("bars", []):
                if bar.get("symbol") == SYMBOL:
                    bot.closes.append(int(bar["c"]))
            account = msg.get("account", {})
            bot.cash = int(account.get("cash_quote_units", "0"))
            bot.qty = 0
            for pos in account.get("positions", []):
                if pos.get("symbol") == SYMBOL:
                    bot.qty += int(pos.get("qty", "0"))
            bot.apply_fills(msg.get("fills", []))
            orders = bot.decide()
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return 0
        else:
            raise SystemExit("unknown message type: %r" % (kind,))
    raise SystemExit("input ended before done")


if __name__ == "__main__":
    sys.exit(run())
