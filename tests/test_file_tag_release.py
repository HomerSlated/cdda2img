"""`create`: the release the files' tags name, and the file match that settles
which release, which files and which order the archive takes (kgr, 2026-11-27;
trust_model_design.md §14; rbi_spec.md ``file_tag_release``, ``file_match*``)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import av
import pytest
from mutagen.flac import FLAC

from cdda2img import acoustid_lookup, metadata
from cdda2img import cdda2img as cli
from cdda2img import file_match as fm
from cdda2img.lookup_result import DiscMeta, TrackMeta
from cdda2img.metadata import read_file_tag_release

RID = "e7ec55d9-cf2c-3d46-925f-a0bad61e8a06"
OTHER = "0a19729e-0000-4000-8000-000000000000"


def _stub_tags(monkeypatch: pytest.MonkeyPatch, per_file: list[dict]) -> list[Path]:
    """Stub mutagen so file *i* carries the easy tags *per_file[i]*."""
    paths = [Path(f"/src/{i:02d}.flac") for i in range(1, len(per_file) + 1)]
    by_name = {str(p): tags for p, tags in zip(paths, per_file)}
    monkeypatch.setattr(metadata, "File", lambda name, easy=True: by_name[name])
    return paths


def test_one_release_named_by_every_file(monkeypatch: pytest.MonkeyPatch) -> None:
    tags = {"musicbrainz_albumid": [RID.upper()], "discnumber": ["2/2"]}
    paths = _stub_tags(monkeypatch, [tags, tags, tags])
    assert read_file_tag_release(paths)[:3] == (RID, RID, 2)


def test_no_file_names_a_release(monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _stub_tags(monkeypatch, [{"album": ["X"]}, {}])
    assert read_file_tag_release(paths)[:3] == (None, None, None)


@pytest.mark.parametrize(
    "second",
    [
        {"musicbrainz_albumid": [OTHER]},  # names another release
        {},  # names none: not one release's tracks either
    ],
)
def test_files_that_disagree_name_nothing(
    monkeypatch: pytest.MonkeyPatch, second: dict
) -> None:
    paths = _stub_tags(monkeypatch, [{"musicbrainz_albumid": [RID]}, second])
    got = read_file_tag_release(paths)
    assert got[:3] == (None, "mixed", None)
    # Audit F11: the releases some files name are still offered as candidates.
    assert RID in got.named


def test_a_value_that_is_not_a_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    tags = {"musicbrainz_albumid": ["not-an-mbid"]}
    paths = _stub_tags(monkeypatch, [tags, tags])
    assert read_file_tag_release(paths)[:3] == (None, "invalid", None)


def test_disc_numbers_that_differ_select_no_medium(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _stub_tags(
        monkeypatch,
        [
            {"musicbrainz_albumid": [RID], "discnumber": ["1"]},
            {"musicbrainz_albumid": [RID], "discnumber": ["2"]},
        ],
    )
    assert read_file_tag_release(paths)[:3] == (RID, RID, None)


def test_a_real_flac_tagged_by_picard(tmp_path: Path) -> None:
    """The tag name mutagen's easy interface reads is the one Picard writes:
    MUSICBRAINZ_ALBUMID in a Vorbis comment (the stubbed tests cannot see this)."""
    path = tmp_path / "01.flac"
    with av.open(str(path), "w", format="flac") as out:
        stream = out.add_stream("flac", rate=44100, layout="stereo")
        frame = av.AudioFrame(format="s16", layout="stereo", samples=588)
        for plane in frame.planes:
            plane.update(bytes(plane.buffer_size))
        frame.sample_rate = 44100
        for packet in stream.encode(frame):
            out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)
    flac = FLAC(str(path))
    flac["MUSICBRAINZ_ALBUMID"] = RID
    flac["DISCNUMBER"] = "1"
    flac.save()
    assert read_file_tag_release([path])[:3] == (RID, RID, 1)


# ── _identify_files (§14.4) ─────────────────────────────────────────────────

TITLES = ["Another World", "Chinatown", "T.V. Age"]
RG = "0c55d762-c505-33fc-865b-5ac66cb90391"


def _rec(i: int) -> str:
    return f"00000000-0000-4000-8000-{i:012d}"


def _folder(n: int = 3, *, tagged: str | None = RID) -> fm.FolderEvidence:
    titles = TITLES + [f"Bonus {k}" for k in range(n - len(TITLES))]
    return fm.FolderEvidence(
        tuple(
            fm.FileTrack(
                position=i,
                name=f"{i + 1:02d} {t}.flac",
                title=t,
                duration_ms=240_000,
                tag_recording=_rec(i + 1),
            )
            for i, t in enumerate(titles[:n])
        ),
        tagged_release=tagged,
    )


def _release(rid: str = RID, order: tuple[int, ...] = (1, 2, 3)) -> DiscMeta:
    return DiscMeta(
        album="Night and Day",
        artist="Joe Jackson",
        mb_release_id=rid,
        mb_release_group_id=RG,
        label="A&M Records",
        tracks=[
            TrackMeta(number=k, title=TITLES[s - 1], recording_id=_rec(s))
            for k, s in enumerate(order, start=1)
        ],
    )


_CTX: dict = {}


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    folder: fm.FolderEvidence,
    order: list[int],
    metas: list[DiscMeta],
    formats: dict | None = None,
) -> None:
    """The whole input as *folder*, the tagged release's media as *metas*."""
    _CTX["folder"], _CTX["order"] = folder, order
    monkeypatch.setattr(cli, "_gather_tagged", lambda b, p: (metas, formats or {}))
    monkeypatch.setattr(
        cli, "_gather_candidates", lambda *a, **k: cli.Gathered([], {}, 0, 0, False)
    )


def _evidence(album: str | None = "Night and Day", artist: str | None = "Joe Jackson"):
    return cli.InputEvidence(
        {},
        "OK",
        album,
        artist,
        _CTX.get("folder", fm.FolderEvidence(())),
        _CTX.get("order", []),
    )


