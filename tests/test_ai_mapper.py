"""The description reader: what it accepts from the model, and how it overrides a listing."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from deal_hunter import ai_mapper
from deal_hunter.ai_mapper import GatewayError, _apply, _build_prompt, _parse_reply, _validate, extract_batch
from deal_hunter.config import AIMapperCfg
from deal_hunter.models import Listing
from deal_hunter.repo.listings_repo import ListingsRepo

# yad2 byqu72k2: the seller left the street out, so the form gives only a building number.
KALANIT = (
    "למכירה בייצוג בלעדי - הכלנית, אור יהודה\n\nבפרויקט היוקרתי של יובלים קיימא המציע סביבת מגורים\n"
    'דירת 5.5 חדרים, 131 מ"ר בנוי + 12 מ"ר מרפסת, קומה 2, חניה ומחסן בטאבו'
)
KALANIT_ANSWER = {
    "street": "הכלנית", "project": "יובלים קיימא", "rooms": 5.5, "sqm_build": 131, "floor": 2,
    "balcony": True, "balcony_sqm": 12, "parking": True, "storage": True,
}


def _listing(desc: str = KALANIT, **kw) -> Listing:
    base = dict(
        source="yad2", source_id="byqu72k2", url="https://example.com/1", price=2_890_000,
        city="אור יהודה", neighborhood="קרית גיורא", house_number="1", listing_type="דירה",
        lat=32.03, lon=34.86, description=desc,
    )
    return Listing(**{**base, **kw})


def _read(listing: Listing, answer: dict) -> dict:
    fields = _validate(answer, listing)
    _apply(listing, fields)
    return fields


@pytest.fixture
def repo(tmp_path):
    with ListingsRepo(tmp_path / "t.db") as r:
        yield r


@pytest.fixture
def model(monkeypatch):
    """Replaces the HTTP call. `answers` maps a text fragment to that ad's answer."""
    monkeypatch.setenv("TOKENHARBOR_API_KEY", "k1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k2")

    class Model:
        def __init__(self):
            self.answers: dict[str, dict] = {}
            self.errors: dict[str, Exception] = {}
            self.calls: list[str] = []

        def complete(self, gateway, prompt):
            self.calls.append(gateway.model)
            if error := self.errors.get(gateway.model):
                raise error
            ads = json.loads(prompt[prompt.index("Ads:\n") + 5 :])
            results = [
                {"id": ad["id"], **answer}
                for ad in ads for part, answer in self.answers.items() if part in ad["text"]
            ]
            return "```json\n" + json.dumps({"results": results}, ensure_ascii=False) + "\n```"

    m = Model()
    monkeypatch.setattr(ai_mapper._Gateway, "complete", lambda gw, prompt: m.complete(gw, prompt))
    return m


CFG = AIMapperCfg(enabled=True)


# ---- what an answer does to the listing -------------------------------------


def test_description_fills_the_missing_street_project_and_details():
    l = _listing()
    _read(l, KALANIT_ANSWER)
    assert (l.street, l.house_number, l.project) == ("הכלנית 1", "1", "יובלים קיימא")
    assert l.address == "הכלנית 1, קרית גיורא, אור יהודה"
    assert (l.balcony_sqm, l.storage, l.parking) == (12, True, True)
    assert l.lat is not None


def test_description_overrides_the_form_fields():
    l = _listing('שטח הדירה כ-145 מ"ר + 20 מ"ר מרפסת. 2 חניות', sqm_build=165, parking_spots=1)
    _read(l, {"sqm_build": 145, "balcony_sqm": 20, "parking_spots": 2})
    assert (l.sqm_build, l.parking_spots, l.balcony) == (145, 2, True)
    assert l.price_per_sqm == round(l.price / 145)


def test_fields_the_text_omits_keep_the_source_value():
    l = _listing("הדירה גדולה מאוד ומיוחדת", rooms=5.0, floor=2, parking=True, parking_spots=2)
    _read(l, {"rooms": None})
    assert (l.rooms, l.floor, l.parking, l.parking_spots) == (5.0, 2, True, 2)


def test_a_different_street_drops_the_old_number_and_pin():
    l = _listing("קוטג בסמטת כינרת 55, אור יהודה", street="הכלנית 7", house_number="7")
    _read(l, {"street": "סמטת כינרת", "house_number": "55"})
    assert (l.street, l.house_number, l.lat, l.lon) == ("סמטת כינרת 55", "55", None, None)


def test_the_same_street_only_gains_the_number():
    l = _listing("למכירה בצפריר 9", street="שדרות צפריר", house_number="")
    _read(l, {"street": "צפריר", "house_number": "9"})
    assert (l.street, l.lat) == ("שדרות צפריר 9", 32.03)


