"""Wild Cards: the gates, the substance parser, the score and a whole sweep.

The benchmark is the watch the tab was built to find: a Forget split-seconds
chronograph, one of about 250, guilloché silver dial, 21k rotor. If a listing
like that does not come out on top, the tab is wrong.
"""

import json

import pytest

from gemhunter import wildcard
from gemhunter.storage import Storage


@pytest.fixture(scope="module")
def cfg():
    """The real presets/wildcard.yaml, so the tests track the file."""
    return wildcard.load_config_file()


def labels(signals, group=None):
    return {s["label"] for s in signals if group is None or s["group"] == group}


FORGET_TITLE = "Forget Rattrapante Chronograph Automatic Date 40mm Steel Bracelet"
FORGET_DESC = ("Double split chronograph, one out of approx 250 made. Hand made "
               "solid silver dial with gioshe finish, hand blued hands, "
               "21k gold rotor visible through the display back.")
FORGET_ASPECTS = {"Brand": "Forget", "Movement": "Mechanical (Automatic)",
                  "Case Size": "40 mm", "Features": "Chronograph, Date Indicator",
                  "Country/Region of Manufacture": "Switzerland"}


# --- config ------------------------------------------------------------------

def test_config_loads_and_weights_total_100(cfg):
    assert cfg["queries"], "presets/wildcard.yaml has no queries"
    assert all(q.get("q") for q in cfg["queries"])
    assert sum(cfg["weights"].values()) == 100
    assert cfg["price_min"] < cfg["price_max"]


def test_no_query_names_a_maker_the_gate_would_drop(cfg):
    # The net is attributes only. A query naming a known maker would be the
    # common road this tab exists to stay off.
    for q in cfg["queries"]:
        assert wildcard.title_verdict(q["q"], cfg) == "", q["q"]


# --- title gate --------------------------------------------------------------

@pytest.mark.parametrize("title, why", [
    ("Rolex Daytona 116520 Chronograph", "known maker: rolex"),
    ("Mens A. Lange & Sohne Datograph", "known maker: a. lange"),
    ("MB&F Legacy Machine", "known maker: mb&f"),
    ("Poljot Chronograph 3133", "blocked maker: poljot"),
    ("Guilloche Dial Ladies Automatic", "blocked word: ladies"),
    ("Women's Enamel Dial Watch", "blocked word: women's"),
    ("Swiss Chronograph Quartz Limited", "blocked word: quartz"),
])
def test_title_gate_drops(cfg, title, why):
    assert wildcard.title_verdict(title, cfg) == why


@pytest.mark.parametrize("title", [
    FORGET_TITLE,
    "Paul Picot Technicum Rattrapante Limited 045/250",
    # Whole words only: Colorado is not Rado, Senior is not Oris.
    "Colorado Estate Find Jump Hour Automatic",
    "Dubey & Schaldenbrand Aerodyn Chronometer",
])
def test_title_gate_keeps(cfg, title):
    assert wildcard.title_verdict(title, cfg) == ""


# --- substance ---------------------------------------------------------------

@pytest.mark.parametrize("spelling", [
    "guilloché", "guilloche", "guiloche", "guillioche", "gilloche",
    "guilloshe", "gioshe", "Guilloched", "engine-turned", "engine turned",
])
def test_guilloche_is_found_however_it_is_spelled(cfg, spelling):
    sig = wildcard.parse_substance(f"Swiss automatic {spelling} dial", "", {}, cfg)
    assert "Guilloché" in labels(sig, "craft")


def test_guilloche_does_not_match_ordinary_words(cfg):
    sig = wildcard.parse_substance("Gilt dial, original guild case, gold filled", "", {}, cfg)
    assert "Guilloché" not in labels(sig)


def test_the_forget_reads_as_everything_it_is(cfg):
    sig = wildcard.parse_substance(FORGET_TITLE, FORGET_DESC, FORGET_ASPECTS, cfg)
    assert {"Split-seconds chronograph", "Chronograph"} <= labels(sig, "complications")
    assert {"Guilloché", "Gold rotor", "Blued hands", "Hand made",
            "Silver dial", "Display back"} <= labels(sig, "craft")
    assert "Edition of 250" in labels(sig, "scarcity")
    assert {"Automatic", "Bracelet", "40mm", "Date"} <= labels(sig, "usability")