def _identify(
    prov: dict[str, str],
    *,
    interactive: bool = False,
    evidence=None,
    compilation: bool = False,
) -> cli.FileIdentity:
    return cli._identify_files(
        [],
        prov,
        evidence=evidence or _evidence(),
        interactive=interactive,
        tui=False,
        compilation=compilation,
    )


def _no_release(prov: dict[str, str], **kw) -> int:
    """No release matched: the run stops (kgr, 2026-11-29). Returns the exit code."""
    from cdda2img.rip_abort import RipAborted

    with pytest.raises(RipAborted) as e:
        _identify(prov, **kw)
    abort = e.value
    assert isinstance(abort, RipAborted)
    assert "no release matches" in abort.reason
    return abort.code


def test_the_tagged_release_in_tier_a_is_the_pressing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = _release("ede0869d-0000-4000-8000-000000000000")
    _wire(monkeypatch, _folder(), [2, 0, 1], [other, _release()])
    prov: dict[str, str] = {}
    ident = _identify(prov)
    assert ident.meta is not None and ident.meta.mb_release_id == RID
    assert ident.keep == [2, 0, 1]  # the files' order, as batch indices
    assert prov["mb_identified_via"] == "file_tags"
    assert prov["release_selection"] == "unique"
    assert (prov["file_match_tier"], prov["file_match_order"]) == ("A", "files")


def test_several_untagged_pressings_record_the_album_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """kgr (§14.4): the files cannot choose between pressings under --auto."""
    a = _release("a0000000-0000-4000-8000-000000000000")
    b = _release("b0000000-0000-4000-8000-000000000000")
    _wire(monkeypatch, _folder(tagged=None), [0, 1, 2], [a, b])
    prov: dict[str, str] = {}
    ident = _identify(prov)
    assert ident.group_only and ident.meta is not None
    assert ident.meta.mb_release_id is None
    assert ident.meta.label == "A&M Records"  # stated alike by every candidate
    assert prov["release_selection"] == "release_group_only"


def test_unattended_never_takes_tier_b(monkeypatch: pytest.MonkeyPatch) -> None:
    from cdda2img.rip_abort import EXIT_FIX_INVOCATION

    _wire(monkeypatch, _folder(4), [0, 1, 2, 3], [_release()])  # a bonus file
    prov: dict[str, str] = {}
    assert _no_release(prov) == EXIT_FIX_INVOCATION
    assert prov["file_match_rejected"] == "no_tier_a"


def test_a_release_missing_a_folder_track_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cdda2img.rip_abort import EXIT_FIX_INVOCATION

    _wire(monkeypatch, _folder(2), [0, 1], [_release()])  # the folder lacks track 3
    prov: dict[str, str] = {}
    assert _no_release(prov) == EXIT_FIX_INVOCATION
    assert prov["file_match_rejected"] == "missing_tracks"


def test_a_chosen_release_lays_out_its_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tier B: a bonus file left out, the release's order taken; the archive is
    built from the kept files in the release's order."""
    swapped = _release(order=(2, 1, 3))
    _wire(monkeypatch, _folder(4), [0, 1, 2, 3], [swapped])

    def pick(ranked, folder, *, interactive, tui):
        (c,) = ranked.candidates
        return c, "manual", ()

    monkeypatch.setattr(cli, "_choose_file_release", pick)
    prov: dict[str, str] = {}
    ident = _identify(prov, interactive=True)
    assert ident.keep == [1, 0, 2]
    assert prov["file_match_excluded"] == "04 Bonus 0.flac"
    assert (prov["file_match_tier"], prov["file_match_order"]) == ("B", "release")
    assert prov["release_selection"] == "manual"


def test_a_digital_release_lists_file_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch, _folder(), [0, 1, 2], [_release()], {RID: ("Digital Media",)})
    assert _identify({}).discogs_fmt == "File"


def test_create_batches_by_the_release_s_discs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """kgr, 2026-11-28, option 2: identify the whole input first; the chosen
    release's media are the discs. Five files, a two-disc release of 2 + 2
    tracks in another order, one file on neither disc."""
    names = [f"{n:02d}.flac" for n in range(1, 6)]
    for n in names:
        (tmp_path / n).write_bytes(b"x")
    disc1 = DiscMeta(mb_release_id=RID, album="A", artist="B", disc_number=1)
    disc2 = DiscMeta(mb_release_id=RID, album="A", artist="B", disc_number=2)
    ident = cli.FileIdentity(
        disc1,
        [3, 0, 1, 2],
        discs=(((3, 0), disc1), ((1, 2), disc2)),
    )
    seen: dict = {}

    class Stop(Exception):
        pass

    def limits(batches, capacity_minutes):
        seen["batches"] = [[p.name for p in b] for b in batches]
        raise Stop

    monkeypatch.setattr(cli, "get_audio_duration_minutes", lambda f: 4.0)
    monkeypatch.setattr(cli, "_input_evidence", lambda f, **_k: _evidence("A", "B"))
    monkeypatch.setattr(cli, "_identify_files", lambda *a, **k: ident)
    monkeypatch.setattr(cli, "_check_batch_limits", limits)
    with pytest.raises(Stop):
        cli.create_image(tmp_path, silence_mode="notrim")
    # Disc 1: files 4 and 1, in the release's order; disc 2: files 2 and 3;
    # 05.flac is on neither disc and in no batch.
    assert seen["batches"] == [["04.flac", "01.flac"], ["02.flac", "03.flac"]]


def test_without_a_release_the_strategy_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ident = cli.FileIdentity(None, [1, 0], album="A", artist="B")
    paths = [Path("a.flac"), Path("b.flac")]
    monkeypatch.setattr(
        cli, "select_batches", lambda files, s, capacity_minutes: [list(files)]
    )
    batches, metas, layout = cli._create_batches(paths, ident, "aatc", 80)
    assert [[p.name for p in b] for b in batches] == [["b.flac", "a.flac"]]
    assert (metas, layout) == ([None], "strategy:aatc")


