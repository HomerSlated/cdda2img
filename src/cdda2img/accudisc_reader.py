"""accudisc_reader.py — raw MMC audio + C2 + subchannel capture via AccuDisc.

The whole of this project's disc access — read, probe, burn — goes through here
and nowhere else.

READ CD returns s16le, so — unlike cdrdao's s16be BIN — the PCM needs no
byte-swap. Hard-unreadable sectors are zero-filled by AccuDisc (C2 bitmap
all-ones), so the PCM/C2/sub streams always stay length-consistent.

**Seam invariant: every AccuDisc call in the tree lives here.** Five modules once
made their own (``drive_speed``, ``rip_log``, ``write_offset``, ``disc_writer``),
which meant "change how we talk to the engine" was five scattered edits, each
with its own chance of being missed. The invariant paid for itself twice: once
when the CLI moved to a Python binding, and again when the CLI was removed
altogether — both were one-module changes.

**One transport: the API.** Every call here goes through the AccuDisc Python
binding (``import accudisc``, a cffi API-mode extension over ``libaccudisc``).
There is no subprocess path and no ``accudisc`` binary is spawned anywhere in
this project.

This module used to carry both, and the older text here argued the subprocess
"is not a hedge that will be retired" because it was the acceptance instrument
for the binding — same disc, both carriers, compare bytes. That argument was
sound while the question was open and it is retained here in summary because the
answer it produced is what closed it: Tracy, req=40, binding 112.69 s vs
subprocess 112.75 s, PCM and C2 byte-identical.

kgr's ruling on 2026-08-01 is what makes the second carrier not merely redundant
but counterproductive: **AccuDisc's CLI is built to the same API and cannot
perform an operation the API does not define, so there is nothing for an A/B to
measure — and if the two ever disagree, that is a bug in AccuDisc rather than a
delta to characterise.** Testing exclusively through the API is the fastest way
to surface such a bug, because a shortfall shows up as something we cannot do
rather than as a discrepancy we have to reconcile against a CLI that would, by
then, be broken.

Consequences worth knowing before they surprise someone:

* A missing or unimportable binding is now **fatal**, not a degrade. It was the
  one condition the fallback existed for, and there is no second carrier to fall
  back to.
* An **ABI mismatch** is likewise fatal. It used to degrade — the extension is
  broken while the binary is fine — and that reasoning still holds; what has
  changed is that "the binary is fine" no longer helps us.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import functools
import inspect
import logging
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar

from cdda2img import drive_work
from cdda2img.rip_abort import EXIT_INVESTIGATE, RipAborted

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

_T = TypeVar("_T")

log = logging.getLogger(__name__)


#: Red Book audio frame. Plain PCM only — a span read requests no C2 and no
#: subchannel, so this is the whole sector.
_SECTOR_BYTES = 2352


# ── the binding: import, identity, and error translation ──────────────────────

# The table that used to live here tracked which entry points had been flipped to
# the binding and which had not. It is gone because the answer is now "all of
# them" and a table whose every row says the same thing is a place for a wrong row
# to hide. One caveat from it survives and is NOT closed:
#
#   write_disc is not hardware-tested. Device.write() is exercised only against a
#   CDEmu virtual writer, which proves the return path, byte layout and TOC
#   grammar — not laser timing, DAO lead-in or media quality. Retire the caveat
#   with one simulated burn on a blank CD-R.
#
# One policy item likewise survives the carrier work and is deliberately separate
# from it: speed_ladder_rows returns the (req, page2a, measured) triple unchanged,
# and the binding also offers AccuDisc's own admission verdicts, which would fix
# the known gap in drive_speed.admitted_ladder. Adopting them changes what the
# recovery ladder does, so it is a policy change needing its own evidence.

# The names this module actually calls on the binding. Used as an identity proof,
# not a version check — see _import_binding for the namespace-package trap it
# closes. Keep in step with the call sites, or a real binding gets rejected.
_BINDING_SURFACE = (
    "Device",
    "AccuDiscError",
    "AbiMismatch",
    "anomaly_token",
    "C2",
    "Sub",
    "Unsupported",
    # AccuDisc 0.4.0+. Listed so an older binding is refused HERE, by name, rather
    # than mismapping a not-blank disc at the burn. Under 0.3.x "not blank" raised
    # `Unsupported`; from 0.4.0 it raises `NotBlank`, a **sibling** of it, and
    # AccuDisc declined to subclass on purpose (§ck.3) — subclassing would keep
    # `except Unsupported` catching a not-blank disc, which is the exact ambiguity
    # the new code exists to end. So there is no compatible catch to write: a
    # tuple of both would misreport a genuine `Unsupported` as "not blank" under
    # 0.4.0, buying compatibility by preserving the bug. Break loudly instead.
    "NotBlank",
    "WriteResult",
    "Anomaly",
    # Added with the CLI retirement (TODO item 6). `C2Verdict` decides whether the
    # rip asks for C2 at all and `version_string` is what a rip log records itself
    # as; both are read on paths that degrade quietly, so a binding missing either
    # would answer "no C2" and "version unknown" rather than fail — which is the
    # kind of wrong that survives a release. Named here, it is refused at import.
    "C2Verdict",
    "version_string",
)


#: Sibling of the binary symlink: ``tools/accudisc/pybinding`` points at AccuDisc's
#: ``bindings/python``. Git-ignored, machine-local, same arrangement and the same
#: reasons as the binary symlink that used to sit beside it — see
#: :func:`_binding_search_path`.
_PYBINDING_LINK = (
    Path(__file__).parent.parent.parent / "tools" / "accudisc" / "pybinding"
)


def _binding_search_path() -> str | None:
    """``tools/accudisc/pybinding`` if it holds the real package, else ``None``.

    AccuDisc's Python binding is not on PyPI and its build sets an RPATH into
    their **build tree**, so the artefact is correct in exactly one directory and
    non-relocatable by construction (their ``build_accudisc.py`` names this as an
    open TODO). It therefore cannot be a declared dependency here — the only
    honest expression of "external project, resolved locally" is the one this
    repo already uses for their *binary*: a git-ignored symlink under ``tools/``.

    Installing it into the virtualenv instead was tried and rejected: ``uv sync``
    prunes anything absent from the lockfile, so ``make check`` uninstalled it
    every run. A hand-written ``.pth`` survives that, but leaves the arrangement
    invisible to the repo — which is the failure that cost us two days (the
    transport default was flipped to ``binding`` on 2026-07-27 and was inert
    until 2026-07-29, because nothing anywhere stated what the environment
    needed). A symlink that the code names out loud is discoverable; a ``.pth``
    is not.

    Note ``cffi`` is still required and *is* declared, in the dev group: it is a
    runtime dependency of an API-mode cffi extension, not a build-time one, so a
    module that builds cleanly still fails at ``from ._accudisc import ffi, lib``.
    """
    return (
        str(_PYBINDING_LINK)
        if (_PYBINDING_LINK / "accudisc" / "__init__.py").is_file()
        else None
    )


@functools.cache
def _import_binding() -> tuple[Any | None, str]:
    """Import the binding once, returning ``(module, why_not)``.

    Typed ``Any`` deliberately. ``tools/`` is on ty's ``extra-paths``, so a static
    check resolves ``accudisc`` to ``tools/accudisc/`` — the git-ignored *binary*
    snapshot directory — as a PEP 420 namespace portion, and reports every real
    attribute as missing. At runtime the scan records a directory without
    ``__init__.py`` as a namespace portion and keeps searching, so the real
    package further along ``sys.path`` wins. The alternative was seven
    suppressions on lines that are correct.

    Cached because the answer cannot change within a process and the import is
    the expensive half; the *policy* below is re-read on every call.

    **A successful import is not evidence the right thing was imported.** With
    ``tools/`` on ``sys.path`` — which is how every tool and its tests import
    each other — ``import accudisc`` *succeeds* and binds ``tools/accudisc/``,
    the git-ignored **binary snapshot directory**, as an empty PEP 420 namespace
    package. No ``ImportError`` is raised, because nothing failed: a module was
    found. It simply has no ``Device``, and the first attribute access dies
    somewhere far from here. So the module has to prove it is the binding by
    carrying the names we actually call, and a namespace portion (``__file__``
    is None) is named as such in the reason rather than reported as a vague
    missing attribute.

    The local symlink is **appended** to ``sys.path``, never prepended. A
    properly installed ``accudisc`` must win over our machine-local shim, so an
    installed cdda2img is never shadowed by a checkout-relative path that happens
    to resolve. Appending is safe against the namespace trap above: a portion
    without ``__init__.py`` does not end the scan, so a real package later on the
    path still wins.

    **The shim is permanent, not a stopgap** (kgr's ruling, 2026-08-13; TODO LIVE
    item 3, deleted there). This used to read "the day AccuDisc close their
    'install properly' TODO this resolution retires itself" — that day will not
    come for the dev tree, and it is not meant to. AccuDisc exists as this
    project's hardware engine and changes in response to our needs, so the
    checkout links their **build tree** and the two co-develop without a manual
    reinstall between every change. Two configurations exist and both are correct:
    a checkout resolves through the shim, an installed cdda2img resolves the
    installed binding (``pipx inject``), and the append order is what keeps them
    from colliding. Do not "fix" this by declaring ``accudisc`` a dependency —
    besides the RPATH problem, it is not on PyPI, so ``uv sync`` would prune it
    and CI would fail at environment setup.
    """
    extra = _binding_search_path()
    if extra is not None and extra not in sys.path:
        sys.path.append(extra)
    try:
        # ty cannot resolve this and must not try: `accudisc` is an out-of-tree
        # optional dependency that exists only where AccuDisc is installed, which
        # is why the whole function is written around it being absent. The ignore
        # is inert where it *does* resolve (measured — ty does not report an
        # unused ignore here), so one spelling is correct in both environments.
        import accudisc  # ty: ignore[unresolved-import]
    except ImportError as exc:
        return None, str(exc)

    missing = [name for name in _BINDING_SURFACE if not hasattr(accudisc, name)]
    if missing:
        if getattr(accudisc, "__file__", None) is None:
            where = getattr(accudisc, "__path__", ["?"])
            return None, (
                f"'accudisc' resolved to the namespace directory {list(where)}, "
                f"not the Python binding — that is the binary snapshot, and it "
                f"shadows nothing because no real package is installed"
            )
        return None, f"'accudisc' is missing {', '.join(missing)} — not the binding"
    return accudisc, ""


def _binding(what: str) -> Any:
    """The binding module, or raise. There is no second transport to fall back to.

    This used to return ``None`` to mean "use the subprocess", which made every
    call site a two-branch decision. Raising collapses those branches and, more
    usefully, makes "the binding is missing" arrive at the top of the operation
    that needed it, naming the operation — rather than as a rip that quietly ran
    on a different carrier.
    """
    module, why = _import_binding()
    if module is None:
        msg = (
            f"the AccuDisc Python binding is required for {what} but could not be "
            f"imported: {why}. Install AccuDisc's binding wheel "
            f"(cdda2img's install.sh does this via `pipx inject`)."
        )
        raise RuntimeError(msg)
    return module


def _call(module: Any, what: str, fn: Callable[[], _T]) -> _T:
    """Run *fn*, translating AccuDisc's exceptions into this module's contract.

    Callers document ``RuntimeError``, so both arms raise that rather than making
    every consumer of the seam learn AccuDisc's exception hierarchy.

    ``AbiMismatch`` is kept as a distinct arm even though both now raise, because
    the two mean genuinely different things and the remedy differs: a mismatch
    says the extension and ``libaccudisc`` were built from different headers and
    the fix is a rebuild, while an ``AccuDiscError`` is a real device or media
    failure and a rebuild would be wasted effort. It used to degrade to the
    subprocess — correct while a second carrier existed, since a skewed extension
    leaves the binary perfectly good. What changed is not that reasoning but the
    availability of the thing it fell back to.
    """
    try:
        return fn()
    except module.AbiMismatch as exc:
        msg = (
            f"accudisc {what} failed: the Python binding and libaccudisc were "
            f"built from different headers ({exc}). Rebuild the binding."
        )
        raise RuntimeError(msg) from exc
    except module.AccuDiscError as exc:
        msg = f"accudisc {what} failed: {exc}"
        raise RuntimeError(msg) from exc


# ---- Ctrl-C reaching a read in flight (kgr, 2026-11-22) -------------------------
#
# Python raises KeyboardInterrupt only in the main thread, between bytecodes, and
# during Device.read the main thread is inside libaccudisc. Today a read therefore
# stops at the next chunk boundary, when the engine calls our sink and the pending
# interrupt is raised there. On damaged sectors one chunk can take minutes of
# retries. AccuDisc's Cancel flag is the only thing the engine can see without
# calling back into Python, so every read carries one, and cancel_reads() sets
# them all from the interrupt watcher thread (cdda2img._install_interrupt_watcher),
# which runs while the main thread is blocked. Until the engine polls the flag
# between retries as well as between chunks (asked of AccuDisc 2026-11-22), the
# flag acts at the same boundary the sink does.

_LIVE_LOCK = threading.Lock()
_LIVE_CANCELS: set[Any] = set()


def cancel_reads() -> None:
    """Cancel every read in flight. Safe from any thread; never from a signal
    handler (it takes a lock). Called by the interrupt watcher on SIGINT.

    Only reads in flight: nothing is remembered for later reads. Between reads
    the main thread runs Python, where the ordinary KeyboardInterrupt already
    arrives, and a sticky flag would cancel the reads after a Ctrl-C that a
    prompt took as "back" (metadata menu, ``setup``'s disc prompts)."""
    with _LIVE_LOCK:
        for token in _LIVE_CANCELS:
            token.cancel()


@contextlib.contextmanager
def _registered_cancel(module: Any) -> Iterator[Any]:
    """A fresh AccuDisc ``Cancel`` token, registered for :func:`cancel_reads`
    while the block runs; ``None`` on a binding without ``Cancel``. A call our
    flag stopped surfaces as ``KeyboardInterrupt``."""
    cancel_cls = getattr(module, "Cancel", None)
    if cancel_cls is None:
        yield None
        return
    token = cancel_cls()
    with _LIVE_LOCK:
        _LIVE_CANCELS.add(token)
    try:
        yield token
    except getattr(module, "Cancelled", _NeverRaised) as exc:
        if token.cancelled:
            raise KeyboardInterrupt from exc
        raise
    finally:
        with _LIVE_LOCK:
            _LIVE_CANCELS.discard(token)


@contextlib.contextmanager
def _handle_cancel(module: Any, dev: Any) -> Iterator[None]:
    """Install a registered ``Cancel`` on the whole handle (AccuDisc 0.52.0,
    ``Device.set_cancel``, feature ``"handle_cancel"``), for the calls that take
    no per-call flag: ``probe_speed_ladder`` polls it between rungs, bands and
    READ CDs. The library never clears it, so it is a fresh token per block and
    is removed again on the way out. Nothing on an engine without it."""
    if not _has_feature(module, "handle_cancel"):
        yield
        return
    with _registered_cancel(module) as token:
        dev.set_cancel(token)
        try:
            yield
        finally:
            dev.set_cancel(None)


@contextlib.contextmanager
def _cancellable(module: Any) -> Iterator[dict[str, Any]]:
    """``{"cancel": token}`` for one ``Device.read``, registered while it runs.

    A read the flag stopped surfaces as ``KeyboardInterrupt``, never as the
    ``RuntimeError`` a device failure becomes: the recovery loops catch
    ``RuntimeError`` per attempt and would go on to the next one. A binding
    without ``Cancel`` gets no keyword, and the read stops at a chunk boundary
    as before.
    """
    with _registered_cancel(module) as token:
        yield {} if token is None else {"cancel": token}


class BurnRefused(RuntimeError):
    """The drive refused a burn before writing: the disc is still blank and reusable.

    Raised by the callers of :func:`write_disc` on the ``write_params`` token. A
    ``RuntimeError`` so existing handlers still catch it, and a subclass so the
    ones that decide whether to spend another blank can tell it apart.
    """


class _NeverRaised(Exception):
    """Stands in for a binding exception class that this engine does not have."""


def _with_log(lines: list[str], exc: BaseException) -> str:
    """The engine's log lines for a failed burn, then the exception text last."""
    return "\n".join([*lines, str(exc)])


def burn_refusal_line(text: str) -> str:
    """The one log line of a ``write_params`` refusal that names the field.

    *text* is :func:`write_disc`'s failure text: log lines, then the exception
    text. AccuDisc logs the refusal as a single line and nothing after it
    (their 2026-10-06a, read from ``burn.c``), so it is the last log line. The
    BURN-Proof and speed lines of the same burn come before it. Falls back to
    the exception text when no log line arrived.
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ""
    return lines[-2] if len(lines) > 1 else lines[-1]


def burn_refused_message(text: str) -> str:
    """One line for a ``write_params`` refusal: the disc is blank, and why."""
    msg = "burn refused, the disc is still blank"
    line = burn_refusal_line(text)
    return f"{msg}: {line}" if line else msg


# ── TOC geometry (READ TOC, with the 0x02 → 0x00 degrade) ─────────────────────


@dataclass
class TocGeometry:
    """Track boundaries from ``accudisc toc``, plus how they were obtained.

    ``accudisc toc`` prefers READ TOC format 0x02 (the lead-in) and falls back to
    format 0x00 (the drive's cooked track list) when the lead-in cannot be read,
    reporting which served the answer. The ``track``/``leadout`` lines are
    identical either way — AccuDisc cross-checked both decodes of the same disc
    byte-for-byte — so *geometry does not depend on the path*. What the fallback
    loses is **session structure**, which is why :attr:`session_safe` exists.
    """

    track_lsns: list[int]  # audio track start LBAs, in order
    disc_last_lsn: int  # last audio sector (lead-out - 1)
    source: str  # "fulltoc" (0x02) | "toc" (0x00)
    degrade: str  # "none" | leadin_unreadable | leadin_absent | leadin_malformed
    sessions: str | None = None  # "1..1" range — fulltoc only; the lead-in's numbering
    data_tracks: list[int] = field(default_factory=list)  # 1-based, CTRL bit 2
    # READ DISC INFORMATION session count. A separate token from `sessions`, and a
    # different opcode — answered from the drive's disc model, not the groove — so
    # it survives a degrade where the `sessions` range does not. 0 = unknown; None
    # = a pre-count AccuDisc build that never emitted it.
    session_count: int | None = None
    # A malformed lead-in that contradicts itself (copy protection, usually). When
    # `toc_trusted` is False the track map cannot be believed; `anomalies` names why.
    anomalies: list[str] = field(default_factory=list)
    toc_trusted: bool = True

    @property
    def degraded(self) -> bool:
        return self.degrade != "none"

    @property
    def session_safe(self) -> tuple[bool, str]:
        """Whether the session-1-only policy can be applied to this geometry.

        The policy (``subchannel.session1_audio_tracks``) needs per-track session
        membership and session 1's lead-out. Format 0x02 carries both; format
        0x00 carries neither — it returns a flat track list and the **last**
        session's lead-out. On a multi-session disc that lead-out is not session
        1's, so building geometry from it yields a wrong disc ID silently.

        The decision follows AccuDisc's §2026-07-22e/f table verbatim, strongest
        evidence first:

        0. ``toc_trusted`` is False — a self-contradicting lead-in (copy
           protection). The map is unbelievable whatever the sessions say; refuse
           and surface it as needing a human.
        1. ``session_count`` from READ DISC INFORMATION. This is a *separate*
           opcode that does not re-read the lead-in, so it is present on a
           degrade. ``1`` is a measured fact and settles it whatever the tracks
           are; ``>1`` is the multi-session hole and is refused.
        2. No count (a pre-count build, or ``0`` = unknown): fall back to "no data
           track anywhere". This rules out an Enhanced CD (whose session 2 is
           always data) but **not** a multi-session all-audio disc (an audio CD-R
           written in two TAO sessions) — AccuDisc caught that hole in our first
           formulation. So it is an inference, not a measurement, reported as such.
        """
        if not self.toc_trusted:
            detail = ", ".join(self.anomalies) or "self-contradicting lead-in"
            return False, f"untrusted TOC geometry ({detail}) — needs a human"
        if not self.degraded:
            return True, "full TOC"
        if self.session_count == 1:
            return True, "single session (measured)"
        if self.session_count is not None and self.session_count > 1:
            return False, f"{self.session_count} sessions and no session structure"
        if self.data_tracks:
            return False, (
                f"data track(s) {self.data_tracks} and no session structure — "
                "cannot distinguish mixed-mode (refuse) from Enhanced CD (exclude)"
            )
        return True, "all-audio, single session inferred (NOT measured)"


def read_lead_in(
    device: str, fulltoc_path: Path, cdtext_path: Path | None = None
) -> None:
    """Dump the raw full TOC (and optionally CD-Text) from the lead-in only.

    Answers from the lead-in without spinning the program area, which is what
    makes this cheap enough for the pre-rip banner.

    Best-effort by contract, and **this one swallows even a device failure** —
    unlike every other read here. Every caller is cosmetic and tests for the file
    rather than catching, so a banner that cannot be drawn must not stop a rip.
    Files are written only once their bytes are in hand: a half-written or empty
    ``fulltoc`` would read as a successful capture of a disc with no TOC, which
    is worse than no answer at all.

    **CD-Text absence is normal** — most discs have none — so
    ``read_cdtext_raw()`` returning ``None`` leaves no file and is not an error.

    Both reads share **one** ``Device``, as ``_read_disc_binding`` does: they come
    from the same lead-in, and two devices would be two spin-ups for data sitting
    in the same place, which is the entire reason this is cheap.
    """
    module = _binding("lead-in")
    try:
        with module.Device(device) as dev:
            fulltoc = dev.read_full_toc_raw()
            cdtext = dev.read_cdtext_raw() if cdtext_path is not None else None
    except (module.AccuDiscError, OSError) as exc:
        log.debug("accudisc lead-in read failed for %s: %s", device, exc)
        return
    if fulltoc:
        fulltoc_path.write_bytes(fulltoc)
    if cdtext and cdtext_path is not None:
        cdtext_path.write_bytes(cdtext)


def _toc_geometry_from_binding(module: Any, device: str) -> TocGeometry:
    """Build a :class:`TocGeometry` from the binding's ``Toc``/``TocInfo`` structs.

    The same eight fields ``tools/binding_ab.py`` compared live against the CLI
    text on 2026-07-27 (all agreed), assembled here instead of asserted. Two
    fields need a word:

    ``anomalies`` is sorted, because the flag set has no inherent order to
    preserve — the CLI emits them in its own; the A/B compared both sorted, so
    that is the shape known to agree. Nothing downstream is order-sensitive
    (they are joined into a warning string).

    ``sessions`` is the one field the A/B never compared, because the CLI's
    ``"1..1"`` has no direct counterpart. It is derived from the real
    ``Session.number`` values rather than synthesised from a count — writing
    ``f"1..{sessions_total}"`` would assume contiguous 1-based numbering and
    produce a well-formed string that answers a different question. On the
    format-0 degrade ``toc.sessions`` is empty and this is ``None``, which is
    exactly when the CLI omits the token too.
    """
    with module.Device(device) as dev:
        toc, info = dev.read_toc_src()

    audio = toc.audio_tracks
    if not audio:
        msg = f"accudisc toc (binding) found no audio tracks on {device}"
        raise RuntimeError(msg)

    numbers = [s.number for s in toc.sessions]
    return TocGeometry(
        track_lsns=[t.lba for t in audio],
        disc_last_lsn=_audio_extent(module, toc) - 1,
        source=info.source.token,
        degrade=info.degrade.token,
        sessions=f"{min(numbers)}..{max(numbers)}" if numbers else None,
        data_tracks=[t.number for t in toc.data_tracks],
        session_count=info.session_count,
        # Iterate the flag CLASS and mask, never the flag VALUE. `Anomaly` is an
        # enum.IntFlag, and iterating an IntFlag *instance* only became legal in
        # Python 3.11 — on 3.10, this project's floor, it raises "'Anomaly'
        # object is not iterable" and takes every binding-path read_toc with it.
        # This survived review and 1423 tests because the test fake supplied a
        # tuple for `anomalies`, which iterates happily; the bug was unreachable
        # until the binding actually became importable on 3.10 (2026-07-29) and
        # then failed on the first real call.
        anomalies=sorted(
            module.anomaly_token(bit) for bit in module.Anomaly if bit & toc.anomalies
        ),
        toc_trusted=toc.trusted,
    )


def _audio_extent(module: Any, toc: Any) -> int:
    """Sectors of audio to read, from LBA 0: AccuDisc's own read plan.

    ``toc.leadout_lba`` is the disc's LAST lead-out. On an Enhanced CD that is
    the data session's, and between it and the audio sit session 1's lead-out,
    session 2's lead-in and a pregap, about 11,400 sectors no drive can read as
    CD-DA. Reading ``[0, toc.leadout_lba)`` there ground through the gap one
    failed read every ~20 s (*Under My Skin*, 2026-11-22: stuck at 202377 of
    211185; session 1 ends at 195656). ``plan_read_range`` with every argument
    at its default is AccuDisc's whole-disc policy (the one audio session, or a
    stated refusal), the same default its CLI applies; it was skipped when the
    read moved to the binding.

    *toc* must come from ``Device.read_toc_src()`` (the full TOC, with sessions):
    from ``read_toc()`` (format 0, no sessions) every Enhanced CD is refused.

    Raises ``RuntimeError`` when the plan is refused (several audio sessions, no
    audio, a session split by data, an untrusted map: AccuDisc's reason token is
    in the message), and when the audio does not start at LBA 0. Every consumer
    of the capture indexes it from LBA 0, and the TOC assembly already refuses
    the one shape that starts later (Mixed Mode, data first).
    """
    plan = module.plan_read_range(toc)
    if not plan.ok:
        msg = (
            "accudisc: no audio range to read on this disc"
            f" ({plan.reason.token}; disc lead-out {toc.leadout_lba})"
        )
        raise RuntimeError(msg)
    if plan.lba != 0 or not plan.count:
        msg = (
            f"accudisc: the audio starts at LBA {plan.lba}, not 0"
            f" (session {plan.session}, {plan.count} sectors); a disc whose audio"
            " does not start the program area is outside the CD-DA archival model"
        )
        raise RuntimeError(msg)
    return int(plan.count)


def readable_extent(fulltoc_raw: bytes) -> tuple[int, int] | None:
    """The sectors a far read may target on this disc, from its **saved** full TOC.

    ``(lo, hi)``: the session the audio is read from, from its first track's
    pregap to its own lead-out (AccuDisc's ``session_extent_at``, keyed by the
    plan's LBA, which :func:`_audio_extent` holds at 0). Pass it to every re-read
    as ``readable=``, so no far read, the cache defeat's or the engine's own
    before a retry or verify pass, lands between an Enhanced CD's sessions or past
    a short session's lead-out. Pure: no device is opened.

    ``None`` when the engine predates 0.51.0 (the re-reads then keep the old
    unbounded rule), and when the TOC maps no sessions (the format-0 degrade),
    where AccuDisc's own answer is the unbounded rule. Raises ``RuntimeError``
    when the TOC maps sessions and none holds the audio: that is the trap of
    planning from a session-less view (AccuDisc 2026-11-22i), and substituting
    the disc's lead-out would span the gap between sessions.
    """
    module = _binding("session extent")
    if not _has_feature(module, _FEATURE_READABLE_RANGE):
        return None

    def _run() -> tuple[int, int] | None:
        toc, _info = module.toc_from_full_toc(fulltoc_raw)
        _audio_extent(module, toc)  # the plan the capture read; its LBA is 0
        return _session_extent(module, toc)

    return _call(module, "session extent", _run)


def _session_extent(module: Any, toc: Any) -> tuple[int, int] | None:
    """:func:`readable_extent` for a TOC already folded and planned from LBA 0
    (:func:`_audio_extent` must have accepted it). ``None`` on an engine before
    0.51.0, as for the whole-TOC form."""
    if not _has_feature(module, _FEATURE_READABLE_RANGE):
        return None
    extent = module.session_extent_at(toc, 0)
    if extent is not None:
        return (int(extent[0]), int(extent[1]))
    if toc.sessions:
        msg = (
            "accudisc: the TOC maps sessions but none holds the audio at LBA 0;"
            " refusing to bound re-reads by the disc's lead-out"
        )
        raise RuntimeError(msg)
    log.info("no session map in the TOC; re-reads keep AccuDisc's unbounded far reads")
    return None


def _readable_kw(module: Any, readable: tuple[int, int] | None) -> dict[str, Any]:
    """``{"readable": (lo, hi)}`` for ``Device.read``, or nothing.

    Nothing when no extent was given or the engine has no such keyword; passing
    it to an older binding would raise ``TypeError`` and end the rip.
    """
    if readable is None or not _has_feature(module, _FEATURE_READABLE_RANGE):
        return {}
    return {"readable": readable}


def _warn_about_geometry(geom: TocGeometry) -> None:
    """Surface an untrusted or degraded TOC."""
    if not geom.toc_trusted:
        log.warning(
            "TOC geometry is untrusted (anomalies: %s) — the track map contradicts "
            "itself; this usually means copy protection, not damage",
            ", ".join(geom.anomalies) or "unspecified",
        )
    elif geom.degraded:
        log.warning(
            "TOC lead-in unavailable (%s) — geometry from the cooked track list; "
            "session count is %s",
            geom.degrade,
            geom.session_count if geom.session_count else "unknown",
        )


def read_toc(device: str) -> TocGeometry:
    """Track geometry via AccuDisc, tolerating an unreadable lead-in.

    Raises RuntimeError when the read itself fails; a *degrade* is a success and
    is reported in the result, not raised — failing it would break exactly the
    discs the degrade path exists to serve.
    """
    module = _binding("toc")
    geom = _call(module, "toc", lambda: _toc_geometry_from_binding(module, device))
    _warn_about_geometry(geom)
    return geom


#: The binding's ``Features.combos`` keys spelled the way this module publishes
#: them. They differ by one character on two keys (``c2_sub_raw`` vs
#: ``c2+sub_raw``). Kept as an explicit map rather than adopting the library's
#: spelling because ``c2+sub_raw`` is this seam's published contract and the key
#: that gates the single-pass capture: renaming it here would move a rename into
#: every caller, which is the opposite of what a seam is for.
_COMBO_KEY_ALIASES = {"c2_sub_raw": "c2+sub_raw", "c2_sub_q": "c2+sub_q"}


def _probe_features(device: str) -> tuple[bool, dict[str, bool]]:
    """``(c2_supported, combos)`` from ``Device.probe_features``.

    Best-effort: a device that will not open or will not answer yields
    ``(False, {})``, and the caller degrades to a read without C2 rather than
    failing. That is the honest reading — we could not establish C2 support, and
    asking a drive for pointers it never demonstrated is the worse error.

    ``C2Verdict.SUPPORTED`` is deliberately the only true: it means claimed **and**
    functional. ``UNVERIFIED`` is "could not tell", not a weaker yes.
    """
    module = _binding("features")

    def _run() -> tuple[bool, dict[str, bool]]:
        try:
            with module.Device(device) as dev:
                feats = dev.probe_features()
        except (module.AccuDiscError, OSError) as exc:
            log.debug("accudisc features failed for %s: %s", device, exc)
            return (False, {})
        combos = {_COMBO_KEY_ALIASES.get(k, k): v for k, v in feats.combos.items()}
        return (feats.c2_verdict == module.C2Verdict.SUPPORTED, combos)

    return _call(module, "features", _run)


def drive_supports_c2(device: str) -> bool:
    """True iff the drive both advertises AND functionally supports C2.

    Best-effort: any failure → False, and the caller degrades to a read with no
    C2 rather than aborting.
    """
    return _probe_features(device)[0]


def probe_combos(device: str) -> dict[str, bool]:
    """Per-combination READ CD support from the feature probe.

    Returns e.g. ``{"c2": True, "sub_raw": True, "c2+sub_raw": True, ...}`` — the
    ``c2+sub_raw`` key gates the single-pass audio+C2+subchannel capture. Empty
    dict when the probe could not answer. The key spelling is this module's
    contract, not the library's: see ``_COMBO_KEY_ALIASES``.
    """
    return _probe_features(device)[1]


# ── speed probes (page 2A, and the timed ladder) ──────────────────────────────


class SpeedRow(NamedTuple):
    """One rung of a ``probe_speed_ladder`` sweep.

    ``verdict`` is AccuDisc's own judgement of the rung and is the field that
    matters: ``admitted`` / ``duplicate:<n>`` / ``quantized:<n>`` / ``unknown``.
    It is ``None`` only when the engine did not supply one — an older build, or a
    ``points=1`` probe where nothing was judged.

    Kept a NamedTuple rather than a dataclass so existing positional reads still
    work, but every new call site should use the names: the fourth field is
    exactly the axis that ``(req, page2a, measured)`` could not express, and
    unpacking a fixed arity is how a consumer silently keeps ignoring it.
    """

    requested: int
    page2a: int
    measured: float
    verdict: str | None = None


def read_speed(device: str) -> tuple[int | None, int | None]:
    """``(current_kbps, max_kbps)``, or ``(None, None)`` when it cannot be read.

    MODE SENSE page 2A read at the correct offsets (max = page[8:10], current =
    page[14:16] — the fields ``cdrdao drive-info`` reports; the "page 2A lies"
    folklore is naive readers using the wrong ones). Instant: no disc spin-up.

    Never raises — every failure is ``(None, None)``, which callers read as
    "unknown". Note that ``max`` is the *advertised* ceiling; the drive's governor
    enforces a lower one on CD-DA and does not expose it (§9.3).

    **The library returns the pair the other way round.** ``Device.get_speed()``
    is documented ``(max_kbps, current_kbps)``; this function returns
    ``(current, max)`` and always has. Both are two ints in the same units, so a
    straight hand-over would type-check, run, and silently swap every caller's
    reading of the drive — `drive_speed` would take the advertised ceiling for
    the current rate and the current rate for the ceiling. The swap is written
    out below rather than hidden in a comprehension for exactly that reason, and
    it was verified against the drive with the two fields deliberately made to
    differ (8x: 1411 vs 7056), since at a drive's default they are equal and the
    order is unobservable.

    ``0`` maps to ``None``: an unsigned zero from the library means "did not
    report", and a caller told 0 kB/s has been handed a measurement nobody made.
    """
    module = _binding("speed")

    def _read() -> tuple[int | None, int | None]:
        try:
            with module.Device(device) as dev:
                max_kbps, cur_kbps = dev.get_speed()
        except (module.AccuDiscError, OSError) as exc:
            log.debug("accudisc speed failed for %s: %s", device, exc)
            return (None, None)
        return (cur_kbps or None, max_kbps or None)

    return _call(module, "speed", _read)


def set_speed(device: str, speed_x: int) -> bool:
    """Ask the drive to read at *speed_x* (Nx). ``True`` when the call succeeded.

    ``Device.set_speed`` prefers **SET STREAMING (0xB6)** — a ceiling the drive
    enforces — and falls back to the unprivileged ``CDROM_SELECT_SPEED`` when it
    cannot issue one. That two-tier behaviour is the reason this replaced the raw
    ``fcntl`` ioctl that used to live in :mod:`cdda2img.drive_speed`: the ioctl
    could only ever reach the weaker of the two mechanisms, so a ceiling AccuDisc
    had installed via SET STREAMING was being cleared — or not — by a *different*
    command than the one that set it, and nothing on either side would have said
    which. One call in both directions removes the question rather than answering
    it.

    Returning ``True``/``False`` rather than raising: every caller here is a
    courtesy (restore the drive, step a rung), and a drive that declines has not
    broken a rip. The boolean exists so a caller can still *say* it did not take —
    a bare ``None`` would make "asked and refused" indistinguishable from "asked
    and it worked", which is the shape of the gap this whole change is closing.

    ``speed_x = 0`` is the "fastest the drive can manage" sentinel, passed through
    unchanged; it is the one value that is a command rather than a rate.
    """
    module = _binding("set speed")

    def _set() -> bool:
        try:
            with module.Device(device) as dev:
                dev.set_speed(speed_x)
        except (module.AccuDiscError, OSError) as exc:
            log.debug("accudisc set_speed(%d) failed for %s: %s", speed_x, device, exc)
            return False
        return True

    return _call(module, "set speed", _set)


def _speed_ladder_binding(module: Any, device: str) -> list[SpeedRow]:
    """``speed_ladder_rows`` over ``Device.probe_speed_ladder``.

    ``points=3`` — the default, and load-bearing rather than incidental. It cuts
    the span into three bands and measures every rung in each, and **only at
    ``points=3`` does any rung get a verdict other than UNKNOWN**; a ladder
    derived from point samples is a confident wrong answer.

    The span is the planned audio extent (:func:`_audio_extent`) since 2026-11-22.
    It was left to the library before, for the reason below, which still holds
    for a single-session disc, where the two are the same. Our migration plan had recorded
    the CLI's span as ``lba = leadout/4, count clamped to leadout/2`` — true of
    the *non-sweep* probe, and wrong here: at ``points=3`` the CLI opens out to
    the whole disc, because three bands of the middle half are three samples of
    much the same neighbourhood and nothing in the output would say so. AccuDisc
    caught that before it cost a run (§ce.3). Passing no span gets their
    computation instead of our copy of it — and a correction we copy is a
    correction we can copy wrong.

    ``measured_x`` is the middle band, matching the CLI's ``measured=`` token, so
    the rows this returns are identical on both transports — including the
    verdict class, once :func:`_verdict_class` has stripped the ``:<rung>`` suffix
    that only the CLI carries.
    """
    with module.Device(device) as dev:
        # The span is the planned audio, not the library's default [0, lead-out):
        # on an Enhanced CD the slow rungs' outer windows lie past session 1's
        # end (Under My Skin: the 4x window at 202377, session 1 ending at
        # 195656), where every read fails after the drive's retries. AccuDisc's
        # advice, 2026-11-22a.
        count = _audio_extent(module, dev.read_toc_src()[0])
        with _handle_cancel(module, dev):
            rungs = dev.probe_speed_ladder(points=3, lba=0, count=count)
    return [
        SpeedRow(r.requested_x, r.reported_x, r.measured_x, _verdict_class(r.verdict))
        for r in rungs
    ]


def _verdict_class(raw: Any) -> str | None:
    """The verdict *class* — ``admitted``/``duplicate``/``quantized``/``unknown``.

    Normalised so the two transports produce the **same string**, not merely
    equivalent information. That took a correction: the CLI prints
    ``verdict=duplicate:40`` while the binding's enum yields ``duplicate`` and
    carries the collapsed-onto rung in a separate ``equiv_x`` field. So the raw
    tokens differ, and the suffix is stripped here rather than at the call sites.

    The divergence was invisible in testing because ``admitted`` — the only
    verdict the ladder policy compares against — has no suffix on either side.
    A future branch on ``duplicate`` would have matched on one carrier and not
    the other, which is the shape of a bug that survives every test that does not
    happen to use the affected value.

    The collapsed-onto rung is dropped rather than parsed: nothing consumes it,
    and a field that is populated on one transport only is worse than absent.
    """
    if raw is None:
        return None
    token = getattr(raw, "token", None) or getattr(raw, "name", None) or raw
    return str(token).split(":", 1)[0].strip().lower() or None


def speed_ladder_rows(device: str) -> list[SpeedRow]:
    """Timed streaming reads per rung: ``(req, page2a, measured, verdict)``.

    *req* is what was asked for, *page2a* what the drive settled on (0 = the page
    did not report), *measured* the achieved throughput in X, *verdict* AccuDisc's
    own judgement of the rung. The probe performs real reads, so it warms the disc
    and **leaves the drive at its last rung** — restoring it is the caller's job
    (``drive_speed.admitted_ladder``).

    **Empty list when the probe fails on the device or media** (``AccuDiscError``,
    ``OSError``); :func:`drive_speed.admitted_ladder` then degrades to one rung at
    the drive's maximum. This must be a return and not a raise: the probe runs
    *after* a whole disc has been read and AccurateRip has disagreed, so raising
    here discards a finished rip. It became reachable in AccuDisc 0.37.0, which
    returns the drive's error from a probe that read no sector at all, where it
    used to return a table of zeroes. ``AbiMismatch`` still raises: it is a build
    fault, and hiding it here would surface it on the next call that matters
    (the same rule as :func:`_best_effort_device_op`).

    The verdict is the whole point of the fourth field: ``req == page2a`` cannot
    detect a rung that is real-but-redundant, because both of its operands derive
    from the same advertised ceiling, so the equality cross-checks the drive's
    *quantiser* and never its ceiling. With the Plextor uncap set, page 2A
    advertises the 48x **data** ceiling while CD-DA is governed to 40x, and
    ``req=48 page2a=48 measured=22.96`` sits above ``req=40 page2a=40
    measured=23.68`` — one speed wearing two labels, the top one slower than the
    rung below it. Only a rate comparison sees that, and AccuDisc's verdict
    (``duplicate:40``) is a rate comparison made against three radii.

    The enum gives ``duplicate`` with the collapsed-onto rung in a separate
    field; :func:`_verdict_class` normalises to the verdict *class*, which is
    what a caller acts on.

    ``min_x``/``max_x`` are deliberately **not** surfaced: they are ``None`` (not
    ``0.0``) when no gradient was measured, and this row type has no way to carry
    that distinction without inviting a caller to flatten it. The verdict already
    encodes what the gradient was measured *for*.
    """
    module = _binding("speed ladder")

    def _probe() -> list[SpeedRow]:
        try:
            return _speed_ladder_binding(module, device)
        except module.AbiMismatch:
            raise
        except (module.AccuDiscError, OSError) as exc:
            log.warning(
                "accudisc speed ladder probe failed on %s (%s); no rungs measured",
                device,
                exc,
            )
            return []

    return _call(module, "speed ladder", _probe)


def engine_version() -> str:
    """AccuDisc's version banner, for the RLOG block. Device-free; never raises.

    Recorded verbatim so a rip can be traced to the build that produced it. A
    missing version degrades to a placeholder rather than raising — it must not
    fail a rip that has already succeeded, which is also why it uses the module
    function and not a ``Device`` method: routing it through the drive would let
    a tray opened one second early turn good provenance into "version unknown".

    The ``[transport: …]`` suffix this used to carry is gone. It existed because
    a silent fallback between two carriers would otherwise leave a rip log unable
    to say which one read the disc; with one carrier it was a constant, and a
    constant in a provenance field is noise that reads like information.
    """
    try:
        module = _binding("version")
    except RuntimeError:
        return "accudisc (version unknown)"
    try:
        banner = f"accudisc {module.version_string()}"
    except Exception:
        log.debug("accudisc version_string() failed", exc_info=True)
        return "accudisc (version unknown)"
    return banner + _binding_skew(module)


def _binding_skew(module: Any) -> str:
    """`` (binding X.Y.Z)`` when the Python binding was built for a different
    library than the one loaded, else ``""``.

    ``version_string()`` names the LOADED library. An older binding loads a newer
    library without complaint, by design (AccuDisc 2026-11-25ac: the size rules
    make it safe), so the banner alone read ``0.59.0`` from a pipx venv still
    holding the 0.52.0 binding, with none of 0.53-0.59's surface bound. Shown only
    on a mismatch: a constant suffix in a provenance field is noise."""
    binding = getattr(module, "version", None)
    loaded = getattr(module, "library_version", None)
    if not isinstance(binding, tuple) or loaded is None:
        return ""
    try:
        if tuple(loaded()) == binding:
            return ""
    except Exception:
        log.debug("accudisc library_version() failed", exc_info=True)
        return ""
    return f" (binding {'.'.join(str(x) for x in binding)})"


@dataclass(frozen=True)
class DriveOffsetLookup:
    """What AccuDisc's compiled table knows about one drive's READ offset.

    A re-wrap of their ``DriveOffset`` rather than a pass-through, for the seam
    rule: their type is defined in the binding, so handing it out would put an
    ``accudisc``-owned class in the hands of modules that must not import
    ``accudisc``. Only the fields a caller here consumes are carried across.

    ``read_offset is None`` means the sources DISAGREE — it is not "unknown" and
    it must never be flattened to 0. Applying a wrong offset shifts the audio
    silently, which is why AccuDisc refuses to pick and surfaces every candidate
    in ``candidates`` instead. That is the same trap as ``C2Verdict.UNVERIFIED``
    mapping to False: a refusal to answer is not a weaker answer.
    """

    vendor: str
    product: str
    read_offset: int | None
    sources: frozenset[str]
    ar_submissions: int
    ar_agree_pct: int
    candidates: tuple[tuple[int, frozenset[str]], ...]
    truncated: bool
    generic_product: bool


def drive_offset_lookup(vendor: str, product: str) -> DriveOffsetLookup | None:
    """Read offset for the INQUIRY pair *(vendor, product)*, or ``None``.

    Device-free: AccuDisc's table is compiled into the library, so this opens no
    drive and needs no disc. ``None`` means no source holds the drive.

    **The key is the product; the vendor only narrows.** A vendor matching no row
    is not a rejection, so passing ``""`` still answers wherever the product is
    unambiguous — deliberate on their side, because firmware reports that field
    inconsistently (empty, the host adapter's ``SATA``, the OEM rather than the
    badge). An empty *product* is the one hard refusal and returns ``None``.

    Replaced the local AccurateRip catalogue (``drive_offsets.db``) on
    2026-08-27: one consolidated table, maintained by AccuDisc, keyed the way the
    drive actually identifies itself. Note that REDUMP and AccurateRip are **one
    source, not two** — a row held by both means "unrevised since 2022", never
    corroboration — so ``sources`` is provenance, not a confidence score.
    """
    module = _binding("drive offset lookup")
    info = _call(
        module, "drive offset lookup", lambda: module.offset_for(vendor, product)
    )
    if info is None:
        return None
    return DriveOffsetLookup(
        vendor=info.vendor,
        product=info.product,
        read_offset=info.read_offset,
        sources=frozenset(info.sources),
        ar_submissions=info.ar_submissions,
        ar_agree_pct=info.ar_agree_pct,
        candidates=tuple((v, frozenset(s)) for v, s in info.values),
        truncated=info.truncated,
        generic_product=info.generic_product,
    )


def _log_read_caveats(stats: Any, what: str, module: Any = None) -> None:
    """Reconstruct the retired CLI's exit-3 verdict from ``ReadStats`` and log it.

    Exit 3 was **not** a library return. ``cli/main.c`` computed it after the read
    from three counters — ``(hard_errors || sectors_suspect || sectors_flagged)
    ? 3 : 0`` — and ``Device.read`` raises on genuine failure and discards ``rc``
    otherwise. So the caveat signal exists only because this side rebuilds it.
    That was written to stop the binding reporting "clean" on exactly the discs
    where the CLI said "delivered, but gate it"; with the CLI gone it is no longer
    a parity measure but the **only** source of the signal, which makes it more
    load-bearing than when it was added, not less.

    Neither value fails a read, which is why this only logs.
    "Delivered with caveats" means the image is complete (AccuDisc zero-fills
    hard-unreadable sectors and flags them); whether it is *trustworthy* is
    AccurateRip's and CTDB's question, not the engine's.

    The subchannel counters have no CLI equivalent at all — the exit code cannot
    carry them — so they are reported here as the extra the binding buys. A rip can
    pass every audio gate and still have lost the disc's structure: Q carries the
    pre-gaps and INDEX points, and it fails independently of the audio.

    **The reason for reporting them is NOT the speed cliff.** This docstring cited
    "98% at 24x, 47% at 32x" as the motivation; that model is superseded
    (`RECOVERY.md` §12.3/§12.8 — one run read clean at 40/32/8x and dirty at 24/4x,
    which is non-monotone and so cannot be a cliff). The counters are worth
    reporting because Q health is a real quantity the audio gates cannot see. The
    justification moved; the reporting was right for a different reason.
    """
    if stats.subq_total:
        log.debug(
            "accudisc %s subchannel: %d/%d Q frames good (%d bad)",
            what,
            stats.subq_ok,
            stats.subq_total,
            stats.subq_bad,
        )
    # *module* is optional so the caveat tests can call this with a fake stats
    # object and no binding; without it the speed report is skipped rather than
    # guessed at, which is the same rule as everywhere else here — absent
    # capability information is not evidence of anything.
    if module is not None:
        _log_speed_adopted(stats, what, module)
    if not (stats.hard_errors or stats.sectors_suspect or stats.sectors_flagged):
        log.debug("accudisc %s: clean (%d sectors)", what, stats.sectors_read)
        return
    log.debug(
        "accudisc %s: completed with caveats — %d hard, %d suspect, %d flagged "
        "(the subprocess transport would have exited 3 here)",
        what,
        stats.hard_errors,
        stats.sectors_suspect,
        stats.sectors_flagged,
    )


#: ``ReadStats`` carries ``speed_requested_x``/``speed_honoured_x`` and the derived
#: ``speed_quantized`` (AccuDisc 0.7.0). Feature-detected, never version-checked:
#: **absent is not the same as "not quantized"**, so a ``getattr`` default would
#: turn "this engine cannot tell us" into a positive claim that the drive complied.
_FEATURE_SPEED_HONOURED = "speed_honoured"


def _log_speed_adopted(stats: Any, what: str, module: Any) -> None:
    """Report the speed the drive actually adopted, from the engine's own answer.

    This replaced a page-2A read-back on our side (2026-08-09, AccuDisc §2026-08-09a).
    Ours ran *before* handing off, and ``Device.read`` sets ``speed_x`` again inside
    its own handle at the head of the read — so our number described the drive at a
    moment that the authoritative request then superseded. Two measurements of one
    quantity, and the one we kept was the earlier and weaker of them. AccuDisc's CLI
    derives its own notice from these same fields, so a consumer reading them cannot
    disagree with the CLI about the same read.

    **Never hand-roll the comparison.** Four states share two numbers and three of
    them involve a zero: nothing-asked is ``(0, 0)``, a *failed* set is ``(N, 0)``,
    quantized is ``(16, 8)``, honoured is ``(8, 8)``. A bare
    ``honoured < requested`` reports the failed set as quantized (``0 < 16``);
    treating the zero as benign reports it as honoured. Both are well-formed, both
    are wrong, and they are wrong in opposite directions — so the nonzero test lives
    in ``ReadStats.speed_quantized`` and we use theirs.

    A quantized read is logged at **INFO**: it is not a fault, and a drive snapping
    16x down to 8x is ordinary. It matters because a rip *labelled* with a speed it
    never ran at poisons every comparison drawn against it afterwards.

    Scope, stated because it is easy to over-read: these are the **pass** speed, set
    once and read back once. The AR-recovery ladder makes one read per rung, so the
    same pair does describe each of its attempts (:class:`SpanRead`,
    ``recovery_attempts_track_<n>``). An engine-side ``speed_ladder`` moves speed
    mid-read, and a scalar pair cannot record that — AccuDisc said so explicitly
    rather than widening the field to look like it covers it. The pre-flight answer there is
    ``probe_speed_ladder(points=3)``'s ``QUANTIZED`` verdict, which is the drive
    telling us directly (their `speeds.c:163-166` — the only exact clause in that
    verdict function, no radius caveat).
    """
    if not _has_feature(module, _FEATURE_SPEED_HONOURED):
        return
    requested = getattr(stats, "speed_requested_x", 0)
    if not requested:
        return  # nothing was asked; the drive ran at its own management
    honoured = getattr(stats, "speed_honoured_x", 0)
    if not honoured:
        # Asked, no answer. AccuDisc populates this ONLY when the set returned OK,
        # so a zero here is a failed set or an unreadable page 2A — never evidence
        # the request was honoured. Distinct from quantized, and it needs saying:
        # the rip is about to be labelled with a speed nobody confirmed.
        log.warning(
            "accudisc %s: asked for %dX and the drive did not report back — "
            "the read speed is unconfirmed",
            what,
            requested,
        )
        return
    if stats.speed_quantized:
        log.info(
            "accudisc %s: asked for %dX, drive adopted %dX (quantized)",
            what,
            requested,
            honoured,
        )
    else:
        log.debug("accudisc %s: reading at %dX as requested", what, honoured)


def _split_streams(chunk: Any, files: dict[str, Any]) -> None:
    """De-interleave one chunk into its per-stream files.

    ``chunk.data`` is valid **only** for the duration of the sink call: with
    ``copy=False`` it is a ``memoryview`` over library memory, and a view that
    escapes the call raises ``RetainedBufferError`` rather than quietly reading
    freed bytes. Every slice here is consumed before returning.

    The lengths come from the chunk rather than from constants because the
    request decides them: ``c2_len``/``sub_len`` are zero when those streams were
    not requested, and hard-coding 294/96 would mis-slice a pcm-only read.
    """
    for i in range(chunk.nsec):
        base = i * chunk.sector_len
        if "pcm" in files:
            files["pcm"].write(chunk.data[base : base + chunk.audio_len])
        if "c2" in files and chunk.c2_len:
            off = base + chunk.audio_len
            files["c2"].write(chunk.data[off : off + chunk.c2_len])
        if "sub" in files and chunk.sub_len:
            off = base + chunk.audio_len + chunk.c2_len
            files["sub"].write(chunk.data[off : off + chunk.sub_len])


def _census_c2(chunk: Any, damage: bytearray, first: int) -> None:
    """Mark, per sector, whether C2 fired anywhere in it — the fallback lane.

    **Superseded 2026-08-08 by AccuDisc 0.5.0's caller-owned buffers** and kept
    only for a binding that predates them. The engine's own ``status_map`` is
    better on every axis: it costs no Python per sector, and it distinguishes
    ``HARD`` (nothing delivered) from ``C2`` (delivered and flagged), which these
    bytes cannot — a zero-filled hard sector has an all-ones C2 block here and
    reads as ordinary damage.

    Reached only via :func:`_supports_caller_map` returning ``False``. Kept
    rather than deleted because our read path resolves the binding from a live
    build tree, so a checkout of 0.4.x is one ``git checkout`` away in a
    directory this project does not control.

    ``bytes(...).count(0)`` is one C-level pass; ``any(memoryview)`` is a
    per-byte interpreter loop, ~173,000 steps per chunk. The copy is 294 B per
    sector against the 2352 B already being written for the same sector.
    """
    if not chunk.c2_len:
        return
    for i in range(chunk.nsec):
        off = i * chunk.sector_len + chunk.audio_len
        c2 = bytes(chunk.data[off : off + chunk.c2_len])
        if c2.count(0) != chunk.c2_len:
            damage[first + i] = 1


# Map states that mean "the audio here is not intact". Named rather than
# inlined because the complement — what counts as healthy — is the judgement:
# PENDING is the unread frontier and is NOT damage, and RECOVERED is a success,
# not a failure. Both are easy to sweep into "anything non-OK is bad", which
# would draw an unread disc as a destroyed one.
_MAP_DAMAGE_STATES = ("C2", "HARD", "SUSPECT")

# CONDITION on wiring recovery profiles into this read (AccuDisc §2026-08-08d):
# the map is one byte per sector with priority `hard > suspect > recovered > C2 >
# ok`, so a **higher state masks a lower one that also applies** — a recovered
# sector whose winning copy still had C2 fired displays as RECOVERED and its C2
# is invisible here, while `sectors_flagged++` counts it regardless.
#
# Unreachable today: RECOVERED has THREE independent gates in their engine —
# `overlap_sectors` (engine.c:514), `c2_retries` (:536) and `verify_passes >= 2`
# (:574) — and this read leaves all three at zero. Every shipped recovery profile
# sets at least one, and `overlap_sectors` is set independently of `c2_retries`,
# so the masking arrives with the profiles rather than with any single knob.
# Their `engine.c:512-514` runs before `bits[]` exists at :520-523, so the
# overlap path cannot even record the C2 it masked. Revisit the damage projection
# at that point; do not assume this list is still complete.


#: 1x CD-DA = 75 sectors/s x 2352 B ≈ 176 kB/s. Duplicated from ``drive_speed``
#: rather than imported: that module reaches the drive *through* this one, so
#: importing it back would make the seam depend on its own caller.
_KBPS_PER_X = 176


@dataclass(frozen=True)
class ReadLanes:
    """Everything a live renderer needs from a whole-disc read, handed over once.

    Passed to ``read_disc_c2``'s *map_cb* **before the first sector is read**, so
    the caller holds every reference for the whole read and nothing is delivered
    late. One object rather than four callbacks because these are answers to one
    question — "what is this read going to look like?" — and a renderer that got
    them piecemeal would have to cope with each arriving or not.

    ``damage`` and ``subq`` are one byte per sector, written by the reader as
    sectors arrive: non-zero means "not intact here". ``subq`` is ``None`` when
    the engine cannot supply a Q verdict, which is **not** the same as a clean
    subchannel and must not render as one — we do not compute that lane
    ourselves, because a hard sector arrives zero-filled and a zero Q frame
    fails CRC, so a DIY lane fabricates damage exactly where audio is already
    gone.

    ``track_starts`` is 0-based LBAs, in order, for the status line's track
    number. ``speed_x`` is the drive's actual rate, ``None`` when it did not
    report — a caller shown ``0x`` has been handed a measurement nobody made.
    """

    sectors: int
    damage: bytearray
    subq: bytearray | None
    track_starts: tuple[int, ...]
    speed_x: int | None


#: AccuDisc's capability name for a caller-owned ``status_map`` buffer
#: (their ``accudisc.features``, shipped 2026-08-08). Names are added, never
#: removed or repurposed, so membership is safe to test forever and an absent
#: name is safe to read as "older binding".
_FEATURE_CALLER_MAPS = "caller_map_buffers"

#: AccuDisc's capability name for the parallel Q-subchannel health lane. A
#: **separate** name from the buffer capability and tested separately: a binding
#: could ship either without the other, and reusing one check would either
#: request a field that does not exist or decline one that does.
_FEATURE_SUBQ_MAP = "subq_map"

#: AccuDisc's capability name for ``Device.read(cache_defeat=True)`` (0.49.0): one
#: sector read 5000 away before the first transfer, so a re-read straight after
#: another read is not answered from the drive's cache. Measured on the LITE-ON
#: only. When the name is absent the keyword is **omitted**, never passed as
#: ``False``: an older binding raises ``TypeError`` on an unknown keyword, which
#: neither ``_call`` nor the recovery ladder translates, so asking would end the
#: rip instead of degrading the read.
_FEATURE_CACHE_DEFEAT = "cache_defeat"

#: ``toc_from_full_toc`` (0.50.0, AccuDisc ``f93d1bd``, 2026-11-21): a ``Toc``
#: folded from saved READ TOC format-2 bytes with no device, by the same code
#: ``read_toc_src`` runs live, so a dump and a live read cannot disagree.
_FEATURE_TOC_FROM_FULL_TOC = "toc_from_full_toc"

#: ``Device.read(readable=(lo, hi))`` and ``session_extent_at`` (0.51.0, AccuDisc
#: ``3357cf2``, 2026-11-22): every far read the engine makes, the cache defeat's
#: and its own before each retry, rescue and verify pass, stays inside ``[lo,
#: hi)``. Omitted, never passed as ``None``, on an engine without it: an older
#: binding raises ``TypeError`` on the keyword, as for ``cache_defeat``.
_FEATURE_READABLE_RANGE = "readable_range"

#: ``Device.read(budget_cmds=, budget_speed_changes=)`` and the always-filled
#: ``ReadStats.budget_spent_cmds`` / ``budget_spent_changes`` (0.57.0, AccuDisc
#: ``a3a6557``, 2026-11-25): the engine's own recovery work inside one read.
#: cdda2img passes no budget yet (adoption waits for kgr's series); it books
#: what each recovery read spent, for PROV ``recovery_engine_work``.
_FEATURE_READ_BUDGET = "read_budget"


_FEATURE_READ_POLICY = "read_policy"
#: ``ReadStats.cmds`` / ``cmds_failed`` / ``us`` / ``won_by`` / ``speed_changes``
#: and the ``Stage`` / ``Origin`` enums (0.53.0), filled on every read.
_FEATURE_EFFORT_STATS = "effort_stats"
_FEATURE_COMPARE_READ = "compare_read"

#: Every AccuDisc 0.53-0.59 feature a rip turns on (kgr, 2026-11-25: "I would
#: rather do my tests against 0.59.0 with all new features enabled"). A rip
#: refuses an engine missing any of them rather than run half of them while the
#: user believes all are on (``cdda2img._require_engine_features``).
RIP_FEATURES = (
    _FEATURE_READ_POLICY,
    _FEATURE_COMPARE_READ,
    _FEATURE_READ_BUDGET,
    "shift_search",
    "rescue_by_rung",
)

#: Where cdda2img overrides AccuDisc's read-policy table, per purpose. Revision 2
#: leaves ``shift_search`` off in ``SPAN_RESCUE`` pending a hardware A/B; kgr
#: turned every new feature on for his tests (2026-11-25), so it is on, and PROV
#: ``recovery_policy_overrides`` says so beside the table's own reason bit.
_POLICY_OVERRIDES: dict[str, dict[str, Any]] = {"SPAN_RESCUE": {"shift_search": True}}


def missing_rip_features() -> list[str]:
    """The :data:`RIP_FEATURES` the engine lacks (all of them without a binding)."""
    module, _why = _import_binding()
    if module is None:
        return list(RIP_FEATURES)
    return [f for f in RIP_FEATURES if not _has_feature(module, f)]


class PolicyMismatch(RipAborted):
    """A recovery read the read policy cannot serve: it refused the intent, or it
    chose a request our sink cannot take. Stops the rip (exit 3).

    Deliberately not a ``RuntimeError`` or ``OSError``: the recovery loops catch
    those as one failed read and try the next, and a contract failure repeats on
    every read. Skipped past, it records ``<speed>:error`` on every attempt and
    every strategy misses, which is how ``dd089ef``'s bug stayed silent."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(
            EXIT_INVESTIGATE,
            reason,
            [
                detail,
                "This is a defect in what cdda2img asked AccuDisc's read policy "
                "for, not damage on the disc; it would repeat on every read.",
            ],
        )


