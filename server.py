#!/usr/bin/env python3
"""
Qwixx online server — play in the browser on any phone or computer.

Everyone just opens the website: one person taps "Create a new game" and shares the
invite link; friends open the link, type their name and join. No installs needed.

Run locally:   python server.py          (then open http://localhost:8000)
On a host:     the PORT environment variable is used if it is set (Render does this).
Only the Python standard library is used.
"""
import json
import os
import random
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


COLORS = ["red", "yellow", "green", "blue"]
ROW_VALUES = {
    "red": list(range(2, 13)),
    "yellow": list(range(2, 13)),
    "green": list(range(12, 1, -1)),
    "blue": list(range(12, 1, -1)),
}
# (dark, light, text-on-light)
PALETTE = {
    "red": ("#c62828", "#ffcdd2", "#8e0000"),
    "yellow": ("#f9a825", "#fff59d", "#7a5d00"),
    "green": ("#2e7d32", "#c8e6c9", "#1b5e20"),
    "blue": ("#1565c0", "#bbdefb", "#0d3c7a"),
}
LAST = 10  # index of the final cell in each row


RANDOM_START = "🎲 Random"


def pick_first(names, choice):
    """choice is a player's name, or None / RANDOM_START for a random starter."""
    if choice in names:
        return names.index(choice)
    return random.randrange(len(names))


def triangle(n):
    return n * (n + 1) // 2


# --------------------------------------------------------------------------- #
#  Game logic (runs on the host; clients only display it)
# --------------------------------------------------------------------------- #
class Player:
    def __init__(self, name):
        self.name = name
        self.marks = {c: [] for c in COLORS}   # crossed cell indices per row
        self.locked_rows = set()               # rows this player locked (bonus cross)
        self.penalties = 0

    def last_index(self, c):
        return max(self.marks[c]) if self.marks[c] else -1

    def can_mark(self, c, i, locked):
        if c in locked or i <= self.last_index(c):
            return False
        if i == LAST and len(self.marks[c]) < 5:
            return False
        return True

    def row_count(self, c):
        return len(self.marks[c]) + (1 if c in self.locked_rows else 0)

    def row_score(self, c):
        return triangle(self.row_count(c))

    def total(self):
        return sum(self.row_score(c) for c in COLORS) - 5 * self.penalties


class Game:
    def __init__(self, names, first=0):
        self.players = [Player(n) for n in names]
        self.active = first if 0 <= first < len(names) else 0
        self.locked = set()       # rows locked for everyone
        self.dice = {}
        self.phase = "roll"       # roll -> white -> color -> roll ...
        self.white_marks = {}     # player index -> (colour, index) crossed this roll
        self.white_done = set()   # players who pressed Done in the white phase
        self.color_mark = None
        self.away = set()         # disconnected players (network games)
        self.over = False
        self.public_penalties = True   # one screen: announce; network games: keep secret

    # serialisation (for sending over the network) ---------------------------
    def to_dict(self):
        return {
            "players": [{"name": p.name, "marks": p.marks,
                         "locked_rows": sorted(p.locked_rows),
                         "penalties": p.penalties} for p in self.players],
            "active": self.active, "locked": sorted(self.locked), "dice": self.dice,
            "phase": self.phase,
            "white_marks": {str(k): list(v) for k, v in self.white_marks.items()},
            "white_done": sorted(self.white_done),
            "color_mark": list(self.color_mark) if self.color_mark else None,
            "away": sorted(self.away), "over": self.over,
        }

    @classmethod
    def from_dict(cls, d):
        g = cls([p["name"] for p in d["players"]])
        for p, pd in zip(g.players, d["players"]):
            p.marks = {c: list(pd["marks"][c]) for c in COLORS}
            p.locked_rows = set(pd["locked_rows"])
            p.penalties = pd["penalties"]
        g.active = d["active"]
        g.locked = set(d["locked"])
        g.dice = dict(d["dice"])
        g.phase = d["phase"]
        g.white_marks = {int(k): tuple(v) for k, v in d["white_marks"].items()}
        g.white_done = set(d["white_done"])
        g.color_mark = tuple(d["color_mark"]) if d["color_mark"] else None
        g.away = set(d["away"])
        g.over = d["over"]
        return g

    # dice -------------------------------------------------------------------
    def roll(self):
        self.dice = {"w1": random.randint(1, 6), "w2": random.randint(1, 6)}
        for c in COLORS:
            if c not in self.locked:
                self.dice[c] = random.randint(1, 6)
        self.white_marks = {}
        self.white_done = set()
        self.color_mark = None
        self.phase = "white"

    def white_sum(self):
        return self.dice["w1"] + self.dice["w2"]

    def color_options(self, c):
        if c in self.locked or c not in self.dice:
            return set()
        return {self.dice["w1"] + self.dice[c], self.dice["w2"] + self.dice[c]}

    # crossing ---------------------------------------------------------------
    def legal(self, pidx, c, i):
        p = self.players[pidx]
        if not p.can_mark(c, i, self.locked):
            return False
        value = ROW_VALUES[c][i]
        if self.phase == "white":
            return (pidx not in self.white_marks and pidx not in self.white_done
                    and value == self.white_sum())
        if self.phase == "color":
            return (pidx == self.active and self.color_mark is None
                    and value in self.color_options(c))
        return False

    def is_undoable(self, pidx, c, i):
        if self.phase == "white":
            return pidx not in self.white_done and self.white_marks.get(pidx) == (c, i)
        if self.phase == "color":
            return pidx == self.active and self.color_mark == (c, i)
        return False

    def _mark(self, pidx, c, i):
        p = self.players[pidx]
        p.marks[c].append(i)
        if i == LAST:
            p.locked_rows.add(c)

    def _unmark(self, pidx, c, i):
        p = self.players[pidx]
        p.marks[c].remove(i)
        if i == LAST:
            p.locked_rows.discard(c)

    def click(self, pidx, c, i):
        if self.is_undoable(pidx, c, i):
            self._unmark(pidx, c, i)
            if self.phase == "white":
                del self.white_marks[pidx]
            else:
                self.color_mark = None
        elif self.legal(pidx, c, i):
            self._mark(pidx, c, i)
            if self.phase == "white":
                self.white_marks[pidx] = (c, i)
            else:
                self.color_mark = (c, i)

    # phases -----------------------------------------------------------------
    def _apply_locks(self):
        for p in self.players:
            self.locked |= p.locked_rows

    def _check_over(self):
        if len(self.locked) >= 2 or any(p.penalties >= 4 for p in self.players):
            self.over = True
        return self.over

    def _skip_away(self):
        if len(self.away) >= len(self.players):
            return
        while self.active in self.away:
            self.active = (self.active + 1) % len(self.players)

    def _next_turn(self):
        self._apply_locks()
        if not self._check_over():
            self.active = (self.active + 1) % len(self.players)
            self.phase = "roll"
            self.dice = {}
            self.white_marks = {}
            self.white_done = set()
            self.color_mark = None
            self._skip_away()

    def _check_white_done(self):
        if self.phase == "white" and all(k in self.white_done or k in self.away
                                         for k in range(len(self.players))):
            self._apply_locks()
            if self._check_over():
                return
            if self.active in self.away:
                self._next_turn()
            else:
                self.phase = "color"

    def set_away(self, k):
        self.away.add(k)
        if self.over:
            return
        if self.phase == "white":
            self._check_white_done()
        elif self.phase == "color" and k == self.active:
            self._next_turn()
        elif self.phase == "roll":
            self._skip_away()

    def apply(self, pidx, act):
        """Apply an action from player pidx. Returns a list of messages to show."""
        notes = []
        if self.over or not (0 <= pidx < len(self.players)):
            return notes
        a = act.get("a")
        if a == "click":
            c, i = act.get("c"), act.get("i")
            if c in COLORS and isinstance(i, int) and 0 <= i <= LAST:
                self.click(pidx, c, i)
        elif a == "roll":
            if self.phase == "roll" and pidx == self.active:
                self.roll()
        elif a == "done":
            if self.phase == "white":
                self.white_done.add(pidx)
                self._check_white_done()
            elif self.phase == "color" and pidx == self.active:
                p = self.players[pidx]
                if pidx not in self.white_marks and self.color_mark is None:
                    p.penalties += 1
                    if self.public_penalties:
                        notes.append(f"{p.name} crossed nothing this turn and takes a penalty (−5).")
                self._next_turn()
        if self.over:
            notes.append("Game over!")
        return notes


