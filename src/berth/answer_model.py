"""Put the name the client asked for into an engine's answer, leaving every other byte as is.

A top-level `model` and a `model` directly inside a top-level `response` are replaced. The answer is
scanned as JSON, so text that only looks like such a field is never touched, and nothing is parsed
into objects or written again. What is not a JSON object is passed on as it came. No I/O here: an
answer goes in piece by piece, and what may go to the client comes out.

The same scan finds the fields that say how many tokens it took and whether it is an error. They go
to `berth.answer_facts` as they are, and nothing waits for them.
"""

import json
import re
from typing import NamedTuple, Protocol

from berth.answer_facts import ERROR, MODEL, TIMINGS, TYPE, USAGE, AnswerFacts, is_output

_SPACES = b" \t\r\n"
_S = rb"[ \t\r\n]*+"
_TEXT = rb'[^"\\\x00-\x1f]*+'
_STRING = rb'"%b(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})%b)*+"' % (_TEXT, _TEXT)
_NUMBER = rb"-?(?:0|[1-9][0-9]*+)(?:\.[0-9]++)?(?:[eE][+-]?[0-9]++)?"
_space = re.compile(_S)
_key = re.compile(rb"(%b)%b:%b" % (_STRING, _S, _S))
# Python writes the last two, and reads them.
_scalar = re.compile(rb"%b|%b|true|false|null|NaN|-?Infinity" % (_STRING, _NUMBER))
# An embedding is thousands of numbers, and log probabilities are thousands of small objects. All
# but the last value of each are passed over in one step.
_numbers = re.compile(rb"(?:%b%b,%b)*+" % (_NUMBER, _S, _S))
_fields = re.compile(rb"(?:%b%b:%b(?:%b)%b,%b)*+" % (_STRING, _S, _S, _scalar.pattern, _S, _S))
_line_end = re.compile(rb"[\r\n]")
_DONE = b"[DONE]"
_LONGEST_LINE = 64 * 1024
"""Of an answer that is passed on. An error is far shorter."""

_OBJECT, _LIST, _COMMA = b"{[,"
_OBJECT_END = _OBJECT + 2  # In ASCII each closing bracket is two after its opening one.

_IN_ANSWER = frozenset((MODEL, USAGE, TIMINGS, ERROR, TYPE))
_IN_RESPONSE = frozenset((MODEL, USAGE, ERROR))


class Field(NamedTuple):
    """One that is replaced or read. `start` and `end` are where its value is."""

    name: bytes
    """As it stands in JSON, in quotes."""
    start: int
    end: int


class Answer(Protocol):
    unchanged: bool
    """Everything goes out as it comes, from the first byte to the last."""

    def feed(self, data: bytes) -> bytes | bytearray:
        """What may go out now that `data` has come."""
        ...

    def end(self) -> bytes | bytearray:
        """What is left once the answer is complete."""
        ...

    def held(self) -> bytes | bytearray:
        """What has not gone out, as it came: for an answer that is cut off."""
        ...


class Untouched:
    """For an answer that cannot be read, such as a compressed one."""

    unchanged = True

    def feed(self, data: bytes) -> bytes:
        return data

    def end(self) -> bytes:
        return b""

    held = end


class PassedOn:
    """For an answer that has no name to replace: a video, which can be very large, or speech, which
    can be played while it comes. Everything goes out as it comes. What it says about itself is read
    from the short lines only, which an error is. Holding all of it would take its size in memory,
    and reading a long one would stop Berth for seconds.
    """

    unchanged = True

    def __init__(self, facts: AnswerFacts, streamed: bool) -> None:
        self._facts = facts
        self._streamed = streamed
        self._line = bytearray()
        """The unfinished line, or the start of an answer that is not streamed."""
        self._too_long = False

    def feed(self, data: bytes) -> bytes:
        if not self._streamed:
            self._add(data)
            return data
        *finished, rest = _line_end.split(data)
        for piece in finished:
            self._add(piece)
            self._read()
        self._add(rest)
        return data

    def end(self) -> bytes:
        self._read()
        return b""

    def held(self) -> bytes:
        return b""

    def _add(self, piece: bytes) -> None:
        self._too_long = self._too_long or len(self._line) + len(piece) > _LONGEST_LINE
        if self._too_long:
            self._line.clear()
        else:
            self._line += piece

    def _read(self) -> None:
        line, too_long = self._line, self._too_long
        self._line, self._too_long = bytearray(), False
        start = 5 if self._streamed and _is_data(line) else 0
        if self._streamed and not start and not too_long:
            return
        for name, begin, end in find_fields(line, start, len(line)):
            if name != MODEL:
                self._facts.add(name, line[begin:end], self._streamed)
        if self._streamed and not self._facts.error:
            self._facts.had_output = True


