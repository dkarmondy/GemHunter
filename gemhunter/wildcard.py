"""Wild Cards: watches nobody is searching for, found without naming them.

Every other search in this app starts from a name: a seller, a reference. That
is the road everyone else is on, and it ends at a Speedmaster. This one starts
from what a watch *is*:

1. The net (presets/wildcard.yaml → queries) is cast on attributes only —
   complications, craft words and their misspellings, movement suppliers,
   edition sizes — across the whole Wristwatches category.
2. The gate throws out every maker the market already knows, by name where the
   title gives it away and by measurement where it doesn't: eBay is asked how
   many live listings carry that Brand, and a maker with hundreds is not a
   wild card whoever they are.
3. What survives is scored on substance (what the watch has) and obscurity
   (how few of that maker are for sale), with the text each point came from.

These watches surface a few times a year, so this is a monitor rather than a
search: every sweep is written to SQLite, the tab shows the best of what is
live now, and the digest pushes when something new clears `alert_score`. The
makers it finds accumulate into a private list, which is the one list of
unknown watches that searching for does not make known.

Cost per sweep: two searches per query (Buy It Now and auction), up to
`pages` each; one getItem per listing never read before, capped at
`detail_per_sweep`; one count per maker not measured in `brand_ttl_days`.
A listing's description is read once and kept, so a quiet week costs little
more than the searches.

Two lanes share the tab. Complications is the net above. Hand-finished is for
time-only manual watches, where no word in the title says what the movement
is: it reads eBay's census of who makes manual watches with an exhibition
caseback (one call), drops every maker the gate knows, and fetches the rest by
Brand. A silent listing still qualifies there; finishing the seller does
describe (anglage, black polish, chatons, swan neck…) lifts it.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

from . import authguard
from . import hunt
from .config import load_config
from .ebay import EbayClient
from .knowledge import PROJECT_KEYWORDS
from .notify import Notifier
from .rarities import case_mm
from .storage import Storage

CONFIG_PATH = Path(__file__).resolve().parent.parent / "presets" / "wildcard.yaml"

BUY_NOW = "buyingOptions:{FIXED_PRICE|BEST_OFFER}"
AUCTION = "buyingOptions:{AUCTION}"
ANY_SALE = "buyingOptions:{FIXED_PRICE|BEST_OFFER|AUCTION}"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _fold(text: str) -> str:
    """Accents off, so "Stührling" meets the gate as "stuhrling"."""
    return "".join(c for c in unicodedata.normalize("NFKD", text or "")
                   if not unicodedata.combining(c))


def _word_re(words) -> re.Pattern | None:
    """One whole-word alternation; None when the list is empty."""
    words = sorted({_fold(str(w).strip()) for w in (words or []) if str(w).strip()})
    if not words:
        return None
    # \b fails beside punctuation ("women's", "mb&f"), so the boundary is
    # "not a letter or digit" on either side.
    body = "|".join(re.escape(w).replace(r"\ ", r"\s+")
                    for w in sorted(words, key=len, reverse=True))
    return re.compile(r"(?<![a-z0-9])(?:" + body + r")(?![a-z0-9])", re.I)


def load_config_file(path: Path | str = CONFIG_PATH) -> dict:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    cfg = dict(raw.get("settings") or {})
    cfg["weights"] = dict(raw.get("weights") or {})
    cfg["queries"] = [q if isinstance(q, dict) else {"q": str(q)}
                      for q in (raw.get("queries") or [])]
    cfg["known_brands"] = [str(b).lower() for b in (raw.get("known_brands") or [])]
    cfg["blocked_brands"] = [str(b).lower() for b in (raw.get("blocked_brands") or [])]
    cfg["blocked_countries"] = [str(c).lower() for c in (raw.get("blocked_countries") or [])]
    cfg["min_year"] = int(raw.get("min_year") or 0)
    cfg["_known"] = _word_re(cfg["known_brands"])
    cfg["_blocked"] = _word_re(cfg["blocked_brands"])
    cfg["_blocked_words"] = _word_re(raw.get("blocked_words"))
    cfg["_blocked_movements"] = _word_re(raw.get("blocked_movements"))
    cfg["lane"] = dict(raw.get("movement_lane") or {})
    cfg["movement_weights"] = dict(raw.get("movement_weights") or {})
    # hunt.summary_item wants these two off a preset.
    cfg["_parts"] = [re.compile(r"(?i)for parts|\bparts\b|not working|non.?running")]
    cfg.setdefault("home_country", "US")
    return cfg


def public_config(cfg: dict) -> dict:
    keys = ("price_min", "price_max", "known_over", "min_substance", "show",
            "ttl_hours", "alert_score", "weights", "movement_weights")
    out = {k: cfg.get(k) for k in keys}
    out["movement_lane"] = bool(cfg["lane"].get("enabled"))
    out["queries"] = len(cfg["queries"])
    return out


# ---------------------------------------------------------------------------
# The title gate: free, runs on every search hit.
# ---------------------------------------------------------------------------

def title_verdict(title: str, cfg: dict) -> str:
    """'' to keep the listing, else why it is not a wild card."""
    t = _fold(title or "")
    for key, why in (("_blocked_words", "blocked word"),
                     ("_blocked", "blocked maker"),
                     ("_known", "known maker")):
        rx = cfg.get(key)
        m = rx.search(t) if rx else None
        if m:
            return f"{why}: {m.group(0).lower()}"
    return ""


# ---------------------------------------------------------------------------
# Substance: what the watch has, each with the text it was read from.
#
# (label, points, pattern[, needs]). A group's points are summed and capped at
# its weight. `needs` is a second pattern that must appear somewhere in the
# listing before the first counts — a tourbillon under $15k is only worth
# points when the listing also says Swiss.
# ---------------------------------------------------------------------------

_SWISS = r"swiss|switzerland|suisse|gen[eè]ve|geneva"

COMPLICATIONS = [
    ("Split-seconds chronograph", 16,
     r"rattrapante|split[\s-]*seconds?|doppel[\s-]*chrono\w*|double[\s-]+chronograph"),
    ("Perpetual calendar", 16,
     r"perpetual\s+calend[ae]r|quanti[eè]me\s+perp[eé]tuel"),
    ("Repeater", 16,
     r"(?:minute|quarter|five[\s-]minute)[\s-]+repeater|r[eé]p[eé]tition\s+minutes?"),
    ("Equation of time", 10, r"equation\s+of\s+time|[eé]quation\s+du\s+temps"),
    ("Tourbillon", 10, r"tourbillon", _SWISS),
    ("Annual calendar", 9, r"annual\s+calend[ae]r|quanti[eè]me\s+annuel"),
    ("Triple calendar", 7,
     r"triple[\s-]+(?:date|calend[ae]r)|(?:complete|full)\s+calend[ae]r"
     r"|day[\s-]*date[\s-]*month|triple[\s-]*date"),
    ("Flyback", 7, r"fly[\s-]*back|retour\s+en\s+vol"),
    ("Jump hour", 7, r"jump(?:ing)?[\s-]+hours?|heures?\s+sautantes?"),
    ("Dead-beat seconds", 7, r"dead[\s-]*beat\s+seconds?|seconde\s+morte"),
    ("Chronograph", 6, r"chronograph\w*|\bchrono\b"),
    ("Regulator", 5, r"\br[eé]gulat(?:or|eur)\b"),
    ("Alarm", 5, r"\balarm\b|\br[eé]veil\b"),
    ("Moonphase", 4, r"moon[\s-]*phases?|phases?\s+de\s+lune"),
    ("Second time zone", 4,
     r"world[\s-]*time[rs]?|\bGMT\b|dual[\s-]+time|second\s+time[\s-]*zone"),
    ("Retrograde", 4, r"retrograde"),
    ("Power reserve display", 3,
     r"power[\s-]+reserve\s+(?:indicator|display|indication)|r[eé]serve\s+de\s+marche"),
    ("Big date", 2, r"big[\s-]+date|grande?\s+date|outsize\s+date"),
]

# Guilloché, as spelled by people who know (guilloché, guilloche) and by people
# who have only heard it said (guiloche, guillioche, gilloche, guilloshe, gioshe).
GUILLOCHE = (r"\bgu?il{1,2}i?o(?:ch|sh)[eé]?\w*|\bgioshe\w*"
             r"|engine[\s-]*turned|flinqu[eé]")

CRAFT = [
    ("Guilloché", 6, GUILLOCHE),
    ("Enamel dial", 6,
     r"grand\s+feu|cloisonn[eé]|champlev[eé]|(?:enamel(?:led)?|[eé]mail)\s+(?:\w+\s+)?dial"
     r"|dial\s+(?:in\s+|of\s+)?enamel"),
    ("Gold rotor", 6,
     r"(?:\d{2}\s*k(?:t|arat)?\.?\s+(?:\w+\s+){0,2}|solid\s+gold\s+|\bgold\s+)"
     r"(?:rotor|oscillating\s+weight|winding\s+mass)"
     r"|rotor\s+(?:in|of|is)\s+(?:solid\s+)?(?:\d{2}\s*k\w*\.?\s+)?gold"),
    ("Hand engraved", 5,
     r"hand[\s-]*engrav\w+|engraved\s+by\s+hand|engraved\s+(?:movement|rotor|dial)"),
    # Not the strap, the box or the buckle: "handmade leather strap" is on
    # half of eBay.
    ("Hand made", 4,
     r"hand[\s-]*(?:made|crafted|built)\b"
     r"(?!\s+(?:\w+\s+){0,2}(?:strap|band|bracelet|leather|box|buckle|pouch))"),
    ("Blued hands", 3,
     r"blued?\s+(?:steel\s+)?hands|(?:heat|flame|hand)[\s-]*blued"),
    ("Chronometer", 3, r"\bCOSC\b|chronom[eè]t(?:er|re)\b"),
    ("Silver dial", 3, r"(?:solid|sterling|massive)\s+silver\s+dial"),
    ("Display back", 2,
     r"(?:display|exhibition|sapphire|see[\s-]*through|glass)[\s-]+(?:case[\s-]*)?back"),
]

MOVEMENT = [
    ("Haute-horlogerie movement maker", 8,
     r"christophe\s+claret|renaud\s*(?:&|et|and)\s*papi|\bagenhor\b|\bchronode\b"
     r"|geneva\s+seal|poin[cç]on\s+de\s+gen[eè]ve"),
    ("Frédéric Piguet", 7,
     r"fr[eé]d[eé]ric\s+piguet|\bf\.\s*piguet\b|piguet\s+(?:cal\w*\.?\s*)?(?:1185|1150)\b"),
    ("Vaucher", 6, r"\bvaucher\b"),
    ("Minerva", 6, r"\bminerva\b"),
    ("El Primero", 6, r"el\s+primero"),
    ("Valjoux column wheel", 6,
     r"\bvaljoux\s+(?:cal\w*\.?\s*)?(?:72|22|23|88|90|92|726|730)\b"),
    ("Lemania", 5, r"\b(?:nouvelle\s+)?lemania\b"),
    ("Venus", 5, r"\bvenus\s+(?:cal\w*\.?\s*)?\d{3}\b"),
    ("La Joux-Perret / Jaquet", 5, r"la\s+joux[\s-]*perret|\bjaquet\b"),
    ("Column wheel", 5, r"column[\s-]*wheel|roue\s+[aà]\s+colonnes"),
    ("Micro-rotor", 5, r"micro[\s-]*rotor"),
    ("Dubois Dépraz", 4, r"dubois[\s-]*d[eé]praz"),
    ("In-house movement", 4,
     r"in[\s-]*house\s+(?:movement|cal\w+)|manufacture\s+(?:movement|cal\w+)"),
    ("Valjoux 7750 family", 2, r"\b(?:valjoux|eta)[\s-]*77\d\d\b|\b775\d\b"),
    ("Peseux / Unitas", 2, r"\b(?:peseux|unitas)\b"),
]

# How a movement was finished, in the words of a seller who knows. Scored in
# full by the Hand-finished lane; the Complications lane counts it as craft.
_PARTS = r"(?:movement|calibre|caliber|bridges?|plates?|wheels?|balance|cocks?|components?|parts)"
_BY_HAND = (r"(?:hand[\s-]*(?:finished|decorated|polished|chamfered|bevell?ed)"
            r"|(?:finished|decorated|polished|bevell?ed)\s+by\s+hand)")
FINISHING = [
    ("Hand-finished movement", 10,
     _BY_HAND + r"\s+(?:\w+\s+){0,3}?" + _PARTS
     + r"|" + _PARTS + r"\s+(?:[\w,]+\s+){0,5}?" + _BY_HAND),
    ("Anglage", 8,
     r"anglage|hand[\s-]*bevel\w*|polished\s+bevels?|(?:inward|internal|interior)\s+angles?"
     r"|(?:bevell?ed|chamfered)\s+(?:and\s+polished\s+)?(?:\w+\s+){0,2}?(?:edges?|bridges?|plates?|angles?)"),
    # Not "mirror polished case": a case is polished on every watch.
    ("Black polish", 8,
     r"black[\s-]*polish\w*|poli\s+noir|(?:mirror|specular)[\s-]*polish\w*\s+(?:\w+\s+){0,2}?"
     r"(?:screws?|steel\s+parts|components?|clicks?|springs?|levers?|cocks?|wheels?)"),
    ("Gold chatons", 6, r"\bchatons?\b"),
    ("Swan-neck regulator", 6, r"swan[\s-]*neck|col\s+de\s+cygne|schwanenhals"),
    ("Engraved balance cock", 6,
     r"engraved\s+balance\s+(?:cock|bridge)|(?:balance\s+)?cock\s+(?:is\s+)?(?:hand[\s-]*)?engraved"
     r"|hand[\s-]*engraved\s+cock"),
    ("Three-quarter plate", 5, r"three[\s-]*quarter\s+plate|3/4\s*plate|¾\s*plate|dreiviertel\w*"),
    ("German silver", 5, r"german\s+silver|maillechort|neusilber"),
    ("Free-sprung balance", 5,
     r"free[\s-]*sprung|screwed\s+balance|variable[\s-]+inertia|gyromax"
     r"|breguet\s+(?:overcoil|hairspring|balance\s+spring)"),
    ("Frosted finish", 4,
     r"frosted\s+(?:\w+\s+)?(?:bridges?|plates?|movement|finish)"
     r"|(?:bridges?|plates?)\s+(?:\w+\s+){0,2}frosted"),
    ("Côtes de Genève", 3,
     r"c[oô]tes\s+de\s+gen[eè]ve|geneva\s+(?:stripes|waves)|glash(?:ü|ue|u)tte\s+(?:ribbing|stripes)"),
    ("Perlage", 2, r"perlage|circular\s+graining"),
    ("Blued screws", 2, r"blued\s+screws"),
]

SCARCITY_WORDS = [
    ("One of a kind", 10,
     r"pi[eè]ce\s+unique|unique\s+piece|one[\s-]of[\s-]a[\s-]kind|\bprototype\b"),
    ("Limited edition", 4,
     r"limited\s+(?:edition|series|production|run)|[eé]dition\s+limit[eé]e"
     r"|\bnumbered\b|\bltd\.?\s+ed"),
]

USABILITY = [
    ("Automatic", 2, r"\bautomati[ck]\w*|self[\s-]*winding"),
    ("Serviced", 1, r"\b(?:recently\s+|freshly\s+|just\s+)?(?:serviced|overhauled)\b"),
]


def _compile(table):
    out = []
    for row in table:
        label, pts, pattern = row[0], row[1], row[2]
        needs = re.compile(row[3], re.I) if len(row) > 3 else None
        out.append((label, pts, re.compile(pattern, re.I), needs))
    return out


GROUPS = {
    "complications": _compile(COMPLICATIONS),
    "craft": _compile(CRAFT),
    "finishing": _compile(FINISHING),
    "movement": _compile(MOVEMENT),
    "scarcity": _compile(SCARCITY_WORDS),
    "usability": _compile(USABILITY),
}

# Edition size. Each pattern's last group is the size of the run.
_EDITION_RES = [re.compile(p, re.I) for p in [
    # "No. 045/250", "#12 of 100", "numbered 7/50", "limited edition 045/250"
    r"(?:n[o°º]\.?|#|number(?:ed)?|limited(?:\s+edition)?|edition|pieces?)\s*[:.]?\s*"
    r"\d{1,4}\s*(?:/|of|out\s+of)\s*(\d{1,4})\b",
    # "limited to 99", "limited edition of 250", "edition of only 50"
    r"(?:limited|edition|s[eé]rie)\b[^.\d]{0,25}?\b(?:to|of)\s+(?:only\s+|just\s+)?"
    r"(?:approx\w*\.?\s+|about\s+|around\s+)?(\d{1,4})\b",
    # "one of 250", "1 of approx 250", "one out of approximately 250"
    r"\b(?:one|1)\s+(?:out\s+)?of\s+(?:only\s+|just\s+)?"
    r"(?:approx\w*\.?\s+|about\s+|around\s+)?(\d{1,4})\b",
    # "only 250 made", "just 99 pieces"
    r"\b(?:only|just)\s+(\d{1,4})\s+(?:\w+\s+){0,2}"
    r"(?:made|produced|pieces|examples|units|built|exist)",
    # "250 pieces worldwide", "99 examples made"
    r"\b(\d{1,4})\s+(?:pieces|examples|units)\s+(?:were\s+|ever\s+)?"
    r"(?:made|produced|worldwide|only|in\s+total)",
]]
# A bare "045/250" with nothing to announce it: titles only, and only when it
# cannot be a date.
_BARE_FRACTION_RE = re.compile(r"(?<![\d/.])(\d{1,3})\s*/\s*(\d{2,4})(?![\d/])")


def _year_like(n: int) -> bool:
    return 1900 <= n <= 2099


def edition_size(texts: list[tuple[str, str]]):
    """(size, where, snippet) for the smallest stated production run, or None."""
    best = None
    for where, text in texts:
        if not text:
            continue
        found = []
        for rx in _EDITION_RES:
            for m in rx.finditer(text):
                found.append((int(m.group(m.lastindex)), m))
        if where == "title":
            for m in _BARE_FRACTION_RE.finditer(text):
                n, of = int(m.group(1)), int(m.group(2))
                if n <= of and of >= 10 and not _year_like(of):
                    found.append((of, m))
        for size, m in found:
            if size < 1 or _year_like(size):
                continue
            if best is None or size < best[0]:
                best = (size, where, hunt._snippet(text, m.start(), m.end()))
        if best:
            break       # the title's word beats the description's
    return best


def edition_points(size: int) -> int:
    if size <= 50:
        return 12
    if size <= 100:
        return 10
    if size <= 300:
        return 8
    if size <= 1000:
        return 5
    return 2


# "no chronograph", "not a limited edition", "without date". hunt._negated is
# not used here: it also treats "finish" as a negation (for "Case Finish:
# Polished"), which would throw out "guilloché finish, hand-blued hands".
_NEGATED_RE = re.compile(
    r"(?i)\b(?:not|never|no|non|without|isn.?t|hasn.?t|lacks?)\W+(?:\w+\W+){0,2}$")


def _negated(text: str, start: int) -> bool:
    return bool(_NEGATED_RE.search(text[max(0, start - 30):start]))


# Item specifics are checkboxes, and sellers tick them carelessly. Seen on the
# first live sweep: "Handmade: No" on a Hanhart, and "Perpetual Calendar"
# ticked under Features on a triple-date ETA 7751.
_ASPECT_NO = {"no", "none", "n/a", "na", "unknown", "does not apply",
              "not applicable", "not specified"}
_ASPECT_SKIP_RE = re.compile(r"(?i)^handmade$")
# A complication worth this much has to be claimed in the seller's own words
# (title or description); a ticked Features box alone does not count.
HEADLINE_PTS = 9
# Words that mean something else in a description: the regulator on a balance
# cock, the brand history that mentions a tourbillon, an alarm clock in the lot.
NOT_FROM_DESCRIPTION = {"Regulator", "Tourbillon", "Alarm", "Repeater"}


def _aspect_text(aspects: dict) -> str:
    return " · ".join(
        f"{k}: {v}" for k, v in (aspects or {}).items()
        if k and v and not _ASPECT_SKIP_RE.search(str(k))
        and str(v).strip().lower() not in _ASPECT_NO)


def _aspect(aspects: dict, pattern: str) -> str:
    for k, v in (aspects or {}).items():
        if re.search(pattern, k or "", re.I):
            return str(v or "")
    return ""


def parse_substance(title: str, description: str, aspects: dict, cfg: dict) -> list[dict]:
    """Every signal found: {group, label, pts, where, snippet}."""
    specifics = _aspect_text(aspects)
    texts = [("title", title or ""), ("item specifics", specifics),
             ("description", description or "")]
    everything = "\n".join(t for _, t in texts)
    desc_factor = float(cfg.get("description_factor", 0.5))
    factor = {"title": 1.0, "description": desc_factor,
              "item specifics": float(cfg.get("specifics_factor", 0.5))}
    out: list[dict] = []
    for group, table in GROUPS.items():
        for label, pts, rx, needs in table:
            if needs and not needs.search(everything):
                continue
            for where, text in texts:
                if where == "item specifics" and group != "usability" and pts >= HEADLINE_PTS:
                    continue
                if where == "description" and label in NOT_FROM_DESCRIPTION:
                    continue
                m = next((m for m in rx.finditer(text)
                          if not _negated(text, m.start())), None)
                if m:
                    out.append({
                        "group": group, "label": label, "where": where,
                        # Usability is plain fact (automatic, date): full
                        # points wherever it is stated.
                        "pts": round(pts * (1.0 if group == "usability" else factor[where]), 1),
                        "snippet": hunt._snippet(text, m.start(), m.end()),
                    })
                    break

    ed = edition_size(texts)
    if ed:
        size, where, snip = ed
        # A stated run replaces the bare words "limited edition".
        out = [s for s in out if s["label"] != "Limited edition"]
        pts = edition_points(size)
        out.append({"group": "scarcity", "label": f"Edition of {size}", "where": where,
                    "pts": round(pts * (desc_factor if where == "description" else 1), 1),
                    "snippet": snip, "edition": size})

    # Usability that needs more than a word match.
    plain = [("title", title or ""), ("description", description or "")]
    br = hunt.bracelet_status(plain, aspects or {})
    if br["status"] == "confirmed":
        out.append({"group": "usability", "label": "Bracelet", "pts": 2,
                    "where": br["where"], "snippet": br["snippet"]})
    size_text = _aspect(aspects, r"case\s+size") or ""
    mm = case_mm(size_text.lower()) or case_mm((title or "").lower())
    if mm is not None and 36 <= mm <= 42:
        out.append({"group": "usability", "label": f"{mm:g}mm", "pts": 2,
                    "where": "item specifics" if size_text else "title",
                    "snippet": size_text or (title or "")})
    features = _aspect(aspects, r"^features$|^complications?$")
    m = re.search(r"(?i)\bdate\b", features) or re.search(r"(?i)\bdate\b", title or "")
    if m:
        out.append({"group": "usability", "label": "Date", "pts": 1,
                    "where": "item specifics" if features and re.search(r"(?i)\bdate\b", features) else "title",
                    "snippet": features or (title or "")})
    full = hunt.parse_signals(title or "", description or "", aspects or {}, {})
    if full["full_set"]:
        ev = full["full_set_evidence"][0]
        out.append({"group": "usability", "label": "Box & papers", "pts": 2,
                    "where": ev["where"], "snippet": ev["snippet"]})
    return out


def title_substance(title: str, cfg: dict) -> float:
    """What the title alone promises. Decides who gets a getItem first."""
    sig = parse_substance(title, "", {}, cfg)
    return sum(s["pts"] for s in sig if s["group"] != "usability")


# ---------------------------------------------------------------------------
# Obscurity: how many of this maker are for sale right now.
# ---------------------------------------------------------------------------

def obscurity_fraction(live: int | None, known_over: int) -> float:
    """1.0 at three or fewer live listings, 0 at `known_over`, log scale between."""
    if live is None:
        return 0.5              # couldn't be measured: neither rewarded nor punished
    live = max(1, live)
    if live <= 3:
        return 1.0
    if live >= known_over:
        return 0.0
    return 1.0 - math.log(live / 3) / math.log(known_over / 3)


def brand_key(brand: str) -> str:
    return re.sub(r"\s+", " ", (brand or "").strip().lower())


def live_count(client: EbayClient, brand: str, category: str) -> int | None:
    """Live Wristwatches listings carrying this Brand. None if eBay won't say."""
    brand = (brand or "").strip()
    if not brand:
        return None
    # The aspect filter has its own punctuation; a name that uses any of it is
    # counted by keyword instead, which over-counts slightly — the safe side.
    if not re.search(r"[|,{}:\\]", brand):
        try:
            n = client.count(category=category, filters=[ANY_SALE],
                             aspect_filter=f"categoryId:{category},Brand:{{{brand}}}")
            return max(1, n)        # the listing we read it from is one
        except Exception:
            pass
    try:
        return max(1, client.count(query=f'"{brand}"', category=category,
                                   filters=[ANY_SALE]))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# The detail gate: what only the listing page can say.