def clean_name(name):
    name = "".join(ch for ch in str(name or "") if ch not in "<>&\"'").strip()[:20]
    return name or "Player"


def status_for(g, me, can_restart):
    """me = player index, or None for one-screen play.
    Returns dict(status=html, label=button text, enabled=bool, kind=roll/done/again/None)."""
    active_name = g.players[g.active].name
    local = me is None
    my_turn = local or me == g.active
    if g.over:
        ranking = sorted(g.players, key=lambda p: p.total(), reverse=True)
        why = "two rows are locked" if len(g.locked) >= 2 else "a player has 4 penalties"
        lines = "<br>".join(f"{k}. {p.name}: <b>{p.total()}</b>"
                            for k, p in enumerate(ranking, 1))
        return dict(status=f"🎉 <b>Game over</b> ({why}). <b>{ranking[0].name} wins!</b> 🏆<br>{lines}",
                    label="Play again" if can_restart else "Game over",
                    enabled=can_restart, kind="again" if can_restart else None)
    if g.phase == "roll":
        if my_turn and not local:
            text = "<b>Your</b> turn — press <b>Roll dice</b>."
        elif local:
            text = f"<b>{active_name}</b>'s turn — press <b>Roll dice</b>."
        else:
            text = f"<b>{active_name}</b>'s turn — waiting for the roll."
        return dict(status=text, label="🎲  Roll dice" if my_turn else f"{active_name} rolls…",
                    enabled=my_turn, kind="roll" if my_turn else None)
    if g.phase == "white":
        s = g.white_sum()
        waiting = [p.name for k, p in enumerate(g.players)
                   if k not in g.white_done and k not in g.away]
        if local:
            done = ", ".join(g.players[k].name for k in sorted(g.white_marks)) or "nobody yet"
            return dict(status=(f"White dice sum = <b>{s}</b>. <b>Every player</b> may cross off "
                                f"<b>{s}</b> in one row (outlined cells). Click a cross again to "
                                f"undo it. Press <b>Next</b> when everyone is done.<br>"
                                f"Crossed so far: {done}"),
                        label="Next  ➜", enabled=True, kind="done")
        if me not in g.white_done:
            return dict(status=(f"White dice sum = <b>{s}</b>. You may cross off <b>{s}</b> in "
                                f"one row (outlined), or skip. Tap a cross again to undo it. "
                                f"Then press <b>Done</b>."),
                        label="Done  ✔", enabled=True, kind="done")
        return dict(status=f"White dice sum = <b>{s}</b>. Waiting for: <b>{', '.join(waiting)}</b>",
                    label="Waiting…", enabled=False, kind=None)
    # colour phase
    opts = []
    for c in COLORS:
        o = sorted(g.color_options(c))
        if o:
            opts.append(f"<span style='color:{PALETTE[c][0]}'><b>{c}</b> "
                        f"{' or '.join(map(str, o))}</span>")
    if my_turn:
        crossed_any = g.active in g.white_marks or g.color_mark is not None
        warn = "" if crossed_any else (" <span style='color:#c62828'>If you cross nothing, "
                                       "you take a penalty.</span>")
        who = f"<b>{active_name}</b> only" if local else "<b>You</b>"
        return dict(status=(f"{who}: you may cross off one white + coloured combination: "
                            f"{', '.join(opts) or 'none'}. Then press <b>End turn</b>.{warn}"),
                    label="End turn  ✔", enabled=True, kind="done")
    return dict(status=(f"<b>{active_name}</b> may now use a white + coloured die: "
                        f"{', '.join(opts) or 'none'}."),
                label=f"{active_name} chooses…", enabled=False, kind=None)


def clean_chat(text):
    return " ".join(str(text or "").split())[:200]


def other_players(g, me):
    out = []
    for k, p in enumerate(g.players):
        if k == me:
            continue
        bits = []
        if k == g.active and not g.over:
            bits.append("▶ their turn")
        if k in g.away:
            bits.append("away (turns skipped)")
        elif g.phase == "white" and not g.over:
            bits.append("done ✔" if k in g.white_done else "choosing…")
        if p.locked_rows:
            bits.append("locked " + ", ".join(sorted(p.locked_rows)))
        if g.over:
            bits.append(f"<b>{p.total()} points</b>")
        out.append(f"<b>{p.name}</b>" + (" — " + " · ".join(bits) if bits else ""))
    return out


