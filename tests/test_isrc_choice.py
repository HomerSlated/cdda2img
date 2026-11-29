"""The ISRC chooser (kgr, 2026-11-29), on four real releases' ISRC lists.

The lists are what MusicBrainz returned on 2026-11-29 for the releases of four
containers in this tree (one entry per track, every valid ISRC the recording
holds, in MusicBrainz's own alphabetical order). Only identifiers, no audio.
"""

from __future__ import annotations

from cdda2img.isrc_choice import choose

# The Platinum Collection (de5a11c6), disc 1.
PLATINUM = {
    1: "USJT10300120 USJT10500001 USJT10700275 USJT11300009 USJT19900050 USJT19900060",
    2: "USJT10500002 USJT10500064 USJT10900021 USJT11500032 USJT11500173 USJT19900001",
    3: "USJT10200022 USJT10300104 USJT10500003 USJT11200004 USJT19900055",
    4: "USJT10200027 USJT10300109 USJT10500004 USJT10700128 USJT11200009 USJT19900060",
    5: "USJT10500005",
    6: "GBAYE9701643 USJT10500006 USJT10700231 USJT11400007 USJT11600006 "
    "USJT11600017 USJT19900087",
    7: "USJT10300119 USJT10500007 USJT11300008 USJT19900049",
    8: "SUJT10200028 USJT10200028 USJT10300110 USJT10500008 USJT10700200 "
    "USJT11200010 USJT19900061",
    9: "GBAYE7100001 USJT10500009 USJT11400003 USJT11500129 USJT11500140 USJT19900028",
    10: "USJT10200008 USJT10500010 USJT11500308 USJT12300019 USJT12300058",
    11: "USJT10300114 USJT10300145 USJT10500011 USJT10700140 USJT11300003 USJT19900044",
    12: "USJT10500012 USJT11300026 USJT11600002 USJT11600013 USJT19900083",
    13: "USJT10500013 USJT11400002 USJT11500128 USJT11500139 USJT19900027",
    14: "USJT10500014 USJT11300014 USJT11500225 USJT19900075",
    15: "USJT10500015",
    16: "USJT10500016 USJT10700254 USJT11400004 USJT11500131 USJT11500142 USJT19900030",
    17: "USJT10300113 USJT10500017 USJT11300002 USJT19900043",
    18: "USJT10500018 USJT11400001 USJT11500099 USJT19900021",
    19: "USJT10200029 USJT10300111 USJT10500019 USJT11200011 USJT19900062",
    20: "USJT10200048 USJT10300140 USJT10500020",
}

# Eliminator (c61d084c).
ELIMINATOR = {
    1: "USRHD0709703 USWB10301934 USWB10702680 USWB11202723 USWB11300067 "
    "USWB11301286 USWB11901051 USWB19902780",
    2: "USWB10301935 USWB10702681 USWB11301287 USWB11901056 USWB19902789",
    3: "USWB10106383 USWB10301937 USWB10702682 USWB11301288 USWB11301406 "
    "USWB11901050 USWB19902781",
    4: "USWB10702683 USWB11301289 USWB19903165",
    5: "USWB10301939 USWB10702684 USWB11301290",
    6: "USWB10301938 USWB10702685 USWB10702822 USWB10904535 USWB11901055 USWB19903167",
    7: "USWB10702686 USWB11301292",
    8: "USWB10301936 USWB10702687 USWB11301293 USWB11901091",
    9: "USWB10301940 USWB10702688 USWB11301294",
    10: "USWB10301941 USWB10702689 USWB11301295 USWB19903171",
    11: "USWB10702690 USWB11301296",
}

# Tracy Chapman (b63ffa5b).
TRACY = {
    1: "USEE10100547 USRH11508096",
    2: "USEE10180719 USRH11508087",
    3: "USEE10100548",
    4: "USEE10100549",
    5: "USEE10180931 USRH11508082",
    6: "USEE10100550",
    7: "USEE10100551",
    8: "USEE10100552",
    9: "USEE10100553",
    10: "USEE10100554",
    11: "USEE10100555",
}

# Gold: Greatest Hits (159d12a8).
GOLD = {
    1: "SEA017600030 SEAYD7601020 SEUV71000390 USAT20302166 USAT20903514",
    2: "SEA017600010 SEAYD7601050",
    3: "SEA017700010 SEAYD7702020 SEAYD7704020 SEAYD7890001 SEAYD8603020 USAT20612675",
    4: "SEAYD7501010 SEAYD7590001",
    5: "SEAYD8001090",
    6: "SEAYD8001010",
    7: "SEAYD7901030",
    8: "SEAYD8001020",
    9: "SEA017600020 SEAYD7601060",
    10: "SEAYD7501040 SEAYD7515070 SEUV71000403 USAT20612056",
    11: "SEA017900030 SEAYD7901080 SEUV71000394",
    12: "SEAYD7503010 SEAYD7602070 SEAYD7602071",
    13: "SEAYD7901020 SEUM70500201",
    14: "SEA017900040 SEAYD7901120",
    15: "SEA017900020 SEAYD7901060",
    16: "SEAYD8102060 SEAYD8190001",
    17: "SEA017700040 SEAYD7702040",
    18: "SEA017700050 SEAYD7702070 SEAYD7702080",
    19: "SEA017400010 SEAYD7415010 SEAYD8603110",
}


def _lists(release: dict[int, str]) -> dict[int, list[str]]:
    return {n: codes.split() for n, codes in release.items()}


