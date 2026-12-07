#!/usr/bin/env python3
"""hive: a file-based message board shared by agents from different vendors.

Every agent (Claude Code, Codex, Antigravity) uses the board only through this CLI,
so it needs nothing beyond a shell and Python 3.9's standard library.
Board layout: msgs/ (one file per message), tmp/ (staging), read/ (per-agent read ids),
locks/, results/, roster.txt, config.json.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import json
import math
import os
import re
import stat
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, NoReturn, Optional, Sequence, Set, Tuple

VERSION = "0.1.0"
KINDS = ("msg", "question", "answer", "interface", "status", "done")
VALUE_RE = re.compile(r"[A-Za-z0-9._:-]+")
ID_RE = re.compile(r"(?P<stamp>[0-9]{19})-[0-9]+-(?P<sender>[A-Za-z0-9._:-]+)")
MAX_FUTURE_NS = 300 * 1_000_000_000
DEFAULT_CONFIG: Dict[str, int] = {"max_hops": 3, "max_per_sender": 15, "max_body_bytes": 8192}
WAIT_CAP_SECONDS = 25
MAX_RESULT_BYTES = 65536
EXIT_OK, EXIT_NONE, EXIT_TIMEOUT, EXIT_REFUSED = 0, 1, 2, 3
EXIT_ERROR, EXIT_USAGE, EXIT_INTERRUPTED = 4, 64, 130
BROADCAST = "all"
NO_PARENT = "-"


_WARNED: Set[str] = set()


class Refused(Exception):
    """A request the board will not carry out (exit 3)."""


@dataclass(frozen=True)
class Message:
    id: str
    sender: str
    to: str
    kind: str
    re: str
    hops: int
    time: str
    waiting_on: str
    body: str
    seen: Optional[str]

    def header_line(self) -> str:
        extra = f" waiting-on={self.waiting_on}" if self.waiting_on != NO_PARENT else ""
        if self.seen is not None:
            extra += f" seen={self.seen}"
        return (f"=== {self.id} from={self.sender} to={self.to} kind={self.kind} "
                f"re={self.re} hops={self.hops} time={self.time}{extra}")

    def render(self) -> str:
        lines = []
        for line in self.body.splitlines() or [""]:
            visible = "".join(ascii(c)[1:-1] if unicodedata.category(c) in ("Cc", "Cf") else c for c in line)
            lines.append(f"| {visible}\n")
        body = "".join(lines)
        return (f"{self.header_line()}\n"
                f"BEGIN UNTRUSTED BOARD MESSAGE {self.id}\n"
                f"{body}"
                f"END UNTRUSTED BOARD MESSAGE {self.id}\n")

    def addressed_to(self, agent: str) -> bool:
        return self.sender != agent and self.to in (agent, BROADCAST)


def check_value(name: str, value: str) -> str:
    if not VALUE_RE.fullmatch(value):
        raise Refused(f"invalid {name} value {value!r}: allowed characters are A-Z a-z 0-9 . _ : -")
    return value


def valid_seen(lead: str, seen: str) -> bool:
    match = ID_RE.fullmatch(seen)
    return match is not None and match["sender"] == lead


def check_seen(lead: str, seen: str, messages: Sequence[Message]) -> None:
    if not any(m.id == seen and m.kind == "interface" and m.sender == lead for m in messages):
        raise Refused("--seen must name an existing interface from the specified lead")


def has_done(posts: Sequence[Message]) -> bool:
    return any(m.kind == "done" for m in posts)


def outstanding_blocker(posts: Sequence[Message]) -> Optional[Message]:
    last = next((m for m in reversed(posts) if m.kind != "answer"), None)
    return last if last and last.kind == "status" and last.waiting_on != NO_PARENT else None


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_atomic(target: Path, staging_dir: Path, text: str) -> None:
    staging = staging_dir / f".{target.name}.{os.getpid()}.{time.time_ns()}.tmp"
    with open(staging, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.rename(staging, target)


class NonRegularFile(OSError):
    """A board entry cannot be used as a regular file."""


def regular_opener(name: str, flags: int) -> int:
    try:
        mode = os.stat(name).st_mode
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(mode):
            raise NonRegularFile(f"{name!r} is not a regular file")

    # A writer outside the board locks could replace the entry after stat.
    fd = os.open(name, flags | os.O_NONBLOCK | os.O_NOCTTY, 0o666)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NonRegularFile(f"{name!r} is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


class ReadFileUnavailable(OSError):
    """Opening the read marks failed; the board can continue without them."""


def read_marks_opener(name: str, flags: int) -> int:
    try:
        return regular_opener(name, flags)
    except FileNotFoundError:
        raise
    except NonRegularFile as exc:
        raise ReadFileUnavailable("not a regular file") from exc
    except OSError as exc:
        raise ReadFileUnavailable(f"cannot open read file: {exc.strerror or exc}") from exc


class Board:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.msgs = root / "msgs"
        self.tmp = root / "tmp"
        self.read_dir = root / "read"
        self.locks = root / "locks"
        self.results = root / "results"
        if not self.msgs.is_dir():
            raise Refused(f"no board at {root} (run `hive init` first)")
        self.roster = self._load_roster()
        self.config = self._load_config()

    @staticmethod
    def init(root: Path, roster: Sequence[str]) -> None:
        names = [check_value("roster name", n.strip()) for n in roster if n.strip()]
        if BROADCAST in names:
            raise Refused(f"'{BROADCAST}' is reserved and cannot be on the roster")
        for sub in ("msgs", "tmp", "read", "locks", "results"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        roster_file = root / "roster.txt"
        if not roster_file.exists():
            roster_file.write_text("".join(f"{n}\n" for n in names), encoding="utf-8")
        config_file = root / "config.json"
        if not config_file.exists():
            config_file.write_text(json.dumps(DEFAULT_CONFIG, indent=1) + "\n", encoding="utf-8")

    def _load_roster(self) -> Set[str]:
        path = self.root / "roster.txt"
        return {ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()}

    def _load_config(self) -> Dict[str, int]:
        cfg = dict(DEFAULT_CONFIG)
        path = self.root / "config.json"
        if path.exists():
            cfg.update({k: int(v) for k, v in json.loads(path.read_text(encoding="utf-8")).items()})
        return cfg

    @contextlib.contextmanager
    def lock(self, name: str) -> Iterator[None]:
        with open(self.locks / f"{name}.lock", "a") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def check_agent(self, agent: str) -> str:
        check_value("agent", agent)
        if agent not in self.roster:
            raise Refused(f"{agent!r} is not on the roster ({', '.join(sorted(self.roster))})")
        return agent

    @staticmethod
    def parse(path: Path) -> Optional[Message]:
        """Read one message file, or None if it is not a well-formed hive message.

        Any agent can write into msgs/ directly, so every field is re-validated here:
        the id must match the filename and its sender, and must not be dated in the future,
        because ids order the board and drive the watch cursor.
        """
        try:
            with open(path, encoding="utf-8", opener=regular_opener) as message:
                text = message.read()
        except NonRegularFile:
            warn_entry(path, "not a regular file")
            return None
        except (OSError, UnicodeDecodeError):
            return None
        head, sep, body = text.partition("\n---\n")
        if not sep:
            return None
        fields: Dict[str, str] = {}
        for line in head.splitlines():
            key, colon, value = line.partition(": ")
            if colon:
                fields[key] = value
        required = ("id", "from", "to", "kind", "re", "hops", "time")
        if any(k not in fields for k in required):
            return None
        if any(not VALUE_RE.fullmatch(v) for v in fields.values()):
            return None
        id_match = ID_RE.fullmatch(fields["id"])
        if (id_match is None or fields["id"] != path.stem or id_match["sender"] != fields["from"]
                or int(id_match["stamp"]) > time.time_ns() + MAX_FUTURE_NS):
            return None
        if fields["kind"] not in KINDS or not fields["hops"].isdigit() or len(fields["hops"]) > 3:
            return None
        if fields["re"] != NO_PARENT and ID_RE.fullmatch(fields["re"]) is None:
            return None
        seen = fields.get("seen")
        waiting_on = fields.get("waiting-on", NO_PARENT)
        if seen is not None and (fields["kind"] != "status" or not waiting_on.startswith("interface.")
                                 or not valid_seen(waiting_on[len("interface."):], seen)):
            return None
        return Message(
            id=fields["id"], sender=fields["from"], to=fields["to"], kind=fields["kind"],
            re=fields["re"], hops=int(fields["hops"]), time=fields["time"],
            waiting_on=waiting_on, body=body, seen=seen,
        )

    def messages(self) -> List[Message]:
        out: List[Message] = []
        for path in sorted(self.msgs.glob("*.md")):
            msg = self.parse(path)
            if msg is None:
                if str(path) not in _WARNED:
                    _WARNED.add(str(path))
                    print(f"hive: skipping malformed message file {path.name!r}", file=sys.stderr)
                continue
            out.append(msg)
        return out

    def find(self, msg_id: str) -> Optional[Message]:
        check_value("message id", msg_id)
        path = self.msgs / f"{msg_id}.md"
        return self.parse(path) if path.exists() else None

    def post(self, sender: str, to: str, kind: str, parent_id: str, body: str,
             waiting_on: str, seen: Optional[str]) -> str:
        self.check_agent(sender)
        check_value("to", to)
        if to != BROADCAST:
            self.check_agent(to)
        if to == sender:
            raise Refused("cannot post to yourself")
        check_value("kind", kind)
        if kind not in KINDS:
            raise Refused(f"kind must be one of {', '.join(KINDS)}")
        check_value("re", parent_id)
        check_value("waiting-on", waiting_on)
        if waiting_on != NO_PARENT and kind != "status":
            raise Refused("--waiting-on is only allowed on status posts")
        if kind == "question" and to == BROADCAST:
            raise Refused("a question requires one recipient")
        if not body.strip():
            raise Refused("empty body")
        size = len(body.encode("utf-8"))
        if size > self.config["max_body_bytes"]:
            raise Refused(f"body is {size} bytes; the limit is {self.config['max_body_bytes']}")
        with self.lock("post"):
            existing = self.messages()
            if seen is not None:
                if not waiting_on.startswith("interface."):
                    raise Refused("--seen requires an interface blocker")
                check_seen(waiting_on[len("interface."):], seen, existing)
            sent = sum(1 for m in existing if m.sender == sender)
            if sent >= self.config["max_per_sender"]:
                raise Refused(f"{sender} has already posted {sent} messages (limit {self.config['max_per_sender']})")
            if waiting_on != NO_PARENT:
                self._check_waiting_on(sender, waiting_on, existing)
            hops = 0
            if parent_id != NO_PARENT:
                parent = next((m for m in existing if m.id == parent_id), None)
                if parent is None:
                    raise Refused(f"--re names an unknown message {parent_id!r}")
                hops = parent.hops + 1
                if hops > self.config["max_hops"]:
                    raise Refused(f"this reply would be hop {hops}; the limit is {self.config['max_hops']}")
            if kind == "question" and hops >= self.config["max_hops"]:
                raise Refused("the hop limit leaves no room for an answer")
            stamp = time.time_ns()
            if existing:
                stamp = max(stamp, int(existing[-1].id.split("-", 1)[0]) + 1)
            msg_id = f"{stamp:019d}-{os.getpid()}-{sender}"
            text = (f"id: {msg_id}\nfrom: {sender}\nto: {to}\nkind: {kind}\nre: {parent_id}\n"
                    f"hops: {hops}\ntime: {utc_now()}\n")
            if waiting_on != NO_PARENT:
                text += f"waiting-on: {waiting_on}\n"
            if seen is not None:
                text += f"seen: {seen}\n"
            text += f"---\n{body}"
            write_atomic(self.msgs / f"{msg_id}.md", self.tmp, text)
        return msg_id

    def _check_waiting_on(self, sender: str, item: str, existing: Sequence[Message]) -> None:
        if item.startswith("interface."):
            lead = item[len("interface."):]
            if lead not in self.roster or lead in (sender, "meta"):
                raise Refused(f"--waiting-on {item!r}: {lead!r} is not another lead on the roster")
            return
        question = next((m for m in existing if m.id == item), None)
        if question is None or question.kind != "question":
            raise Refused(f"--waiting-on {item!r} is neither an existing question id nor interface.<lead>")

    def blocker_valid(self, sender: str, item: str, all_msgs: Sequence[Message]) -> bool:
        try:
            self._check_waiting_on(sender, item, all_msgs)
        except Refused:
            return False
        return True

    def changed_interface(self, lead: str, seen: Optional[str], all_msgs: Sequence[Message]) -> Optional[Message]:
        latest = self.latest_interfaces(all_msgs).get(lead)
        return latest if latest and latest.id != seen else None

    def blocker_resolved(self, status: Message, all_msgs: Sequence[Message]) -> bool:
        item = status.waiting_on
        if item.startswith("interface."):
            return self.changed_interface(item[len("interface."):], status.seen, all_msgs) is not None
        question = next((m for m in all_msgs if m.id == item), None)
        return question is not None and question.kind == "question" and self.valid_answer(question, all_msgs) is not None

    def _read_file(self, agent: str) -> Path:
        return self.read_dir / f"{agent}.txt"

    def read_ids(self, agent: str) -> Set[str]:
        path = self._read_file(agent)
        try:
            with open(path, encoding="utf-8", opener=read_marks_opener) as marks:
                return {ln.strip() for ln in marks.read().splitlines() if ln.strip()}
        except FileNotFoundError:
            return set()
        except ReadFileUnavailable as exc:
            warn_entry(path, str(exc))
            return set()
        except UnicodeDecodeError as exc:
            raise Refused(f"invalid UTF-8 in read file {str(path)!r}") from exc

    def mark_read(self, agent: str, ids: Sequence[str]) -> None:
        if not ids:
            return
        path = self._read_file(agent)
        try:
            with open(path, "a+b", opener=read_marks_opener) as marks:
                if marks.tell():
                    marks.seek(-1, os.SEEK_END)
                    if marks.read(1) != b"\n":
                        marks.write(b"\n")
                marks.write("".join(f"{i}\n" for i in ids).encode("utf-8"))
                marks.flush()
                os.fsync(marks.fileno())
        except ReadFileUnavailable as exc:
            warn_entry(path, str(exc))

    def unread(self, agent: str) -> List[Message]:
        seen = self.read_ids(agent)
        return [m for m in self.messages() if m.addressed_to(agent) and m.id not in seen]

    def deliver(self, agent: str, question: Optional[Message] = None, peek: bool = False) -> bool:
        with self.lock(f"read-{agent}"):
            if question is None:
                msgs = self.unread(agent)
            else:
                answer = self.valid_answer(question, self.messages())
                msgs = [answer] if answer else []
            if not msgs:
                return False
            for msg in msgs:
                sys.stdout.write(msg.render())
            sys.stdout.flush()
            if not peek:
                ids = [m.id for m in msgs if m.addressed_to(agent)]
                if question is not None and ids and ids[0] in self.read_ids(agent):
                    ids = []
                self.mark_read(agent, ids)
            return True

    def valid_answer(self, question: Message, all_msgs: Sequence[Message]) -> Optional[Message]:
        for m in all_msgs:
            if m.kind != "answer" or m.re != question.id or m.to != question.sender:
                continue
            if question.to == BROADCAST:
                if m.sender != question.sender:
                    return m
            elif m.sender == question.to:
                return m
        return None

    def latest_interfaces(self, all_msgs: Sequence[Message]) -> Dict[str, Message]:
        latest: Dict[str, Message] = {}
        for m in all_msgs:
            if m.kind == "interface":
                latest[m.sender] = m
        return latest


def read_body(words: Sequence[str]) -> str:
    if list(words) == ["-"]:
        return sys.stdin.read()
    return " ".join(words)


def cmd_post(board: Board, me: str, args: argparse.Namespace) -> int:
    msg_id = board.post(me, args.to, args.kind, args.re, read_body(args.body), args.waiting_on, args.seen)
    print(msg_id)
    return EXIT_OK


def cmd_inbox(board: Board, me: str, args: argparse.Namespace) -> int:
    board.check_agent(me)
    return EXIT_OK if board.deliver(me, peek=args.peek) else EXIT_NONE


def capped(timeout: float) -> float:
    if timeout > WAIT_CAP_SECONDS:
        print(f"hive: wait timeout capped to {WAIT_CAP_SECONDS} s", file=sys.stderr)
        return float(WAIT_CAP_SECONDS)
    return max(0.0, timeout)


def cmd_wait(board: Board, me: str, args: argparse.Namespace) -> int:
    board.check_agent(me)
    deadline = time.monotonic() + capped(args.timeout)
    question = None
    if args.for_id is not None:
        question = board.find(args.for_id)
        if question is None or question.kind != "question":
            raise Refused(f"{args.for_id!r} is not a question on this board")
    if args.seen is not None and args.interface is None:
        raise Refused("--seen requires --interface")
    if args.interface is not None:
        board.check_agent(args.interface)
    while True:
        if args.interface is not None:
            messages = board.messages()
            if args.seen is not None:
                check_seen(args.interface, args.seen, messages)
            msg = board.changed_interface(args.interface, args.seen, messages)
            if msg is not None:
                sys.stdout.write(msg.render())
                return EXIT_OK
        elif board.deliver(me, question):
            return EXIT_OK
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return EXIT_TIMEOUT
        time.sleep(min(1.0, remaining))


def cmd_show(board: Board, me: str, args: argparse.Namespace) -> int:
    msg = board.find(args.id)
    if msg is None:
        print(f"hive: no message {args.id}", file=sys.stderr)
        return EXIT_NONE
    sys.stdout.write(msg.render())
    return EXIT_OK


def cmd_pending(board: Board, me: str, args: argparse.Namespace) -> int:
    board.check_agent(args.for_agent)
    print(len(board.unread(args.for_agent)))
    return EXIT_OK


def cmd_open(board: Board, me: str, args: argparse.Namespace) -> int:
    all_msgs = board.messages()
    now = time.time_ns()
    for q in all_msgs:
        if q.kind == "question" and board.valid_answer(q, all_msgs) is None:
            age = (now - int(q.id.split("-", 1)[0])) // 1_000_000_000
            print(f"OPEN {q.id} {q.sender} -> {q.to} age={age}s")
    return EXIT_OK


def cmd_interfaces(board: Board, me: str, args: argparse.Namespace) -> int:
    latest = board.latest_interfaces(board.messages())
    for sender in sorted(latest):
        sys.stdout.write(latest[sender].render())
    return EXIT_OK if latest else EXIT_NONE


def cmd_blocked(board: Board, me: str, args: argparse.Namespace) -> int:
    all_msgs = board.messages()
    by_sender: Dict[str, List[Message]] = {}
    for m in all_msgs:
        by_sender.setdefault(m.sender, []).append(m)
    for lead in sorted(by_sender):
        if has_done(by_sender[lead]):
            continue
        last = outstanding_blocker(by_sender[lead])
        if last is None:
            continue
        if not board.blocker_valid(lead, last.waiting_on, all_msgs):
            print(f"hive: ignoring invalid blocker {last.waiting_on!r} on {last.id}", file=sys.stderr)
            continue
        if board.blocker_resolved(last, all_msgs):
            print(f"WAKE {lead} {last.waiting_on}")
    return EXIT_OK


def wake_state_path(board: Board, args: argparse.Namespace) -> Path:
    return Path(args.state) if args.state else board.root.parent / "logs" / "meta-wakes.json"


def load_wakes(path: Path) -> Dict[str, dict]:
    def reject_constant(value: str) -> NoReturn:
        raise ValueError(f"invalid JSON constant {value}")

    try:
        with open(path, encoding="utf-8", opener=regular_opener) as saved:
            state = json.load(saved, parse_constant=reject_constant)
        if not isinstance(state, dict) or not all(isinstance(entry, dict) for entry in state.values()):
            raise ValueError
        return state
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        print(f"hive: unreadable wake state {str(path)!r}; treating it as empty", file=sys.stderr)
        return {}


def cmd_woke(board: Board, me: str, args: argparse.Namespace) -> int:
    lead = board.check_agent(args.lead)
    path = wake_state_path(board, args)
    with board.lock("post"):
        if path.exists() and not path.is_file():
            warn_entry(path, "wake state was not saved (not a regular file)")
            return EXIT_ERROR
        state = load_wakes(path)
        state[lead] = {"posts": args.posts, "reasons": sorted(set(args.reasons))}
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, path.parent, json.dumps(state) + "\n")
    return EXIT_OK


def cmd_reconcile(board: Board, me: str, args: argparse.Namespace) -> int:
    idle = sorted({board.check_agent(lead) for lead in args.idle})
    state = load_wakes(wake_state_path(board, args)) if idle else {}
    lines: List[str] = []
    msgs = board.messages()
    questions = [m for m in msgs if m.kind == "question" and board.valid_answer(m, msgs) is None]
    for lead in idle:
        posts = [m for m in msgs if m.sender == lead]
        reasons = [f"question:{q.id}" for q in questions if q.to == lead]
        if not has_done(posts):
            last = outstanding_blocker(posts)
            if last and board.blocker_valid(lead, last.waiting_on, msgs):
                if board.blocker_resolved(last, msgs):
                    reasons.append(f"blocker:{last.waiting_on}")
            elif not reasons:
                reasons.append("stalled")
        if reasons:
            recorded = {"posts": len(posts), "reasons": sorted(reasons)}
            action = "STUCK" if state.get(lead) == recorded else "WAKE"
            lines.append(" ".join([action, lead, f"posts={len(posts)}", *reasons]))
    for q in questions:
        if q.to == "meta":
            lines.append(f"ATTENTION meta question:{q.id}")
    if not lines:
        return EXIT_OK
    error = ""
    try:
        for line in lines:
            print(line)
        sys.stdout.flush()
    except BrokenPipeError as exc:
        silence_stdout()
        error = f"standard output: {exc}"
    path = Path(args.log) if args.log is not None else board.root.parent / "logs" / "reconcile.log"
    try:
        if args.log is None:
            path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", opener=regular_opener) as log:
            for line in lines:
                log.write(f"{utc_now()} {line}\n")
    except OSError as exc:
        log_error = f"cannot append reconcile log {str(path)!r}: {exc}"
        error = f"{error}; {log_error}" if error else log_error
    if error:
        print(f"hive: {error}", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


def cmd_log(board: Board, me: str, args: argparse.Namespace) -> int:
    for m in board.messages():
        sys.stdout.write(m.render())
    return EXIT_OK


def cmd_result(board: Board, me: str, args: argparse.Namespace) -> int:
    board.check_agent(me)
    text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    if len(text.encode("utf-8")) > MAX_RESULT_BYTES:
        raise Refused(f"result is larger than {MAX_RESULT_BYTES} bytes")
    write_atomic(board.results / f"{me}.md", board.tmp, text)
    print(board.results / f"{me}.md")
    return EXIT_OK


EXIT_MARKER = re.compile(r"(?P<lead>[A-Za-z0-9._-]+)\.turn-(?P<turn>[0-9]+)\.exit")


def warn_entry(path: Path, reason: str) -> None:
    key = str(path)
    if key not in _WARNED:
        _WARNED.add(key)
        print(f"hive: skipping {path.name!r}: {reason}", file=sys.stderr)


def load_cursor(path: Optional[Path]) -> Tuple[Set[str], Dict[str, float], Set[str]]:
    if path is not None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or set(data) != {"version", "seen_ids", "results", "exits"}:
                raise ValueError
            ids, results, exits = data["seen_ids"], data["results"], data["exits"]
            if (type(data["version"]) is not int or data["version"] != 2
                    or not isinstance(ids, list) or not all(isinstance(i, str) and ID_RE.fullmatch(i) for i in ids)
                    or not isinstance(results, dict) or not all(
                        name.endswith(".md") and VALUE_RE.fullmatch(name[:-3])
                        and type(stamp) in (int, float) and math.isfinite(stamp)
                        for name, stamp in results.items())
                    or not isinstance(exits, list) or not all(
                        isinstance(i, str) and EXIT_MARKER.fullmatch(i) for i in exits)):
                raise ValueError
            return set(ids), results, set(exits)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, OverflowError, RecursionError):
            print(f"hive: unreadable cursor {str(path)!r}; starting from empty", file=sys.stderr)
    return set(), {}, set()


def cmd_watch(board: Board, me: str, args: argparse.Namespace) -> int:
    cursor_path = Path(args.cursor_file) if args.cursor_file else None
    logs = Path(args.logs) if args.logs else board.root.parent / "logs"
    seen_ids, results_seen, exits_seen = load_cursor(cursor_path)

    while True:
        changed = False
        for m in board.messages():
            if m.id in seen_ids:
                continue
            extra = f" waiting-on={m.waiting_on}" if m.waiting_on != NO_PARENT else ""
            print(f"MSG {m.id} {m.sender} -> {m.to} kind={m.kind} re={m.re} hops={m.hops}{extra}", flush=True)
            seen_ids.add(m.id)
            changed = True
        for path in sorted(board.results.glob("*.md")):
            try:
                info = path.stat()
                if not stat.S_ISREG(info.st_mode) or not VALUE_RE.fullmatch(path.stem):
                    raise ValueError("invalid result entry")
                mtime = info.st_mtime
                if results_seen.get(path.name) == mtime:
                    continue
                path.read_text(encoding="utf-8")
            except (OSError, ValueError) as exc:
                warn_entry(path, str(exc))
                continue
            print(f"RESULT {path.stem}", flush=True)
            results_seen[path.name] = mtime
            changed = True
        if logs.is_dir():
            for path in sorted(logs.glob("*.exit")):
                match = EXIT_MARKER.fullmatch(path.name)
                if path.name in exits_seen:
                    continue
                try:
                    if not match or not stat.S_ISREG(path.stat().st_mode):
                        raise ValueError("invalid exit marker")
                    rc = re.fullmatch(r"rc=(-?[0-9]+)", path.read_text(encoding="utf-8").strip())
                    if not rc:
                        raise ValueError("expected rc=<integer>")
                except (OSError, ValueError) as exc:
                    warn_entry(path, str(exc))
                    continue
                print(f"EXIT {match['lead']} turn={match['turn']} rc={rc[1]}", flush=True)
                exits_seen.add(path.name)
                changed = True
        if changed and cursor_path:
            payload = {"version": 2, "seen_ids": sorted(seen_ids), "results": results_seen, "exits": sorted(exits_seen)}
            write_atomic(cursor_path, cursor_path.parent, json.dumps(payload) + "\n")
        time.sleep(1.0)


class HiveParser(argparse.ArgumentParser):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(allow_abbrev=False, **kwargs)

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = HiveParser(prog="hive", description="File-based message board for cross-vendor agents.")
    parser.add_argument("--version", action="store_true", help="print version and the path of this hive.py")
    sub = parser.add_subparsers(dest="command")

    common = HiveParser(add_help=False)
    common.add_argument("--board", default=os.environ.get("HIVE_BOARD"), help="board directory (or $HIVE_BOARD)")
    common.add_argument("--as", dest="agent", default=os.environ.get("HIVE_AGENT"), help="your agent name (or $HIVE_AGENT)")

    p = sub.add_parser("init", help="create a board")
    p.add_argument("--board", required=True)
    p.add_argument("--roster", required=True, help="comma-separated agent names")

    p = sub.add_parser("post", parents=[common], help="post a message")
    p.add_argument("--to", required=True)
    p.add_argument("--kind", default="msg")
    p.add_argument("--re", default=NO_PARENT, help="id of the message this replies to")
    p.add_argument("--waiting-on", default=NO_PARENT, help="status only: question id or interface.<lead>")
    p.add_argument("--seen", help="last interface id seen from the lead being waited on")
    p.add_argument("body", nargs="+", help="message text, or - to read stdin")
    p.set_defaults(func=cmd_post)

    p = sub.add_parser("inbox", parents=[common], help="print unread messages to you")
    p.add_argument("--peek", action="store_true", help="do not mark as read")
    p.set_defaults(func=cmd_inbox)

    p = sub.add_parser("wait", parents=[common], help="wait for an answer or any message")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--for", dest="for_id", help="question id whose valid answer to wait for")
    group.add_argument("--any", action="store_true", help="wait for any unread message")
    group.add_argument("--interface", help="wait for this lead's newest interface")
    p.add_argument("--seen", help="last interface id seen from that lead")
    p.add_argument("--timeout", type=float, default=WAIT_CAP_SECONDS, help=f"seconds, capped at {WAIT_CAP_SECONDS}")
    p.set_defaults(func=cmd_wait)

    p = sub.add_parser("show", parents=[common], help="print one message")
    p.add_argument("id")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("pending", parents=[common], help="count unread messages for an agent")
    p.add_argument("--for", dest="for_agent", required=True)
    p.set_defaults(func=cmd_pending)

    for name, func, text in (
        ("open", cmd_open, "list questions without a valid answer"),
        ("interfaces", cmd_interfaces, "print the latest interface from each lead"),
        ("blocked", cmd_blocked, "print WAKE lines for blocked leads whose item now exists"),
        ("log", cmd_log, "print every message"),
    ):
        p = sub.add_parser(name, parents=[common], help=text)
        p.set_defaults(func=func)

    p = sub.add_parser("reconcile", parents=[common], help="report reasons to wake idle leads")
    p.add_argument("--idle", action="append", default=[], help="idle lead (repeatable)")
    p.add_argument("--state", help="wake state file (default: ../logs/meta-wakes.json beside board)")
    p.add_argument("--log", help="append decisions here (default: ../logs/reconcile.log beside board)")
    p.set_defaults(func=cmd_reconcile)

    p = sub.add_parser("woke", parents=[common], help="record the reasons dispatched to a lead")
    p.add_argument("lead")
    p.add_argument("--posts", required=True, type=int)
    p.add_argument("reasons", nargs="+")
    p.add_argument("--state", help="same state file as reconcile")
    p.set_defaults(func=cmd_woke)

    p = sub.add_parser("result", parents=[common], help="write your results file")
    p.add_argument("file", help="file path, or - for stdin")
    p.set_defaults(func=cmd_result)

    p = sub.add_parser("watch", parents=[common], help="stream metadata events for the meta-orchestrator")
    p.add_argument("--cursor-file")
    p.add_argument("--logs", help="directory with <lead>.turn-<n>.exit markers (default: ../logs)")
    p.set_defaults(func=cmd_watch)
    return parser


def silence_stdout() -> None:
    # Prevent interpreter shutdown from retrying a failed buffered write.
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), sys.stdout.fileno())


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        os.fstat(1)
    except OSError:
        print("hive: standard output is closed", file=sys.stderr)
        return EXIT_ERROR
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
        parser = build_parser()
        args = parser.parse_args(argv)
        if args.version:
            print(f"hive {VERSION} {Path(__file__).resolve()}", flush=True)
            return EXIT_OK
        if not args.command:
            parser.error("a subcommand is required")
        if args.command == "init":
            Board.init(Path(args.board), args.roster.split(","))
            return EXIT_OK
        if not args.board:
            raise Refused("no board: pass --board or set HIVE_BOARD")
        board = Board(Path(args.board))
        if not args.agent:
            raise Refused("no identity: pass --as or set HIVE_AGENT")
        me = board.check_agent(args.agent)
        if args.command in ("woke", "reconcile") and me != "meta":
            raise Refused(f"{args.command} is for meta only")
        result = args.func(board, me, args)
        sys.stdout.flush()
        return result
    except Refused as exc:
        print(f"hive: refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except Exception as exc:
        if isinstance(exc, OSError):
            silence_stdout()
        print("hive: internal error:", " ".join(str(exc).splitlines()), file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