# The page every player sees (phone or computer).
WEB_PAGE = r'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="theme-color" content="#6a1b9a">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Qwixx">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<link rel="manifest" href="/manifest.json">
<title>Qwixx</title>
<style>
:root { color-scheme: light; --s: 1; }
* { box-sizing: border-box; }
html { font-size: calc(18px * var(--s)); -webkit-text-size-adjust: 100%; background: #c2e9fb; }
html, body { margin: 0; min-height: 100%; }
body { color: #1a1a2e; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: linear-gradient(160deg, #ffecd2 0%, #fcb69f 28%, #a1c4fd 68%, #c2e9fb 100%);
  background-attachment: fixed; min-height: 100vh;
  padding: env(safe-area-inset-top) env(safe-area-inset-right) 0 env(safe-area-inset-left); }
.wrap { max-width: 900px; margin: 0 auto; padding: 8px 8px 60px; }
.top { display: flex; align-items: center; justify-content: space-between; margin: 2px 0 6px; }
.logo { font-size: 1.7rem; font-weight: 900; letter-spacing: 4px; text-shadow: 0 2px 0 rgba(255,255,255,.8); }
.logo span:nth-child(1) { color: #e53935; } .logo span:nth-child(2) { color: #f9a825; }
.logo span:nth-child(3) { color: #43a047; } .logo span:nth-child(4) { color: #1e88e5; }
.logo span:nth-child(5) { color: #8e24aa; }
.iconbtn { border: 0; background: rgba(255,255,255,.85); color: #333; border-radius: 12px;
  padding: 7px 10px; font-size: .85rem; font-weight: 800; box-shadow: 0 2px 8px rgba(0,0,0,.15); }
.tools { display: flex; gap: 6px; }
.card { background: rgba(255,255,255,.92); border-radius: 16px; padding: 12px; font-size: 1rem; line-height: 1.4;
  margin-top: 10px; box-shadow: 0 4px 16px rgba(60,20,90,.15); }
.tip { font-size: .9rem; background: #fff8e1; border-left: 5px solid #ff9800; }
label { font-size: 1rem; color: #444; }
input { font-size: 1.1rem; padding: 12px; border: 2px solid #d1c4e9; border-radius: 12px;
  width: 100%; margin-top: 6px; background: #fff; color: #111; outline: none; }
input:focus { border-color: #8e24aa; }
button.big { font-size: 1.3rem; font-weight: 800; padding: .7em; border: 0; border-radius: 14px; color: #fff;
  width: 100%; margin-top: 10px; background: linear-gradient(135deg, #555, #333);
  box-shadow: 0 4px 0 rgba(0,0,0,.2); transition: transform .08s; }
button.big:active { transform: translateY(2px); box-shadow: 0 2px 0 rgba(0,0,0,.2); }
button.big.roll { background: linear-gradient(135deg, #ff9800, #e53935); }
button.big.done { background: linear-gradient(135deg, #66bb6a, #2e7d32); }
button.big.endturn { background: linear-gradient(135deg, #42a5f5, #3949ab); }
button.big.join { background: linear-gradient(135deg, #ab47bc, #6a1b9a); }
button.big.leave { background: linear-gradient(135deg, #90a4ae, #546e7a); font-size: 1rem; padding: .6em; margin-top: 16px; }
button.big:disabled { background: #cfd8dc; color: #607d8b; box-shadow: none; }
button.big.pulse:not(:disabled) { animation: pulse 1.4s infinite; }
@keyframes pulse { 0%,100% { box-shadow: 0 4px 0 rgba(0,0,0,.2), 0 0 0 0 rgba(255,152,0,.35); }
  50% { box-shadow: 0 4px 0 rgba(0,0,0,.2), 0 0 0 5px rgba(255,152,0,0); } }
.err { color: #c62828; margin-top: 10px; font-size: 1rem; font-weight: 600; }
.yourturn.other { background: rgba(255,255,255,.88); color: #333; border-color: #999; }
.order { display: flex; flex-wrap: wrap; gap: 5px; justify-content: center; margin-top: 6px; }
.chipname { border-radius: 20px; padding: 3px 10px; font-size: .85rem; font-weight: 700;
  background: rgba(255,255,255,.85); border: 2px solid transparent; }
.chipname.now { color: #fff !important; }
.yourturn { margin-top: 6px; text-align: center; font-weight: 800; font-size: 1.05rem; padding: 5px;
  border-radius: 12px; background: #fff3e0; color: #e65100; border: 2px solid #ffb74d; }
.dice { display: flex; gap: 7px; justify-content: center; margin: 4px 0 2px; }
.die { width: min(14.5vw, calc(72px * var(--s))); aspect-ratio: 1; border-radius: 12px; display: flex;
  align-items: center; justify-content: center; font-size: min(8vw, calc(40px * var(--s))); font-weight: 900;
  box-shadow: 0 4px 0 rgba(0,0,0,.25), 0 6px 12px rgba(0,0,0,.15); }
.die.rolling { animation: roll .6s ease-out; }
@keyframes roll { 0% { transform: rotate(0) scale(.6); } 40% { transform: rotate(200deg) scale(1.15); }
  70% { transform: rotate(330deg) scale(.95); } 100% { transform: rotate(360deg) scale(1); } }
.notes { color: #b71c1c; font-size: .9rem; margin-top: 8px; font-weight: 600; }
.over { background: linear-gradient(135deg, #fff59d, #ffcc80) !important; font-size: 1.05rem; }
#status { font-size: 1.05rem; }
.me { font-weight: 800; font-size: 1.1rem; display: flex; justify-content: space-between; align-items: center; }
.pts { background: linear-gradient(135deg, #ab47bc, #6a1b9a); color: #fff; border-radius: 20px;
  padding: 3px 12px; font-size: 1rem; white-space: nowrap; }
.sheet { display: grid; grid-template-columns: repeat(12, 1fr); gap: 2px; margin-top: 8px;
  max-width: calc(820px * var(--s)); margin-left: auto; margin-right: auto; }
.sheet.mini { max-width: calc(620px * var(--s)); }
.cell { aspect-ratio: 1 / 1.15; border-radius: 6px; display: flex; align-items: center;
  justify-content: center; font-size: min(calc(4.6vw * var(--s)), 1.55rem); font-weight: 800;
  letter-spacing: -0.5px; border: 1px solid; overflow: hidden;
  user-select: none; -webkit-user-select: none; -webkit-tap-highlight-color: transparent; }
.cell.legal { background: #fff !important; border: 3px solid #111 !important; font-weight: 900; cursor: pointer;
  animation: glow 1.2s ease-in-out infinite; }
@keyframes glow { 50% { transform: scale(1.08); box-shadow: 0 0 10px rgba(255,193,7,.9); } }
.cell.skip { opacity: .3; }
.cell.lockedrow { background: #e0e0e0 !important; color: #9e9e9e !important; border-color: #ccc !important; }
.cell.x { color: #fff !important; font-weight: 900; font-size: min(calc(5.4vw * var(--s)), 1.8rem); }
.cell.xu { box-shadow: inset 0 0 0 3px #111; cursor: pointer; }
.cell.pop { animation: pop .4s ease-out; }
@keyframes pop { 0% { transform: scale(.4); } 60% { transform: scale(1.3); } 100% { transform: scale(1); } }
.pen { display: flex; gap: 6px; align-items: center; margin-top: 10px; font-size: 1rem; flex-wrap: wrap; }
.pb { width: 1.7rem; height: 1.7rem; border: 2px solid #b0bec5; border-radius: 7px; display: flex;
  align-items: center; justify-content: center; background: #fff; font-weight: 900; }
.pb.on { background: #37474f; border-color: #37474f; color: #fff; }
.scores { font-size: .95rem; color: #333; margin-top: 8px; }
.chip { display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 6px; }
.chatpeek { margin-top: 8px; font-size: .95rem; background: #e3f2fd; border-radius: 10px; padding: 7px 10px; cursor: pointer; }
.chathead { font-weight: 800; font-size: 1.1rem; color: #6a1b9a; }
.chatlog { background: #f6f2fb; border-radius: 12px; padding: 8px 10px; margin-top: 6px;
  height: 11rem; overflow-y: auto; font-size: 1rem; line-height: 1.45; }
.chatrow { display: flex; gap: 6px; margin-top: 6px; }
.chatrow input { margin-top: 0; font-size: 1rem; padding: 10px; }
.chatrow button { font-size: 1rem; font-weight: 800; padding: 0 16px; border: 0; border-radius: 12px;
  color: #fff; background: linear-gradient(135deg, #42a5f5, #3949ab); }
.conn { position: fixed; left: 0; right: 0; bottom: 0; background: #c62828; color: #fff;
  text-align: center; padding: 10px; font-size: .9rem; padding-bottom: calc(10px + env(safe-area-inset-bottom)); }
.confetti { position: fixed; top: -14px; width: 10px; height: 14px; z-index: 99; border-radius: 2px;
  pointer-events: none; animation: fall linear forwards; }
@keyframes fall { to { transform: translateY(110vh) rotate(900deg); } }
.finalhead { font-size: 1.2rem; font-weight: 900; color: #6a1b9a; margin-top: 16px; }
.sheet.mini { gap: 2px; margin-top: 6px; }
.sheet.mini .cell { font-size: min(calc(3.8vw * var(--s)), 1.2rem); border-radius: 5px; }
.sheet.mini .cell.x { font-size: min(calc(4.4vw * var(--s)), 1.4rem); }
.rank { font-size: 1.25rem; margin-right: 4px; }
select { font-size: 1.1rem; padding: 10px; border: 2px solid #d1c4e9; border-radius: 12px;
  width: 100%; margin-top: 6px; background: #fff; color: #111; }
.codebox { margin-top: 14px; font-size: 1rem; }
.codebox summary { color: #6a1b9a; font-weight: 700; cursor: pointer; }
.codebox input { text-transform: uppercase; letter-spacing: 4px; font-weight: 800; }
.sharecard { text-align: center; }
.code { font-size: 2.4rem; font-weight: 900; letter-spacing: 8px; color: #6a1b9a; margin: 2px 0 2px; }
.small { font-size: .9rem; color: #555; margin-top: 6px; word-break: break-all; }
.hostbadge { background: #ede7f6; color: #6a1b9a; border-radius: 10px; padding: 1px 7px; font-size: .8rem; margin-left: 6px; }
@media (min-width: 900px) {
  .wrap { max-width: 1280px; display: grid; grid-template-columns: minmax(0, 1fr) 340px;
    column-gap: 16px; align-items: start; }
  .wrap > * { grid-column: 1; }
  .wrap > .top { grid-column: 1 / -1; }
  #chat { grid-column: 2; grid-row: 2 / span 30; position: sticky; top: 10px; align-self: start;
    display: flex; flex-direction: column; height: calc(100vh - 80px); min-height: 320px; }
  #chat .chatlog { flex: 1 1 auto; height: auto; min-height: 8rem; }
  .chatpeek { display: none !important; }
}
.hidden { display: none !important; }
</style></head>
<body><div class="wrap">

<div class="top">
  <div class="logo"><span>Q</span><span>W</span><span>I</span><span>X</span><span>X</span></div>
  <div class="tools">
    <button class="iconbtn" id="smaller" aria-label="Smaller text">A−</button>
    <button class="iconbtn" id="bigger" aria-label="Bigger text">A+</button>
    <button class="iconbtn" id="musicbtn" aria-label="Music">🔊</button>
    <button class="iconbtn" id="fsbtn">⛶</button>
  </div>
</div>
<div class="card tip hidden" id="fstip">
  <b>Full screen on iPhone:</b> tap the <b>Share</b> button (square with arrow) →
  <b>Add to Home Screen</b>, then open <b>Qwixx</b> from your home screen and join with the same name.
</div>

<div id="join">
  <div class="card">
    <div class="dice">
      <div class="die" style="background:#fff;border:2px solid #333">5</div>
      <div class="die" style="background:#e53935;color:#fff">3</div>
      <div class="die" style="background:#f9a825;color:#fff">6</div>
      <div class="die" style="background:#43a047;color:#fff">2</div>
      <div class="die" style="background:#1e88e5;color:#fff">4</div>
    </div>
    <label>Your name</label>
    <input id="name" maxlength="20" autocomplete="nickname" placeholder="Your name">
    <button class="big join hidden" id="joinbtn">Join game</button>
    <button class="big roll" id="createbtn">✨ Create a new game</button>
    <details class="codebox" id="codebox">
      <summary>Have a game code from a friend?</summary>
      <input id="codein" maxlength="6" placeholder="e.g. KQWX" autocapitalize="characters" autocomplete="off">
      <button class="big join" id="codejoin">Join with code</button>
    </details>
    <div class="err" id="joinerr"></div>
  </div>
</div>

<div id="lobby" class="hidden">
  <div class="card" id="lobbyinfo"></div>
  <div class="card sharecard">
    <div class="small">Game code</div>
    <div class="code" id="roomcode"></div>
    <button class="big join" id="sharebtn">📤 Invite friends</button>
    <div class="small" id="sharemsg"></div>
  </div>
  <div class="card" id="lobbylist"></div>
  <div class="card hidden" id="hostbox">
    <label>Who starts?</label>
    <select id="firstsel"></select>
    <button class="big done" id="startbtn">▶ Start game</button>
  </div>
  <button class="big leave" id="leavelobby">🚪 Leave lobby</button>
</div>

<div id="game" class="hidden">
  <div class="yourturn hidden" id="yourturn"></div>
  <div class="order" id="order"></div>
  <div class="dice" id="dice" style="margin-top:8px"></div>
  <button class="big" id="act"></button>
  <div class="card" id="status"></div>
  <div class="card hidden" id="againbox">
    <label>Who starts the next game?</label>
    <select id="againsel"></select>
    <button class="big join" id="againbtn">🔁 Play again</button>
  </div>
  <div class="small hidden" id="againwait">Waiting for <b id="hostname"></b> to start a new game…</div>
  <div class="notes" id="notes"></div>
  <div class="chatpeek hidden" id="chatpeek"></div>
  <div class="card" id="mycard">
    <div class="me"><span id="mename"></span><span class="pts" id="metotal"></span></div>
    <div class="sheet" id="sheet"></div>
    <div class="pen" id="pen"></div>
    <div class="scores" id="scores"></div>
  </div>
  <div class="card" id="others"></div>
  <div id="final" class="hidden"></div>
</div>

<div id="chat" class="card hidden">
  <div class="chathead">💬 Chat</div>
  <div class="chatlog" id="chatlog"></div>
  <div class="chatrow"><input id="chatin" maxlength="200" placeholder="Type a message…" enterkeyhint="send">
  <button id="chatsend">Send</button></div>
</div>

<button class="big leave hidden" id="leavegame">🚪 Leave game</button>

<div class="conn hidden" id="conn">Connection problem — retrying…</div>
</div>
<script>
const COLORS = ["red", "yellow", "green", "blue"];
const VALUES = { red: [2,3,4,5,6,7,8,9,10,11,12], yellow: [2,3,4,5,6,7,8,9,10,11,12],
                 green: [12,11,10,9,8,7,6,5,4,3,2], blue: [12,11,10,9,8,7,6,5,4,3,2] };
const PAL = { red: ["#c62828", "#ffcdd2", "#8e0000"], yellow: ["#f9a825", "#fff59d", "#7a5d00"],
              green: ["#2e7d32", "#c8e6c9", "#1b5e20"], blue: ["#1565c0", "#bbdefb", "#0d3c7a"] };
const NAME_COLOURS = ["#e53935", "#fb8c00", "#43a047", "#1e88e5", "#8e24aa", "#00897b", "#d81b60"];
const $ = (id) => document.getElementById(id);
function store(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
function load(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
function esc(t) { return String(t).replace(/[&<>"']/g, (c) => "&#" + c.charCodeAt(0) + ";"); }
function nameColour(n) { let h = 0; for (const ch of String(n)) h = (h * 31 + ch.codePointAt(0)) >>> 0;
  return NAME_COLOURS[h % NAME_COLOURS.length]; }

const params = new URLSearchParams(location.search);
let room = (params.get("room") || "").toUpperCase().replace(/[^A-Z]/g, "").slice(0, 6);
let token = room ? load("qwixx_token_" + room) : null;
let myName = load("qwixx_name") || "";
function saveToken() { if (room) store("qwixx_token_" + room, token || ""); }
function setRoom(code) {
  room = code || "";
  try { history.replaceState(null, "", room ? "/?room=" + room : "/"); } catch (e) {}
}
function shareLink() { return location.origin + "/?room=" + room; }
function refreshHome() {
  $("joinbtn").classList.toggle("hidden", !room);
  $("joinbtn").textContent = "Join game " + room + " 🎲";
  $("codebox").classList.toggle("hidden", !!room);
  $("createbtn").textContent = room ? "✨ Or create a new game" : "✨ Create a new game";
}
let version = -1, busy = false, failures = 0, lastChat = 0;
let lastDice = "", lastRows = null, wasOver = false;

function show(id) {
  for (const s of ["join", "lobby", "game"]) $(s).classList.toggle("hidden", s !== id);
  $("leavegame").classList.toggle("hidden", id !== "game");
}

// ---- full screen ----
const docEl = document.documentElement;
const fsRequest = docEl.requestFullscreen || docEl.webkitRequestFullscreen;
const fsElement = () => document.fullscreenElement || document.webkitFullscreenElement;
const standalone = window.navigator.standalone || window.matchMedia("(display-mode: standalone)").matches
                   || window.matchMedia("(display-mode: fullscreen)").matches;
if (standalone) $("fsbtn").classList.add("hidden");
$("fsbtn").addEventListener("click", () => {
  if (fsElement()) { (document.exitFullscreen || document.webkitExitFullscreen).call(document); return; }
  if (fsRequest) {
    try { const r = fsRequest.call(docEl); if (r && r.catch) r.catch(() => $("fstip").classList.toggle("hidden")); }
    catch (e) { $("fstip").classList.toggle("hidden"); }
  } else { $("fstip").classList.toggle("hidden"); }
});
function fsLabel() { $("fsbtn").textContent = fsElement() ? "✕" : "⛶"; }
document.addEventListener("fullscreenchange", fsLabel);
document.addEventListener("webkitfullscreenchange", fsLabel);

// ---- lobby music (generated in the browser) ----
const MELODY = [72, 76, 79, 76, 72, 76, 79, 84, 81, 79, 76, 72, 69, 72, 76, 72, 77, 81, 84, 81, 77, 72, 77, 81, 79, 83, 86, 83, 79, 74, 71, 74];
const BASS = [48, 55, 48, 55, 45, 52, 45, 52, 41, 48, 41, 48, 43, 50, 43, 50];
const STEP = 0.25;
let audioCtx = null, musicOn = load("qwixx_music") !== "off", musicTimer = null, nextTime = 0, step = 0, inLobby = false;
function unlockAudio() {
  try {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === "suspended") audioCtx.resume();
  } catch (e) {}
}
function hz(m) { return 440 * Math.pow(2, (m - 69) / 12); }
function tone(m, t, dur, type, vol) {
  const o = audioCtx.createOscillator(), g = audioCtx.createGain();
  o.type = type; o.frequency.value = hz(m);
  g.gain.setValueAtTime(0.0001, t);
  g.gain.linearRampToValueAtTime(vol, t + 0.01);
  g.gain.exponentialRampToValueAtTime(0.0001, t + dur);
  o.connect(g); g.connect(audioCtx.destination);
  o.start(t); o.stop(t + dur + 0.05);
}
function schedule() {
  if (!audioCtx || audioCtx.state !== "running") return;
  if (nextTime < audioCtx.currentTime) nextTime = audioCtx.currentTime + 0.05;
  while (nextTime < audioCtx.currentTime + 0.3) {
    const i = step % MELODY.length;
    tone(MELODY[i], nextTime, STEP * 0.9, "square", 0.04);
    if (i % 2 === 0) tone(BASS[i / 2], nextTime, STEP * 1.8, "triangle", 0.12);
    nextTime += STEP; step++;
  }
}
function updateMusic() {
  const want = musicOn && inLobby;
  if (want && !musicTimer) { unlockAudio(); step = 0; nextTime = 0; musicTimer = setInterval(schedule, 60); }
  if (!want && musicTimer) { clearInterval(musicTimer); musicTimer = null; }
  $("musicbtn").textContent = musicOn ? "🔊" : "🔇";
}
$("musicbtn").addEventListener("click", () => {
  musicOn = !musicOn; store("qwixx_music", musicOn ? "on" : "off"); unlockAudio(); updateMusic();
});
document.addEventListener("pointerdown", unlockAudio, { once: true });
updateMusic();

// ---- text size ----
let scale = parseFloat(load("qwixx_scale")) || 1;
function applyScale() { docEl.style.setProperty("--s", scale.toFixed(2)); store("qwixx_scale", String(scale)); }
$("bigger").addEventListener("click", () => { scale = Math.min(1.6, scale + 0.1); applyScale(); });
$("smaller").addEventListener("click", () => { scale = Math.max(0.55, scale - 0.1); applyScale(); });
applyScale();

// ---- leaving ----
async function leave() {
  const inGame = !$("game").classList.contains("hidden") && !wasOver;
  if (inGame && !confirm("Leave this game? Your turns will be skipped.")) return;
  try { await api("/api/leave", { room, token }); } catch (e) {}
  token = null; saveToken(); setRoom(""); refreshHome();
  version = -1; lastChat = 0; lastRows = null; wasOver = false; lastDice = "";
  $("chat").classList.add("hidden"); $("leavegame").classList.add("hidden");
  $("chatlog").innerHTML = ""; $("chatpeek").classList.add("hidden");
  $("name").value = myName; $("joinerr").textContent = "You left the game.";
  show("join");
  inLobby = false; updateMusic();
}

// ---- confetti ----
function confetti() {
  const cols = ["#e53935", "#f9a825", "#43a047", "#1e88e5", "#8e24aa", "#ff9800", "#ec407a"];
  for (let k = 0; k < 140; k++) {
    const c = document.createElement("div"); c.className = "confetti";
    c.style.left = Math.random() * 100 + "vw";
    c.style.background = cols[k % cols.length];
    c.style.animationDuration = (2.2 + Math.random() * 2.5) + "s";
    c.style.animationDelay = (Math.random() * 0.8) + "s";
    c.style.transform = "rotate(" + Math.random() * 360 + "deg)";
    document.body.appendChild(c);
    setTimeout(() => c.remove(), 6000);
  }
}

// ---- network ----
async function api(path, body) {
  const opt = body ? { method: "POST", headers: { "Content-Type": "application/json" },
                       body: JSON.stringify(body) } : { cache: "no-store" };
  const r = await fetch(path, opt);
  return r.json();
}

function askName() {
  const name = $("name").value.trim() || myName;
  if (!name) { $("joinerr").textContent = "Please type your name first."; $("name").focus(); }
  return name;
}

function entered(r) {
  token = r.token; myName = r.name; setRoom(r.room);
  saveToken(); store("qwixx_name", myName);
  version = -1; lastChat = 0; lastRows = null; wasOver = false; lastDice = "";
  render(r.view);
}

async function join() {
  unlockAudio();
  const name = askName(); if (!name || !room) return;
  $("joinerr").textContent = "";
  try {
    const r = await api("/api/join", { room, name, token });
    if (r.error) {
      $("joinerr").textContent = r.error; show("join");
      if (r.gone) { setRoom(""); refreshHome(); }
      return;
    }
    entered(r);
  } catch (e) { $("joinerr").textContent = "Could not reach the server. Try again in a moment."; }
}

async function create() {
  unlockAudio();
  const name = askName(); if (!name) return;
  $("joinerr").textContent = "Creating a game…";
  try {
    const r = await api("/api/create", { name });
    if (r.error) { $("joinerr").textContent = r.error; return; }
    $("joinerr").textContent = "";
    entered(r);
  } catch (e) { $("joinerr").textContent = "Could not reach the server. Try again in a moment."; }
}

async function startGame(first) {
  if (busy) return;
  busy = true;
  try {
    const r = await api("/api/start", { room, token, first });
    if (!r.error) render(r);
  } catch (e) {} finally { busy = false; }
}

async function invite() {
  const link = shareLink();
  $("sharemsg").textContent = link;
  try {
    if (navigator.share) { await navigator.share({ title: "Qwixx", text: "Join my Qwixx game! 🎲", url: link }); return; }
  } catch (e) { if (e && e.name === "AbortError") return; }
  try { await navigator.clipboard.writeText(link); $("sharemsg").textContent = "Link copied! Paste it to your friends: " + link; }
  catch (e) { $("sharemsg").textContent = "Send your friends this link: " + link; }
}

function fillSelect(sel, names) {
  const keep = sel.value;
  const opts = names.concat(["🎲 Random"]);
  if (sel.dataset.opts === JSON.stringify(opts)) return;
  sel.dataset.opts = JSON.stringify(opts);
  sel.innerHTML = opts.map((n) => `<option>${esc(n)}</option>`).join("");
  if (opts.includes(keep)) sel.value = keep;
}

async function poll() {
  if (!token || busy) return;
  try {
    const r = await api("/api/state?room=" + encodeURIComponent(room) + "&token=" + encodeURIComponent(token));
    failures = 0; $("conn").classList.add("hidden");
    if (r.error) {
      token = null; saveToken();
      if (r.gone) {
        setRoom(""); refreshHome(); show("join"); inLobby = false; updateMusic();
        $("chat").classList.add("hidden");
        $("joinerr").textContent = "That game has ended or expired. Create a new one!";
      } else if (myName) { $("name").value = myName; join(); } else show("join");
      return;
    }
    render(r);
  } catch (e) {
    failures++;
    if (failures >= 2) $("conn").classList.remove("hidden");
  }
}

async function act(a, extra) {
  if (busy) return;
  busy = true;
  try {
    const r = await api("/api/act", Object.assign({ room, token, a }, extra || {}));
    if (!r.error) render(r);
  } catch (e) {} finally { busy = false; }
}

// ---- chat ----
function renderChat(msgs) {
  $("chat").classList.remove("hidden");
  if (!msgs || !msgs.length) return;
  const newest = msgs[msgs.length - 1].id;
  if (newest === lastChat) return;
  const log = $("chatlog");
  const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  log.innerHTML = msgs.map((m) => `<b style="color:${nameColour(m.name)}">${esc(m.name)}:</b> ${esc(m.text)}`).join("<br>");
  if (atBottom || lastChat === 0) log.scrollTop = log.scrollHeight;
  const last = msgs[msgs.length - 1];
  if (lastChat !== 0 && last.name !== myName) {
    $("chatpeek").innerHTML = `💬 <b style="color:${nameColour(last.name)}">${esc(last.name)}:</b> ${esc(last.text)} <i>(tap to reply)</i>`;
    $("chatpeek").classList.remove("hidden");
  }
  lastChat = newest;
}

async function sendChat() {
  const text = $("chatin").value.trim();
  if (!text || !token) return;
  $("chatin").value = "";
  try { const r = await api("/api/chat", { room, token, text }); if (!r.error) render(r); } catch (e) {}
}

// ---- end of game: everyone's sheets ----
function renderFinal(v) {
  const box = $("final");
  if (!v.final) { box.classList.add("hidden"); box.innerHTML = ""; return; }
  const medals = ["🥇", "🥈", "🥉"];
  let html = `<div class="finalhead">🏁 Everyone's sheets</div>`;
  v.final.forEach((p, k) => {
    html += `<div class="card"><div class="me"><span><span class="rank">${medals[k] || (k + 1) + "."}</span>`
          + `<span style="color:${nameColour(p.name)}">${esc(p.name)}</span>${p.name === v.me ? " (you)" : ""}</span>`
          + `<span class="pts">${p.total} pts</span></div><div class="sheet mini">`;
    for (const c of COLORS) {
      const [dark, light, txt] = PAL[c];
      p.rows[c].forEach((st, i) => {
        if (st === "x") html += `<div class="cell x" style="background:${dark};border-color:${dark}">✕</div>`;
        else if (v.locked.includes(c)) html += `<div class="cell lockedrow">${VALUES[c][i]}</div>`;
        else html += `<div class="cell" style="background:${light};color:${txt};border-color:${dark}">${VALUES[c][i]}</div>`;
      });
      html += p.locks.includes(c)
        ? `<div class="cell" style="background:${dark};border-color:#111">🔒</div>`
        : `<div class="cell" style="background:${light};border:1px dashed ${dark}">🔒</div>`;
    }
    html += `</div><div class="scores">` + COLORS.map((c) => `<span style="color:${PAL[c][0]}"><b>${c[0].toUpperCase()}</b></span> ${p.scores[c]}`).join(" &nbsp; ")
          + ` &nbsp; Penalties −${5 * p.penalties} &nbsp; = <b>${p.total}</b></div></div>`;
  });
  box.innerHTML = html;
  box.classList.remove("hidden");
}

// ---- drawing ----
function render(v) {
  if (!v) return;
  renderChat(v.chat);
  inLobby = v.stage === "lobby"; updateMusic();
  if (v.stage === "lobby") {
    show("lobby");
    $("roomcode").textContent = v.room;
    if (!$("sharemsg").textContent) $("sharemsg").textContent = shareLink();
    $("lobbyinfo").innerHTML = `👋 You joined as <b style="color:${nameColour(v.me)}">${esc(v.me)}</b>.<br>`
      + (v.is_host ? "Invite your friends, then press <b>Start game</b> when everyone is here."
                   : `Waiting for <b>${esc(v.host_name)}</b> to start the game…`);
    $("lobbylist").innerHTML = `<b>Players (${v.names.length}/5)</b><br>` + v.names.map((n, k) =>
      `<span class="chip" style="background:${nameColour(n)}"></span>${k + 1}. ${esc(n)}`
      + (n === v.host_name ? `<span class="hostbadge">host</span>` : "")).join("<br>");
    $("hostbox").classList.toggle("hidden", !v.is_host);
    if (v.is_host) fillSelect($("firstsel"), v.names);
    return;
  }
  show("game");
  if (v.version === version) return;
  version = v.version;

  // dice (spin when a new roll arrives)
  const diceKey = JSON.stringify(v.dice);
  const rolled = diceKey !== lastDice && Object.keys(v.dice).length > 0;
  lastDice = diceKey;
  const dice = $("dice"); dice.innerHTML = "";
  for (const d of ["w1", "w2"].concat(COLORS)) {
    const el = document.createElement("div"); el.className = "die" + (rolled ? " rolling" : "");
    if (COLORS.includes(d) && v.locked.includes(d)) {
      el.textContent = "🔒"; el.style.cssText = "background:rgba(255,255,255,.5);border:2px dashed #aaa;font-size:20px;box-shadow:none";
    } else {
      el.textContent = d in v.dice ? v.dice[d] : "";
      el.style.cssText = d.startsWith("w") ? "background:#fff;color:#111;border:2px solid #333"
                                           : `background:${PAL[d][0]};color:#fff`;
    }
    dice.appendChild(el);
  }

  const yt = $("yourturn");
  if (v.over) { yt.classList.add("hidden"); }
  else {
    yt.classList.remove("hidden");
    if (v.active) { yt.className = "yourturn"; yt.style.color = ""; yt.style.borderColor = "";
                    yt.textContent = "🎲 Your turn"; }
    else { yt.className = "yourturn other"; yt.style.color = nameColour(v.active_name);
           yt.style.borderColor = nameColour(v.active_name); yt.textContent = v.active_name + "'s turn"; }
  }
  $("order").innerHTML = v.over ? "" : v.order.map((n) => n === v.active_name
      ? `<span class="chipname now" style="background:${nameColour(n)}">▶ ${esc(n)}${n === v.me ? " (you)" : ""}</span>`
      : `<span class="chipname" style="color:${nameColour(n)}">${esc(n)}${n === v.me ? " (you)" : ""}</span>`).join("");
  const b = $("act");
  let kind = v.action.kind || "";
  const style = kind === "done" && v.phase === "color" ? "endturn" : kind;
  b.className = "big " + style + (v.action.enabled ? " pulse" : "");
  b.textContent = v.action.label; b.disabled = !v.action.enabled; b.dataset.kind = kind;
  $("status").innerHTML = v.status;
  $("status").classList.toggle("over", !!v.over);
  $("notes").innerHTML = (v.notes || []).map(esc).join("<br>");
  $("mename").innerHTML = (v.active ? "▶ " : "") + `<span style="color:${nameColour(v.me)}">${esc(v.me)}</span> (you)`;
  $("metotal").textContent = v.total + (Math.abs(v.total) === 1 ? " point" : " points");

  // sheet
  const sheet = $("sheet"); sheet.innerHTML = "";
  for (const c of COLORS) {
    const [dark, light, txt] = PAL[c];
    v.rows[c].forEach((st, i) => {
      const el = document.createElement("div"); el.className = "cell";
      el.style.background = light; el.style.color = txt; el.style.borderColor = dark;
      if (st === "x" || st === "xu") {
        el.textContent = "✕"; el.classList.add("x"); el.style.background = dark;
        if (st === "xu") el.classList.add("xu");
        const before = lastRows && lastRows[c][i];
        if (lastRows && before !== "x" && before !== "xu") el.classList.add("pop");
      } else {
        el.textContent = VALUES[c][i];
        if (st === "locked") el.classList.add("lockedrow");
        if (st === "skip") el.classList.add("skip");
        if (st === "legal") el.classList.add("legal");
      }
      if (st === "legal" || st === "xu") el.addEventListener("click", () => act("click", { c, i }));
      sheet.appendChild(el);
    });
    const lk = document.createElement("div"); lk.className = "cell"; lk.textContent = "🔒";
    if (v.my_locks.includes(c)) lk.style.cssText = `background:${dark};border-color:#111`;
    else if (v.locked.includes(c)) lk.style.cssText = "background:#9e9e9e;border-color:#777";
    else lk.style.cssText = `background:${light};border:1px dashed ${dark}`;
    sheet.appendChild(lk);
  }
  lastRows = v.rows;

  let pen = "Penalties:";
  for (let k = 0; k < 4; k++) pen += `<div class="pb ${k < v.penalties ? "on" : ""}">${k < v.penalties ? "✕" : ""}</div>`;
  $("pen").innerHTML = pen;
  $("scores").innerHTML = COLORS.map((c) => `<span style="color:${PAL[c][0]}"><b>${c[0].toUpperCase()}</b></span> ${v.scores[c]}`).join(" &nbsp; ")
    + ` &nbsp; Penalties −${5 * v.penalties} &nbsp; = <b>${v.total}</b>`;
  $("others").innerHTML = "<b>Other players</b> (their sheets are hidden)<br>" + v.others.join("<br>");
  $("others").classList.toggle("hidden", !v.others.length || !!v.over);

  renderFinal(v);
  $("mycard").classList.toggle("hidden", !!v.final);   // at the end your sheet is in the comparison
  $("againbox").classList.toggle("hidden", !(v.over && v.is_host));
  $("againwait").classList.toggle("hidden", !(v.over && !v.is_host));
  $("hostname").textContent = v.host_name || "";
  if (v.over && v.is_host) fillSelect($("againsel"), v.order.filter((n) => v.present.includes(n)));
  if (v.over && !wasOver) confetti();
  wasOver = !!v.over;
}

$("act").addEventListener("click", () => { const k = $("act").dataset.kind; if (k) act(k); });
$("leavelobby").addEventListener("click", leave);
$("leavegame").addEventListener("click", leave);
$("joinbtn").addEventListener("click", join);
$("createbtn").addEventListener("click", create);
$("codejoin").addEventListener("click", () => {
  setRoom($("codein").value.toUpperCase().replace(/[^A-Z]/g, "").slice(0, 6));
  token = load("qwixx_token_" + room); join();
});
$("codein").addEventListener("keydown", (e) => { if (e.key === "Enter") $("codejoin").click(); });
$("name").addEventListener("keydown", (e) => { if (e.key === "Enter") (room ? join : create)(); });
$("sharebtn").addEventListener("click", invite);
$("startbtn").addEventListener("click", () => startGame($("firstsel").value));
$("againbtn").addEventListener("click", () => startGame($("againsel").value));
$("chatsend").addEventListener("click", sendChat);
$("chatin").addEventListener("keydown", (e) => { if (e.key === "Enter") sendChat(); });
$("chatpeek").addEventListener("click", () => { $("chatpeek").classList.add("hidden");
  $("chat").scrollIntoView({ behavior: "smooth" }); $("chatin").focus(); });
$("name").value = myName;
refreshHome();
if (room && token) poll(); else show("join");
setInterval(poll, 1000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
</script>
</body></html>
'''

# --------------------------------------------------------------------------- #
#  Rooms: each game has its own code (e.g. KQWX) and invite link /?room=KQWX
# --------------------------------------------------------------------------- #
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ"   # no I / O, to avoid confusion
MAX_PLAYERS = 5
PHONE_TIMEOUT = 25        # s without a poll during a game -> turns skipped
LOBBY_TIMEOUT = 120       # s without a poll in the lobby -> removed from the list
ROOM_TTL = 4 * 3600       # s without any activity -> room deleted
MAX_ROOMS = 500

LOCK = threading.Lock()
ROOMS = {}


class Room:
    def __init__(self, code):
        self.code = code
        self.members = []      # {"name", "token", "pidx", "seen", "left"}
        self.host = None       # the member who can start / restart the game
        self.game = None
        self.version = 0
        self.recent = []
        self.chat = []
        self.chat_id = 0
        self.touched = time.time()

    # helpers ------------------------------------------------------------------
    def present(self):
        return [m for m in self.members if not m.get("left")]

    def lobby_names(self):
        return [m["name"] for m in self.present()]

    def unique_name(self, name):
        existing, base, k = self.lobby_names(), name, 2
        while name in existing:
            name, k = f"{base} {k}", k + 1
        return name

    def bump(self, notes=()):
        self.version += 1
        notes = list(notes)
        if any(n.startswith("Game started") for n in notes):
            self.recent = []
        self.recent = (self.recent + notes)[-3:]

    def pick_host(self):
        if self.host in self.present():
            return
        now = time.time()
        alive = [m for m in self.present() if now - m["seen"] < PHONE_TIMEOUT] or self.present()
        self.host = alive[0] if alive else None
        if self.host is not None:
            self.bump([f"{self.host['name']} is now the host."])

    def by_token(self, token):
        if not token:
            return None
        for m in self.members:
            if m.get("token") == token and not m.get("left"):
                return m
        return None

    def touch(self, m):
        now = time.time()
        m["seen"] = now
        self.touched = now
        g = self.game
        if g is not None and m["pidx"] is not None and m["pidx"] in g.away and not g.over:
            g.away.discard(m["pidx"])
            self.bump([f"{m['name']} is back."])

    def housekeeping(self):
        now = time.time()
        if self.game is None:
            for m in list(self.members):
                if now - m["seen"] > LOBBY_TIMEOUT or m.get("left"):
                    self.members.remove(m)
                    self.bump()
        else:
            g = self.game
            for m in self.present():
                if (m["pidx"] is not None and m["pidx"] not in g.away and not g.over
                        and now - m["seen"] > PHONE_TIMEOUT):
                    g.set_away(m["pidx"])
                    self.bump([f"{m['name']} lost connection. Their turns are skipped "
                               "until they come back."])
        self.pick_host()

    # chat ---------------------------------------------------------------------
    def add_chat(self, name, text):
        text = clean_chat(text)
        if not text:
            return
        self.chat_id += 1
        self.chat = (self.chat + [{"id": self.chat_id, "name": name, "text": text}])[-100:]
        self.version += 1

    # players ------------------------------------------------------------------
    def add_member(self, name):
        m = {"name": self.unique_name(name), "token": secrets.token_hex(12), "pidx": None,
             "seen": time.time(), "left": False}
        self.members.append(m)
        if self.host is None:
            self.host = m
        self.bump()
        return m

    def join(self, name, token):
        m = self.by_token(token)
        if m is not None:
            return m, None
        name = clean_name(name)
        if self.game is None:
            if len(self.present()) >= MAX_PLAYERS:
                return None, "This game is full (5 players)."
            return self.add_member(name), None
        # game running: take back your seat by using the same name
        for m in self.members:
            if m["name"] == name and m["pidx"] is not None:
                m.update(token=secrets.token_hex(12), left=False, seen=time.time())
                self.game.away.discard(m["pidx"])
                self.bump([f"{name} joined again."])
                return m, None
        return None, ("This game has already started. To get your seat back, use exactly "
                      "the same name as before — or ask the host to play again after this game.")

    def leave(self, m):
        m["left"], m["token"] = True, None
        if self.game is None:
            self.members.remove(m)
            self.bump()
        else:
            if m["pidx"] is not None and m["pidx"] not in self.game.away:
                self.game.set_away(m["pidx"])
            self.bump([f"{m['name']} left the game. Their turns are skipped."])
        self.pick_host()

    def start(self, first):
        now = time.time()
        self.members = [m for m in self.present()
                        if m is self.host or now - m["seen"] < PHONE_TIMEOUT]
        names = [m["name"] for m in self.members]
        if first not in names:
            first = None
        self.game = Game(names, pick_first(names, first))
        self.game.public_penalties = False
        for k, m in enumerate(self.members):
            m["pidx"] = k
        self.bump([f"Game started — good luck! {names[self.game.active]} starts."])

    # what one player is allowed to see -----------------------------------------
    def view(self, m):
        base = {"room": self.code, "me": m["name"], "version": self.version,
                "is_host": m is self.host, "host_name": self.host["name"] if self.host else "",
                "chat": self.chat[-50:]}
        if self.game is None or m["pidx"] is None:
            base.update(stage="lobby", names=self.lobby_names())
            return base
        g, k = self.game, m["pidx"]
        p = g.players[k]
        rows = {}
        for c in COLORS:
            row = []
            for i in range(LAST + 1):
                if i in p.marks[c]:
                    row.append("xu" if g.is_undoable(k, c, i) else "x")
                elif c in g.locked:
                    row.append("locked")
                elif i < p.last_index(c):
                    row.append("skip")
                elif g.legal(k, c, i):
                    row.append("legal")
                else:
                    row.append("")
            rows[c] = row
        st = status_for(g, k, False)
        base.update({
            "stage": "game", "dice": g.dice, "locked": sorted(g.locked), "rows": rows,
            "my_locks": sorted(p.locked_rows), "penalties": p.penalties,
            "scores": {c: p.row_score(c) for c in COLORS}, "total": p.total(),
            "active": k == g.active and not g.over,
            "status": st["status"], "phase": g.phase,
            "order": [q.name for q in g.players], "active_name": g.players[g.active].name,
            "present": self.lobby_names(),
            "action": {"label": st["label"], "enabled": st["enabled"], "kind": st["kind"]},
            "others": other_players(g, k), "notes": self.recent, "over": g.over,
            "final": self.final_sheets() if g.over else None,
        })
        return base

    def final_sheets(self):
        out = []
        for p in sorted(self.game.players, key=lambda p: p.total(), reverse=True):
            out.append({"name": p.name, "total": p.total(), "penalties": p.penalties,
                        "locks": sorted(p.locked_rows),
                        "scores": {c: p.row_score(c) for c in COLORS},
                        "rows": {c: ["x" if i in p.marks[c] else "" for i in range(LAST + 1)]
                                 for c in COLORS}})
        return out


def new_code():
    for length in (4, 4, 4, 5, 5, 6):
        code = "".join(random.choice(CODE_CHARS) for _ in range(length))
        if code not in ROOMS:
            return code
    return None


def cleanup_rooms():
    now = time.time()
    for code in [c for c, r in ROOMS.items() if now - r.touched > ROOM_TTL]:
        del ROOMS[code]


GONE = {"error": "No game found with that code. Check the code, or create a new game. "
                 "(Games disappear after a few quiet hours.)", "gone": True}


def handle_api(path, query, data):
    """Runs inside LOCK. Returns a JSON-able dict."""
    cleanup_rooms()
    if path == "/api/create":
        if len(ROOMS) >= MAX_ROOMS:
            return {"error": "The server is busy, please try again later."}
        code = new_code()
        if code is None:
            return {"error": "Please try again."}
        room = ROOMS[code] = Room(code)
        m = room.add_member(clean_name(data.get("name")))
        return {"room": code, "token": m["token"], "name": m["name"], "view": room.view(m)}

    code = str(data.get("room") or (query.get("room") or [""])[0]).upper()
    room = ROOMS.get(code)
    if room is None:
        return GONE
    token = data.get("token") or (query.get("token") or [""])[0]

    if path == "/api/join":
        m, err = room.join(data.get("name"), token)
        if err:
            return {"error": err}
        room.touch(m)
        room.housekeeping()
        return {"room": code, "token": m["token"], "name": m["name"], "view": room.view(m)}

    m = room.by_token(token)
    if m is None:
        return {"error": "unknown"}
    room.touch(m)
    room.housekeeping()

    if path == "/api/state":
        pass
    elif path == "/api/act" and room.game is not None and m["pidx"] is not None:
        act = {"a": data.get("a"), "c": data.get("c"), "i": data.get("i")}
        if act["a"] in ("click", "roll", "done"):
            notes = room.game.apply(m["pidx"], act)
            room.bump(notes)
    elif path == "/api/start":
        if m is room.host and (room.game is None or room.game.over):
            first = data.get("first")
            room.start(first if isinstance(first, str) else None)
    elif path == "/api/chat":
        room.add_chat(m["name"], data.get("text"))
    elif path == "/api/leave":
        room.leave(m)
        return {"ok": True}
    return room.view(m)


MANIFEST = json.dumps({"name": "Qwixx", "short_name": "Qwixx", "start_url": "/",
                       "display": "fullscreen", "background_color": "#ffecd2",
                       "theme_color": "#6a1b9a"}).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "Qwixx"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):      # keep the server log quiet (phones poll every second)
        pass

    def send(self, status, body, ctype):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def route(self, data):
        url = urllib.parse.urlsplit(self.path)
        if url.path in ("/", "/index.html"):
            return self.send(200, PAGE_BYTES, "text/html; charset=utf-8")
        if url.path == "/manifest.json":
            return self.send(200, MANIFEST, "application/manifest+json")
        if url.path == "/healthz":
            return self.send(200, b"ok", "text/plain")
        if url.path.startswith("/api/"):
            with LOCK:
                try:
                    result = handle_api(url.path, urllib.parse.parse_qs(url.query), data)
                except Exception as exc:     # never take the whole server down
                    print("error:", repr(exc), flush=True)
                    result = {"error": "Something went wrong, please try again."}
            return self.send(200, json.dumps(result).encode("utf-8"), "application/json")
        return self.send(404, b"Not found", "text/plain")

    def do_GET(self):
        self.route({})

    def do_HEAD(self):
        self.route({})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 65536:
            return self.send(413, b"Too large", "text/plain")
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(data, dict):
                data = {}
        except ValueError:
            data = {}
        self.route(data)


PAGE_BYTES = WEB_PAGE.encode("utf-8")


def main():
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    print(f"Qwixx server running on port {port}  —  open http://localhost:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