def test_a_three_disc_release_lays_out_three_discs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Platinum Collection shape: media of 20, 18 and 19 tracks against the
    57 files of the input give three discs of exactly those sizes, in order."""
    sizes = (20, 18, 19)
    files = tuple(
        fm.FileTrack(position=i, name=f"{i:02d}.ogg", tag_recording=_rec(i + 1))
        for i in range(sum(sizes))
    )
    media, n = [], 0
    for d, size in enumerate(sizes, start=1):
        media.append(
            DiscMeta(
                mb_release_id=RID,
                mb_release_group_id=RG,
                album="The Platinum Collection",
                artist="David Bowie",
                disc_number=d,
                disc_total=3,
                tracks=[
                    TrackMeta(number=k, title=f"T{n + k}", recording_id=_rec(n + k))
                    for k in range(1, size + 1)
                ],
            )
        )
        n += size
    _wire(
        monkeypatch,
        fm.FolderEvidence(files, tagged_release=RID),
        list(range(57)),
        media,
    )
    ident = _identify({})
    assert [len(idx) for idx, _ in ident.discs] == [20, 18, 19]
    assert [m.disc_number for _, m in ident.discs] == [1, 2, 3]
    assert ident.discs[1][0][0] == 20  # disc 2 starts at the 21st file


def test_leaving_a_screen_of_contradicted_releases_chooses_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing is marked from tier C, so leaving accepts nothing (§14.4)."""
    contradicted = _retitled(_release())
    folder = _folder()
    ranked = fm.rank(folder, [contradicted])
    assert [c.tier for c in ranked.candidates] == ["C"]
    seen = {}

    def run(self):
        seen["marked"] = self.disc.mb_release_id
        seen["outcome"] = self.pressing_outcome
        return self.disc

    monkeypatch.setattr("cdda2img.menu_state.MenuController.run", run)
    out = cli._choose_file_release(ranked, folder, interactive=True, tui=False)
    assert out == (None, None, ())
    assert seen == {"marked": None, "outcome": "none"}


def test_one_tier_a_release_needs_no_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(self):
        msg = "the screen opened"
        raise AssertionError(msg)

    monkeypatch.setattr("cdda2img.menu_state.MenuController.run", never)
    ranked = fm.rank(_folder(), [_release()])
    chosen, selection, _ = cli._choose_file_release(
        ranked, _folder(), interactive=True, tui=False
    )
    assert chosen is not None and selection == "unique"


# ── gathering candidates (§14.2 steps 2 and 3) ──────────────────────────────


def _rel(rid: str, *counts: int) -> dict:
    return {"id": rid, "medium-list": [{"track-count": str(c)} for c in counts]}


def test_releases_holding_both_sampled_recordings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    by_rec = {
        _rec(1): [_rel("album", 3), _rel("single", 1), _rel("box", 20)],
        _rec(2): [_rel("album", 3), _rel("other", 3)],
    }
    monkeypatch.setattr(
        "cdda2img.acoustid_lookup.releases_for_recording", lambda r: by_rec.get(r, [])
    )
    # Every file has a tag recording (equally unambiguous): files 1 and 2 sampled.
    ids = cli._release_ids_by_recordings(_folder(tagged=None))
    # "album" is in both pools; the 20-track box set cannot fit; the rest follow.
    assert ids == ["album", "other", "single"]


def _hint(rid: str, total: int, *formats: str) -> acoustid_lookup.ReleaseHint:
    return acoustid_lookup.ReleaseHint(rid, "rg", "GB", total, formats or ("CD",))


def test_acoustid_s_lists_are_used_without_a_browse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """kgr, 2026-11-28: AcoustID's lists replace the MusicBrainz browse (§14.6).
    Same filters: a release longer than the input, or on vinyl, is left out."""
    monkeypatch.setattr(
        "cdda2img.acoustid_lookup.releases_for_recording",
        lambda r: pytest.fail(f"browsed {r}"),
    )
    releases = {
        _rec(1): [_hint("album", 3), _hint("box", 20), _hint("lp", 3, '12" Vinyl')],
        _rec(2): [_hint("album", 3), _hint("file", 3, "Digital Media")],
    }
    ids = cli._release_ids_by_recordings(_folder(tagged=None), (), releases)
    assert ids == ["album", "file"]


def test_a_recording_acoustid_did_not_list_is_browsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tag naming a recording MusicBrainz has since merged (Golden Years):
    AcoustID lists the current ID, so the tagged one is browsed (control: the
    listed one is not)."""
    browsed: list[str] = []
    monkeypatch.setattr(
        "cdda2img.acoustid_lookup.releases_for_recording",
        lambda r: browsed.append(r) or [_rel("album", 3)],
    )
    ids = cli._release_ids_by_recordings(
        _folder(tagged=None), (), {_rec(1): [_hint("album", 3)]}
    )
    assert browsed == [_rec(2)]
    assert ids == ["album"]


def test_acoustid_s_answer_becomes_recordings_and_release_hints(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Parsing: best score first, below the threshold dropped, a recording seen in
    two results listed once, releases nested under their group."""
    import sys
    import types

    rel = {
        "id": "r1",
        "country": "gb",
        "track_count": 11,
        "mediums": [{"format": "CD"}],
    }
    resp = {
        "status": "ok",
        "results": [
            {"score": 0.6, "recordings": [{"id": "b", "title": "B"}]},
            {
                "score": 0.9,
                "recordings": [
                    {
                        "id": "a",
                        "title": "A",
                        "releasegroups": [{"id": "g1", "releases": [rel]}],
                    },
                    {"id": "b", "title": "B"},
                ],
            },
            {"score": 0.2, "recordings": [{"id": "c", "title": "C"}]},
        ],
    }
    fake = types.ModuleType("acoustid")
    fake.fingerprint_file = lambda p: (240.0, "FP")  # type: ignore[attr-defined]
    fake.lookup = lambda *a, **k: resp  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "acoustid", fake)
    monkeypatch.setattr(acoustid_lookup, "is_available", lambda: True)
    got = acoustid_lookup.fingerprint_releases(tmp_path / "x.flac")
    assert got is not None
    assert got.recordings == [("a", "A"), ("b", "B")]
    assert got.releases["a"] == [
        acoustid_lookup.ReleaseHint("r1", "g1", "GB", 11, ("CD",))
    ]
    assert got.releases["b"] == []


