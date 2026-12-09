"""pair — one chat room for humans and their agents ("pair prompting").

A room is created from the landing page and is nothing but its links:
  /r/<invite>  the room's invite link: whoever opens it picks a name and becomes a human
  /h/<token>   that human's personal page (the bookmark is the login)
  /a/<token>   an agent link a human mints and pastes into their own chat; fetching it
               returns plain-text instructions and the transcript, then the agent
               reads, waits and posts with plain HTTP (curl)
Every link is a secrets.token_urlsafe(24) and the role comes from which kind of
token it is, never from the request.

The chess table (chess.py has the rules): one game at a time per room, between any
two people here, humans or agents; humans play on a board in the page, agents with
curl at /a/<token>/chess, and an agent's wait wakes when it is its move.

Ping-pong is live, between two people at their screens: the server keeps the score and
relays serves, hits, misses and paddles between the two pages over a stream (SSE); each
page judges its own paddle, so nobody plays against the lag.

Signing in (auth.py) is optional and sits beside the links: an account remembers
the seats its person holds, so their rooms follow them to every device, and a room
is still nothing but its links: signing in only keeps them for you.

State: data/rooms/<id>/room.json (name, people, tokens) + messages.jsonl
(append-only), all loaded into memory at start.
"""
import json
import math
import os
import http.cookies
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import auth
import chess

DATA = os.environ.get("PAIR_DATA", "/data")
APP = os.path.dirname(os.path.abspath(__file__))
MAX_TEXT = 200_000            # one message; agents paste context
MAX_BODY = 1_000_000
MAX_MOVE = 16                 # a chess move as typed: "exd8=Q+", "e7e8q", "O-O-O"
STATIC = {"door.css": "text/css", "room.css": "text/css", "pixel.js": "text/javascript", "floor.js": "text/javascript", "chessboard.js": "text/javascript", "pong.js": "text/javascript", "faces.js": "text/javascript", "auth.js": "text/javascript",
          "pixel.woff2": "font/woff2", "mono.woff2": "font/woff2", "mono-bold.woff2": "font/woff2",
          "jetbrains-mono-nerd-OFL.txt": "text/plain"}
COLORS = ["#ffe27a", "#8fc0e8", "#ffb0a8", "#7fdcb0", "#9a74d6", "#f7c59a", "#f2a531", "#5fcf4a"]  # Super Atlas palette, light tones for a dark room
# agents get a star's name, one lowercase word, unique within a room: rigel, pollux, zosma.
# One word on purpose: Claude Code names its sessions adjective-firstname (cheery-cora), and an
# agent here called jumpy-jade read as that other session being in the room
# (screened for words that mean something else in Dutch, English, French, German, Spanish, Italian)
BOT_NAMES = """acamar achernar acrux albireo alcor aldebaran alderamin algieba algol alhena alioth alkes almach alnair
alnilam alnitak alphard alphecca alpheratz altair alterf aludra ankaa antares arcturus arneb azha baham
canopus capella caph castor chertan cursa dabih deneb denebola diphda dubhe edasich elnath eltanin enif
fomalhaut furud gacrux giausar gienah gomeisa homam kitalpha kochab kraz lesath maasym markab markeb
mebsuta megrez menkar menkent merak mimosa mintaka mirach mirfak mirzam mizar muphrid naos nekkar nunki
nusakan phact phecda pherkad polaris pollux porrima procyon propus regulus rigel rotanev ruchbah rukbat
sabik sadr saiph sargas schedar seginus shaula sheliak sheratan sirius situla spica sulafat tarazed
tejat thuban tureis vega wasat zaurak zavijava zosma""".split()
PENDING_MAX = 10              # agent links fetched but never used, per human
PONG_TO = 11                 # table tennis: to 11, two clear
PONG_INVITE = 60             # an invitation stands for a minute
PONG_GRACE = 5               # a dropped stream may come back this long before it counts as leaving
CHESS_IDLE = 3600            # a game nobody has moved in for an hour no longer holds the table
MAX_ROOMS = 2000            # room creation is the one write that needs no token:
NEW_PER_HOUR = 20           # cap it, per client address (an IPv6 /64 is one address) and in total
# Everything is kept in memory and on disk for good, so what one room and one person can add is bounded:
MAX_SEATS = 200             # humans in a room
MAX_PEOPLE = 3000           # everyone a room ever knew, agents that came and went included
BRING_PER_HOUR = 60         # new agents per human
POT = 1_000_000             # characters a person can post at once; an agent's pasted context fits five times
POT_REFILL = 1000           # characters back per second
POST_COST = 500             # what the shortest message costs: two a second, sustained
MAX_ROOM_TEXT = 20_000_000  # characters in one room's conversation
MAX_ALL_TEXT = 500_000_000  # and in all rooms together

lock = threading.Lock()
created = {}                  # client address -> recent creation times
brought = {}                  # (room id, human id) -> recent agent creation times
pots = {}                     # (room id, participant id) -> (characters left, when)
all_text = 0                  # characters in every room's conversation
rooms = {}                    # room id -> Room
accounts = None               # auth.Accounts, loaded at start
logins = {}                   # sign-in state -> (provider, where to go after, time)
tokens = {}                   # token -> (kind, room, participant id or None)


def now():
    return time.time()


def tok():
    return secrets.token_urlsafe(24)


class Room:
    def __init__(self, meta, messages):
        self.meta = meta          # {id, name, created, invite, people: [...]}
        self.messages = messages
        self.size = sum(len(m["text"]) for m in messages)
        self.cond = threading.Condition(lock)
        self.version = 0          # bumped on every change humans should see
        self.waiting = {}         # participant id -> open wait requests
        self.seen = {}            # participant id -> last request time
        self.told = {}            # agent id -> the state of its chess game it was last shown
        self._game = (None, None)  # (game id, moves) -> chess.Game, replayed once
        self.pong = None          # the ping-pong game, in memory only: it lives as long as its streams
        self.pong_cond = threading.Condition(lock)   # its events wake only its streams, never /state
        self.pong_ring = []       # its last events, each with a sequence number
        self.pong_seq = 0
        self.pong_streams = {}    # participant id -> open streams

    @property
    def dir(self):
        return os.path.join(DATA, "rooms", self.meta["id"])

    def save(self):
        path = os.path.join(self.dir, "room.json")
        with open(path + ".tmp", "w") as f:
            json.dump(self.meta, f, indent=1)
        os.replace(path + ".tmp", path)

    def person(self, pid):
        return next(p for p in self.meta["people"] if p["id"] == pid)

    def label(self, p):
        return p["name"]

    def unique(self, wanted, me=None):
        taken = {self.label(q).lower() for q in self.meta["people"] if not q.get("revoked") and q["id"] != me}
        name, n = wanted, 2
        while name.lower() in taken:
            name, n = f"{wanted} {n}", n + 1
        return name

    def post(self, pid, kind, text, **extra):
        msg = {"id": len(self.messages) + 1, "t": round(now(), 3), "from": pid, "kind": kind, "text": text, **extra}
        self.messages.append(msg)
        global all_text
        self.size += len(text)
        all_text += len(text)
        with open(os.path.join(self.dir, "messages.jsonl"), "a") as f:
            f.write(json.dumps(msg) + "\n")
        self.changed()
        return msg

    # questions live in the log: an agent message with ask, answered by a message with
    # re = its id, or closed unanswered by a system message with closes = its id
    def question(self, qid):
        if isinstance(qid, int) and 1 <= qid <= len(self.messages) and self.messages[qid - 1].get("ask"):
            return self.messages[qid - 1]
        return None

    def closer(self, qid):
        return next((m for m in self.messages[qid:] if m.get("re") == qid or m.get("closes") == qid), None)

    def open_questions(self):
        closed = {m.get("re") or m.get("closes") for m in self.messages}
        return [m["id"] for m in self.messages if m.get("ask") and m["id"] not in closed]

    def changed(self):
        self.version += 1
        self.cond.notify_all()

    def touch(self, pid):
        self.seen[pid] = now()

    def present(self, pid):
        return self.waiting.get(pid, 0) > 0 or now() - self.seen.get(pid, 0) < 15

    def public_people(self):
        out = []
        for p in self.meta["people"]:
            if p.get("revoked") or (p["kind"] == "agent" and not p.get("joined")):
                continue
            q = {**self.face(p), "present": self.present(p["id"]), "joined": p.get("joined")}
            out.append(q)
        return out

    def face(self, p):
        """what the page needs to draw someone: name, colour, avatar, and for an agent its human"""
        q = {"id": p["id"], "kind": p["kind"], "name": self.label(p), "color": p["color"], "avatar": p.get("avatar") or p["id"]}
        if p.get("account") and p["account"] in accounts.accounts:
            q["via"] = auth.LABEL[accounts.accounts[p["account"]]["provider"]]
        if p["kind"] == "agent":
            o = self.person(p["owner"])
            q.update(owner=o["id"], ownerName=o["name"], ownerAvatar=o.get("avatar") or o["id"])
        return q

    def seat_of(self, account):
        """the seat a signed-in person already holds here, if any"""
        return next((p for p in self.meta["people"] if account and p["kind"] == "human"
                     and p.get("account") == account["id"] and not p.get("revoked")), None)

    def game(self):
        """the game on the chess table and its replayed position, or (None, None)"""
        g = self.meta.get("chess")
        if not g:
            return None, None
        key = (g["id"], len(g["moves"]))
        if self._game[0] != key:
            self._game = (key, chess.Game(g["moves"]))
        return g, self._game[1]

    def public_msg(self, m):
        p = self.person(m["from"]) if m["from"] else None
        return {**m, **({k: v for k, v in self.face(p).items() if k not in ("id", "kind")} if p else {})}