# ---------------------------------------------------------------------------

_NO_BRAND = {"", "unbranded", "does not apply", "n/a", "na", "none", "unknown",
             "handmade", "custom", "no brand", "generic", "see description",
             "see photos", "swiss", "swiss made", "vintage"}
_YEAR_RE = re.compile(r"\b(1[89]\d\d|20[0-3]\d)\b")


def detail_verdict(detail: dict, cfg: dict) -> str:
    """'' to keep, else why this listing is out now its page has been read."""
    aspects = detail.get("aspects") or {}
    brand = detail.get("brand") or ""
    if brand_key(brand) in _NO_BRAND:
        return "no maker named"
    # The Brand field is the seller's own answer, so it gets the same gate the
    # title had.
    why = title_verdict(brand, cfg)
    if why:
        return why
    movement = _aspect(aspects, r"^movement$")
    if re.search(r"(?i)quartz|battery|solar|kinetic", movement):
        return "quartz"
    # A German name on a Poljot, a Swiss one on a Miyota: the calibre decides.
    rx = cfg.get("_blocked_movements")
    if rx:
        m = rx.search(_fold(" ".join([_aspect_text(aspects), detail.get("text", "")])))
        if m:
            return f"blocked movement: {m.group(0).lower()}"
    if re.search(r"(?i)women|girl|ladies", _aspect(aspects, r"^department$")):
        return "ladies"
    if re.search(r"(?i)pocket", _aspect(aspects, r"^type$")):
        return "pocket watch"
    country = _aspect(aspects, r"country").strip().lower()
    if country and country in cfg.get("blocked_countries", []):
        return f"made in {country}"
    years = [int(y) for y in _YEAR_RE.findall(_aspect(aspects, r"year\s+manufactured"))]
    if years and cfg.get("min_year") and max(years) < cfg["min_year"]:
        return f"pre-{cfg['min_year']}"
    pct = detail.get("feedback_pct")
    if detail.get("feedback_score") and pct is not None and pct < 90:
        return "seller under 90%"
    return ""