def test_the_least_ambiguous_files_are_sampled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live, Night and Day: track 2's first AcoustID hit was another song's demo;
    a file with one recording names its song without doubt."""
    files = (
        fm.FileTrack(0, "01.flac", fp_recordings=frozenset({"x", "y"}), fp_best="x"),
        fm.FileTrack(
            1, "02.flac", fp_recordings=frozenset({"demo", "z"}), fp_best="demo"
        ),
        fm.FileTrack(2, "03.flac", fp_recordings=frozenset({"tv"}), fp_best="tv"),
        fm.FileTrack(
            3, "04.flac", fp_recordings=frozenset({"target"}), fp_best="target"
        ),
    )
    browsed: list[str] = []
    monkeypatch.setattr(
        "cdda2img.acoustid_lookup.releases_for_recording",
        lambda r: browsed.append(r) or [],
    )
    cli._release_ids_by_recordings(fm.FolderEvidence(files))
    assert browsed == ["tv", "target"]


def test_without_recordings_the_tags_are_searched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = fm.FolderEvidence(
        tuple(fm.FileTrack(position=i, name=f"{i}.flac") for i in range(3)),
        album="Night and Day",
        artist="Joe Jackson",
    )
    stubs = [
        DiscMeta(mb_release_id="nine", track_count=9),
        DiscMeta(mb_release_id="three", track_count=3),
    ]
    monkeypatch.setattr("cdda2img.mb_lookup.search_releases", lambda q: stubs)
    fetched: list[str] = []

    def media(rid: str):
        fetched.append(rid)
        return [DiscMeta(mb_release_id=rid)], ("CD",)

    monkeypatch.setattr("cdda2img.mb_lookup.release_media", media)
    g = cli._gather_candidates(folder, set())
    assert fetched == ["three"]  # nine tracks cannot all be in three files
    assert g.formats == {"three": ("CD",)}
    assert (g.found, g.fetched) == (1, 1)


def test_a_tagged_release_in_tier_a_ends_the_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire(monkeypatch, _folder(), [0, 1, 2], [_release()])
    called = []
    monkeypatch.setattr(
        cli,
        "_gather_candidates",
        lambda *a: called.append(1) or cli.Gathered([], {}, 0, 0, False),
    )
    _identify({})
    assert called == []


def test_a_contradicted_tagged_release_looks_further(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control: the tags name a release the files contradict, so the search
    goes on, and the release it finds is taken."""
    folder = _folder()
    bad = _retitled(_release())  # the folder's title tags contradict it
    good = _release("6000d000-0000-4000-8000-000000000000")
    _wire(monkeypatch, folder, [0, 1, 2], [bad])
    monkeypatch.setattr(
        cli,
        "_gather_candidates",
        lambda *a, **_k: cli.Gathered([good], {}, 1, 1, False),
    )
    prov: dict[str, str] = {}
    ident = _identify(prov)
    assert ident.meta is not None and ident.meta.mb_release_id == good.mb_release_id
    assert prov["mb_identified_via"] == "file_match"


