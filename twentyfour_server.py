#!/usr/bin/env python3
"""
Multiplayer server for the 24 (算24点) game.

Zero external dependencies (Python 3 standard library only).

Usage:
    python3 twentyfour_server.py --port 8770

Serves twentyfour.html at / and exposes a JSON API under /api:
    POST /api/join   {"name": "..."}            -> {"pid": ...}
    GET  /api/state                              -> full room state
    POST /api/action  {"pid":..., "action":...} -> {"ok": true}

Actions: pick, op, lp, rp, eq, undo, hint, newhand.
When one player solves the hand (all 4 cards, result 24), every player gets
the same new hand and the solver is awarded the points.
"""

import argparse
from fractions import Fraction
import json
import os
import random
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
HAND_SECONDS = 100

SUITS = ['♠', '♥', '♦', '♣']


def mk_deck():
    return [{'s': s, 'r': r} for s in SUITS for r in range(1, 14)]


def solvable(rs):
    return find_solution(rs) is not None


def find_solution(rs):
    """Exact (Fraction) search, so float rounding can never fake a 24."""
    def go(items):
        if len(items) == 1:
            return items[0][1] if items[0][0] == 24 else None
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                av, at = items[i]
                bv, bt = items[j]
                rest = [items[k] for k in range(len(items)) if k != i and k != j]
                combos = [(av + bv, f'({at}+{bt})'),
                          (av - bv, f'({at}-{bt})'),
                          (bv - av, f'({bt}-{at})'),
                          (av * bv, f'({at}*{bt})')]
                if bv != 0:
                    combos.append((av / bv, f'({at}/{bt})'))
                if av != 0:
                    combos.append((bv / av, f'({bt}/{at})'))
                for v, tok in combos:
                    r = go(rest + [(v, tok)])
                    if r:
                        return r
        return None
    return go([(Fraction(r), str(r)) for r in rs])


def eval_tokens(tk):
    prec = {'+': 1, '-': 1, '*': 2, '/': 2, '−': 1}
    out, ops = [], []
    for t in tk:
        if t == '(':
            ops.append('(')
        elif t == ')':
            while ops and ops[-1] != '(':
                out.append(ops.pop())
            if ops:
                ops.pop()
        elif t in prec:
            while ops and ops[-1] in prec and prec[ops[-1]] >= prec[t]:
                out.append(ops.pop())
            ops.append(t)
        else:
            out.append(float(t))
    while ops:
        out.append(ops.pop())
    st = []
    for t in out:
        if isinstance(t, float):
            st.append(t)
        else:
            b = st.pop()
            a = st.pop()
            st.append(a + b if t == '+' else a - b if t in ('−', '-') else a * b if t == '*' else a / b)
    return st[0] if len(st) == 1 else float('nan')


def fmt(n):
    return str(int(n)) if float(n).is_integer() else f'{n:.4f}'.rstrip('0').rstrip('.')


