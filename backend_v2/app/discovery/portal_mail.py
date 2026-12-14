"""The listing captcha's waiting room: one session and one answer, in memory.

The listing is metered, and the meter is refilled by answering a captcha. On the
JSON path there is no page to type into: the picture and the answer travel in the
payload, and the picture belongs to the **session** that drew it. So a sweep that
has to wait for a person must keep two things alive between the park and the
answer:

* the ``PortalSession`` — its ``JSESSIONID`` is the challenge's owner, and a
  freshly minted session cannot answer a picture drawn by the old one;
* nothing else — the answer itself arrives later, is handed over once, and is
  dropped.

Both live here, keyed by job id, and neither is ever written to Postgres, a log
line or a metric. A process restart loses them, and that is the correct outcome:
the parked job's session died with the process, so the answer it was waiting for
can no longer be used. The next run mints a new session and draws a new picture.

Why a registry rather than a field on the job: the answer is typed into an HTTP
request served by a different thread than the one running the sweep, and a live
cookie is not something to serialise into a row.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any

#: How long a parked session is kept. It is the challenge's own window: after
#: that the challenge has expired, the lease has been released and the picture
#: is no longer the one a person was shown.
DEFAULT_TTL_SECONDS = 600


class _Held:
    __slots__ = ("session", "answer", "expires_at")

    def __init__(self, session: Any, expires_at: float) -> None:
        self.session = session
        self.answer: str | None = None
        self.expires_at = expires_at


_lock = threading.RLock()
_held: dict[uuid.UUID, _Held] = {}


def hold(
    job_id: uuid.UUID,
    session: Any,
    *,
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
) -> None:
    """Keep a session alive across a park, for at most ``ttl_seconds``."""

    with _lock:
        previous = _held.get(job_id)
        if previous is not None and previous.session is not session:
            _close(previous.session)
            previous = None
        held = _Held(session, time.monotonic() + max(1.0, ttl_seconds))
        if previous is not None:
            # A resumed attempt re-holds the session it was already given. The
            # answer a person typed while the job was parked belongs to this
            # session, so re-holding must not drop it — that would make the
            # answer disappear between the request that carried it and the
            # sweep that was waiting for it.
            held.answer = previous.answer
        _held[job_id] = held


def session_for(job_id: uuid.UUID) -> Any | None:
    """The session held for this job, if it is still inside its window."""

    with _lock:
        held = _live(job_id)
        return held.session if held is not None else None


def deliver(job_id: uuid.UUID, answer: str) -> bool:
    """Leave a person's answer for the parked sweep. False when nobody waits.

    The answer is held in memory only, is handed over exactly once, and is
    cleared whether or not the portal accepts it.
    """

    with _lock:
        held = _live(job_id)
        if held is None:
            return False
        held.answer = answer
        return True


def has_answer(job_id: uuid.UUID) -> bool:
    with _lock:
        held = _live(job_id)
        return held is not None and held.answer is not None


def take_answer(job_id: uuid.UUID) -> str | None:
    with _lock:
        held = _live(job_id)
        if held is None or held.answer is None:
            return None
        answer, held.answer = held.answer, None
        return answer


def release(job_id: uuid.UUID) -> None:
    """Forget the job: close its session and drop any answer."""

    with _lock:
        held = _held.pop(job_id, None)
        if held is not None:
            held.answer = None
            _close(held.session)


def release_all() -> None:
    with _lock:
        for job_id in list(_held):
            held = _held.pop(job_id)
            held.answer = None
            _close(held.session)


def held_count() -> int:
    with _lock:
        return len(_held)


# -- internals -------------------------------------------------------------- #


def _live(job_id: uuid.UUID) -> _Held | None:
    """The job's entry, dropping it once its window has passed."""

    held = _held.get(job_id)
    if held is None:
        return None
    if held.expires_at <= time.monotonic():
        _held.pop(job_id, None)
        held.answer = None
        _close(held.session)
        return None
    return held


def _close(session: Any) -> None:
    try:
        session.close()
    except Exception:  # noqa: BLE001 - closing must never raise into a request
        pass
