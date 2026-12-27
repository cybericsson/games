#!/usr/bin/env python3
"""
Multiplayer Server for Pao De Kuai (跑得快 — Run Fast Card Game) — Home LAN & Password-Protected Public Web.

Zero external dependencies (uses only Python 3 standard library).
Usage:
    # Auto-generates a strong access password printed in the terminal:
    python3 run_fast_lan_server.py --port 8765

    # Or specify your own strong password via environment variable (recommended):
    PDK_PASSWORD="your-strong-passphrase" python3 run_fast_lan_server.py --port 8765

    # Or disable password gate for trusted local-only Home LAN play:
    python3 run_fast_lan_server.py --port 8765 --no-auth
"""

import argparse
from fractions import Fraction
from datetime import datetime
import getpass
import hashlib
import hmac
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import queue
import random
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, quote, urlparse

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))

# Upstream LLM status endpoint proxied by GET /status (see status.html).
STATUS_UPSTREAM = os.environ.get('STATUS_UPSTREAM', 'http://127.0.0.1:8000/status')

SUITS = ['♦', '♣', '♥', '♠']
RANKS = [
    ('3', 3), ('4', 4), ('5', 5), ('6', 6), ('7', 7), ('8', 8), ('9', 9),
    ('10', 10), ('J', 11), ('Q', 12), ('K', 13), ('A', 14), ('2', 15),
]
VAL_TO_LABEL = {
    3: '3', 4: '4', 5: '5', 6: '6', 7: '7', 8: '8', 9: '9', 10: '10',
    11: 'J', 12: 'Q', 13: 'K', 14: 'A', 15: '2', 16: 'SJ', 17: 'BJ',
}
AI_DEFAULTS = [
    ('AI Nan', '🦊'),
    ('AI Zhang', '🐯'),
    ('AI Li', '🦊'),
    ('AI Wu', '🐼'),
]
SEAT_DIRS = ['South', 'East', 'North', 'West']


def detect_lan_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.connect(('10.255.255.255', 1))
        primary = s.getsockname()[0]
        s.close()
        if primary and not primary.startswith('127.'):
            ips.append(primary)
    except Exception:
        pass

    try:
        host_ips = socket.gethostbyname_ex(socket.gethostname())[2]
        for ip in host_ips:
            if ip and not ip.startswith('127.') and ip not in ips:
                ips.append(ip)
    except Exception:
        pass

    return ips or ['127.0.0.1']


# ---- Card & Combination Engine (2 Decks = 108 Cards) ----

def build_double_deck():
    deck = []
    cid = 0
    for _ in range(2):
        for label, val in RANKS:
            for s_idx, suit in enumerate(SUITS):
                deck.append({
                    'id': cid,
                    'label': label,
                    'val': val,
                    'suit': suit,
                    'suitOrder': s_idx,
                    'isRed': suit in ('♥', '♦'),
                    'isJoker': False,
                })
                cid += 1
        deck.append({
            'id': cid,
            'label': 'JOKER',
            'shortLabel': 'SJ',
            'val': 16,
            'suit': '☆',
            'suitOrder': 4,
            'isRed': False,
            'isJoker': True,
        })
        cid += 1
        deck.append({
            'id': cid,
            'label': 'JOKER',
            'shortLabel': 'BJ',
            'val': 17,
            'suit': '★',
            'suitOrder': 5,
            'isRed': True,
            'isJoker': True,
        })
        cid += 1
    random.shuffle(deck)
    return deck


def sort_hand(hand):
    hand.sort(key=lambda c: (-c['val'], -c['suitOrder'], c['id']))
    return hand


def classify_combo(cards):
    n = len(cards)
    if n == 0:
        return None

    sorted_cards = sorted(cards, key=lambda c: (c['val'], c['suitOrder']))
    count_map = {}
    for c in sorted_cards:
        count_map[c['val']] = count_map.get(c['val'], 0) + 1
    unique_vals = sorted(count_map.keys())
    u_len = len(unique_vals)

    if n == 1:
        v = sorted_cards[0]['val']
        return {
            'type': 'single', 'rank': v, 'count': 1, 'bombPower': 0,
            'isBomb': False, 'isStraightFlush': False,
            'label': f"Single {VAL_TO_LABEL[v]}",
        }

    if n == 2:
        if u_len == 1:
            v = unique_vals[0]
            return {
                'type': 'pair', 'rank': v, 'count': 2, 'bombPower': 0,
                'isBomb': False, 'isStraightFlush': False,
                'label': f"Pair of {VAL_TO_LABEL[v]}s",
            }
        return None

    if n == 3:
        if u_len == 1:
            v = unique_vals[0]
            return {
                'type': 'triple', 'rank': v, 'count': 3, 'bombPower': 0,
                'isBomb': False, 'isStraightFlush': False,
                'label': f"Triple {VAL_TO_LABEL[v]}s",
            }
        return None

    # Four-Joker Bomb
    if n == 4 and count_map.get(16) == 2 and count_map.get(17) == 2:
        return {
            'type': 'joker_bomb', 'rank': 17, 'count': 4, 'bombPower': 1000,
            'isBomb': True, 'isStraightFlush': False,
            'label': 'Four-Joker Bomb!',
        }

    # N-of-a-Kind Bomb (4..8)
    if n >= 4 and u_len == 1:
        v = unique_vals[0]
        base_tier = 400 if n == 4 else 500 if n == 5 else 600 if n == 6 else 700 if n == 7 else 950
        return {
            'type': 'bomb', 'rank': v, 'count': n, 'bombPower': base_tier + v,
            'isBomb': True, 'isStraightFlush': False,
            'label': f"{n}-Bomb ({VAL_TO_LABEL[v]}s)!",
        }

    # Triple + Single (4 cards)
    if n == 4 and u_len == 2:
        for val, cnt in count_map.items():
            if cnt == 3:
                return {
                    'type': 'triple_single', 'rank': val, 'count': 4, 'bombPower': 0,
                    'isBomb': False, 'isStraightFlush': False,
                    'label': f"Triple {VAL_TO_LABEL[val]} + Single",
                }

    all_seq_eligible = unique_vals[-1] <= 14

    # Straight & Straight Flush (5..12 cards, 3..A)
    if n >= 5 and u_len == n and all_seq_eligible and (unique_vals[-1] - unique_vals[0] == n - 1):
        first_suit = sorted_cards[0]['suit']
        same_suit = (not sorted_cards[0]['isJoker']) and all(c['suit'] == first_suit for c in sorted_cards)
        high = unique_vals[-1]
        span = f"{VAL_TO_LABEL[unique_vals[0]]}–{VAL_TO_LABEL[high]}"
        if same_suit:
            sf_base = 550 if n == 5 else 650 if n == 6 else 750 + (n - 7) * 80
            return {
                'type': 'straight_flush', 'rank': high, 'count': n, 'bombPower': sf_base + high,
                'isBomb': True, 'isStraightFlush': True,
                'label': f"Straight Flush ({span}{first_suit})!",
            }
        return {
            'type': 'straight', 'rank': high, 'count': n, 'bombPower': 0,
            'isBomb': False, 'isStraightFlush': False,
            'label': f"Straight ({span})",
        }

    # Triple + Pair (Full House)
    if n == 5 and u_len == 2:
        triple_val = None
        has_pair = False
        for val, cnt in count_map.items():
            if cnt == 3:
                triple_val = val
            elif cnt == 2:
                has_pair = True
        if triple_val is not None and has_pair:
            return {
                'type': 'triple_pair', 'rank': triple_val, 'count': 5, 'bombPower': 0,
                'isBomb': False, 'isStraightFlush': False,
                'label': f"Full House ({VAL_TO_LABEL[triple_val]}s full)",
            }

    # Consecutive Pairs (2+ pairs, 3..A)
    if n >= 4 and n % 2 == 0 and u_len == n // 2 and all_seq_eligible:
        if all(count_map[v] == 2 for v in unique_vals) and (unique_vals[-1] - unique_vals[0] == u_len - 1):
            high = unique_vals[-1]
            return {
                'type': 'seq_pairs', 'rank': high, 'count': n, 'bombPower': 0,
                'isBomb': False, 'isStraightFlush': False,
                'label': f"Consecutive Pairs ({VAL_TO_LABEL[unique_vals[0]]}–{VAL_TO_LABEL[high]})",
            }

    # Pure Airplane (2+ consecutive triples, 3..A)
    if n >= 6 and n % 3 == 0 and u_len == n // 3 and all_seq_eligible:
        if all(count_map[v] == 3 for v in unique_vals) and (unique_vals[-1] - unique_vals[0] == u_len - 1):
            high = unique_vals[-1]
            return {
                'type': 'airplane', 'rank': high, 'count': n, 'bombPower': 0,
                'isBomb': False, 'isStraightFlush': False,
                'label': f"Airplane ({VAL_TO_LABEL[unique_vals[0]]}–{VAL_TO_LABEL[high]})",
            }

    def find_triple_runs(k, require_pair_wings):
        eligible = [v for v in unique_vals if v <= 14 and count_map[v] >= 3]
        if len(eligible) < k:
            return None
        best_high = None
        for i in range(len(eligible) - k + 1):
            if eligible[i + k - 1] - eligible[i] != k - 1:
                continue
            if require_pair_wings:
                rem = dict(count_map)
                for j in range(k):
                    rv = eligible[i + j]
                    rem[rv] -= 3
                if any(cnt % 2 != 0 for cnt in rem.values()):
                    continue
            best_high = eligible[i + k - 1]
        return best_high

    if n >= 8 and n % 4 == 0:
        k = n // 4
        bh = find_triple_runs(k, False)
        if bh is not None:
            return {
                'type': 'airplane_single', 'rank': bh, 'count': n, 'bombPower': 0,
                'isBomb': False, 'isStraightFlush': False,
                'label': f"Airplane + Singles ({VAL_TO_LABEL[bh - k + 1]}–{VAL_TO_LABEL[bh]})",
            }

    if n >= 10 and n % 5 == 0:
        k = n // 5
        bh = find_triple_runs(k, True)
        if bh is not None:
            return {
                'type': 'airplane_pair', 'rank': bh, 'count': n, 'bombPower': 0,
                'isBomb': False, 'isStraightFlush': False,
                'label': f"Airplane + Pairs ({VAL_TO_LABEL[bh - k + 1]}–{VAL_TO_LABEL[bh]})",
            }

    return None


def can_beat(candidate, target):
    if not candidate:
        return False
    if not target:
        return True
    if candidate['bombPower'] > 0:
        if target['bombPower'] == 0:
            return True
        return candidate['bombPower'] > target['bombPower']
    if target['bombPower'] > 0:
        return False
    return (
        candidate['type'] == target['type']
        and candidate['count'] == target['count']
        and candidate['rank'] > target['rank']
    )


def group_by_val(hand):
    by_val = {}
    for c in hand:
        by_val.setdefault(c['val'], []).append(c)
    for arr in by_val.values():
        arr.sort(key=lambda c: c['suitOrder'])
    return by_val


def find_all_bombs(hand, by_val):
    results = []
    for v in sorted(by_val.keys()):
        arr = by_val[v]
        if len(arr) >= 4:
            cards = arr[:]
            results.append({'cards': cards, 'combo': classify_combo(cards)})

    for suit in SUITS:
        suit_map = {}
        for c in hand:
            if not c['isJoker'] and c['suit'] == suit and c['val'] <= 14 and c['val'] not in suit_map:
                suit_map[c['val']] = c
        s_vals = sorted(suit_map.keys())
        i = 0
        while i < len(s_vals):
            j = i
            while j + 1 < len(s_vals) and s_vals[j + 1] == s_vals[j] + 1:
                j += 1
            run_len = j - i + 1
            if run_len >= 5:
                for length in range(5, run_len + 1):
                    for start in range(i, j - length + 2):
                        cards = [suit_map[s_vals[start + k]] for k in range(length)]
                        results.append({'cards': cards, 'combo': classify_combo(cards)})
            i = j + 1

    sj = by_val.get(16, [])
    bj = by_val.get(17, [])
    if len(sj) == 2 and len(bj) == 2:
        cards = sj + bj
        results.append({'cards': cards, 'combo': classify_combo(cards)})

    results.sort(key=lambda r: r['combo']['bombPower'])
    return results


def generate_valid_plays(hand, target_combo):
    if not hand:
        return []

    whole = classify_combo(hand)
    by_val = group_by_val(hand)
    vals = sorted(by_val.keys())

    def rank_order_by_scarcity(min_needed, exclude_vals):
        eligible = [v for v in vals if v not in exclude_vals and len(by_val[v]) >= min_needed]
        eligible.sort(key=lambda v: (1 if len(by_val[v]) >= 4 else 0, len(by_val[v]), v))
        return eligible

    plays = []

    def add_play(cards):
        cb = classify_combo(cards)
        if cb and can_beat(cb, target_combo):
            plays.append({'cards': cards, 'combo': cb})

    if whole and can_beat(whole, target_combo):
        plays.append({'cards': list(hand), 'combo': whole})

    if target_combo and target_combo['bombPower'] == 0:
        t = target_combo['type']
        min_rank = target_combo['rank']
        cnt = target_combo['count']

        if t == 'single':
            ordered = sorted([v for v in vals if v > min_rank], key=lambda v: (1 if len(by_val[v]) >= 4 else 0, v))
            for v in ordered:
                add_play([by_val[v][0]])
        elif t == 'pair':
            ordered = sorted(
                [v for v in vals if v > min_rank and len(by_val[v]) >= 2],
                key=lambda v: (1 if len(by_val[v]) >= 4 else 0, v),
            )
            for v in ordered:
                add_play(by_val[v][:2])
        elif t == 'triple':
            for v in vals:
                if v > min_rank and 3 <= len(by_val[v]) < 4:
                    add_play(by_val[v][:3])
        elif t == 'triple_single':
            for v in vals:
                if v > min_rank and 3 <= len(by_val[v]) < 4:
                    kickers = rank_order_by_scarcity(1, {v})
                    if kickers:
                        add_play(by_val[v][:3] + [by_val[kickers[0]][0]])
        elif t == 'triple_pair':
            for v in vals:
                if v > min_rank and 3 <= len(by_val[v]) < 4:
                    wings = rank_order_by_scarcity(2, {v})
                    if wings:
                        add_play(by_val[v][:3] + by_val[wings[0]][:2])
        elif t == 'straight':
            length = cnt
            for start in range(3, 15 - length + 1):
                high = start + length - 1
                if high <= min_rank:
                    continue
                if all(r in by_val and len(by_val[r]) > 0 for r in range(start, high + 1)):
                    cards = [by_val[r][0] for r in range(start, high + 1)]
                    s0 = cards[0]['suit']
                    if all(c['suit'] == s0 for c in cards):
                        for idx, c in enumerate(cards):
                            alt = next((x for x in by_val[c['val']] if x['suit'] != s0), None)
                            if alt:
                                cards[idx] = alt
                                break
                    cb = classify_combo(cards)
                    if cb and cb['type'] == 'straight':
                        plays.append({'cards': cards, 'combo': cb})
        elif t == 'seq_pairs':
            num_pairs = cnt // 2
            for start in range(3, 15 - num_pairs + 1):
                high = start + num_pairs - 1
                if high <= min_rank:
                    continue
                if all(r in by_val and len(by_val[r]) >= 2 for r in range(start, high + 1)):
                    cards = []
                    for r in range(start, high + 1):
                        cards.extend(by_val[r][:2])
                    add_play(cards)
        elif t in ('airplane', 'airplane_single', 'airplane_pair'):
            k = cnt // 3 if t == 'airplane' else cnt // 4 if t == 'airplane_single' else cnt // 5
            for start in range(3, 15 - k + 1):
                high = start + k - 1
                if high <= min_rank:
                    continue
                if not all(r in by_val and 3 <= len(by_val[r]) < 4 for r in range(start, high + 1)):
                    continue
                core = []
                used = set()
                for r in range(start, high + 1):
                    core.extend(by_val[r][:3])
                    used.add(r)
                if t == 'airplane':
                    add_play(core)
                elif t == 'airplane_single':
                    wing_vals = rank_order_by_scarcity(1, used)
                    wings = []
                    for wv in wing_vals:
                        for wc in by_val[wv]:
                            if len(wings) < k:
                                wings.append(wc)
                        if len(wings) == k:
                            break
                    if len(wings) == k:
                        add_play(core + wings)
                else:
                    wing_vals = rank_order_by_scarcity(2, used)
                    if len(wing_vals) >= k:
                        wings = []
                        for wi in range(k):
                            wings.extend(by_val[wing_vals[wi]][:2])
                        add_play(core + wings)

    if target_combo:
        for b in find_all_bombs(hand, by_val):
            if can_beat(b['combo'], target_combo):
                plays.append(b)
    else:
        non_bomb_vals = [v for v in vals if len(by_val[v]) < 4 and v <= 15]

        # Airplanes
        for start in range(3, 14):
            end = start
            while end <= 14 and len(by_val.get(end, [])) == 3:
                end += 1
            k = end - start
            if k >= 2:
                core = []
                used = set()
                for r in range(start, end):
                    core.extend(by_val[r][:3])
                    used.add(r)
                pair_wings = [v for v in rank_order_by_scarcity(2, used) if v < 15 and len(by_val[v]) == 2]
                if len(pair_wings) >= k:
                    w = []
                    for i in range(k):
                        w.extend(by_val[pair_wings[i]][:2])
                    add_play(core + w)
                add_play(core)

        # Straights
        for start in range(3, 11):
            cards = []
            for r in range(start, 15):
                arr = by_val.get(r)
                if not arr or len(arr) >= 4:
                    break
                cards.append(arr[0])
            if len(cards) >= 5:
                add_play(cards)

        # Consecutive pairs
        for start in range(3, 14):
            cards = []
            for r in range(start, 15):
                arr = by_val.get(r)
                if not arr or len(arr) < 2 or len(arr) >= 4:
                    break
                cards.extend(arr[:2])
            if len(cards) >= 4:
                add_play(cards)

        # Triples
        for v in non_bomb_vals:
            if len(by_val[v]) == 3:
                pair_opts = [p for p in non_bomb_vals if p != v and len(by_val[p]) == 2 and p < 15]
                single_opts = [s for s in non_bomb_vals if s != v and len(by_val[s]) == 1 and s < 15]
                if pair_opts:
                    add_play(by_val[v][:] + by_val[pair_opts[0]][:])
                elif single_opts:
                    add_play(by_val[v][:] + [by_val[single_opts[0]][0]])
                else:
                    add_play(by_val[v][:])

        # Pairs
        for v in non_bomb_vals:
            if len(by_val[v]) == 2:
                add_play(by_val[v][:])

        # Singles
        for v in non_bomb_vals:
            if len(by_val[v]) == 1:
                add_play([by_val[v][0]])
        for v in vals:
            if len(by_val[v]) < 4:
                add_play([by_val[v][0]])

        # Bombs last
        plays.extend(find_all_bombs(hand, by_val))

    seen = set()
    unique = []
    for p in plays:
        cb = p['combo']
        key = (cb['type'], cb['count'], cb['rank'], cb['bombPower'])
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique


# ---- Multiplayer Room Manager ----

class GameRoom:
    def __init__(self, room_id='HOME'):
        self.room_id = room_id
        self.lock = threading.RLock()
        self.phase = 'lobby'  # 'lobby' | 'playing' | 'round_over'
        # Each seat: mode in ('open', 'ai', 'closed'), playerToken, name, avatar, online
        self.seats = [
            {
                'seat': i,
                'dir': SEAT_DIRS[i],
                'mode': 'open' if i < 2 else 'ai',  # Default: 2 open seats for humans + 2 AI (easily toggled!)
                'playerToken': None,
                'name': AI_DEFAULTS[i][0] if i >= 2 else f'Open Seat ({SEAT_DIRS[i]})',
                'avatar': AI_DEFAULTS[i][1] if i >= 2 else '🪑',
                'connected': False,
            }
            for i in range(4)
        ]
        self.players = {}  # token -> {'name': str, 'seat': int|None, 'lastSeen': float}
        self.host_token = None  # first human to enter the room; may kick players in lobby
        self.subscribers = []  # list of (token, Queue)

        self.active_seats = []
        self.hands = [[], [], [], []]
        self.scores = [0, 0, 0, 0]
        self.cards_played_count = [0, 0, 0, 0]
        self.round_number = 1
        self.last_winner = None
        self.current_turn = 0
        self.current_trick = None  # {'playerIndex': int, 'combo': dict, 'cards': list}
        self.pass_count = 0
        self.slot_states = [None, None, None, None]  # None | {'kind':'pass'} | {'kind':'play','cards':...,'combo':...}
        self.round_result = None
        self.last_event = None  # {'id': int, 'kind': 'play'|'pass'|'win', 'seat': int, 'combo': dict|None}
        self.event_seq = 0
        self.chat_log = []  # last 12 messages
        self.ai_generation = 0
        self.human_turn_generation = 0
        self.turn_deadline = None
        self.last_activity = time.time()  # for hub listing / idle room pruning

    def _next_event(self, kind, seat=None, combo=None, winner=None):
        self.event_seq += 1
        self.last_event = {
            'id': self.event_seq,
            'kind': kind,
            'seat': seat,
            'combo': combo,
            'winner': winner,
        }

    def seat_is_occupied_active(self, s):
        st = self.seats[s]
        if st['playerToken'] is not None:
            return True
        return st['mode'] == 'ai'

    def seat_display_name(self, s):
        st = self.seats[s]
        if st['playerToken']:
            return st['name']
        if st['mode'] == 'ai':
            return AI_DEFAULTS[s][0]
        if st['mode'] == 'closed':
            return 'Closed Seat'
        return f'Open ({SEAT_DIRS[s]})'

    def add_subscriber(self, token):
        q = queue.Queue(maxsize=40)
        with self.lock:
            self.last_activity = time.time()
            if token in self.players:
                seat = self.players[token]['seat']
                if seat is not None:
                    self.seats[seat]['connected'] = True
            self.subscribers.append((token, q))
            snap = self.build_state_for(token)
        q.put(snap)
        self.broadcast()
        return q

    def remove_subscriber(self, token, q):
        with self.lock:
            self.subscribers = [(t, sq) for (t, sq) in self.subscribers if sq is not q]
            still_connected = any(t == token for (t, _) in self.subscribers)
            if not still_connected and token in self.players:
                seat = self.players[token]['seat']
                if seat is not None:
                    self.seats[seat]['connected'] = False
        self.broadcast()

    def broadcast(self):
        with self.lock:
            subs = list(self.subscribers)
            payloads = [(q, self.build_state_for(token)) for (token, q) in subs]
        for q, data in payloads:
            try:
                q.put_nowait(data)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(data)
                except Exception:
                    pass

    def build_state_for(self, token):
        p_info = self.players.get(token)
        your_seat = p_info['seat'] if p_info else None
        your_name = p_info['name'] if p_info else ''
        your_hand = list(self.hands[your_seat]) if (your_seat is not None and self.phase != 'lobby') else []

        seats_public = []
        for i in range(4):
            st = self.seats[i]
            is_human = st['playerToken'] is not None
            is_ai = (not is_human) and st['mode'] == 'ai'
            in_round = i in self.active_seats if self.phase != 'lobby' else (is_human or is_ai)
            seats_public.append({
                'seat': i,
                'dir': st['dir'],
                'mode': 'human' if is_human else st['mode'],
                'name': self.seat_display_name(i),
                'avatar': '🧑' if is_human else (AI_DEFAULTS[i][1] if is_ai else ('🚫' if st['mode'] == 'closed' else '🪑')),
                'isHuman': is_human,
                'isAi': is_ai,
                'isYou': (i == your_seat),
                'connected': st['connected'] if is_human else is_ai,
                'inRound': in_round,
                'cardCount': len(self.hands[i]) if in_round else 0,
                'score': self.scores[i],
            })

        return {
            'roomId': self.room_id,
            'phase': self.phase,
            'yourSeat': your_seat,
            'yourName': your_name,
            'isHost': (token == self.host_token),
            'yourHand': your_hand,
            'seats': seats_public,
            'activeSeats': list(self.active_seats),
            'roundNumber': self.round_number,
            'currentTurn': self.current_turn,
            'currentTrick': self.current_trick,
            'slotStates': self.slot_states,
            'roundResult': self.round_result,
            'lastEvent': self.last_event,
            'turnTimeLeft': max(0, int(round(self.turn_deadline - time.time()))) if (
                self.phase == 'playing' and self.turn_deadline and not self._seat_is_ai(self.current_turn)
            ) else None,
            'chatLog': self.chat_log[-10:],
            'lanUrls': LAN_URLS,
        }

    # ---- Lobby & Seat Actions ----

    def join_player(self, token, name, spectate=False):
        clean_name = (name or '').strip()[:18] or f'Player {random.randint(10, 99)}'
        with self.lock:
            self.last_activity = time.time()
            if token in self.players:
                self.players[token]['name'] = clean_name
                seat = self.players[token]['seat']
                if seat is not None:
                    self.seats[seat]['name'] = clean_name
                    self.seats[seat]['connected'] = True
            else:
                # Auto-assign first open seat (or replace an AI seat if Still in Lobby and no 'open' seats left)
                assigned = None
                if self.phase == 'lobby' and not spectate:
                    for i in range(4):
                        if self.seats[i]['playerToken'] is None and self.seats[i]['mode'] == 'open':
                            assigned = i
                            break
                    if assigned is None:
                        for i in range(4):
                            if self.seats[i]['playerToken'] is None and self.seats[i]['mode'] == 'ai':
                                assigned = i
                                break
                self.players[token] = {'name': clean_name, 'seat': assigned}
                if self.host_token is None:
                    self.host_token = token
                if assigned is not None:
                    self.seats[assigned]['playerToken'] = token
                    self.seats[assigned]['name'] = clean_name
                    self.seats[assigned]['mode'] = 'open'
                    self.seats[assigned]['connected'] = True
        self.broadcast()
        return {'ok': True}

    def take_seat(self, token, seat_idx):
        if seat_idx not in (0, 1, 2, 3):
            return {'ok': False, 'error': 'Invalid seat'}
        with self.lock:
            if self.phase != 'lobby':
                return {'ok': False, 'error': 'Wait until lobby to change seats'}
            if token not in self.players:
                self.join_player(token, '')
            target = self.seats[seat_idx]
            if target['playerToken'] is not None and target['playerToken'] != token:
                return {'ok': False, 'error': 'Seat already taken by another player'}

            old_seat = self.players[token]['seat']
            if old_seat is not None and old_seat != seat_idx:
                self.seats[old_seat]['playerToken'] = None
                self.seats[old_seat]['mode'] = 'open'
                self.seats[old_seat]['connected'] = False

            target['playerToken'] = token
            target['name'] = self.players[token]['name']
            target['mode'] = 'open'
            target['connected'] = True
            self.players[token]['seat'] = seat_idx
        self.broadcast()
        return {'ok': True}

    def leave_seat(self, token):
        with self.lock:
            if self.phase != 'lobby':
                return {'ok': False, 'error': 'Return to lobby first'}
            p = self.players.get(token)
            if p and p['seat'] is not None:
                s = p['seat']
                self.seats[s]['playerToken'] = None
                self.seats[s]['mode'] = 'open'
                self.seats[s]['connected'] = False
                p['seat'] = None
        self.broadcast()
        return {'ok': True}

    def set_seat_mode(self, seat_idx, mode):
        if seat_idx not in (0, 1, 2, 3) or mode not in ('open', 'ai', 'closed'):
            return {'ok': False, 'error': 'Invalid seat or mode'}
        with self.lock:
            if self.phase != 'lobby':
                return {'ok': False, 'error': 'Cannot modify seats during an active round'}
            st = self.seats[seat_idx]
            if st['playerToken'] is not None:
                return {'ok': False, 'error': 'A human player is sitting here'}
            st['mode'] = mode
        self.broadcast()
        return {'ok': True}

    def set_fill_ai(self, enabled):
        with self.lock:
            if self.phase != 'lobby':
                return {'ok': False, 'error': 'Return to lobby first'}
            for i in range(4):
                if self.seats[i]['playerToken'] is None:
                    self.seats[i]['mode'] = 'ai' if enabled else 'open'
        self.broadcast()
        return {'ok': True}

    def kick_seat(self, seat_idx, by_token=None):
        if seat_idx not in (0, 1, 2, 3):
            return {'ok': False, 'error': 'Invalid seat'}
        with self.lock:
            if self.phase != 'lobby':
                return {'ok': False, 'error': 'Return to lobby first'}
            if by_token is not None and by_token != self.host_token:
                return {'ok': False, 'error': 'Only the host can kick players'}
            tok = self.seats[seat_idx]['playerToken']
            if tok and tok in self.players:
                self.players[tok]['seat'] = None
            self.seats[seat_idx]['playerToken'] = None
            self.seats[seat_idx]['mode'] = 'open'
            self.seats[seat_idx]['connected'] = False
        self.broadcast()
        return {'ok': True}

    def return_to_lobby(self):
        with self.lock:
            self.ai_generation += 1
            self.phase = 'lobby'
            self.current_trick = None
            self.slot_states = [None, None, None, None]
            self.round_result = None
        self.broadcast()
        return {'ok': True}

    def post_chat(self, token, text):
        msg = (text or '').strip()[:80]
        if not msg:
            return {'ok': False}
        with self.lock:
            p = self.players.get(token)
            sender = p['name'] if p else 'Guest'
            self.chat_log.append({'sender': sender, 'text': msg, 'ts': time.time()})
            if len(self.chat_log) > 25:
                self.chat_log = self.chat_log[-25:]
        self.broadcast()
        return {'ok': True}

    # ---- Gameplay Engine ----

    def start_game(self, reset_scores=False):
        with self.lock:
            active = [i for i in range(4) if self.seat_is_occupied_active(i)]
            if len(active) < 2:
                return {
                    'ok': False,
                    'error': 'Need at least 2 active players! Wait for a friend to join a seat or enable AI bots.',
                }

            self.ai_generation += 1
            if reset_scores:
                self.scores = [0, 0, 0, 0]
                self.round_number = 1
                self.last_winner = None

            self.active_seats = active
            deck = build_double_deck()
            self.hands = [[], [], [], []]
            for idx, s in enumerate(active):
                self.hands[s] = sort_hand(deck[idx * 27:(idx + 1) * 27])

            self.cards_played_count = [0, 0, 0, 0]
            self.current_trick = None
            self.pass_count = 0
            self.slot_states = [None, None, None, None]
            self.round_result = None
            self.phase = 'playing'

            if self.last_winner in active:
                self.current_turn = self.last_winner
            else:
                starter = None
                for s in active:
                    if any(c['val'] == 3 and c['suit'] == '♦' for c in self.hands[s]):
                        starter = s
                        break
                self.current_turn = starter if starter is not None else active[0]

            self._next_event('deal', seat=self.current_turn)
            self._maybe_schedule_ai_locked()

        self.broadcast()
        return {'ok': True}

    def _next_active_seat(self, seat_idx):
        pos = self.active_seats.index(seat_idx)
        return self.active_seats[(pos + 1) % len(self.active_seats)]

    def _seat_is_ai(self, seat_idx):
        st = self.seats[seat_idx]
        return (st['playerToken'] is None) and (st['mode'] == 'ai')

    def handle_play(self, token, card_ids):
        with self.lock:
            if self.phase != 'playing':
                return {'ok': False, 'error': 'Round is not active'}
            p = self.players.get(token)
            if not p or p['seat'] != self.current_turn:
                return {'ok': False, 'error': 'Not your turn'}
            return self._execute_play_locked(self.current_turn, card_ids)

    def _execute_play_locked(self, seat_idx, card_ids):
        id_set = set(card_ids or [])
        if not id_set:
            return {'ok': False, 'error': 'No cards selected'}
        hand = self.hands[seat_idx]
        chosen = [c for c in hand if c['id'] in id_set]
        if len(chosen) != len(id_set):
            return {'ok': False, 'error': 'Selected card not in hand'}

        combo = classify_combo(chosen)
        if not combo:
            return {'ok': False, 'error': 'Invalid card combination'}

        is_leader = (self.current_trick is None) or (self.current_trick['playerIndex'] == seat_idx)
        target = None if is_leader else self.current_trick['combo']
        if not can_beat(combo, target):
            return {'ok': False, 'error': 'Does not beat the current table combination'}

        if is_leader:
            self.slot_states = [None, None, None, None]

        self.hands[seat_idx] = [c for c in hand if c['id'] not in id_set]
        self.cards_played_count[seat_idx] += len(chosen)
        display_cards = sorted(chosen, key=lambda c: (-c['val'], -c['suitOrder']))
        self.current_trick = {'playerIndex': seat_idx, 'combo': combo, 'cards': display_cards}
        self.slot_states[seat_idx] = {'kind': 'play', 'cards': display_cards, 'combo': combo}
        self.pass_count = 0
        self._next_event('play', seat=seat_idx, combo=combo)

        if len(self.hands[seat_idx]) == 0:
            self._finish_round_locked(seat_idx)
        else:
            self.current_turn = self._next_active_seat(seat_idx)
            self._maybe_schedule_ai_locked()

        threading.Thread(target=self.broadcast, daemon=True).start()
        return {'ok': True}

    def handle_pass(self, token):
        with self.lock:
            if self.phase != 'playing':
                return {'ok': False, 'error': 'Round is not active'}
            p = self.players.get(token)
            if not p or p['seat'] != self.current_turn:
                return {'ok': False, 'error': 'Not your turn'}
            return self._execute_pass_locked(self.current_turn)

    def _execute_pass_locked(self, seat_idx):
        is_leader = (self.current_trick is None) or (self.current_trick['playerIndex'] == seat_idx)
        if is_leader:
            return {'ok': False, 'error': 'Cannot pass on a free lead'}

        self.slot_states[seat_idx] = {'kind': 'pass'}
        self.pass_count += 1
        self._next_event('pass', seat=seat_idx)

        needed_passes = len(self.active_seats) - 1
        if self.pass_count >= needed_passes and self.current_trick is not None:
            winner_idx = self.current_trick['playerIndex']
            self.current_trick = None
            self.pass_count = 0
            self.current_turn = winner_idx
            self.slot_states = [None, None, None, None]
            self._maybe_schedule_ai_locked(delay=0.85)
        else:
            self.current_turn = self._next_active_seat(seat_idx)
            self._maybe_schedule_ai_locked()

        threading.Thread(target=self.broadcast, daemon=True).start()
        return {'ok': True}

    def _finish_round_locked(self, winner_idx):
        self.ai_generation += 1
        self.phase = 'round_over'
        self.last_winner = winner_idx

        deltas = [0, 0, 0, 0]
        winner_gain = 0
        rows = []
        for s in self.active_seats:
            if s == winner_idx:
                continue
            left = len(self.hands[s])
            penalty = 0 if left <= 1 else left
            shutout = (self.cards_played_count[s] == 0 and left == 27)
            if shutout:
                penalty *= 2
            deltas[s] = -penalty
            winner_gain += penalty

        deltas[winner_idx] = winner_gain
        for s in self.active_seats:
            self.scores[s] += deltas[s]

        for s in self.active_seats:
            left = len(self.hands[s])
            shutout = (s != winner_idx and self.cards_played_count[s] == 0 and left == 27)
            rows.append({
                'seat': s,
                'name': self.seat_display_name(s),
                'isWinner': s == winner_idx,
                'cardsLeft': left,
                'shutout': shutout,
                'delta': deltas[s],
                'total': self.scores[s],
            })

        self.round_result = {
            'winnerSeat': winner_idx,
            'winnerName': self.seat_display_name(winner_idx),
            'winnerGain': winner_gain,
            'roundNumber': self.round_number,
            'rows': rows,
        }
        self._next_event('win', seat=winner_idx, winner=winner_idx)

    def next_round(self):
        with self.lock:
            if self.phase != 'round_over':
                return {'ok': False, 'error': 'Round is still in progress'}
            self.round_number += 1
        return self.start_game(reset_scores=False)

    # ---- Server-Side AI Turn Scheduler ----

    def _choose_ai_move_locked(self, seat_idx):
        hand = self.hands[seat_idx]
        is_leader = (self.current_trick is None) or (self.current_trick['playerIndex'] == seat_idx)
        target = None if is_leader else self.current_trick['combo']
        candidates = generate_valid_plays(hand, target)
        if not candidates:
            return None

        for c in candidates:
            if len(c['cards']) == len(hand):
                return c

        next_seat = self._next_active_seat(seat_idx)
        next_count = len(self.hands[next_seat])
        opp_counts = [len(self.hands[s]) for s in self.active_seats if s != seat_idx]
        min_opp = min(opp_counts) if opp_counts else 27

        if is_leader:
            if next_count == 1:
                multi = next((c for c in candidates if len(c['cards']) >= 2 and c['combo']['bombPower'] == 0), None)
                if multi:
                    return multi
                singles = [c for c in candidates if c['combo']['type'] == 'single']
                if singles:
                    return singles[-1]
            non_bombs = [c for c in candidates if c['combo']['bombPower'] == 0]
            return non_bombs[0] if non_bombs else candidates[0]

        normal_beats = [c for c in candidates if c['combo']['bombPower'] == 0]
        bomb_beats = [c for c in candidates if c['combo']['bombPower'] > 0]

        if normal_beats:
            if next_count == 1 and target['type'] == 'single' and len(normal_beats) > 1:
                return normal_beats[-1]
            pick = normal_beats[0]
            if len(hand) > 10 and min_opp > 7 and pick['combo']['rank'] >= 16 and target['rank'] <= 11:
                if random.random() < 0.45:
                    return None
            return pick

        if bomb_beats:
            leader_cards = len(self.hands[self.current_trick['playerIndex']])
            if leader_cards <= 6 or len(hand) <= 7 or target['bombPower'] > 0:
                return bomb_beats[0]
            return None

        return None

    def _maybe_schedule_ai_locked(self, delay=0.75):
        if self.phase != 'playing':
            return
        turn_seat = self.current_turn
        if not self._seat_is_ai(turn_seat):
            self._schedule_human_timeout_locked()
            return
        self.turn_deadline = None
        self.ai_generation += 1
        gen = self.ai_generation

        def ai_worker():
            time.sleep(delay)
            with self.lock:
                if self.ai_generation != gen or self.phase != 'playing' or self.current_turn != turn_seat:
                    return
                move = self._choose_ai_move_locked(turn_seat)
                if move:
                    ids = [c['id'] for c in move['cards']]
                    self._execute_play_locked(turn_seat, ids)
                else:
                    self._execute_pass_locked(turn_seat)

        threading.Thread(target=ai_worker, daemon=True).start()

    # ---- Human Turn Timeout: force a pass after 60s of inactivity ----
    HUMAN_TURN_TIMEOUT = 60.0

    def _schedule_human_timeout_locked(self):
        if self.phase != 'playing':
            self.turn_deadline = None
            return
        turn_seat = self.current_turn
        self.turn_deadline = time.time() + self.HUMAN_TURN_TIMEOUT
        self.human_turn_generation += 1
        gen = self.human_turn_generation

        def timeout_worker():
            time.sleep(self.HUMAN_TURN_TIMEOUT)
            with self.lock:
                if (self.human_turn_generation != gen or self.phase != 'playing'
                        or self.current_turn != turn_seat):
                    return
                # Free lead: cannot pass, so play the smallest valid single card.
                if self.current_trick is None or self.current_trick['playerIndex'] == turn_seat:
                    hand = self.hands[turn_seat]
                    if hand:
                        card = min(hand, key=lambda c: (c['val'], c['suitOrder']))
                        self._execute_play_locked(turn_seat, [card['id']])
                else:
                    self._execute_pass_locked(turn_seat)

        threading.Thread(target=timeout_worker, daemon=True).start()


