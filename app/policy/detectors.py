from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import threading
import time
from typing import Protocol

from app.models import Entity
from app.policy.merge import dedupe

_PATTERNS = {
    "US_SSN": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "CREDIT_CARD": re.compile(r"\b(?:\d[ -]*?){13,16}\b"),
    "EMAIL_ADDRESS": re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    "PHONE_NUMBER": re.compile(r"\b\d{3}[-.]\d{3}[-.]\d{4}\b"),
    "US_BANK_NUMBER": re.compile(r"\b\d{8,17}\b"),
}


_log = logging.getLogger("serving.policy")

#: B118 guard. A detector pass on the event-loop thread blocks every other
#: request (and `/health`) for its whole duration -- ~16 s for Presidio on a
#: 56k-token prompt -- so every request-path caller goes through
#: `app.policy.detector_pool.run_detector`. In production a violation is
#: logged; tests/conftest.py sets this True so it fails the test instead.
STRICT_OFF_LOOP = False

#: Every violation seen while STRICT_OFF_LOOP is on, recorded BEFORE raising:
#: a caller with a blanket `except Exception` (the exporter has one) would
#: otherwise swallow the raise, so tests/conftest.py asserts this stays empty.
OFF_LOOP_VIOLATIONS: list[str] = []


def check_off_loop(what: str) -> None:
    """Log (or, under STRICT_OFF_LOOP, raise) if called on a thread that is
    running an asyncio event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop on this thread: a worker, a script, or boot
    msg = (f"{what} ran on the event-loop thread (B118); route it through "
           "app.policy.detector_pool.run_detector")
    if STRICT_OFF_LOOP:
        OFF_LOOP_VIOLATIONS.append(msg)
        raise RuntimeError(msg)
    _log.warning(msg)


#: B119: which lane of the detector executor the current call runs on --
#: `main` (the engine's own worker) or `stream` (the engine's stream lane, for
#: the short per-delta `incremental_verify` passes). Set by
#: `app.policy.detector_pool` inside the job's own context, never by a caller.
#: An engine that declares `supports_stream_lane` reads it to pick the engine
#: replica that lane uses, so a delta never waits on the main engine's lock.
ENGINE_LANE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "routeforge_detector_engine_lane", default="main")


#: B119: how long a failed stream-lane replica build is remembered. Inside the
#: window a delta fails closed at once (`StreamReplicaUnavailable`, an error
#: frame to the client) instead of every delta retrying a multi-second spaCy
#: load; afterwards the next delta retries once.
STREAM_REPLICA_FAILURE_TTL_S = 30.0

#: The replica-failure clock (tests replace it).
_monotonic = time.monotonic


class StreamReplicaUnavailable(RuntimeError):
    """The stream lane's Presidio replica failed to build less than
    `STREAM_REPLICA_FAILURE_TTL_S` ago; the delta is not scanned, so it is
    not released (fail closed)."""


class FifoLock:
    """A non-reentrant lock granted in arrival order (B119).

    `threading.Lock` makes no ordering promise, so with more than one thread
    on an engine (the stream lane's fallback, an offline script) a waiter
    could be overtaken indefinitely. Ticket-based: `acquire` takes the next
    ticket and waits until it is served; `release` serves the next one."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._next_ticket = 0
        self._serving = 0
        #: Tickets whose waiter gave up (its wait raised) before being served.
        self._abandoned: set[int] = set()

    def acquire(self) -> None:
        with self._cond:
            ticket = self._next_ticket
            self._next_ticket += 1
            try:
                self._cond.wait_for(lambda: self._serving == ticket)
            except BaseException:
                # Exception-safe: never leave a ticket that nobody will
                # release. Served already -> pass the lock on; not yet ->
                # mark it so `_advance` skips it when its turn comes.
                if self._serving == ticket:
                    self._advance()
                else:
                    self._abandoned.add(ticket)
                raise

    def _advance(self) -> None:
        """Serve the next live ticket (caller holds `_cond`)."""
        self._serving += 1
        while self._serving in self._abandoned:
            self._abandoned.discard(self._serving)
            self._serving += 1
        self._cond.notify_all()

    def release(self) -> None:
        with self._cond:
            self._advance()

    def waiting(self) -> int:
        """Threads holding a ticket that is not yet served (the holder is not
        counted, nor an abandoned ticket). Tests use it to order arrivals."""
        with self._cond:
            return max(0, self._next_ticket - self._serving - 1 - len(self._abandoned))

    def __enter__(self) -> "FifoLock":
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


class Detector(Protocol):
    def analyze(self, text: str) -> list[Entity]: ...
    def anonymize(self, text: str, entities: list[Entity]) -> tuple[str, dict[str, str]]: ...
    def warmup(self) -> None: ...


# Exercises a recognizer and the NLP pipeline so lazy first-call loading happens
# at boot, not on the first real request. Kept small and PII-shaped on purpose.
_WARMUP_TEXT = "Warm up the analyzer: email a@b.co, ssn 123-45-6789."


class RegexDetector:
    def analyze(self, text: str) -> list[Entity]:
        out: list[Entity] = []
        for etype, pat in _PATTERNS.items():
            for m in pat.finditer(text):
                out.append(Entity(type=etype, start=m.start(), end=m.end(),
                                  value=m.group()))
        # longest-match wins on overlap; keep highest-priority by pattern order
        out.sort(key=lambda e: (e.start, -(e.end - e.start)))
        deduped: list[Entity] = []
        last_end = -1
        for e in out:
            if e.start >= last_end:
                deduped.append(e)
            last_end = max(last_end, e.end)
        return deduped

    def anonymize(self, text: str, entities: list[Entity]) -> tuple[str, dict[str, str]]:
        # Pass 1 (left-to-right): assign stable placeholders in reading order.
        counters: dict[str, int] = {}
        placeholders: list[tuple[Entity, str]] = []
        mapping: dict[str, str] = {}
        for e in sorted(entities, key=lambda e: e.start):
            counters[e.type] = counters.get(e.type, 0) + 1
            ph = f"<{e.type}_{counters[e.type]}>"
            placeholders.append((e, ph))
            mapping[ph] = e.value
        # Pass 2 (right-to-left): splice so earlier indices stay valid.
        redacted = text
        for e, ph in sorted(placeholders, key=lambda item: item[0].start, reverse=True):
            redacted = redacted[:e.start] + ph + redacted[e.end:]
        return redacted, mapping

    def warmup(self) -> None:
        # Regex patterns compile at module import; nothing to warm.
        return None


class NullDetector:
    def analyze(self, text: str) -> list[Entity]:
        return []

    def anonymize(self, text: str, entities: list[Entity]) -> tuple[str, dict[str, str]]:
        return text, {}

    def warmup(self) -> None:
        return None


def detection_ran(det: object) -> bool:
    """"No detector ran" is the NullDetector and nothing else -- an app with
    `pii_detection: off` but custom recognizers layered on top
    (EffectiveDetector) HAS scanned. `Gate.evaluate` and the pipeline's
    decision-certificate builder must never disagree about this, so both call
    this one predicate instead of each inlining `isinstance(det, NullDetector)`."""
    return not isinstance(det, NullDetector)


def use_offline_tldextract() -> bool:
    """B114: pin tldextract to its bundled suffix-list snapshot, no network.

    Presidio's EmailRecognizer.validate_result calls the module-level
    ``tldextract.extract``, whose default extractor tries to fetch the public
    suffix list over HTTP when its cache is empty/unwritable (``/app/.cache``
    under the non-root image user). An air-gapped install must never reach the
    internet, so swap the default for one with no URLs and no disk cache.
    ``extract`` looks up ``TLD_EXTRACTOR`` at call time, so rebinding it is
    enough. No-op (returns False) when tldextract is not installed."""
    try:
        import tldextract
        from tldextract import tldextract as _impl
    except ImportError:
        return False
    _impl.TLD_EXTRACTOR = tldextract.TLDExtract(
        suffix_list_urls=(), cache_dir=None, fallback_to_snapshot=True)
    return True


class PresidioDetector:
    """Real Presidio path (demo default). Lazy import so tests never need it.

    Supplements Presidio with the regex US_SSN pattern (B4): Presidio's
    UsSsnRecognizer deliberately blocklists textbook sample SSNs (e.g.
    123-45-6789), which would otherwise slip past BOTH the gate and egress
    verification under the demo-default config. Only US_SSN is layered --
    Presidio's own EMAIL/PHONE/CREDIT_CARD recognizers are stronger and are
    left as-is. dedupe() ensures a valid SSN Presidio already matched is not
    double-covered."""

    _SSN = _PATTERNS["US_SSN"]

    #: B119: this engine may be used from its stream lane as well as its main
    #: worker, because each lane gets its OWN AnalyzerEngine (`_engine`): the
    #: main one built here, a replica built lazily on the first stream-lane
    #: call. Never two threads on one spaCy pipeline.
    supports_stream_lane = True

    def __init__(self) -> None:
        from presidio_analyzer import AnalyzerEngine
        use_offline_tldextract()  # B114: before any recognizer can call it
        self._analyzer = AnalyzerEngine()
        # B118: request-path detector work runs on this engine's own
        # single-worker detector executor (app/policy/detector_pool.py), which
        # already serialises it. This lock is defence in depth for any other
        # thread that reaches the engine (an offline script, a second lane):
        # spaCy does not promise its pipeline is thread-safe (its tokenizer
        # mutates an internal cache on every call), so one engine is used by
        # one thread at a time. B119: FIFO, so no waiter is overtaken.
        self._lock = FifoLock()
        # B119: the stream lane's replica (engine, lock), built on first use.
        self._stream_engine: tuple[object, FifoLock] | None = None
        self._stream_build_lock = threading.Lock()
        self._stream_build_failed_at: float | None = None

    def _engine(self) -> tuple[object, FifoLock]:
        """The (AnalyzerEngine, lock) the current lane uses. The main lane
        (and any caller outside the pool) gets the engine built in
        `__init__`; the stream lane gets its replica -- the same default
        construction, so identical recognizers and identical results --
        built and warmed on that lane's worker the first time it is needed.
        Costs one more spaCy model in memory, only once an
        `incremental_verify` stream has actually run on this engine."""
        if ENGINE_LANE.get() != "stream":
            return self._analyzer, self._lock
        with self._stream_build_lock:
            if self._stream_engine is None:
                failed_at = self._stream_build_failed_at
                if (failed_at is not None
                        and _monotonic() - failed_at < STREAM_REPLICA_FAILURE_TTL_S):
                    raise StreamReplicaUnavailable(
                        "stream-lane detector replica failed to build recently")
                try:
                    from presidio_analyzer import AnalyzerEngine
                    replica = AnalyzerEngine()
                    replica.analyze(text=_WARMUP_TEXT, language="en")
                except Exception:
                    self._stream_build_failed_at = _monotonic()
                    raise
                self._stream_build_failed_at = None
                self._stream_engine = (replica, FifoLock())
            return self._stream_engine

    def analyze(self, text: str) -> list[Entity]:
        check_off_loop("PresidioDetector.analyze")
        return self._analyze(text)

    def _analyze(self, text: str) -> list[Entity]:
        analyzer, lock = self._engine()
        with lock:
            results = analyzer.analyze(text=text, language="en")
        # Carry Presidio's confidence onto the Entity: dedupe already treats a
        # missing score as 0.0 (so this only ever SHARPENS same-span tie-breaks,
        # and the SSN backstop's score=1.0 still wins), and it is what a per-app
        # `pii_score_threshold` (FilteredDetector) needs to cull low-confidence
        # matches like US_DRIVER_LICENSE/DATE_TIME while keeping PERSON/EMAIL.
        ents = [Entity(type=r.entity_type, start=r.start, end=r.end,
                       value=text[r.start:r.end], score=r.score) for r in results]
        # score=1.0 is LOAD-BEARING, not cosmetic. An exact SSN-format match is a
        # high-confidence privacy signal that MUST win dedupe's same-span overlap
        # resolution. spaCy nondeterministically tags an SSN like 818-30-4221 as
        # DATE_TIME/PHONE_NUMBER (818 is a real area code); without a decisive
        # score dedupe keeps that overlapping Presidio entity and drops US_SSN,
        # which would DOWNGRADE the request out of restricted/onprem_only
        # (policy.yaml) and let an SSN route to cloud (rule 3/8). The regex
        # backstop (B4) exists precisely so an SSN never slips the gate; the
        # score makes that guarantee survive dedupe. Fail-safe: an SSN-format
        # string is always treated as the most sensitive interpretation.
        ents += [Entity(type="US_SSN", start=m.start(), end=m.end(),
                        value=m.group(), score=1.0) for m in self._SSN.finditer(text)]
        return dedupe(ents)

    def anonymize(self, text: str, entities: list[Entity]) -> tuple[str, dict[str, str]]:
        # reuse the deterministic placeholder scheme for map symmetry
        return RegexDetector().anonymize(text, entities)

    def warmup(self) -> None:
        # AnalyzerEngine() (in __init__) loads the spaCy model, but the NLP
        # pipeline and recognizer registry lazy-initialize on the FIRST analyze()
        # call — that first call is what paid cold-start latency and occasionally
        # tripped the fail-closed gate into a 503 on a demo's opening request.
        # Run one throwaway analyze at boot so real traffic never pays it.
        # Unchecked: boot may import the app under uvicorn's loop, before any
        # request exists to be blocked. A runtime warm-up (`_detector_for`)
        # already runs on the detector executor.
        self._analyze(_WARMUP_TEXT)


def make_detector(mode: str) -> Detector:
    if mode == "regex":
        return RegexDetector()
    if mode == "off":
        return NullDetector()
    if mode == "presidio":
        return PresidioDetector()
    raise ValueError(f"unknown pii_detection mode: {mode}")
