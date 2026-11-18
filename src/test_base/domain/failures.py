"""Failure groups: one identity for "the same failure", across tests and runs.

A run with forty red tests may have failed for one reason or for forty, and the
number of red tests cannot say which. Failure groups can: every failing attempt
is reduced to a *signature* — what it failed with, with the parts that change on
every run scrubbed out — and failing attempts in one project that share a
signature are one group. The group outlives the runs it came from. It remembers
when it was first seen, and it carries a person's verdict on it (its *triage*),
so the next run that fails the same way arrives already explained, and a failure
marked fixed that comes back says so.

The signature is the exception type and the first line of the message,
normalised. When the message names something — a service, a status, a field —
that is the whole signature, and the same words failing in twenty tests are one
group: the outage behind ``expected status 200 but got 502`` is one problem, not
twenty.

A message that says only *that* a check failed — ``expected: <true> but was:
<false>``, ``False is not true``, ``assert 0 == 1``, ``expect(received).toBe(
expected)`` — reads the same in every test that uses that assertion. Grouping
by it would merge unrelated failures, and one triage would quietly cover all of
them. Such a failure is told apart by *where* it failed instead, and that place,
its *location*, becomes part of the signature:

1. the innermost frame of the stack trace that belongs to the code, not to the
   test framework or the runtime;
2. the test itself, when the trace says nothing (or nothing but library frames);
3. any frame at all, as a last resort.

A failure with no message is located the same way. An attempt with no type, no
message and no stack trace has nothing to group by, and gets no group.

What normalising scrubs, and why it stops where it does:

* timestamps, dates and clock times, UUIDs, ``0x`` literals and long hex ids
  (commit SHAs, object ids), temporary paths, decimals, and whole numbers of
  four digits or more — durations, amounts, ports, record ids. They differ on
  every run of the same failure.
* Whole numbers of up to three digits are kept. They are as often the point of
  the message as noise in it: ``expected status 200 but got 502`` and ``… got
  404`` are different failures, and merging them would hide the second one.
* Frames lose their line and column numbers, which move whenever anyone edits
  the file above them, and absolute paths keep only the file name, which is the
  part that is the same on a laptop and a CI runner.

**Changing these rules re-groups history.** Every stored attempt carries the
fingerprint computed when it was written, and triage hangs off fingerprints. A
different algorithm puts new failures into new groups and leaves the triage
behind on the old ones. Like :func:`test_base.domain.identity.identity_source`,
the rules change only together with a migration that recomputes
``attempts.failure_group``.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "MAX_SIGNATURE",
    "FailureSignature",
    "TriageStatus",
    "case_location",
    "fingerprint_of",
    "signature_of",
    "title_of",
]


class TriageStatus(StrEnum):
    """What a person has decided about a failure group.

    Triage is a note on the failure, never a change to the results: an ignored
    failure still fails its test, its run and the pass rate.
    """

    UNTRIAGED = "untriaged"  #: nobody has looked at it yet
    INVESTIGATING = "investigating"  #: someone is on it
    KNOWN = "known"  #: understood, usually with a ticket, not fixed yet
    FIXED = "fixed"  #: a fix landed; seeing it again is a regression
    IGNORED = "ignored"  #: deliberately not acted on


@dataclass(frozen=True, slots=True)
class FailureSignature:
    """What a failure is grouped by.

    ``text`` is what the fingerprint hashes. ``location`` is set when the
    message alone could not tell this failure from the same words failing
    somewhere else; it is already the tail of ``text``, and is kept apart so a
    page can show where without repeating what.
    """

    text: str
    location: str | None = None


#: Longest signature kept. The signature is what the fingerprint hashes, so it
#: is cut at a fixed length rather than wherever the message happens to end.
MAX_SIGNATURE = 300

#: Longest title kept: the readable name of the group, from its first failure.
_MAX_TITLE = 200

#: Longest frame or test name a location keeps.
_MAX_LOCATION = 200

_WS = re.compile(r"\s+")
_TIMESTAMP = re.compile(
    r"\b\d{4}-\d{2}-\d{2}"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
)
_CLOCK = re.compile(r"\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\b")
_UUID = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ADDRESS = re.compile(r"\bat 0x[0-9a-fA-F]+\b")
_HEX_LITERAL = re.compile(r"\b0x[0-9a-fA-F]+\b")
#: Eight or more hex characters with at least one digit and one letter: a SHA,
#: an object id. Requiring both keeps real words ("deadline") and plain numbers
#: (handled below) out of it.
_LONG_HEX = re.compile(r"\b(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{8,}\b")
_TEMP_PATH = re.compile(
    r"(?:/private)?/(?:tmp|var/folders)/[^\s'\"),;]*"
    r"|[A-Za-z]:\\[^\s'\"]*?\\Temp\\[^\s'\"),;]*",
    re.IGNORECASE,
)
#: Not preceded by a word character or a dot, so ``v1.2`` and ``abc1234`` keep
#: their digits, while ``3000ms`` and ``PAYMENTS-4821`` lose them.
_DECIMAL = re.compile(r"(?<![\w.])\d+\.\d+(?![\d.])")
_LONG_NUMBER = re.compile(r"(?<![\w.])\d{4,}(?!\d)")
#: What normalising leaves in place of a scrubbed value.
_PLACEHOLDER = re.compile(r"<(?:n|time|uuid|hex|tmp|address)>")

# -------------------------------------------------------- telling apart

#: Words assertion libraries and browser drivers use to say *that* a check
#: failed rather than *what* was checked. A message made of nothing else —
#: these, numbers, scrubbed values, punctuation, words under three letters and
#: matcher names — is the same text in every test that makes the same kind of
#: check, so it cannot be what tells two failures apart.
_BOILERPLATE = frozenset(
    """
    expected expect expects expecting expectation actual actually received but
    was were got gets value values true false truthy falsy null none nil
    undefined nan assert asserts assertion assertions assertionerror failed
    fails failure failures error errors equal equals equality unequal deep
    deeply strict strictly same identical object objects instance type
    condition not are the and for that this with have has had been being
    should must does did didn doesn wasn isn aren than then all any some one
    more less greater lower larger smaller contain contains containing include
    includes including match matches matching length size empty list lists dict
    dicts set sets tuple tuples array arrays string strings item items element
    elements index first second differ differs different call called calls
    times once twice never locator page frame selector timed out timeout
    exceeded waiting wait waited within visible hidden enabled disabled
    attached detached editable checked focused click dblclick fill press hover
    tap check uncheck focus select goto reload navigation retrying retry log
    resolved
    """.split()  # noqa: SIM905 - a word list reads better as words than as 150 quoted lines
)
#: A word: letters first, in any script, so a message in Japanese is a word too.
_WORD = re.compile(r"[^\W\d_]\w*")
#: Matcher and assertion names — ``toBe``, ``toHaveText``, ``assertEquals``,
#: ``isEqualTo`` — which name the kind of check, not its subject.
_MATCHER = re.compile(r"^(?:to|not|assert|expect|should|must|is|has|have)[A-Z0-9_]")

# ---------------------------------------------------------------- frames

_PYTHON_FRAME = re.compile(r'File "([^"]+)", line \d+, in (\S+)')
_AT_FRAME = re.compile(r"^\s*at\s+(\S.*?)\s*$", re.MULTILINE)
_LINE_COLUMN = re.compile(r":line \d+|:\d+(?::\d+)?")
#: An absolute path or URL in a frame — the start of a token, then up to the
#: next space or bracket. Only its file name is kept.
_PATH = re.compile(r"(?<![^\s(])(?:[A-Za-z][\w+.-]*://|[A-Za-z]:[\\/]|[\\/]|~[\\/])[^\s()]*")
#: Frames that belong to a test framework or a runtime rather than to the code.
#: A Java assertion is raised three frames deep inside the assertion library;
#: where it *failed* is the first frame that is not.
_LIBRARY_AT_FRAME = re.compile(
    r"^(?:async\s+)?(?:org\.(?:junit|opentest4j|testng|assertj|hamcrest|mockito"
    r"|spockframework|gradle|apache\.maven)|junit|kotlin|kotlinx|scala|java|javax|jdk"
    r"|sun|com\.sun|worker\.org\.gradle|System|Microsoft|Xunit|NUnit)[.$]"
    r"|node_modules|\(node:|^node:|\(internal/|^internal/|\(<anonymous>\)"
)
_LIBRARY_PYTHON_PATH = re.compile(
    r"site-packages|dist-packages|[\\/]lib[\\/]python\d|^<frozen|[\\/]_pytest[\\/]"
    r"|[\\/]pluggy[\\/]"
)


def _collapse(value: str) -> str:
    return _WS.sub(" ", value).strip()


def _first_line(message: str | None) -> str:
    """The first non-blank line: the summary, before diffs and dumps start."""
    for line in (message or "").splitlines():
        if line.strip():
            return _collapse(line)[:1000]
    return ""


def _normalise(text: str) -> str:
    text = _TIMESTAMP.sub("<time>", text)
    text = _CLOCK.sub("<time>", text)
    text = _UUID.sub("<uuid>", text)
    text = _ADDRESS.sub("at <address>", text)
    text = _HEX_LITERAL.sub("<hex>", text)
    text = _LONG_HEX.sub("<hex>", text)
    text = _TEMP_PATH.sub("<tmp>", text)
    text = _DECIMAL.sub("<n>", text)
    text = _LONG_NUMBER.sub("<n>", text)
    return _collapse(text)


def _is_specific(text: str) -> bool:
    """Whether a normalised message names what failed, not just that it did."""
    for word in _WORD.findall(_PLACEHOLDER.sub(" ", text)):
        if _MATCHER.match(word):
            continue
        lowered = word.lower()
        if len(lowered) >= 3 and lowered not in _BOILERPLATE:
            return True
    return False


def _file_name(match: re.Match[str]) -> str:
    return re.split(r"[\\/]", match.group(0).rstrip("\\/"))[-1]


def _frame(stack_trace: str | None) -> tuple[str, bool] | None:
    """Where the failure was raised, and whether that is the code's own frame.

    Python prints the innermost frame last; Java, .NET and JavaScript print it
    first, as the first ``at …`` line. The innermost frame that is not a test
    framework's or a runtime's wins; failing that, the innermost frame.
    """
    if not stack_trace:
        return None
    python = _PYTHON_FRAME.findall(stack_trace)
    if python:
        own = [frame for frame in python if not _LIBRARY_PYTHON_PATH.search(frame[0])]
        path, function = (own or python)[-1]
        name = re.split(r"[\\/]", path)[-1]
        return f"{name} in {function}", bool(own)
    frames = [match.group(1) for match in _AT_FRAME.finditer(stack_trace)]
    own_frames = [frame for frame in frames if not _LIBRARY_AT_FRAME.search(frame)]
    for frame in own_frames or frames:
        text = _normalise(_PATH.sub(_file_name, _LINE_COLUMN.sub("", frame)))[:_MAX_LOCATION]
        if text:
            return text, bool(own_frames)
    return None


def case_location(suite_path: str | None, name: str | None) -> str | None:
    """How a signature names the test a failure happened in: ``path::name``."""
    joined = "::".join(part for part in (suite_path, name) if part)
    return _collapse(joined)[:_MAX_LOCATION] or None


def signature_of(
    failure_type: str | None,
    message: str | None,
    stack_trace: str | None,
    *,
    test: str | None = None,
) -> FailureSignature | None:
    """What a failure is, with everything that changes run to run scrubbed out.

    ``test`` is :func:`case_location` of the test the failure happened in: the
    location of last resort, for a failure whose message names nothing and
    whose stack trace is missing. ``None`` when there is nothing to tell this
    failure apart by.
    """
    kind = _collapse(failure_type or "")[:200]
    text = _normalise(_first_line(message))
    # A message that repeats its own type ("AssertionError: boom") would say it
    # twice in the signature, and not at all in the next adapter's version.
    if kind and text.startswith(kind + ":"):
        text = text[len(kind) + 1 :].strip()
    head = f"{kind}: {text}" if kind and text else kind or text
    if text and _is_specific(text):
        return FailureSignature(head[:MAX_SIGNATURE])

    frame = _frame(stack_trace)
    if not head and frame is None:
        return None
    if frame is not None and frame[1]:
        location: str | None = f"at {frame[0]}"
    elif test:
        location = f"in {_collapse(test)[:_MAX_LOCATION]}"
    elif frame is not None:
        location = f"at {frame[0]}"
    else:
        location = None
    if location is None:
        return FailureSignature(head[:MAX_SIGNATURE])
    # The location is what keeps this group apart from its look-alikes, so it
    # is the head that gives way when the two do not fit.
    room = MAX_SIGNATURE - len(location) - 1
    signature = f"{head[:room].rstrip()} {location}" if head else location
    return FailureSignature(signature[:MAX_SIGNATURE], location)


def fingerprint_of(*, workspace: uuid.UUID, project: str, signature: str) -> str:
    """The stable id of a failure group: its signature, within one project.

    Per project, because triage belongs to whoever owns the failure: "known,
    PAYMENTS-1234" on a checkout failure must not quietly explain the same words
    failing in somebody else's service. Sixteen hex digits — 64 bits — is short
    enough for a URL and leaves collisions out of reach for any real history.
    """
    source = "\x1f".join(("failure", str(workspace), project, signature))
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]


def title_of(failure_type: str | None, message: str | None) -> str:
    """A group's readable name, taken from one real failure rather than the signature."""
    kind = _collapse(failure_type or "")
    line = _first_line(message)
    if kind and line.startswith(kind + ":"):
        line = line[len(kind) + 1 :].strip()
    title = f"{kind}: {line}" if kind and line else kind or line or "(no message)"
    return title[:_MAX_TITLE]