def read_detail(d: dict) -> dict:
    """The parts of a getItem response the scoring needs, small enough to keep."""
    desc = authguard._trim_boilerplate(authguard.strip_html(d.get("description") or ""))
    text = "\n".join(x for x in (d.get("shortDescription") or "",
                                 authguard.strip_html(d.get("conditionDescription") or ""),
                                 desc) if x)
    aspects = {a.get("name"): a.get("value")
               for a in (d.get("localizedAspects") or []) if a.get("name")}
    seller = d.get("seller") or {}
    try:
        pct = float(seller.get("feedbackPercentage") or 0)
    except (TypeError, ValueError):
        pct = None
    auth = authguard.classify(d)
    # Every photo, not just the first: on a time-only watch the movement shot
    # is often the only evidence, and it is rarely picture one.
    pics = [(d.get("image") or {}).get("imageUrl")] + [
        (a or {}).get("imageUrl") for a in (d.get("additionalImages") or [])]
    return {
        "brand": (d.get("brand") or aspects.get("Brand") or "").strip(),
        "images": [p for p in pics if p][:16],
        "text": text[:8000],
        "aspects": aspects,
        "listed": d.get("itemCreationDate") or "",
        "feedback_pct": pct,
        "feedback_score": int(seller.get("feedbackScore") or 0),
        "ag": auth["has_authenticity_guarantee"],
        "as_is_excerpt": auth["as_is_excerpt"],
    }


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

