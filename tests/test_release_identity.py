"""Settling the pressing after the menu (trust_model_design.md §13, kgr 2026-11-26).

Data as measured on Dire Straits *Brothers in Arms*: five MusicBrainz pressings, four
sharing barcode 042282449924 and catalogue number 824 499-2, one dated (1986); only
584fc120 links a Discogs release (2750309); Discogs master 23684. Every lookup is faked.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from cdda2img import cdda2img as app
from cdda2img import rip_abort as ra
from cdda2img.discogs_lookup import DiscogsVersion, MasterVersions, ReleaseDetails
from cdda2img.lookup_result import DiscMeta
from cdda2img.rbi_format import RBIDisc

_RG = "b02f651e"


def _aborted(exc: pytest.ExceptionInfo) -> ra.RipAborted:
    assert isinstance(exc.value, ra.RipAborted)
    return exc.value


_MASTER = 23684


def _p(
    mbid,
    *,
    barcode="042282449924",
    catno="824 499-2",
    label="Vertigo",
    country="XE",
    date=None,
):
    return DiscMeta(
        album="Brothers in Arms",
        artist="Dire Straits",
        mb_release_id=mbid,
        mb_release_group_id=_RG,
        barcode=barcode,
        catalog_number=catno,
        label=label,
        country=country,
        release_date=date,
    )


BIA = [
    _p(
        "4c618c14",
        barcode="075992526425",
        catno="9 25264-2",
        label="Warner Bros. Records",
        country="US",
        date="1985-05-15",
    ),
    _p("5a5330cd", label="Phonogram"),
    _p("aa230c42", country="DE", date="1986"),
    _p("584fc120", label="Phonogram"),
    _p("7f90585e", country=None),
]


def _v(rid, *, catno="824 499-2", label="Vertigo", country="France", year=None):
    return DiscogsVersion(rid, "Brothers In Arms", country, year, label, catno, "Album")


def _details(
    rid,
    *,
    barcodes=("042282449924",),
    catno="824 499-2",
    label="Vertigo",
    country="France",
    released="",
    master=_MASTER,
):
    return ReleaseDetails(
        release_id=rid,
        master_id=master,
        title="Brothers In Arms",
        country=country,
        released=released,
        label=label,
        catno=catno,
        formats=("CD, Album",),
        barcodes=tuple(barcodes),
        identifiers=(),
        notes="",
        labels=((label, catno),),
    )


def _disc(mbid="584fc120", **kw) -> RBIDisc:
    disc = RBIDisc(album="Brothers in Arms", artist="Dire Straits")
    disc.mb_release_id = mbid
    disc.mb_release_group_id = _RG
    disc.barcode = kw.get("barcode", "042282449924")
    disc.catalog_number = kw.get("catno", "824 499-2")
    disc.label = kw.get("label", "Phonogram")
    disc.country = kw.get("country", "XE")
    disc.release_date = kw.get("date")
    return disc


@pytest.fixture
def services(monkeypatch):
    """Fakes for every lookup; returns knobs the tests turn."""
    knobs = SimpleNamespace(
        links={"584fc120": 2750309},
        reverse={2750309: ["584fc120-full"]},
        versions=[_v(2750309), _v(1111111, country="Germany")],
        truncated=False,
        details={
            2750309: _details(2750309),
            1111111: _details(1111111, country="Germany"),
        },
        pressing_menu=[],
    )
    monkeypatch.setattr("cdda2img.discogs_lookup.is_available", lambda: True)
    monkeypatch.setattr(
        "cdda2img.mb_lookup.discogs_link_and_barcode",
        lambda mbid: (knobs.links.get(mbid), None),
    )
    monkeypatch.setattr(
        "cdda2img.mb_lookup.discogs_master_of_release_group", lambda _g: _MASTER
    )
    monkeypatch.setattr(
        "cdda2img.mb_lookup.mb_releases_linking_discogs",
        lambda rid: knobs.reverse.get(rid, []),
    )
    monkeypatch.setattr(
        "cdda2img.discogs_lookup.master_versions",
        lambda _m, *, countries=(), fmt="CD": MasterVersions(
            tuple(knobs.versions), len(knobs.versions), (), knobs.truncated
        ),
    )
    monkeypatch.setattr(
        "cdda2img.discogs_lookup.release_details", lambda rid: knobs.details.get(rid)
    )
    # The Discogs master settle and R11 fetch a release; tests stay offline.
    monkeypatch.setattr("cdda2img.discogs_lookup.fetch_release", lambda _rid: None)

    def pressing_menu(disc, candidates, *, tui, provenance):
        knobs.pressing_menu.append([c.mb_release_id for c in candidates])
        if knobs.pick_pressing:
            meta = next(c for c in candidates if c.mb_release_id == knobs.pick_pressing)
            disc.mb_release_id = meta.mb_release_id
            disc.catalog_number = meta.catalog_number
            provenance["release_selection"] = "manual"
        return disc

    knobs.pick_pressing = None
    monkeypatch.setattr("cdda2img.metadata_menu.run_pressing_menu", pressing_menu)
    return knobs


# ---- unattended (§13.5) --------------------------------------------------------------


def test_brothers_in_arms_unattended_is_the_release_group_only(services) -> None:
    """Several pairs (the link, and the shared catalogue number on four pressings):
    nothing can be corroborated, so no pressing and no pressing-level field the
    candidates do not all state alike."""
    disc, prov = _disc(), {"release_selection": "auto_tiebreak"}
    disc = app._pair_unattended(disc, prov, BIA, "CD")
    assert disc.mb_release_id is None
    assert prov["release_selection"] == "release_group_only"
    assert int(prov["release_pairs"]) > 1
    assert disc.catalog_number is None  # the US pressing's differs
    assert disc.barcode is None
    assert disc.release_date is None  # 1985-05-15 against 1986
    assert disc.discogs_release_id is None
    assert disc.discogs_master_id == _MASTER
    assert prov["discogs_release"] == f"master_only:{_MASTER}"
    assert disc.mb_release_group_id == _RG


# ---- the burned-in MCN (kgr, 2026-11-28) ------------------------------------------


def test_an_mcn_equal_to_one_pressing_s_barcode_claims_it(services) -> None:
    """Unattended: the US pressing alone has barcode 075992526425, and the disc's
    MCN is its GTIN-13. No Discogs release pairs with it, so the master only."""
    disc = _disc()
    disc.catalog = "0075992526425"
    prov: dict[str, str] = {}
    disc = app._pair_unattended(disc, prov, BIA, "CD")
    assert prov["release_selection"] == "mcn"
    assert disc.mb_release_id == "4c618c14"
    assert disc.catalog_number == "9 25264-2"  # the claimed pressing's own
    assert prov["discogs_release"] == f"master_only:{_MASTER}"
    assert disc.discogs_release_id is None
    assert disc.catalog == "0075992526425"  # the MCN read stays


def test_an_mcn_claim_takes_the_pressing_s_one_discogs_pair(services) -> None:
    services.links = {"4c618c14": 77}
    services.details = {77: _details(77, country="US")}
    disc = _disc()
    disc.catalog = "0075992526425"
    prov: dict[str, str] = {}
    disc = app._pair_unattended(disc, prov, BIA, "CD")
    assert prov["release_selection"] == "mcn"
    assert disc.mb_release_id == "4c618c14"
    assert disc.discogs_release_id == 77
    assert prov["discogs_release"] == "77"


def _us_versions() -> list:
    """Three Discogs versions carrying the US pressing's catalogue number, so its
    field match finds three pairs and names none (*Fame*'s 35, in miniature)."""
    return [
        _v(rid, catno="9 25264-2", label="Warner Bros.", country="US", year="1985")
        for rid in (77, 78, 79)
    ]


def test_an_mcn_claim_takes_its_own_discogs_link_among_many_pairs(services) -> None:
    """kgr, 2026-12-19 (*Fame*): the MCN claimed c38c1dbf, which links Discogs
    6564157, but its catalogue number matched 35 Discogs versions, so the rip
    recorded the master only. The claimed pressing's own link now settles it."""
    services.links = {"4c618c14": 78}
    services.versions = _us_versions()
    services.details = {78: _details(78, country="US", catno="9 25264-2")}
    disc = _disc()
    disc.catalog = "0075992526425"
    prov: dict[str, str] = {}
    disc = app._pair_unattended(disc, prov, BIA, "CD")
    assert prov["release_selection"] == "mcn"
    assert (disc.mb_release_id, disc.discogs_release_id) == ("4c618c14", 78)
    assert prov["release_pair"] == "4c618c14|78:mb_link"
    assert int(prov["release_pairs"]) >= 3


def test_without_its_own_link_many_pairs_still_give_the_master_only(services) -> None:
    # The control: the same pairs, no link from the claimed pressing.
    services.links = {}
    services.versions = _us_versions()
    disc = _disc()
    disc.catalog = "0075992526425"
    prov: dict[str, str] = {}
    disc = app._pair_unattended(disc, prov, BIA, "CD")
    assert prov["release_selection"] == "mcn"
    assert disc.discogs_release_id is None
    assert prov["discogs_release"] == f"master_only:{_MASTER}"


def test_a_skipped_link_step_asks_about_the_claimed_pressing_alone(
    services, monkeypatch
) -> None:
    # More pressings than the link step asks about: one request, for the claim.
    monkeypatch.setattr(app, "_PAIR_LINK_MAX", 0)
    asked: list[str] = []
    monkeypatch.setattr(
        "cdda2img.mb_lookup.discogs_link_and_barcode",
        lambda mbid: (asked.append(mbid) or (78 if mbid == "4c618c14" else None), None),
    )
    services.versions = _us_versions()
    services.details = {78: _details(78, country="US", catno="9 25264-2")}
    disc = _disc()
    disc.catalog = "0075992526425"
    prov: dict[str, str] = {}
    disc = app._pair_unattended(disc, prov, BIA, "CD")
    assert asked == ["4c618c14"]
    assert disc.discogs_release_id == 78


def test_without_discogs_the_claimed_pressing_s_link_makes_no_pair(
    services, monkeypatch
) -> None:
    # Audit F1: MusicBrainz's links alone never make a pair.
    monkeypatch.setattr("cdda2img.discogs_lookup.is_available", lambda: False)
    services.links = {"4c618c14": 78}
    disc = _disc()
    disc.catalog = "0075992526425"
    prov: dict[str, str] = {}
    disc = app._pair_unattended(disc, prov, BIA, "CD")
    assert prov["release_selection"] == "mcn"
    assert disc.discogs_release_id is None


@pytest.mark.parametrize(
    "mcn",
    [
        "0042282449924",  # exact, but four pressings share that barcode
        "9007599252642",  # shares 9 digits with the US barcode: scored, not proof
        "5099749994027",  # unrelated: neither for nor against
    ],
)
def test_an_mcn_that_is_not_one_exact_match_claims_nothing(services, mcn) -> None:
    disc = _disc()
    disc.catalog = mcn
    prov: dict[str, str] = {}
    disc = app._pair_unattended(disc, prov, BIA, "CD")
    assert prov["release_selection"] == "release_group_only"
    assert disc.mb_release_id is None


def test_a_unique_pair_is_taken_and_fills_the_pressing(services) -> None:
    services.links = {}
    services.versions = [
        _v(7, catno="9 25264-2", label="Warner Bros.", country="US", year="1985")
    ]
    services.details = {
        7: _details(
            7,
            barcodes=(),
            catno="9 25264-2",
            label="Warner Bros.",
            country="US",
            released="1985-05-15",
        )
    }
    two = [BIA[0], BIA[1]]
    disc = _disc(mbid="5a5330cd")
    prov: dict[str, str] = {}
    disc = app._pair_unattended(disc, prov, two, "CD")
    assert disc.mb_release_id == "4c618c14"
    assert disc.discogs_release_id == 7
    assert prov["release_selection"] == "paired"
    assert prov["release_pair"].startswith("4c618c14|7:agreed:")
    assert prov["release_pairs"] == "1"


def test_a_pair_adopts_only_fields_the_pressing_lacks(services) -> None:
    services.links = {}
    services.versions = [_v(7, catno="9 25264-2", label="Warner Bros.", country="US")]
    services.details = {
        7: _details(
            7,
            barcodes=("075992526425",),
            catno="9 25264-2",
            label="Warner Bros.",
            country="US",
            released="1985-05-15",
        )
    }
    pressing = _p(
        "4c618c14",
        barcode=None,
        catno="9 25264-2",
        label="Warner Bros. Records",
        country="US",
        date=None,
    )
    other = _p("5a5330cd")
    disc = _disc(
        mbid="4c618c14",
        barcode=None,
        catno="9 25264-2",
        label="Warner Bros. Records",
        country="US",
    )
    prov: dict[str, str] = {}
    disc = app._pair_unattended(disc, prov, [pressing, other], "CD")
    assert disc.barcode == "0075992526425"  # GTIN-13
    assert disc.release_date == "1985"
    assert disc.label == "Warner Bros. Records"  # stated by the pressing: kept
    assert prov["release_adopted"] == "barcode:discogs,release_date:discogs"
    assert prov["barcode_source"] == "adopted"


def test_a_truncated_search_cannot_claim_a_unique_pair(services) -> None:
    services.links = {}
    services.truncated = True
    services.versions = [_v(7, catno="9 25264-2", label="Warner Bros.", country="US")]
    prov: dict[str, str] = {}
    disc = app._pair_unattended(_disc(), prov, [BIA[0], BIA[1]], "CD")
    assert prov["release_pairs"] == "1+"
    assert prov["release_selection"] == "release_group_only"
    assert disc.mb_release_id is None


def test_release_group_only_keeps_what_every_pressing_states_alike(services) -> None:
    services.links = {"5a5330cd": 1, "584fc120": 2}  # two pairs: no unique one
    four = [p for p in BIA if p.mb_release_id != "4c618c14"]
    disc = app._pair_unattended(_disc(), {}, four, "CD")
    assert disc.catalog_number == "824 499-2"
    assert disc.barcode == "042282449924"
    assert disc.release_date is None  # three of four undated


def test_an_adopted_or_unanimous_barcode_never_becomes_the_mcn() -> None:
    for source in ("adopted", "unanimous"):
        disc = RBIDisc(album="A", artist="B")
        disc.barcode = "042282449924"
        prov = {"barcode_source": source}
        app._finalize_identifiers(prov, disc)
        assert disc.catalog is None
        assert "mcn_source" not in prov
    # Control: an MCN read from the disc is kept, whatever the barcode says.
    disc = RBIDisc(album="A", artist="B", catalog="9362450550209")
    disc.barcode = "042282449924"
    prov = {"barcode_source": "adopted"}
    app._finalize_identifiers(prov, disc)
    assert disc.catalog == "9362450550209"
    assert prov["mcn_source"] == "disc"


def test_an_on_disc_mcn_that_differs_from_the_barcode_is_kept() -> None:
    """kgr: at least one disc carries an MCN completely different from its barcode.
    The MCN is the disc's own reading; the barcode never replaces it."""
    disc = RBIDisc(album="A", artist="B")
    disc.catalog = "0000000000017"
    disc.barcode = "042282449924"
    prov: dict[str, str] = {}
    app._finalize_identifiers(prov, disc)
    assert disc.catalog == "0000000000017"
    assert prov["mcn_source"] == "disc"
    assert prov["barcode"] == "042282449924"


# ---- interactive (§13.6) -------------------------------------------------------------


def _picked(prov=None, **kw):
    disc = _disc(**kw)
    disc.discogs_release_id = 2750309
    disc.discogs_master_id = _MASTER
    base = {
        "discogs_release_via": "master_versions",
        "release_selection": "auto_tiebreak",
    }
    base.update(prov or {})
    return disc, base


def test_nothing_to_do_unless_the_discogs_release_was_picked(services) -> None:
    disc = _disc()
    prov = {"discogs_release_via": "mb_link"}
    assert app._pair_after_pick(disc, prov, BIA, tui=False) is disc
    assert "release_pair" not in prov


def test_the_reverse_link_derives_the_pressing(services) -> None:
    services.reverse = {2750309: ["584fc120"]}
    disc, prov = _picked(mbid="5a5330cd")
    disc = app._pair_after_pick(disc, prov, BIA, tui=False)
    assert disc.mb_release_id == "584fc120"
    assert prov["release_selection"] == "derived"
    assert prov["release_pair"] == "584fc120|2750309:reverse_link"
    assert disc.discogs_release_id == 2750309  # the user's pick stands
    assert disc.country == "FR"  # Discogs' stated field laid back on top


def test_a_unique_field_match_derives_the_pressing(services) -> None:
    services.reverse = {}
    services.details = {
        2750309: _details(
            2750309,
            barcodes=("075992526425",),
            catno="9 25264-2",
            label="Warner Bros.",
            country="US",
        )
    }
    disc, prov = _picked()
    disc = app._pair_after_pick(disc, prov, BIA, tui=False)
    assert disc.mb_release_id == "4c618c14"
    assert prov["release_pair"] == "4c618c14|2750309:fields"


def test_several_fitting_pressings_are_asked_about(services) -> None:
    """Brothers in Arms: the shared barcode and catalogue number fit three
    pressings; Germany (aa230c42) contradicts France and the US one everything."""
    services.reverse = {}
    services.pick_pressing = "5a5330cd"
    disc, prov = _picked()
    disc = app._pair_after_pick(disc, prov, BIA, tui=False)
    assert services.pressing_menu == [["5a5330cd", "584fc120", "7f90585e"]]
    assert disc.mb_release_id == "5a5330cd"
    assert prov["release_selection"] == "manual"
    assert disc.country == "FR"  # the Discogs pick still wins over the pressing


def test_no_pressing_picked_leaves_the_release_group_and_the_discogs_pick(
    services,
) -> None:
    services.reverse = {}
    disc, prov = _picked()
    disc = app._pair_after_pick(disc, prov, BIA, tui=False)
    assert disc.mb_release_id is None
    assert prov["release_selection"] == "release_group_only"
    assert disc.discogs_release_id == 2750309  # the user's Discogs pick is kept
    assert disc.barcode == "042282449924"  # stated by that pick: kept
    assert prov.get("barcode_source") != "unanimous"


def test_a_pressing_the_user_also_picked_is_only_checked(services, capsys) -> None:
    services.details = {2750309: _details(2750309, released="1985")}
    disc, prov = _picked({"release_selection": "manual"}, mbid="aa230c42")
    app._pair_after_pick(disc, prov, BIA, tui=False)
    assert prov["release_pair"].startswith("aa230c42|2750309:contradicted:")
    assert "disagree on country, year" in capsys.readouterr().out
    assert services.pressing_menu == []


# ---- the year and the identity gate --------------------------------------------------


def test_a_known_year_is_never_asked_for() -> None:
    disc = _disc(date="1985")
    asked: list[str] = []
    got = app._settle_release_year(
        disc, {}, ask=True, input_fn=lambda p: asked.append(p) or ""
    )
    assert got is disc
    assert asked == []


def test_a_missing_year_is_asked_for_and_checked() -> None:
    answers = iter(["85", "1975", "1985"])
    prov: dict[str, str] = {}
    disc = app._settle_release_year(
        _disc(), prov, ask=True, input_fn=lambda _p: next(answers)
    )
    assert disc.release_date == "1985"
    assert prov["release_date_source"] == "user"


@pytest.mark.parametrize("answer", ["", EOFError])
def test_declining_the_year_leaves_it_missing(answer) -> None:
    def ask(_p):
        if answer is EOFError:
            raise EOFError
        return answer

    disc = app._settle_release_year(_disc(), {}, ask=True, input_fn=ask)
    assert disc.release_date is None


def test_unattended_never_asks() -> None:
    disc = app._settle_release_year(_disc(), {}, ask=False, input_fn=pytest.fail)
    assert disc.release_date is None


def _complete(disc: RBIDisc) -> RBIDisc:
    disc.original_release_found = True
    disc.original_release_title = "Brothers in Arms"
    disc.original_release_year = 1985
    return disc


def test_a_complete_identity_passes() -> None:
    app._require_identity_complete(_complete(_disc(date="1985")), {})


def test_no_year_aborts() -> None:
    from cdda2img import query_log

    query_log.start()  # no outage recorded by an earlier test
    with pytest.raises(ra.RipAborted) as exc:
        app._require_identity_complete(_complete(_disc()), {})
    assert _aborted(exc).code == ra.EXIT_INVESTIGATE


def test_no_original_release_aborts_and_says_why() -> None:
    from cdda2img import query_log

    query_log.start()  # no outage recorded by an earlier test
    with pytest.raises(ra.RipAborted) as exc:
        app._require_identity_complete(
            _disc(date="1985"), {"original_release_rejected": "title_fuzz"}
        )
    assert _aborted(exc).code == ra.EXIT_INVESTIGATE
    assert "title_fuzz" in " ".join(_aborted(exc).details)


def test_an_original_release_lost_to_an_outage_is_retry_later() -> None:
    from cdda2img import query_log

    query_log.start()
    query_log.record("MusicBrainz", "search_releases(...)", "error: NetworkError: 503")
    with pytest.raises(ra.RipAborted) as exc:
        app._require_identity_complete(_disc(date="1985"), {})
    assert _aborted(exc).code == ra.EXIT_RETRY_LATER


#: *Automatic for the People*'s eight pressings (kgr, 2026-11-28): one disc ID,
#: and the years they state disagree, so a group-only record has no year.
AFTP_DATES = (
    "1992-10",
    "1992-10-06",
    "1992-10-06",
    "1992",
    "2004-07-09",
    "1992",
    "2000",
    None,
)
AFTP = [_p(f"r{i}", date=d) for i, d in enumerate(AFTP_DATES)]
GROUP_ONLY = {"release_selection": "release_group_only"}


def test_a_group_only_gap_names_the_disagreeing_years() -> None:
    gap = app._year_gap(GROUP_ONLY, AFTP)
    assert "8 pressings fit this disc" in gap
    assert "(1992 x5, 2000, 2004, 1 undated)" in gap
    assert "Neither MusicBrainz nor Discogs" not in gap


@pytest.mark.parametrize(
    ("prov", "cands"),
    [
        ({"release_selection": "manual"}, AFTP),  # a pressing was settled
        (GROUP_ONLY, []),  # nothing to report
        (GROUP_ONLY, [_p("r0"), _p("r1")]),  # no pressing states a year at all
    ],
)
def test_otherwise_the_gap_is_that_no_service_gave_a_year(prov, cands) -> None:
    assert app._year_gap(prov, cands) == app._NO_YEAR


def test_the_year_prompt_says_why_it_asks(capsys) -> None:
    gap = app._year_gap(GROUP_ONLY, AFTP)
    app._settle_release_year(_disc(), {}, ask=True, gap=gap, input_fn=lambda _p: "")
    assert "(1992 x5, 2000, 2004, 1 undated)" in capsys.readouterr().out


def test_an_unattended_group_only_abort_says_to_pick_the_pressing() -> None:
    from cdda2img import query_log

    query_log.start()
    gap = app._year_gap(GROUP_ONLY, AFTP)
    with pytest.raises(ra.RipAborted) as exc:
        app._require_identity_complete(_complete(_disc()), GROUP_ONLY, gap=gap)
    said = " ".join(_aborted(exc).details)
    assert _aborted(exc).code == ra.EXIT_INVESTIGATE
    assert "(1992 x5, 2000, 2004, 1 undated)" in said
    assert "pick the pressing on the pressing screen" in said
    assert "Neither MusicBrainz nor Discogs" not in said


@pytest.mark.parametrize(
    ("asked", "tail"),
    [(True, "It was not entered."), (False, "An unattended run cannot ask for it.")],
)
def test_a_plain_missing_year_abort_says_who_could_not_supply_it(asked, tail) -> None:
    from cdda2img import query_log

    query_log.start()
    with pytest.raises(ra.RipAborted) as exc:
        app._require_identity_complete(_complete(_disc()), {}, asked=asked)
    said = " ".join(_aborted(exc).details)
    assert said.startswith(app._NO_YEAR)
    assert said.endswith(tail)


# ---- review follow-ups -----------------------------------------------------------------


def test_the_description_follows_the_recorded_pressing(services) -> None:
    """A pinned pressing's description must not outlive it."""
    services.links = {}
    services.versions = [_v(7, catno="9 25264-2", label="Warner Bros.", country="US")]
    us = _p("4c618c14", barcode="075992526425", catno="9 25264-2", country="US")
    us.disambiguation = "Columbia House club edition"
    prov = {"release_disambiguation": "Made in France by PMDC"}
    app._pair_unattended(_disc(), prov, [us, BIA[1]], "CD")
    assert prov["release_disambiguation"] == "Columbia House club edition"
    prov = {"release_disambiguation": "Made in France by PMDC"}
    services.links = {"5a5330cd": 1, "584fc120": 2}
    app._pair_unattended(_disc(), prov, BIA, "CD")
    assert prov["release_selection"] == "release_group_only"
    assert "release_disambiguation" not in prov


def test_a_failed_link_lookup_leaves_the_search_incomplete(
    services, monkeypatch
) -> None:
    """MusicBrainz 503s were frequent on 2026-11-26: a link lost to one must not let
    the remaining evidence look unique."""
    from cdda2img import query_log

    query_log.start()

    def links(mbid):
        if mbid == "5a5330cd":
            query_log.record(
                "MusicBrainz",
                f"get_release_by_id({mbid!r})",
                "error: NetworkError: HTTP 503",
            )
        return (None, None)

    monkeypatch.setattr("cdda2img.mb_lookup.discogs_link_and_barcode", links)
    services.versions = [_v(7, catno="9 25264-2", label="Warner Bros.", country="US")]
    prov: dict[str, str] = {}
    disc = app._pair_unattended(_disc(), prov, [BIA[0], BIA[1]], "CD")
    assert prov["release_pairs"] == "1+"
    assert prov["release_selection"] == "release_group_only"
    assert disc.mb_release_id is None


def test_an_earlier_failure_of_the_run_is_not_the_pairings(
    services, monkeypatch
) -> None:
    """Control: a 503 before the pairing started does not make it incomplete."""
    from cdda2img import query_log

    query_log.start()
    query_log.record(
        "MusicBrainz", "search_releases(...)", "error: NetworkError: HTTP 503"
    )
    services.links = {}
    services.versions = [_v(7, catno="9 25264-2", label="Warner Bros.", country="US")]
    prov: dict[str, str] = {}
    app._pair_unattended(_disc(), prov, [BIA[0], BIA[1]], "CD")
    assert prov["release_pairs"] == "1"
    assert prov["release_selection"] == "paired"


def test_corroboration_is_noted_after_the_settlement() -> None:
    import inspect

    src = inspect.getsource(app._finalize_import)
    assert src.index("disc = _settle_identity_after_menu(") < src.index(
        "_note_corroboration_target(provenance, mb_result.selected_release_id, disc)"
    )


def test_the_reopened_discogs_screen_gets_the_candidates(monkeypatch) -> None:
    """The Brothers in Arms path: the reopened screen must be able to hide
    versions contradicting the pressing picked."""
    from cdda2img import menu_state, metadata_menu

    built: list[dict] = []

    class _Ctl:
        def __init__(self, disc, **kw):
            built.append(kw)
            self.disc, self.discogs_pick = disc, None

        def run(self):
            return self.disc

    monkeypatch.setattr(menu_state, "MenuController", _Ctl)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    reopen = app._discogs_reopener(
        archival=True, auto=False, tui=False, provenance={}, candidates=BIA
    )
    assert reopen is not None
    reopen(_disc(), None)
    assert built[0]["pressing_candidates"] == BIA
    assert built[0]["discogs_only"] is True
    assert metadata_menu.run_discogs_menu  # the real entry point was used


# ---- accepted and rejected (kgr, 2026-11-26) ------------------------------------------


def test_an_accepted_pressing_is_only_checked_against_the_discogs_pick(
    services,
) -> None:
    disc, prov = _picked({"release_selection": "accepted"}, mbid="5a5330cd")
    app._pair_after_pick(disc, prov, BIA, tui=False)
    assert disc.mb_release_id == "5a5330cd"
    assert prov["release_pair"].startswith("5a5330cd|2750309:agreed:")
    assert services.pressing_menu == []


def test_a_rejected_pressing_drops_its_linked_discogs_release_and_reopens(
    services,
) -> None:
    """None of these: the album only, and the Discogs release that came from the
    rejected pressing's link goes with it; the user picks one on the master screen."""
    disc = _disc()
    disc.discogs_release_id = 2750309
    prov = {
        "release_selection": "rejected",
        "discogs_release_via": "mb_link",
        "release_disambiguation": "PMDC",
    }
    seen: list = []

    def reopen(d, hit):
        seen.append((d.discogs_release_id, hit))
        d.discogs_release_id = 5555
        prov["discogs_release"] = "5555"
        prov["discogs_release_via"] = "master_versions"
        return d

    disc = app._after_rejection(disc, prov, BIA, reopen)
    assert seen == [(None, None)]
    assert disc.mb_release_id is None
    assert disc.discogs_release_id == 5555
    assert prov["release_selection"] == "rejected"
    assert "release_disambiguation" not in prov


def test_a_rejection_without_a_discogs_pick_aborts(services) -> None:
    disc = _disc()
    disc.discogs_release_id = 2750309
    prov = {"release_selection": "rejected", "discogs_release_via": "mb_link"}
    app._after_rejection(disc, prov, BIA, lambda d, _h: d)
    assert prov["discogs_release"] == "not_chosen"
    with pytest.raises(ra.RipAborted):
        app._require_discogs_release(prov, archival=True)


def test_a_rejection_keeps_a_discogs_release_the_user_picked(services) -> None:
    """No pressing is derived from it: the user said none of MusicBrainz's is theirs."""
    services.reverse = {2750309: ["584fc120"]}
    disc, prov = _picked({"release_selection": "rejected"})
    disc = app._after_rejection(disc, prov, BIA, lambda d, _h: pytest.fail("reopened"))
    assert disc.mb_release_id is None
    assert disc.discogs_release_id == 2750309
    assert disc.barcode == "042282449924"  # stated by the user's Discogs pick


def test_the_settlement_routes_a_rejection_away_from_derivation() -> None:
    import inspect

    src = inspect.getsource(app._settle_identity_after_menu)
    assert src.index('== "rejected"') < src.index("_pair_after_pick(")


# ---- dates are years (kgr, 2026-11-28) -------------------------------------------------


@pytest.mark.parametrize(
    ("value", "year"),
    [
        ("1992-10-06", "1992"),
        ("1992-10", "1992"),
        ("1992", "1992"),
        (" 1985-03-00", "1985"),
        ("0000", None),
        ("", None),
        (None, None),
        ("19x2", None),
    ],
)
def test_year_text(value, year) -> None:
    from cdda2img.rbi_format import year_text

    assert year_text(value) == year


def test_every_lookup_result_and_disc_holds_a_year() -> None:
    meta = DiscMeta(release_date="1992-10-06", original_release_date="1992-10-05")
    assert (meta.release_date, meta.original_release_date) == ("1992", "1992")
    disc = RBIDisc(album="A", artist="B", release_date="2004-07-09")
    assert disc.release_date == "2004"


def test_a_date_assigned_after_construction_is_written_as_a_year() -> None:
    disc = RBIDisc(album="A", artist="B")
    disc.release_date = "1992-10"  # an assignment bypasses __post_init__
    prov: dict[str, str] = {}
    app._add_release_provenance(prov, disc)
    assert prov["release_date"] == "1992"


# ---- the original release follows the settled pressing (2026-11-28) -----------------


@pytest.fixture
def rejudge(monkeypatch):
    calls: list[str | None] = []

    def populate(disc, verify_meta=None, *, provenance: dict, **_kw):
        calls.append(disc.mb_release_id)
        disc.original_release_found = True
        disc.original_release_title = "No Jacket Required"
        disc.original_release_year = 1985
        provenance["original_release_source"] = "mb_release_group"

    monkeypatch.setattr("cdda2img.original_release.populate_original_release", populate)
    monkeypatch.setattr(app, "_r11_corroborate_with_discogs_master", lambda d, p: None)
    return calls


def _found_by_discogs(mbid: str) -> RBIDisc:
    disc = _disc(mbid=mbid)
    disc.original_release_found = True
    disc.original_release_title = "No Jacket Required"
    disc.original_release_year = 1985
    return disc


def test_another_pressing_settled_is_judged_again(rejudge) -> None:
    """No Jacket Required: judged against the pin 5302ea74 (R3: durations), and
    the user chose 0a19729e."""
    disc = _found_by_discogs("0a19729e")
    before = app._original_fields(disc)
    prov = {
        "original_release_rejected": "durations",
        "original_release_source": "discogs_master",
    }
    app._rejudge_original_release(disc, prov, judged="5302ea74", before=before)
    assert rejudge == ["0a19729e"]
    assert prov["original_release_source"] == "mb_release_group"
    assert "original_release_rejected" not in prov
    assert prov["original_release_judged"] == "0a19729e"


def test_the_same_pressing_or_a_user_s_original_is_left_alone(rejudge) -> None:
    disc = _found_by_discogs("5302ea74")
    before = app._original_fields(disc)
    app._rejudge_original_release(disc, {}, judged="5302ea74", before=before)
    disc = _found_by_discogs("0a19729e")
    before = app._original_fields(disc)
    disc.original_release_year = 1984  # [r] in the menu
    app._rejudge_original_release(disc, {}, judged="5302ea74", before=before)
    disc = _found_by_discogs("0a19729e")
    disc.mb_release_id = None  # the release group only: no pressing to judge
    app._rejudge_original_release(
        disc, {}, judged="5302ea74", before=app._original_fields(disc)
    )
    assert rejudge == []


@pytest.fixture
def group_judge(monkeypatch):
    """R3 passes only 0a19729e; the release group's answer is 1985."""
    from cdda2img import original_release as orl

    monkeypatch.setattr(
        orl,
        "_r3_reject_reason",
        lambda meta, disc, **_kw: None
        if meta.mb_release_id == "0a19729e"
        else "durations",
    )
    monkeypatch.setattr(
        orl,
        "_original_via_rg_explained",
        lambda disc, *a, **kw: (True, "No Jacket Required", 1985, None),
    )
    monkeypatch.setattr(app, "_r11_corroborate_with_discogs_master", lambda d, p: None)


def _with_tracks(mbid: str) -> DiscMeta:
    from cdda2img.lookup_result import TrackMeta

    meta = _p(mbid)
    meta.tracks = [TrackMeta(number=1)]
    return meta


def test_the_group_only_answer_stands_when_one_pressing_fits(group_judge) -> None:
    """No Jacket Required --auto: refused against the pin 5302ea74; the chosen
    pressing of the interactive run, 0a19729e, is among the candidates."""
    disc = _found_by_discogs("x")
    disc.mb_release_id = None
    prov = {
        "original_release_rejected": "durations",
        "original_release_source": "discogs_master",
    }
    app._rejudge_original_release(
        disc,
        prov,
        judged="5302ea74",
        before=app._original_fields(disc),
        candidates=[_with_tracks("5302ea74"), _with_tracks("0a19729e")],
    )
    assert prov["original_release_judged"] == "group:0a19729e"
    assert prov["original_release_source"] == "mb_release_group"
    assert "original_release_rejected" not in prov


def test_the_group_only_refusal_stands_when_no_pressing_fits(group_judge) -> None:
    disc = _found_by_discogs("x")
    disc.mb_release_id = None
    prov = {
        "original_release_rejected": "durations",
        "original_release_source": "discogs_master",
    }
    app._rejudge_original_release(
        disc,
        prov,
        judged="5302ea74",
        before=app._original_fields(disc),
        candidates=[_with_tracks("5302ea74")],
    )
    assert prov["original_release_judged"] == "group:none"
    assert prov["original_release_rejected"] == "durations"
    assert prov["original_release_source"] == "discogs_master"


# ---- the whole post-menu settlement, run (audit 2026-11-28) -----------------------


def test_the_post_menu_settlement_runs_end_to_end(services, monkeypatch) -> None:
    """_settle_identity_after_menu had never been executed by the suite: only its
    parts, and its order read from source. Unattended, Brothers in Arms: several
    pairs, so the album only; its pressings state one year (1985), so the
    identity gate passes; the original release, refused against the pin, is
    judged against every pressing (group:<mbid>)."""
    from cdda2img import original_release as orl
    from cdda2img.mb_lookup import MBPrepopResult

    monkeypatch.setattr(
        orl,
        "_r3_reject_reason",
        lambda meta, disc, **_kw: None
        if meta.mb_release_id == "5a5330cd"
        else "durations",
    )
    monkeypatch.setattr(
        orl,
        "_original_via_rg_explained",
        lambda disc, *a, **kw: (True, "Brothers in Arms", 1985, None),
    )
    monkeypatch.setattr(app, "_r11_corroborate_with_discogs_master", lambda d, p: None)
    pressings = [
        replace(_with_tracks(c.mb_release_id or ""), release_date="1985") for c in BIA
    ]
    disc = _found_by_discogs("584fc120")
    disc.original_release_title = "Brothers in Arms"
    prov = {
        "release_selection": "auto_tiebreak",
        "original_release_rejected": "durations",
    }
    result = MBPrepopResult(
        disc, [], len(pressings), selected_release_id="584fc120",
        menu_candidates=tuple(pressings),
    )  # fmt: skip
    got = app._settle_identity_after_menu(
        disc, prov, result, archival=True, auto_apply=True, tui=False,
        discogs_fmt="CD", auto_original=app._original_fields(disc),
    )  # fmt: skip
    assert prov["release_selection"] == "release_group_only"
    assert got.mb_release_id is None
    assert got.release_date == "1985"
    assert prov["original_release_judged"] == "group:5a5330cd"


def test_an_unattended_import_settles_the_pressing_as_a_rip(services) -> None:
    """Audit F1 (kgr, 2026-11-28: "The same auto rule applies to imports as
    rips"): no pin claimed by preference; Brothers in Arms is album only."""
    from cdda2img.mb_lookup import MBPrepopResult

    disc = _disc(mbid="584fc120")
    prov = {"release_selection": "auto_tiebreak"}
    result = MBPrepopResult(
        disc, [], len(BIA), selected_release_id="584fc120", menu_candidates=tuple(BIA)
    )
    got = app._settle_identity_after_menu(
        disc, prov, result, archival=False, auto_apply=True, tui=False, discogs_fmt="CD"
    )
    assert prov["release_selection"] == "release_group_only"
    assert got.mb_release_id is None


def test_an_attended_import_keeps_the_user_s_pressing(services, monkeypatch) -> None:
    from cdda2img.mb_lookup import MBPrepopResult

    monkeypatch.setattr(app, "_interactive", lambda auto: True)
    disc = _disc(mbid="584fc120")
    prov = {"release_selection": "manual"}
    result = MBPrepopResult(
        disc, [], len(BIA), selected_release_id="5a5330cd", menu_candidates=tuple(BIA)
    )
    got = app._settle_identity_after_menu(
        disc,
        prov,
        result,
        archival=False,
        auto_apply=False,
        tui=False,
        discogs_fmt="CD",
    )
    assert prov["release_selection"] == "manual"
    assert got.mb_release_id == "584fc120"


def test_without_discogs_one_linked_pressing_is_not_a_unique_pair(
    services, monkeypatch
) -> None:
    """An import needs no Discogs token: MusicBrainz's links alone would make the
    one linked pressing a "unique pair"."""
    monkeypatch.setattr("cdda2img.discogs_lookup.is_available", lambda: False)
    disc = _disc(mbid="584fc120")
    prov: dict[str, str] = {}
    app._pair_unattended(disc, prov, BIA, "CD")
    assert prov["release_pairs"].endswith("+")  # incomplete
    assert prov["release_selection"] == "release_group_only"


# ---- a burned-in ISRC through an unattended settlement (kgr, 2026-11-29) -----------


def test_a_burned_in_isrc_survives_a_settled_pressing_into_the_toc(services) -> None:
    """The unique pair replaces everything from the pressing (_take_pair's
    overwrite), but an ISRC read from a pressed disc stays, even one MusicBrainz
    does not list, and PROV names it."""
    from cdda2img.lookup_result import TrackMeta
    from cdda2img.rbi_format import RBITocEntry
    from cdda2img.toc import generate_toc

    services.links = {}
    services.versions = [
        _v(7, catno="9 25264-2", label="Warner Bros.", country="US", year="1985")
    ]
    services.details = {
        7: _details(
            7, barcodes=(), catno="9 25264-2", label="Warner Bros.", country="US"
        )
    }
    us = replace(
        BIA[0],
        tracks=[
            TrackMeta(number=1, title="So Far Away", isrc="USWB10000001"),
            TrackMeta(number=2, title="Money for Nothing", isrc="USWB10000002"),
        ],
    )
    disc = _disc(mbid="5a5330cd")
    disc.tracks = [
        RBITocEntry(1, "", "", 0, 300, isrc="GBF088590110", isrc_burned_in=True),
        RBITocEntry(2, "", "", 300, 300),
    ]
    prov: dict[str, str] = {}
    disc = app._pair_unattended(disc, prov, [us, BIA[1]], "CD")
    assert prov["release_selection"] == "paired"
    assert [t.isrc for t in disc.tracks] == ["GBF088590110", "USWB10000002"]
    assert disc.tracks[0].title == "So Far Away"  # the rest was replaced
    app._finalize_identifiers(prov, disc)
    assert prov["isrc_burned_in"] == "1"
    toc = generate_toc(disc).decode()
    assert 'ISRC "GBF088590110"' in toc
    assert 'ISRC "USWB10000002"' in toc
    # Control: the same ISRC NOT burned in is replaced, so the mark is what
    # kept it.
    plain = _disc(mbid="5a5330cd")
    plain.tracks = [RBITocEntry(1, "", "", 0, 300, isrc="GBF088590110")]
    plain = app._pair_unattended(plain, {}, [us, BIA[1]], "CD")
    assert plain.tracks[0].isrc == "USWB10000001"