def test_a_signal_only_in_the_description_scores_less(cfg):
    in_title = wildcard.parse_substance("Rattrapante automatic", "", {}, cfg)
    in_desc = wildcard.parse_substance("Swiss automatic", "A rattrapante.", {}, cfg)
    pts = lambda sig: next(s["pts"] for s in sig if s["label"] == "Split-seconds chronograph")
    assert pts(in_desc) == pts(in_title) * cfg["description_factor"]


def test_tourbillon_only_counts_when_the_listing_says_swiss(cfg):
    assert "Tourbillon" not in labels(
        wildcard.parse_substance("Flying tourbillon automatic", "", {}, cfg))
    assert "Tourbillon" in labels(
        wildcard.parse_substance("Swiss made tourbillon automatic", "", {}, cfg))


@pytest.mark.parametrize("text, size", [
    ("Limited Edition No. 045/250", 250),
    ("limited to 99 pieces", 99),
    ("Limited edition of only 50", 50),
    ("one out of approx 250", 250),
    ("1 of 30 made", 30),
    ("only 500 ever produced", 500),
    ("Chronograph 12/100 automatic", 100),
])
def test_edition_size(text, size):
    found = wildcard.edition_size([("title", text)])
    assert found and found[0] == size, text


@pytest.mark.parametrize("text", [
    "Box and papers dated 10/2019",
    "Limited edition 2019 release",
    "Serviced 3/2024, runs well",
    "Reference 3706 chronograph",
])
def test_edition_size_ignores_dates_and_references(text):
    assert wildcard.edition_size([("title", text)]) is None


def test_negated_signals_do_not_count(cfg):
    sig = wildcard.parse_substance("Swiss automatic, not a chronograph, no date", "", {}, cfg)
    assert "Chronograph" not in labels(sig)
    # "finish" is not a negation here, whatever Reference Hunt does with it.
    sig = wildcard.parse_substance("Silver dial, guilloche finish, hand blued hands", "", {}, cfg)
    assert {"Guilloché", "Blued hands"} <= labels(sig)


# --- what the first live sweep got wrong (2026-11-16) -------------------------

def test_a_handmade_checkbox_is_not_craft(cfg):
    for value in ("No", "Yes"):
        sig = wildcard.parse_substance("Hanhart Pioneer flyback", "", {"Handmade": value}, cfg)
        assert "Hand made" not in labels(sig), value


def test_handmade_strap_is_not_a_handmade_watch(cfg):
    sig = wildcard.parse_substance(
        "Swiss regulator", "Comes on the original handmade leather strap.", {}, cfg)
    assert "Hand made" not in labels(sig)
    sig = wildcard.parse_substance("Swiss automatic", "Entirely hand made dial.", {}, cfg)
    assert "Hand made" in labels(sig)


def test_a_ticked_features_box_cannot_claim_a_big_complication(cfg):
    # A triple-date ETA 7751 whose seller ticked every calendar box.
    sig = wildcard.parse_substance(
        "DiBur Moonphase Triple Date Chronograph ETA 7751", "",
        {"Features": "Annual Calendar, Perpetual Calendar, Moon Phase, Alarm"}, cfg)
    assert not {"Perpetual calendar", "Annual calendar"} & labels(sig)
    # A small one still counts from the box, at specifics_factor.
    alarm = next(s for s in sig if s["label"] == "Alarm")
    assert alarm["where"] == "item specifics" and alarm["pts"] == 5 * cfg["specifics_factor"]
    # Said in the title, it is believed.
    sig = wildcard.parse_substance("Gerald Genta Perpetual Calendar Moonphase", "", {}, cfg)
    assert "Perpetual calendar" in labels(sig)


@pytest.mark.parametrize("desc", [
    "Whether a double rotor or a tourbillon, the Swiss brand offers a rich choice.",
    "The column wheel stands above it and the regulator is lettered A and R.",
])
def test_brand_blurbs_and_movement_parts_are_not_complications(cfg, desc):
    sig = wildcard.parse_substance("Swiss chronograph automatic", desc, {}, cfg)
    assert not {"Tourbillon", "Regulator"} & labels(sig)


def test_a_stated_run_replaces_the_bare_words(cfg):
    sig = wildcard.parse_substance("Limited edition 12/100 chronograph", "", {}, cfg)
    assert labels(sig, "scarcity") == {"Edition of 100"}