GROUP_LABELS = [("complications", "Complications"), ("obscurity", "Obscurity"),
                ("craft", "Craft"), ("scarcity", "Scarcity"),
                ("movement", "Movement"), ("price", "Price"),
                ("usability", "Usability")]
SUBSTANCE_GROUPS = ("complications", "craft", "movement", "scarcity")
# What a card's chips, the digest and the taste row read: substance plus how
# the movement was finished.
SIGNAL_GROUPS = SUBSTANCE_GROUPS + ("finishing",)

COMPLICATIONS_LANE, MOVEMENT_LANE = "complications", "movement"
COMPLICATION_PTS = {row[0]: row[1] for row in COMPLICATIONS}
MOVEMENT_LABELS = [("finishing", "Finishing"), ("obscurity", "Obscurity"),
                   ("craft", "Craft"), ("visible", "Movement on show"),
                   ("movement", "Calibre"), ("price", "Price"),
                   ("usability", "Usability")]

# Winding said outright. In a description the bare word "manual" is as often
# the instruction booklet as the movement, so there it must name the winding.
_WINDING_RE = (r"manual(?:ly)?[\s-]*(?:wind\w*|wound)|hand[\s-]*(?:wound|wind\w*)"
               r"|handaufzug|remontage\s+manuel|manaual")