@dataclass
class RecoveryPolicy:
    """What :func:`accudisc_read_policy` needs to know about one rip's recovery,
    and what it chose (PROV ``recovery_policy``).

    *admitted* is the recovery ladder the rip bound (the user's rungs under
    ``--ad-ladder``): the policy refuses a ``speed_x`` outside it and builds the
    span rescue ladder from it."""

    admitted: tuple[int, ...]
    c2_usable: bool
    readable: tuple[int, int] | None
    seen: dict[str, set[str]] = field(default_factory=dict)

    def record(self) -> str | None:
        """``<purpose>:r<revision>:<reasons>`` per distinct choice, comma-separated."""
        items = [f"{k}:{v}" for k in sorted(self.seen) for v in sorted(self.seen[k])]
        return ",".join(items) or None

    def overrides_record(self) -> str | None:
        """The overrides that applied, ``<purpose>:<field>=<value>``."""
        items = [
            f"{purpose.lower()}:{name}={'on' if value is True else value}"
            for purpose, fields in sorted(_POLICY_OVERRIDES.items())
            if purpose.lower() in self.seen
            for name, value in sorted(fields.items())
        ]
        return ",".join(items) or None


_POLICY: contextvars.ContextVar[RecoveryPolicy | None] = contextvars.ContextVar(
    "cdda2img_recovery_policy"
)