# --- obscurity ---------------------------------------------------------------

def test_obscurity_runs_from_full_to_nothing():
    f = wildcard.obscurity_fraction
    assert f(1, 400) == f(3, 400) == 1.0
    assert f(400, 400) == f(9000, 400) == 0.0
    assert 1.0 > f(10, 400) > f(50, 400) > f(200, 400) > 0.0
    assert f(None, 400) == 0.5


# --- detail gate -------------------------------------------------------------

def detail(**over):
    d = {"brand": "Forget", "text": FORGET_DESC, "aspects": dict(FORGET_ASPECTS),
         "listed": "", "feedback_pct": 100.0, "feedback_score": 400,
         "ag": False, "as_is_excerpt": ""}
    d.update(over)
    return d


def test_detail_gate(cfg):
    assert wildcard.detail_verdict(detail(), cfg) == ""
    assert wildcard.detail_verdict(detail(brand="Unbranded"), cfg) == "no maker named"
    # The title hid it; the Brand field did not.
    assert wildcard.detail_verdict(detail(brand="Breitling"), cfg) == "known maker: breitling"
    assert wildcard.detail_verdict(
        detail(aspects={"Movement": "Quartz"}), cfg) == "quartz"
    assert wildcard.detail_verdict(
        detail(aspects={"Country/Region of Manufacture": "China"}), cfg) == "made in china"
    assert wildcard.detail_verdict(
        detail(aspects={"Year Manufactured": "1940-1949"}), cfg) == "pre-1960"
    assert wildcard.detail_verdict(detail(feedback_pct=88.0), cfg) == "seller under 90%"


# --- a whole sweep, against a pretend eBay -----------------------------------

def summary(iid, title, price, auction=False):
    s = {"itemId": iid, "title": title, "itemWebUrl": f"https://ebay.test/{iid}",
         "buyingOptions": ["AUCTION"] if auction else ["FIXED_PRICE"],
         "price": {"value": str(price), "currency": "USD"},
         "seller": {"username": "estate", "feedbackScore": 400,
                    "feedbackPercentage": "100.0"},
         "itemLocation": {"country": "US"}, "conditionId": "3000",
         "condition": "Pre-owned"}
    if auction:
        s["currentBidPrice"] = {"value": str(price), "currency": "USD"}
        s["bidCount"] = 2
    return s


def item(brand, desc, aspects=None):
    return {"brand": brand, "description": desc,
            "localizedAspects": [{"name": k, "value": v}
                                 for k, v in ({"Brand": brand, **(aspects or {})}).items()],
            "seller": {"feedbackScore": 400, "feedbackPercentage": "100.0"}}


class PretendEbay:
    """Five listings and the live-listing counts of the makers behind them."""

    HITS = {
        "rattrapante": [
            summary("forget", FORGET_TITLE, 3200),
            summary("rolex", "Rolex Daytona rattrapante conversion", 9000),
            summary("hidden", "Navitimer style rattrapante chronograph automatic", 4000),
        ],
        "guiloche": [
            summary("forget", FORGET_TITLE, 3200),
            summary("plain", "Helvetia automatic guiloche dial", 1500),
            summary("picot", "Paul Picot Technicum Rattrapante Limited 045/250 "
                             "Automatic Chronograph", 2600, auction=True),
        ],
    }
    ITEMS = {
        "forget": item("Forget", FORGET_DESC, FORGET_ASPECTS),
        "hidden": item("Breitling", "A chronograph."),
        "plain": item("Helvetia", "Nice watch."),
        "picot": item("Paul Picot", "Split seconds, COSC chronometer."),
    }
    LIVE = {"Forget": 2, "Helvetia": 60, "Paul Picot": 45}

    def __init__(self):
        self.item_calls, self.count_calls, self.maker_searches = [], [], []

    # The Hand-finished lane's census: (maker, live listings) and their listings.
    CENSUS = []
    BY_CENSUS = {}

    def aspect_values(self, category, filters, aspect_filter):
        self.census_asks = getattr(self, "census_asks", []) + [aspect_filter]
        return {"Brand": list(self.CENSUS)}

    def search_summaries(self, query, category, filters, aspect_filter, max_pages):
        if "Movement:" in aspect_filter:    # a census fetch, several makers at once
            makers = aspect_filter.split("Brand:{")[1].rstrip("}").split("|")
            self.census_fetches = getattr(self, "census_fetches", []) + [makers]
            return [s for m in makers for s in self.BY_CENSUS.get(m, [])]
        if aspect_filter:           # a followed maker, searched by Brand
            maker = aspect_filter.split("Brand:{")[1].rstrip("}")
            self.maker_searches.append(maker)
            return list(self.BY_MAKER.get(maker, []))
        auction = any("AUCTION}" in f and "FIXED" not in f for f in filters)
        return [s for s in self.HITS.get(query, [])
                if ("AUCTION" in s["buyingOptions"]) == auction]

    BY_MAKER = {}

    def get_item(self, item_id):
        self.item_calls.append(item_id)
        return self.ITEMS[item_id]

    def count(self, query="", category="", filters=None, aspect_filter=""):
        brand = aspect_filter.split("Brand:{")[1].rstrip("}")
        self.count_calls.append(brand)
        return self.LIVE[brand]