_MANUAL_RE = re.compile(r"(?i)\bmanual\b|\bmanaual\b|" + _WINDING_RE)
_MANUAL_DESC_RE = re.compile(r"(?i)" + _WINDING_RE)
_AUTO_RE = re.compile(r"(?i)automati[ck]|self[\s-]*winding|auto[\s-]*wind")
_SEE_THROUGH_RE = re.compile(
    r"(?i)exhibition|display|sapphire|transparent|see[\s-]*through|glass|crystal|open")


def winding(title: str, aspects: dict, description: str = "") -> str:
    """'manual', 'automatic' or ''. The Movement field and the title must not
    disagree: the first live census found "Mechanical (Manual)" ticked on a
    watch whose own title said Automatic. The description only speaks when
    both are silent."""
    said = set()
    for rx, text in ((_MANUAL_RE, _aspect(aspects, r"^movement$")), (_MANUAL_RE, title or "")):
        manual, auto = rx.search(text), _AUTO_RE.search(text)
        if manual and not auto:
            said.add("manual")
        elif auto and not manual:
            said.add("automatic")
    if len(said) == 1:
        return said.pop()
    if said:
        return ""               # they disagree: trust neither
    manual, auto = _MANUAL_DESC_RE.search(description or ""), _AUTO_RE.search(description or "")
    return "manual" if manual and not auto else "automatic" if auto and not manual else ""


def movement_on_show(aspects: dict, signals: list[dict]) -> dict | None:
    """Evidence the movement can be seen: the Caseback field, or the words."""
    back = _aspect(aspects, r"^case\s*back$")
    if back and _SEE_THROUGH_RE.search(back) and not re.search(r"(?i)solid|closed", back):
        return {"where": "item specifics", "snippet": f"Caseback: {back}"}
    for s in signals:
        if s["label"] == "Display back":
            return {"where": s["where"], "snippet": s["snippet"]}
    return None


def lane_for(title: str, detail: dict, signals: list[dict], cfg: dict) -> tuple[str, dict | None]:
    """(lane, evidence the movement is on show). Hand-finished is a manual
    watch you can see into, with no complication worth `max_complication`
    or more: those are the Complications lane's."""
    lane = cfg.get("lane") or {}
    if not lane.get("enabled"):
        return COMPLICATIONS_LANE, None
    big = int(lane.get("max_complication") or 5)
    if any(s["group"] == "complications" and COMPLICATION_PTS.get(s["label"], 0) >= big
           for s in signals):
        return COMPLICATIONS_LANE, None
    wants = {str(w).lower() for w in (lane.get("winding") or ["manual"])}
    if winding(title, detail.get("aspects") or {}, detail.get("text", "")) not in wants:
        return COMPLICATIONS_LANE, None
    shown = movement_on_show(detail.get("aspects") or {}, signals)
    return (MOVEMENT_LANE, shown) if shown else (COMPLICATIONS_LANE, None)


def price_fraction(item: dict, cfg: dict) -> tuple[float, str]:
    total = item["price"] + (item.get("shipping") or 0)
    if item.get("is_auction"):
        # A live bid is not a price; half the points and no more.
        return 0.5, f"auction, ${total:,.0f} bid so far: scored at half"
    lo, hi = float(cfg["price_min"]), float(cfg["price_max"])
    if total <= lo:
        frac = 1.0
    elif total >= hi:
        frac = 0.0
    else:
        frac = 1.0 - math.log(total / lo) / math.log(hi / lo)
    return frac, f"${total:,.0f} in the ${lo:,.0f}–${hi:,.0f} band"


def score(item: dict, signals: list[dict], live: int | None, cfg: dict
          ) -> tuple[float, float, list[dict]]:
    """(score, substance points, breakdown rows)."""
    w = cfg["weights"]
    rows = {}
    for group, _ in GROUP_LABELS:
        # Finishing the seller describes counts as craft in this lane.
        mine = [s for s in signals if s["group"] == group
                or (group == "craft" and s["group"] == "finishing")]
        if group in ("obscurity", "price"):
            continue
        cap = float(w.get(group, 0))
        raw = sum(s["pts"] for s in mine)
        rows[group] = {"pts": min(cap, raw),
                       "note": ", ".join(s["label"] for s in mine) or "nothing found"}
    frac = obscurity_fraction(live, int(cfg.get("known_over") or 400))
    rows["obscurity"] = {
        "pts": float(w.get("obscurity", 0)) * frac,
        "note": ("maker's live listings could not be counted" if live is None
                 else f"{live:,} live listing{'s' if live != 1 else ''} for this maker")}
    pfrac, pnote = price_fraction(item, cfg)
    rows["price"] = {"pts": float(w.get("price", 0)) * pfrac, "note": pnote}
    breakdown = [{"label": label, "pts": round(rows[g]["pts"], 1), "note": rows[g]["note"]}
                 for g, label in GROUP_LABELS]
    substance = round(sum(rows[g]["pts"] for g in SUBSTANCE_GROUPS), 1)
    return round(sum(r["pts"] for r in breakdown), 1), substance, breakdown