@contextlib.contextmanager
def recovery_policy(
    admitted: Sequence[int], *, c2_usable: bool, readable: tuple[int, int] | None
) -> Iterator[RecoveryPolicy]:
    """Fill every recovery read inside the block from AccuDisc's read policy.

    Outside it (the capture, the track preview, the bench tools) reads are built
    as before. Inside it the policy owns every field that decides what a read
    does; the seam adds only the sink, maps and cancel flag."""
    policy = RecoveryPolicy(tuple(admitted), c2_usable, readable)
    token = _POLICY.set(policy)
    try:
        yield policy
    finally:
        _POLICY.reset(token)


def _policy_c2(default: bool) -> bool:
    """Whether a windowed read carries C2: the policy's answer inside a rip's
    recovery (``GATED_REREAD`` asks for C2 whenever the drive has it), else
    *default*."""
    policy = _POLICY.get(None)
    return default if policy is None else policy.c2_usable


def _policy_kwargs(
    module: Any, purpose: str, lba: int, count: int, speed_x: int | None
) -> dict[str, Any] | None:
    """The policy-owned ``Device.read`` keywords for one recovery read, or
    ``None`` outside a rip's recovery.

    The per-read budget is what is left of the rip's (:func:`drive_work.engine_budget`,
    which refuses the read when nothing is left rather than pass 0, which means
    unlimited). The choice is recorded for PROV."""
    policy = _POLICY.get(None)
    if policy is None:
        return None
    cmds, changes = drive_work.engine_budget()
    try:
        chosen = module.read_policy(
            module.Purpose[purpose],
            lba,
            count,
            c2_usable=policy.c2_usable,
            admitted=policy.admitted,
            speed_x=speed_x or 0,
            readable=policy.readable,
            budget_cmds=cmds,
            budget_speed_changes=changes,
        )
    except getattr(module, "AccuDiscError", _NeverRaised) as exc:
        reason = f"AccuDisc's read policy refused a {purpose.lower()} read"
        detail = (
            f"lba {lba}+{count} at {speed_x or 0}X, admitted "
            f"{list(policy.admitted)}, c2_usable={policy.c2_usable}: {exc}"
        )
        raise PolicyMismatch(reason, detail) from exc
    kw = chosen.read_kwargs()
    kw.update(_POLICY_OVERRIDES.get(purpose, {}))
    names = sorted(
        r.name.lower()
        for r in module.PolicyReason
        if r.name is not None and r in chosen.reasons
    )
    policy.seen.setdefault(purpose.lower(), set()).add(
        f"r{chosen.revision}:{'+'.join(names) or 'none'}"
    )
    return kw


