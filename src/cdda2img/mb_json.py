"""MusicBrainz JSON, in the shapes musicbrainzngs built from XML (2026-12-19).

``mb_client`` asks MusicBrainz for JSON (``fmt=json``); ``mb_lookup``'s parsers
read the dicts musicbrainzngs made of the XML answer. This module translates the
first into the second, so the parsers and their tests stay as they are. Each
translation is checked against musicbrainzngs's own parse of the same request
(``tests/test_mb_json.py``, on recorded fixtures).

The differences, all mechanical:

* list keys: ``media`` -> ``medium-list``, ``tracks`` -> ``track-list``,
  ``label-info`` -> ``label-info-list``, ``isrcs`` -> ``isrc-list``, and so on;
  each list also gets its ``<name>-count``;
* ``relations`` is one list in JSON; musicbrainzngs files them by target type
  (``url-relation-list`` with ``target`` = the URL, ``release-relation-list``);
* an artist credit puts each join phrase inside its credit (``joinphrase``);
  musicbrainzngs puts it between the credits as a bare string and adds
  ``artist-credit-phrase``;
* some numbers are integers in JSON and strings in musicbrainzngs (``length``,
  ``position``; ``track-count`` stays an integer in both); ``null``, and an empty string except a
  barcode's, is a key musicbrainzngs leaves out;
* ``annotation`` is a string, musicbrainzngs's is ``{"text": ...}``; a search
  result's ``score`` is ``ext:score``;
* the envelope: a disc-ID answer is the disc itself, musicbrainzngs's is
  ``{"disc": ...}``; a browse or search answer is ``{"releases": [...],
  "release-count"/"count": n}``.
"""

from __future__ import annotations

from typing import Any

#: JSON list key -> musicbrainzngs list key.
_LISTS = {
    "media": "medium-list",
    "tracks": "track-list",
    "discs": "disc-list",
    "label-info": "label-info-list",
    "release-events": "release-event-list",
    "isrcs": "isrc-list",
    "releases": "release-list",
    "recordings": "recording-list",
    "release-groups": "release-group-list",
    "secondary-types": "secondary-type-list",
    "iso-3166-1-codes": "iso-3166-1-code-list",
    "aliases": "alias-list",
    "tags": "tag-list",
    "genres": "genre-list",
    "pregap": "pregap",
    "data-tracks": "data-track-list",
}

#: Lists musicbrainzngs counts as ``<singular>-count``.
_COUNTED = {
    "medium-list": "medium-count",
    "track-list": "track-count",
    "disc-list": "disc-count",
    "label-info-list": "label-info-count",
    "release-event-list": "release-event-count",
    "isrc-list": "isrc-count",
    "release-list": "release-count",
    "recording-list": "recording-count",
}

#: Values musicbrainzngs keeps as XML text.
_AS_TEXT = {"length", "position", "sectors", "offset-count"}

#: Keys musicbrainzngs keeps when empty (an empty XML element); every other
#: empty JSON string is a key it leaves out (measured on the fixtures:
#: ``barcode`` "" x23; ``date``, ``disambiguation``, ``first-release-date`` absent).
_EMPTY_KEPT = {"barcode"}

#: Lists of plain strings in JSON that musicbrainzngs also keeps plain.
_PLAIN = {"isrc-list", "secondary-type-list", "iso-3166-1-code-list"}


def _credit_list(credit_list: list[dict]) -> tuple[list[Any], str]:
    """JSON ``artist-credit`` -> musicbrainzngs's list and its phrase."""
    out: list[Any] = []
    phrase: list[str] = []
    for c in credit_list:
        entry = {"artist": translate(c.get("artist") or {})}
        name = c.get("name") or ""
        if name and name != entry["artist"].get("name"):
            entry["name"] = name
        out.append(entry)
        phrase.append(name or entry["artist"].get("name", ""))
        join = c.get("joinphrase") or ""
        if join:
            out.append(join)
            phrase.append(join)
    return out, "".join(phrase)