def score_movement(item: dict, signals: list[dict], live: int | None,
                   shown: dict, cfg: dict) -> tuple[float, float, list[dict]]:
    """The Hand-finished lane: (score, finishing + craft + calibre, rows).

    A listing whose seller says nothing about the movement still scores on
    obscurity, price and being able to see in; what the seller does say about
    the finishing is most of the rest.
    """
    w = cfg.get("movement_weights") or {}
    rows = {}
    for group in ("finishing", "craft", "movement", "usability"):
        mine = [s for s in signals if s["group"] == group and s["label"] != "Display back"]
        rows[group] = {"pts": min(float(w.get(group, 0)), sum(s["pts"] for s in mine)),
                       "note": ", ".join(s["label"] for s in mine) or "nothing said"}
    rows["visible"] = {"pts": float(w.get("visible", 0)), "note": shown["snippet"][:60]}
    frac = obscurity_fraction(live, int(cfg.get("known_over") or 400))
    rows["obscurity"] = {
        "pts": float(w.get("obscurity", 0)) * frac,
        "note": ("maker's live listings could not be counted" if live is None
                 else f"{live:,} live listing{'s' if live != 1 else ''} for this maker")}
    pfrac, pnote = price_fraction(item, cfg)
    rows["price"] = {"pts": float(w.get("price", 0)) * pfrac, "note": pnote}
    breakdown = [{"label": label, "pts": round(rows[g]["pts"], 1), "note": rows[g]["note"]}
                 for g, label in MOVEMENT_LABELS]
    substance = round(sum(rows[g]["pts"] for g in ("finishing", "craft", "movement")), 1)
    return round(sum(r["pts"] for r in breakdown), 1), substance, breakdown


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------

MAKER_VIA = "maker: "       # how a followed-maker hit is labelled in `via`
CENSUS_VIA = "manual + exhibition caseback"
_ASPECT_UNSAFE = re.compile(r"[|,{}:\\]")


def movement_census(client: EbayClient, cfg: dict, blocked: set[str]
                    ) -> tuple[list[tuple], list[str], int]:
    """Search jobs for the Hand-finished lane, built from eBay's census.

    One call asks eBay who makes the watches matching the lane's Movement and
    Caseback fields in the price band. Every maker the gate knows, and every
    one he has blocked, is dropped; the rest are fetched by Brand, a couple of
    dozen per call. Nothing here names a watch: the census names the makers.
    """
    lane = cfg.get("lane") or {}
    if not lane.get("enabled"):
        return [], [], 0
    cat = str(cfg.get("category") or "31387")
    fields = []
    for key, name in (("movements", "Movement"), ("casebacks", "Caseback")):
        vals = [str(v) for v in (lane.get(key) or []) if not _ASPECT_UNSAFE.search(str(v))]
        if vals:
            fields.append(f"{name}:{{{'|'.join(vals)}}}")
    base = f"categoryId:{cat}," + ",".join(fields)
    floor = float(lane.get("census_price_min") or cfg["price_min"])
    band = [f"price:[{floor:g}..{cfg['price_max']}]", "priceCurrency:USD", ANY_SALE]
    try:
        census = client.aspect_values(cat, band, base)
    except Exception as exc:
        return [], [f"{CENSUS_VIA} census: {exc}"], 1
    known_over = int(cfg.get("known_over") or 400)
    makers = [(name, n) for name, n in census.get("Brand", [])
              if n and n <= known_over
              and brand_key(name) not in _NO_BRAND | {"not specified"}
              and brand_key(name) not in blocked
              and not title_verdict(name, cfg)
              and not _ASPECT_UNSAFE.search(name)]
    # A couple of dozen makers per call, kept under a page of results each.
    jobs, chunk, size = [], [], 0
    for name, n in sorted(makers, key=lambda m: m[1]):
        if chunk and (len(chunk) >= 25 or size + n > 180):
            jobs.append(chunk)
            chunk, size = [], 0
        chunk.append(name)
        size += n
    if chunk:
        jobs.append(chunk)
    cap = [f"price:[..{cfg['price_max']}]", "priceCurrency:USD", ANY_SALE]
    # Auctions at any bid; Buy It Now from the band's floor up.
    return ([(CENSUS_VIA, "", cap, base + ",Brand:{" + "|".join(c) + "}", 2, floor)
             for c in jobs], [], 1)


def followed_makers(storage: Storage, cfg: dict) -> list[dict]:
    """The makers each sweep also searches by name: every unblocked maker that
    has put a card on the tab, hearted ones first, then rarest first.

    Searching a list of unknown makers would be the common road if the list
    were anyone else's. This one is built here, from listings, and never
    leaves the database.
    """
    makers = [m for m in storage.wildcard_makers()
              if not m["blocked"] and (m["name"] or "").strip()]
    makers.sort(key=lambda m: (not m.get("hearted"),
                               m["live_count"] is None, m["live_count"] or 0))
    return makers[:int(cfg.get("follow_max") or 0)]


def _search(client: EbayClient, cfg: dict, makers: list[dict] | None = None,
            extra_jobs: list[tuple] | None = None) -> tuple[dict, list[str], int]:
    """{item id: (summary, [what found it])}, errors, search calls made."""
    cat = str(cfg.get("category") or "31387")
    pages = int(cfg.get("pages") or 2)
    floor = float(cfg["price_min"])
    band = [f"price:[{cfg['price_min']}..{cfg['price_max']}]", "priceCurrency:USD"]
    cap = [f"price:[..{cfg['price_max']}]", "priceCurrency:USD"]
    # (label, keyword, filters, aspect filter, pages, Buy It Now floor)
    jobs = []
    for q in cfg["queries"]:
        extra = ["searchInDescription:true"] if q.get("in_description") else []
        jobs.append((q["q"], q["q"], [BUY_NOW] + band + extra, "", pages, 0.0))
        if q.get("auctions", True):
            jobs.append((q["q"], q["q"], [AUCTION] + cap + extra, "", pages, 0.0))
    for m in makers or []:
        name = m["name"].strip()
        # One call per maker: both sale types, the floor applied afterwards.
        # A maker he has hearted is shown whatever the price.
        maker_floor = 0.0 if m.get("hearted") else floor
        if re.search(r"[|,{}:\\]", name):
            jobs.append((MAKER_VIA + name, f'"{name}"', [ANY_SALE] + cap, "", 1, maker_floor))
        else:
            jobs.append((MAKER_VIA + name, "", [ANY_SALE] + cap,
                         f"categoryId:{cat},Brand:{{{name}}}", 1, maker_floor))
    jobs.extend(extra_jobs or [])

    def run(job):
        label, query, filters, aspect, n, _ = job
        try:
            return job, client.search_summaries(query, cat, filters, aspect, n), None
        except Exception as exc:
            return job, [], f"{label}: {exc}"

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run, jobs))
    found: dict[str, tuple[dict, list[str]]] = {}
    errors = []
    for job, batch, err in results:
        label, bin_floor = job[0], job[5]
        if err:
            errors.append(err)
        for s in batch:
            iid = s.get("itemId")
            if not iid:
                continue
            if bin_floor and "AUCTION" not in (s.get("buyingOptions") or []) \
                    and hunt._money(s.get("price")) < bin_floor:
                continue
            if iid in found:
                if label not in found[iid][1]:
                    found[iid][1].append(label)
            else:
                found[iid] = (s, [label])
    if errors and not found:
        raise RuntimeError("; ".join(errors[:3]))
    return found, errors, len(jobs)