@pytest.fixture
def swept(cfg, tmp_path):
    small = {**cfg, "queries": [{"q": "rattrapante"}, {"q": "guiloche"}]}
    client, storage = PretendEbay(), Storage(tmp_path / "wild.db")
    stats = wildcard.sweep(client, storage, small, now=1_000_000.0)
    yield small, client, storage, stats
    storage.close()


def test_sweep_keeps_the_unknowns_and_says_why_the_rest_went(swept):
    cfg, client, storage, stats = swept
    cards = wildcard.live_cards(storage, cfg, now=1_000_000.0)["items"]
    assert [c["id"] for c in cards] == ["forget", "picot"]
    assert stats["reasons"] == {"known maker": 2, "not enough substance": 1}
    # The Rolex was dropped on its title and never cost a getItem.
    assert "rolex" not in client.item_calls


def test_the_forget_comes_out_on_top_with_its_evidence(swept):
    cfg, _, storage, _ = swept
    top = wildcard.live_cards(storage, cfg, now=1_000_000.0)["items"][0]
    assert top["brand"] == "Forget" and top["brand_live"] == 2
    assert top["via"] == ["rattrapante", "guiloche"]
    assert top["score"] > 65
    rows = {r["label"]: r for r in top["breakdown"]}
    assert rows["Obscurity"]["pts"] == cfg["weights"]["obscurity"]
    assert rows["Complications"]["pts"] > 0 and rows["Scarcity"]["pts"] > 0
    assert round(sum(r["pts"] for r in top["breakdown"]), 1) == top["score"]
    assert all(s["snippet"] for s in top["signals"])


def test_a_second_sweep_reads_no_listing_and_counts_no_maker_twice(swept):
    cfg, client, storage, _ = swept
    client.item_calls.clear(), client.count_calls.clear()
    stats = wildcard.sweep(client, storage, cfg, now=1_000_600.0)
    assert client.item_calls == [] and client.count_calls == []
    assert stats["new"] == []           # nothing is new the second time
    assert stats["shown"] == 2


def test_first_sweep_reports_its_finds_as_new_best_first(swept):
    assert [c["id"] for c in swept[3]["new"]] == ["forget", "picot"]


def test_pass_hides_a_listing_and_restore_brings_it_back(swept):
    cfg, _, storage, _ = swept
    storage.wildcard_set_vote("forget", -1)
    live = wildcard.live_cards(storage, cfg, now=1_000_000.0)
    assert [c["id"] for c in live["items"]] == ["picot"]
    assert [c["id"] for c in live["passed"]] == ["forget"]
    storage.wildcard_set_vote("forget", 0)
    assert len(wildcard.live_cards(storage, cfg, now=1_000_000.0)["items"]) == 2


# --- taste: what hearts and passes teach -------------------------------------

def card(brand, title, *labels):
    return {"brand": brand, "title": title,
            "signals": [{"group": "complications", "label": l} for l in labels]}