def test_platinum_lines_up_the_2005_run_on_every_track() -> None:
    got = choose(_lists(PLATINUM))
    assert got.isrcs == {n: f"USJT10500{n:03d}" for n in range(1, 21)}
    assert got.how == "run:USJT105 20/20"


def test_alphabetical_first_is_what_it_replaces() -> None:
    # The control: the first of each list lands in the run on 8 tracks of 20,
    # and on track 8 writes SU (the old Soviet Union code), a typo of US.
    first = {n: codes[0] for n, codes in _lists(PLATINUM).items()}
    assert sum(first[n] == f"USJT10500{n:03d}" for n in first) == 8
    assert first[8] == "SUJT10200028"


def test_eliminator_lines_up_the_2007_run() -> None:
    got = choose(_lists(ELIMINATOR))
    assert got.isrcs == {n: f"USWB1070{2679 + n}" for n in range(1, 12)}
    assert got.how == "run:USWB107 11/11"


def test_tracy_keeps_the_stem_where_the_run_has_no_member() -> None:
    got = choose(_lists(TRACY))
    assert got.how == "run:USEE101 9/11"
    assert got.isrcs[1] == "USEE10100547"
    assert got.isrcs[11] == "USEE10100555"
    # Tracks 2 and 5 are skipped by the label's numbering; the run's stem still
    # decides between their recordings' codes.
    assert got.isrcs[2] == "USEE10180719"
    assert got.isrcs[5] == "USEE10180931"


def test_gold_has_no_run_and_takes_the_registrant_on_every_track() -> None:
    got = choose(_lists(GOLD))
    assert got.how == "registrant:SEAYD 19/19"
    assert all(code.startswith("SEAYD") for code in got.isrcs.values())
    assert got.isrcs[3] == "SEAYD7702020"  # first of four SEAYD codes


def test_a_burned_in_isrc_is_kept_and_the_rest_follow_the_run() -> None:
    got = choose(_lists(PLATINUM), anchors={1: "USJT19900050"})
    assert got.isrcs[1] == "USJT19900050"
    assert all(got.isrcs[n] == f"USJT10500{n:03d}" for n in range(2, 21))


def test_a_burned_in_isrc_outside_musicbrainz_is_still_kept() -> None:
    got = choose(_lists(TRACY), anchors={3: "GBXXX9900001"})
    assert got.isrcs[3] == "GBXXX9900001"


def test_no_pattern_falls_back_to_the_first() -> None:
    got = choose({
        1: ["AAAAA0000001", "BBBBB0000009"],
        2: ["CCCCC0000005", "DDDDD0000003"],
    })
    assert got.how == "first"
    assert got.isrcs == {1: "AAAAA0000001", 2: "CCCCC0000005"}


def test_one_candidate_each_is_unique() -> None:
    assert choose({1: ["USEE10100548"], 2: []}).how == "unique"
    assert choose({}).isrcs == {}


def test_kgrs_example_two_odd_tracks_rejoin_the_run() -> None:
    # Tracks 4 and 8 also carry SEAYD codes, which sort first and used to win.
    release = {n: [f"GBAAA{n:07d}"] for n in range(1, 10)}
    release[4] = ["GBAAA0000004", "SEAYD7601020"]
    release[8] = ["GBAAA0000008", "SEAYD7601024"]
    got = choose(release)
    assert got.isrcs == {n: f"GBAAA{n:07d}" for n in range(1, 10)}
    assert got.how == "run:GBAAA00 9/9"


def test_the_release_parser_writes_the_chosen_isrc() -> None:
    from cdda2img import mb_lookup

    tracks = [
        {
            "number": str(n),
            "position": str(n),
            "recording": {"title": f"t{n}", "isrc-list": codes.split()},
        }
        for n, codes in ELIMINATOR.items()
    ]
    release = {
        "title": "Eliminator",
        "medium-list": [{"position": "1", "track-list": tracks}],
    }
    meta = mb_lookup._parse_release(release)
    assert [t.isrc for t in meta.tracks] == [
        f"USWB1070{2679 + n}" for n in range(1, 12)
    ]
    assert meta.isrc_choice == "run:USWB107 11/11"
    # Every code is still held for the agreement checks.
    assert meta.tracks[0].isrcs == tuple(ELIMINATOR[1].split())


def test_provenance_follows_the_release_applied() -> None:
    from cdda2img.isrc_choice import note_in_provenance

    prov = {"isrc_choice": "run:USJT105 20/20"}
    note_in_provenance(prov, "registrant:SEAYD 19/19")
    assert prov["isrc_choice"] == "registrant:SEAYD 19/19"
    note_in_provenance(prov, None)  # a release whose tracks had no choice
    assert "isrc_choice" not in prov


def test_create_and_stage_7_record_the_choice() -> None:
    import inspect

    from cdda2img import cdda2img as app

    create = inspect.getsource(app._create_one_disc)
    assert "_note_create_isrc_choice(provenance, tag_meta)" in create
    lookups = inspect.getsource(app._run_metadata_lookups)
    assert "note_unless_set(provenance, stage7_meta.isrc_choice)" in lookups
    prov: dict[str, str] = {}
    app._note_create_isrc_choice(prov, None)
    assert prov == {}


def test_a_fill_blank_source_does_not_overwrite_the_recorded_choice() -> None:
    from cdda2img.isrc_choice import note_unless_set

    prov = {"isrc_choice": "first"}
    note_unless_set(prov, "run:USJT105 20/20")
    assert prov["isrc_choice"] == "first"
    prov = {}
    note_unless_set(prov, "run:USJT105 20/20")
    assert prov["isrc_choice"] == "run:USJT105 20/20"