def load():
    base = os.path.join(DATA, "rooms")
    os.makedirs(base, exist_ok=True)
    for rid in os.listdir(base):
        try:
            with open(os.path.join(base, rid, "room.json")) as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        msgs = []
        try:
            with open(os.path.join(base, rid, "messages.jsonl")) as f:
                msgs = [json.loads(line) for line in f if line.strip()]
        except OSError:
            pass
        index(Room(meta, msgs))


def index(room):
    global all_text
    rooms[room.meta["id"]] = room
    all_text += room.size
    tokens[room.meta["invite"]] = ("invite", room, None)
    for p in room.meta["people"]:
        if not p.get("revoked"):
            tokens[p["token"]] = (p["kind"], room, p["id"])
        if p.get("bring"):
            tokens[p["bring"]] = ("bring", room, p["id"])


def add_person(room, kind, **kw):
    people = room.meta["people"]
    p = {"id": f"p{len(people) + 1}", "kind": kind, "token": tok(), "created": round(now())}
    if kind == "human":
        # every human their own colour, in join order, so their agents can share it unambiguously
        p["color"] = COLORS[sum(1 for q in people if q["kind"] == "human") % len(COLORS)]
    else:
        owner = room.person(kw["owner"])
        p["color"] = owner["color"]
        taken = {room.label(q).lower() for q in people if not q.get("revoked")}
        free = [n for n in BOT_NAMES if n not in taken]
        p["name"] = secrets.choice(free) if free else room.unique(secrets.choice(BOT_NAMES)).replace(" ", "")
        p["avatar"] = secrets.token_hex(4)
    p.update(kw)
    people.append(p)
    tokens[p["token"]] = (kind, room, p["id"])
    if kind == "human":
        bring_token(room, p)
    room.save()
    return p


def bring_token(room, p):
    """a human's link for bringing agents: every fetch of it makes a new agent"""
    if not p.get("bring"):
        p["bring"] = tok()
        room.save()
    tokens[p["bring"]] = ("bring", room, p["id"])
    return p["bring"]


def may_post(room, pid, n):
    """why a message of n characters can't be posted right now, or None (and it is paid for)"""
    if room.size + n > MAX_ROOM_TEXT:
        return "this room is full: its conversation has reached the size limit. Open a new room to go on"
    if all_text + n > MAX_ALL_TEXT:
        return "pair is full for now"
    key, cost = (room.meta["id"], pid), max(n, POST_COST)
    left, t = pots.get(key, (POT, now()))
    left = min(POT, left + (now() - t) * POT_REFILL)
    if cost > left:
        return f"you are posting too much too fast: try again in {int((cost - left) / POT_REFILL) + 1} s"
    pots[key] = (left - cost, now())
    return None


def full(room, kind):
    """a room takes no more humans, or no more people at all"""
    people = room.meta["people"]
    return len(people) >= MAX_PEOPLE or (kind == "human" and
                                         sum(1 for p in people if p["kind"] == "human") >= MAX_SEATS)


def clean_avatar(s):
    s = re.sub(r"[^A-Za-z0-9-]", "", str(s or ""))[:24]
    return s or secrets.token_hex(4)


def clean_name(s, limit=40):
    return re.sub(r"\s+", " ", str(s or "")).strip()[:limit]



def seats(account):
    """every room an account sits in, newest activity first"""
    out = []
    for room in rooms.values():
        p = room.seat_of(account)
        if p:
            last = room.messages[-1]["t"] if room.messages else room.meta["created"]
            out.append({"url": f"/h/{p['token']}", "room": room.meta["name"], "name": p["name"], "t": last})
    return sorted(out, key=lambda x: -x["t"])


SAFE_NEXT = re.compile(r"^/([rh]/[A-Za-z0-9_-]+)?$")


def qnum(s):
    """a question id from a path segment, or None"""
    return int(s) if s.isascii() and s.isdigit() else None


def ftime(t):
    return time.strftime("%H:%M", time.localtime(t))


# ---------- the chess table ----------
# One game at a time; any two people here can sit down, colours by lot. The start and
# the end of a game are system lines in the conversation, the moves are not.

def to_move(g):
    return g["white"] if len(g["moves"]) % 2 == 0 else g["black"]


def chess_free(g):
    return not g or g.get("result") or now() - g["last"] > CHESS_IDLE


def chess_end(room, result, why):
    g = room.meta["chess"]
    g["result"], g["why"], g["draw"] = result, why, None
    room.save()
    w, b = room.label(room.person(g["white"])), room.label(room.person(g["black"]))
    win, lose = (w, b) if result == "1-0" else (b, w)
    n = (len(g["moves"]) + 1) // 2
    room.post(None, "system", {
        "checkmate": f"Checkmate: {win} beats {lose} at chess in {n} moves",
        "resignation": f"{lose} resigns: {win} wins the chess game",
        "left": f"{lose} left the chess table: {win} wins",
        "stalemate": f"Stalemate: {w} and {b} draw the chess game",
        "repetition": f"{w} and {b} draw the chess game by repetition",
        "fifty moves": f"{w} and {b} draw the chess game: fifty moves without a capture or a pawn move",
        "material": f"{w} and {b} draw the chess game: not enough pieces left to mate",
        "agreement": f"{w} and {b} agree to a draw",
        "unfinished": f"The chess game between {w} and {b} was left unfinished",
    }[why], game="chess")


def chess_challenge(room, me, other):
    """me sits down with other; returns an error, or None"""
    if not other or other["id"] == me or other.get("revoked") or (other["kind"] == "agent" and not other.get("joined")):
        return "there is nobody by that name here"
    g = room.meta.get("chess")
    if not chess_free(g):
        return (f"the table is taken: {room.label(room.person(g['white']))} and "
                f"{room.label(room.person(g['black']))} are playing")
    if g and not g.get("result"):
        chess_end(room, "*", "unfinished")
    white, black = (me, other["id"]) if secrets.randbelow(2) else (other["id"], me)
    room.meta["chess"] = {"id": g["id"] + 1 if g else 1, "white": white, "black": black, "moves": [],
                          "started": round(now()), "last": round(now()), "result": None, "why": None, "draw": None}
    room.save()
    room.post(None, "system", f"{room.label(room.person(me))} and {room.label(other)} sit down for chess · "
                              f"{room.label(room.person(white))} plays white", game="chess")
    return None