def test_a_heart_lifts_what_resembles_it_and_a_pass_sinks_it():
    loved = card("Forget", "Forget Rattrapante Chronograph", "Split-seconds chronograph", "Chronograph")
    dull = card("Belvil", "Belvil Regulator Chronograph", "Regulator", "Chronograph")
    w = wildcard.taste_weights([(loved, 1), (dull, -1)])
    # On both piles, so it says nothing.
    assert "chronograph" not in w
    another = card("Paul Picot", "Paul Picot Rattrapante", "Split-seconds chronograph")
    pts, note = wildcard.taste_points(another, w, 10)
    assert pts > 0 and "split-seconds chronograph" in note
    pts, note = wildcard.taste_points(card("Nivrel", "Nivrel Regulator", "Regulator"), w, 10)
    assert pts < 0 and "like your passes" in note
    # The same maker again is the strongest signal of all.
    same = wildcard.taste_points(card("Forget", "Forget three-hander"), w, 10)[0]
    assert same >= wildcard.TASTE_MAKER


def test_taste_is_capped_and_silent_without_votes():
    loved = card("Forget", "Forget Rattrapante Perpetual Flyback Guilloche Enamel",
                 "Split-seconds chronograph", "Perpetual calendar", "Flyback")
    w = wildcard.taste_weights([(loved, 1)] * 5)
    assert max(w.values()) == wildcard.TASTE_FEATURE_CAP
    assert wildcard.taste_points(loved, w, 10)[0] == 10
    assert wildcard.taste_points(loved, {}, 10)[0] == 0.0


def test_hearting_reranks_the_tab_at_once_and_shows_why(swept):
    cfg, _, storage, _ = swept
    before = {c["id"]: c for c in wildcard.live_cards(storage, cfg, now=1_000_000.0)["items"]}
    assert all("taste" not in c for c in before.values())     # no votes, no row
    storage.wildcard_set_vote("forget", 1)
    live = wildcard.live_cards(storage, cfg, now=1_000_000.0)
    after = {c["id"]: c for c in live["items"]}
    assert live["votes"] == {"hearts": 1, "passes": 0}
    assert after["forget"]["liked"] is True
    # The Picot is a split-seconds chronograph too, so the heart lifts it.
    assert after["picot"]["score"] > before["picot"]["score"]
    row = after["picot"]["breakdown"][-1]
    assert row["label"] == "Your taste" and row["pts"] == after["picot"]["taste"]
    assert after["picot"]["base_score"] == before["picot"]["score"]
    # Votes never leak into what the sweep stored.
    assert round(sum(r["pts"] for r in after["picot"]["breakdown"]), 1) == after["picot"]["score"]


def test_a_heart_and_a_pass_are_exclusive(swept):
    cfg, _, storage, _ = swept
    storage.wildcard_set_vote("forget", 1)
    storage.wildcard_set_vote("forget", -1)
    live = wildcard.live_cards(storage, cfg, now=1_000_000.0)
    assert [c["id"] for c in live["passed"]] == ["forget"]
    assert live["votes"] == {"hearts": 0, "passes": 1}


# --- following the makers already found --------------------------------------

def test_found_makers_are_searched_by_name_on_the_next_sweep(swept):
    cfg, client, storage, stats = swept
    assert stats["makers_followed"] == 0 and client.maker_searches == []
    # A second Forget whose title has none of the net's words.
    client.BY_MAKER = {"Forget": [summary("forget2", "Forget automatic steel 38mm", 2500)]}
    client.ITEMS = {**client.ITEMS, "forget2": item(
        "Forget", "Flyback chronograph with perpetual calendar, one of 50.")}
    stats = wildcard.sweep(client, storage, cfg, now=1_000_600.0)
    assert sorted(client.maker_searches) == ["Forget", "Paul Picot"]
    assert stats["makers_followed"] == 2
    found = {c["id"]: c for c in wildcard.live_cards(storage, cfg, now=1_000_600.0)["items"]}
    assert found["forget2"]["via"] == ["maker: Forget"]
    assert found["forget2"]["followed"] is True
    assert found["forget"]["followed"] is False


def test_a_followed_maker_still_needs_substance_unless_hearted(swept):
    cfg, client, storage, _ = swept
    plain = summary("forget3", "Forget automatic steel 38mm", 2500)
    cheap = summary("forget4", "Forget automatic steel 36mm", 400)
    client.BY_MAKER = {"Forget": [plain, cheap]}
    client.ITEMS = {**client.ITEMS, "forget3": item("Forget", "A clean watch."),
                    "forget4": item("Forget", "A clean watch.")}
    wildcard.sweep(client, storage, cfg, now=1_000_600.0)
    ids = lambda t: {c["id"] for c in wildcard.live_cards(storage, cfg, now=t)["items"]}
    assert not {"forget3", "forget4"} & ids(1_000_600.0)
    # Heart the maker's watch: now everything of theirs is shown, cheap or plain.
    storage.wildcard_set_vote("forget", 1)
    wildcard.sweep(client, storage, cfg, now=1_001_200.0)
    assert {"forget3", "forget4"} <= ids(1_001_200.0)