def build_item(summary: dict, via: list[str], detail: dict, live: int | None,
               cfg: dict) -> dict:
    """One card: the search hit, what its page said, and the score."""
    item = hunt.summary_item(summary, cfg)
    item.pop("signals", None)
    item.pop("parts", None)
    signals = parse_substance(item["title"], detail.get("text", ""),
                              detail.get("aspects") or {}, cfg)
    lane, shown = lane_for(item["title"], detail, signals, cfg)
    if lane == MOVEMENT_LANE:
        total, substance, breakdown = score_movement(item, signals, live, shown, cfg)
    else:
        total, substance, breakdown = score(item, signals, live, cfg)
    if detail.get("images"):
        item["image"] = re.sub(r"s-l\d+", "s-l500", detail["images"][0])
    blob = (item["title"] + " " + detail.get("text", "")[:1500]).lower()
    item.update({
        "lane": lane,
        "images": detail.get("images") or ([item["image"]] if item.get("image") else []),
        "via": via,
        "followed": any(v.startswith(MAKER_VIA) for v in via),
        "brand": detail.get("brand", ""),
        "brand_live": live,
        "listed": item["listed"] or detail.get("listed", ""),
        "ag": detail.get("ag", item["ag"]),
        "as_is_excerpt": detail.get("as_is_excerpt", ""),
        "project": item["condition_id"] == authguard.FOR_PARTS_CONDITION_ID
                   or any(k in blob for k in PROJECT_KEYWORDS),
        "signals": signals,
        "score": total,
        "substance": substance,
        "breakdown": breakdown,
    })
    return item


def sweep(client: EbayClient, storage: Storage, cfg: dict | None = None,
          now: float | None = None) -> dict:
    """Search, gate, read, measure, score, remember. Returns the run's stats.

    `stats["new"]` is the cards that qualified for the first time on this run,
    best first — the digest's material.
    """
    cfg = cfg or load_config_file()
    now = now or time.time()
    makers = followed_makers(storage, cfg)
    hearted_makers = {m["key"] for m in makers if m.get("hearted")}
    blocked_makers = storage.wildcard_blocked_brands()
    census_jobs, census_errors, census_calls = movement_census(client, cfg, blocked_makers)
    found, errors, calls = _search(client, cfg, makers, census_jobs)
    errors = census_errors + errors
    stats = {"ts": now, "found": len(found), "search_calls": calls + census_calls,
             "makers_followed": len(makers), "census_calls": len(census_jobs),
             "census_found": sum(1 for _, via in found.values() if CENSUS_VIA in via),
             "errors": errors, "reasons": {}, "detail_calls": 0,
             "brand_calls": 0, "pending": 0, "shown": 0}

    def reject(why: str) -> None:
        kind = why.split(":")[0]
        stats["reasons"][kind] = stats["reasons"].get(kind, 0) + 1

    known = storage.wildcard_rows(list(found))
    rows, todo = [], []
    for iid, (summary, via) in found.items():
        title = summary.get("title") or ""
        why = title_verdict(title, cfg)
        if why:
            reject(why)
            continue
        row = known.get(iid)
        detail = json.loads(row["detail"]) if row and row["detail"] else None
        if detail is None:
            # The census's finds say nothing in their titles, so they would
            # always be read last; they are few, so they are read first.
            todo.append((100.0 if CENSUS_VIA in via else title_substance(title, cfg), iid))
        rows.append([iid, summary, via, detail])

    # New listings get read best-promise-first, up to the sweep's budget.
    todo.sort(key=lambda t: -t[0])
    budget = [iid for _, iid in todo[:int(cfg.get("detail_per_sweep") or 120)]]

    def load(iid):
        try:
            return iid, read_detail(client.get_item(iid))
        except Exception:
            return iid, None

    with ThreadPoolExecutor(max_workers=4) as pool:
        fetched = dict(pool.map(load, budget))
    stats["detail_calls"] = len(budget)

    cat = str(cfg.get("category") or "31387")
    brand_ttl = float(cfg.get("brand_ttl_days") or 14) * 86400
    counts: dict[str, int | None] = {}
    upserts, new_cards, live_ids = [], [], []
    for iid, summary, via, detail in rows:
        if detail is None:
            detail = fetched.get(iid)
        if detail is None:
            stats["pending"] += 1       # over budget or the call failed: next sweep
            continue
        row = known.get(iid)
        why = detail_verdict(detail, cfg)
        key = brand_key(detail.get("brand", ""))
        if not why and key in blocked_makers:
            why = "maker you blocked"
        live = None
        if not why:
            if key not in counts:
                cached = storage.wildcard_brand(key)
                if cached and cached["live_count"] is not None \
                        and now - (cached["checked_at"] or 0) < brand_ttl:
                    counts[key] = cached["live_count"]
                else:
                    counts[key] = live_count(client, detail["brand"], cat)
                    stats["brand_calls"] += 1
                    storage.wildcard_set_brand(key, detail["brand"], counts[key], now)
            live = counts[key]
            if live is not None and live > int(cfg.get("known_over") or 400):
                why = f"known maker: {live:,} live listings"
        item = None
        if not why:
            item = build_item(summary, via, detail, live, cfg)
            # A maker he has hearted is shown whatever the watch has; every
            # other maker still has to bring something. The Hand-finished lane
            # has no floor: its whole point is the listing that says nothing.
            if item["lane"] != MOVEMENT_LANE \
                    and item["substance"] < float(cfg.get("min_substance") or 0) \
                    and key not in hearted_makers:
                why = "not enough substance"
        if why:
            reject(why)
        else:
            live_ids.append(iid)
            if not (row and row["status"] == "ok"):
                new_cards.append(item)
        upserts.append({
            "item_id": iid, "title": summary.get("title") or "",
            "brand": detail.get("brand", ""),
            "score": 0.0 if why else item["score"],
            "status": "excluded" if why else "ok", "why": why,
            "payload": "" if why else json.dumps(item),
            "detail": json.dumps(detail),
        })

    storage.wildcard_save(upserts, now)
    stats["shown"] = len(live_ids)
    new_cards.sort(key=lambda i: -i["score"])
    public = {k: v for k, v in stats.items()}
    storage.wildcard_set_meta("last_sweep", json.dumps(public))
    stats["new"] = new_cards
    return stats


# ---------------------------------------------------------------------------
# Taste: what the hearts and passes have taught. Worked out when the tab is
# read, not when eBay is swept, so a vote re-ranks the list at once.
#
# A card is reduced to features — its maker, each thing it was scored for, and
# the words of its title. A heart adds to each feature's weight, a pass takes
# away, so "chronograph", which is on cards of both kinds, ends up near zero
# and what actually separates the two piles carries the weight.
# ---------------------------------------------------------------------------

TASTE_STOP = {
    "watch", "watches", "wristwatch", "mens", "men", "men's", "gents", "with",
    "and", "the", "for", "from", "swiss", "made", "dial", "case", "steel",
    "stainless", "automatic", "auto", "vintage", "rare", "box", "papers",
    "limited", "edition", "new", "used", "pre", "owned", "mint", "nice",
}
_TASTE_TOKEN_RE = re.compile(r"[a-zà-ÿ0-9][a-zà-ÿ0-9.'-]{2,}")
# How much one vote on a card says about each kind of feature.
TASTE_MAKER, TASTE_SIGNAL, TASTE_WORD = 3.0, 1.0, 0.5
TASTE_FEATURE_CAP = 3.0     # one feature can only ever count this much