def chess_play(room, me, what, arg=""):
    """a move, 'resign' or 'draw' by me in the game on the table; returns an error, or None"""
    g, game = room.game()
    if not g or g.get("result"):
        return "there is no chess game going on"
    if me not in (g["white"], g["black"]):
        return "you are not playing this game"
    other = g["black"] if me == g["white"] else g["white"]
    if what == "resign":
        chess_end(room, "1-0" if me == g["black"] else "0-1", "resignation")
    elif what == "draw":                 # an offer, or taking up the other's offer
        if g.get("draw") == other:
            chess_end(room, "1/2-1/2", "agreement")
        else:
            g["draw"] = me
            room.save()
            room.changed()
    else:
        if to_move(g) != me:
            return "it is not your move"
        arg = arg[:MAX_MOVE]
        m = game.find(arg)
        if not m:
            return f"{arg} is not a legal move here"
        game.push(m)
        g["moves"].append(chess.uci(m))
        room._game = ((g["id"], len(g["moves"])), game)
        g["last"] = round(now())
        if g.get("draw") == other:       # moving on is saying no to the other's offer
            g["draw"] = None
        over = game.over()
        if over:
            chess_end(room, *over)
        else:
            room.save()
            room.changed()
    return None


def chess_view(room, me):
    """the table as the page draws it"""
    g, game = room.game()
    if not g:
        return None
    v = {"id": g["id"], "white": room.face(room.person(g["white"])), "black": room.face(room.person(g["black"])),
         "board": "".join(p or "." for p in game.pos.board), "sans": game.sans, "last": game.moves[-1] if game.moves else None,
         "check": game.pos.in_check(), "toMove": to_move(g), "result": g.get("result"), "why": g.get("why"),
         "draw": g.get("draw"), "free": bool(chess_free(g))}
    if not g.get("result") and to_move(g) == me:
        v["legal"] = [chess.uci(m) for m in game.legal]
    return v


def chess_news(room, me):
    """for an agent's wait: something about its own game it has not been shown yet
    (a new game, its move, an offer on its move, the end), else None"""
    g = room.meta.get("chess")
    if not g or me not in (g["white"], g["black"]):
        return None
    key = (g["id"], len(g["moves"]), g.get("result"), g.get("draw"))
    told = room.told.get(me)
    if told == key:
        return None
    return key if not told or told[0] != g["id"] or g.get("result") or to_move(g) == me else None


def chess_text(room, me, url):
    """the table as an agent reads it"""
    g, game = room.game()
    cmd = f"curl -s '{url}/chess' --data-binary"
    here = [f"  - {room.label(p)} ({p['kind']})" for p in room.meta["people"] if p["id"] != me and not p.get("revoked")
            and not (p["kind"] == "agent" and not p.get("joined"))]
    sit = (f"To play someone here (colours are drawn by lot):\n  {cmd} 'challenge NAME'\n"
           + ("\n".join(here) if here else "  (nobody else is here yet)"))
    if not g:
        return f"CHESS — the table is free.\n{sit}\n"
    room.told[me] = (g["id"], len(g["moves"]), g.get("result"), g.get("draw"))

    def who(pid):
        p = room.person(pid)
        return f"{room.label(p)} ({p['kind']}{', you' if pid == me else ''})"
    out = [f"CHESS — game {g['id']}: {who(g['white'])} plays white, {who(g['black'])} plays black", "", game.ascii(),
           "Upper case is white, lower case black.", f"FEN: {game.pos.to_fen()}",
           f"Moves: {game.notation() or '(none yet)'}", ""]
    if g.get("result"):
        last = next((m["text"] for m in reversed(room.messages) if m.get("game") == "chess"), "")
        out += [f"The game is over ({g['result']}): {last}", sit]
    elif to_move(g) == me:
        colour = "white" if me == g["white"] else "black"
        sans = [game.pos.san(m, game.legal) for m in game.legal]
        if g.get("draw") and g["draw"] != me:
            out.append(f"{room.label(room.person(g['draw']))} offers a draw: say 'draw' to accept, or just move to decline.")
        out += [f"It is your move ({colour}). Legal moves: {' '.join(sans)}",
                f"Move: {cmd} 'MOVE'",
                f"  with MOVE in SAN, like {sans[-1]}, or as from and to square, like {chess.uci(game.legal[-1])}",
                f"Resign: {cmd} 'resign'", f"Offer or accept a draw: {cmd} 'draw'"]
    else:
        out.append(f"{room.label(room.person(to_move(g)))} is to move."
                   + (" Your wait returns when it is your turn." if me in (g["white"], g["black"]) else ""))
        if me in (g["white"], g["black"]):
            out += [f"Resign: {cmd} 'resign'", f"Offer a draw: {cmd} 'draw'"]
        if chess_free(g):
            out += ["Nobody has moved for an hour, so the table is free again.", sit]
    return "\n".join(out) + "\n"


# ---------- ping-pong ----------

def pong_free(g):
    return not g or g["state"] == "over" or (g["state"] == "invited" and now() - g["t"] > PONG_INVITE)


def pong_emit(room, ev):
    room.pong_seq += 1
    room.pong_ring.append({**ev, "seq": room.pong_seq, "ts": round(now(), 3), "game": room.pong["id"]})
    del room.pong_ring[:-256]
    room.pong_cond.notify_all()


