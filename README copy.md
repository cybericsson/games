# Card & Arcade Hub

A local LAN multiplayer card and arcade game server with password authentication.
Players log in through `card_hub.html` to pick a table, see who is seated, and play together or solo.

## Running the Server

```bash
python3 run_fast_lan_server.py --port 8765 --host 0.0.0.0
```

- Default URL: `http://localhost:8765` (or your LAN IP on port `8765`).
- All game routes and APIs are protected by the server's password gate.

## Games in the Hub

- **Pao de Kuai** (`run_fast_card_game.html`): Multiplayer shedding card game with live seat tracking.
- **Tuo La Ji** (`tuolaji.html`): Multiplayer tractor/upgrading card game with live seat tracking.
- **Guan Dan** (`guandan.html`): 4-player partnership shedding game with live seat tracking.
- **Guan Dan — Solo** (`guandan2.html`): Offline Guan Dan against 3 AI opponents (you + one AI vs two AIs).
- **24 Points** (`twentyfour.html`): Real-time multiplayer math race with live player scratchpads.
- **Blackjack** (`blackjack.html`): Solo player vs. dealer card game.
- **Tetris** (`tetris.html`): Solo falling-block arcade game with desktop and mobile touch controls.

---

## 24 Points -- Design & Rules

### Game Rules

- **Deck & Values**: Four cards are dealt from a standard 52-card deck (`A = 1`, `2-10` face value, `J = 11`, `Q = 12`,
  `K = 13`).
- **Guaranteed Solvable Hands**: Before dealing, `solvable()` verifies with exact rational (`Fraction`) arithmetic
  that at least one valid expression using `+`, `-`, `*`, `/` equals `24`. Unsolvable hands are re-shuffled and never
  dealt.
- **Building an Expression**:
  - Each of the 4 cards can be used at most once in an expression (used cards are dimmed).
  - Combine cards with `+`, `-`, `*`, `/`, and parentheses `( )`.
  - Press `=` to evaluate. You can continue chaining operations onto a shown result or press `Undo` to step back.
- **Winning & Scoring**:
  - First player to evaluate an expression using all 4 cards that equals exactly `24` wins the round and earns `+10`
    points.
  - The winner's streak increments by 1; other players' streaks reset to 0.
- **Hint & Watcher Rule**:
  - Clicking **Hint** (after confirmation) reveals a valid solution privately to that player and benches them as a
    **watcher** for the rest of the round so they cannot submit or win that hand.
  - If all players in the room take a hint, the round ends and a new hand is dealt after 5 seconds.
- **Round Timer & Auto-Advance**:
  - Each hand has a 100-second timer (`HAND_SECONDS = 100`).
  - On a win, all players see a 5-second flashing win banner with fireworks (`WIN_DISPLAY_SECONDS = 5`), after which a
    new hand is dealt automatically.

### Architecture & Calculation Engine

- **Per-Player Scratchpads**: `TwentyFourRoom` in `run_fast_lan_server.py` stores independent `tokens`, `picked`, and
  `used` lists per player (`self.work`), broadcasting every player's live expression and card count (`x/4`) over SSE
  (`/api/twentyfour/events`).
- **Exact Rational Math**: `eval_tokens()`, `fmt()`, `solvable()`, and `find_solution()` (in both
  `run_fast_lan_server.py` and `twentyfour_server.py`) use Python `fractions.Fraction` instead of floating-point math,
  avoiding rounding bugs on hands like `8 / (3 - 8 / 3) = 24`.

---

## Tetris -- Design & Rules

### Game Rules

- **Board & Pieces**: Standard 10x20 grid with 7-bag piece randomization (`I`, `O`, `T`, `S`, `Z`, `J`, `L`), ghost
  landing preview, and next-piece display.
- **Rotation & Scoring**:
  - SRS-style wall kicks on rotation.
  - Standard line-clear scoring (`100 / 300 / 500 / 800 * level` for 1-4 lines), soft drop, hard drop (`+2` per row),
    and T-spin bonus detection (`400 / 800 / 1200 / 1600 * level`).
  - Level increases every 10 cleared lines.

### Desktop & Mobile Controls

- **Top Bar**: Includes a `<- Hub` button to return to `card_hub.html`, plus Pause (`II`) and Restart buttons.
- **Keyboard (Desktop)**: Left/Right arrows move, Up rotates, Down soft-drops, Space hard-drops, `P` pauses, `R`
  restarts.
- **Mobile / Touch**:
  - Responsive `100dvh` board sizing and compact side panel on narrow or coarse-pointer screens.
  - On-screen touch buttons (`left`, `rotate`, `down`, `hard drop`, `right`) with hold-to-repeat on directional keys.
  - Direct board gestures: tap to rotate, drag horizontally or downward per cell to move/soft-drop, and quick downward
    flick to hard-drop.
  - Auto-pauses when switching apps or browser tabs (`visibilitychange`).