def taste_features(item: dict) -> dict[str, float]:
    """{feature: how much a vote on this card says about it}."""
    out: dict[str, float] = {}
    maker = brand_key(item.get("brand", ""))
    if maker:
        out["maker " + maker] = TASTE_MAKER
    for s in item.get("signals") or []:
        if s["group"] in SIGNAL_GROUPS and "edition" not in s:
            out[s["label"].lower()] = TASTE_SIGNAL
    maker_words = set(maker.split())
    for word in _TASTE_TOKEN_RE.findall((item.get("title") or "").lower()):
        if word not in TASTE_STOP and word not in maker_words and not word.isdigit():
            out.setdefault("“" + word + "”", TASTE_WORD)
    return out


def taste_weights(voted: list[tuple[dict, int]]) -> dict[str, float]:
    """Feature weights from (card, +1 heart / -1 pass) pairs."""
    weights: dict[str, float] = {}
    for item, vote in voted:
        for feature, w in taste_features(item).items():
            weights[feature] = weights.get(feature, 0.0) + vote * w
    return {f: max(-TASTE_FEATURE_CAP, min(TASTE_FEATURE_CAP, w))
            for f, w in weights.items() if w}


def taste_points(item: dict, weights: dict[str, float], cap: float) -> tuple[float, str]:
    """(points in [-cap, cap], the features that moved it most)."""
    hits = [(weights[f], f) for f in taste_features(item) if f in weights]
    if not hits:
        return 0.0, "nothing like what you have hearted or passed"
    pts = max(-cap, min(cap, sum(w for w, _ in hits)))
    hits.sort(key=lambda h: -abs(h[0]))
    liked = [f for w, f in hits if w > 0][:3]
    not_liked = [f for w, f in hits if w < 0][:2]
    note = "; ".join(x for x in (
        "like your hearts: " + ", ".join(liked) if liked else "",
        "like your passes: " + ", ".join(not_liked) if not_liked else "") if x)
    return round(pts, 1), note


def live_cards(storage: Storage, cfg: dict, now: float | None = None) -> dict:
    """What the tab shows: the last sweep's survivors, taste applied, best first."""
    now = now or time.time()
    raw = storage.wildcard_meta("last_sweep")
    stats = json.loads(raw) if raw else None
    voted = [(json.loads(r["payload"]), 1 if r["liked"] else -1)
             for r in storage.wildcard_voted()]
    weights = taste_weights(voted)
    cap = float(cfg.get("taste_max") or 0)
    items, passed = [], []
    if stats:
        new_secs = float(cfg.get("new_hours") or 48) * 3600
        for row in storage.wildcard_live(stats["ts"]):
            item = json.loads(row["payload"])
            item["first_seen"] = row["first_seen"]
            item["is_new"] = now - (row["first_seen"] or 0) < new_secs
            item["liked"] = bool(row["liked"])
            item["base_score"] = item["score"]
            if weights and cap:
                pts, note = taste_points(item, weights, cap)
                item["taste"] = pts
                item["score"] = round(item["score"] + pts, 1)
                item["breakdown"].append({"label": "Your taste", "pts": pts, "note": note})
            (passed if row["passed"] else items).append(item)
    items.sort(key=lambda i: -i["score"])
    return {"stats": stats, "items": items, "passed": passed,
            "makers": storage.wildcard_makers(),
            "votes": {"hearts": sum(1 for _, v in voted if v > 0),
                      "passes": sum(1 for _, v in voted if v < 0)}}


# ---------------------------------------------------------------------------
# The digest. Same contract as the Rarities one: silent unless something new
# turned up, and the very first run only seeds.
# ---------------------------------------------------------------------------

def _line(item: dict) -> str:
    what = ", ".join(s["label"] for s in item["signals"]
                     if s["group"] in SIGNAL_GROUPS)[:80]
    if item.get("lane") == MOVEMENT_LANE:
        what = ("Hand-finished lane · " + (what or "movement on show, nothing said"))[:80]
    price = f"${item['price']:,.0f}" + (" bid" if item.get("is_auction") else "")
    live = item.get("brand_live")
    return (f"{item['score']:g} · {item.get('brand') or '?'}"
            + (f" ({live} live)" if live is not None else "")
            + f" · {price}\n  {what}\n  {item['title'][:70]}")


def build_digest(cards: list[dict], lead: int = 5) -> tuple[str, str, str]:
    top = cards[0]
    title = (f"Wild Card: {top.get('brand') or 'unknown maker'} · {top['score']:g}"
             if len(cards) == 1 else
             f"Wild Cards: {len(cards)} new · best {top['score']:g}")
    body = [_line(c) for c in cards[:lead]]
    if len(cards) > lead:
        body.append(f"+{len(cards) - lead} more in the app")
    return title, "\n".join(body), top.get("url", "")


def run_digest(db_path: str, dry_run: bool = False, min_score: float | None = None) -> int:
    app = load_config()
    if not app.has_ebay_keys:
        raise RuntimeError("EBAY_CLIENT_ID / EBAY_CLIENT_SECRET are not set")
    client = EbayClient(app.ebay_client_id, app.ebay_client_secret,
                        app.marketplace, app.buyer_country, app.buyer_postal_code)
    cfg = load_config_file()
    storage = Storage(db_path)
    try:
        seeding = storage.wildcard_meta("last_sweep") is None
        stats = sweep(client, storage, cfg)
    finally:
        storage.close()
    print(f"[wildcard] {stats['found']} found · {stats['shown']} wild cards live · "
          f"{len(stats['new'])} new · {stats['pending']} still to read · "
          f"{stats['search_calls']}+{stats['detail_calls']}+{stats['brand_calls']} calls"
          + (f" · {len(stats['errors'])} queries failed" if stats["errors"] else ""))
    floor = float(cfg.get("alert_score") or 55) if min_score is None else min_score
    cards = [c for c in stats["new"] if c["score"] >= floor]
    if dry_run:
        for c in stats["new"][:10]:
            print(_line(c))
        return len(cards)
    if seeding:
        print("[wildcard] first sweep: seeded quietly; the next run reports what's new.")
        return 0
    if cards:
        title, message, url = build_digest(cards)
        app_notifier = Notifier(app.pushover_user_key, app.pushover_api_token)
        app_notifier.send_digest(title, message, url)
    return len(cards)


def main() -> None:
    parser = argparse.ArgumentParser(description="Wild Cards sweep and digest")
    parser.add_argument("--db", default="gemhunter.db")
    parser.add_argument("--dry-run", action="store_true",
                        help="sweep and print the new finds instead of pushing")
    parser.add_argument("--min-score", type=float, default=None,
                        help="push threshold (default: alert_score in wildcard.yaml)")
    args = parser.parse_args()
    count = run_digest(args.db, args.dry_run, args.min_score)
    print(f"[wildcard] {count} new find(s) at or over the alert score.")


if __name__ == "__main__":
    main()
