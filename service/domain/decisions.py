"""Use structured domain evidence and preserve exact quoted provenance."""
from . import releases


def common_record(raw, required):
    releases.fields(raw, ("heading", "quotation", *required))
    return {"heading": releases.text(raw["heading"], 150), "quotation": releases.text(raw["quotation"], 1800)}


def common_query(raw, required):
    releases.fields(raw, ("words", *required))
    value = raw["words"]
    if not isinstance(value, str) or len(value) > 160:
        raise ValueError("words must be a string up to 160 characters")
    return {"words": releases.text(value, 160) if value.strip() else ""}


def choice(raw, choices):
    if raw not in choices:
        raise ValueError("Unknown value. Expected one of " + ", ".join(choices))
    return raw


def keys(raw, parser=releases.key, minimum=1, maximum=20):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise ValueError(f"Use between {minimum} and {maximum} list entries")
    normalized = [parser(item) for item in raw]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Duplicate list entry")
    return sorted(normalized)


def interval(raw, low=0, high=3600):
    if not isinstance(raw, list) or len(raw) != 2:
        raise ValueError("Use a two-endpoint interval")
    left = releases.integer(raw[0], low, high - 1)
    return [left, releases.integer(raw[1], left + 1, high)]


def result(status, issuable, **details):
    return {"state": status, "issuable": issuable} | details


def unverified():
    return result("evidence_unavailable", False), []


def compile_answer(query, ranked, reader, channel, hidden, clock):
    decision, citations = decide(query, ranked, reader, channel, hidden, clock)
    eligible = {row["document"]: row for _, row in ranked}
    distinct = {row["document"]: row for row in citations}
    if any(eligible.get(name) != row for name, row in distinct.items()):
        raise RuntimeError("Citation must come from the visible evidence set")
    if len(distinct) > 64:
        return result("refinement_required", False), []
    if decision["issuable"] and not distinct:
        raise RuntimeError("An issuable decision requires at least one citation")
    return decision, list(distinct.values())


def union_spans(spans):
    """Coalesce ordered, half-open intervals for observed coverage and gap checks."""
    merged = []
    for left, right in sorted(spans):
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    return merged


def span_length(spans):
    return sum(right - left for left, right in spans)


def intersection(first, second):
    left, right = max(first[0], second[0]), min(first[1], second[1])
    return [left, right] if left < right else None


def diagnosis(metric, expected, observed, checks):
    return {"metric": metric, "expected": expected, "observed": observed,
            "failed": [name for name, valid in checks if not valid]}

KINDS = ("survey", "pattern-tile")
LANGUAGES = ("zh", "en", "fr")
CHANNELS = ("walking-guide", "visitor-desk")


def validate(raw):
    base = common_record(raw, ("fountain", "zone", "motif", "sheet", "kind", "tiles", "x", "y", "languages"))
    return base | {"fountain": releases.key(raw["fountain"]), "zone": releases.key(raw["zone"]),
                   "motif": releases.key(raw["motif"]), "sheet": releases.key(raw["sheet"]),
                   "kind": choice(raw["kind"], KINDS), "tiles": releases.integer(raw["tiles"], 1, 10000),
                   "x": interval(raw["x"], 0, 100), "y": interval(raw["y"], 0, 100),
                   "languages": keys(raw["languages"], lambda item: choice(item, LANGUAGES), 0)}


def query(raw):
    base = common_query(raw, ("fountain", "zone", "motif", "sheet", "language"))
    return base | {name: releases.key(raw[name]) for name in ("fountain", "zone", "motif", "sheet")} | {
        "language": choice(raw["language"], LANGUAGES)}


def search_fields(record):
    return [(record["fountain"], 5), (record["zone"], 6), (record["motif"], 7),
            (record["sheet"], 5), (" ".join(record["languages"]), 2)]


def relevance(question, row, clock):
    if any(question[name] != row[name] for name in ("fountain", "zone", "motif", "sheet")):
        return None
    return 10 + int(question["language"] in row["languages"])


def narrow(scored):
    return scored


def _area(box):
    return (box["x"][1] - box["x"][0]) * (box["y"][1] - box["y"][0])


def _measure(boxes):
    boundaries = sorted({edge for shape in boxes for edge in shape["x"]})
    covered = 0
    for left, right in zip(boundaries, boundaries[1:]):
        runs = [record["y"] for record in boxes if record["x"][0] <= left and right <= record["x"][1]]
        covered += (right - left) * span_length(union_spans(runs))
    return covered


def _inside(shape, outer):
    return all(outer[axis][0] <= shape[axis][0] < shape[axis][1] <= outer[axis][1] for axis in ("x", "y"))


def decide(question, ranked, reader, channel, hidden, clock):
    if channel not in CHANNELS or hidden or not ranked:
        return unverified()
    surveys = [row for _, row in ranked if row["payload"]["kind"] == "survey"]
    strips = [row for _, row in ranked if row["payload"]["kind"] == "pattern-tile"]
    sources = surveys + strips
    if len(surveys) != 1 or not strips:
        return result("pattern_register_incomplete", False, survey_count=len(surveys)), sources
    survey = surveys[0]["payload"]
    boxes = [row["payload"] for row in strips]
    summed = sum(_area(box) for box in boxes)
    observed = {"listed_tiles": sum(box["tiles"] for box in boxes), "box_tiles": summed,
                "unique_tiles": _measure(boxes), "out_of_zone": sum(not _inside(box, survey) for box in boxes)}
    observed["overlap_tiles"] = summed - observed["unique_tiles"]
    observed["survey_count_delta"] = observed["unique_tiles"] - survey["tiles"]
    expected = {"survey_tiles": survey["tiles"], "overlap_tiles": 0}
    metrics = diagnosis("motif-tile-conservation", expected, observed, [
        ("covered_count", observed["survey_count_delta"] == 0),
        ("duplicate_cells", observed["overlap_tiles"] == 0),
        ("strip_count", all(_area(box) == box["tiles"] for box in boxes)),
        ("scope_inside_zone", observed["out_of_zone"] == 0),
    ])
    if metrics["failed"]:
        return result("tile_register_mismatch", False, diagnostic=metrics), sources
    if not all(question["language"] in row["languages"] for row in [survey, *boxes]):
        return result("guide_language_unlicensed", False, diagnostic=metrics), []
    bounds = {axis: [min(row[axis][0] for row in boxes), max(row[axis][1] for row in boxes)] for axis in ("x", "y")}
    return result("motif_guide_ready", True, zone=question["zone"], motif=question["motif"], language=question["language"],
                  bounds=bounds, diagnostic=metrics), sources