ROOMS = {}
TWENTYFOUR_ROOMS = {}
TETRIS_ROOMS = {}
BLACKJACK_ROOMS = {}
ROOMS_LOCK = threading.Lock()
LAN_URLS = []
SECURITY = None

MAX_BODY_BYTES = 8192
SESSION_COOKIE_NAME = 'pdk_session'
SESSION_TTL_SEC = 12 * 3600
MAX_LOGIN_FAILS = 5
LOGIN_WINDOW_SEC = 600
LOCKOUT_SEC = 900
API_RATE_LIMIT_PER_MIN = 120
MAX_SSE_PER_IP = 8
MAX_SSE_TOTAL = 64
IDLE_ROOM_SEC = 6 * 3600  # rooms idle longer than this (no subs, no activity) are pruned

LOGIN_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Access Gate — Pao De Kuai (跑得快)</title>
<style>
  :root {
    --felt-center: #125447;
    --felt-edge: #072922;
    --gold: #f0c75e;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
    background: radial-gradient(ellipse at 50% 40%, var(--felt-center) 0%, var(--felt-edge) 100%);
    color: #f8fafc;
    min-height: 100vh;
    min-height: 100dvh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 18px;
    -webkit-overflow-scrolling: touch;
  }
  .gate-card {
    width: 100%;
    max-width: 410px;
    background: rgba(5, 22, 18, 0.78);
    border: 2px solid rgba(240, 199, 94, 0.55);
    border-radius: 18px;
    padding: 28px 26px;
    box-shadow: 0 18px 42px rgba(0,0,0,.6);
    text-align: center;
  }
  .suit-row {
    font-size: 1.5rem;
    letter-spacing: 8px;
    margin-bottom: 8px;
  }
  .suit-row .red { color: #ef4444; }
  h1 {
    font-size: 1.35rem;
    color: var(--gold);
    letter-spacing: 1.5px;
    margin-bottom: 6px;
  }
  p.sub {
    font-size: .86rem;
    color: #cbd5e1;
    margin-bottom: 20px;
    line-height: 1.45;
  }
  form {
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .pw-wrap {
    position: relative;
    display: flex;
    align-items: center;
  }
  input[type="password"], input[type="text"] {
    width: 100%;
    padding: 11px 44px 11px 14px;
    border-radius: 10px;
    border: 1px solid rgba(255,255,255,.26);
    background: rgba(0,0,0,.45);
    color: #fff;
    font-size: .96rem;
    outline: none;
  }
  input:focus {
    border-color: var(--gold);
    box-shadow: 0 0 0 2px rgba(240,199,94,.25);
  }
  .toggle-pw {
    position: absolute;
    right: 8px;
    background: transparent;
    border: none;
    color: #cbd5e1;
    cursor: pointer;
    font-size: .82rem;
    padding: 4px 6px;
  }
  button.submit-btn {
    font-family: inherit;
    font-weight: 700;
    font-size: .95rem;
    padding: 11px 18px;
    border-radius: 999px;
    border: none;
    cursor: pointer;
    background: linear-gradient(135deg, #ffd86b, #e6b43c);
    color: #18181b;
    box-shadow: 0 4px 10px rgba(0,0,0,.4);
  }
  button.submit-btn:disabled {
    opacity: .45;
    cursor: default;
  }
  #err-msg {
    min-height: 1.3em;
    font-size: .84rem;
    color: #fca5a5;
    margin-top: 4px;
  }
  .sec-note {
    margin-top: 16px;
    font-size: .75rem;
    color: #94a3b8;
  }
  .lang-toggle {
    display: flex;
    justify-content: center;
    gap: 6px;
    margin-bottom: 16px;
  }
  .lang-toggle button {
    font-family: inherit;
    font-size: .78rem;
    font-weight: 700;
    padding: 5px 14px;
    border-radius: 999px;
    border: 1px solid rgba(255,255,255,.26);
    background: transparent;
    color: #cbd5e1;
    cursor: pointer;
  }
  .lang-toggle button.active {
    background: rgba(240,199,94,.18);
    border-color: var(--gold);
    color: var(--gold);
  }
</style>
</head>
<body>
  <div class="gate-card">
    <div class="lang-toggle">
      <button type="button" id="lang-en" class="active">English</button>
      <button type="button" id="lang-zh">中文</button>
    </div>
    <div class="suit-row"><span>♠</span><span class="red">♥</span><span>♣</span><span class="red">♦</span></div>
    <h1>PAO DE KUAI • 跑得快</h1>
    <p class="sub" id="gate-sub">Private Game Table — Enter the table password to join.</p>
    <form id="login-form">
      <div class="pw-wrap">
        <input type="password" id="pw-input" placeholder="Table password" autocomplete="current-password" required autofocus>
        <button type="button" class="toggle-pw" id="btn-toggle">Show</button>
      </div>
      <button type="submit" class="submit-btn" id="btn-submit">🔓 Unlock Game Table</button>
      <div id="err-msg"></div>
    </form>
    <div class="sec-note" id="sec-note">Protected against brute-force attempts (5 retries max).</div>
  </div>
<script>
(() => {
  const I18N = {
    en: {
      sub: 'Private Game Table — Enter the table password to join.',
      placeholder: 'Table password',
      show: 'Show', hide: 'Hide',
      submit: '🔓 Unlock Game Table',
      verifying: 'Verifying…',
      denied: 'Access denied',
      network: 'Network error — please try again.',
      sec: 'Protected against brute-force attempts (5 retries max).'
    },
    zh: {
      sub: '私人牌桌 — 输入桌号密码即可加入游戏。',
      placeholder: '桌号密码',
      show: '显示', hide: '隐藏',
      submit: '🔓 进入牌桌',
      verifying: '验证中…',
      denied: '访问被拒绝',
      network: '网络错误 — 请重试。',
      sec: '已启用防暴力破解保护（最多重试 5 次）。'
    }
  };
  let lang = localStorage.getItem('pdk_lang') === 'zh' ? 'zh' : 'en';

  const form = document.getElementById('login-form');
  const pw = document.getElementById('pw-input');
  const toggle = document.getElementById('btn-toggle');
  const err = document.getElementById('err-msg');
  const btn = document.getElementById('btn-submit');
  const langEn = document.getElementById('lang-en');
  const langZh = document.getElementById('lang-zh');

  function applyLang() {
    const t = I18N[lang];
    document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
    document.getElementById('gate-sub').textContent = t.sub;
    pw.placeholder = t.placeholder;
    toggle.textContent = pw.type === 'password' ? t.show : t.hide;
    btn.textContent = t.submit;
    document.getElementById('sec-note').textContent = t.sec;
    langEn.classList.toggle('active', lang === 'en');
    langZh.classList.toggle('active', lang === 'zh');
  }

  langEn.addEventListener('click', () => { lang = 'en'; localStorage.setItem('pdk_lang', lang); applyLang(); });
  langZh.addEventListener('click', () => { lang = 'zh'; localStorage.setItem('pdk_lang', lang); applyLang(); });

  toggle.addEventListener('click', () => {
    const show = pw.type === 'password';
    pw.type = show ? 'text' : 'password';
    toggle.textContent = show ? I18N[lang].hide : I18N[lang].show;
  });

  form.addEventListener('submit', async e => {
    e.preventDefault();
    err.textContent = '';
    btn.disabled = true;
    btn.textContent = I18N[lang].verifying;
    try {
      const resp = await fetch('/api/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password: pw.value })
      });
      const data = await resp.json();
      if (data.ok) {
        const params = new URLSearchParams(location.search);
        const nextUrl = params.get('next') || '/';
        location.href = nextUrl.startsWith('/') && !nextUrl.startsWith('//') ? nextUrl : '/';
        return;
      }
      err.textContent = data.error || I18N[lang].denied;
      pw.select();
    } catch (_) {
      err.textContent = I18N[lang].network;
    } finally {
      btn.disabled = false;
      btn.textContent = I18N[lang].submit;
    }
  });

  applyLang();
})();
</script>
</body>
</html>
"""


AUTH_FILE_PATH = os.path.join(ROOT_DIR, '.pdk_auth.json')
DEFAULT_AUDIT_LOG_PATH = os.path.join(ROOT_DIR, 'security_audit.log')
PBKDF2_ITERATIONS = 310_000
AUDIT_LOG = None

HUB_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Card Hub — 牌局大厅</title>
<style>
  :root { --gold: #f0c75e; --felt: #14532d; }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh;
    background: radial-gradient(ellipse at top, var(--felt), #052e16 70%);
    color: #eee; font-family: Georgia, 'Times New Roman', serif;
    display: flex; flex-direction: column; align-items: center; padding: 40px 16px;
  }
  h1 { color: var(--gold); letter-spacing: 2px; margin: 0 0 6px; }
  .sub { color: #a7f3d0; margin-bottom: 28px; }
  .panel {
    width: 100%; max-width: 860px;
    background: rgba(0,0,0,.35); border: 2px solid rgba(240,199,94,.5); border-radius: 14px;
    padding: 22px; margin-bottom: 26px;
  }
  .panel h2 { margin: 0 0 14px; color: var(--gold); font-size: 1.1rem; letter-spacing: 1px; }
  table { width: 100%; border-collapse: collapse; font-size: .9rem; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid rgba(255,255,255,.12); vertical-align: top; }
  th { color: #86efac; font-weight: 600; font-size: .8rem; text-transform: uppercase; letter-spacing: .5px; }
  .phase { font-size: .78rem; padding: 2px 8px; border-radius: 999px; border: 1px solid rgba(255,255,255,.25); white-space: nowrap; }
  .phase.lobby { color: #a7f3d0; }
  .phase.playing { color: #fca5a5; border-color: rgba(252,165,165,.5); }
  .phase.round_over { color: var(--gold); border-color: rgba(240,199,94,.5); }
  .players-cell { color: #e2e8f0; line-height: 1.5; }
  .players-cell .off { color: #94a3b8; }
  .empty-row td { color: #94a3b8; font-style: italic; }
  .join-row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
  .join-row input {
    padding: 10px 14px; border-radius: 10px; border: 1px solid rgba(255,255,255,.26);
    background: rgba(0,0,0,.45); color: #fff; font-size: .95rem; outline: none; font-family: inherit;
  }
  .join-row input:focus { border-color: var(--gold); box-shadow: 0 0 0 2px rgba(240,199,94,.25); }
  #inp-name { flex: 1 1 180px; }
  #inp-room { width: 130px; text-transform: uppercase; }
  .join-row button {
    font-family: inherit; font-weight: 700; font-size: .92rem; padding: 10px 18px;
    border-radius: 999px; border: none; cursor: pointer;
    background: linear-gradient(135deg, #ffd86b, #e6b43c); color: #18181b;
    box-shadow: 0 4px 10px rgba(0,0,0,.4);
  }
  .join-row button.ghost {
    background: transparent; color: #cbd5e1; border: 1px solid rgba(255,255,255,.3); box-shadow: none;
  }
  .hint { font-size: .78rem; color: #94a3b8; margin-top: 10px; line-height: 1.5; }
  .topbar { width: 100%; max-width: 860px; display: flex; justify-content: space-between; align-items: center; margin-bottom: 18px; }
  .topbar a, .topbar button {
    color: #cbd5e1; font-size: .8rem; text-decoration: none; background: transparent;
    border: 1px solid rgba(255,255,255,.25); border-radius: 999px; padding: 5px 12px; cursor: pointer; font-family: inherit;
  }
  .topbar a:hover, .topbar button:hover { color: var(--gold); border-color: var(--gold); }
  #conn-note { font-size: .78rem; color: #94a3b8; }
</style>
</head>
<body>
  <div class="topbar">
    <span id="conn-note">Connecting…</span>
    <span>
      <a href="/run_fast_card_game.html" id="lnk-solo">Solo Table</a>
      <button id="btn-logout" type="button">Lock</button>
    </span>
  </div>
  <h1>🃏 CARD GAME HUB</h1>
  <div class="sub" id="hub-sub">牌局大厅 — live tables</div>

  <div class="panel">
    <h2 id="tables-h">Live Tables</h2>
    <table>
      <thead>
        <tr>
          <th id="th-table">Table</th>
          <th id="th-status">Status</th>
          <th id="th-players">Players</th>
          <th id="th-spec">Watching</th>
        </tr>
      </thead>
      <tbody id="rooms-body">
        <tr class="empty-row"><td colspan="4" id="rooms-empty">No tables yet — join one below!</td></tr>
      </tbody>
    </table>
  </div>

  <div class="panel">
    <h2 id="join-h">Join a Table</h2>
    <div class="join-row">
      <input type="text" id="inp-name" maxlength="18" placeholder="Your name">
      <input type="text" id="inp-room" maxlength="12" placeholder="Table (HOME)" value="HOME">
      <button id="btn-join" type="button">▶ Join / Play</button>
      <button id="btn-watch" class="ghost" type="button">👁 Watch</button>
    </div>
    <div class="hint" id="join-hint">
      Leave the table box as HOME for the main table, or type any name (e.g. PARTY) to open/join that table.
      Click a table above to jump straight in.
    </div>
  </div>

<script>
(() => {
  const I18N = {
    en: {
      sub: '牌局大厅 — live tables',
      tables: 'Live Tables', join: 'Join a Table',
      thTable: 'Table', thStatus: 'Status', thPlayers: 'Players', thSpec: 'Watching',
      empty: 'No tables yet — join one below!',
      namePh: 'Your name', roomPh: 'Table (HOME)',
      joinBtn: '▶ Join / Play', watchBtn: '👁 Watch',
      hint: 'Leave the table box as HOME for the main table, or type any name (e.g. PARTY) to open/join that table. Click a table above to jump straight in.',
      solo: 'Solo Table', lock: 'Lock',
      connecting: 'Connecting…', live: 'Live • auto-refresh', offline: 'Server unreachable — retrying…',
      lobby: 'In Lobby', playing: 'Playing', roundOver: 'Round Over',
      none: '—', watching: n => `${n} watching`,
      offlineTag: ' (offline)'
    },
    zh: {
      sub: '牌局大厅 — 实时牌桌',
      tables: '实时牌桌', join: '加入牌桌',
      thTable: '牌桌', thStatus: '状态', thPlayers: '玩家', thSpec: '观战',
      empty: '暂无牌桌 — 在下方加入一局！',
      namePh: '你的名字', roomPh: '牌桌（HOME）',
      joinBtn: '▶ 加入 / 开始', watchBtn: '👁 观战',
      hint: '牌桌留 HOME 即主桌；输入任意名称（如 PARTY）可新开或加入该桌。点击上表可直接进入。',
      solo: '单人桌', lock: '锁定',
      connecting: '连接中…', live: '实时 • 自动刷新', offline: '服务器无响应 — 重试中…',
      lobby: '大厅中', playing: '对局中', roundOver: '一局结束',
      none: '—', watching: n => `${n} 人观战`,
      offlineTag: '（离线）'
    }
  };
  let lang = localStorage.getItem('pdk_lang') === 'zh' ? 'zh' : 'en';
  const $ = id => document.getElementById(id);

  function getOrCreateToken() {
    let tok = sessionStorage.getItem('pdk_player_token');
    if (!tok) {
      tok = 'p_' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
      sessionStorage.setItem('pdk_player_token', tok);
    }
    return tok;
  }
  const myToken = getOrCreateToken();

  function applyLang() {
    const t = I18N[lang];
    document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
    $('hub-sub').textContent = t.sub;
    $('tables-h').textContent = t.tables;
    $('join-h').textContent = t.join;
    $('th-table').textContent = t.thTable;
    $('th-status').textContent = t.thStatus;
    $('th-players').textContent = t.thPlayers;
    $('th-spec').textContent = t.thSpec;
    $('inp-name').placeholder = t.namePh;
    $('inp-room').placeholder = t.roomPh;
    $('btn-join').textContent = t.joinBtn;
    $('btn-watch').textContent = t.watchBtn;
    $('join-hint').textContent = t.hint;
    $('lnk-solo').textContent = t.solo;
    $('btn-logout').textContent = t.lock;
    if (!$roomsLoaded) $('rooms-empty').textContent = t.empty;
  }

  let $roomsLoaded = false;

  function phaseLabel(p) {
    const t = I18N[lang];
    return p === 'playing' ? t.playing : (p === 'round_over' ? t.roundOver : t.lobby);
  }

  function renderRooms(rooms) {
    $roomsLoaded = true;
    const t = I18N[lang];
    const body = $('rooms-body');
    body.innerHTML = '';
    if (!rooms || rooms.length === 0) {
      const tr = document.createElement('tr');
      tr.className = 'empty-row';
      tr.innerHTML = `<td colspan="4">${t.empty}</td>`;
      body.appendChild(tr);
      return;
    }
    for (const r of rooms) {
      const tr = document.createElement('tr');
      const names = r.players.length
        ? r.players.map(p => p.connected ? p.name : `${p.name}<span class="off">${t.offlineTag}</span>`).join(', ')
        : t.none;
      tr.innerHTML =
        `<td><a href="/run_fast_card_game.html?room=${encodeURIComponent(r.id)}" style="color:var(--gold);text-decoration:none;">${r.id}</a></td>` +
        `<td><span class="phase ${r.phase}">${phaseLabel(r.phase)}</span></td>` +
        `<td class="players-cell">${names}</td>` +
        `<td>${r.spectators > 0 ? t.watching(r.spectators) : t.none}</td>`;
      body.appendChild(tr);
    }
  }

  async function refresh() {
    try {
      const resp = await fetch('/api/rooms', { cache: 'no-store' });
      if (resp.status === 401) { location.href = '/login?next=/'; return; }
      const data = await resp.json();
      renderRooms(data.rooms);
      $('conn-note').textContent = I18N[lang].live;
    } catch (_) {
      $('conn-note').textContent = I18N[lang].offline;
    }
  }

  function goRoom(watch) {
    const name = $('inp-name').value.trim();
    const room = ($('inp-room').value.trim().toUpperCase().slice(0, 12)) || 'HOME';
    if (name) localStorage.setItem('pdk_player_name', name);
    if (watch) sessionStorage.setItem('pdk_watch_mode', '1');
    location.href = `/run_fast_card_game.html?room=${encodeURIComponent(room)}`;
  }

  $('btn-join').addEventListener('click', () => goRoom(false));
  $('btn-watch').addEventListener('click', () => goRoom(true));
  $('inp-room').addEventListener('keydown', e => { if (e.key === 'Enter') goRoom(false); });
  $('inp-name').addEventListener('keydown', e => { if (e.key === 'Enter') goRoom(false); });
  $('btn-logout').addEventListener('click', async () => {
    await fetch('/api/logout', { method: 'POST' });
    location.href = '/login';
  });

  applyLang();
  refresh();
  setInterval(refresh, 4000);
})();
</script>
</body>
</html>
"""


def sanitize_log_value(val, max_len=160):
    """Strips control chars, ANSI escapes, newlines, and quotes to prevent log/terminal injection."""
    s = str(val or '')
    cleaned = ''.join(ch for ch in s if 32 <= ord(ch) < 127 and ch not in ('"', '\r', '\n'))
    return cleaned[:max_len]


class SecurityAuditLogger:
    """Thread-safe rotating security & login audit logger (5 MB x 4 files max = 20 MB cap)."""

    def __init__(self, log_path=DEFAULT_AUDIT_LOG_PATH):
        self.log_path = log_path
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.close(fd)
        try:
            os.chmod(log_path, 0o600)
        except OSError:
            pass

        self.logger = logging.getLogger('pdk_security_audit')
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self.logger.handlers.clear()

        handler = RotatingFileHandler(
            log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf-8'
        )
        handler.setFormatter(logging.Formatter('%(message)s'))
        self.logger.addHandler(handler)

    def record(self, event, ip='-', user_agent='-', **details):
        ts = datetime.now().astimezone().strftime('%Y-%m-%dT%H:%M:%S%z')
        safe_ip = sanitize_log_value(ip, 64)
        safe_ua = sanitize_log_value(user_agent, 140)
        parts = [f"{ts}", f"EVENT={sanitize_log_value(event, 40)}", f"ip={safe_ip}"]
        for k, v in details.items():
            parts.append(f"{sanitize_log_value(k, 32)}={sanitize_log_value(v, 120)}")
        parts.append(f'ua="{safe_ua}"')
        self.logger.info(' | '.join(parts))


def save_hashed_password_file(password, path=AUTH_FILE_PATH, iterations=PBKDF2_ITERATIONS):
    """Hashes `password` with a fresh 16-byte CSPRNG salt via PBKDF2-HMAC-SHA256 and saves ONLY salt+hash."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iterations)
    record = {
        'algorithm': 'pbkdf2_hmac_sha256',
        'iterations': iterations,
        'salt_hex': salt.hex(),
        'hash_hex': digest.hex(),
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(record, f, indent=2)
        f.write('\n')
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return record


def load_hashed_password_file(path=AUTH_FILE_PATH):
    """Loads `(salt_bytes, hash_bytes, iterations)` from `.pdk_auth.json` if present."""
    if not os.path.isfile(path):
        return None
    with open(path, 'r', encoding='utf-8') as f:
        rec = json.load(f)
    if rec.get('algorithm') != 'pbkdf2_hmac_sha256':
        raise ValueError('Unsupported hash algorithm in .pdk_auth.json')
    salt = bytes.fromhex(rec['salt_hex'])
    digest = bytes.fromhex(rec['hash_hex'])
    iterations = int(rec.get('iterations', PBKDF2_ITERATIONS))
    return salt, digest, iterations


class SecurityManager:
    def __init__(self, enabled=True, password=None, prehashed=None, trust_proxy=False):
        self.enabled = enabled
        self.trust_proxy = trust_proxy
        self.lock = threading.Lock()
        self.iterations = PBKDF2_ITERATIONS
        self.salt = secrets.token_bytes(16)
        self.password_hash = None
        if enabled:
            if prehashed is not None:
                self.salt, self.password_hash, self.iterations = prehashed
            elif password:
                self.password_hash = hashlib.pbkdf2_hmac(
                    'sha256', password.encode('utf-8'), self.salt, self.iterations
                )
        self.sessions = {}       # sid -> expiry_epoch
        self.failed_logins = {}  # ip -> {'fails': [timestamps], 'locked_until': float}
        self.api_buckets = {}    # ip -> [timestamps]
        self.sse_counts = {}     # ip -> active_sse_count
        self.sse_total = 0

    def verify_password(self, ip, candidate, user_agent='-'):
        if not self.enabled:
            return True, None, 0

        now = time.time()
        with self.lock:
            rec = self.failed_logins.get(ip)
            if rec and rec['locked_until'] > now:
                wait_sec = int(rec['locked_until'] - now) + 1
                if AUDIT_LOG:
                    AUDIT_LOG.record('LOGIN_BLOCKED_LOCKOUT', ip=ip, user_agent=user_agent, wait_sec=wait_sec)
                return False, f"Too many failed attempts. Locked for {wait_sec}s.", wait_sec

        # Hash user input with the stored salt & iteration count outside the lock,
        # then compare derived hashes in constant time (never decrypting or storing plaintext).
        cand_bytes = (candidate or '').encode('utf-8')[:256]
        cand_hash = hashlib.pbkdf2_hmac('sha256', cand_bytes, self.salt, self.iterations)
        matched = hmac.compare_digest(cand_hash, self.password_hash)

        with self.lock:
            now = time.time()
            rec = self.failed_logins.get(ip)
            if rec and rec['locked_until'] > now:
                wait_sec = int(rec['locked_until'] - now) + 1
                if AUDIT_LOG:
                    AUDIT_LOG.record('LOGIN_BLOCKED_LOCKOUT', ip=ip, user_agent=user_agent, wait_sec=wait_sec)
                return False, f"Too many failed attempts. Locked for {wait_sec}s.", wait_sec

            if matched:
                prior_fails = len(rec['fails']) if rec else 0
                self.failed_logins.pop(ip, None)
                if AUDIT_LOG:
                    AUDIT_LOG.record('LOGIN_SUCCESS', ip=ip, user_agent=user_agent, prior_fails=prior_fails)
                return True, None, 0

            # Bound tracked IP table size against memory-exhaustion attacks
            if ip not in self.failed_logins and len(self.failed_logins) >= 4096:
                oldest_ip = next(iter(self.failed_logins))
                self.failed_logins.pop(oldest_ip, None)

            entry = self.failed_logins.setdefault(ip, {'fails': [], 'locked_until': 0.0})
            entry['fails'] = [t for t in entry['fails'] if now - t < LOGIN_WINDOW_SEC]
            entry['fails'].append(now)
            fail_cnt = len(entry['fails'])

            if fail_cnt >= MAX_LOGIN_FAILS:
                entry['locked_until'] = now + LOCKOUT_SEC
                entry['fails'].clear()
                if AUDIT_LOG:
                    AUDIT_LOG.record(
                        'IP_LOCKOUT_TRIGGERED',
                        ip=ip,
                        user_agent=user_agent,
                        fails=fail_cnt,
                        lockout_sec=LOCKOUT_SEC,
                    )
                return False, f"Too many failed attempts — IP locked for {LOCKOUT_SEC // 60} minutes.", LOCKOUT_SEC

            remaining = MAX_LOGIN_FAILS - fail_cnt
            delay = min(0.35 * (2 ** (fail_cnt - 1)), 2.5)
            if AUDIT_LOG:
                AUDIT_LOG.record(
                    'LOGIN_FAILED',
                    ip=ip,
                    user_agent=user_agent,
                    attempt=f"{fail_cnt}/{MAX_LOGIN_FAILS}",
                    remaining=remaining,
                )

        time.sleep(delay)
        return False, f"Incorrect password ({remaining} attempt{'s' if remaining != 1 else ''} left).", 0

    def create_session(self):
        sid = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            # Prune expired sessions and cap at 256
            self.sessions = {k: exp for k, exp in self.sessions.items() if exp > now}
            if len(self.sessions) >= 256:
                oldest = min(self.sessions, key=self.sessions.get)
                self.sessions.pop(oldest, None)
            self.sessions[sid] = now + SESSION_TTL_SEC
        return sid

    def revoke_session(self, sid):
        if not sid:
            return
        with self.lock:
            self.sessions.pop(sid, None)

    def is_authenticated(self, sid):
        if not self.enabled:
            return True
        if not sid:
            return False
        now = time.time()
        with self.lock:
            exp = self.sessions.get(sid)
            if not exp:
                return False
            if exp <= now:
                self.sessions.pop(sid, None)
                return False
            return True

    def check_api_rate_limit(self, ip):
        now = time.time()
        with self.lock:
            if ip not in self.api_buckets and len(self.api_buckets) >= 4096:
                self.api_buckets.pop(next(iter(self.api_buckets)), None)
            arr = [t for t in self.api_buckets.get(ip, []) if now - t < 60.0]
            if len(arr) >= API_RATE_LIMIT_PER_MIN:
                self.api_buckets[ip] = arr
                return False
            arr.append(now)
            self.api_buckets[ip] = arr
            return True

    def try_acquire_sse(self, ip):
        with self.lock:
            cur_ip = self.sse_counts.get(ip, 0)
            if self.sse_total >= MAX_SSE_TOTAL or cur_ip >= MAX_SSE_PER_IP:
                return False
            self.sse_counts[ip] = cur_ip + 1
            self.sse_total += 1
            return True

    def release_sse(self, ip):
        with self.lock:
            cur_ip = self.sse_counts.get(ip, 0)
            if cur_ip <= 1:
                self.sse_counts.pop(ip, None)
            else:
                self.sse_counts[ip] = cur_ip - 1
            self.sse_total = max(0, self.sse_total - 1)


class TwentyFourRoom:
    """Shared 24-point table: one hand, every player builds their own expression, first 24 wins."""

    HAND_SECONDS = 100
    WIN_DISPLAY_SECONDS = 5

    def __init__(self, room_id='HOME'):
        self.room_id = room_id
        self.lock = threading.RLock()
        self.players = {}          # token -> {'name', 'score', 'streak', 'lastSeen'}
        self.subscribers = []      # list of (token, Queue)
        self.last_activity = time.time()
        self.event_seq = 0
        self.last_event = None
        self._deal()

    def _deal(self):
        deck = mk_deck()
        while True:
            random.shuffle(deck)
            cards = deck[:4]
            if solvable([c['r'] for c in cards]):
                break
        self.deck = cards
        self.work = {}             # token -> {'tokens', 'picked', 'used'}: each player's own scratchpad
        self.hints_used = 0
        self.watchers = set()      # tokens who took a hint: benched until the next hand
        self.hint_text = ''
        self.deadline = time.time() + self.HAND_SECONDS
        self.msg = ''
        self.over = False
        self.next_hand_at = None
        self.winner = None
        self.winning_solution = ''

    def _w(self, token):
        return self.work.setdefault(token, {'tokens': [], 'picked': [], 'used': []})

    def time_left(self):
        return max(0, int(self.deadline - time.time()))

    @staticmethod
    def _has_result(w):
        return len(w['tokens']) >= 2 and w['tokens'][-2] == '='

    @staticmethod
    def _ends_with_value(w):
        t = w['tokens']
        return bool(t) and (t[-1].isdigit() or t[-1] == ')')

    def _flush_pick(self, w):
        """A selected card becomes part of the expression on the next op / ')' / '='."""
        if len(w['picked']) == 1 and not self._ends_with_value(w):
            i = w['picked'][0]
            w['tokens'].append(str(self.deck[i]['r']))
            w['used'].append(i)
        w['picked'] = []

    def _event(self, kind, **extra):
        self.event_seq += 1
        self.last_event = {'id': self.event_seq, 'kind': kind, **extra}

    def add_subscriber(self, token):
        q = queue.Queue(maxsize=40)
        with self.lock:
            self.last_activity = time.time()
            self.subscribers.append((token, q))
            snap = self.build_state_for(token)
        q.put(snap)
        self.broadcast()
        return q

    def remove_subscriber(self, token, q):
        with self.lock:
            self.subscribers = [(t, sq) for (t, sq) in self.subscribers if sq is not q]
        self.broadcast()

    def broadcast(self):
        with self.lock:
            payloads = [(q, self.build_state_for(token)) for (token, q) in self.subscribers]
        for q, data in payloads:
            try:
                q.put_nowait(data)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(data)
                except Exception:
                    pass

    def build_state_for(self, token):
        with self.lock:
            mine = self.work.get(token, {'tokens': [], 'picked': [], 'used': []})
            return {
                'type': 'twentyfour',
                'roomId': self.room_id,
                'players': [
                    {'name': p['name'], 'score': p['score'], 'streak': p['streak'], 'isYou': token == t,
                     'watching': t in self.watchers,
                     'tokens': list(self.work.get(t, {}).get('tokens', [])),
                     'cardsUsed': len(self.work.get(t, {}).get('used', []))}
                    for t, p in self.players.items()
                ],
                'spectators': sum(1 for (t, _) in self.subscribers if t not in self.players),
                'cards': self.deck,
                'tokens': list(mine['tokens']),
                'picked': list(mine['picked']),
                'used': list(mine['used']),
                'time': self.time_left(),
                'msg': self.msg,
                'over': self.over,
                'winner': self.winner,
                'winningSolution': self.winning_solution,
                'watching': token in self.watchers,
                'hint': self.hint_text if (token in self.watchers or self.over) else '',
                'nextHandIn': max(0, int(self.next_hand_at - time.time())) if self.next_hand_at else None,
                'event': self.last_event,
            }

    def join(self, token, name):
        with self.lock:
            self.last_activity = time.time()
            clean = str(name or '').strip()[:18] or f'Player {len(self.players) + 1}'
            self.players[token] = {'name': clean, 'score': 0, 'streak': 0, 'lastSeen': time.time()}
            self._event('join', name=clean)
        self.broadcast()
        return {'ok': True, 'name': clean}

    def action(self, token, act):
        with self.lock:
            self.last_activity = time.time()
            if self.next_hand_at and time.time() >= self.next_hand_at:
                self._deal()
                self._event('deal')
            p = self.players.get(token)
            if not p or self.over:
                return {'ok': False, 'error': 'Round is over'}
            kind = act.get('action')
            # Taking a hint benches you for the rest of this hand so it can't be used to win.
            if token in self.watchers:
                return {'ok': False, 'error': 'You took a hint - watching until the next hand'}
            w = self._w(token)
            # A shown "= result" is display-only; drop it before editing the expression further.
            if kind in ('pick', 'lp', 'rp', 'eq', 'undo') and self._has_result(w):
                del w['tokens'][-2:]
                if kind == 'undo':
                    self.broadcast()
                    return {'ok': True}
            if kind == 'pick':
                i = act.get('i')
                if not (isinstance(i, int) and i in range(4)):
                    return {'ok': False, 'error': 'Bad card'}
                if i in w['used']:
                    return {'ok': False, 'error': 'Card already used'}
                if self._ends_with_value(w):
                    return {'ok': False, 'error': 'Pick an operator first'}
                w['picked'] = [] if i in w['picked'] else [i]
            elif kind == 'op':
                op = str(act.get('op', ''))
                if op not in ('+', '-', '*', '/'):
                    return {'ok': False, 'error': 'Bad operator'}
                self._flush_pick(w)
                if self._has_result(w):
                    # Chain on the exact expression rather than a rounded result string.
                    w['tokens'] = ['('] + w['tokens'][:-2] + [')']
                if not self._ends_with_value(w):
                    return {'ok': False, 'error': 'Pick a card first'}
                w['tokens'].append(op)
            elif kind == 'lp':
                self._flush_pick(w)
                if self._ends_with_value(w):
                    return {'ok': False, 'error': 'Pick an operator first'}
                w['tokens'].append('(')
            elif kind == 'rp':
                self._flush_pick(w)
                t = w['tokens']
                if not self._ends_with_value(w) or t.count('(') <= t.count(')'):
                    return {'ok': False, 'error': 'Nothing to close'}
                t.append(')')
            elif kind == 'eq':
                self._flush_pick(w)
                v = eval_tokens(w['tokens'])
                if v is None:
                    self.broadcast()
                    return {'ok': False, 'error': 'Incomplete or invalid expression'}
                w['tokens'] += ['=', fmt(v)]
                if v == 24 and len(w['used']) == 4:
                    pts = 10
                    p['score'] += pts
                    p['streak'] += 1
                    for q in self.players.values():
                        if q is not p:
                            q['streak'] = 0
                    self.winner = p['name']
                    self.winning_solution = ' '.join(w['tokens'][:-2])
                    self.msg = f'{p["name"]} wins! 24! +{pts}'
                    self.over = True
                    self.next_hand_at = time.time() + self.WIN_DISPLAY_SECONDS
                    self._event('win', name=p['name'], solution=self.winning_solution, points=pts)
            elif kind == 'undo':
                if w['picked']:
                    w['picked'] = []
                elif w['tokens']:
                    if w['tokens'].pop().isdigit():
                        w['used'].pop()
            elif kind == 'hint':
                sol = find_solution([c['r'] for c in self.deck])
                if sol:
                    self.hints_used += 1
                    self.hint_text = f'{sol} = 24'
                    self.watchers.add(token)
                    self.msg = f'{p["name"]} took a hint and is watching this hand'
                    self._event('hint', name=p['name'])
                    if all(t in self.watchers for t in self.players):
                        self.over = True
                        self.msg = 'Everyone took a hint. New hand soon.'
                        self.next_hand_at = time.time() + self.WIN_DISPLAY_SECONDS
            elif kind == 'newhand':
                self._deal()
                self._event('deal')
            else:
                return {'ok': False, 'error': 'Unknown action'}
        self.broadcast()
        return {'ok': True}


class BlackjackRoom:
    """Up to 7-player Blackjack table sharing one 52-card deck and standard rules."""

    MAX_PLAYERS = 7
    BLACKJACK_PAY = 2.5  # 3:2 total return (bet + 1.5x bet)

    def __init__(self, room_id='HOME'):
        self.room_id = room_id
        self.lock = threading.RLock()
        self.players = {}          # ordered up to 7: token -> player dict
        self.subscribers = []      # list of (token, Queue)
        self.deck = []
        self._build_deck()
        self.phase = 'betting'     # 'betting' | 'playing' | 'settled'
        self.dealer_hand = []
        self.turn_token = None
        self.msg = 'Place your bet to start'
        self.last_activity = time.time()

    def _build_deck(self):
        ranks = ['A', '2', '3', '4', '5', '6', '7', '8', '9', '10', 'J', 'Q', 'K']
        self.deck = [{'rank': r, 'suit': s} for s in ('♠', '♥', '♦', '♣') for r in ranks]
        random.shuffle(self.deck)

    def _draw(self):
        if not self.deck:
            self._build_deck()
        return self.deck.pop()

    @staticmethod
    def _card_value(c):
        r = c['rank']
        if r == 'A':
            return 11
        if r in ('K', 'Q', 'J', '10'):
            return 10
        return int(r)

    @classmethod
    def _hand_value(cls, hand):
        total = sum(cls._card_value(c) for c in hand)
        aces = sum(1 for c in hand if c['rank'] == 'A')
        while total > 21 and aces > 0:
            total -= 10
            aces -= 1
        return total

    @classmethod
    def _is_blackjack(cls, hand):
        return len(hand) == 2 and cls._hand_value(hand) == 21

    def add_subscriber(self, token):
        q = queue.Queue(maxsize=40)
        with self.lock:
            self.last_activity = time.time()
            self.subscribers.append((token, q))
            snap = self.build_state_for(token)
        q.put(snap)
        self.broadcast()
        return q

    def remove_subscriber(self, token, q):
        with self.lock:
            self.subscribers = [(t, sq) for (t, sq) in self.subscribers if sq is not q]
        self.broadcast()

    def broadcast(self):
        with self.lock:
            payloads = [(q, self.build_state_for(token)) for (token, q) in self.subscribers]
        for q, data in payloads:
            try:
                q.put_nowait(data)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(data)
                except Exception:
                    pass

    def build_state_for(self, token):
        with self.lock:
            hide_hole = self.phase == 'playing' and len(self.dealer_hand) >= 2
            dealer_cards = [
                {'hidden': True} if (hide_hole and i == 1) else c
                for i, c in enumerate(self.dealer_hand)
            ]
            dealer_score = (
                self._card_value(self.dealer_hand[0]) if hide_hole
                else (self._hand_value(self.dealer_hand) if self.dealer_hand else None)
            )
            return {
                'type': 'blackjack',
                'roomId': self.room_id,
                'phase': self.phase,
                'msg': self.msg,
                'deckLeft': len(self.deck),
                'dealer': {'cards': dealer_cards, 'score': dealer_score},
                'isPlayer': token in self.players,
                'players': [
                    {
                        'name': p['name'],
                        'bank': p['bank'],
                        'bet': p['bet'],
                        'ready': p['ready'],
                        'activeHand': p['active_hand'],
                        'isYou': t == token,
                        'isTurn': self.phase == 'playing' and t == self.turn_token,
                        'hands': [
                            {
                                'cards': h['cards'],
                                'bet': h['bet'],
                                'score': self._hand_value(h['cards']) if h['cards'] else 0,
                                'status': h['status'],
                                'result': h['result'],
                            }
                            for h in p['hands']
                        ],
                    }
                    for t, p in self.players.items()
                ],
                'spectators': sum(1 for (t, _) in self.subscribers if t not in self.players),
            }

    def join(self, token, name):
        with self.lock:
            self.last_activity = time.time()
            clean = str(name or '').strip()[:18] or f'Player {len(self.players) + 1}'
            if token in self.players:
                self.players[token]['name'] = clean
            elif len(self.players) < self.MAX_PLAYERS:
                self.players[token] = {
                    'name': clean, 'bank': 1000, 'bet': 0, 'ready': False,
                    'hands': [], 'active_hand': 0,
                }
        self.broadcast()
        return {'ok': True, 'name': clean, 'isPlayer': token in self.players}

    def _start_round_locked(self):
        if len(self.deck) < 15:
            self._build_deck()
        active_tokens = [t for t, p in self.players.items() if p['bet'] > 0]
        if not active_tokens:
            return {'ok': False, 'error': 'At least one player must place a bet'}
        for t in active_tokens:
            p = self.players[t]
            p['bank'] -= p['bet']
            p['hands'] = [{
                'cards': [self._draw(), self._draw()],
                'bet': p['bet'],
                'status': 'playing',
                'result': '',
            }]
            p['active_hand'] = 0
        for t, p in self.players.items():
            if p['bet'] == 0:
                p['hands'] = []
                p['active_hand'] = 0
        self.dealer_hand = [self._draw(), self._draw()]
        self.phase = 'playing'
        self.msg = ''

        dealer_bj = self._is_blackjack(self.dealer_hand)
        if dealer_bj:
            for t in active_tokens:
                h = self.players[t]['hands'][0]
                if self._is_blackjack(h['cards']):
                    h['status'] = 'push'
                    h['result'] = 'Push (Both BJ)'
                    self.players[t]['bank'] += h['bet']
                else:
                    h['status'] = 'lose'
                    h['result'] = 'Lose (Dealer BJ)'
            self._finish_round_locked('Dealer has blackjack!')
            return {'ok': True}

        for t in active_tokens:
            h = self.players[t]['hands'][0]
            if self._is_blackjack(h['cards']):
                h['status'] = 'blackjack'
                pay = int(h['bet'] * self.BLACKJACK_PAY)
                self.players[t]['bank'] += pay
                h['result'] = f'Blackjack! +${pay - h["bet"]}'

        self._advance_turn_locked()
        return {'ok': True}

    def _advance_turn_locked(self):
        for t, p in self.players.items():
            for idx, h in enumerate(p['hands']):
                if h['status'] == 'playing':
                    p['active_hand'] = idx
                    self.turn_token = t
                    self.msg = f"{p['name']}'s turn"
                    return
        self._dealer_play_and_settle_locked()

    def _dealer_play_and_settle_locked(self):
        any_standing = any(
            h['status'] == 'stand'
            for p in self.players.values() for h in p['hands']
        )
        if any_standing:
            while self._hand_value(self.dealer_hand) < 17:
                self.dealer_hand.append(self._draw())
        dv = self._hand_value(self.dealer_hand)
        for p in self.players.values():
            for h in p['hands']:
                if h['status'] != 'stand':
                    continue
                pv = self._hand_value(h['cards'])
                if dv > 21 or pv > dv:
                    h['status'] = 'win'
                    h['result'] = f'Win +${h["bet"]}'
                    p['bank'] += h['bet'] * 2
                elif pv == dv:
                    h['status'] = 'push'
                    h['result'] = 'Push'
                    p['bank'] += h['bet']
                else:
                    h['status'] = 'lose'
                    h['result'] = 'Lose'
        self._finish_round_locked('Dealer busts!' if (any_standing and dv > 21) else 'Round complete')

    def _finish_round_locked(self, summary):
        self.phase = 'settled'
        self.turn_token = None
        resets = []
        for p in self.players.values():
            p['ready'] = False
            if p['bank'] <= 0:
                p['bank'] = 1000
                resets.append(p['name'])
        if resets:
            summary += f' ({", ".join(resets)} reset to $1000)'
        self.msg = summary

    def action(self, token, act):
        with self.lock:
            self.last_activity = time.time()
            kind = act.get('action')
            if kind == 'leave':
                self.players.pop(token, None)
                if self.phase == 'playing' and self.turn_token == token:
                    self._advance_turn_locked()
                elif not self.players:
                    self.phase = 'betting'
                    self.dealer_hand = []
                self.broadcast()
                return {'ok': True}

            p = self.players.get(token)
            if not p:
                return {'ok': False, 'error': 'Table full (max 7 players)'}

            if self.phase == 'betting':
                if kind == 'bet':
                    amt = int(act.get('amount', 0))
                    if amt not in (10, 25, 100, 500) or p['ready'] or p['bet'] + amt > p['bank']:
                        return {'ok': False, 'error': 'Invalid bet'}
                    p['bet'] += amt
                elif kind == 'clear_bet':
                    if not p['ready']:
                        p['bet'] = 0
                elif kind in ('ready', 'sit_out'):
                    if kind == 'sit_out':
                        p['bet'] = 0
                    elif p['bet'] <= 0 or p['bet'] > p['bank']:
                        return {'ok': False, 'error': 'Place a bet first'}
                    p['ready'] = True
                    if all(pl['ready'] for pl in self.players.values()) and any(pl['bet'] > 0 for pl in self.players.values()):
                        self._start_round_locked()
                elif kind == 'deal_now':
                    res = self._start_round_locked()
                    if not res.get('ok'):
                        return res
                else:
                    return {'ok': False, 'error': 'Invalid action during betting'}
                self.broadcast()
                return {'ok': True}

            if self.phase == 'settled':
                if kind == 'new_round':
                    self.phase = 'betting'
                    self.dealer_hand = []
                    self.msg = 'Place your bet to start'
                    for pl in self.players.values():
                        pl['bet'] = 0
                        pl['ready'] = False
                        pl['hands'] = []
                        pl['active_hand'] = 0
                    self.broadcast()
                    return {'ok': True}
                return {'ok': False, 'error': 'Click New Round'}

            # playing phase
            if token != self.turn_token:
                return {'ok': False, 'error': 'Not your turn'}
            h = p['hands'][p['active_hand']]
            if kind == 'hit':
                h['cards'].append(self._draw())
                v = self._hand_value(h['cards'])
                if v > 21:
                    h['status'] = 'bust'
                    h['result'] = 'Bust'
                    self._advance_turn_locked()
                elif v == 21:
                    h['status'] = 'stand'
                    self._advance_turn_locked()
            elif kind == 'stand':
                h['status'] = 'stand'
                self._advance_turn_locked()
            elif kind == 'double':
                if len(h['cards']) != 2 or p['bank'] < h['bet']:
                    return {'ok': False, 'error': 'Cannot double'}
                p['bank'] -= h['bet']
                h['bet'] *= 2
                h['cards'].append(self._draw())
                if self._hand_value(h['cards']) > 21:
                    h['status'] = 'bust'
                    h['result'] = 'Bust'
                else:
                    h['status'] = 'stand'
                self._advance_turn_locked()
            elif kind == 'split':
                if (len(p['hands']) != 1 or len(h['cards']) != 2
                        or self._card_value(h['cards'][0]) != self._card_value(h['cards'][1])
                        or p['bank'] < h['bet']):
                    return {'ok': False, 'error': 'Cannot split'}
                p['bank'] -= h['bet']
                moved = h['cards'].pop()
                h['cards'].append(self._draw())
                p['hands'].append({
                    'cards': [moved, self._draw()],
                    'bet': h['bet'],
                    'status': 'playing',
                    'result': '',
                })
            else:
                return {'ok': False, 'error': 'Unknown action'}

        self.broadcast()
        return {'ok': True}

    def tick(self):
        with self.lock:
            if self.next_hand_at and time.time() >= self.next_hand_at:
                self._deal()
                self._event('deal')
                self.broadcast()
            elif not self.over and self.time_left() == 0:
                self.over = True
                self.msg = 'Time! New hand.'
                self.next_hand_at = time.time() + self.WIN_DISPLAY_SECONDS
                self._event('timeout')
                self.broadcast()


EMPTY_TETRIS_BOARD = ['.' * 10 for _ in range(20)]


class TetrisRoom:
    """2-player LAN Tetris room sharing a deterministic block-bag seed."""

    def __init__(self, room_id='HOME'):
        self.room_id = room_id
        self.lock = threading.RLock()
        self.players = {}          # ordered up to 2: token -> player dict
        self.subscribers = []      # list of (token, Queue)
        self.phase = 'lobby'       # 'lobby' | 'playing' | 'over'
        self.seed = random.randint(1, 2**31 - 1)
        self.match_id = 0
        self.winner = None
        self.last_activity = time.time()

    def add_subscriber(self, token):
        q = queue.Queue(maxsize=40)
        with self.lock:
            self.last_activity = time.time()
            self.subscribers.append((token, q))
            snap = self.build_state_for(token)
        q.put(snap)
        self.broadcast()
        return q

    def remove_subscriber(self, token, q):
        with self.lock:
            self.subscribers = [(t, sq) for (t, sq) in self.subscribers if sq is not q]
        self.broadcast()

    def broadcast(self):
        with self.lock:
            payloads = [(q, self.build_state_for(token)) for (token, q) in self.subscribers]
        for q, data in payloads:
            try:
                q.put_nowait(data)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(data)
                except Exception:
                    pass

    def build_state_for(self, token):
        with self.lock:
            return {
                'type': 'tetris',
                'roomId': self.room_id,
                'phase': self.phase,
                'seed': self.seed,
                'matchId': self.match_id,
                'winner': self.winner,
                'isPlayer': token in self.players,
                'players': [
                    {
                        'name': p['name'],
                        'score': p['score'],
                        'lines': p['lines'],
                        'level': p['level'],
                        'over': p['over'],
                        'wins': p['wins'],
                        'board': p['board'],
                        'isYou': t == token,
                    }
                    for t, p in self.players.items()
                ],
                'spectators': sum(1 for (t, _) in self.subscribers if t not in self.players),
            }

    def _start_match_locked(self):
        self.seed = random.randint(1, 2**31 - 1)
        self.match_id += 1
        self.phase = 'playing'
        self.winner = None
        for p in self.players.values():
            p['score'] = 0
            p['lines'] = 0
            p['level'] = 1
            p['over'] = False
            p['board'] = list(EMPTY_TETRIS_BOARD)

    def join(self, token, name):
        with self.lock:
            self.last_activity = time.time()
            clean = str(name or '').strip()[:18] or f'Player {len(self.players) + 1}'
            if token in self.players:
                self.players[token]['name'] = clean
            elif len(self.players) < 2:
                self.players[token] = {
                    'name': clean, 'score': 0, 'lines': 0, 'level': 1,
                    'over': False, 'wins': 0, 'board': list(EMPTY_TETRIS_BOARD),
                }
        self.broadcast()
        return {'ok': True, 'name': clean, 'isPlayer': token in self.players}

    def action(self, token, act):
        with self.lock:
            self.last_activity = time.time()
            kind = act.get('action')
            if kind == 'leave':
                if token in self.players:
                    del self.players[token]
                    if self.phase == 'playing' and len(self.players) < 2:
                        self.phase = 'lobby'
                        self.winner = None
                self.broadcast()
                return {'ok': True}

            p = self.players.get(token)
            if not p:
                return {'ok': False, 'error': 'Spectators cannot control the match'}

            if kind in ('start', 'rematch'):
                if len(self.players) < 2:
                    return {'ok': False, 'error': 'Need 2 players to start'}
                self._start_match_locked()
            elif kind == 'sync':
                if self.phase != 'playing':
                    return {'ok': True}
                p['score'] = max(0, int(act.get('score', 0)))
                p['lines'] = max(0, int(act.get('lines', 0)))
                p['level'] = max(1, int(act.get('level', 1)))
                board = act.get('board')
                if (isinstance(board, list) and len(board) == 20
                        and all(isinstance(r, str) and len(r) == 10 for r in board)):
                    p['board'] = board
                if act.get('over') and not p['over']:
                    p['over'] = True
                    others = [op for t, op in self.players.items() if t != token]
                    if others and not others[0]['over']:
                        self.phase = 'over'
                        self.winner = others[0]['name']
                        others[0]['wins'] += 1
                    elif all(op['over'] for op in self.players.values()):
                        self.phase = 'over'
                        best = max(self.players.values(), key=lambda x: x['score'])
                        self.winner = best['name']
                        best['wins'] += 1
            else:
                return {'ok': False, 'error': 'Unknown action'}
        self.broadcast()
        return {'ok': True}


class BlackjackRoom:
    """Up to 7-player Blackjack table sharing one 52-card deck and standard rules."""

    MAX_PLAYERS = 7
    BLACKJACK_PAY = 2.5  # 3:2 total return (bet + 1.5x bet)

    def __init__(self, room_id='HOME'):
        self.room_id = room_id
        self.lock = threading.RLock()
        self.players = {}          # ordered up to 7: token -> player dict
        self.subscribers = []      # list of (token, Queue)
        self.deck = []
        self._build_deck()
        self.phase = 'betting'     # 'betting' | 'playing' | 'settled'
        self.dealer_hand = []
        self.turn_token = None
        self.msg = 'Place your bet to start'
        self.last_activity = time.time()

    def _build_deck(self):
        ranks = ['A', '2', '3', '4', '5', '6', '7', '8', '9', '10', 'J', 'Q', 'K']
        self.deck = [{'rank': r, 'suit': s} for s in ('♠', '♥', '♦', '♣') for r in ranks]
        random.shuffle(self.deck)

    def _draw(self):
        if not self.deck:
            self._build_deck()
        return self.deck.pop()

    @staticmethod
    def _card_value(c):
        r = c['rank']
        if r == 'A':
            return 11
        if r in ('K', 'Q', 'J', '10'):
            return 10
        return int(r)

    @classmethod
    def _hand_value(cls, hand):
        total = sum(cls._card_value(c) for c in hand)
        aces = sum(1 for c in hand if c['rank'] == 'A')
        while total > 21 and aces > 0:
            total -= 10
            aces -= 1
        return total

    @classmethod
    def _is_blackjack(cls, hand):
        return len(hand) == 2 and cls._hand_value(hand) == 21

    def add_subscriber(self, token):
        q = queue.Queue(maxsize=40)
        with self.lock:
            self.last_activity = time.time()
            self.subscribers.append((token, q))
            snap = self.build_state_for(token)
        q.put(snap)
        self.broadcast()
        return q

    def remove_subscriber(self, token, q):
        with self.lock:
            self.subscribers = [(t, sq) for (t, sq) in self.subscribers if sq is not q]
        self.broadcast()

    def broadcast(self):
        with self.lock:
            payloads = [(q, self.build_state_for(token)) for (token, q) in self.subscribers]
        for q, data in payloads:
            try:
                q.put_nowait(data)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(data)
                except Exception:
                    pass

    def build_state_for(self, token):
        with self.lock:
            hide_hole = self.phase == 'playing' and len(self.dealer_hand) >= 2
            dealer_cards = [
                {'hidden': True} if (hide_hole and i == 1) else c
                for i, c in enumerate(self.dealer_hand)
            ]
            dealer_score = (
                self._card_value(self.dealer_hand[0]) if hide_hole
                else (self._hand_value(self.dealer_hand) if self.dealer_hand else None)
            )
            return {
                'type': 'blackjack',
                'roomId': self.room_id,
                'phase': self.phase,
                'msg': self.msg,
                'deckLeft': len(self.deck),
                'dealer': {'cards': dealer_cards, 'score': dealer_score},
                'isPlayer': token in self.players,
                'players': [
                    {
                        'name': p['name'],
                        'bank': p['bank'],
                        'bet': p['bet'],
                        'ready': p['ready'],
                        'activeHand': p['active_hand'],
                        'isYou': t == token,
                        'isTurn': self.phase == 'playing' and t == self.turn_token,
                        'hands': [
                            {
                                'cards': h['cards'],
                                'bet': h['bet'],
                                'score': self._hand_value(h['cards']) if h['cards'] else 0,
                                'status': h['status'],
                                'result': h['result'],
                            }
                            for h in p['hands']
                        ],
                    }
                    for t, p in self.players.items()
                ],
                'spectators': sum(1 for (t, _) in self.subscribers if t not in self.players),
            }

    def join(self, token, name):
        with self.lock:
            self.last_activity = time.time()
            clean = str(name or '').strip()[:18] or f'Player {len(self.players) + 1}'
            if token in self.players:
                self.players[token]['name'] = clean
            elif len(self.players) < self.MAX_PLAYERS:
                self.players[token] = {
                    'name': clean, 'bank': 1000, 'bet': 0, 'ready': False,
                    'hands': [], 'active_hand': 0,
                }
        self.broadcast()
        return {'ok': True, 'name': clean, 'isPlayer': token in self.players}

    def _start_round_locked(self):
        if len(self.deck) < 15:
            self._build_deck()
        active_tokens = [t for t, p in self.players.items() if p['bet'] > 0]
        if not active_tokens:
            return {'ok': False, 'error': 'At least one player must place a bet'}
        for t in active_tokens:
            p = self.players[t]
            p['bank'] -= p['bet']
            p['hands'] = [{
                'cards': [self._draw(), self._draw()],
                'bet': p['bet'],
                'status': 'playing',
                'result': '',
            }]
            p['active_hand'] = 0
        for t, p in self.players.items():
            if p['bet'] == 0:
                p['hands'] = []
                p['active_hand'] = 0
        self.dealer_hand = [self._draw(), self._draw()]
        self.phase = 'playing'
        self.msg = ''

        dealer_bj = self._is_blackjack(self.dealer_hand)
        if dealer_bj:
            for t in active_tokens:
                h = self.players[t]['hands'][0]
                if self._is_blackjack(h['cards']):
                    h['status'] = 'push'
                    h['result'] = 'Push (Both BJ)'
                    self.players[t]['bank'] += h['bet']
                else:
                    h['status'] = 'lose'
                    h['result'] = 'Lose (Dealer BJ)'
            self._finish_round_locked('Dealer has blackjack!')
            return {'ok': True}

        for t in active_tokens:
            h = self.players[t]['hands'][0]
            if self._is_blackjack(h['cards']):
                h['status'] = 'blackjack'
                pay = int(h['bet'] * self.BLACKJACK_PAY)
                self.players[t]['bank'] += pay
                h['result'] = f'Blackjack! +${pay - h["bet"]}'

        self._advance_turn_locked()
        return {'ok': True}

    def _advance_turn_locked(self):
        for t, p in self.players.items():
            for idx, h in enumerate(p['hands']):
                if h['status'] == 'playing':
                    p['active_hand'] = idx
                    self.turn_token = t
                    self.msg = f"{p['name']}'s turn"
                    return
        self._dealer_play_and_settle_locked()

    def _dealer_play_and_settle_locked(self):
        any_standing = any(
            h['status'] == 'stand'
            for p in self.players.values() for h in p['hands']
        )
        if any_standing:
            while self._hand_value(self.dealer_hand) < 17:
                self.dealer_hand.append(self._draw())
        dv = self._hand_value(self.dealer_hand)
        for p in self.players.values():
            for h in p['hands']:
                if h['status'] != 'stand':
                    continue
                pv = self._hand_value(h['cards'])
                if dv > 21 or pv > dv:
                    h['status'] = 'win'
                    h['result'] = f'Win +${h["bet"]}'
                    p['bank'] += h['bet'] * 2
                elif pv == dv:
                    h['status'] = 'push'
                    h['result'] = 'Push'
                    p['bank'] += h['bet']
                else:
                    h['status'] = 'lose'
                    h['result'] = 'Lose'
        self._finish_round_locked('Dealer busts!' if (any_standing and dv > 21) else 'Round complete')

    def _finish_round_locked(self, summary):
        self.phase = 'settled'
        self.turn_token = None
        resets = []
        for p in self.players.values():
            p['ready'] = False
            if p['bank'] <= 0:
                p['bank'] = 1000
                resets.append(p['name'])
        if resets:
            summary += f' ({", ".join(resets)} reset to $1000)'
        self.msg = summary

    def action(self, token, act):
        with self.lock:
            self.last_activity = time.time()
            kind = act.get('action')
            if kind == 'leave':
                self.players.pop(token, None)
                if self.phase == 'playing' and self.turn_token == token:
                    self._advance_turn_locked()
                elif not self.players:
                    self.phase = 'betting'
                    self.dealer_hand = []
                self.broadcast()
                return {'ok': True}

            p = self.players.get(token)
            if not p:
                return {'ok': False, 'error': 'Table full (max 7 players)'}

            if self.phase == 'betting':
                if kind == 'bet':
                    amt = int(act.get('amount', 0))
                    if amt not in (10, 25, 100, 500) or p['ready'] or p['bet'] + amt > p['bank']:
                        return {'ok': False, 'error': 'Invalid bet'}
                    p['bet'] += amt
                elif kind == 'clear_bet':
                    if not p['ready']:
                        p['bet'] = 0
                elif kind in ('ready', 'sit_out'):
                    if kind == 'sit_out':
                        p['bet'] = 0
                    elif p['bet'] <= 0 or p['bet'] > p['bank']:
                        return {'ok': False, 'error': 'Place a bet first'}
                    p['ready'] = True
                    if all(pl['ready'] for pl in self.players.values()) and any(pl['bet'] > 0 for pl in self.players.values()):
                        self._start_round_locked()
                elif kind == 'deal_now':
                    res = self._start_round_locked()
                    if not res.get('ok'):
                        return res
                else:
                    return {'ok': False, 'error': 'Invalid action during betting'}
                self.broadcast()
                return {'ok': True}

            if self.phase == 'settled':
                if kind == 'new_round':
                    self.phase = 'betting'
                    self.dealer_hand = []
                    self.msg = 'Place your bet to start'
                    for pl in self.players.values():
                        pl['bet'] = 0
                        pl['ready'] = False
                        pl['hands'] = []
                        pl['active_hand'] = 0
                    self.broadcast()
                    return {'ok': True}
                return {'ok': False, 'error': 'Click New Round'}

            # playing phase
            if token != self.turn_token:
                return {'ok': False, 'error': 'Not your turn'}
            h = p['hands'][p['active_hand']]
            if kind == 'hit':
                h['cards'].append(self._draw())
                v = self._hand_value(h['cards'])
                if v > 21:
                    h['status'] = 'bust'
                    h['result'] = 'Bust'
                    self._advance_turn_locked()
                elif v == 21:
                    h['status'] = 'stand'
                    self._advance_turn_locked()
            elif kind == 'stand':
                h['status'] = 'stand'
                self._advance_turn_locked()
            elif kind == 'double':
                if len(h['cards']) != 2 or p['bank'] < h['bet']:
                    return {'ok': False, 'error': 'Cannot double'}
                p['bank'] -= h['bet']
                h['bet'] *= 2
                h['cards'].append(self._draw())
                if self._hand_value(h['cards']) > 21:
                    h['status'] = 'bust'
                    h['result'] = 'Bust'
                else:
                    h['status'] = 'stand'
                self._advance_turn_locked()
            elif kind == 'split':
                if (len(p['hands']) != 1 or len(h['cards']) != 2
                        or self._card_value(h['cards'][0]) != self._card_value(h['cards'][1])
                        or p['bank'] < h['bet']):
                    return {'ok': False, 'error': 'Cannot split'}
                p['bank'] -= h['bet']
                moved = h['cards'].pop()
                h['cards'].append(self._draw())
                p['hands'].append({
                    'cards': [moved, self._draw()],
                    'bet': h['bet'],
                    'status': 'playing',
                    'result': '',
                })
            else:
                return {'ok': False, 'error': 'Unknown action'}

        self.broadcast()
        return {'ok': True}


def mk_deck():
    return [{'s': s, 'r': r} for s in ('♠', '♥', '♦', '♣') for r in range(1, 14)]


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
    """Evaluate infix tokens exactly (Fraction), so 8/(3-8/3) is exactly 24. None if invalid."""
    prec = {'+': 1, '-': 1, '*': 2, '/': 2}
    out, ops = [], []
    expect_value = True
    for t in (str(x) for x in tk):
        if t == '(':
            if not expect_value:
                return None
            ops.append(t)
        elif t == ')':
            if expect_value:
                return None
            while ops and ops[-1] != '(':
                out.append(ops.pop())
            if not ops:
                return None
            ops.pop()
        elif t in prec:
            if expect_value:
                return None
            while ops and ops[-1] != '(' and prec[ops[-1]] >= prec[t]:
                out.append(ops.pop())
            ops.append(t)
            expect_value = True
            continue
        elif t.isdigit():
            if not expect_value:
                return None
            out.append(Fraction(int(t)))
        else:
            return None
        expect_value = t == '('
    if expect_value or '(' in ops:
        return None
    out.extend(reversed(ops))
    st = []
    for t in out:
        if isinstance(t, Fraction):
            st.append(t)
            continue
        b, a = st.pop(), st.pop()
        if t == '/' and b == 0:
            return None
        st.append(a + b if t == '+' else a - b if t == '-' else a * b if t == '*' else a / b)
    return st[0] if len(st) == 1 else None


def fmt(n):
    n = Fraction(n)
    return str(n.numerator) if n.denominator == 1 else f'{n.numerator}/{n.denominator}'


def get_room(room_id):
    rid = ((room_id or 'HOME').strip().upper())[:16] or 'HOME'
    with ROOMS_LOCK:
        if rid not in ROOMS:
            if len(ROOMS) >= 32:
                # Prevent unbounded room creation spam
                return next(iter(ROOMS.values()))
            ROOMS[rid] = GameRoom(rid)
        return ROOMS[rid]


def get_twentyfour_room(room_id):
    rid = ((room_id or 'HOME').strip().upper())[:16] or 'HOME'
    with ROOMS_LOCK:
        if rid not in TWENTYFOUR_ROOMS:
            TWENTYFOUR_ROOMS[rid] = TwentyFourRoom(rid)
        return TWENTYFOUR_ROOMS[rid]


def get_tetris_room(room_id):
    rid = ((room_id or 'HOME').strip().upper())[:16] or 'HOME'
    with ROOMS_LOCK:
        if rid not in TETRIS_ROOMS:
            TETRIS_ROOMS[rid] = TetrisRoom(rid)
        return TETRIS_ROOMS[rid]


def get_blackjack_room(room_id):
    rid = ((room_id or 'HOME').strip().upper())[:16] or 'HOME'
    with ROOMS_LOCK:
        if rid not in BLACKJACK_ROOMS:
            BLACKJACK_ROOMS[rid] = BlackjackRoom(rid)
        return BLACKJACK_ROOMS[rid]


def list_rooms():
    """Snapshot of active tables for the hub page (id, phase, players, spectators)."""
    now = time.time()
    with ROOMS_LOCK:
        rooms = list(ROOMS.values())
    out = []
    for room in rooms:
        with room.lock:
            humans = [
                {'name': st['name'], 'connected': st['connected']}
                for st in room.seats if st['playerToken'] is not None
            ]
            spectators = sum(1 for (t, _) in room.subscribers if t not in room.players)
            out.append({
                'id': room.room_id,
                'phase': room.phase,
                'roundNumber': room.round_number,
                'players': humans,
                'spectators': spectators,
                'lastActivity': room.last_activity,
                'idle': (now - room.last_activity) > IDLE_ROOM_SEC,
            })
    out.sort(key=lambda r: (r['id'] != 'HOME', -r['lastActivity']))
    return out


def hub_seats():
    """Who is sitting at each hub table, for the card_hub.html seat chips."""
    out = {'pdk': {'players': [], 'spectators': 0},
           'tlj': {'players': [], 'spectators': 0},
           '24': {'players': [], 'spectators': 0},
           'gd': {'players': [], 'spectators': 0}}
    with ROOMS_LOCK:
        rooms = list(ROOMS.values())
    for room in rooms:
        with room.lock:
            humans = [
                {'name': st['name'], 'connected': st['connected']}
                for st in room.seats if st['playerToken'] is not None
            ]
            spectators = sum(1 for (t, _) in room.subscribers if t not in room.players)
        entry = out['pdk']
        entry['players'].extend(humans)
        entry['spectators'] += spectators
    with ROOMS_LOCK:
        trooms = list(TWENTYFOUR_ROOMS.values())
    for room in trooms:
        with room.lock:
            players = [{'name': p['name'], 'connected': True} for p in room.players.values()]
            spectators = sum(1 for (t, _) in room.subscribers if t not in room.players)
        entry = out['24']
        entry['players'].extend(players)
        entry['spectators'] += spectators
    return out


def prune_idle_rooms():
    """Drop rooms with no activity and no subscribers so the hub stays tidy."""
    now = time.time()
    with ROOMS_LOCK:
        stale = [rid for rid, r in ROOMS.items()
                 if rid != 'HOME' and (now - r.last_activity) > IDLE_ROOM_SEC and not r.subscribers]
        for rid in stale:
            del ROOMS[rid]
    return len(stale)


class PdkHttpHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def setup(self):
        super().setup()
        # Defend against Slowloris / stalled idle TCP sockets
        self.connection.settimeout(20.0)

    def log_message(self, fmt, *args):
        pass

    def _client_ip(self):
        peer_ip = self.client_address[0]
        if SECURITY and SECURITY.trust_proxy and peer_ip in ('127.0.0.1', '::1'):
            cf_ip = self.headers.get('CF-Connecting-IP')
            if cf_ip:
                return cf_ip.strip()
            xff = self.headers.get('X-Forwarded-For')
            if xff:
                return xff.split(',')[0].strip()
        return peer_ip

    def _add_security_headers(self):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cross-Origin-Opener-Policy', 'same-origin')
        self.send_header(
            'Content-Security-Policy',
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'",
        )

    def _get_session_cookie(self):
        raw_cookie = self.headers.get('Cookie')
        if not raw_cookie:
            return None
        c = SimpleCookie()
        try:
            c.load(raw_cookie)
        except Exception:
            return None
        morsel = c.get(SESSION_COOKIE_NAME)
        return morsel.value if morsel else None

    def _is_authed(self):
        if not SECURITY or not SECURITY.enabled:
            return True
        return SECURITY.is_authenticated(self._get_session_cookie())

    def _send_json(self, obj, status=HTTPStatus.OK, extra_headers=None):
        raw = json.dumps(obj).encode('utf-8')
        self.send_response(status)
        self._add_security_headers()
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, html_str, status=HTTPStatus.OK):
        data = html_str.encode('utf-8')
        self.send_response(status)
        self._add_security_headers()
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location):
        self.send_response(HTTPStatus.FOUND)
        self._add_security_headers()
        self.send_header('Location', location)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _serve_file(self, filename, content_type='text/html; charset=utf-8'):
        full = os.path.join(ROOT_DIR, filename)
        if not os.path.isfile(full):
            self.send_error(HTTPStatus.NOT_FOUND, 'File not found')
            return
        with open(full, 'rb') as f:
            data = f.read()
        self.send_response(HTTPStatus.OK)
        self._add_security_headers()
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        self.wfile.write(data)

    def _proxy_status(self):
        """Forward GET /status to the upstream LLM server (same-origin for the browser)."""
        try:
            req = urllib.request.Request(STATUS_UPSTREAM, headers={'User-Agent': 'lan-server-status-proxy'})
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read()
                self.send_response(resp.status)
                self._add_security_headers()
                self.send_header('Content-Type', resp.headers.get('Content-Type', 'application/json') + '; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)
        except urllib.error.HTTPError as e:
            self._send_json({'ok': False, 'error': f'Upstream returned HTTP {e.code}'}, HTTPStatus.BAD_GATEWAY)
        except Exception as e:
            self._send_json({'ok': False, 'error': f'Upstream unreachable: {e}'}, HTTPStatus.BAD_GATEWAY)

    def _read_json_body(self):
        client_ip = self._client_ip()
        ua = self.headers.get('User-Agent', '-')
        try:
            length = int(self.headers.get('Content-Length', '0') or '0')
        except ValueError:
            return None, ('Invalid Content-Length', HTTPStatus.BAD_REQUEST)
        if length < 0 or length > MAX_BODY_BYTES:
            if AUDIT_LOG:
                AUDIT_LOG.record('PAYLOAD_TOO_LARGE', ip=client_ip, user_agent=ua, length=length, path=self.path)
            return None, ('Payload too large', HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        # Basic CSRF check via Fetch Metadata header supported by all modern browsers
        if self.headers.get('Sec-Fetch-Site') == 'cross-site':
            if AUDIT_LOG:
                AUDIT_LOG.record('CSRF_CROSS_SITE_BLOCKED', ip=client_ip, user_agent=ua, path=self.path)
            return None, ('Cross-site POST blocked', HTTPStatus.FORBIDDEN)
        raw = self.rfile.read(length) if length > 0 else b'{}'
        try:
            body = json.loads(raw.decode('utf-8'))
            if not isinstance(body, dict):
                return None, ('JSON body must be an object', HTTPStatus.BAD_REQUEST)
            return body, None
        except Exception:
            return None, ('Invalid JSON', HTTPStatus.BAD_REQUEST)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        client_ip = self._client_ip()
        ua = self.headers.get('User-Agent', '-')

        if path == '/login':
            if self._is_authed():
                self._redirect('/')
                return
            self._send_html(LOGIN_PAGE_HTML)
            return

        # Enforce password gate on all pages & APIs
        if not self._is_authed():
            known_paths = (
                '/', '/index.html', '/card_hub.html', '/hub', '/hub.html',
                '/run_fast_card_game.html', '/tuolaji.html', '/twentyfour.html',
                '/guandan.html', '/guandan2.html', '/blackjack.html', '/tetris.html', '/status.html',
                '/status', '/favicon.ico',
            )
            if not path.startswith('/api/') and path not in known_paths and AUDIT_LOG:
                AUDIT_LOG.record('SCANNER_PROBE', ip=client_ip, user_agent=ua, method='GET', path=path)
            if path.startswith('/api/'):
                self._send_json({'ok': False, 'authRequired': True, 'error': 'Authentication required'}, HTTPStatus.UNAUTHORIZED)
            else:
                next_q = quote(self.path, safe='/?=&')
                self._redirect(f'/login?next={next_q}')
            return

        if path in ('/', '/index.html', '/card_hub.html', '/hub', '/hub.html'):
            self._serve_file('index.html')
            return
        if path == '/run_fast_card_game.html':
            self._serve_file('run_fast_card_game.html')
            return
        if path == '/tuolaji.html':
            self._serve_file('tuolaji.html')
            return
        if path == '/twentyfour.html':
            self._serve_file('twentyfour.html')
            return
        if path == '/guandan.html':
            self._serve_file('guandan.html')
            return
        if path == '/guandan2.html':
            self._serve_file('guandan2.html')
            return
        if path == '/twentyfour':
            self._redirect('/twentyfour.html')
            return
        if path == '/blackjack.html':
            self._serve_file('blackjack.html')
            return
        if path == '/tetris.html':
            self._serve_file('tetris.html')
            return
        if path == '/status.html':
            self._serve_file('status.html')
            return
        if path == '/status':
            self._proxy_status()
            return
        if path == '/api/rooms':
            prune_idle_rooms()
            self._send_json({'ok': True, 'rooms': list_rooms()})
            return
        if path == '/api/hub/seats':
            self._send_json({'ok': True, **hub_seats()})
            return
        if path == '/api/twentyfour/state':
            qs = parse_qs(parsed.query)
            token = (qs.get('token', [''])[0] or '').strip()[:64]
            room_id = (qs.get('room', ['HOME'])[0] or 'HOME').strip()
            room = get_twentyfour_room(room_id)
            self._send_json({'ok': True, 'state': room.build_state_for(token)})
            return
        if path == '/api/tetris/state':
            qs = parse_qs(parsed.query)
            token = (qs.get('token', [''])[0] or '').strip()[:64]
            room_id = (qs.get('room', ['HOME'])[0] or 'HOME').strip()
            room = get_tetris_room(room_id)
            self._send_json({'ok': True, 'state': room.build_state_for(token)})
            return
        if path == '/api/blackjack/state':
            qs = parse_qs(parsed.query)
            token = (qs.get('token', [''])[0] or '').strip()[:64]
            room_id = (qs.get('room', ['HOME'])[0] or 'HOME').strip()
            room = get_blackjack_room(room_id)
            self._send_json({'ok': True, 'state': room.build_state_for(token)})
            return
        if path in ('/api/twentyfour/events', '/api/tetris/events', '/api/blackjack/events'):
            qs = parse_qs(parsed.query)
            token = (qs.get('token', [''])[0] or '').strip()[:64]
            room_id = (qs.get('room', ['HOME'])[0] or 'HOME').strip()
            if not token:
                self.send_error(HTTPStatus.BAD_REQUEST, 'Missing token')
                return
            if SECURITY and not SECURITY.try_acquire_sse(client_ip):
                self._send_json({'ok': False, 'error': 'Too many concurrent streams'}, HTTPStatus.TOO_MANY_REQUESTS)
                return
            self.connection.settimeout(None)
            room = (get_twentyfour_room(room_id) if path == '/api/twentyfour/events'
                    else get_tetris_room(room_id) if path == '/api/tetris/events'
                    else get_blackjack_room(room_id))
            self.send_response(HTTPStatus.OK)
            self._add_security_headers()
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'keep-alive')
            self.send_header('X-Accel-Buffering', 'no')
            self.end_headers()
            sub_q = room.add_subscriber(token)
            try:
                while True:
                    try:
                        state = sub_q.get(timeout=15.0)
                        payload = f"data: {json.dumps(state)}\n\n".encode('utf-8')
                        self.wfile.write(payload)
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                room.remove_subscriber(token, sub_q)
                if SECURITY:
                    SECURITY.release_sse(client_ip)
            return
        if path == '/api/info':
            self._send_json({
                'ok': True,
                'lanUrls': LAN_URLS,
                'authEnabled': bool(SECURITY and SECURITY.enabled),
            })
            return
        if path == '/api/events':
            qs = parse_qs(parsed.query)
            token = (qs.get('token', [''])[0] or '').strip()[:64]
            room_id = (qs.get('room', ['HOME'])[0] or 'HOME').strip()
            if not token:
                self.send_error(HTTPStatus.BAD_REQUEST, 'Missing token')
                return
            if SECURITY and not SECURITY.try_acquire_sse(client_ip):
                if AUDIT_LOG:
                    AUDIT_LOG.record('SSE_LIMIT_EXCEEDED', ip=client_ip, user_agent=ua)
                self._send_json({'ok': False, 'error': 'Too many concurrent streams'}, HTTPStatus.TOO_MANY_REQUESTS)
                return

            # Long-lived authenticated stream: clear short handshake socket timeout
            self.connection.settimeout(None)
            room = get_room(room_id)
            self.send_response(HTTPStatus.OK)
            self._add_security_headers()
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'keep-alive')
            self.send_header('X-Accel-Buffering', 'no')
            self.end_headers()

            sub_q = room.add_subscriber(token)
            try:
                while True:
                    try:
                        state = sub_q.get(timeout=15.0)
                        state['authEnabled'] = bool(SECURITY and SECURITY.enabled)
                        payload = f"data: {json.dumps(state)}\n\n".encode('utf-8')
                        self.wfile.write(payload)
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                room.remove_subscriber(token, sub_q)
                if SECURITY:
                    SECURITY.release_sse(client_ip)
            return

        if AUDIT_LOG and path != '/favicon.ico':
            AUDIT_LOG.record('UNKNOWN_PATH_AUTHED', ip=client_ip, user_agent=ua, method='GET', path=path)
        self.send_error(HTTPStatus.NOT_FOUND, 'Not found')

    def do_POST(self):
        parsed = urlparse(self.path)
        client_ip = self._client_ip()
        ua = self.headers.get('User-Agent', '-')

        if parsed.path == '/api/login':
            body, err = self._read_json_body()
            if err:
                self._send_json({'ok': False, 'error': err[0]}, err[1])
                return
            ok, msg, retry_after = SECURITY.verify_password(
                client_ip, str(body.get('password', '')), user_agent=ua
            )
            if not ok:
                status = HTTPStatus.TOO_MANY_REQUESTS if retry_after > 0 else HTTPStatus.UNAUTHORIZED
                headers = {'Retry-After': str(retry_after)} if retry_after > 0 else None
                self._send_json({'ok': False, 'error': msg}, status, extra_headers=headers)
                return

            sid = SECURITY.create_session()
            is_https = (self.headers.get('X-Forwarded-Proto', '').lower() == 'https')
            cookie = (
                f"{SESSION_COOKIE_NAME}={sid}; HttpOnly; SameSite=Strict; Path=/; "
                f"Max-Age={SESSION_TTL_SEC}" + ("; Secure" if is_https else "")
            )
            self._send_json({'ok': True}, HTTPStatus.OK, extra_headers={'Set-Cookie': cookie})
            return

        if parsed.path == '/api/logout':
            sid = self._get_session_cookie()
            if SECURITY:
                SECURITY.revoke_session(sid)
            if AUDIT_LOG:
                AUDIT_LOG.record('LOGOUT', ip=client_ip, user_agent=ua, session_prefix=(sid or '')[:8] or 'none')
            clear_cookie = f"{SESSION_COOKIE_NAME}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
            self._send_json({'ok': True}, HTTPStatus.OK, extra_headers={'Set-Cookie': clear_cookie})
            return

        if parsed.path not in ('/api/action', '/api/twentyfour/action', '/api/tetris/action', '/api/blackjack/action'):
            if AUDIT_LOG:
                AUDIT_LOG.record('SCANNER_PROBE', ip=client_ip, user_agent=ua, method='POST', path=parsed.path)
            self.send_error(HTTPStatus.NOT_FOUND, 'Not found')
            return

        if not self._is_authed():
            if AUDIT_LOG:
                AUDIT_LOG.record('UNAUTH_API_POST', ip=client_ip, user_agent=ua, path=parsed.path)
            self._send_json({'ok': False, 'authRequired': True, 'error': 'Authentication required'}, HTTPStatus.UNAUTHORIZED)
            return

        if SECURITY and not SECURITY.check_api_rate_limit(client_ip):
            if AUDIT_LOG:
                AUDIT_LOG.record('API_RATE_LIMIT_EXCEEDED', ip=client_ip, user_agent=ua)
            self._send_json({'ok': False, 'error': 'Rate limit exceeded — slow down'}, HTTPStatus.TOO_MANY_REQUESTS)
            return

        body, err = self._read_json_body()
        if err:
            self._send_json({'ok': False, 'error': err[0]}, err[1])
            return

        if parsed.path in ('/api/twentyfour/action', '/api/tetris/action', '/api/blackjack/action'):
            token = str(body.get('token') or '').strip()[:64]
            if not token:
                self._send_json({'ok': False, 'error': 'Missing player token'}, HTTPStatus.BAD_REQUEST)
                return
            room_id = str(body.get('room', 'HOME'))
            room = (get_twentyfour_room(room_id) if parsed.path == '/api/twentyfour/action'
                    else get_tetris_room(room_id) if parsed.path == '/api/tetris/action'
                    else get_blackjack_room(room_id))
            if body.get('action') == 'join':
                res = room.join(token, str(body.get('name', '')))
            else:
                res = room.action(token, body)
            self._send_json(res)
            return

        action = body.get('action')
        token = str(body.get('token') or '').strip()[:64]
        room = get_room(str(body.get('room', 'HOME')))

        if not token:
            self._send_json({'ok': False, 'error': 'Missing player token'}, HTTPStatus.BAD_REQUEST)
            return

        try:
            if action == 'join':
                res = room.join_player(token, str(body.get('name', '')), spectate=bool(body.get('spectate', False)))
            elif action == 'take_seat':
                res = room.take_seat(token, int(body.get('seat', -1)))
            elif action == 'leave_seat':
                res = room.leave_seat(token)
            elif action == 'set_seat_mode':
                res = room.set_seat_mode(int(body.get('seat', -1)), str(body.get('mode', 'open')))
            elif action == 'fill_ai':
                res = room.set_fill_ai(bool(body.get('enabled', True)))
            elif action == 'kick_seat':
                res = room.kick_seat(int(body.get('seat', -1)), by_token=token)
            elif action == 'start_game':
                res = room.start_game(reset_scores=bool(body.get('resetScores', False)))
            elif action == 'play':
                raw_ids = body.get('cardIds', [])
                if not isinstance(raw_ids, list) or len(raw_ids) > 27:
                    res = {'ok': False, 'error': 'Invalid card selection'}
                else:
                    res = room.handle_play(token, [int(x) for x in raw_ids])
            elif action == 'pass':
                res = room.handle_pass(token)
            elif action == 'next_round':
                res = room.next_round()
            elif action == 'return_lobby':
                res = room.return_to_lobby()
            elif action == 'chat':
                res = room.post_chat(token, str(body.get('text', '')))
            else:
                res = {'ok': False, 'error': f'Unknown action: {action}'}
        except (ValueError, TypeError):
            res = {'ok': False, 'error': 'Malformed action parameters'}

        self._send_json(res)


MEMORABLE_WORDS = (
    "acorn", "admiral", "almond", "alpine", "amber", "anchor", "angel", "anvil", "apple", "apricot",
    "arcade", "archer", "arctic", "armor", "arrow", "aspen", "atlas", "autumn", "avalon", "avocado",
    "badger", "bamboo", "banjo", "banner", "Banyan".lower(), "barley", "barrel", "basil", "beacon", "beaver",
    "velvet", "berry", "birch", "bison", "blossom", "bluejay", "bonfire", "boulder", "breeze", "bridge",
    "bronze", "brook", "buckle", "button", "cabin", "cactus", "camel", "camera", "canary", "candle",
    "canyon", "captain", "caravan", "carbon", "carpet", "carrot", "castle", "cedar", "cello", "chalet",
    "cherry", "chestnut", "chime", "cider", "cinnamon", "citadel", "citrus", "cliff", "clover", "cobalt",
    "coconut", "comet", "compass", "condor", "copper", "coral", "cosmos", "cotton", "cougar", "cradle",
    "crane", "crater", "cricket", "crimson", "crystal", "cypress", "dagger", "dahlia", "daisy", "dancer",
    "dawn", "delta", "desert", "diamond", "dolphin", "domino", "dragon", "drift", "drum", "dune",
    "eagle", "eclipse", "elm", "ember", "emerald", "empire", "engine", "enigma", "falcon", "feather",
    "fennel", "fern", "fiddle", "fiesta", "finch", "fjord", "flame", "flint", "flora", "flute",
    "forest", "forge", "fossil", "fountain", "fox", "frost", "galaxy", "galleon", "garden", "garnet",
    "gazelle", "geyser", "ginger", "glacier", "glider", "globe", "golden", "granite", "grove", "guitar",
    "halcyon", "hammer", "harbor", "harmony", "harvest", "hawk", "hazel", "hearth", "heather", "helmet",
    "heron", "hibiscus", "hickory", "horizon", "hornet", "hunter", "husky", "iceberg", "igloo", "indigo",
    "island", "ivory", "jacket", "jade", "jaguar", "jasmine", "jasper", "jester", "jewel", "journal",
    "jungle", "juniper", "kayak", "kernel", "kettle", "kimono", "kingdom", "kitten", "knight", "koala",
    "lagoon", "lantern", "larch", "laser", "laurel", "lavender", "legend", "lemon", "leopard", "liberty",
    "lilac", "linden", "lion", "lizard", "locket", "locust", "lotus", "lumber", "lunar", "lynx",
    "magnet", "magnolia", "magpie", "mahogany", "mallet", "mammoth", "mango", "manor", "mantis", "maple",
    "marble", "marigold", "mariner", "market", "marlin", "meadow", "melody", "mercury", "meteor", "midday",
    "mimosa", "mineral", "mint", "mirage", "mirror", "monarch", "monsoon", "moon", "morning", "mosaic",
    "mountain", "muffin", "mulberry", "mustang", "mystic", "nebula", "nectar", "needle", "neptune", "nickel",
    "nimbus", "noble", "nomad", "nutmeg", "oasis", "obsidian", "ocean", "octave", "olive", "omega",
    "onyx", "opal", "orange", "orbit", "orchid", "oriole", "osprey", "otter", "outpost", "owl",
    "oyster", "paddle", "pagoda", "palace", "palm", "panda", "panther", "papaya", "parade", "parcel",
    "parrot", "parsley", "pebble", "pecan", "pelican", "pendant", "penguin", "peony", "pepper", "phoenix",
    "piano", "picnic", "pillar", "pilot", "pine", "pioneer", "pirate", "planet", "platinum", "plaza",
    "plum", "pocket", "polar", "ponder", "poplar", "poppy", "portal", "prairie", "prism", "pumpkin",
    "puzzle", "pyramid", "python", "quartz", "quiver", "rabbit", "raccoon", "radar", "radish", "rainbow",
    "ranger", "RAPTOR".lower(), "raven", "redwood", "reef", "ribbon", "ridge", "ripple", "river", "robin",
    "rocket", "rose", "rosemary", "ruby", "saddle", "saffron", "sailor", "salmon", "sandal", "sapphire",
    "saturn", "savanna", "scarlet", "scepter", "scholar", "scooter", "scroll", "seagull", "seasons", "sequoia",
    "serpent", "shadow", "shamrock", "shield", "shimmer", "sierra", "silver", "skylark", "slate", "snowdrop",
    "solstice", "sonata", "sparrow", "spectrum", "sphinx", "spider", "spiral", "spruce", "squirrel", "starlight",
    "summit", "sundial", "sunflower", "sunrise", "sunset", "swallow", "sycamore", "tableau", "talisman", "tangerine",
    "tapestry", "teapot", "temple", "terrace", "thistle", "thunder", "ticket", "tiger", "timber", "topaz",
    "torch", "tornado", "toucan", "tower", "treasure", "trident", "truffle", "trumpet", "tulip", "tundra",
    "tunnel", "turtle", "twilight", "umbrella", "unicorn", "valley", "vanilla", "vector", "venture", "verbena",
    "vessel", "viaduct", "violet", "violin", "voyage", "walnut", "walrus", "wander", "warrior", "waterfall",
    "whisper", "willow", "windmill", "winter", "wisteria", "wizard", "wolf", "wonder", "zenith", "zephyr",
)


def generate_memorable_passphrase(num_words=5):
    """
    Generates a memorable Diceware-style passphrase using Python's CSPRNG (`secrets`).
    5 words from ~420 everyday words + 3 digits yields ~53.4 bits of cryptographic entropy
    (trillions of combinations; practically unbreakable under PBKDF2 + 5-try IP lockout).
    """
    words = [secrets.choice(MEMORABLE_WORDS) for _ in range(num_words)]
    digits = secrets.randbelow(900) + 100
    return "-".join(words) + f"-{digits}"


class ThreadedPdkServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    parser = argparse.ArgumentParser(description='Pao De Kuai Multiplayer Server (LAN & Password-Protected Web)')
    parser.add_argument('--port', type=int, default=int(os.environ.get('PORT', '8765')), help='TCP port (default: 8765)')
    parser.add_argument('--host', default='0.0.0.0', help='Bind address (default: 0.0.0.0)')
    parser.add_argument('--password', default=os.environ.get('PDK_PASSWORD'), help='Runtime override password (or set PDK_PASSWORD)')
    parser.add_argument('--set-password', action='store_true', help='Interactively hash and store a new password into .pdk_auth.json and exit')
    parser.add_argument('--no-auth', action='store_true', help='Disable password login page (trusted Home LAN only)')
    parser.add_argument('--trust-proxy', action='store_true', help='Trust X-Forwarded-For / CF-Connecting-IP from localhost reverse proxy')
    parser.add_argument('--audit-log', default=DEFAULT_AUDIT_LOG_PATH, help='Path to rotating security audit log file')
    args = parser.parse_args()

    if args.set_password:
        pw = getpass.getpass('Enter new table password to hash into .pdk_auth.json: ').strip()
        if not pw:
            raise SystemExit('Aborted: password cannot be empty.')
        rec = save_hashed_password_file(pw)
        print(f"Saved salted PBKDF2-HMAC-SHA256 hash ({rec['iterations']} iterations) to {AUTH_FILE_PATH}")
        return

    global AUDIT_LOG, SECURITY, LAN_URLS
    AUDIT_LOG = SecurityAuditLogger(args.audit_log)

    def twentyfour_tick_loop():
        while True:
            with ROOMS_LOCK:
                rooms = list(TWENTYFOUR_ROOMS.values())
            for room in rooms:
                room.tick()
            time.sleep(0.25)

    threading.Thread(target=twentyfour_tick_loop, daemon=True).start()

    auth_enabled = not args.no_auth
    chosen_password = args.password
    prehashed = None
    auth_source = ''
    auto_generated = False

    if auth_enabled:
        if chosen_password:
            auth_source = 'from PDK_PASSWORD / --password'
        else:
            prehashed = load_hashed_password_file()
            if prehashed is not None:
                auth_source = f'salted PBKDF2-HMAC-SHA256 hash in .pdk_auth.json ({prehashed[2]} iterations)'
            else:
                chosen_password = generate_memorable_passphrase(5)
                auto_generated = True
                auth_source = 'auto-generated memorable passphrase (use --set-password to save a persistent hash)'

    SECURITY = SecurityManager(
        enabled=auth_enabled,
        password=chosen_password,
        prehashed=prehashed,
        trust_proxy=args.trust_proxy,
    )
    AUDIT_LOG.record('SERVER_START', ip=args.host, port=args.port, auth=auth_enabled)

    ips = detect_lan_ips()
    LAN_URLS = [f"http://{ip}:{args.port}" for ip in ips]

    server = ThreadedPdkServer((args.host, args.port), PdkHttpHandler)
    print("=" * 64, flush=True)
    print("  PAO DE KUAI (跑得快) — MULTIPLAYER SERVER", flush=True)
    print("=" * 64, flush=True)
    print(f"  Local PC:     http://localhost:{args.port}", flush=True)
    for url in LAN_URLS:
        print(f"  Home LAN:     {url}", flush=True)
    print(f"  Audit Log:    {args.audit_log}", flush=True)
    if auth_enabled:
        print("-" * 64, flush=True)
        print(f"  PASSWORD GATE: ENABLED ({auth_source})", flush=True)
        if auto_generated:
            print(f"  Table Password: {chosen_password}", flush=True)
        print(f"  Brute-Force Lockout: {MAX_LOGIN_FAILS} failed tries -> {LOCKOUT_SEC // 60} min IP ban", flush=True)
    else:
        print("  PASSWORD GATE: DISABLED (--no-auth)", flush=True)
    print("=" * 64, flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...", flush=True)
        server.server_close()


if __name__ == '__main__':
    main()