def test_blocked_makers_are_not_followed_and_follow_max_caps_the_list(swept):
    cfg, client, storage, _ = swept
    storage.wildcard_block_brand("paul picot", "Paul Picot", True)
    assert [m["name"] for m in wildcard.followed_makers(storage, cfg)] == ["Forget"]
    assert wildcard.followed_makers(storage, {**cfg, "follow_max": 0}) == []
    storage.wildcard_block_brand("paul picot", "Paul Picot", False)
    storage.wildcard_set_vote("picot", 1)
    # A hearted maker goes to the front of the queue, ahead of rarer ones.
    assert [m["name"] for m in wildcard.followed_makers(storage, {**cfg, "follow_max": 1})] == ["Paul Picot"]


def test_blocking_a_maker_removes_it_now_and_on_later_sweeps(swept):
    cfg, client, storage, _ = swept
    storage.wildcard_block_brand("paul picot", "Paul Picot", True)
    assert [c["id"] for c in wildcard.live_cards(storage, cfg, now=1_000_000.0)["items"]] == ["forget"]
    stats = wildcard.sweep(client, storage, cfg, now=1_000_600.0)
    assert stats["reasons"].get("maker you blocked") == 1
    storage.wildcard_block_brand("paul picot", "Paul Picot", False)
    wildcard.sweep(client, storage, cfg, now=1_001_200.0)
    assert len(wildcard.live_cards(storage, cfg, now=1_001_200.0)["items"]) == 2


def test_a_listing_that_sells_drops_off_the_tab(swept):
    cfg, client, storage, _ = swept
    client.HITS = {"rattrapante": [summary("forget", FORGET_TITLE, 3200)]}
    wildcard.sweep(client, storage, cfg, now=1_000_600.0)
    assert [c["id"] for c in wildcard.live_cards(storage, cfg, now=1_000_600.0)["items"]] == ["forget"]


def test_makers_list_grows_rarest_first(swept):
    makers = swept[2].wildcard_makers()
    assert [(m["name"], m["live_count"]) for m in makers] == [("Forget", 2), ("Paul Picot", 45)]


def test_a_maker_with_hundreds_of_listings_is_not_a_wild_card(cfg, tmp_path):
    client, storage = PretendEbay(), Storage(tmp_path / "w.db")
    client.LIVE = {**client.LIVE, "Forget": cfg["known_over"] + 1}
    try:
        stats = wildcard.sweep(client, storage,
                               {**cfg, "queries": [{"q": "rattrapante"}]}, now=1_000_000.0)
    finally:
        storage.close()
    assert stats["shown"] == 0
    assert stats["reasons"]["known maker"] == 3


def test_digest_leads_with_the_best_new_card(swept):
    title, message, url = wildcard.build_digest(swept[3]["new"])
    assert title.startswith("Wild Cards: 2 new")
    assert message.index("Forget") < message.index("Paul Picot")
    assert url == "https://ebay.test/forget"
    assert json.dumps(swept[3]["new"])      # cards are plain JSON


# --- the Hand-finished lane: time-only manual watches, found with no keywords --

@pytest.mark.parametrize("text, label", [
    ("All bridges hand-bevelled and polished", "Anglage"),
    ("Beautiful anglage on the bridges", "Anglage"),
    ("black polished steel parts", "Black polish"),
    ("mirror polished screws throughout", "Black polish"),
    ("set in gold chatons", "Gold chatons"),
    ("swan-neck fine adjustment", "Swan-neck regulator"),
    ("hand engraved balance cock", "Engraved balance cock"),
    ("German silver three-quarter plate", "Three-quarter plate"),
    ("untreated German silver", "German silver"),
    ("free-sprung balance with Breguet overcoil", "Free-sprung balance"),
    ("frosted bridges", "Frosted finish"),
    ("movement entirely finished by hand", "Hand-finished movement"),
    ("hand-decorated calibre", "Hand-finished movement"),
])
def test_finishing_is_read_when_the_seller_knows(cfg, text, label):
    sig = wildcard.parse_substance("Swiss manual wind watch", text, {}, cfg)
    assert label in labels(sig, "finishing"), text