class WholeAnswer:
    """One JSON object. It is held until it is complete, except the spaces before it: an engine
    sends those early to keep the connection alive. The bytes are held once, and never as objects.
    """

    def __init__(self, name: str, facts: AnswerFacts) -> None:
        self._name = json.dumps(name).encode()
        self._facts = facts
        self._held = bytearray()
        self.unchanged = False

    def feed(self, data: bytes) -> bytes:
        if self.unchanged:
            return data
        if self._held:
            self._held += data
            return b""
        body = data.lstrip(_SPACES)
        if body and body[0] != _OBJECT:
            self.unchanged = True
            return data
        self._held += body
        return data[: len(data) - len(body)]

    def end(self) -> bytearray:
        fields = find_fields(self._held, 0, len(self._held))
        for name, start, end in fields:
            if name != MODEL:
                self._facts.add(name, self._held[start:end], streamed=False)
        for name, start, end in reversed(fields):
            if name == MODEL:
                self._held[start:end] = self._name
        return self._held

    def held(self) -> bytearray:
        return self._held


class StreamedAnswer:
    """Server-sent events, in pieces cut at any byte.

    An event is held from its first `data` line to the empty line that completes it. Every other
    line goes out as it comes, comments among them, unless an event is held at that moment.
    """

    unchanged = False

    def __init__(self, name: str, facts: AnswerFacts) -> None:
        self._name = json.dumps(name).encode()
        self._facts = facts
        self._event = bytearray()
        """The lines held of the unfinished event. The first is a `data` line."""
        self._data: list[tuple[int, int]] = []
        """Where the value of each `data` line is in `_event`."""
        self._line = bytearray()
        """The unfinished line, unless it goes out as it comes."""
        self._passing = False
        """The unfinished line goes out as it comes."""
        self._after_cr = False
        """The last line ended with CR, so an LF that follows belongs to it."""

    def feed(self, data: bytes) -> bytearray:
        out = bytearray()
        at = 0
        if self._after_cr and data:
            self._after_cr = False
            if data[0] == 0x0A:
                (self._event or out).extend(b"\n")
                at = 1
        while at < len(data):
            found = _line_end.search(data, at)
            if found is None:
                self._unfinished(data[at:], out)
                break
            end = found.end()
            # A CR ends the line at once. Waiting for the LF would hold the event back.
            if data[found.start()] == 0x0D:
                if end == len(data):
                    self._after_cr = True
                elif data[end] == 0x0A:
                    end += 1
            self._finished(data[at : found.start()], data[found.start() : end], out)
            at = end
        return out

    def end(self) -> bytearray:
        """An event without its empty line. Some clients read it all the same."""
        if self._line:
            self._hold(self._line, b"")
            self._line = bytearray()
        return self._renamed()

    def held(self) -> bytearray:
        return self._event + self._line

    def _unfinished(self, piece: bytes, out: bytearray) -> None:
        if not self._passing:
            self._line += piece
            if self._event or b"data:".startswith(self._line[:5]):
                return
            piece, self._line, self._passing = self._line, bytearray(), True
        out += piece

    def _finished(self, piece: bytes, ending: bytes, out: bytearray) -> None:
        if self._passing:
            self._passing = False
            out += piece + ending
            return
        line = self._line + piece
        self._line = bytearray()
        if self._event and not line:
            self._event += ending
            out += self._renamed()
        elif self._event or _is_data(line):
            self._hold(line, ending)
        else:
            out += line + ending

    def _hold(self, line: bytearray, ending: bytes) -> None:
        start = len(self._event)
        self._event += line
        if _is_data(line):
            self._data.append((min(start + 5, len(self._event)), len(self._event)))
        self._event += ending

    def _renamed(self) -> bytearray:
        event, lines = self._event, self._data
        self._event, self._data = bytearray(), []
        if len(lines) == 1:
            data, (start, end) = event, lines[0]
        else:
            data = b"\n".join(event[start:end] for start, end in lines)
            start, end = 0, len(data)
        fields = find_fields(data, start, end)
        if not fields and data[start:end].strip() == _DONE:
            self._facts.last_event()
        models = []
        for name, start, end in fields:
            if name == MODEL:
                models.append((start, end))
            else:
                self._facts.add(name, data[start:end], streamed=True)
        if not (self._facts.had_output or self._facts.error):
            self._facts.had_output = any(map(is_output, _line_end.split(event)))
        for start, end in reversed(models):
            if data is not event:
                start, end = _in_event(lines, start), _in_event(lines, end - 1) + 1
            event[start:end] = self._name
        return event