def _relations(rels: list[dict]) -> dict[str, list[dict]]:
    """JSON ``relations`` -> ``<target-type>-relation-list`` lists."""
    grouped: dict[str, list[dict]] = {}
    for r in rels:
        kind = r.get("target-type") or ""
        entry: dict[str, Any] = {
            k: v
            for k, v in r.items()
            if v is not None and k not in ("target-type", kind, "attribute-values")
        }
        if kind == "url":
            entry["target"] = (r.get("url") or {}).get("resource", "")
        elif isinstance(r.get(kind), dict):
            entry[kind] = translate(r[kind])
        grouped.setdefault(f"{kind}-relation-list", []).append(entry)
    return grouped


def translate(obj: Any) -> Any:
    """One JSON entity (a release, a track, an artist, ...) in musicbrainzngs's
    shape. Lists of entities are translated item by item."""
    if isinstance(obj, list):
        return [translate(x) for x in obj]
    if not isinstance(obj, dict):
        return obj
    out: dict[str, Any] = {}
    for key, value in obj.items():
        if value is None or (value == "" and key not in _EMPTY_KEPT):
            continue
        _put(out, key, value, already_counted=obj)
    return out


def _put(out: dict[str, Any], key: str, value: Any, *, already_counted: dict) -> None:
    """One key of an entity, as musicbrainzngs has it."""
    if key == "artist-credit" and isinstance(value, list):
        out[key], out["artist-credit-phrase"] = _credit_list(value)
    elif key == "relations" and isinstance(value, list):
        out.update(_relations(value))
    elif key == "annotation" and isinstance(value, str):
        out[key] = {"text": value}
    elif key == "score":
        out["ext:score"] = str(value)
    elif key in _LISTS and isinstance(value, list):
        name = _LISTS[key]
        out[name] = list(value) if name in _PLAIN else translate(value)
        if name in _COUNTED and _COUNTED[name] not in already_counted:
            out[_COUNTED[name]] = len(value)
    elif key in _AS_TEXT and isinstance(value, int) and not isinstance(value, bool):
        out[key] = str(value)
    else:
        out[key] = translate(value)


# ---- envelopes ---------------------------------------------------------------


def disc(body: dict) -> dict:
    """``/discid/<id>``: ``{"disc": {..., "release-list": [...]}}``."""
    return {"disc": translate(body)}


def entity(kind: str, body: dict) -> dict:
    """A lookup (``/release/<id>``, ``/release-group/<id>``, ...):
    ``{"<kind>": {...}}``."""
    return {kind: translate(body)}


def isrc(body: dict) -> dict:
    """``/isrc/<isrc>``: ``{"isrc": {"id": ..., "recording-list": [...]}}``."""
    return {
        "isrc": {
            "id": body.get("isrc"),
            "recording-list": translate(body.get("recordings") or []),
        }
    }


def browse(kind: str, body: dict) -> dict:
    """A browse (``/release?release-group=...``): ``{"<kind>-list": [...],
    "<kind>-count": n}``."""
    items = body.get(f"{kind}s") or []
    return {
        f"{kind}-list": translate(items),
        f"{kind}-count": int(body.get(f"{kind}-count") or len(items)),
    }


def search(kind: str, body: dict) -> dict:
    """A search (``/release?query=...``): as a browse, with ``ext:score``. A
    result's track total is ``track-count`` in JSON and ``medium-track-count`` in
    musicbrainzngs, which the stage-7 duration match filters on (2026-12-19: the
    search fixtures, once recorded, showed every translated result without one,
    so stage 7 could never have matched)."""
    items = body.get(f"{kind}s") or []
    out = translate(items)
    for raw, item in zip(items, out):
        if isinstance(raw.get("track-count"), int):
            item["medium-track-count"] = raw["track-count"]
    return {
        f"{kind}-list": out,
        f"{kind}-count": int(body.get("count") or len(items)),
    }


def url(body: dict) -> dict:
    """``/url?resource=...``: ``{"url": {"id": ..., "resource": ...,
    "<target>-relation-list": [...]}}``."""
    return {"url": translate(body)}