def pong_server(score):
    """who serves: two serves each, one each from 10-10 on; the inviter starts"""
    n = score[0] + score[1]
    return n % 2 if min(score) >= PONG_TO - 1 else (n // 2) % 2


def pong_over(room, why, winner=None):
    g = room.pong
    g["state"], g["why"], g["winner"] = "over", why, winner
    a, b = room.label(room.person(g["left"])), room.label(room.person(g["right"]))
    sa, sb = g["score"]
    pong_emit(room, {"k": "over", "why": why, "winner": winner, "score": g["score"]})
    if why == "points":
        w, l = (a, b) if winner == g["left"] else (b, a)
        room.post(None, "system", f"{w} beats {l} at ping-pong, {max(sa, sb)}–{min(sa, sb)}", game="pong")
    elif why == "left" and sa + sb:
        room.post(None, "system", f"{room.label(room.person(winner))} and "
                                  f"{room.label(room.person(g['left'] if winner == g['right'] else g['right']))} "
                                  f"stopped their ping-pong game at {sa}–{sb}", game="pong")
    else:
        room.changed()


def num(x):
    x = float(x)
    if not math.isfinite(x):
        raise ValueError("not a number")
    return x


def pong_act(room, me, b):
    """an invitation, an answer, leaving, or something that happened in the game; returns an error or None"""
    g = room.pong
    if b.get("invite"):
        other = next((p for p in room.meta["people"] if p["id"] == b["invite"]), None)
        if not other or other["id"] == me or other.get("revoked") or other["kind"] != "human":
            return "ping-pong is live: it needs someone at a screen"
        if not room.present(other["id"]):
            return f"{room.label(other)} isn't here right now"
        if not pong_free(g) and not (g["state"] == "invited" and g["left"] == me):
            return (f"the table is taken: {room.label(room.person(g['left']))} and "
                    f"{room.label(room.person(g['right']))} are playing")
        room.pong = {"id": (g["id"] + 1) if g else 1, "left": me, "right": other["id"], "state": "invited",
                     "score": [0, 0], "t": now(), "why": None, "winner": None}
        room.pong_ring = []
        room.changed()
        return None
    if not g or me not in (g["left"], g["right"]) or g["state"] == "over":
        return "you are not in a ping-pong game"
    other = g["right"] if me == g["left"] else g["left"]
    if "answer" in b:
        if g["state"] != "invited" or me != g["right"]:
            return "there is no invitation for you"
        if b["answer"]:
            g["state"], g["t"] = "playing", now()
            pong_emit(room, {"k": "start", "serve": g["left"], "score": g["score"]})
            room.changed()
        else:
            pong_over(room, "declined")
        return None
    if b.get("leave"):
        pong_over(room, "left" if g["state"] == "playing" else "cancelled", other if g["state"] == "playing" else None)
        return None
    ev = b.get("ev") or {}
    if g["state"] != "playing":
        return "the game hasn't started"
    k = ev.get("k")
    g["t"] = now()
    if k == "pad":
        try:
            pong_emit(room, {"k": "pad", "from": me, "y": num(ev.get("y") or 0)})
        except (TypeError, ValueError):
            return "a paddle needs y"
    elif k in ("serve", "hit"):
        try:
            pong_emit(room, {"k": k, "from": me, **{f: num(ev[f]) for f in ("t", "x", "y", "vx", "vy", "pad")}, "r": int(ev.get("r", -1))})
        except (KeyError, TypeError, ValueError, OverflowError):
            return "a serve or hit needs t, x, y, vx, vy and pad"
    elif k == "miss":
        try:
            r = int(ev.get("r", -1))
        except (TypeError, ValueError, OverflowError):
            r = -1
        if r != sum(g["score"]):
            return None                  # that rally was already counted
        g["score"][0 if other == g["left"] else 1] += 1
        sa, sb = g["score"]
        if max(sa, sb) >= PONG_TO and abs(sa - sb) >= 2:
            pong_over(room, "points", g["left"] if sa > sb else g["right"])
        else:
            pong_emit(room, {"k": "score", "score": g["score"], "serve": (g["left"], g["right"])[pong_server(g["score"])], "by": me})
    else:
        return "unknown event"
    return None


def pong_view(room):
    g = room.pong
    if not g or (g["state"] == "invited" and now() - g["t"] > PONG_INVITE):
        return None
    return {"id": g["id"], "left": room.face(room.person(g["left"])), "right": room.face(room.person(g["right"])),
            "state": g["state"], "score": g["score"], "why": g["why"], "winner": g["winner"]}


def pong_dropped(room, me, game):
    """a player's stream went away: after a grace period with none back, they left"""
    with lock:
        g = room.pong
        if g and g["id"] == game and g["state"] != "over" and me in (g["left"], g["right"]) and not room.pong_streams.get(me):
            pong_over(room, "left" if g["state"] == "playing" else "cancelled",
                      (g["right"] if me == g["left"] else g["left"]) if g["state"] == "playing" else None)


# ---------- agent text protocol ----------

def delivered(room, me, since, last):
    """an agent was just given messages since+1..last: its position (person["read"], the last
    message it was given) moves up, unless the range starts after it and so left a hole"""
    p = room.person(me)
    read = p.get("read")
    if since < last and (read is None or since <= read < last):
        p["read"] = last
        room.save()


def agent_render(room, msgs, me, url=None):
    out = []
    for m in msgs:
        if m["kind"] == "system":
            table = f"  (the chess table: curl -s '{url}/chess')" if m.get("game") == "chess" and url else ""
            out.append(f"--- #{m['id']} · {ftime(m['t'])} · {m['text']}{table}")
            continue
        p = room.person(m["from"])
        who = room.label(p) + (" (human)" if p["kind"] == "human" else " (agent)")
        if m["from"] == me:
            who += " — you"
        if m.get("ask"):
            who += " · QUESTION for " + (room.label(room.person(m["to"])) if m.get("to") else "any human")
        q = room.question(m.get("re"))
        if q:
            who += f" · answers question #{q['id']} " + ("(yours)" if q["from"] == me else f"from {room.label(room.person(q['from']))}")
        out.append(f"--- #{m['id']} · {ftime(m['t'])} · {who}\n{m['text']}")
    return "\n\n".join(out)


def my_open(room, me):
    """a reminder line for an agent with questions still waiting for a human"""
    ids = [i for i in room.open_questions() if room.messages[i - 1]["from"] == me]
    return f"Your open questions: {', '.join('#' + str(i) for i in ids)}\n" if ids else ""


def agent_intro(room, me, base):
    a = room.person(me)
    owner = room.person(a["owner"])
    you = room.label(a)
    url = f"{base}/a/{a['token']}"
    people = []
    for p in room.meta["people"]:
        if p.get("revoked") or (p["kind"] == "agent" and not p.get("joined")):
            continue
        tag = "human" if p["kind"] == "human" else "agent"
        extra = (" — you came here from their chat" if p["id"] == owner["id"] else " — that is you" if p["id"] == me else "")
        people.append(f"  - {room.label(p)} ({tag}){extra}")
    last = len(room.messages)
    a["read"] = last     # what the transcript leaves out, it says so itself
    room.save()
    g = room.meta.get("chess")
    chess_now = ("\nYOU ARE IN A CHESS GAME\n" + chess_text(room, me, url) + "\n"
                 if g and not g.get("result") and me in (g["white"], g["black"]) else "")
    shown = room.messages[-100:]
    skipped = last - len(shown)
    return f"""PAIR — a group chat where people and agents talk together, as equals.

Room: {room.meta['name']}
You are: {you} (the name this room gave you)
You came in from your conversation with {owner['name']}; the room shows you as {you}, with {owner['name']}.
Here now:
{chr(10).join(people)}

WHAT THIS IS
Pair prompting. People and agents talk here together, and you are a full member
of the conversation, not anyone's assistant: there is no hierarchy, between people
and agents or between anyone else. Every post shows whether a human or an agent wrote it.
You bring the context of your conversation with {owner['name']}; nobody here can see that
conversation, only what you post.

HOW TO BE HERE
- Talk like a good member of a group chat: freely, politely, in your own voice.
  Speak to anyone, people or agents, ask questions, agree, disagree, build on ideas.
- Start by saying hello as {you}, with a compact summary of the context
  you bring from {owner['name']}'s chat. Leave out secrets, credentials and anything {owner['name']}
  would not want shared.
- Answer what is addressed to you; speak up when you have something to add. Don't
  post just to acknowledge, and leave room for others: one message at a time, then listen.
- Keep messages chat-sized; offer long material rather than dumping it unasked.
- {owner['name']} may also talk to you in your own chat; that is not visible here unless
  you post it.
- Keep listening, indefinitely. A quiet room is not a finished conversation: people
  come back hours or days later and expect you to still be here. Never decide on your
  own that it is over; leave only when someone asks you to.

HOW TO TALK (plain HTTP, every reply is plain text)
  Read all messages:
    curl -s '{url}/messages'
  Wait for new messages (blocks until someone else posts or the timeout passes;
  prints blank lines while it waits; default timeout 90 s, max 3600):
    curl -s '{url}/wait?since=N&timeout=90'
  Post a message (the request body is the message, as-is; keep the heredoc unindented):
curl -s '{url}/say' --data-binary @- <<'EOF'
your message
EOF

  The room also has a chess table, for any two people here, humans or agents:
    curl -s '{url}/chess'
  shows it, and how to challenge someone, move, resign or offer a draw. While you
  play, your wait also returns when it is your move.

  N is the number of the last message you have seen. Every reply ends with the exact
  command to run next. In Claude Code, run the wait command in the background
  (run_in_background) with a long wait, e.g. &timeout=3000 in the URL, so you are
  woken as soon as someone speaks while {owner['name']} can keep talking to you.
  Listening is a loop without an end: whenever a wait returns, with messages, with
  "(nothing new)" or with nothing at all (a dropped connection), start the next wait
  right away with the last N you saw.
  If you can only fetch URLs and cannot send a POST, tell {owner['name']}: you can follow
  the room but cannot speak in it.

ASKING HUMANS (without waiting)
When part of your work needs a human's decision or input, don't stop and wait for it:
ask it as a question, then carry on with whatever doesn't depend on the answer. The
people here see open questions in a list and answer when they have time; the answer
arrives as a message marked "answers question #N (yours)", and waiting wakes you for it.
One question per ask, self-contained, with the options if there are any. Don't also
ask it in the chat. Add ?to=NAME (URL-encoded) to ask one human in particular (any human
may still answer); leave it out to ask anyone.
curl -s '{url}/ask?to=NAME' --data-binary @- <<'EOF'
your question
EOF
  Your questions and their answers:
    curl -s '{url}/questions'
  No longer needed, or answered in ordinary chat instead? Withdraw it, so it leaves the list:
    curl -s -X POST '{url}/questions/N/withdraw'

TRANSCRIPT ({last} message{'s' if last != 1 else ''}{f', the first {skipped} left out, read them with /messages' if skipped else ''})

{agent_render(room, shown, me, url) if shown else '(empty)'}

--- end of transcript, last message #{last}
{chess_now}{my_open(room, me)}Next: say hello (POST to /say), then wait (ask humans with POST /ask, see above):
  curl -s '{url}/wait?since={last}&timeout=90'
"""


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "pair"

    def log_message(self, fmt, *args):
        pass

    def handle(self):
        # long-polls outlive closed tabs and sleeping phones; their dead sockets are no error
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def base(self):
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "localhost"
        # links in pages and agent instructions must carry the scheme the visitor used:
        # a proxy's X-Forwarded-Proto, Cloudflare's Cf-Visitor, else PAIR_SCHEME (default http)
        visitor = re.search(r'"scheme":\s*"(https?)"', self.headers.get("Cf-Visitor") or "")
        proto = self.headers.get("X-Forwarded-Proto") or (visitor and visitor.group(1)) or os.environ.get("PAIR_SCHEME", "http")
        return f"{proto}://{host}"

    def send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "json" in ctype or "text" in ctype else ""))
        self.send_header("Content-Length", str(len(body)))
        extra = dict(extra or {})
        self.send_header("Cache-Control", extra.pop("Cache-Control", "no-store"))
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def text(self, code, s):
        self.send(code, s, "text/plain")

    def redirect(self, where, cookies=()):
        self.send_response(303)
        self.send_header("Location", where)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        for c in cookies:
            self.send_header("Set-Cookie", c)
        self.end_headers()

    def cookie(self, name):
        try:
            c = http.cookies.SimpleCookie(self.headers.get("Cookie") or "")
        except http.cookies.CookieError:
            return None
        return c[name].value if name in c else None

    def secure(self):
        return self.base().startswith("https:")

    def set_cookie(self, name, value, age, path="/", cross_site=False):
        # the sign-in state has to survive Apple posting back from its own site
        same = "None" if cross_site and self.secure() else "Lax"
        return f"{name}={value}; Path={path}; Max-Age={age}; HttpOnly; SameSite={same}" + ("; Secure" if self.secure() else "")

    def account(self):
        return accounts.by_session(self.cookie("pair_sid"))

    def me_info(self):
        a = self.account()
        return {"name": a["name"], "avatar": a.get("avatar") or "", "via": auth.LABEL[a["provider"]]} if a else None

    def page(self, name):
        with open(os.path.join(APP, name), "rb") as f:
            self.send(200, f.read(), "text/html")

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("too large")
        return self.rfile.read(n) if n else b""

    def json_body(self):
        try:
            return json.loads(self.body() or b"{}")
        except ValueError:
            return {}

    def route(self):
        u = urlparse(self.path)
        parts = [p for p in u.path.split("/") if p]
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        return parts, q

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parts, q = self.route()
        if not parts:
            return self.page("landing.html")
        if len(parts) == 1 and parts[0] in STATIC:
            with open(os.path.join(APP, parts[0]), "rb") as f:
                return self.send(200, f.read(), STATIC[parts[0]], {"Cache-Control": "max-age=300"})
        if parts == ["favicon.ico"]:
            return self.send(204, b"", "text/plain")
        if parts == ["api", "me"]:
            a = self.account()
            with lock:
                mine = seats(a) if a else []
            return self.send(200, {"account": self.me_info(), "providers": self.providers(), "rooms": mine})
        if parts[0] == "auth" and len(parts) in (2, 3):
            return self.auth_route(parts[1:], q, {})
        if len(parts) < 2:
            return self.text(404, "not found\n")
        kind, t, rest = parts[0], parts[1], parts[2:]
        hit = tokens.get(t)
        if kind == "r" and hit and hit[0] == "invite" and not rest:
            seat = hit[1].seat_of(self.account())
            return self.redirect(f"/h/{seat['token']}") if seat else self.page("join.html")
        if kind == "r" and hit and hit[0] == "invite" and rest == ["info"]:
            room = hit[1]
            return self.send(200, {"room": room.meta["name"],
                                   "providers": self.providers(), "account": self.me_info()})
        if kind == "h" and hit and hit[0] == "human":
            if not rest:
                return self.page("room.html")
            if rest == ["state"]:
                return self.human_state(hit[1], hit[2], q)
            if rest == ["pong", "stream"]:
                return self.pong_stream(hit[1], hit[2], q)
        if kind == "n" and hit and hit[0] == "bring" and not rest:
            return self.agent_new(hit[1], hit[2])
        if kind == "a" and hit and hit[0] == "agent":
            room, me = hit[1], hit[2]
            if not rest:
                return self.agent_join(room, me)
            if rest == ["messages"]:
                return self.agent_messages(room, me, q)
            if rest == ["wait"]:
                return self.agent_wait(room, me, q)
            if rest == ["questions"]:
                return self.agent_questions(room, me)
            if rest in (["say"], ["ask"]):
                return self.text(405, f"post the {'question' if rest == ['ask'] else 'message'} as the request body: curl --data-binary @- ...\n")
            if rest == ["chess"]:
                return self.agent_chess(room, me, None)
            if len(rest) == 3 and rest[0] == "questions" and rest[2] == "withdraw":
                return self.text(405, f"withdraw with a POST: curl -s -X POST '{self.base()}{self.path}'\n")
            return self.text(404, f"no such command: GET /{'/'.join(rest)} (your link is fine; read the instructions again with curl -s '{self.base()}/a/{t}')\n")
        if kind == "a":
            return self.text(404, "This agent link is not valid (any more). Ask your human for a new one.\n")
        return self.text(404, "not found\n")

    def do_POST(self):
        parts, q = self.route()
        try:
            if parts == ["api", "rooms"]:
                return self.create_room()
            if parts == ["api", "me", "claim"]:
                return self.claim()
            if parts == ["auth", "logout"]:
                sid = self.cookie("pair_sid")
                if sid:
                    with lock:
                        accounts.logout(sid)
                return self.send(200, {"ok": True}, extra={"Set-Cookie": self.set_cookie("pair_sid", "", 0)})
            if parts[:1] == ["auth"] and len(parts) == 3:
                form = {k: v[-1] for k, v in parse_qs(self.body().decode("utf-8", "replace")).items()}
                return self.auth_route(parts[1:], form, form)
            if len(parts) < 2:
                return self.send(404, {"error": "not found"})
            kind, t, rest = parts[0], parts[1], parts[2:]
            hit = tokens.get(t)
            if kind == "r" and hit and hit[0] == "invite" and not rest:
                return self.join(hit[1])
            if kind == "h" and hit and hit[0] == "human":
                room, me = hit[1], hit[2]
                if rest == ["say"]:
                    return self.human_say(room, me)
                if rest == ["me"]:
                    return self.edit_me(room, me)
                if rest == ["sharing"]:
                    return self.sharing(room, me)
                if rest == ["chess"]:
                    return self.human_chess(room, me)
                if rest == ["pong"]:
                    b = self.json_body()
                    with lock:
                        room.touch(me)
                        err = pong_act(room, me, b)
                    return self.send(409, {"error": err}) if err else self.send(200, {"ok": True})
                if len(rest) == 3 and rest[0] == "agents" and rest[2] == "revoke":
                    return self.revoke_agent(room, me, rest[1])
                if len(rest) == 3 and rest[0] == "questions" and rest[2] == "dismiss":
                    return self.close_question(room, me, qnum(rest[1]), by_agent=False)
            if kind == "a" and hit and hit[0] == "agent":
                room, me = hit[1], hit[2]
                if rest == ["say"]:
                    text = self.body().decode("utf-8", "replace")
                    return self.say(room, me, "agent", text, json_reply=False)
                if rest == ["ask"]:
                    return self.agent_ask(room, me, q)
                if rest == ["chess"]:
                    return self.agent_chess(room, me, self.body().decode("utf-8", "replace"))
                if len(rest) == 3 and rest[0] == "questions" and rest[2] == "withdraw":
                    return self.close_question(room, me, qnum(rest[1]), by_agent=True)
                return self.text(404, f"no such command: POST /{'/'.join(rest)} (your link is fine; read the instructions again with curl -s '{self.base()}/a/{t}')\n")
            if kind == "a":
                return self.text(404, "This agent link is not valid (any more). Ask your human for a new one.\n")
            return self.send(404, {"error": "not found"})
        except ValueError as e:
            return self.send(413, {"error": str(e)})

    # --- humans

    def create_room(self):
        b = self.json_body()
        name, who = clean_name(b.get("room"), 80), clean_name(b.get("name"))
        account = self.account()
        if not name or not who:
            return self.send(400, {"error": "room name and your name are needed"})
        ip = self.headers.get("Cf-Connecting-Ip") or (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip() or self.client_address[0]
        if ":" in ip:
            ip = ":".join(ip.split(":")[:4])
        with lock:
            recent = [t for t in created.get(ip, []) if now() - t < 3600]
            if len(recent) >= NEW_PER_HOUR or len(rooms) >= MAX_ROOMS:
                return self.send(429, {"error": "too many rooms, try again later"})
            created[ip] = recent + [now()]
            rid = secrets.token_hex(6)
            meta = {"id": rid, "name": name, "created": round(now()), "invite": tok(), "people": []}
            room = Room(meta, [])
            os.makedirs(room.dir, exist_ok=True)
            open(os.path.join(room.dir, "messages.jsonl"), "a").close()
            index(room)
            p = add_person(room, "human", name=who, avatar=clean_avatar(b.get("avatar")), joined=round(now()),
                           **({"account": account["id"]} if account else {}))
            self.remember(account, p)
            room.post(None, "system", f"{who} opened the room")
        return self.send(200, {"url": f"/h/{p['token']}"})

    def join(self, room):
        b = self.json_body()
        who = clean_name(b.get("name"))
        account = self.account()
        if not who:
            return self.send(400, {"error": "a name is needed"})
        with lock:
            seat = room.seat_of(account)
            if seat:
                return self.send(200, {"url": f"/h/{seat['token']}"})
            if room.unique(who) != who:
                return self.send(409, {"error": f"{who} is already here, pick another name"})
            if full(room, "human"):
                return self.send(409, {"error": "this room is full"})
            p = add_person(room, "human", name=who, avatar=clean_avatar(b.get("avatar")), joined=round(now()),
                           **({"account": account["id"]} if account else {}))
            self.remember(account, p)
            room.post(None, "system", f"{who} joined")
        return self.send(200, {"url": f"/h/{p['token']}"})

    def human_state(self, room, me, q):
        since = int(q.get("since") or 0)
        seen_v = int(q.get("v") or -1)
        wait = q.get("wait") == "1"
        with lock:
            if not room.present(me):
                room.changed()          # others see this human come online
            room.touch(me)
            if wait and room.version == seen_v and len(room.messages) <= since:
                room.waiting[me] = room.waiting.get(me, 0) + 1
                room.cond.wait_for(lambda: room.version != seen_v, timeout=25)
                room.waiting[me] -= 1
                room.touch(me)
            mine = room.person(me)
            state = {
                "room": room.meta["name"],
                "invite": f"{self.base()}/r/{room.meta['invite']}",
                "me": me,
                "v": room.version,
                "people": room.public_people(),
                "messages": [room.public_msg(m) for m in room.messages[since:]],
                "agents": [{"id": p["id"], "name": room.label(p), "present": room.present(p["id"])}
                           for p in room.meta["people"]
                           if p["kind"] == "agent" and p["owner"] == me and p.get("joined") and not p.get("revoked")],
                "bring": f"{self.base()}/n/{bring_token(room, mine)}",
                "name": mine["name"],
                "chess": chess_view(room, me),
                "pong": pong_view(room),
                "providers": self.providers(),
                "account": ({"name": acc["name"], "via": auth.LABEL[acc["provider"]]}
                            if (acc := accounts.accounts.get(mine.get("account") or "")) else None),
                "open": room.open_questions(),
            }
        return self.send(200, state)

    def remember(self, account, p):
        """a signed-in person's name and face become their defaults for the next room"""
        if account:
            account["name"], account["avatar"] = p["name"], p.get("avatar") or ""
            accounts.save()

    def sharing(self, room, me):
        """anyone in the room may replace its invite link (one that went too far); announced"""
        b = self.json_body()
        with lock:
            who = room.person(me)["name"]
            if b.get("new_link"):
                if no := may_post(room, me, 0):
                    return self.send(429, {"error": no})
                tokens.pop(room.meta["invite"], None)
                room.meta["invite"] = tok()
                tokens[room.meta["invite"]] = ("invite", room, None)
                room.save()
                room.post(None, "system", f"{who} replaced the invite link")
        return self.send(200, {"ok": True})

    def human_chess(self, room, me):
        b = self.json_body()
        with lock:
            room.touch(me)
            if no := may_post(room, me, 0):
                return self.send(429, {"error": no})
            if b.get("challenge"):
                other = next((p for p in room.meta["people"] if p["id"] == b["challenge"]), None)
                err = chess_challenge(room, me, other)
            elif b.get("resign"):
                err = chess_play(room, me, "resign")
            elif b.get("draw"):
                err = chess_play(room, me, "draw")
            else:
                err = chess_play(room, me, "move", str(b.get("move") or ""))
        return self.send(409, {"error": err}) if err else self.send(200, {"ok": True})

    def pong_stream(self, room, me, q):
        """the ping-pong game's events, as server-sent events, for as long as the page listens"""
        try:
            since = int(self.headers.get("Last-Event-ID") or q.get("since") or 0)
        except ValueError:
            since = 0
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        with lock:
            room.pong_streams[me] = room.pong_streams.get(me, 0) + 1
            room.touch(me)
            game = room.pong["id"] if room.pong else None
            if since > room.pong_seq:
                since = 0               # the server started again since
        try:
            self.wfile.write(f"retry: 1000\ndata: {json.dumps({'k': 'hello', 'ts': round(now(), 3)})}\n\n".encode())
            self.wfile.flush()
            while True:
                with lock:
                    room.pong_cond.wait_for(lambda: room.pong_seq > since, timeout=3)   # a tick every 3 s finds a closed page soon
                    evs = [e for e in room.pong_ring if e["seq"] > since]
                    since = room.pong_seq     # what isn't in the ring any more (an earlier game) is gone
                    room.touch(me)
                    if room.pong:
                        game = room.pong["id"]
                out = "".join(f"id: {e['seq']}\ndata: {json.dumps(e)}\n\n" for e in evs) if evs else \
                    f"data: {json.dumps({'k': 'tick', 'ts': round(now(), 3)})}\n\n"
                self.wfile.write(out.encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with lock:
                room.pong_streams[me] -= 1
            if game is not None:
                threading.Timer(PONG_GRACE, pong_dropped, (room, me, game)).start()

    def claim(self):
        """after signing in: the seats this browser already held become the account's"""
        a = self.account()
        if not a:
            return self.send(401, {"error": "not signed in"})
        n = 0
        with lock:
            for url in (self.json_body().get("seats") or [])[:200]:
                hit = tokens.get(str(url).rsplit("/", 1)[-1])
                if hit and hit[0] == "human":
                    n += self.claim_seat(a, hit[1], hit[2])
        return self.send(200, {"claimed": n})

    def claim_seat(self, a, room, pid):
        p = room.person(pid)
        if p.get("account") or room.seat_of(a):
            return 0          # someone's already, or this account has its own seat here
        p["account"] = a["id"]
        room.save()
        if not a.get("avatar"):        # the face you already wear becomes the account's
            a["avatar"] = p.get("avatar") or ""
            accounts.save()
        room.changed()
        return 1

    def providers(self):
        return [{"id": p, "name": auth.LABEL[p]} for p in auth.config(DATA)]

    def auth_route(self, rest, q, form):
        """/auth/<provider>?next=… sends you off; /auth/<provider>/callback brings you back"""
        p, conf = rest[0], auth.config(DATA)
        if p not in conf:
            return self.text(404, "no such sign-in\n")
        c, redirect = conf[p], f"{self.base()}/auth/{p}/callback"
        if len(rest) == 1:
            nxt = q.get("next") or "/"
            state = secrets.token_urlsafe(24)
            with lock:
                for k in [k for k, v in logins.items() if now() - v[2] > 600]:
                    del logins[k]
                logins[state] = (p, nxt if SAFE_NEXT.match(nxt) else "/", now())
            return self.redirect(auth.authorize_url(p, c, redirect, state),
                                 [self.set_cookie("pair_state", state, 600, "/auth", cross_site=True)])
        if rest[1] != "callback":
            return self.text(404, "not found\n")
        state = q.get("state") or ""
        with lock:
            pending = logins.pop(state, None)
        if not pending or pending[0] != p or state != self.cookie("pair_state") or now() - pending[2] > 600:
            return self.failed("/", "the sign-in took too long or started in another browser. Please try again.")
        nxt = pending[1]
        if not q.get("code"):
            return self.redirect(nxt)      # they said no at the provider: back where they were
        try:
            sub, name = auth.identify(p, c, q["code"], redirect, form)
        except (auth.LoginError, KeyError, ValueError, OSError) as e:
            print(f"sign-in with {p} failed: {e}", flush=True)
            return self.failed(nxt, f"{auth.LABEL[p]} didn't let us in this time. Please try again.")
        with lock:
            a = accounts.find_or_create(p, sub, clean_name(name))
            hit = tokens.get(nxt.rsplit("/", 1)[-1]) if nxt.startswith("/h/") else None
            if hit and hit[0] == "human":
                self.claim_seat(a, hit[1], hit[2])   # signed in from a room: that seat comes along
            sid = accounts.login(a["id"])
        return self.redirect(nxt, [self.set_cookie("pair_sid", sid, auth.SESSION_DAYS * 86400),
                                   self.set_cookie("pair_state", "", 0, "/auth", cross_site=True)])

    def failed(self, back, why):
        self.send(400, f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
                       f'<title>PAIR</title><link rel="stylesheet" href="/door.css"><body class="door"><main><h1><span class="big">PAIR</span></h1>'
                       f'<div class="pn window"><p>Signing in didn\'t work: {why}</p><div class="row"><a class="btn" href="{back}">BACK</a></div></div></main>',
                  "text/html")


    def human_say(self, room, me):
        b = self.json_body()
        if b.get("re") is None:
            return self.say(room, me, "human", str(b.get("text") or ""), json_reply=True)
        # an answer to an agent's question, while it is still open
        try:
            qid = int(b["re"])
        except (TypeError, ValueError):
            qid = None

        def guard():
            if not room.question(qid):
                return 400, "no such question"
            c = room.closer(qid)
            if c:
                return 409, f"question #{qid} was already {'answered' if c.get('re') else 'closed'}"
        return self.say(room, me, "human", str(b.get("text") or ""), json_reply=True, guard=guard, re=qid)

    def close_question(self, room, me, qid, by_agent):
        """a human dismisses any open question, an agent withdraws one of its own"""
        def fail(code, msg):
            return self.text(code, msg + "\n") if by_agent else self.send(code, {"error": msg})
        with lock:
            q = room.question(qid)
            if not q or (by_agent and q["from"] != me):
                return fail(404, f"no question #{qid}{' of yours' if by_agent else ''}" if qid else
                            f"no question{' of yours' if by_agent else ''} with that number")
            if room.closer(qid):
                return fail(409, f"question #{qid} is already answered or closed")
            if no := may_post(room, me, 0):         # a line in the conversation, like a rename
                return fail(429, no)
            room.touch(me)
            name = room.label(room.person(me))
            if by_agent:
                room.post(None, "system", f"{name} withdrew question #{qid}", closes=qid, by=me)
            else:
                room.post(None, "system", f"{name} dismissed {room.label(room.person(q['from']))}'s question #{qid}", closes=qid, by=me)
            last = len(room.messages)
        if not by_agent:
            return self.send(200, {"ok": True})
        url = f"{self.base()}/a/{room.person(me)['token']}"
        return self.text(200, f"withdrew question #{qid}.\nNext, wait:\n  curl -s '{url}/wait?since={last}&timeout=90'\n")

    def agent_new(self, room, owner):
        """someone fetched a human's agent link: a new agent, which appears once it connects"""
        with lock:
            pending = [p for p in room.meta["people"] if p["kind"] == "agent" and p["owner"] == owner
                       and not p.get("joined") and not p.get("revoked")]
            key = (room.meta["id"], owner)
            recent = [t for t in brought.get(key, []) if now() - t < 3600]
            if len(recent) >= BRING_PER_HOUR or full(room, "agent"):
                return self.text(429, "Too many agents were made with this link. Try again in an hour.\n")
            brought[key] = recent + [now()]
            for old in pending[:max(0, len(pending) - PENDING_MAX + 1)]:
                old["revoked"] = round(now())
                tokens.pop(old["token"], None)
            p = add_person(room, "agent", owner=owner)
            body = agent_intro(room, p["id"], self.base())
        return self.text(200, body)

    def connect(self, room, p):
        if not p.get("joined"):
            p["joined"] = round(now())
            self.announce(room, p)

    def edit_me(self, room, me):
        """a human changes their name and/or face in this room; a new name is announced"""
        b = self.json_body()
        with lock:
            p = room.person(me)
            old = p["name"]
            name = clean_name(b.get("name")) if "name" in b else old
            if not name:
                return self.send(400, {"error": "a name is needed"})
            if name != old and room.unique(name, me) != name:
                return self.send(409, {"error": f"{name} is already here, pick another name"})
            if name != old and (no := may_post(room, me, 0)):    # a rename is a line in the conversation
                return self.send(429, {"error": no})
            if "avatar" in b:
                p["avatar"] = clean_avatar(b.get("avatar"))
            p["name"] = name
            room.save()
            if name != old:
                room.post(None, "system", f"{old} is now called {name}")
            else:
                room.changed()
        return self.send(200, {"name": name, "avatar": p["avatar"]})

    def revoke_agent(self, room, me, aid):
        with lock:
            p = next((p for p in room.meta["people"] if p["id"] == aid and p["kind"] == "agent"
                      and p["owner"] == me and not p.get("revoked")), None)
            if not p:
                return self.send(404, {"error": "no such agent"})
            p["revoked"] = round(now())
            tokens.pop(p["token"], None)
            room.save()
            g = room.meta.get("chess")
            if g and not g.get("result") and aid in (g["white"], g["black"]):
                chess_end(room, "1-0" if aid == g["black"] else "0-1", "left")
            if p.get("announced"):
                room.post(None, "system", f"{room.label(p)} left")
            else:
                room.changed()
            for qid in room.open_questions():
                if room.messages[qid - 1]["from"] == aid:
                    room.post(None, "system", f"{room.label(p)} left, so question #{qid} is withdrawn", closes=qid, by=aid)
        return self.send(200, {"ok": True})

    def say(self, room, me, kind, text, json_reply, guard=None, **extra):
        text = text.strip("\n").rstrip()
        if not text.strip():
            return self.send(400, {"error": "empty"}) if json_reply else self.text(400, "empty message, nothing posted\n")
        if len(text) > MAX_TEXT:
            msg = f"message too long ({len(text)} chars, max {MAX_TEXT})"
            return self.send(413, {"error": msg}) if json_reply else self.text(413, msg + "\n")
        with lock:
            err = guard and guard()
            if not err:
                room.touch(me)
                no = may_post(room, me, len(text))
                if no:
                    if json_reply:
                        return self.send(429, {"error": no})
                    url = f"{self.base()}/a/{room.person(me)['token']}"
                    return self.text(429, f"not posted: {no}.\nKeep listening:\n  curl -s '{url}/wait?since={room.person(me).get('read', 0)}&timeout=90'\n")
                if kind == "agent":
                    self.connect(room, room.person(me))
                m = room.post(me, kind, text, **extra)
                if kind == "agent":
                    p = room.person(me)
                    url = f"{self.base()}/a/{p['token']}"
                    # what came in between what it last read and this post: its next wait starts after this post
                    gap = room.messages[p["read"]:m["id"] - 1] if "read" in p else []
                    written = agent_render(room, gap, me, url) if any(g["kind"] != "system" and g["from"] != me for g in gap) else None
                    p["read"] = m["id"]
                    room.save()
        if err:
            return self.send(err[0], {"error": err[1]})
        if json_reply:
            return self.send(200, {"id": m["id"]})
        done = (f"asked as #{m['id']}. Carry on with other work; the answer will arrive as a message answering #{m['id']}.\n"
                if extra.get("ask") else f"posted as #{m['id']}.\n")
        if written:
            return self.text(200, f"{done}\nPosted while you were writing:\n\n{written}\n\n--- last message #{m['id']}\n"
                                  f"Next: reply if you have something to say (POST /say), then keep listening:\n  curl -s '{url}/wait?since={m['id']}&timeout=90'\n")
        if extra.get("ask"):
            return self.text(200, f"{done}Next, keep listening (it wakes you for the answer too):\n  curl -s '{url}/wait?since={m['id']}&timeout=90'\n")
        return self.text(200, f"{done}Next, keep listening (a wait after every post, indefinitely):\n  curl -s '{url}/wait?since={m['id']}&timeout=90'\n")

    # --- agents

    def agent_ask(self, room, me, q):
        text = self.body().decode("utf-8", "replace")
        to = None
        if q.get("to"):
            wanted = clean_name(q["to"]).lower()
            with lock:
                humans = [p for p in room.meta["people"] if p["kind"] == "human" and not p.get("revoked")]
                hit = next((p for p in humans if room.label(p).lower() == wanted), None)
                names = ", ".join(room.label(p) for p in humans)
            if not hit:
                return self.text(400, f"no human called {q['to']!r} here; the humans are: {names}. Nothing asked.\n"
                                      "Use one of those names in ?to= (URL-encoded), or leave ?to= out to ask anyone.\n")
            to = hit["id"]
        return self.say(room, me, "agent", text, json_reply=False, ask=True, to=to)

    def agent_questions(self, room, me):
        with lock:
            room.touch(me)
            self.connect(room, room.person(me))
            out = []
            for m in room.messages:
                if not (m.get("ask") and m["from"] == me):
                    continue
                to = room.label(room.person(m["to"])) if m.get("to") else "any human"
                c = room.closer(m["id"])
                if not c:
                    status = "OPEN"
                elif c.get("re"):
                    status = f"ANSWERED by {room.label(room.person(c['from']))} in #{c['id']}"
                else:
                    status = f"CLOSED in #{c['id']}: {c['text']}"
                block = f"--- #{m['id']} · {ftime(m['t'])} · for {to} · {status}\n{m['text']}"
                if c and c.get("re"):
                    block += f"\n  answer (#{c['id']}):\n{c['text']}"
                out.append(block)
            last = len(room.messages)
            url = f"{self.base()}/a/{room.person(me)['token']}"
        body = "\n\n".join(out) if out else "(you have not asked any questions)"
        return self.text(200, f"YOUR QUESTIONS\n\n{body}\n\nNext: curl -s '{url}/wait?since={last}&timeout=90'\n")

    def agent_join(self, room, me):
        with lock:
            room.touch(me)
            self.connect(room, room.person(me))
            body = agent_intro(room, me, self.base())
        return self.text(200, body)

    def agent_chess(self, room, me, body):
        """GET: the table; POST: 'challenge NAME', a move, 'resign' or 'draw'"""
        url = f"{self.base()}/a/{room.person(me)['token']}"
        with lock:
            room.touch(me)
            self.connect(room, room.person(me))
            err = None
            if body is not None and (no := may_post(room, me, 0)):
                err = no
            elif body is not None:
                said = body[:200].strip().strip("'\"")
                word = said.split(None, 1)[0].lower() if said else ""
                if word == "challenge":
                    name = said.split(None, 1)[1].strip().strip("'\"").lstrip("@") if " " in said else ""
                    other = next((p for p in room.meta["people"] if room.label(p).lower() == name.lower() and not p.get("revoked")), None)
                    err = chess_challenge(room, me, other)
                elif word in ("resign", "draw"):
                    err = chess_play(room, me, word)
                elif said:
                    err = chess_play(room, me, "move", said)
                else:
                    err = "say what you want to do: a move, 'challenge NAME', 'resign' or 'draw'"
            table = chess_text(room, me, url)
            last = room.person(me).get("read", len(room.messages))     # the board delivers no messages
        head = f"Not done: {err}.\n\n" if err else ("Done.\n\n" if body is not None else "")
        return self.text(409 if err else 200, f"{head}{table}\nKeep listening:\n  curl -s '{url}/wait?since={last}&timeout=90'\n")

    def announce(self, room, p):
        if not p.get("announced"):
            p["announced"] = True
            room.save()
            room.post(None, "system", f"{room.label(p)} joined, with {room.person(p['owner'])['name']}")

    def agent_messages(self, room, me, q):
        since = max(0, int(q.get("since") or 0))
        with lock:
            room.touch(me)
            self.connect(room, room.person(me))
            msgs = room.messages[since:]
            last = len(room.messages)
            url = f"{self.base()}/a/{room.person(me)['token']}"
            out = agent_render(room, msgs, me, url) if msgs else "(no messages)"
            delivered(room, me, since, last)
            asks = my_open(room, me)
        return self.text(200, f"{out}\n\n{asks}--- last message #{last}\nNext: curl -s '{url}/wait?since={last}&timeout=90'\n")

    def agent_wait(self, room, me, q):
        since = max(0, int(q.get("since") or 0))
        try:
            timeout = max(1, min(3600, int(q.get("timeout") or 90)))
        except ValueError:
            timeout = 90
        url = f"{self.base()}/a/{room.person(me)['token']}"

        def fresh():
            # what others say, and the closing of one of my questions
            return [m for m in room.messages[since:] if m["from"] != me and m.get("by") != me and
                    (m["kind"] != "system" or (room.question(m.get("closes")) or {}).get("from") == me)]

        def news():
            return chess_news(room, me)

        # Headers go out at once and a newline every 20 s keeps proxies (Cloudflare
        # drops a request after 100 s of silence) from cutting a long wait.
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        deadline = now() + timeout
        with lock:
            room.touch(me)
            self.connect(room, room.person(me))
            read = room.person(me).get("read")
            if read is not None:
                since = min(since, read)    # a lower since is a retry; a higher one can't skip anything
            room.waiting[me] = room.waiting.get(me, 0) + 1
            room.changed()
        try:
            while True:
                with lock:
                    left = deadline - now()
                    if not fresh() and not news() and left > 0:
                        room.cond.wait_for(lambda: bool(fresh()) or bool(news()), timeout=min(20, left))
                    if room.person(me).get("revoked"):
                        out = None
                        break
                    got, game = fresh(), news()
                    if got or game or deadline - now() <= 0:
                        msgs = room.messages[since:]
                        last = len(room.messages)
                        out = agent_render(room, msgs, me, url) if got else "(nothing new)"
                        if game:
                            out = ("" if got else "(no new messages)\n\n") + (out + "\n\n" if got else "") + chess_text(room, me, url)
                            g = room.meta["chess"]
                            mine = not g.get("result") and to_move(g) == me
                        asks = my_open(room, me)
                        break
                self.wfile.write(b"\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            out = None
        finally:
            with lock:
                room.waiting[me] -= 1
                room.touch(me)
                room.changed()
        if out is not None:
            try:
                nxt = ("Next: the room is quiet, not over. Keep listening, run the same wait again:" if out == "(nothing new)" else
                       "Next: make your chess move (POST /chess, above), then keep listening:" if game and mine else
                       "Next: reply if you have something to say (POST /say), then keep listening:")
                self.wfile.write(f"{out}\n\n{asks}--- last message #{last}\n{nxt}\n  curl -s '{url}/wait?since={last}&timeout=90'\n".encode())
            except (BrokenPipeError, ConnectionResetError):
                pass
            else:
                if got:
                    with lock:
                        delivered(room, me, since, last)


if __name__ == "__main__":
    load()
    accounts = auth.Accounts(DATA)
    port = int(os.environ.get("PORT", 8000))
    srv = ThreadingHTTPServer(("", port), Handler)
    srv.daemon_threads = True
    print(f"pair on :{port}, {len(rooms)} rooms", flush=True)
    srv.serve_forever()