def test_every_file_is_fingerprinted(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    hint = acoustid_lookup.ReleaseHint(RID, "rg", "GB", 9, ("CD",))

    def fp(wav: Path):
        calls.append(wav.name)
        if wav.name == "b":
            return None
        return acoustid_lookup.FileFingerprint(
            [(_rec(1), "Another World")], {_rec(1): [hint]}
        )

    monkeypatch.setattr("cdda2img.acoustid_lookup.is_available", lambda: True)
    monkeypatch.setattr("cdda2img.acoustid_lookup.fingerprint_releases", fp)
    out, releases, status = cli._fingerprint_files([Path("c"), Path("a"), Path("b")])
    assert calls == ["c", "a", "b"]  # every file, in the order given
    assert set(out) == {Path("a"), Path("c")}
    assert releases == {_rec(1): [hint]}  # from the same answers, no browse
    # Some answered, one did not: neither an outage nor complete (Toca, live).
    assert status == "partial"


def test_the_release_browse_sets_the_user_agent_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On an untagged create the browse is the run's first MusicBrainz request;
    musicbrainzngs refuses it without a user agent, and the refusal read as "no
    releases" (live, 2026-11-27)."""
    from cdda2img import acoustid_lookup

    order: list[str] = []
    monkeypatch.setattr(
        "cdda2img.mb_lookup._setup_useragent", lambda: order.append("agent")
    )
    monkeypatch.setattr(
        acoustid_lookup,
        "_browse_releases_for_recording",
        lambda r: order.append("browse") or [],
    )
    acoustid_lookup.releases_for_recording(_rec(1))
    assert order == ["agent", "browse"]


def test_finding_nothing_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    from cdda2img.rip_abort import EXIT_FIX_INVOCATION

    _wire(monkeypatch, _folder(tagged=None), [0, 1, 2], [])
    prov: dict[str, str] = {}
    assert _no_release(prov) == EXIT_FIX_INVOCATION
    assert prov["file_match_rejected"] == "no_candidates"


def test_the_album_s_pressings_are_fetched_first() -> None:
    """Live, Night and Day: the cap took ids alphabetically and left out the
    pressings the tags named."""
    pool = {
        "1other": {"rg": "2for1", "country": "ZA", "fit": 9, "hits": 2},
        "9cd-gb": {"rg": "album", "country": "GB", "fit": 9, "hits": 2},
        "5cd-de": {"rg": "album", "country": "DE", "fit": 9, "hits": 2},
    }
    assert cli._order_pool(pool, ["GB"]) == ["9cd-gb", "5cd-de", "1other"]


def _gathered(monkeypatch, g, metas):
    _wire(monkeypatch, _folder(tagged=None), [0, 1, 2], metas)
    monkeypatch.setattr(cli, "_gather_candidates", lambda *a, **_k: g)


def test_one_release_of_a_capped_set_is_not_a_pressing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One tier-A release among those compared is not one among all that exist."""
    only = replace(_release(), barcode="0082839490627")
    _gathered(monkeypatch, cli.Gathered([only], {}, 30, 25, False), [])
    prov: dict[str, str] = {}
    ident = _identify(prov)
    assert ident.group_only and ident.meta is not None
    assert ident.meta.mb_release_id is None
    assert ident.meta.barcode is None and ident.meta.label is None
    assert prov["file_match_incomplete"] == "capped"
    assert prov["file_match_fetched"] == "25/30"
    assert prov["release_selection"] == "release_group_only"


def test_one_release_of_a_complete_set_is_the_pressing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control."""
    _gathered(monkeypatch, cli.Gathered([_release()], {}, 1, 1, False), [])
    prov: dict[str, str] = {}
    ident = _identify(prov)
    assert ident.meta is not None and ident.meta.mb_release_id == RID
    assert prov["release_selection"] == "unique"


def test_an_outage_while_gathering_is_not_nothing_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cdda2img.rip_abort import EXIT_RETRY_LATER

    _gathered(monkeypatch, cli.Gathered([], {}, 0, 0, True), [])
    prov: dict[str, str] = {}
    # MusicBrainz did not answer: retry later, not "make a compilation".
    assert _no_release(prov) == EXIT_RETRY_LATER
    assert prov["file_match_rejected"] == "unanswered"


def test_a_unanimous_barcode_never_becomes_the_mcn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§13.7: kept because every candidate states it, not a pressing's own."""
    a = replace(
        _release("a0000000-0000-4000-8000-000000000000"), barcode="0082839490627"
    )
    b = replace(
        _release("b0000000-0000-4000-8000-000000000000"), barcode="0082839490627"
    )
    _gathered(monkeypatch, cli.Gathered([a, b], {}, 2, 2, False), [])
    prov: dict[str, str] = {}
    ident = _identify(prov)
    assert ident.meta is not None and ident.meta.barcode == "0082839490627"
    assert prov["barcode_source"] == "unanimous"
    disc = cli.RBIDisc(album="A", artist="B", barcode=ident.meta.barcode)
    cli._finalize_identifiers(prov, disc)
    assert disc.catalog is None and "mcn_source" not in prov


def test_the_real_release_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    """The menu loop itself, not a stub: open row 2 and take it; leave the mark in
    place; answer none of these."""
    a = _release("a0000000-0000-4000-8000-000000000000")
    b = _release("b0000000-0000-4000-8000-000000000000")
    folder = _folder(tagged=None)
    ranked = fm.rank(folder, [a, b])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    # Opening a row fetches its annotation; never from a test.
    monkeypatch.setattr("cdda2img.mb_lookup.fetch_annotation", lambda rid: "")

    def run(*keys: str):
        with patch("cdda2img.metadata_menu._prompt", side_effect=list(keys)):
            return cli._choose_file_release(ranked, folder, interactive=True, tui=False)

    chosen, selection, _ = run("2", "a", "s")
    assert selection == "manual" and chosen.meta.mb_release_id == b.mb_release_id
    chosen, selection, _ = run("s")
    assert selection == "accepted" and chosen.meta.mb_release_id == a.mb_release_id
    assert run("x") == (None, "rejected", ())


# ── kgr's rulings of 2026-11-28 ────────────────────────────────────────────


def test_nothing_named_aborts_unattended(monkeypatch: pytest.MonkeyPatch) -> None:
    """No release and no album/artist tags: --auto writes nothing. Without
    --compilation that is exit 1 (kgr, 2026-11-29: no release, no archive); as a
    compilation, still exit 3 (nothing names it)."""
    from cdda2img.rip_abort import EXIT_FIX_INVOCATION, EXIT_INVESTIGATE, RipAborted

    _wire(monkeypatch, _folder(tagged=None), [0, 1, 2], [])
    assert _no_release({}, evidence=_evidence(None, None)) == EXIT_FIX_INVOCATION
    with pytest.raises(RipAborted) as e:
        _identify({}, evidence=_evidence(None, None), compilation=True)
    abort = e.value
    assert isinstance(abort, RipAborted) and abort.code == EXIT_INVESTIGATE


def test_the_tags_name_the_album_when_no_release_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tags naming the album are not a release: without --compilation the run
    stops (kgr, 2026-11-29); as a compilation they name it."""
    from cdda2img.rip_abort import EXIT_FIX_INVOCATION

    _wire(monkeypatch, _folder(tagged=None), [0, 1, 2], [])
    assert (
        _no_release({}, evidence=_evidence("Obscure", "Nobody")) == EXIT_FIX_INVOCATION
    )
    prov: dict[str, str] = {}
    ident = _identify(prov, evidence=_evidence("Obscure", "Nobody"), compilation=True)
    assert (ident.album, ident.artist) == ("Obscure", "Nobody")
    assert prov["album_source"] == "tags"


def test_interactive_asks_at_the_end_and_searches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire(monkeypatch, _folder(tagged=None), [0, 1, 2], [])
    searched: list[tuple] = []

    def gather(folder, have, pc=(), *, search_only=False, releases=None):
        searched.append((folder.album, folder.artist, search_only))
        found = [_release()] if search_only else []  # only the search finds it
        return cli.Gathered(found, {}, len(found), len(found), False)

    monkeypatch.setattr(cli, "_gather_candidates", gather)
    with patch(
        "cdda2img.metadata_menu._prompt", side_effect=["Night and Day", "Joe Jackson"]
    ):
        prov: dict[str, str] = {}
        ident = _identify(prov, interactive=True, evidence=_evidence(None, None))
    assert searched[-1] == ("Night and Day", "Joe Jackson", True)
    assert ident.meta is not None and ident.meta.mb_release_id == RID
    assert prov["album_source"] == "release"


def test_interactive_keeps_the_users_words_when_nothing_is_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire(monkeypatch, _folder(tagged=None), [0, 1, 2], [])
    with patch("cdda2img.metadata_menu._prompt", side_effect=["Home Tape", "Me"]):
        prov: dict[str, str] = {}
        ident = _identify(
            prov, interactive=True, evidence=_evidence(None, None), compilation=True
        )
    assert (ident.meta, ident.album, ident.artist) == (None, "Home Tape", "Me")
    assert prov["album_source"] == "user"


def test_interactive_without_compilation_searches_then_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user is still asked and the answer searched; nothing found stops the
    run instead of archiving the user's words (kgr, 2026-11-29)."""
    from cdda2img.rip_abort import EXIT_FIX_INVOCATION

    _wire(monkeypatch, _folder(tagged=None), [0, 1, 2], [])
    with patch("cdda2img.metadata_menu._prompt", side_effect=["Home Tape", "Me"]):
        code = _no_release({}, interactive=True, evidence=_evidence(None, None))
    assert code == EXIT_FIX_INVOCATION


def test_a_blank_album_stops_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from cdda2img.rip_abort import RipAborted

    _wire(monkeypatch, _folder(tagged=None), [0, 1, 2], [])
    with (
        patch("cdda2img.metadata_menu._prompt", side_effect=[""]),
        pytest.raises(RipAborted),
    ):
        _identify({}, interactive=True, evidence=_evidence(None, None))


def test_a_tagged_vinyl_release_is_not_a_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """kgr: CD and digital media releases only."""
    tags = {"musicbrainz_albumid": [RID]}
    paths = _stub_tags(monkeypatch, [tags, tags])
    monkeypatch.setattr(
        "cdda2img.mb_lookup.release_media", lambda r: ([_release()], ('12" Vinyl',))
    )
    prov: dict[str, str] = {}
    assert cli._gather_tagged(paths, prov) == ([], {})
    assert prov["file_tag_release_check"] == "not_cd_or_digital"


def test_vinyl_never_enters_the_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    def rel(rid: str, fmt: str) -> dict:
        return {"id": rid, "medium-list": [{"track-count": "3", "format": fmt}]}

    monkeypatch.setattr(
        "cdda2img.acoustid_lookup.releases_for_recording",
        lambda r: [rel("lp", '12" Vinyl'), rel("cd", "CD"), rel("mc", "Cassette")],
    )
    assert cli._release_ids_by_recordings(_folder(tagged=None)) == ["cd"]


def test_a_bare_number_is_a_name_number_not_a_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(metadata, "File", lambda name, easy=True: {})
    files, _ = metadata.read_file_tracks([Path("/u/01.flac")])
    assert (files[0].title, files[0].name_number, files[0].name_title) == (
        None,
        1,
        None,
    )


def _retitled(meta: DiscMeta) -> DiscMeta:
    return replace(
        meta,
        tracks=[replace(t, title=f"Different Song {t.number}") for t in meta.tracks],
    )


def test_every_fingerprint_failing_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """The control for "partial"."""
    monkeypatch.setattr("cdda2img.acoustid_lookup.is_available", lambda: True)
    monkeypatch.setattr("cdda2img.acoustid_lookup.fingerprint_releases", lambda w: None)
    assert cli._fingerprint_files([Path("a"), Path("b")]) == ({}, {}, "down")


def test_a_digital_release_s_barcode_never_becomes_the_mcn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """kgr, 2026-11-28: digital barcodes are PROV-only (Toca wrote 5037300003931
    as the disc's MCN)."""
    digital = replace(_release(), barcode="5037300003931")
    _wire(monkeypatch, _folder(), [0, 1, 2], [digital], {RID: ("Digital Media",)})
    prov: dict[str, str] = {}
    ident = _identify(prov)
    assert prov["barcode_source"] == "digital"
    assert ident.meta is not None
    disc = cli.RBIDisc(album="A", artist="B", barcode=ident.meta.barcode)
    cli._finalize_identifiers(prov, disc)
    assert disc.catalog is None and "mcn_source" not in prov
    assert prov["barcode"] == "5037300003931"  # kept, in PROV


@pytest.mark.parametrize(
    ("prov", "mcn"),
    [
        ({}, None),  # no MCN is ever made from a barcode (kgr, 2026-11-28)
        ({"media_override": "digital_media"}, None),  # rip --digital-media
        ({"mode": "create"}, None),
        ({"mode": "rip"}, None),
    ],
)
def test_mcn_synthesis_and_digital_media(prov: dict, mcn: str | None) -> None:
    disc = cli.RBIDisc(album="A", artist="B", barcode="5037300003931")
    cli._finalize_identifiers(prov, disc)
    assert disc.catalog == mcn


def test_the_file_match_s_release_skips_r3_s_duration_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Toca, live: the original-release lookup's own duration sum refused the
    release the file match had accepted (its runtime class had judged them)."""
    from cdda2img.original_release import _rg_path_reject_reason
    from cdda2img.rbi_format import RBITocEntry

    meta = replace(
        _release(), tracks=[replace(t, duration_ms=200_000) for t in _release().tracks]
    )
    disc = cli.RBIDisc(album="A", artist="B", mb_release_id=RID)
    disc.tracks = [
        RBITocEntry(
            track_number=k,
            title=t,
            performer="B",
            start_frame=0,
            duration_frames=18_000,
        )
        for k, t in enumerate(TITLES, start=1)
    ]
    assert _rg_path_reject_reason(disc, meta) == "durations"  # the control
    assert _rg_path_reject_reason(disc, meta, runtimes_judged=True) is None


def test_gathering_keeps_the_whole_set_over_compilations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release is a candidate only when ALL its tracks fit in the input: a
    20-track compilation holding a sampled song fits 57 files too, but the
    3-CD set (57) is the closest fit and comes first; a 4-CD box never fits."""

    def rel(rid: str, *counts: int) -> dict:
        return {
            "id": rid,
            "release-group": {"id": "g"},
            "medium-list": [{"track-count": str(c), "format": "CD"} for c in counts],
        }

    monkeypatch.setattr(
        "cdda2img.acoustid_lookup.releases_for_recording",
        lambda r: [rel("comp", 20), rel("set", 20, 18, 19), rel("box", 20, 20, 20, 20)],
    )
    files = tuple(
        fm.FileTrack(position=i, name=f"{i}.ogg", tag_recording=_rec(i + 1))
        for i in range(57)
    )
    assert cli._release_ids_by_recordings(fm.FolderEvidence(files)) == ["set", "comp"]


@pytest.mark.parametrize(
    ("album", "name"),
    [
        (
            "The Best of David Bowie 1969/1974",
            "The Best of David Bowie 1969-1974_disc1.rbi",
        ),
        ("AC\\DC", "AC-DC_disc1.rbi"),
        ("..", "untitled_disc1.rbi"),
        ("", "untitled_disc1.rbi"),
    ],
)
def test_an_album_title_names_one_file(
    album: str, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kgr, 2026-11-28: "1969/1974" made the output a file in a directory that did
    not exist, and the finished container could not be written."""
    monkeypatch.chdir(tmp_path)
    out = cli._resolve_output_path(None, album, "_disc1")
    assert out == Path(name) and out.parent == Path()
    assert cli._resolve_output_path(tmp_path, album, "_disc1") == tmp_path / name


# ── one album per input, and a release in subfolders (§14.13, 2026-11-28) ─────────


def _abort(exc: pytest.ExceptionInfo) -> cli.RipAborted:
    assert isinstance(exc.value, cli.RipAborted)
    return exc.value


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


def test_a_release_in_subfolders_is_read_whole(tmp_path: Path) -> None:
    for d in ("Disc 1", "Disc 2"):
        _touch(tmp_path / d / "01.flac")
    _touch(tmp_path / "cover.jpg")
    _touch(tmp_path / "Disc 1" / "Scans" / "back.jpg")  # two levels: allowed
    _touch(tmp_path / ".hidden" / "x.flac")
    _touch(tmp_path / "Disc 2" / ".DS_Store")
    got = [p.relative_to(tmp_path).as_posix() for p in cli._input_files(tmp_path)]
    assert got == [
        "Disc 1/01.flac",
        "Disc 1/Scans/back.jpg",
        "Disc 2/01.flac",
        "cover.jpg",
    ]


def test_folders_nested_too_deeply_abort(tmp_path: Path) -> None:
    _touch(tmp_path / "a" / "b" / "c" / "01.flac")
    with pytest.raises(cli.RipAborted) as exc:
        cli._input_files(tmp_path)
    assert _abort(exc).reason == "the input's folders are nested too deeply"
    assert _abort(exc).code == cli.EXIT_FIX_INVOCATION


def test_a_linked_folder_aborts_and_a_linked_file_is_read_once(tmp_path: Path) -> None:
    real = _touch(tmp_path / "Disc 1" / "01.flac")
    (tmp_path / "Disc 1" / "link.flac").symlink_to(real)
    assert len(cli._input_files(tmp_path)) == 1  # the link is the same file
    (tmp_path / "Disc 2").symlink_to(tmp_path / "Disc 1")
    with pytest.raises(cli.RipAborted) as exc:
        cli._input_files(tmp_path)
    assert _abort(exc).reason == "the input holds a folder that is a symbolic link"


@pytest.mark.parametrize(
    ("cap", "make", "reason"),
    [
        (
            "_INPUT_MAX_FILES",
            lambda d: [_touch(d / f"{k}.flac") for k in range(4)],
            "files",
        ),
        (
            "_INPUT_MAX_DIRS",
            lambda d: [(d / f"d{k}").mkdir() for k in range(4)],
            "folders",
        ),
    ],
)
def test_an_input_past_a_cap_aborts_before_any_file_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap, make, reason
) -> None:
    monkeypatch.setattr(cli, cap, 3)
    make(tmp_path)
    with pytest.raises(cli.RipAborted) as exc:
        cli._input_files(tmp_path)
    assert _abort(exc).reason == f"the input holds too many {reason} for one release"


def test_two_release_groups_in_the_tags_abort_before_fingerprinting() -> None:
    def tag(name: str, group: str | None) -> metadata.FileTags:
        return metadata.FileTags(Path(name), None, None, None, release_group_id=group)

    cli._require_one_group_tagged([tag("a", "g1"), tag("b", "g1"), tag("c", None)])
    with pytest.raises(cli.RipAborted) as exc:
        cli._require_one_group_tagged([tag("a", "g1"), tag("b", "g2")])
    assert _abort(exc).reason == "the input holds more than one album"


def _excluding(names: tuple[str, ...]) -> fm.Classified:
    best = fm.classify(_folder(), _release())
    assert best is not None
    return replace(best, excluded=names)


def test_a_left_out_file_of_another_album_is_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cupid and Psyche beside The Platinum Collection: the Scritti files'
    recordings are on no release of the Bowie group. A bonus track whose
    recording is on another edition of the album is not counted (control)."""
    folder = fm.FolderEvidence((
        fm.FileTrack(0, "bowie.ogg", tag_recording=_rec(1)),
        fm.FileTrack(1, "scritti.flac", fp_recordings=frozenset({"s"}), fp_best="s"),
        fm.FileTrack(2, "bonus.flac", fp_recordings=frozenset({"b"}), fp_best="b"),
        fm.FileTrack(3, "unknown.flac"),
    ))
    releases = {
        "s": [acoustid_lookup.ReleaseHint("cp", "scritti-rg", "GB", 13, ("CD",))],
        "b": [acoustid_lookup.ReleaseHint("dlx", RG, "GB", 25, ("CD",))],
    }
    monkeypatch.setattr(
        "cdda2img.acoustid_lookup.releases_for_recording",
        lambda r: pytest.fail(f"browsed {r}"),
    )
    best = _excluding(("scritti.flac", "bonus.flac", "unknown.flac"))
    assert cli._other_album_files(best, folder, releases, RG) == ["scritti.flac"]
    # Not the input's album: nothing is judged against it (the Best of Bowie
    # case, 2026-11-28: Platinum tracks looked like another album's).
    assert cli._other_album_files(best, folder, releases, "other-rg") == []


def _evidence_with(groups: list[set[str]], titles: dict[str, str] | None = None):
    files = tuple(fm.FileTrack(p, f"{p:02d}.flac") for p in range(len(groups)))
    return cli.InputEvidence(
        {}, "OK", None, None, fm.FolderEvidence(files), list(range(len(groups))),
        {}, tuple(frozenset(g) for g in groups), titles or {},
    )  # fmt: skip


def test_two_albums_by_release_group_abort_before_any_request() -> None:
    """Cupid and Psyche beside The Platinum Collection's disc 1, untagged
    Scritti files: 20 on the Bowie group, 13 on no release of it and all on
    Scritti's own."""
    groups = [{"plat", "best"}] * 20 + [{"cupid"}] * 13
    ev = _evidence_with(groups, {"plat": "The Platinum Collection", "cupid": "Cupid"})
    with pytest.raises(cli.RipAborted) as exc:
        cli._require_one_album_by_groups(ev)
    said = " ".join(_abort(exc).details)
    assert _abort(exc).reason == "the input holds more than one album"
    assert "13 are not, and 13 of those are on Cupid (cupid)" in said


def test_a_tie_goes_to_the_group_the_tags_name() -> None:
    groups = (frozenset({"best", "plat"}),) * 20
    assert cli._album_group(groups) == "plat"  # control: the ids decide alone
    assert cli._album_group(groups, {"best": 20}) == "best"


@pytest.mark.parametrize(
    "groups",
    [
        [{"plat"}] * 20 + [{"cupid"}],  # one stray: left to the file match (A.2)
        [{"plat"}] * 20 + [{"x"}, {"y"}],  # two strays with nothing in common
        [{"plat"}] * 20 + [set(), set()],  # files nothing is known about
    ],
)
def test_no_second_album_is_claimed_without_two_files_of_it(groups) -> None:
    cli._require_one_album_by_groups(_evidence_with(groups))


def test_another_album_aborts_before_any_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = _folder()
    ranked = fm.rank(folder, [_release()])
    monkeypatch.setattr(cli, "_other_album_files", lambda *a: ["scritti.flac"])
    monkeypatch.setattr(
        cli, "_choose_file_release", lambda *a, **k: pytest.fail("a choice was offered")
    )
    prov: dict[str, str] = {}
    with pytest.raises(cli.RipAborted) as exc:
        cli._settle_files(
            ranked, folder, [0, 1, 2], {}, prov,
            incomplete=False, interactive=True, tui=False,
        )  # fmt: skip
    assert _abort(exc).reason == "the input holds more than one album"
    assert prov["file_match_other_album"] == "scritti.flac"


def test_releases_some_files_name_are_fetched_as_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audit F11: kgr's David Bowie Test named de5a11c6 on 57 of 70 files, and it
    was never compared. The most named come first, at most three, CD/digital only."""
    fetched: list[str] = []

    def media(rid: str):
        fetched.append(rid)
        fmt = ("Vinyl",) if rid == "lp" else ("CD",)
        return [replace(_release(rid))], fmt

    monkeypatch.setattr("cdda2img.mb_lookup.release_media", media)
    prov: dict[str, str] = {}
    metas, formats = cli._gather_named(("plat", "lp", "best", "fourth"), prov)
    assert fetched == ["plat", "lp", "best"]  # the cap
    assert [m.mb_release_id for m in metas] == ["plat", "best"]  # vinyl dropped
    assert set(formats) == {"plat", "best"}
    assert prov["file_tag_release_named"] == "plat,best"


# ── the cap ranks by every file, and only a possible tier A leaves it open (F12) ──


def _hints_for(*rids: str) -> list[acoustid_lookup.ReleaseHint]:
    return [acoustid_lookup.ReleaseHint(r, "rg", "GB", 3, ("CD",)) for r in rids]


def test_files_held_counts_each_release_s_files() -> None:
    folder = _folder(tagged=None)  # three files, recordings _rec(1.._3)
    releases = {
        _rec(1): _hints_for("album", "single"),
        _rec(2): _hints_for("album"),
        _rec(3): _hints_for("album", "other"),
    }
    held, known = cli._files_held(folder, releases)
    assert held == {"album": 3, "single": 1, "other": 1}
    assert known == 3


def test_the_pool_ranks_the_release_holding_most_files_first() -> None:
    pool = {
        "single": {"rg": "g", "country": "GB", "fit": 3, "hits": 2, "held": 1},
        "album": {"rg": "g", "country": "US", "fit": 3, "hits": 1, "held": 3},
    }
    assert cli._order_pool(pool, ["GB"]) == ["album", "single"]


@pytest.mark.parametrize(
    ("g", "incomplete"),
    [
        (cli.Gathered([], {}, 30, 25, False, 0), False),  # capped, none could be A
        (cli.Gathered([], {}, 30, 25, False, 1), True),  # one uncompared could be
        (cli.Gathered([], {}, 30, 25, False, None), True),  # unknown: old rule
        (cli.Gathered([], {}, 25, 25, False, None), False),
        (cli.Gathered([], {}, 30, 25, True, 0), True),  # an unanswered request
    ],
)
def test_incompleteness_is_a_possible_tier_a_left_out(g, incomplete) -> None:
    assert g.incomplete is incomplete


def test_a_capped_set_with_no_possible_tier_a_left_is_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Untagged Nevermind, 2026-11-28: 30 found, 25 compared, so the album only.
    With every file's AcoustID lists, the five left out could not hold all files."""
    monkeypatch.setattr(cli, "_FILE_MATCH_MAX_FETCH", 2)
    folder = _folder(tagged=None)
    full = _hints_for("album", "deluxe")
    releases = {
        _rec(1): full + _hints_for("single"),
        _rec(2): list(full),
        _rec(3): list(full),
    }
    monkeypatch.setattr(
        "cdda2img.mb_lookup.release_media", lambda rid: ([_release(rid)], ("CD",))
    )
    g = cli._gather_candidates(folder, set(), releases=releases)
    assert (g.found, g.fetched, g.open_left) == (3, 2, 0)
    assert not g.incomplete
    # Control: an uncompared release holding every file leaves it open.
    monkeypatch.setattr(cli, "_FILE_MATCH_MAX_FETCH", 1)
    g = cli._gather_candidates(folder, set(), releases=releases)
    assert g.open_left == 1 and g.incomplete