def _is_data(line: bytearray) -> bool:
    return line.startswith(b"data:") or line == b"data"


def _in_event(lines: list[tuple[int, int]], at: int) -> int:
    """Where a byte of the joined `data` lines is in the event."""
    for start, end in lines:
        if at <= end - start:
            return start + at
        at -= end - start + 1
    raise IndexError


def find_fields(data: bytes | bytearray, start: int, end: int) -> list[Field]:
    """The fields directly in the answer that matter here, and in its `response`, in order, or
    nothing when this is not one JSON object.

    Text that is not UTF-8 is passed over: a model can produce it, and the name is no less wrong.
    """
    try:
        return _find(data, start, end)
    except (ValueError, IndexError):
        return []


def _find(data: bytes | bytearray, start: int, end: int) -> list[Field]:
    found: list[Field] = []
    open_: list[int] = []
    """The closing bracket of everything that is open. Not recursion: depth has no limit."""
    key = b""
    """The last key directly in the answer, and in its `response`."""
    in_response = False
    value = level = -1
    """Where the value that matters begins, and how many brackets are open around it. No other one
    can begin in it: only `response` is looked into, and it is not one of them."""

    def skip_space(at: int) -> int:
        return _match(_space, data, at, end).end()

    def read_key(at: int) -> int:
        nonlocal key, value, level
        depth = len(open_)
        matters = depth == 1 or (depth == 2 and in_response)
        if not matters:
            at = _match(_fields, data, at, end).end()
        match = _match(_key, data, at, end)
        if matters:
            key = match[1]
            if b"\\" in key:
                key = json.dumps(json.loads(key.decode("latin-1"))).encode()
            if key in (_IN_ANSWER if depth == 1 else _IN_RESPONSE):
                value, level = match.end(), depth
        return match.end()

    at = skip_space(start)
    if data[at] != _OBJECT:
        return []
    while True:
        # A value begins here.
        first = data[at]
        if first in (_OBJECT, _LIST):
            if len(open_) == 1:
                in_response = first == _OBJECT and key == b'"response"'
            open_.append(first + 2)
            at = skip_space(at + 1)
            if data[at] != open_[-1]:
                at = read_key(at) if first == _OBJECT else _match(_numbers, data, at, end).end()
                continue
        else:
            at = _match(_scalar, data, at, end).end()
            if value >= 0 and len(open_) == level:
                found.append(Field(key, value, at))
                value = -1
        # What follows it: the end of what it is in, or the next value there.
        while open_:
            at = skip_space(at)
            if data[at] == open_[-1]:
                open_.pop()
                at += 1
                if value >= 0 and len(open_) == level:
                    found.append(Field(key, value, at))
                    value = -1
                continue
            if data[at] != _COMMA:
                raise ValueError("not JSON")
            at = skip_space(at + 1)
            if open_[-1] == _OBJECT_END:
                at = read_key(at)
            break
        else:
            if skip_space(at) != end:
                raise ValueError("data after the object")
            return found


def _match(
    pattern: re.Pattern[bytes], data: bytes | bytearray, at: int, end: int
) -> re.Match[bytes]:
    match = pattern.match(data, at, end)
    if match is None:
        raise ValueError("not JSON")
    return match