@pytest.mark.parametrize("text", [
    "Case is mirror polished, no scratches",
    "Hand finished leather strap included",
    "Polished bezel and lugs",
])
def test_finishing_ignores_cases_and_straps(cfg, text):
    sig = wildcard.parse_substance("Swiss manual wind watch", text, {}, cfg)
    assert not labels(sig, "finishing"), text


@pytest.mark.parametrize("title, aspects, desc, want", [
    ("Laine Kaleva", {"Movement": "Mechanical (Manual)"}, "", "manual"),
    ("Swiss Manual Wind 39mm", {}, "", "manual"),
    ("Swiss Hand-Wound Dress Watch", {}, "", "manual"),
    ("Swiss Dress Watch", {}, "Hand wound calibre, wind daily.", "manual"),
    ("Swiss Dress Watch", {}, "Comes with box and instruction manual.", ""),
    ("Swiss Dress Watch", {"Movement": "Mechanical (Automatic)"}, "", "automatic"),
    # Seen on the first live census: the box says one thing, the title another.
    ("Weiss 42mm Automatic Field Watch", {"Movement": "Mechanical (Manual)"}, "", ""),
])
def test_winding(title, aspects, desc, want):
    assert wildcard.winding(title, aspects, desc) == want


MANUAL_SHOW = {"Movement": "Mechanical (Manual)", "Caseback": "Exhibition"}


@pytest.mark.parametrize("title, aspects, lane", [
    ("Laine Kaleva 39mm", MANUAL_SHOW, "movement"),
    ("Laine Kaleva Moonphase Small Seconds", MANUAL_SHOW, "movement"),   # small complications fit
    ("Laine Chronograph", MANUAL_SHOW, "complications"),                 # a chronograph does not
    ("Laine Kaleva", {"Movement": "Mechanical (Manual)", "Caseback": "Solid"}, "complications"),
    ("Laine Kaleva", {"Movement": "Mechanical (Automatic)", "Caseback": "Exhibition"}, "complications"),
])
def test_lane(cfg, title, aspects, lane):
    d = {"aspects": aspects, "text": ""}
    sig = wildcard.parse_substance(title, "", aspects, cfg)
    assert wildcard.lane_for(title, d, sig, cfg)[0] == lane
    off = {**cfg, "lane": {**cfg["lane"], "enabled": False}}
    assert wildcard.lane_for(title, d, sig, off)[0] == "complications"


def test_movement_weights_total_100(cfg):
    assert sum(cfg["movement_weights"].values()) == 100


def test_accents_do_not_slip_past_the_gate(cfg):
    assert wildcard.title_verdict("Stührling Original Tourbillon", cfg) == "blocked maker: stuhrling"
    assert wildcard.title_verdict("A. Lange & Söhne 1815", cfg).startswith("known maker")


def test_a_russian_calibre_under_another_name_is_out(cfg):
    d = detail(brand="Shorokhoff", text="Powered by the Poljot 3133 calibre.",
               aspects={"Movement": "Mechanical (Manual)"})
    assert wildcard.detail_verdict(d, cfg) == "blocked movement: poljot"


def test_every_photo_is_kept():
    d = wildcard.read_detail({"image": {"imageUrl": "https://i.test/a/s-l1600.jpg"},
                              "additionalImages": [{"imageUrl": f"https://i.test/{n}/s-l1600.jpg"}
                                                   for n in range(20)]})
    assert d["images"][0] == "https://i.test/a/s-l1600.jpg" and len(d["images"]) == 16


def test_census_jobs_are_chunked_and_drop_known_makers(cfg):
    class Census:
        def aspect_values(self, category, filters, aspect_filter):
            self.asked = aspect_filter
            return {"Brand": [("OMEGA", 820), ("Not Specified", 30), ("Stührling", 2),
                              ("Gaga Milano", 6), ("Big & Co | Sons", 1)]
                             + [(f"Maker {n}", 5) for n in range(60)]}
    jobs, errors, calls = wildcard.movement_census(Census(), cfg, blocked={"maker 0"})
    assert calls == 1 and errors == []
    names = [n for j in jobs for n in j[3].split("Brand:{")[1].rstrip("}").split("|")]
    assert sorted(names) == sorted(f"Maker {n}" for n in range(1, 60))
    assert all(len(j[3].split("Brand:{")[1].split("|")) <= 25 for j in jobs)
    assert all("Movement:{Mechanical (Manual)}" in j[3] and "Caseback:{Exhibition}" in j[3] for j in jobs)