class NoVerifyRung(RuntimeError):
    """The read policy found no admitted rung a verifying read may use: every one
    left is the reference's or the excluded one (``REFERENCE_VERIFY``)."""


@dataclass(frozen=True)
class VerifyRead:
    """One full read held sector by sector against the capture (AccuDisc 0.59.0
    ``compare_read`` under ``REFERENCE_VERIFY``).

    *first_disagreement* is the first LBA whose state is neither ``AGREE`` nor
    ``AGREE_C2``, or ``None`` when every sector agreed byte for byte."""

    speed_requested: int
    speed_honoured: int | None
    agree: int
    agree_c2: int
    differ: int
    shifted: int
    hard: int
    not_compared: int
    first_disagreement: int | None
    policy: str


def verify_against_capture(
    device: str,
    capture: Path,
    *,
    ref_speed_x: int,
    exclude_speed_x: int,
    admitted: Sequence[int],
    c2_usable: bool,
    readable: tuple[int, int] | None,
    on_speed: Callable[[int], None] | None = None,
) -> VerifyRead:
    """Read the disc again and compare every sector with *capture* (raw PCM from
    LBA 0, as the capture wrote it: no offset arithmetic on either side).

    AccuDisc's read policy picks the rung: the nearest admitted one other than
    *ref_speed_x* (the reference's honoured speed) and *exclude_speed_x*;
    :class:`NoVerifyRung` when none is left. *on_speed* hears it before the read
    starts. The reference callback runs on the engine's buffer thread and reads
    the capture through its own handle."""
    module = _binding("compare read")
    count = capture.stat().st_size // _SECTOR_BYTES
    try:
        chosen = module.read_policy(
            module.Purpose.REFERENCE_VERIFY,
            0,
            count,
            c2_usable=c2_usable,
            admitted=tuple(admitted),
            speed_x=0,
            readable=readable,
            ref_speed_x=ref_speed_x,
            exclude_speed_x=exclude_speed_x,
        )
    except module.InvalidArgument as exc:
        raise NoVerifyRung(str(exc)) from exc
    kw = chosen.read_kwargs()
    if on_speed is not None:
        on_speed(int(kw["speed_x"]))
    names = sorted(
        r.name.lower()
        for r in module.PolicyReason
        if r.name is not None and r in chosen.reasons
    )

    def run() -> Any:
        with (
            capture.open("rb") as fh,
            module.Device(device) as dev,
            _cancellable(module) as cancel,
        ):

            def reference(lba: int, n: int) -> tuple[bytes, None]:
                fh.seek(lba * _SECTOR_BYTES)
                return fh.read(n * _SECTOR_BYTES), None

            return dev.compare_read(reference=reference, **kw, **cancel)

    result = _call(module, "compare read", run)
    states = bytes(result.agree_map)
    ok = {int(module.AgreeState.AGREE), int(module.AgreeState.AGREE_C2)}
    first = next((i for i, b in enumerate(states) if (b & 0x0F) not in ok), None)
    stats = result.compare
    return VerifyRead(
        speed_requested=int(kw["speed_x"]),
        speed_honoured=_speed_x_or_none(module, result.stats),
        agree=stats.agree,
        agree_c2=stats.agree_c2,
        differ=stats.differ,
        shifted=stats.shifted,
        hard=stats.hard,
        not_compared=sum(
            1 for b in states if (b & 0x0F) == int(module.AgreeState.NOT_COMPARED)
        ),
        first_disagreement=first,
        policy=f"r{chosen.revision}:{'+'.join(names) or 'none'}",
    )


def _book_engine_work(module: Any, stats: Any) -> None:
    """Book a recovery read's own engine spend to the rip's drive work.

    Outside a rip's recovery this is a no-op (no budget is active), which is what
    keeps the capture and the track preview out of it. On an engine before 0.57.0
    nothing is booked, so the record is absent rather than a false zero."""
    if _has_feature(module, _FEATURE_READ_BUDGET):
        drive_work.book_engine(
            int(stats.budget_spent_cmds), int(stats.budget_spent_changes)
        )


def _has_feature(module: Any, name: str) -> bool:
    """Whether the binding publishes capability *name* in ``accudisc.features``.

    Type is checked before membership: ``in`` works on ``str``, ``list`` and
    ``dict``, so a ``features`` that is not a set would answer plausibly and by
    accident — the string ``"caller_map_buffers subq_map"`` contains
    ``"subq_map"``, and also contains ``"map"``.

    A binding with no ``features`` at all answers ``False``. That is right for
    every capability *except* caller buffers, which predates the attribute and
    has its own signature fallback — see :func:`_supports_caller_map`.
    """
    features = getattr(module, "features", None)
    return isinstance(features, (frozenset, set)) and name in features


