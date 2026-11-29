"""``create --compilation`` (kgr, 2026-11-29).

The files are batched by ``--strategy``; each batch is then checked against
MusicBrainz. "If it matches a release then use it (using the same path we
currently use for disambiguation, in both auto and manual), but if not then ...
ask the user to input a custom name for the compilation." A match is exactly one
medium of a release: every track, nothing else, in the batch's order. Under
``--auto`` an unmatched batch cannot be named: it is not written, the matched ones
are, and the run exits 3.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from cdda2img import cdda2img as cli
from cdda2img import file_match as fm
from cdda2img.lookup_result import DiscMeta, TrackMeta
from cdda2img.rbi_format import RBIDisc, RBITocEntry
from cdda2img.rip_abort import EXIT_INVESTIGATE, EXIT_RETRY_LATER, RipAborted

RID = "e7ec55d9-cf2c-3d46-925f-a0bad61e8a06"
TITLES = ["Another World", "Chinatown", "T.V. Age", "Target", "Steppin' Out"]


def _rec(i: int) -> str:
    return f"00000000-0000-4000-8000-{i:012d}"


def _folder(songs: list[int]) -> fm.FolderEvidence:
    """A batch holding the songs *songs* (1-based), in that order."""
    return fm.FolderEvidence(
        tuple(
            fm.FileTrack(
                position=k,
                name=f"{s:02d}.flac",
                title=TITLES[s - 1],
                duration_ms=240_000,
                tag_recording=_rec(s),
            )
            for k, s in enumerate(songs)
        ),
        order_known=True,
    )


def _medium(songs: list[int], *, disc: int = 1, total: int = 1) -> DiscMeta:
    return DiscMeta(
        album="Night and Day",
        artist="Joe Jackson",
        mb_release_id=RID,
        disc_number=disc,
        disc_total=total,
        tracks=[
            TrackMeta(number=k, title=TITLES[s - 1], recording_id=_rec(s))
            for k, s in enumerate(songs, start=1)
        ],
    )


# ---- what counts as a release's disc (file_match.rank_media) --------------------


def test_one_whole_medium_in_order_is_the_release() -> None:
    ranked = fm.rank_media(_folder([1, 2, 3]), [_medium([1, 2, 3])])
    (c,) = ranked.candidates
    assert c.tier == "A" and c.media == (c.meta,) and c.split == (3,)


def test_the_same_files_reordered_are_not() -> None:
    # best's bin-packing reorders: the release is not this disc.
    assert fm.rank_media(_folder([2, 1, 3]), [_medium([1, 2, 3])]).candidates == []


def test_part_of_a_medium_is_not() -> None:
    # fcfs's first ten of thirty: the medium lists tracks the batch lacks.
    ranked = fm.rank_media(_folder([1, 2]), [_medium([1, 2, 3])])
    assert ranked.candidates == [] and ranked.rejected == 1


def test_a_batch_with_an_extra_file_is_not() -> None:
    assert fm.rank_media(_folder([1, 2, 3, 4]), [_medium([1, 2, 3])]).candidates == []


def test_one_medium_of_a_multi_disc_release_is() -> None:
    # The whole-input rule (§14.11, file_match.rank) would want every disc.
    d1, d2 = _medium([1, 2, 3], disc=1, total=2), _medium([4, 5], disc=2, total=2)
    (c,) = fm.rank_media(_folder([4, 5]), [d1, d2]).candidates
    assert c.meta is d2
    # Control: the whole-input rule still refuses half a release.
    assert fm.rank(_folder([4, 5]), [d1, d2]).candidates == []


# ---- the plans -------------------------------------------------------------------


def _evidence(paths: list[Path]) -> cli.InputEvidence:
    files = tuple(fm.FileTrack(p, f.name) for p, f in enumerate(paths))
    return cli.InputEvidence(
        {}, "OK", None, None, fm.FolderEvidence(files), list(range(len(paths)))
    )


def _plans(monkeypatch, outcome: dict[int, DiscMeta | None], *, interactive: bool):
    """Two batches; batch k is matched to outcome[k] (None: no release)."""
    paths = [Path(f"/m/{i:02d}.flac") for i in range(1, 5)]
    monkeypatch.setattr(
        cli,
        "select_batches",
        lambda files, s, capacity_minutes, **_k: [list(files[:2]), list(files[2:])],
    )
    monkeypatch.setattr(
        cli, "_check_batch_limits", lambda b, capacity_minutes, **_k: None
    )
    calls = iter([1, 2])

    def identify(batch, by_path, evidence, prov, **_k):
        k = next(calls)
        meta = outcome[k]
        if meta is None:
            return None
        return cli.FileIdentity(meta, [0, 1], discs=(((0, 1), meta),))

    monkeypatch.setattr(cli, "_identify_batch", identify)
    shared: dict[str, str] = {"input_layout": "flat"}
    return cli._compilation_plans(
        paths,
        _evidence(paths),
        "aatc",
        80,
        shared,
        interactive=interactive,
        tui=False,
        preferred_country=(),
    )


def test_a_matched_batch_is_its_release_disc_and_the_rest_is_named(
    monkeypatch,
) -> None:
    disc2 = _medium([4, 5], disc=2, total=3)
    with patch("cdda2img.metadata_menu._prompt", side_effect=["My Mix", ""]):
        plans, skipped = _plans(monkeypatch, {1: disc2, 2: None}, interactive=True)
    assert skipped == []
    matched, own = plans
    assert (matched.meta, matched.number, matched.total) == (disc2, 2, 3)
    assert not matched.compilation and "compilation" not in matched.provenance
    assert matched.provenance["disc_layout"] == "strategy:aatc"
    assert own.compilation and (own.number, own.total) == (1, 1)
    assert (own.ident.album, own.ident.artist) == ("My Mix", "Various Artists")
    assert own.provenance["compilation"] == "yes"
    assert own.provenance["album_source"] == "user"
    assert own.provenance["compilation_batch"] == "2/2"


def test_unattended_the_unmatched_batch_is_skipped(monkeypatch) -> None:
    disc1 = _medium([1, 2])
    plans, skipped = _plans(monkeypatch, {1: disc1, 2: None}, interactive=False)
    assert [p.meta for p in plans] == [disc1]
    assert [[f.name for f in b] for b in skipped] == [["03.flac", "04.flac"]]


def test_a_blank_name_stops_the_run(monkeypatch) -> None:
    with (
        patch("cdda2img.metadata_menu._prompt", side_effect=["", ""]),
        pytest.raises(RipAborted),
    ):
        _plans(monkeypatch, {1: None, 2: None}, interactive=True)


def test_unattended_writes_the_matched_discs_then_exits_3(
    monkeypatch, tmp_path
) -> None:
    for n in ("01.flac", "02.flac"):
        (tmp_path / n).write_bytes(b"x")
    disc1 = _medium([1])
    plan = cli.DiscPlan(
        [tmp_path / "01.flac"], disc1, cli.FileIdentity(disc1, [0]), {}, 1, 1
    )
    written: list = []
    monkeypatch.setattr(cli, "get_audio_duration_minutes", lambda f: 4.0)
    monkeypatch.setattr(
        cli, "_input_evidence", lambda f, **_k: _evidence([tmp_path / "01.flac"])
    )
    monkeypatch.setattr(
        cli, "_compilation_plans", lambda *a, **k: ([plan], [[tmp_path / "02.flac"]])
    )
    monkeypatch.setattr(cli, "_create_one_disc", lambda p, **_k: written.append(p))
    with pytest.raises(RipAborted) as e:
        cli.create_image(tmp_path, compilation=True, auto=True)
    abort = e.value
    assert isinstance(abort, RipAborted) and abort.code == EXIT_INVESTIGATE
    assert written == [plan]  # the matched disc was written first


def test_an_unanswered_check_is_not_a_compilation(monkeypatch) -> None:
    """MusicBrainz busy must not turn a real release into a user creation."""
    paths = [Path("/m/01.flac")]
    evidence = _evidence(paths)
    monkeypatch.setattr(cli, "_gather_tagged", lambda b, p: ([], {}))
    monkeypatch.setattr(
        cli, "_gather_candidates", lambda *a, **k: cli.Gathered([], {}, 0, 0, True)
    )
    monkeypatch.setattr(cli, "_batch_folder", lambda b, by, ev: _folder([1]))
    with pytest.raises(RipAborted) as e:
        cli._identify_batch(
            paths,
            {},
            evidence,
            {},
            interactive=False,
            tui=False,
            preferred_country=(),
        )
    abort = e.value
    assert isinstance(abort, RipAborted) and abort.code == EXIT_RETRY_LATER


def test_a_batch_folder_is_the_batch_in_its_own_order(monkeypatch) -> None:
    from cdda2img import metadata

    paths = [Path(f"/m/{i:02d}.flac") for i in (1, 2, 3)]
    tracks = {p: fm.FileTrack(i, p.name) for i, p in enumerate(paths)}
    whole = fm.FolderEvidence(tuple(tracks.values()), order_known=False)
    ev = cli.InputEvidence({}, "OK", None, None, whole, [0, 1, 2])
    monkeypatch.setattr(
        metadata, "read_file_tracks", lambda b: ([], metadata.AlbumTags())
    )
    monkeypatch.setattr(
        metadata,
        "read_file_tag_release",
        lambda b: metadata.FileTagRelease(None, "none", None),
    )
    folder = cli._batch_folder([paths[2], paths[0]], tracks, ev)
    assert [(f.position, f.name) for f in folder.files] == [
        (0, "03.flac"),
        (1, "01.flac"),
    ]
    # The strategy defined this order, so it is known (an untagged input's whole
    # order is not, and would keep every batch out of tier A).
    assert folder.order_known


# ---- a compilation disc's own metadata ------------------------------------------


def test_compilation_tracks_take_their_files_tags(monkeypatch) -> None:
    from cdda2img import metadata

    tags = [
        metadata.FileTags(Path("a"), "Song A", 1, None, artist="Artist A"),
        metadata.FileTags(Path("b"), None, 2, None),
    ]
    monkeypatch.setattr(metadata, "read_file_tracks", lambda b: (tags, None))
    disc = RBIDisc(
        album="My Mix",
        artist="Various Artists",
        tracks=[
            RBITocEntry(1, "a stem", "Various Artists", 0, 75),
            RBITocEntry(2, "b stem", "Various Artists", 75, 75),
        ],
    )
    cli._compilation_tracks(disc, [Path("a"), Path("b")])
    assert [(t.title, t.performer) for t in disc.tracks] == [
        ("Song A", "Artist A"),
        ("b stem", "Various Artists"),
    ]


def test_the_menu_offers_nothing_that_claims_a_release(capsys) -> None:
    from cdda2img.menu_state import MainScreen, MenuController, Stay

    ctl = MenuController(RBIDisc(album="My Mix", artist="VA"), compilation=True)
    MainScreen().render(ctl)
    shown = capsys.readouterr().out
    for key in ("[f]", "[r]", "[d]", "[s]"):
        assert key not in shown
    assert "[e]" in shown and "[a]" in shown
    with patch("cdda2img.metadata_menu._prompt", return_value="f"):
        assert isinstance(MainScreen().handle_input(ctl), Stay)
    assert "claims no release" in ctl.banner


# ---- a compilation keeps its tracks' ISRCs (kgr, 2026-11-29) ---------------------


def test_a_recording_is_taken_only_without_doubt() -> None:
    assert cli._one_recording(fm.FileTrack(0, "a", tag_recording="r1")) == "r1"
    assert (
        cli._one_recording(fm.FileTrack(0, "a", fp_recordings=frozenset({"r2"})))
        == "r2"
    )
    two = fm.FileTrack(0, "a", fp_recordings=frozenset({"r2", "r3"}))
    assert cli._one_recording(two) is None


def test_compilation_isrcs_are_the_recordings_and_never_burned_in(
    monkeypatch,
) -> None:
    from cdda2img import mb_lookup

    codes = {"r1": ("USAAA0000001", "GBBBB0000009"), "r2": ()}
    monkeypatch.setattr(mb_lookup, "recording_isrcs", lambda r: codes.get(r))
    disc = RBIDisc(
        album="My Mix",
        artist="VA",
        tracks=[
            RBITocEntry(1, "a", "VA", 0, 75, isrc_burned_in=True),
            RBITocEntry(2, "b", "VA", 75, 75),
            RBITocEntry(3, "c", "VA", 150, 75),
        ],
    )
    prov: dict[str, str] = {}
    cli._compilation_isrcs(disc, ["r1", "r2", None], prov)
    # Alphabetically first of track 1's two codes; none held for 2; 3 unknown.
    assert [t.isrc for t in disc.tracks] == ["GBBBB0000009", None, None]
    assert not any(t.isrc_burned_in for t in disc.tracks)
    assert prov["compilation_isrcs"] == "1/3"


def test_recording_isrcs_parses_and_validates(monkeypatch) -> None:
    from cdda2img import mb_lookup

    monkeypatch.setattr(mb_lookup, "_setup_useragent", lambda: None)
    monkeypatch.setattr(
        mb_lookup.musicbrainzngs,
        "get_recording_by_id",
        lambda rid, includes: {
            "recording": {"isrc-list": ["USAAA0000001", "not-an-isrc"]}
        },
    )
    assert mb_lookup.recording_isrcs("r1") == ("USAAA0000001",)


# ---- review fixes ---------------------------------------------------------------


def _plan(number: int, total: int, *, compilation: bool = False) -> cli.DiscPlan:
    return cli.DiscPlan(
        [], None, cli.FileIdentity(None, []), {}, number, total, compilation
    )


def test_an_explicit_output_file_never_repeats_a_name(tmp_path) -> None:
    # A one-disc release matched beside a one-disc compilation: both number 1/1,
    # so their own numbers would give mix.rbi twice and one would overwrite.
    plans = [_plan(1, 1), _plan(1, 1, compilation=True)]
    assert cli._disc_suffixes(plans, tmp_path / "mix.rbi") == ["_disc1", "_disc2"]
    # Derived names are made unique on disk; a release's discs keep their numbers.
    assert cli._disc_suffixes(plans, None) == ["", ""]
    assert cli._disc_suffixes([_plan(2, 3)], tmp_path / "x.rbi") == ["_disc2"]
    assert cli._disc_suffixes([_plan(1, 1)], tmp_path / "x.rbi") == [""]


def test_a_title_comes_from_the_one_fingerprint_match(monkeypatch) -> None:
    from cdda2img import metadata

    tags = [metadata.FileTags(Path("a"), None, 1, None)]
    monkeypatch.setattr(metadata, "read_file_tracks", lambda b: (tags, None))
    disc = RBIDisc(
        album="M", artist="VA", tracks=[RBITocEntry(1, "01 track", "VA", 0, 75)]
    )
    cli._compilation_tracks(disc, [Path("a")], ["Another World"])
    assert disc.tracks[0].title == "Another World"
    one = fm.FileTrack(0, "a", fp_recordings=frozenset({"r"}), fp_titles=("T",))
    two = fm.FileTrack(
        0, "a", fp_recordings=frozenset({"r", "s"}), fp_titles=("T", "U")
    )
    assert (cli._one_fp_title(one), cli._one_fp_title(two)) == ("T", None)


def test_an_unanswered_isrc_lookup_is_not_none_held(monkeypatch) -> None:
    from cdda2img import mb_lookup

    monkeypatch.setattr(mb_lookup, "recording_isrcs", lambda r: None)
    disc = RBIDisc(album="M", artist="VA", tracks=[RBITocEntry(1, "a", "VA", 0, 75)])
    prov: dict[str, str] = {}
    cli._compilation_isrcs(disc, ["r1"], prov)
    assert prov["compilation_isrcs"] == "0/1,unanswered:1"


@pytest.mark.parametrize(
    ("auto", "says"), [(True, "--auto cannot name"), (False, "named at a terminal")]
)
def test_the_skip_message_names_its_cause(auto: bool, says: str) -> None:
    abort = cli._compilation_not_named([[Path("a.flac")]], {}, auto=auto)
    assert any(says in d for d in abort.details)