def manual_item(brand, desc="", **aspects):
    d = item(brand, desc, {"Movement": "Mechanical (Manual)", "Caseback": "Exhibition",
                           "Case Size": "39 mm", **aspects})
    d["image"] = {"imageUrl": f"https://i.test/{brand}/0/s-l1600.jpg"}
    d["additionalImages"] = [{"imageUrl": f"https://i.test/{brand}/{n}/s-l1600.jpg"} for n in (1, 2, 3)]
    return d


@pytest.fixture
def census_swept(cfg, tmp_path):
    class Census(PretendEbay):
        HITS = {}
        CENSUS = [("Laine", 2), ("Krieger", 9), ("OMEGA", 820), ("Stührling", 2)]
        BY_CENSUS = {
            "Laine": [summary("laine-silent", "Laine Kaleva 39mm Salmon Dial", 6800),
                      summary("laine-said", "Laine Ice Mint Dial 39mm", 7200)],
            "Krieger": [summary("krieger-cheap", "Krieger Dress Watch", 900),
                        summary("krieger-bid", "Krieger Dress Watch Manual", 300, auction=True)],
        }
        ITEMS = {
            "laine-silent": manual_item("Laine"),
            "laine-said": manual_item("Laine", "Hand-bevelled bridges, black polished steel "
                                      "parts, gold chatons, engraved balance cock."),
            "krieger-bid": manual_item("Krieger", "Nice watch, runs well."),
        }
        LIVE = {"Laine": 2, "Krieger": 9}
    client, storage = Census(), Storage(tmp_path / "census.db")
    stats = wildcard.sweep(client, storage, {**cfg, "queries": []}, now=2_000_000.0)
    yield cfg, client, storage, stats
    storage.close()


def test_the_census_finds_silent_hand_finished_candidates(census_swept):
    cfg, client, storage, stats = census_swept
    # Asked once, by field, never by name; the known makers were never fetched.
    assert len(client.census_asks) == 1 and "Brand" not in client.census_asks[0]
    assert sorted(m for f in client.census_fetches for m in f) == ["Krieger", "Laine"]
    assert stats["census_calls"] == 1 and stats["census_found"] == 3
    cards = {c["id"]: c for c in wildcard.live_cards(storage, cfg, now=2_000_000.0)["items"]}
    # The $900 Buy It Now was under the floor; the $300 auction was kept.
    assert set(cards) == {"laine-silent", "laine-said", "krieger-bid"}
    assert all(c["lane"] == "movement" for c in cards.values())
    assert all(c["via"] == [wildcard.CENSUS_VIA] for c in cards.values())


def test_what_the_seller_says_about_finishing_lifts_the_card(census_swept):
    cfg, _, storage, _ = census_swept
    items = wildcard.live_cards(storage, cfg, now=2_000_000.0)["items"]
    assert items[0]["id"] == "laine-said"
    said = {r["label"]: r for r in items[0]["breakdown"]}
    assert said["Finishing"]["pts"] > 0 and said["Movement on show"]["pts"] == 10
    silent = next(c for c in items if c["id"] == "laine-silent")
    rows = {r["label"]: r for r in silent["breakdown"]}
    assert rows["Finishing"]["pts"] == 0 and rows["Finishing"]["note"] == "nothing said"
    assert silent["score"] > 30          # still shown: the photos are the evidence
    assert round(sum(r["pts"] for r in silent["breakdown"]), 1) == silent["score"]


def test_hand_finished_cards_carry_every_photo(census_swept):
    cfg, _, storage, _ = census_swept
    card = next(c for c in wildcard.live_cards(storage, cfg, now=2_000_000.0)["items"]
                if c["id"] == "laine-silent")
    assert len(card["images"]) == 4 and card["image"].endswith("s-l500.jpg")


def test_the_census_is_read_before_the_keyword_net(census_swept):
    # Their titles promise nothing, so without the priority they would wait
    # behind every rattrapante in the backlog.
    cfg, client, _, _ = census_swept
    assert set(client.item_calls[:3]) == {"laine-silent", "laine-said", "krieger-bid"}