def _supports_caller_map(dev: Any, module: Any = None) -> bool:
    """Whether this binding accepts a caller-owned ``status_map`` buffer.

    **Feature detection, never a version check** — AccuDisc shipped this in the
    Python layer alone, so ``library_version()`` stays ``(0, 5, 0)`` across the
    change (their §2026-08-08c.6). A version guard here would be permanently
    false while looking exactly right.

    Two probes, in order of how much they are *meant* to be interface.

    ``accudisc.features`` is the answer and is preferred whenever present. It
    exists because we reported the second probe as a fragility and AccuDisc ruled
    it a defect in what they had shipped: they told us to feature-detect and left
    a type annotation doing the job, with no test of theirs naming it (their
    §2026-08-08e).

    The signature probe stays as the fallback, because a binding old enough to
    lack ``features`` is exactly the one it has to answer for. Asked of the
    **open device**, not of ``module.Device``: that is the object whose ``read``
    we are about to call. The test is "``bool`` is not the whole annotation", not
    "the annotation is the string we expect" — pinning the current spelling would
    make a later ``bool | memoryview`` read as an old binding and drop us to the
    census silently, on a binding that supports the feature. ``isinstance(ann,
    str)`` is required because the text form exists only under ``from __future__
    import annotations``; without it the annotation is a type object and a
    string comparison would answer wrongly rather than fall back.
    """
    if isinstance(getattr(module, "features", None), (frozenset, set)):
        return _has_feature(module, _FEATURE_CALLER_MAPS)
    try:
        param = inspect.signature(dev.read).parameters["status_map"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    ann = param.annotation
    return isinstance(ann, str) and ann.strip() not in {"bool", "'bool'", '"bool"'}


def _drive_speed_x(dev: Any) -> int | None:
    """The drive's current rate as a plain multiplier, or ``None``.

    ``Device.get_speed()`` is ``(max, current)`` — the opposite order from this
    module's own :func:`read_speed`, a swap that type-checks and runs and would
    silently report the advertised ceiling as the working rate. Destructured
    explicitly here for that reason.

    ``0`` means "did not report" and stays ``None``: a status line reading
    "Ripping disc at 0x" is worse than one that omits the clause, because it
    looks like a measurement.
    """
    try:
        _max_kbps, cur_kbps = dev.get_speed()
    except Exception:
        return None
    if not cur_kbps:
        return None
    return max(1, int(cur_kbps) // _KBPS_PER_X)


def _track_starts(toc: Any) -> tuple[int, ...]:
    """Audio track start LBAs from an already-fetched TOC, ascending.

    Read off the TOC ``_read_disc_binding`` already fetches for the lead-out, so
    the track numbers on the status line cost no extra command and no second
    spin-up.

    Tolerant of a TOC without ``tracks``: this is cosmetic, and a status line
    that says "Ripping disc…" is a fair degrade where an ``AttributeError``
    mid-rip is not.

    **That tolerance is also how this shipped broken**, so it is worth naming.
    The first version read ``start_lba`` and ``audio``; the binding's fields are
    ``lba`` and ``is_audio``. Both wrong names went through ``getattr(…,
    default)``, so every track was silently dropped, the tuple came back empty,
    and the status line degraded to "Ripping disc…" for the whole rip — the
    exact output a disc with no track list produces. The unit test passed
    because its fake used the invented names: a fake cannot detect a name the
    binding never had. ``test_track_starts_matches_the_real_binding`` is the
    guard, and it has to run against the real thing.
    """
    tracks = getattr(toc, "tracks", None) or ()
    starts = []
    for t in tracks:
        lba = getattr(t, "lba", None)
        if lba is not None and getattr(t, "is_audio", True):
            starts.append(int(lba))
    return tuple(sorted(starts))


def _prepare_lanes(
    module: Any,
    dev: Any,
    toc: Any,
    count: int,
    want_subq: bool,
    map_cb: Callable[[ReadLanes], None] | None,
) -> tuple[ReadLanes | None, bytearray | None, bytearray | None]:
    """Allocate the lanes and hand them over before the first sector is read.

    Returns ``(lanes, status, subq)`` — the caller's view, and the two engine
    buffers the sink projects from. A buffer that only appears once the read is
    over cannot drive a live display, which is the defect this arrangement
    exists to route around.

    ``status``/``subq`` are ``None`` on a binding lacking the matching
    capability. They are separate names in ``accudisc.features`` and tested
    separately, because a binding could ship either without the other.
    """
    if map_cb is None:
        return None, None, None
    damage = bytearray(count)
    status = bytearray(count) if _supports_caller_map(dev, module) else None
    # subq needs BOTH the caller-buffer capability and the lane itself, and the
    # engine refuses subq_map without SUB_RAW (ERR_INVAL) — gated here rather
    # than trusting the caller to have asked for the subchannel.
    subq = (
        bytearray(count)
        if status is not None and want_subq and _has_feature(module, _FEATURE_SUBQ_MAP)
        else None
    )
    lanes = ReadLanes(
        sectors=count,
        damage=damage,
        subq=bytearray(count) if subq is not None else None,
        track_starts=_track_starts(toc),
        speed_x=_drive_speed_x(dev),
    )
    map_cb(lanes)
    return lanes, status, subq


def _update_damage(
    module: Any,
    chunk: Any,
    lanes: ReadLanes,
    status: bytearray | None,
    subq: bytearray | None,
    done: int,
) -> None:
    """Bring both lanes up to date for the sectors *chunk* just completed.

    Only that range is touched. The engine has written states for it; everything
    past it is still ``PENDING``, and projecting those would paint the unread
    remainder of the disc as damaged.
    """
    if status is None:
        _census_c2(chunk, lanes.damage, done)
        return
    end = done + chunk.nsec
    _damage_from_status_map(
        module, memoryview(status)[done:end], memoryview(lanes.damage)[done:end]
    )
    if subq is not None and lanes.subq is not None:
        _damage_from_subq_map(
            module, memoryview(subq)[done:end], memoryview(lanes.subq)[done:end]
        )


def _damage_from_subq_map(module: Any, subq: Any, lane: Any) -> None:
    """Project AccuDisc's Q-subchannel map onto our one-byte lane.

    **Decoded with ``subq_state``, never ``map_state``.** The two enums are
    numbered in parallel and their vocabularies are disjoint, so the wrong
    decoder returns a well-formed name for a state that never happened —
    ``NO_AUDIO`` reads back as ``RECOVERED``, which is a reassuring word on a
    sector where no frame was delivered at all. AccuDisc pinned both collisions
    in a test on their side.

    Three classifications, and two of them are the ones easy to get backwards:

    ``NO_POSITION`` is **healthy**. It is a CRC-good frame carrying MCN or ISRC
    instead of a position — the ordinary subchannel interleave, measured at
    0.98 to 1.00% of frames and stable per pressing. At ~10,000 sectors per cell
    that is ~100 frames in every cell, so counting it as error would flag 100%
    of cells on a perfectly clean disc.

    ``NO_AUDIO`` **is** damage, and this is a deliberate call. It marks a sector
    the drive could not read at all, which the C2 lane also draws as ``HARD`` —
    so a hard sector shows both lanes bad, and one failure occupies two lanes.
    That is correct here rather than double-counting: the lane answers "is the
    subchannel intact at this sector", and where no frame was delivered the
    answer is no. The alternative — leaving it healthy — would assert the
    subchannel survived a sector that was never read, which is the same false
    claim that stopped us drawing a Q lane at all before the engine had one. The
    glyph for both-lanes-bad means "nothing here survived", and on a hard sector
    that is exactly true.
    """
    bad = {
        getattr(module.SubQState, name)
        for name in ("BAD", "NO_AUDIO")
        if hasattr(module.SubQState, name)
    }
    for i, byte in enumerate(subq):
        lane[i] = 1 if module.subq_state(byte) in bad else 0


def _damage_from_status_map(module: Any, status: Any, damage: Any) -> None:
    """Project AccuDisc's per-sector status map onto our one-byte damage lane.

    Called from the render side, on the live buffer, while the read runs.

    ``PENDING`` must stay 0. The renderer derives its frontier from the read's
    own progress count, so a `PENDING` sector marked as damage would draw the
    unread remainder of the disc as destroyed the instant the map went live.
    """
    bad = {getattr(module.MapState, name) for name in _MAP_DAMAGE_STATES}
    for i, byte in enumerate(status):
        damage[i] = 1 if module.map_state(byte) in bad else 0


@dataclass(frozen=True)
class CaptureCounters:
    """What the engine did on its own during a capture, from its ``ReadStats``.

    The capture asks for the raw subchannel, so AccuDisc's always-on Q-position
    rescue runs on it: a sector whose CRC-valid Q names another LBA, widened to
    ±4 sectors within its chunk, is re-read up to 4 times (AccuDisc 2026-11-25a,
    A.1). So the capture is not a single pass, and these say how far it was not.
    Each is ``None`` when the engine does not report that counter: absent is not
    zero. PROV ``capture_*`` (rbi_spec); relative evidence, never verification.
    """

    sectors_recovered: int | None
    sectors_suspect: int | None
    subq_misposition: int | None
    #: The speed the drive reported adopting for the read (PROV
    #: ``capture_speed_honoured``), ``None`` when not reported.
    speed_honoured_x: int | None = None
    #: AccuDisc 0.53.0 effort stats, ``None`` on an older engine (absent is not
    #: zero). Per stage (``cmds``, ``cmds_failed``, ``us``) or origin
    #: (``won_by``), keyed by the enum member's lower-case name, zeros dropped.
    #: PROV ``capture_cmds`` / ``capture_cmds_failed`` / ``capture_ms`` /
    #: ``capture_won_by`` / ``capture_speed_changes`` (kgr, 2026-11-25).
    cmds: dict[str, int] | None = None
    cmds_failed: dict[str, int] | None = None
    us: dict[str, int] | None = None
    won_by: dict[str, int] | None = None
    speed_changes: int | None = None


def _capture_counters(stats: Any, module: Any = None) -> CaptureCounters:
    """:class:`CaptureCounters` from a ``ReadStats``, leaving out what it lacks.

    The honoured speed needs *module* to feature-detect it; without one it is
    ``None``, never guessed from the stats."""

    def count(name: str) -> int | None:
        return int(getattr(stats, name)) if hasattr(stats, name) else None

    counters = CaptureCounters(
        sectors_recovered=count("sectors_recovered"),
        sectors_suspect=count("sectors_suspect"),
        subq_misposition=count("subq_misposition"),
        speed_honoured_x=None if module is None else _speed_x_or_none(module, stats),
    )
    if module is None or not _has_feature(module, _FEATURE_EFFORT_STATS):
        return counters

    return dataclasses.replace(
        counters,
        cmds=_effort_table(stats.cmds, module.Stage),
        cmds_failed=_effort_table(stats.cmds_failed, module.Stage),
        us=_effort_table(stats.us, module.Stage),
        won_by=_effort_table(stats.won_by, module.Origin),
        speed_changes=int(stats.speed_changes),
    )


def _effort_table(values: Any, enum: Any) -> dict[str, int]:
    """One 0.53 effort array as ``{member name, lower case: count}``, zeros dropped."""
    return {
        m.name.lower(): int(values[int(m)])
        for m in enum
        if int(m) < len(values) and values[int(m)]
    }


def _read_disc_binding(
    module: Any,
    device: str,
    output_pcm: Path | None,
    output_c2: Path | None,
    output_sub: Path | None,
    output_cdtext: Path | None,
    output_fulltoc: Path | None,
    read_speed: int | None,
    progress_cb: Callable[[int, int], None] | None,
    map_cb: Callable[[ReadLanes], None] | None = None,
    stats_cb: Callable[[CaptureCounters], None] | None = None,
) -> int:
    """:func:`read_disc_c2` over the binding: one ``Device``, one spin-up.

    Returns the first audio track's ``Track.pregap`` from the TOC this read
    already takes on the same handle (:func:`_first_audio_pregap`).

    The call order — full TOC, then CD-Text, then the audio pass — is the CLI's
    and is deliberate rather than incidental. Both lead-in reads happen while the
    disc is already spinning for the audio read that follows, which is the whole
    point of the inline capture; and reordering them re-opens the ground the
    stale-cached-lead-in incident was fought on.

    Two request fields are set to match ``cli/main.c`` rather than to match this
    function's arguments, because an A/B between transports is only meaningful if
    the drive is asked for the same thing both times:

    * **C2 is always requested** (``req.c2 = ACCUDISC_C2_PTRS`` at main.c:1176,
      independent of ``--c2f``). Requesting it only when writing it would change
      the sector length from 2646 to 2352 and silently make the binding arm a
      different measurement, not a different carrier.
    * Everything else is left at its default, matching ``ACCUDISC_READ_REQ_INIT``
      — a designated initialiser, so retries/chunk/overlap are all zero on the
      CLI path too. That is still not a single pass: with ``sub = RAW`` the
      engine's Q-position rescue always runs (AccuDisc 2026-11-25a, A.1), and
      *stats_cb* hands its counts back (:class:`CaptureCounters`).

    ``read_to_file`` is not used despite doing the same de-interleave: it has no
    progress callback, and a whole-disc rip with no progress is not an option.
    """
    result = None
    with module.Device(device) as dev:
        if output_fulltoc is not None:
            output_fulltoc.write_bytes(dev.read_full_toc_raw())
        if output_cdtext is not None:
            packs = dev.read_cdtext_raw()
            # None is absence, not failure — a disc without CD-Text writes no
            # file, exactly as the subprocess path leaves none behind.
            if packs:
                output_cdtext.write_bytes(packs)

        # read_toc_src: the full TOC (format 2), with sessions; format 0 only when
        # the lead-in is unreadable. Device.read_toc() is format 0 alone, which
        # carries no sessions, so the planner refuses every Enhanced CD from it
        # (AccuDisc 2026-11-22b, measured). It is the TOC `accudisc read` plans from.
        toc, _info = dev.read_toc_src()
        count = _audio_extent(module, toc)
        # The same session bound the re-reads get (kgr, 2026-11-22): the engine's
        # own far reads before a retry or verify chunk stay in the audio session.
        readable = _session_extent(module, toc)

        with contextlib.ExitStack() as stack:
            files: dict[str, Any] = {
                key: stack.enter_context(path.open("wb"))
                for key, path in (
                    ("pcm", output_pcm),
                    ("c2", output_c2),
                    ("sub", output_sub),
                )
                if path is not None
            }
            done = 0
            want_sub = output_sub is not None
            lanes, status, subq = _prepare_lanes(
                module, dev, toc, count, want_sub, map_cb
            )

            def split(chunk: Any) -> None:
                nonlocal done
                _split_streams(chunk, files)
                if lanes is not None:
                    _update_damage(module, chunk, lanes, status, subq, done)
                done += chunk.nsec
                if progress_cb is not None:
                    progress_cb(done, count)

            extra: dict[str, Any] = {}
            if status is not None:
                extra["status_map"] = status
            if subq is not None:
                extra["subq_map"] = subq
            with _cancellable(module) as cancel:
                result = dev.read(
                    0,
                    count,
                    sink=split,
                    copy=False,
                    c2=module.C2.PTRS,
                    sub=module.Sub.RAW if want_sub else module.Sub.NONE,
                    speed_x=read_speed or 0,
                    **extra,
                    **_readable_kw(module, readable),
                    **cancel,
                )
    _log_read_caveats(result.stats, "read", module)
    if stats_cb is not None:
        stats_cb(_capture_counters(result.stats, module))
    return _first_audio_pregap(toc)


@dataclass(frozen=True)
class MediaCheck:
    """What the loaded disc is: ``pressed``, ``recordable`` or ``unknown``; or
    ``no_disc`` (the drive is empty) or ``not_audio`` (AccuDisc's probe finds
    nothing to rip: a blank, a data CD, an open session, an unreadable TOC).

    *evidence* is PROV ``media_evidence`` (``profile=0x0009,atip=present``).
    """

    kind: str
    evidence: str


#: CD-R and CD-RW (MMC GET CONFIGURATION current profiles), and CD-ROM.
_PROFILE_RECORDABLE = frozenset({0x09, 0x0A})
_PROFILE_PRESSED = 0x08


def media_check(
    device: str, *, settle_s: float = 1.5, sleep: Callable[[float], None] = time.sleep
) -> MediaCheck:
    """Classify the loaded disc from AccuDisc's two signals (their 2026-11-21j),
    after its ``probe_disc`` verdict: an empty drive (``no_disc``, with the tray
    state) or a disc with nothing to rip (``not_audio``, with the reason) is
    reported as such and not classified further.

    **Recordable** if the drive's current profile is CD-R/CD-RW **or** the disc
    carries ATIP: the pre-groove identity is physically present on recordable
    media and survives finalising, while the profile is the drive's opinion.
    **Pressed** only if the profile is CD-ROM **and** there is no ATIP.
    **Unknown** for anything else, including **any** exception from the ATIP read
    (a drive that rejects the command raises ``ERR_SENSE``, not just
    ``ERR_UNSUPPORTED``) and a profile the drive did not report.

    A PX-716A answers profile 0 for about a second after a tray close while it
    becomes ready, and ``probe_disc`` does not wait (only ``Device.load`` does),
    so a missing profile is retried once after *settle_s*.
    """
    module = _binding("media check")

    def _run() -> MediaCheck:
        with module.Device(device) as dev:
            probe = dev.probe_disc()
            if not probe.profile:
                sleep(settle_s)
                probe = dev.probe_disc()
            profile = probe.profile
            # AccuDisc's own verdict first (kgr, 2026-11-28: an empty drive was
            # reported as "type could not be determined", with advice to use
            # --cdr). An empty tray and a disc with no audio are not questions
            # of pressed or recordable, and no flag changes them.
            if probe.no_medium:
                return MediaCheck("no_disc", f"probe=no_medium,tray={probe.tray.token}")
            if not probe.can_rip:
                return MediaCheck("not_audio", f"probe={probe.reason.token}")
            try:
                atip = "present" if dev.read_atip() is not None else "absent"
            except Exception as exc:  # any raise means "could not tell"
                atip = f"error:{type(exc).__name__}"
        evidence = (
            f"profile={'none' if not profile else f'0x{profile:04x}'},atip={atip}"
        )
        if profile in _PROFILE_RECORDABLE or atip == "present":
            return MediaCheck("recordable", evidence)
        if profile == _PROFILE_PRESSED and atip == "absent":
            return MediaCheck("pressed", evidence)
        return MediaCheck("unknown", evidence)

    return _call(module, "media check", _run)


def track1_pregap_from_fulltoc(fulltoc_raw: bytes) -> int:
    """AccuDisc's ``Track.pregap`` for the first audio track of a **saved** full TOC.

    For offline callers that hold a format-2 dump and no drive
    (``tools/toc_parity.py``, ``tools/recovery_bench.py``). Pure: no device is
    opened. *fulltoc_raw* is what ``read_full_toc_raw`` returns, length field
    included. Raises ``RuntimeError`` when the engine predates 0.50.0 or cannot
    fold the bytes; it never falls back to a rule of our own, which is what this
    replaced (kgr, 2026-11-21).
    """
    module = _binding("toc from full toc")
    if not _has_feature(module, _FEATURE_TOC_FROM_FULL_TOC):
        msg = (
            "this AccuDisc cannot fold a saved full TOC (toc_from_full_toc needs "
            "0.50.0); rebuild it"
        )
        raise RuntimeError(msg)
    toc, _info = _call(
        module, "toc from full toc", lambda: module.toc_from_full_toc(fulltoc_raw)
    )
    return _first_audio_pregap(toc)


def _first_audio_pregap(toc: Any) -> int:
    """AccuDisc's ``Track.pregap`` for the disc's first audio track.

    Their rule (``src/toc/toc.c``, since ``ecca97f``, 2026-07-23): the lowest
    track of session 1 whose INDEX 01 sits at LBA > 0 carries that LBA as a
    program-area pre-gap, which the ``[0, lead-out)`` read has captured. It is
    the same quantity ``subq_toc.build_rip_info`` used to derive from the raw full
    TOC itself; since 2026-11-21 (kgr) the rip takes theirs, and
    ``build_rip_info`` checks it against the full TOC rather than computing it.
    Zero on an ordinary disc. A disc whose session 1 starts with a data track is
    refused downstream (mixed mode), so the first *audio* track is the one asked.
    """
    audio = toc.audio_tracks
    return int(audio[0].pregap) if audio else 0


def read_disc_c2(
    device: str,
    output_pcm: Path | None = None,
    output_c2: Path | None = None,
    output_sub: Path | None = None,
    output_cdtext: Path | None = None,
    output_fulltoc: Path | None = None,
    read_speed: int | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    map_cb: Callable[[ReadLanes], None] | None = None,
    stats_cb: Callable[[CaptureCounters], None] | None = None,
) -> int:
    """Full-disc raw audio (s16le, no byte-swap) + C2 bitmap via ``accudisc read``.

    Returns AccuDisc's ``Track.pregap`` for the first audio track (the track-1
    program-area pre-gap, 0 on an ordinary disc; :func:`_first_audio_pregap`),
    taken from the TOC the read already does, so it costs no command.

    Every output is opt-in — ``accudisc read`` reads the disc and writes only the
    streams asked for. *output_pcm* / *output_c2* write the audio and C2 bitmap;
    *output_sub* captures the raw P-W subchannel (96 B/sector); *output_cdtext* /
    *output_fulltoc* are captured **inline** on the same read (``--cdtext`` /
    ``--fulltoc``, single spin-up). Omitting *output_pcm* still reads the whole
    disc (the sub stream needs it) but skips the ~600 MB PCM write — the
    metadata-only pass the parity gate uses. A disc without CD-Text simply
    produces no cdtext file (absence does not affect the read's exit code) — check
    for existence. *progress_cb(done, total)* receives sector counts from the
    ``--progress-fd`` machine channel.

    *map_cb(lanes)* is called **once**, with a :class:`ReadLanes`, before the
    first sector is read — everything is handed out at allocation rather than
    returned at the end, because a map that only exists once the read is over
    cannot drive a live display. The caller keeps the references and polls them
    from its render thread: one writer, one byte per sector, monotonic, so a
    stale frame is merely stale and never wrong, and no lock is needed.
    Requesting it does not change what is read — C2 pointers are on the wire
    unconditionally — so the map is available even with ``c2_recovery = "off"``,
    which suppresses only the bitmap *file*. The Q lane additionally needs the
    raw subchannel, so it is present only when *output_sub* was asked for.

    Every far read the engine makes during the capture, before a retry or a
    verify chunk, is bounded to the audio session (``readable=``, AccuDisc 0.51.0;
    kgr, 2026-11-22), as the recovery re-reads are.

    *stats_cb(counters)* is called once, after a read that completed, with what
    the engine re-read on its own (:class:`CaptureCounters`); the rip records it
    in PROV.

    Raises RuntimeError only on a genuine read failure; "completed with caveats"
    is not a failure, and since the library returns no verdict for it,
    :func:`_log_read_caveats` rebuilds one from ``ReadStats``."""
    module = _binding("disc read")
    return _call(
        module,
        "disc read",
        lambda: _read_disc_binding(
            module,
            device,
            output_pcm,
            output_c2,
            output_sub,
            output_cdtext,
            output_fulltoc,
            read_speed,
            progress_cb,
            map_cb,
            stats_cb,
        ),
    )


def read_span(
    device: str,
    start_lba: int,
    count: int,
    output_pcm: Path,
    read_speed: int | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> None:
    """Targeted raw read of ``[start_lba, start_lba + count)`` sectors (s16le PCM only,
    no C2/sub capture) — the AR-recovery re-read primitive. Speed is set per invocation
    and NOT restored, so a recovery sweep can step the ladder without re-spinning
    between attempts; the caller restores once after.

    Hard-unreadable sectors arrive zero-filled, so the output is always exactly
    ``count`` sectors long.

    Routed through ``_read_span_binding`` — the same function
    :func:`read_span_bytes` uses — and the bytes are written out here.
    Deliberately not ``Device.read_span`` or ``read_to_file``: both supply their
    own sink and so have nowhere to hang ``progress_cb``, which drives the TUI
    through every recovery re-read, and a silent multi-minute stream reads as a
    hang. ``read_to_file`` is the API this function most obviously resembles,
    which is exactly why it is named here rather than left to be rediscovered.
    """
    module = _binding("span read")
    data = _call(
        module,
        "span read",
        lambda: _read_span_binding(
            module, device, start_lba, count, read_speed, progress_cb
        ),
    )
    output_pcm.write_bytes(data.pcm)


def _read_span_binding(
    module: Any,
    device: str,
    start_lba: int,
    count: int,
    read_speed: int | None,
    progress_cb: Callable[[int, int], None] | None,
    *,
    cache_defeat: bool = False,
    c2: bool = False,
    readable: tuple[int, int] | None = None,
) -> SpanRead:
    """Span read straight into memory — no temp file, no filesystem round-trip.

    Uses ``Device.read()`` with our own sink rather than the binding's
    ``read_span()`` helper, for one reason: ``read_span()`` supplies its own sink
    and so has nowhere to hang progress, and this call carries a ``progress_cb``
    that drives the TUI through every recovery re-read. Streaming silently for
    minutes reads as a hang.

    The ``sector_len`` check is kept from that helper because it is the right
    check: 2352 is our *prediction* of a number the library *reports*, and slice
    assignment into a ``bytearray`` silently resizes it — so a wrong prediction
    would yield a plausible buffer of the wrong length rather than an error.

    ``speed_x`` is set and **not** restored, matching the subprocess contract —
    now stated outright on ``accudisc_read_req.speed_x`` in their public header
    (AccuDisc §bw.4); it used to be inferable only from the silence next to
    ``pregap_scan_opts.speed_x``, which *does* document a restore. Cited by field
    name, not by line: the header is the contract, the line number is not part of
    it, and their §bw.4 edit moved everything below that field already. The
    mechanism is stronger than "nothing restores": ``ladder_restore`` fires only
    when a ladder rung moved the speed, and returns to ``req->speed_x``. The
    caller's prior speed is never sampled, so there is nothing that *could* be
    restored. The recovery ladder depends on exactly that — it steps rungs
    without re-spinning and the caller restores once after the loop. Both
    transports enter the same ``accudisc_read()``, so this is structural rather
    than a coincidence to re-verify per release.
    """
    got = _windowed_read(c2)(
        module,
        device,
        start_lba,
        count,
        [(start_lba, start_lba + count)],
        read_speed,
        progress_cb,
        cache_defeat=cache_defeat,
        readable=readable,
    )
    return SpanRead(
        pcm=got.pieces[0],
        speed_honoured_x=got.speed_honoured_x,
        cache_defeat=got.cache_defeat,
        c2_flagged=got.c2_flagged[0] if got.c2_flagged is not None else None,
    )


def _read_windows_binding(
    module: Any,
    device: str,
    start_lba: int,
    count: int,
    windows: list[tuple[int, int]],
    read_speed: int | None,
    progress_cb: Callable[[int, int], None] | None,
    *,
    cache_defeat: bool = False,
    readable: tuple[int, int] | None = None,
) -> WindowsRead:
    """One read of ``[start_lba, start_lba + count)`` keeping only *windows*.

    :func:`_read_windows_with_c2` is the variant that also counts C2-flagged
    sectors; callers choose between the two (:func:`_windowed_read`).

    The body :func:`_read_span_binding` always had, with the sink generalised from
    "keep everything" to "keep these LBA ranges". A whole-disc recovery pass needs
    one continuous read of the disc (that is the strategy) but only the windows of
    the tracks that failed, and keeping all of it would hold ~800 MB in memory.
    Each window is clipped to the read; a window outside it comes back empty.
    """
    end_lba = start_lba + count
    clipped = [(max(lo, start_lba), min(hi, end_lba)) for lo, hi in windows]
    bufs = [bytearray(max(0, hi - lo) * _SECTOR_BYTES) for lo, hi in clipped]
    pos = 0

    def collect(chunk: Any) -> None:
        nonlocal pos
        if chunk.sector_len != _SECTOR_BYTES:
            msg = (
                f"span read returned {chunk.sector_len}-byte sectors, expected "
                f"{_SECTOR_BYTES} — the C2/sub layout assumption is wrong, "
                f"refusing to reassemble"
            )
            raise RuntimeError(msg)
        size = chunk.nsec * chunk.sector_len
        c_lo = start_lba + pos // _SECTOR_BYTES
        c_hi = c_lo + chunk.nsec
        for (lo, hi), buf in zip(clipped, bufs, strict=True):
            a, b = max(lo, c_lo), min(hi, c_hi)
            if a < b:
                src = memoryview(chunk.data)[
                    (a - c_lo) * _SECTOR_BYTES : (b - c_lo) * _SECTOR_BYTES
                ]
                if len(src) != (b - a) * _SECTOR_BYTES:
                    # bytearray slice assignment resizes on a length mismatch,
                    # which would shift every later byte of the window silently.
                    msg = (
                        f"span read chunk at lba {c_lo} carried {len(chunk.data)} "
                        f"bytes for {chunk.nsec} sectors — refusing to reassemble"
                    )
                    raise RuntimeError(msg)
                buf[(a - lo) * _SECTOR_BYTES : (b - lo) * _SECTOR_BYTES] = src
        pos += size
        if progress_cb is not None:
            progress_cb(pos // _SECTOR_BYTES, count)

    # copy=False is safe: `collect` consumes the view synchronously into `buf`
    # and never retains it past the call.
    result, defeat = _defeated_read(
        module,
        device,
        start_lba,
        count,
        collect,
        read_speed,
        cache_defeat,
        **_readable_kw(module, readable),
    )

    # Length is a guarantee on the subprocess path — AccuDisc zero-fills
    # hard-unreadable sectors, so the output file is always exactly `count`
    # sectors and `read_bytes()` inherits that. Here the length is whatever the
    # sink happened to accumulate, so the guarantee has to be re-established or
    # it is quietly lost in the swap.
    #
    # A short return would not look like an error anywhere downstream: the AR
    # recovery ladder splices this at `track_start*2352 + read_offset*4`, a
    # sample-exact offset, so a short buffer is silent audio corruption rather
    # than a failure. The sector_len guard above covers the wrong *width*; this
    # covers the wrong *count*, which is the same defect one axis over.
    if pos != count * _SECTOR_BYTES:
        msg = (
            f"span read delivered {pos // _SECTOR_BYTES} of {count} sectors from "
            f"lba {start_lba} — refusing a short span, it would splice silently"
        )
        raise RuntimeError(msg)
    return WindowsRead(
        pieces=[bytes(buf) for buf in bufs],
        speed_honoured_x=_speed_x_or_none(module, result.stats),
        cache_defeat=defeat,
    )


def _windowed_read(c2: bool) -> Callable[..., WindowsRead]:
    """The windowed read to use: with C2 pointers counted, or audio only.

    Inside a rip's recovery the read policy decides (:func:`_policy_c2`), so the
    record width the sink expects is the one the read will carry."""
    return _read_windows_with_c2 if _policy_c2(c2) else _read_windows_binding


def _read_windows_with_c2(
    module: Any,
    device: str,
    start_lba: int,
    count: int,
    windows: list[tuple[int, int]],
    read_speed: int | None,
    progress_cb: Callable[[int, int], None] | None,
    *,
    cache_defeat: bool = False,
    readable: tuple[int, int] | None = None,
) -> WindowsRead:
    """:func:`_read_windows_binding` with C2 pointers (2026-11-21).

    Each record is the audio followed by its 294-byte C2 block. The audio of every
    sector inside a window is kept; the C2 block only counts: a sector any pointer
    fired in is flagged (``WindowsRead.c2_flagged``, per window). The recovery
    chain's ``recovery_speed = "auto"`` holds the rung whose re-read flagged
    fewest.
    """
    end_lba = start_lba + count
    clipped = [(max(lo, start_lba), min(hi, end_lba)) for lo, hi in windows]
    bufs = [bytearray(max(0, hi - lo) * _SECTOR_BYTES) for lo, hi in clipped]
    flagged = [0] * len(clipped)
    record = _SECTOR_BYTES + _C2_BYTES
    done = 0

    def collect(chunk: Any) -> None:
        nonlocal done
        if chunk.sector_len != record or chunk.nsec * record != len(chunk.data):
            msg = (
                f"span read with C2 returned {chunk.sector_len}-byte records, "
                f"expected {record} — refusing to reassemble"
            )
            raise RuntimeError(msg)
        _keep_c2_records(
            memoryview(chunk.data), start_lba + done, chunk.nsec, clipped, bufs, flagged
        )
        done += chunk.nsec
        if progress_cb is not None:
            progress_cb(done, count)

    result, defeat = _defeated_read(
        module,
        device,
        start_lba,
        count,
        collect,
        read_speed,
        cache_defeat,
        c2=module.C2.PTRS,
        **_readable_kw(module, readable),
    )
    if done != count:
        msg = (
            f"span read delivered {done} of {count} sectors from lba {start_lba} "
            "— refusing a short span, it would splice silently"
        )
        raise RuntimeError(msg)
    return WindowsRead(
        pieces=[bytes(buf) for buf in bufs],
        speed_honoured_x=_speed_x_or_none(module, result.stats),
        cache_defeat=defeat,
        c2_flagged=flagged,
    )


def _keep_c2_records(
    data: memoryview,
    first_lba: int,
    nsec: int,
    clipped: list[tuple[int, int]],
    bufs: list[bytearray],
    flagged: list[int],
) -> None:
    """Copy each in-window sector's audio and count its C2 block."""
    record = _SECTOR_BYTES + _C2_BYTES
    for i in range(nsec):
        lba = first_lba + i
        for k, (lo, hi) in enumerate(clipped):
            if lo <= lba < hi:
                at = i * record
                off = (lba - lo) * _SECTOR_BYTES
                bufs[k][off : off + _SECTOR_BYTES] = data[at : at + _SECTOR_BYTES]
                if any(data[at + _SECTOR_BYTES : at + record]):
                    flagged[k] += 1


def _defeated_read(
    module: Any,
    device: str,
    start_lba: int,
    count: int,
    sink: Callable[[Any], None],
    read_speed: int | None,
    cache_defeat: bool,
    **read_kw: Any,
) -> tuple[Any, str]:
    """``Device.read`` with the optional cache defeat; ``(result, defeat)``.

    Inside a rip's recovery the read policy (``GATED_REREAD``) fills the request
    instead, cache defeat included; the C2 layout must be the one the caller's
    sink expects, or the sink would mis-frame every record. *defeat* is then
    ``"declined"`` when the policy chose none (no target, e.g. a whole-disc read).
    """
    policy = _policy_kwargs(module, "GATED_REREAD", start_lba, count, read_speed)
    if policy is not None:
        want = read_kw.get("c2")
        if policy["c2"] != (module.C2.NONE if want is None else want):
            reason = "the read policy chose a record layout the read cannot take"
            detail = (
                f"policy c2={policy['c2']!r}, the sink expects {want!r}; "
                "reading would mis-frame every record"
            )
            raise PolicyMismatch(reason, detail)
        with module.Device(device) as dev, _cancellable(module) as cancel:
            result = dev.read(sink=sink, copy=False, **policy, **cancel)
        _book_engine_work(module, result.stats)
        if not policy["cache_defeat"]:
            return result, "declined"
        _log_cache_defeat(result.stats, start_lba, module)
        return result, module.CacheDefeat(result.stats.cache_defeat).name.lower()
    extra: dict[str, Any] = {}
    if cache_defeat and _has_feature(module, _FEATURE_CACHE_DEFEAT):
        extra["cache_defeat"] = True
    with module.Device(device) as dev, _cancellable(module) as cancel:
        result = dev.read(
            start_lba,
            count,
            sink=sink,
            copy=False,
            speed_x=read_speed or 0,
            **read_kw,
            **extra,
            **cancel,
        )
    _book_engine_work(module, result.stats)
    defeat = "off"
    if extra:
        _log_cache_defeat(result.stats, start_lba, module)
        defeat = module.CacheDefeat(result.stats.cache_defeat).name.lower()
    return result, defeat


def _log_cache_defeat(stats: Any, start_lba: int, module: Any) -> None:
    """Say whether a requested cache defeat ran, from the engine's own answer.

    ``DONE`` and ``NEAR`` are defeats (``NEAR``, 0.51.0: the far read ran closer
    than 5000 sectors because ``readable`` left no room; any read that reaches the
    disc empties the cache on both drives measured, AccuDisc 2026-11-22f). Anything
    else is logged at **INFO**, as a quantized speed is: it is not a fault.
    ``FAILED`` means the drive refused the far read, or the readable range held no
    sector outside the span, and the read went ahead exactly as it would have
    without the option. So this read may have been answered from the
    drive's cache. On the recovery ladder that can only repeat a miss, never
    splice wrong audio, because AccurateRip gates every splice.
    """
    outcome = module.CacheDefeat(stats.cache_defeat)
    if outcome.name in ("DONE", "NEAR"):
        log.debug(
            "accudisc span read at lba %d: cache defeated (%s)",
            start_lba,
            outcome.name.lower(),
        )
        return
    log.info(
        "accudisc span read at lba %d: the cache defeat did not run (%s); "
        "this read may have been answered from the drive's cache",
        start_lba,
        outcome.name,
    )


@dataclass(frozen=True)
class SpanRead:
    """One span read and what the engine said about it, for :func:`read_span_attempt`.

    *speed_honoured_x* is the speed the drive reported adopting, or ``None`` when
    the engine cannot report it or the drive did not answer (:func:`_speed_x_or_none`).
    A span read sets one speed and AccuDisc runs no ladder of its own inside it, so
    one value describes the whole read.

    *cache_defeat* is ``"done"``, ``"near"`` (0.51.0) or ``"failed"`` from the
    engine's own ``ReadStats.cache_defeat`` when one was asked for, and ``"off"``
    when none was:
    either the caller did not ask or the engine has no such option. ``"off"`` is
    decided here, never read from the stats, because on an engine before 0.49.0
    the field does not exist.
    """

    pcm: bytes
    speed_honoured_x: int | None
    cache_defeat: str
    #: Sectors a C2 pointer fired in; ``None`` when C2 was not asked for.
    c2_flagged: int | None = None


def read_span_attempt(
    device: str,
    start_lba: int,
    count: int,
    read_speed: int | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    *,
    cache_defeat: bool = False,
    c2: bool = False,
    readable: tuple[int, int] | None = None,
) -> SpanRead:
    """:func:`read_span_bytes` plus the speed the drive ran at and the cache defeat.

    *c2* also counts the sectors a C2 pointer fired in (``SpanRead.c2_flagged``),
    for ``recovery_speed = "auto"``.

    The recovery ladder's read. It records both per attempt in PROV
    (``recovery_attempts_track_<n>``, kgr, 2026-10-25), because ``matched@<N>X``
    names the speed it asked for and a drive can quantize that request.

    *cache_defeat* asks AccuDisc for one far read before the first transfer
    (:data:`_FEATURE_CACHE_DEFEAT`). The recovery ladder sets it on every attempt
    (kgr, 2026-10-22). On an engine without the capability the keyword is omitted,
    the read goes ahead as before and the result says ``"off"``.

    *readable* is :func:`readable_extent`: where any far read may go. ``None``
    keeps AccuDisc's unbounded rule (the bench tools, an engine before 0.51.0).
    """
    module = _binding("span read")
    return _call(
        module,
        "span read",
        lambda: _read_span_binding(
            module,
            device,
            start_lba,
            count,
            read_speed,
            progress_cb,
            cache_defeat=cache_defeat,
            c2=c2,
            readable=readable,
        ),
    )


@dataclass(frozen=True)
class WindowsRead:
    """One read through :func:`read_span_windows`: the kept windows, in the order
    asked, and the same engine answers :class:`SpanRead` carries."""

    pieces: list[bytes]
    speed_honoured_x: int | None
    cache_defeat: str
    #: Per window, sectors a C2 pointer fired in; ``None`` when C2 was not asked.
    c2_flagged: list[int] | None = None


def read_span_windows(
    device: str,
    start_lba: int,
    count: int,
    windows: list[tuple[int, int]],
    read_speed: int | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    *,
    cache_defeat: bool = False,
    readable: tuple[int, int] | None = None,
) -> WindowsRead:
    """Read ``[start_lba, start_lba + count)`` once and keep only *windows*.

    The recovery strategies' read (``cdda2img.strategy_reads``). The drive
    streams the whole range, which is what the strategy specifies (a run-up, or
    the whole disc), and memory holds only the ``[lo, hi)`` LBA ranges asked for,
    each clipped to the read. Otherwise as :func:`read_span_attempt`, including the
    cache defeat, *readable* and the speed the drive reported.
    """
    module = _binding("span read")
    # _windowed_read, not _read_windows_binding: inside a rip's recovery the read
    # policy asks for C2 whenever the drive has it, and the sink must expect it.
    # Calling the audio-only read directly made every strategy read refuse
    # itself there (found by tools/policy_smoke.py on CDEmu, 2026-11-25).
    read = _windowed_read(False)
    return _call(
        module,
        "span read",
        lambda: read(
            module,
            device,
            start_lba,
            count,
            windows,
            read_speed,
            progress_cb,
            cache_defeat=cache_defeat,
            readable=readable,
        ),
    )


def read_span_bytes(
    device: str,
    start_lba: int,
    count: int,
    read_speed: int | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> bytes:
    """:func:`read_span` returning the PCM, for callers that never wanted a file.

    Every caller of ``read_span`` bar one immediately did ``read_bytes()`` and
    unlinked — a full filesystem round-trip for bytes that only ever wanted to be
    in memory, repeated ``recovery_passes * ladder_rungs`` times per failed track.
    That temp file was an implementation detail of the subprocess, which could not
    express "give me the bytes"; naming the call for what it wanted rather than
    for how it was then implemented is what let the library swap in underneath
    without touching a single call site.

    Bounded reads only — one track is ~50 MB at worst. Use :func:`read_span` when
    the destination genuinely is a file, and :func:`read_disc_c2` for a whole disc.
    The recovery ladder uses :func:`read_span_attempt`, which also reports the
    speed the drive ran at and the cache defeat.
    """
    return read_span_attempt(
        device, start_lba, count, read_speed=read_speed, progress_cb=progress_cb
    ).pcm


#: C2 error-pointer bytes per sector (one bit per 8-bit audio word, 2352/8).
#: Named here because :func:`read_span_detail` predicts a 2646-byte sector and a
#: wrong prediction must raise rather than mis-slice — the same reasoning the
#: ``sector_len`` guard in :func:`_read_span_binding` carries.
_C2_BYTES = 294

#: Raw P-W subchannel bytes per sector.
_SUB_BYTES = 96
#: Drive-formatted Q subchannel bytes per sector (``Sub.Q``).
_SUB_Q_BYTES = 16

#: Sector width with C2 pointers *and* raw subchannel. The span read asks for
#: both: C2 locates damage, and the Q lane is an independent position witness for
#: a fault class C2 is silent about (AccuDisc §199.3). Measured by them
#: 2026-09-18: ``--sub raw`` and no-sub deliveries of the same span are
#: byte-identical, so the capture costs alignment nothing on this drive.
_SECTOR_BYTES_C2_SUB = _SECTOR_BYTES + _C2_BYTES + _SUB_BYTES

#: How far either side of a Q-misposition flag the audio must also be distrusted.
#: **AccuDisc's own ``ADSC_QPOS_MARGIN`` (engine.c:35), not a number of ours.**
#: The audio and subchannel are offset in time — worst case 2 sectors measured on
#: the PX-716A — so the *leading edge* of a slip carries a correct Q frame beside
#: already-wrong audio and is therefore NOT flagged. The engine widens by this
#: margin for its own rechecking and deliberately does not publish the widened
#: set, because the published stat would then overstate what was observed
#: (AccuDisc §199.3b). A consumer that gates on the raw lane accepts exactly the
#: corruption the lane exists to catch.
#:
#: **It is implementation, not contract — 4 is a floor we may exceed, never a
#: value to track downward** (AccuDisc §200.1). It is a `#define` in `engine.c`,
#: absent from the public header, so this is a private constant read out loud
#: rather than by accident; they intend to publish it with the floor documented.
#: The asymmetry that settles it: this lane drives *rejection*, and a rejected
#: sector stays in the target set to be re-read rather than being discarded. So
#: over-widening costs recoveries while under-widening accepts wrong audio —
#: erring wide is free in correctness and expensive only in yield. If a future
#: engine widens the margin, inherit the larger number; if it narrows one, keep
#: this.
_QPOS_MARGIN = 4


@dataclass(frozen=True)
class SpanDetail:
    """One flagged-span re-read, with everything the acceptance rule needs.

    **The decoded ``states`` are why this is a dataclass and not a tuple of
    buffers.** ``status_map`` is one raw byte per sector whose low nibble is a
    state and whose high nibble is a severity, and decoding it needs
    ``accudisc.map_state``. Handing the raw bytes out would force the caller to
    import the binding to understand them, which is exactly what the seam exists
    to prevent (``test_no_module_outside_the_seam_imports_accudisc``). So the
    decode happens here, once, and what leaves the seam is state *names*.

    Hand-decoding the nibble with ``byte & 15`` is not an alternative: the
    priority order is AccuDisc's and the encoding is theirs to change.

    ``c2_clean`` is derived rather than left to the caller because "this sector's
    own C2 block is all zero" is one of the three acceptance conditions and is a
    C-level ``count`` here against a per-byte Python loop there. ``c2`` is kept
    alongside it for the bench, which scores the bitmap itself.

    ``verify_passes`` records what was *asked for*, not what was achieved, and it
    is carried on the result deliberately: the acceptance rule in
    ``span-recovery-plan.md`` §4.4 turns on the read having had a position
    witness, so a caller that never sees the request cannot apply the rule.
    Measured on hardware (AccuDisc run B, 2026-09-16f): a single-pass read
    delivered whole chunks 48-96 bytes late with a clean C2 and ``slips == 0``,
    so neither the C2 lane nor the slip counter can stand in for it.

    **``q_misposition`` and ``position_suspect`` are separate fields and must
    never be folded together**, the same way AccuDisc keeps ``audio`` apart from
    ``audio_unverified``. The first is what was *observed*: the sectors whose own
    CRC-valid ADR=1 Q frame named an LBA other than the one commanded. The second
    is what may be *trusted*: the same set widened by :data:`_QPOS_MARGIN`,
    because audio and subchannel are offset in time and the leading edge of a slip
    therefore carries a correct Q frame beside already-wrong audio. An acceptance
    rule gates on ``position_suspect``; a report of what the drive did quotes
    ``q_misposition``. Publishing only the widened set would overstate the
    measurement; gating on only the narrow one accepts the corruption the lane
    exists to catch (AccuDisc §199.3b).

    **Neither lane sees run B's class**, and that is mechanism rather than a gap in
    the measurement: the Q check compares a whole-sector position, quantum 588
    samples, while run B's displacements were 12 and 24 samples. A record whose
    audio is 48 bytes late still carries the Q frame naming its own sector, so
    ``subq_misposition`` would *not* have fired at raw 113068-71 or 113098. What it
    does see is whole-sector re-acquisition — the drive losing lock and returning
    valid audio from elsewhere with a CRC-valid Q naming where it really went
    (AccuDisc: 17/17 caught, no false positives over 1.4M sectors). C2 is silent
    for that, repeated reads agree with each other, and a seam check looks at seams
    while it sits mid-transfer. So the Q lane witnesses a *different* class and is
    an addition to ``verify_passes >= 2``, never a substitute for it.
    """

    start_lba: int
    pcm: bytes  # count * 2352, raw (offset correction happens at storage)
    c2: bytes  # count * 294
    states: tuple[
        str, ...
    ]  # per sector: OK / RECOVERED / C2 / HARD / SUSPECT / PENDING
    c2_clean: tuple[bool, ...]  # per sector: this sector's own C2 block is all zero
    q_misposition: tuple[bool, ...]  # AS MEASURED — this sector's own Q disagreed
    position_suspect: tuple[bool, ...]  # q_misposition widened by _QPOS_MARGIN
    verify_passes: int  # what was requested — see the class docstring
    slips: int
    sectors_flagged: int
    sectors_recovered: int
    speed_honoured_x: int | None
    #: The engine's own operations in this read, per stage (AccuDisc 0.53.0
    #: ``ReadStats.cmds``, zeros dropped), ``None`` on an older engine. A
    #: ``consensus`` count marks a read where the slip test, and so
    #: ``shift_search``, had a pair to judge (AccuDisc 2026-11-25ae).
    stage_cmds: dict[str, int] | None = None
    #: Slips that were not a whole CIRC frame (0.56.0), ``None`` before it.
    slips_off_frame: int | None = None

    @property
    def count(self) -> int:
        return len(self.states)


def span_detail_supported() -> bool:
    """Whether :func:`read_span_detail` can run on this binding at all.

    Asked once, before a recovery rung starts, so that a binding lacking either
    lane declines the whole rung in one place instead of raising on every span of
    every track. The same two capabilities :func:`_read_span_detail_binding`
    refuses without, tested the same way; a missing binding answers ``False``.
    """
    try:
        module = _binding("span detail read")
    except RuntimeError:
        return False
    return _has_feature(module, _FEATURE_CALLER_MAPS) and _has_feature(
        module, _FEATURE_SUBQ_MAP
    )


def read_span_detail(
    device: str,
    start_lba: int,
    count: int,
    *,
    read_speed: int | None = None,
    verify_passes: int = 2,
    overlap_sectors: int = 4,
    c2_retries: int = 0,
    speed_ladder: Sequence[int] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    readable: tuple[int, int] | None = None,
) -> SpanDetail:
    """Re-read ``[start_lba, start_lba + count)`` keeping C2 and the status map.

    The flagged-span recovery primitive (``docs/reference/span-recovery-plan.md``
    §4.3). :func:`read_span_bytes` answers "give me these sectors"; this answers
    "give me these sectors **and tell me whether to believe them**", which is a
    different question and needs three lanes rather than one.

    **``verify_passes`` defaults to 2, and 0 is refused.** A single transfer
    cannot witness its own position: AccuDisc's run B delivered whole chunks 48
    and 96 bytes late while reporting clean C2 and ``slips == 0``, so a caller
    that quietly accepted ``verify_passes=0`` would get a result the acceptance
    rule is not sound over, with nothing in the return value saying so. The
    engine agrees from 0.43.0, where ``c2_retries`` without ``verify_passes >= 2``
    is ``ERR_INVAL`` — checked here as well as there, because a local refusal
    names the caller and the engine's names the read.

    **``c2_retries`` defaults to 0 and should stay there** until a measurement
    shows it adds recovery under verification. Its anchor is the chunk as first
    delivered, so when that chunk is itself late the rescue inherits the shift
    and still labels the sector ``RECOVERED`` (raw 113098, +48 bytes — AccuDisc
    2026-09-16g). That is a reference sharing the displacement it is meant to
    detect.

    **Declines rather than degrades without ``caller_map_buffers``.** The C2
    census fallback :func:`_census_c2` uses cannot tell ``HARD`` from ``C2`` — a
    zero-filled hard sector carries an all-ones C2 block and reads as ordinary
    damage — and the acceptance rule accepts neither, so a fallback here would
    silently change which sectors are eligible.

    Speed is set per invocation and **not** restored, matching
    :func:`read_span`; the caller restores once after its sweep.

    *readable* (:func:`readable_extent`) bounds the engine's own far reads, the
    ones before each verify pass and C2 retry, to the session being read.

    **Two properties this depends on, read out of AccuDisc's source rather than
    assumed** (2026-09-18; both are request shapes nothing else in this tree
    makes, so neither had ever been exercised here):

    * ``status_map`` is indexed **relative to the request**, not by absolute LBA
      — ``engine.c:974`` computes ``idx = cur - req->lba`` and the header calls
      the buffer "count bytes". The only other consumer reads from LBA 0, where
      the two readings coincide, so a span starting at LBA 113000 is the first
      call that could tell them apart.
    * ``overlap_sectors`` does **not** inflate what the sink receives. The chunk
      carries ``.nsec = n`` and the ``k`` trailing sectors are read into
      ``buf + n * sector_len``, stashed as the next chunk's seam sample and never
      delivered (``engine.c:1031-1052``), after which ``lba += n``. So delivery is
      exactly *count* and the length check below is a contract guard rather than
      a live risk.

    **The read requests ``Sub.RAW``** (with ``subq_map``), which is what makes
    :class:`SpanDetail`'s ``q_misposition`` / ``position_suspect`` lanes real
    measurements rather than structural zeros. An earlier version of this
    docstring said ``Sub.NONE`` and called that question open with AccuDisc
    (§199); it was settled by §199.3 and the request changed, the paragraph did
    not. The Q lane is a second, *independent* position witness: run B's
    displacement was invisible to both C2 and ``slips``, and Q's own LBA claim is
    the one lane that does not share the audio path's blind spot.
    """
    if verify_passes < 2:
        msg = (
            f"read_span_detail: verify_passes={verify_passes} gives the read no "
            f"position witness, and the acceptance rule is unsound without one "
            f"(span-recovery-plan.md §4.4) — pass 2 or more"
        )
        raise ValueError(msg)
    module = _binding("span detail read")
    return _call(
        module,
        "span detail read",
        lambda: _read_span_detail_binding(
            module,
            device,
            start_lba,
            count,
            read_speed,
            verify_passes,
            overlap_sectors,
            c2_retries,
            speed_ladder,
            progress_cb,
            readable,
        ),
    )


def _read_span_detail_binding(
    module: Any,
    device: str,
    start_lba: int,
    count: int,
    read_speed: int | None,
    verify_passes: int,
    overlap_sectors: int,
    c2_retries: int,
    speed_ladder: Sequence[int] | None,
    progress_cb: Callable[[int, int], None] | None,
    readable: tuple[int, int] | None = None,
) -> SpanDetail:
    """:func:`read_span_detail` over the binding — one ``Device``, three lanes.

    The sink de-interleaves PCM and C2 itself for the same reason
    :func:`_read_span_binding` does: ``read_span``/``read_to_file`` supply their
    own sink and leave nowhere to hang ``progress_cb``.

    Both guards from :func:`_read_span_binding` carry over and both are load
    bearing one axis apart. ``sector_len`` catches the wrong *width* — 2646 is
    our prediction of a number the library reports, and slice assignment into a
    ``bytearray`` silently resizes rather than raising. The final length check
    catches the wrong *count*, which downstream would be a short buffer spliced
    at a sample-exact offset, i.e. silent corruption rather than a failure.
    """
    pcm = bytearray(count * _SECTOR_BYTES)
    c2 = bytearray(count * _C2_BYTES)
    pos = 0

    def collect(chunk: Any) -> None:
        nonlocal pos
        if chunk.sector_len != _SECTOR_BYTES_C2_SUB:
            msg = (
                f"span detail read returned {chunk.sector_len}-byte sectors, "
                f"expected {_SECTOR_BYTES_C2_SUB} ({_SECTOR_BYTES} audio + "
                f"{_C2_BYTES} C2 + {_SUB_BYTES} sub) — refusing to reassemble"
            )
            raise RuntimeError(msg)
        for i in range(chunk.nsec):
            base = i * chunk.sector_len
            a = (pos + i) * _SECTOR_BYTES
            pcm[a : a + _SECTOR_BYTES] = chunk.data[base : base + chunk.audio_len]
            c = (pos + i) * _C2_BYTES
            off = base + chunk.audio_len
            c2[c : c + _C2_BYTES] = chunk.data[off : off + chunk.c2_len]
        pos += chunk.nsec
        if progress_cb is not None:
            progress_cb(pos, count)

    with module.Device(device) as dev:
        if not _supports_caller_map(dev, module):
            msg = (
                "span detail read needs a caller-owned status_map "
                f"({_FEATURE_CALLER_MAPS}); this binding cannot distinguish HARD "
                f"from C2, and the acceptance rule accepts neither — declining "
                f"rather than degrading to a C2 census"
            )
            raise RuntimeError(msg)
        if not _has_feature(module, _FEATURE_SUBQ_MAP):
            msg = (
                f"span detail read needs the per-sector Q lane "
                f"({_FEATURE_SUBQ_MAP}); without it a whole-sector re-acquisition "
                f"is invisible and would be accepted as clean"
            )
            raise RuntimeError(msg)
        status = bytearray(count)
        subq = bytearray(count)
        # Inside a rip's recovery the read policy (SPAN_RESCUE) owns the request:
        # verify 2, overlap 0, the cache defeat, the rescue ladder below this
        # speed, rescue_by_rung, and shift_search by cdda2img's override.
        policy = _policy_kwargs(module, "SPAN_RESCUE", start_lba, count, read_speed)
        if policy is None:
            request: dict[str, Any] = {
                "lba": start_lba,
                "count": count,
                "c2": module.C2.PTRS,
                "sub": module.Sub.RAW,
                "speed_x": read_speed or 0,
                "verify_passes": verify_passes,
                "overlap_sectors": overlap_sectors,
                "c2_retries": c2_retries,
                "speed_ladder": speed_ladder,
                **_readable_kw(module, readable),
            }
        else:
            request = policy
            verify_passes = int(policy["verify_passes"])
        # copy=False is safe: `collect` consumes the view synchronously and
        # never retains it past the call.
        with _cancellable(module) as cancel:
            result = dev.read(
                sink=collect,
                copy=False,
                status_map=status,
                subq_map=subq,
                **request,
                **cancel,
            )
        _book_engine_work(module, result.stats)

    if pos != count:
        how = "short" if pos < count else "over-long"
        msg = (
            f"span detail read delivered {pos} of {count} sectors from lba "
            f"{start_lba} — refusing an {how} span, it would splice silently"
        )
        raise RuntimeError(msg)

    states = tuple(module.map_state(b).name for b in status)
    mis = tuple(module.subq_state(b) is module.SubQState.MISPOSITION for b in subq)
    suspect = _widen(mis, _QPOS_MARGIN)
    clean = tuple(
        bytes(c2[i * _C2_BYTES : (i + 1) * _C2_BYTES]).count(0) == _C2_BYTES
        for i in range(count)
    )
    stats = result.stats
    return SpanDetail(
        start_lba=start_lba,
        pcm=bytes(pcm),
        c2=bytes(c2),
        states=states,
        c2_clean=clean,
        q_misposition=mis,
        position_suspect=suspect,
        verify_passes=verify_passes,
        slips=stats.slips,
        sectors_flagged=stats.sectors_flagged,
        sectors_recovered=stats.sectors_recovered,
        speed_honoured_x=_speed_x_or_none(module, stats),
        stage_cmds=(
            _effort_table(stats.cmds, module.Stage)
            if _has_feature(module, _FEATURE_EFFORT_STATS)
            else None
        ),
        slips_off_frame=(
            int(stats.slips_off_frame) if hasattr(stats, "slips_off_frame") else None
        ),
    )


def _widen(flags: tuple[bool, ...], margin: int) -> tuple[bool, ...]:
    """Spread each set flag *margin* sectors either side, clamped to the span.

    Separate from the lane it widens because the two answer different questions —
    see :class:`SpanDetail`. Clamping at the span edges is a real limitation and
    not merely arithmetic tidiness: a slip whose leading edge lies *before*
    ``start_lba`` cannot be widened into view from inside this buffer, which is
    why the caller pads its spans (span-recovery-plan.md §4.2) rather than relying
    on this function to reach outside them.
    """
    if margin <= 0 or not any(flags):
        return flags
    n = len(flags)
    out = [False] * n
    for i, flag in enumerate(flags):
        if flag:
            for j in range(max(0, i - margin), min(n, i + margin + 1)):
                out[j] = True
    return tuple(out)


def _speed_x_or_none(module: Any, stats: Any) -> int | None:
    """``speed_honoured_x`` as a multiplier, or ``None`` when nothing was reported.

    ``0`` is "did not report", not "0x" — the same rule :func:`_drive_speed_x`
    applies, and for the same reason: a bench row reading ``0x`` looks like a
    measurement somebody took.

    Feature-detected via the published capability name rather than ``getattr``
    with a default: absent is "this binding cannot tell us", which must not be
    rendered as a speed.
    """
    if not _has_feature(module, _FEATURE_SPEED_HONOURED):
        return None
    return getattr(stats, "speed_honoured_x", 0) or None


# ── write path (the one destructive operation) ────────────────────────────────


def _write_disc_binding(
    module: Any,
    device: str,
    toc_path: Path,
    bin_path: Path,
    speed: int,
    simulate: bool,
    progress_cb: Callable[[int, int], None] | None,
    cdtext_path: Path | None,
) -> tuple[int, str, str | None]:
    """:func:`write_disc` over ``Device.write``, reproducing the CLI's triple.

    **The contract is a line, not a value: a return means the disc WAS written,
    an exception means it was not.** ``WriteResult`` has no failure member on
    purpose — AccuDisc removed the possibility rather than documenting it,
    because "report a written disc as blank" is the one mistake this call exists
    to prevent, and a failure member makes it a one-line bug. The mapping:

    ==================  ==========================  ====  ==============
    CLI ``result=``     binding                     rc    written?
    ==================  ==========================  ====  ==============
    ``ok``              ``WriteResult.OK``          0     yes
    ``caveats``         ``WriteResult.CAVEATS``     3     **yes**
    ``not_blank``       raises ``NotBlank``         2     no
    ``write_params``    raises ``WriteParams``      2     no
    ``error``           raises ``AccuDiscError``    2     no
    ==================  ==========================  ====  ==============

    ``WriteParams`` is AccuDisc 0.48.0's ``ACCUDISC_ERR_WRITE_PARAMS = -16``: the
    drive accepted mode page 05 and a read-back shows it does not hold what was
    sent, so the burn is refused before anything is written. 0.48.0 reads the
    page back once, before the blank check and before the laser fires. 0.48.1
    reads it again on a live burn, after power calibration, so a refusal there
    has used one calibration slot. Either way the program area is blank, the
    disc is reusable and the medium is not at fault, which is the opposite
    advice from ``error`` (do not spend another blank). The class is
    **feature-detected**, not listed in ``_BINDING_SURFACE``: an engine older
    than 0.48.0 has no such refusal and must keep working.

    **Every failure returns the engine's log lines, then the exception text as
    the last line** (kgr, 2026-10-06). The exception text is the generic
    ``accudisc_strerror`` string; the log is where AccuDisc says what happened
    (the field a refusal turned on, or ``page 05 could not be read back``).
    Callers that want one line of detail take the last.

    ``NotBlank`` is AccuDisc 0.4.0's ``ACCUDISC_ERR_NOT_BLANK = -13``, and it is a
    **sibling** of ``Unsupported``, not a subclass. Before 0.4.0 the two were one
    exception and "not blank" was exact *by census, not by construction*: it was
    the only place ``ERR_UNSUPPORTED`` was reachable under the write path, so any
    future unsupported operation would have silently joined it and told the user
    to insert a blank disc they had already inserted. The CLI's ``result=not_blank``
    token was our insurance against that; retiring the subprocess cashed it in,
    which is why the code was asked for and authorised. A genuine ``Unsupported``
    now falls to the ``AccuDiscError`` arm and is reported as ``error``, which is
    the whole point of the split.

    The exit codes are **ours**, synthesised to keep this function's signature
    and every caller's branch unchanged. AccuDisc deliberately do not expose them
    (a process convention belongs to the process, API_PLAN §3), so this is the
    seam absorbing a difference rather than the library leaking one.

    A ``set_log`` sink is installed before the burn because ``CAVEATS`` is
    otherwise a boolean with no cause — the detail (today, a CD-Text SIZE_INFO
    pack whose track range disagrees with the ``.toc``) arrives only through the
    log. Those lines become this function's ``stderr`` return.

    ``cdtext_path`` is a raw READ TOC format-0x05 blob, byte-for-byte as
    ``read_disc_c2``'s ``output_cdtext`` writes it, laid into the lead-in verbatim.

    **No caller supplies it yet, and that is a container limitation rather than an
    oversight**: the RBI stores CD-Text only as decoded strings inside the TOC
    text, and the raw pack blob is discarded after ``subq_toc`` has read it. Round-
    tripping CD-Text through a burn therefore needs a new RBI block, which is
    spec-before-code work. Wired here so the capability exists, is testable, and
    does not have to be rediscovered — and because its absence is the only reason
    ``WriteResult.CAVEATS`` (a SIZE_INFO/TOC track-range disagreement) is
    unreachable in testing today.

    ``rdwr=True``: burning needs a writable handle, and the failure without it
    surfaces at the burn rather than at open.
    """
    lines: list[str] = []
    # Absent before 0.48.0. `except None` is a TypeError, so an older binding
    # gets a class nothing raises and its errors fall through to the last arm.
    write_params = getattr(module, "WriteParams", _NeverRaised)
    try:
        with module.Device(device, rdwr=True) as dev:
            dev.set_log(lines.append)
            result = dev.write(
                str(toc_path),
                str(bin_path),
                simulate=simulate,
                speed=speed,
                cdtext_path=str(cdtext_path) if cdtext_path else None,
                progress=progress_cb,
            )
    except module.AbiMismatch:
        # MUST outrank the AccuDiscError arm below, which it subclasses. A
        # mismatch surfaces on Device() — before any laser fires — so it is not a
        # failed burn and must not be reported as one. Re-raised for `_call` to
        # turn into a RuntimeError naming the rebuild, rather than swallowed into
        # `result=error`, which would report a disc as spoiled that was never
        # touched. (It used to degrade to the subprocess here; with one carrier
        # the distinction it protects is "nothing was written", not "try again".)
        raise
    except module.NotBlank as exc:
        # Nothing was written. Callers distinguish this from a transport failure
        # by the token, never by the code. Caught by its own type since 0.4.0 —
        # `Unsupported` no longer implies it and must NOT be caught here.
        return 2, _with_log(lines, exc), "not_blank"
    except write_params as exc:
        # Nothing was written and the disc is still blank. Its own token so that
        # no caller reports a spoiled disc or asks for another one.
        return 2, _with_log(lines, exc), "write_params"
    except module.AccuDiscError as exc:
        # Deliberately returned, not raised. The code shape is inherited from
        # when a raise would have triggered a second burn of a disc whose state
        # was unknown; it survives because callers of write_disc branch on the
        # (code, token) pair and a raise here would bypass every one of them.
        return 2, _with_log(lines, exc), "error"
    return (
        (3 if result is module.WriteResult.CAVEATS else 0),
        "\n".join(lines),
        result.token,
    )


def write_disc(
    device: str,
    toc_path: Path,
    bin_path: Path,
    speed: int,
    simulate: bool = False,
    progress_cb: Callable[[int, int], None] | None = None,
    cdtext_path: Path | None = None,
) -> tuple[int, str, str | None]:
    """Burn *toc_path* + *bin_path*. Returns ``(rc, stderr, result)``.

    Deliberately returns a code rather than raising: **3** means *completed with
    caveats* — the disc **was** written — and a caller that treats that as a
    failure has told the user their disc is blank when it is not. Only the caller
    knows how to say that, so the decision stays there.

    The codes and the *result* token are this seam's invention, synthesised in
    :func:`_write_disc_binding` from ``WriteResult`` and the exception type.
    AccuDisc deliberately do not expose process conventions through the library,
    so keeping the shape here is the seam absorbing a difference rather than the
    library leaking one — and it keeps every caller's branch untouched. Decisions
    key on the token, never on stderr wording.

    **Not hardware-tested**: burning needs blank media and ``--simulate`` needs it
    too, so no real burn has exercised this. Only a CDEmu virtual writer has.
    """
    module = _binding("write")
    return _call(
        module,
        "write",
        lambda: _write_disc_binding(
            module,
            device,
            toc_path,
            bin_path,
            speed,
            simulate,
            progress_cb,
            cdtext_path,
        ),
    )


# ── CTDB parity repair (the one device-free operation in the seam) ────────────


@dataclass(frozen=True)
class CtdbRepairReport:
    """What AccuDisc's Reed-Solomon decode did to a rip, and which claim it supports.

    **Two audio buffers, not one, and the split is the whole point.** ``audio`` is
    populated only when every repaired column *re-verified*; ``audio_unverified``
    only when some column was ``determined`` instead. Both are ``None`` on a
    refusal. Collapsing them to one field — ``audio or audio_unverified`` — would
    type-check, run, and quietly destroy the distinction AccuDisc built the second
    return code to carry, so this mirrors their shape rather than simplifying it.

    A column carrying exactly ``npar`` erasures consumes every check equation the
    parity has: its errata are then exactly determined, and re-deriving the
    syndromes from them is an *identity* that cannot disagree. The re-verification
    that makes every other column trustworthy is therefore vacuous at exactly full
    erasure capacity, and such a column is right iff its erasure list was complete
    — which a C2-derived list is not guaranteed to be, since C2 under-flags as
    well as over-flags. This is a property of correct errata decoding rather than
    a defect in anyone's implementation, which is also why no A/B against a second
    decoder can surface it (AccuDisc §m.1/§n.3, 2026-08-02).

    ``erasure_columns`` is documented by AccuDisc as dirty columns carrying at
    least one erasure. ``ctanalyse``'s field of the same name counted columns
    where erasures were used *and changed the outcome*. Whether those are the
    same number is **open**: they agree exactly on both fixture arms we can run,
    including the misaligned control, and no arm we have separates them. Nothing
    here consumes it, so the ambiguity is recorded rather than resolved.

    Nothing here is an absolute gate. CTDB publishes per-track CRCs, so there is
    no whole-image value for the library to check against and ``crc32_after`` is
    one AccuDisc computed itself. The caller gates.
    """

    audio: bytes | bytearray | None
    audio_unverified: bytes | bytearray | None
    offset_pairs: int
    dirty_columns: int
    repaired_columns: int
    refused_columns: int
    erasure_columns: int
    unverified_columns: int
    corrections: int
    crc32_before: int
    crc32_after: int

    @property
    def refused(self) -> bool:
        """Beyond the parity's capacity. Nothing was written — a normal outcome."""
        return self.audio is None and self.audio_unverified is None


def ctdb_repair(
    *,
    pcm: bytes | bytearray,
    parity: bytes,
    npar: int,
    wire_stride: int,
    image_first_frame: int,
    image_frames: int,
    offset_pairs: int,
    erasures: bytes | None = None,
) -> CtdbRepairReport:
    """Reed-Solomon repair of *pcm* against a CTDB parity blob.

    The only operation in this seam that touches no device: arithmetic on buffers
    the caller already holds. It replaced a subprocess to the ``ctanalyse`` binary
    on 2026-08-02, after an eight-arm element-wise A/B against that binary agreed
    correction-for-correction on 1.6 GB of fixtures (AccuDisc §k).

    **The offset is an input.** AccuDisc does not search; it reconciles at the
    alignment given or declines. Our own sweep in ``ctdb_repair.select_entry``
    has always been the source of that number — we never consumed the binary's
    reported offset — so this is the same arrangement with the dead field gone.
    One behavioural change comes with it: ``ctanalyse``'s ``offset_found`` meant
    *some* offset within ±``stride/2 - 1`` reconciled, which is not the same
    number as the one erasures were then bucketed at. Those two have always
    agreed in practice; here only the offset actually passed is tested, so a
    wrong sweep result now refuses where the binary would have said "found".

    *erasures* is a C2 bitmap, one bit per 16-bit word, **absolute over pcm** —
    the ``[0, lead-out)`` domain, never CTDB's image window. AccuDisc performs the
    domain shift itself; pre-shifting applies it twice. ``None`` is error-only
    decoding, a normal mode rather than a degraded one.

    *pcm* is never mutated: the repaired audio comes back as a fresh buffer. (The
    binding's ``out=`` can alias the input to halve peak memory, deliberately not
    used here — a failed attempt must leave the buffer clean for the next one.)

    Raises ``RuntimeError`` on bad geometry, a mismatched buffer size, or an ABI
    skew. A **refusal is not an error** — it comes back as a report with both
    audio buffers ``None``.
    """
    module = _binding("CTDB parity repair")

    def _run() -> CtdbRepairReport:
        r = module.ctdb_repair(
            pcm=pcm,
            parity=parity,
            npar=npar,
            wire_stride=wire_stride,
            image_first_frame=image_first_frame,
            image_frames=image_frames,
            offset_pairs=offset_pairs,
            erasures=erasures,
        )
        return CtdbRepairReport(
            audio=r.audio,
            audio_unverified=r.audio_unverified,
            offset_pairs=r.offset_pairs,
            dirty_columns=r.dirty_columns,
            repaired_columns=r.repaired_columns,
            refused_columns=r.refused_columns,
            erasure_columns=r.erasure_columns,
            unverified_columns=r.unverified_columns,
            corrections=r.corrections,
            crc32_before=r.crc32_before,
            crc32_after=r.crc32_after,
        )

    return _call(module, "CTDB parity repair", _run)


def _best_effort_device_op(device: str, what: str, method: str) -> str | None:
    """Run ``Device.<method>()``, swallowing a device that will not cooperate.

    Returns ``None`` on success, otherwise the reason it failed, so a caller whose
    next step depends on the operation having happened can find out. Swallowing
    the exception and discarding the reason are different decisions: only the
    first belongs here.

    Shared by the tray and spindle operations, which are the only calls in the
    seam whose contract is "never raises" *including* the device failing to open.
    Everywhere else a failure to open is the caller's problem; here the whole
    operation is a courtesy — a drive that will not eject has not broken a rip
    that already finished.

    ``AbiMismatch`` is deliberately **not** swallowed here — it reaches ``_call``
    and raises. A skewed extension is a build fault the user must be told about,
    and letting the one courtesy call in the seam hide it would mean discovering
    it on the next operation that matters instead.
    """
    module = _binding(what)

    def _run() -> str | None:
        try:
            with module.Device(device) as dev:
                getattr(dev, method)()
        except module.AbiMismatch:
            raise
        except module.AccuDiscError as exc:
            log.debug("accudisc %s failed for %s: %s", what, device, exc)
            return str(exc)
        except OSError as exc:
            log.debug("accudisc %s could not open %s: %s", what, device, exc)
            return str(exc)
        return None

    return _call(module, what, _run)


def eject(device: str) -> str | None:
    """Tray eject (``Device.eject``): ``None`` once the tray is out, else why not.

    Never raises for a device or media fault (``AbiMismatch`` still raises).
    Since AccuDisc 0.37.0 the engine checks that the disc actually left: when a
    mounted filesystem or another process holds the device open, the kernel
    refuses to unlock the door and ``CDROMEJECT`` returns 0 with the tray shut,
    which the engine used to report as success. A courtesy eject may ignore the
    result; a caller whose next step assumes an open tray (the write-offset
    loop in ``setup.py``) must not.
    """
    return _best_effort_device_op(device, "eject", "eject")


def load(device: str) -> str | None:
    """Close the tray (``Device.load``): ``None`` once the drive is ready, else why not.

    Never raises for a device or media fault (``AbiMismatch`` still raises). Since
    AccuDisc 0.38.0 this blocks until the drive stops answering "becoming ready"
    (measured 1 to 18 s on a PX-716A, with a 60 s limit), so the read that follows
    does not meet a drive that is still spinning up. An empty tray is not an
    error: the caller finds out there is no disc by reading.

    Recognition of a disc belongs to the load, not to the disc. A CD-R burned on
    2026-10-02 read blank at one load and ripped 11/11 at a later one, so a
    caller re-reading a disc that failed (the write-offset loop in ``setup.py``)
    ejects and loads it again first.
    """
    return _best_effort_device_op(device, "load", "load")


def park_spindle(device: str) -> None:
    """Best-effort spindle stop (SCSI START STOP UNIT) once done reading, so a
    finished pass doesn't leave the drive spinning.

    ``Device.park_spindle`` already treats ``ERR_UNSUPPORTED`` as success, which
    matches what this call means: a drive with no stop command has nothing to
    stop, and that is not a failure to report.
    """
    _best_effort_device_op(device, "stop", "park_spindle")


# ---- identify: the lead-in and sampled raw subchannel (kgr, 2026-11-29) ---------


class SubchannelReader:
    """Raw P-W subchannel reads of chosen spans, on one open ``Device``.

    Handed out by :func:`open_subchannel_reader` for ``cdda2img identify``, which
    reads a few hundred sectors from the middle of each track instead of the whole
    disc. No audio, no C2: the request is ``Sub.RAW`` alone, so the engine's
    Q-position rescue still runs (as on every raw-sub read) and every read is
    bounded to the audio session, as the rip's are.

    We decode and vote on the Q frames ourselves (``subchannel.scan_subcode``)
    rather than call ``Device.scan_isrc``/``scan_mcn``: those return the first
    CRC-valid frame of the asked type with no vote and no check of the track it
    sits in, the first-wins rule behind cdrdao bug #75.
    """

    def __init__(self, module: Any, dev: Any, readable: tuple[int, int] | None) -> None:
        self._module = module
        self._dev = dev
        self._readable = readable
        self.sectors_read = 0
        #: The last read's engine work per stage (``ReadStats.cmds``, zeros
        #: dropped; ``None`` on an engine without effort stats): what shows
        #: whether the engine re-read anything on its own.
        self.last_cmds: dict[str, int] | None = None
        #: The speed the drive reported adopting for the last read.
        self.last_speed_x: int | None = None

    def read(
        self,
        lba: int,
        count: int,
        *,
        formatted_q: bool = False,
        speed_x: int | None = None,
    ) -> bytes:
        """``count`` sectors of raw subchannel from *lba*, 96 bytes each; with
        *formatted_q*, the drive-formatted Q instead, 16 bytes each (MMC-5 Table
        368: Q in bytes 0-9, an OPTIONAL CRC in 10-11 a drive may leave zero;
        the PX-716A converts position fields to binary and keeps the disc's BCD
        CRC, so its position frames fail the CRC without being damaged).
        *speed_x* sets this read's speed and is not restored, as for every read
        here. No re-read option is set, so the engine re-reads only through the
        raw-sub Q-position rescue, which ``last_cmds`` shows."""
        module = self._module
        out = bytearray()
        width = _SUB_Q_BYTES if formatted_q else _SUB_BYTES

        def sink(chunk: Any) -> None:
            for i in range(chunk.nsec):
                off = i * chunk.sector_len + chunk.audio_len + chunk.c2_len
                out.extend(chunk.data[off : off + chunk.sub_len])

        def run() -> Any:
            with _cancellable(module) as cancel:
                return self._dev.read(
                    lba,
                    count,
                    sink=sink,
                    copy=False,
                    c2=module.C2.NONE,
                    sub=module.Sub.Q if formatted_q else module.Sub.RAW,
                    speed_x=speed_x or 0,
                    **_readable_kw(module, self._readable),
                    **cancel,
                )

        result = _call(module, "subchannel read", run)
        _log_read_caveats(result.stats, "subchannel read", module)
        self.last_cmds = (
            _effort_table(result.stats.cmds, module.Stage)
            if _has_feature(module, _FEATURE_EFFORT_STATS)
            else None
        )
        self.last_speed_x = _speed_x_or_none(module, result.stats)
        if len(out) != count * width:
            msg = (
                f"subchannel read from lba {lba} delivered {len(out)} bytes for "
                f"{count} sectors; refusing a short or misframed read"
            )
            raise RuntimeError(msg)
        self.sectors_read += count
        return bytes(out)


@contextlib.contextmanager
def open_subchannel_reader(
    device: str,
) -> Iterator[tuple[bytes, bytes | None, SubchannelReader]]:
    """Open *device* once: yield its full TOC and CD-Text (raw, from the lead-in)
    and a :class:`SubchannelReader` bounded to the audio session.

    ``None`` for CD-Text is absence. A drive that refuses the CD-Text command, or
    any other device failure, raises ``RuntimeError`` (``_call``)."""
    module = _binding("identify")
    dev = _call(module, "open", lambda: module.Device(device))
    with dev:
        fulltoc = _call(module, "full TOC read", dev.read_full_toc_raw)
        cdtext = _call(module, "CD-Text read", dev.read_cdtext_raw)
        readable = readable_extent(fulltoc)
        yield fulltoc, cdtext, SubchannelReader(module, dev, readable)