def test_no_parking_in_the_text_beats_a_ticked_box():
    l = _listing("דירה יפה ללא חניה", parking=True, parking_spots=1)
    _read(l, {"parking": False})
    assert (l.parking, l.parking_spots) == (False, 0)


# ---- what is rejected -------------------------------------------------------


@pytest.mark.parametrize("answer", [
    {"sqm_build": 143},               # added up, not quoted
    {"street": "הרצל"},               # not in the text
    {"street": "אור יהודה"},          # the city
    {"project": "קרית גיורא"},        # the neighbourhood
    {"rooms": 999}, {"rooms": True}, {"floor": "גבוהה"}, {"storage": "כן"},
])
def test_unsupported_values_are_dropped(answer):
    assert _validate(answer, _listing(KALANIT + " קרית גיורא")) == {}


def test_house_number_must_follow_the_street():
    assert _validate({"street": "הכלנית", "house_number": "12"}, _listing()) == {"street": "הכלנית"}


@pytest.mark.parametrize("text, rooms, kept", [
    ("דירת 5.5 חדרים ענקית", 5.5, True), ("דירת 5ח במתחם", 5, True), ("7 חד' הכי גדולה", 7, True),
    ("דופלקס גג, 4 חדרי שינה וסלון", 4, False), ("דירת 5.5 חדרים", 5, False),
])
def test_rooms_need_a_total_in_the_text_not_a_bedroom_count(text, rooms, kept):
    assert ("rooms" in _validate({"rooms": rooms}, _listing(text))) is kept


def test_a_dunam_lot_is_accepted_without_its_digits():
    assert _validate({"lot_sqm": 500}, _listing("מגרש בגודל חצי דונם")) == {"lot_sqm": 500}


def test_floor_is_ignored_for_houses():
    l = _listing("קומה 1: מטבח וסלון", listing_type="בית פרטי/ קוטג'")
    assert _validate({"floor": 1}, l) == {}


def test_reply_without_json_raises():
    with pytest.raises(ValueError):
        _parse_reply("sorry")


def test_phone_numbers_are_not_sent():
    prompt = _build_prompt([_listing("דירה 131 מטר במחיר 2890000, טלפון 052-1234567 או 0521234567")])
    assert "1234567" not in prompt
    assert "131" in prompt and "2890000" in prompt


# ---- calls, cache, fallback -------------------------------------------------


def test_an_ad_is_read_once_until_its_text_changes(repo, model):
    model.answers = {"הכלנית": KALANIT_ANSWER}
    first = _listing()
    assert extract_batch([first], CFG, repo) == 1
    repo.upsert(first)

    again = _listing()
    assert extract_batch([again], CFG, repo) == 0
    assert (again.street, again.balcony_sqm) == ("הכלנית 1", 12)

    assert extract_batch([_listing(KALANIT + " מחיר חדש")], CFG, repo) == 1


def test_a_failed_read_keeps_the_previous_one_and_retries(repo, model):
    model.answers = {"הכלנית": KALANIT_ANSWER}
    first = _listing()
    extract_batch([first], CFG, repo)
    repo.upsert(first)

    model.errors = {CFG.model: GatewayError(500, "x"), CFG.fallback_model: GatewayError(500, "x")}
    changed = _listing(KALANIT + " מחיר חדש")
    extract_batch([changed], CFG, repo)
    assert changed.street == "הכלנית 1"
    repo.upsert(changed)

    model.errors = {}
    assert extract_batch([_listing(KALANIT + " מחיר חדש")], CFG, repo) == 1


def test_a_refusing_gateway_is_skipped_for_the_rest_of_the_run(repo, model):
    model.answers = {"הכלנית": KALANIT_ANSWER}
    model.errors = {CFG.model: GatewayError(429, "allowance spent")}
    listings = [_listing(source_id=str(i)) for i in range(3)]
    extract_batch(listings, CFG.model_copy(update={"batch_size": 1}), repo)
    assert model.calls == [CFG.model] + [CFG.fallback_model] * 3
    assert all(l.storage for l in listings)


def test_an_ad_missing_from_the_answer_is_not_cached(repo, model):
    model.answers = {"הכלנית": KALANIT_ANSWER}
    other = _listing("דירה אחרת לגמרי ומרווחת", source_id="other")
    extract_batch([_listing(), other], CFG, repo)
    assert other.ai_extract == {}


def test_disabled_or_without_keys_makes_no_calls(repo, model, monkeypatch):
    assert extract_batch([_listing()], AIMapperCfg(), repo) == 0
    monkeypatch.delenv("TOKENHARBOR_API_KEY")
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert extract_batch([_listing()], CFG, repo) == 0
    assert model.calls == []


def test_paid_models_are_refused():
    with pytest.raises(ValidationError):
        AIMapperCfg(model="deepseek-v4.1-flash")