class Room:
    def __init__(self):
        self.lock = threading.Lock()
        self.players = {}          # pid -> {"name", "score", "streak"}
        self.deck = []
        self.tokens = []
        self.picked = []
        self.cards_used = 0
        self.hints_used = 0
        self.deadline = time.time() + HAND_SECONDS
        self.msg = ''
        self.over = False
        self.next_hand_at = None
        self.deal()

    def deal(self):
        deck = mk_deck()
        while True:
            random.shuffle(deck)
            cards = deck[:4]
            if solvable([c['r'] for c in cards]):
                break
        self.deck = cards
        self.tokens = []
        self.picked = []
        self.cards_used = 0
        self.hints_used = 0
        self.deadline = time.time() + HAND_SECONDS
        self.msg = ''
        self.over = False
        self.next_hand_at = None

    def time_left(self):
        return max(0, int(self.deadline - time.time()))

    def state(self):
        return {
            'players': [{'name': p['name'], 'score': p['score'], 'streak': p['streak']}
                        for p in self.players.values()],
            'cards': self.deck,
            'tokens': self.tokens,
            'picked': self.picked,
            'time': self.time_left(),
            'msg': self.msg,
            'over': self.over,
        }

    def action(self, pid, act):
        with self.lock:
            if self.next_hand_at and time.time() >= self.next_hand_at:
                self.deal()
            p = self.players.get(pid)
            if not p or self.over:
                return {'ok': False}
            kind = act.get('action')
            if kind == 'pick':
                i = act.get('i')
                if i in range(4):
                    if i in self.picked:
                        self.picked.remove(i)
                    else:
                        self.picked = [i]
            elif kind == 'op':
                op = act.get('op')
                last = self.tokens[-1] if self.tokens else None
                last_is_num = last is not None and last.replace('.', '', 1).isdigit()
                if len(self.picked) == 1:
                    self.tokens += [str(self.deck[self.picked[0]]['r']), op]
                    self.picked = []
                    self.cards_used += 1
                elif len(self.tokens) >= 2 and self.tokens[-2] == '=':
                    res = fmt(eval_tokens(self.tokens[:-2]))
                    self.tokens = [res, op]
                elif last_is_num:
                    self.tokens.append(op)
            elif kind == 'lp':
                self.tokens.append('(')
            elif kind == 'rp':
                self.tokens.append(')')
            elif kind == 'eq':
                if self.tokens:
                    v = eval_tokens(self.tokens)
                    self.tokens += ['=', fmt(v)]
                    if abs(v - 24) < 1e-9 and self.cards_used == 4:
                        pts = 5 if self.hints_used else 10
                        p['score'] += pts
                        p['streak'] += 1
                        for q in self.players.values():
                            if q is not p:
                                q['streak'] = 0
                        self.msg = f'🎉 {p["name"]} wins! 24! +{pts}'
                        self.over = True
                        self.next_hand_at = time.time() + 1.5
            elif kind == 'undo':
                if self.picked:
                    self.picked = []
                elif self.tokens:
                    self.tokens.pop()
            elif kind == 'hint':
                sol = find_solution([c['r'] for c in self.deck])
                if sol:
                    self.hints_used += 1
                    self.msg = f'💡 Hint: {sol} = 24 (worth 5 pts)'
            elif kind == 'newhand':
                self.deal()
            return {'ok': True}

    def tick(self):
        with self.lock:
            if self.next_hand_at and time.time() >= self.next_hand_at:
                self.deal()
            elif not self.over and self.time_left() == 0:
                self.over = True
                self.msg = '⏰ Time! New hand.'
                self.next_hand_at = time.time() + 1.5


ROOM = Room()


def tick_loop():
    while True:
        ROOM.tick()
        time.sleep(0.25)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype='application/json'):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == '/' or self.path.startswith('/index'):
            with open(os.path.join(ROOT_DIR, 'twentyfour.html'), 'rb') as f:
                self._send(200, f.read(), 'text/html; charset=utf-8')
        elif self.path == '/api/state':
            self._send(200, ROOM.state())
        else:
            self._send(404, {'error': 'not found'})

    def do_POST(self):
        length = int(self.headers.get('Content-Length', 0))
        try:
            body = json.loads(self.rfile.read(length) or b'{}')
        except json.JSONDecodeError:
            body = {}
        if self.path == '/api/join':
            name = str(body.get('name', ''))[:20] or f'Player{len(ROOM.players) + 1}'
            pid = f'{random.getrandbits(32):08x}'
            with ROOM.lock:
                ROOM.players[pid] = {'name': name, 'score': 0, 'streak': 0}
            self._send(200, {'pid': pid, 'name': name})
        elif self.path == '/api/action':
            res = ROOM.action(body.get('pid'), body)
            self._send(200, res)
        else:
            self._send(404, {'error': 'not found'})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=8770)
    args = ap.parse_args()
    threading.Thread(target=tick_loop, daemon=True).start()
    srv = ThreadingHTTPServer(('0.0.0.0', args.port), Handler)
    print(f'24 server on port {args.port} — open http://localhost:{args.port}')
    srv.serve_forever()


if __name__ == '__main__':
    main()