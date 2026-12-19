"""Trip agent: a timed, day-by-day plan that skips tourist traps, with a quoted reason for each stop.

Every place, quote, price and opening time comes from Wikivoyage, a guide written by travellers.
An AI model only reads the request (where, how long, who, budget, dates, likes). It never invents places.
"""
import asyncio
import base64
import hmac
import html
import json
import math
import os
import re
from difflib import SequenceMatcher, get_close_matches
import time
import unicodedata
import urllib.parse
import urllib.request
import zlib
from bisect import bisect
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from uuid import uuid4

from uagents import Agent, Context, Protocol
from uagents_core.contrib.protocols.chat import (
    ChatAcknowledgement,
    ChatMessage,
    MetadataContent,
    TextContent,
    chat_protocol_spec,
)

EXAMPLE = "4 days in Lisbon from 12 Jan, 2 adults, $1200 for everything, love food, no crowds"
INTRO = ("I plan trips for first-time visitors and skip the tourist traps. You get a timed plan for each day, "
         "with a quoted reason for every stop from the Wikivoyage travel guide, directions between stops, "
         "where to stay, and what to avoid.\n\n"
         f"Tell me where, how long, who is going, your budget and your dates. For example:\n\n{EXAMPLE}")
SMALL_TALK = re.compile(r"^\W*(?:hi|hello|hey|help|start|thanks?|thank you)\b|\bwho are you|\bhow do you work|"
                        r"\bwhat (?:can|do|are|were) you\b|\byou (?:were |are )?(?:created|made|built)\b", re.I)
TOTAL_SECONDS = 16  # Fetch.ai asks for a finished answer in under 20 seconds, and sending takes a moment too
MAX_DAYS = 7
FAMOUS = 40  # Wikipedia languages covering a place; the Colosseum has well over 100
WELL_KNOWN = 25  # under "no crowds" the AI never sees places this famous (Lisbon Cathedral has 32)
SEPARATE_MESSAGES = False  # ASI:One shows only the last reply to each message, so send the plan as one

agent = Agent()
# Wikimedia allows 10 requests a minute without a contact link, and 200 with one.
USER_AGENT = f"trip-agent/2.0 (https://agentverse.ai/agents/details/{agent.address}/profile)"

CONTRAST = re.compile(r"\b(?:respite|escape|break|refuge|relief|change|retreat|haven|away) from\b|\bunlike\b|\binstead of\b|"
                      r"\brather than\b|\bcompared (?:to|with)\b|\b(?:antidote|alternative) to\b", re.I)


class Warns:
    """A warning pattern that skips contrasts: "a respite from the overpriced bars nearby" praises the place."""
    def __init__(self, pattern):
        self.pattern, self.rx = pattern, re.compile(pattern, re.I)

    def search(self, text):
        return next((m for m in self.rx.finditer(text)
                     if not CONTRAST.search(re.split(r"[.!?;]", text[max(0, m.start() - 60):m.start()])[-1])), None)


TRAP = Warns(
    r"tourist[- ]trap|(?<!less )(?<!not )(?<!non-)\btouristy|\boverpriced|rip-?offs?\b|"
    r"(?:full of|packed with|overrun (?:with|by)|aimed at) (?:foreign )?tourists")
# Good enough reason to leave a place out of the plan, even if it is not strictly a trap.
AVOID = Warns(TRAP.pattern + r"|tour (?:groups|bus)|\bpolice\b|pointless|not worth|disappoint|\bscam|off[- ]limits|"
                r"(?:order|turn)\w* (?:people|visitors|tourists) away")
CROWDED = re.compile(r"food court|\bcrowd(?:s|ed)\b|\bbusy\b|\bqueues?\b|long lines?|\bpacked\b|tourist magnet|"
                     r"\bmost (?:popular|visited)\b", re.I)
# A dessert or coffee stop is no lunch or dinner unless the guide also mentions real meals there.
SNACK = re.compile(r"gelat|ice[- ]?cream|dessert|\bsweets\b|pastr(?:y|ies)|\bcakes?\b|bakery|patisserie|\bcoffee\b|\bcaf[eé]\b|"
                   r"chocolate|doughnut|donut|cr[eê]pe|waffle|parfait|\bsweet shop|confection", re.I)
MEAL = re.compile(r"lunch|dinner|\bmeals?\b|\bmenu\b|noodle|ramen|sushi|curry|cuisine|\bset\b|course|grill|"
                  r"burger|pizza|pasta|\brice\b|soup|seafood|steak|tapas|sandwich", re.I)
snack_only = lambda p: bool(SNACK.search(p["text"])) and not MEAL.search(p["text"])
# Listings with no price heading still say when they cost a lot; a tight budget skips those.
PRICEY = re.compile(r"michelin|pricey|expensive|upscale|high[- ]end|splurge|luxur|\bfine dining\b|not cheap|on the dear side", re.I)
QUIET = re.compile(r"\bquiet|peaceful|tranquil|\bcalm\b|serene|secluded|uncrowded|less crowded|not crowded|few(?:er)? (?:tourists|visitors|people)|"
                   r"off the beaten|hidden gem|away from the (?:crowds|tourist)", re.I)
LOCAL = re.compile(
    r"(?:popular|favou?rite|loved|crowded|full|frequented|visited)[^.]{0,25}\blocals\b|"
    r"locals['’]? favou?rite|local favou?rite|where (?:the )?locals|off the beaten|hidden gem|"
    r"less touristy|non-touristy|not touristy|few(?:er)? tourists|no tourists|away from the tourist|"
    r"undiscovered|overlooked", re.I)
WORLD_FAMOUS = re.compile(r"most famous|world[- ]famous|most visited|iconic", re.I)
CUISINE = re.compile(
    r"\b(american|arab|argentin|austrian|balinese|belgian|brazilian|british|catalan|chinese|cuban|czech|danish|"
    r"dutch|egyptian|english|ethiopian|french|georgian|german|greek|hungarian|indian|indonesian|iranian|irish|"
    r"israeli|italian|japanese|korean|lebanese|malaysian|mexican|mongolian|moroccan|nepali|norwegian|pakistani|"
    r"persian|peruvian|polish|portuguese|roman|romanian|russian|scottish|spanish|swedish|swiss|syrian|thai|"
    r"tibetan|turkish|ukrainian|vietnamese)", re.I)
CLOSED = re.compile(r"permanently closed|closed (?:down|for renovation|until)|no longer (?:open|exists)", re.I)
TIERS = ("Budget", "Mid-range", "Splurge")
TRIP_WORDS = re.compile(r"\b(?:trip|travel\w*|visit\w*|holiday|vacation|itinerary|days?|nights?|weeks?|weekend|going|go to|"
                        r"fly\w*|tour\w*|explore|stay|plan)\b", re.I)
NOT_A_PLACE = re.compile(r"(?:hate|avoid|no|not|without|love|like|want|prefer|budget|cheap|quiet|i\b|we\b|\d)", re.I)
LOW_BUDGET = re.compile(r"\b(?:low|small|tight|limited|student)[- ]budget|\bcheap(?:ly)?\b|\bon a budget\b|\bshoestring\b|\bbackpack", re.I)


# ---------- reading the guide ----------

def get_json(host, **params):
    url = f"https://{host}/w/api.php?" + urllib.parse.urlencode({**params, "format": "json", "formatversion": 2})
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=6) as response:
        return json.load(response)


ALIAS = {}  # plain(asked name) -> the guide's title, learnt from its redirects ("Cusco" -> "Cuzco"); outlives the page cache


def canon(name):
    return ALIAS.get(plain(name), name)


@lru_cache(maxsize=200)
def read_pages(titles):
    """Return {title: wikitext} in the order asked. One request for up to 50 titles."""
    data = get_json("en.wikivoyage.org", action="query", prop="revisions", rvprop="content",
                    rvslots="main", redirects=1, titles="|".join(titles[:50]))["query"]
    renamed = {r["from"]: r["to"] for key in ("normalized", "redirects") for r in data.get(key, [])}
    text = {p["title"]: p["revisions"][0]["slots"]["main"]["content"]
            for p in data.get("pages", []) if p.get("revisions")}
    found = {}
    for asked in titles:
        title = asked
        for _ in range(2):
            title = renamed.get(title, title)
        if title in text:
            found[title] = text[title]
            ALIAS[plain(asked)] = title
    return found


def clean(text):
    text = re.sub(r"\{\{\s*UNESCO\s*\}\}", "UNESCO World Heritage Site", text, flags=re.I)
    text = re.sub(r"<!--.*?-->|<ref.*?</ref>", "", text, flags=re.S)
    while True:
        shorter = re.sub(r"\{\{[^{}]*\}\}", "", text)
        if shorter == text:
            break
        text = shorter
    text = re.sub(r"\[\[(?:File|Image):[^\]]*\]\]", "", text)
    text = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]*)\]\]", r"\1", text)
    text = re.sub(r"\[https?://\S+ ?([^\]]*)\]", r"\1", text)
    text = re.sub(r"<[^>]+>|'{2,}", "", text)
    text = re.sub(r"\s+", " ", html.unescape(text))
    return re.sub(r" ([.,;:)])", r"\1", text).strip()


def sentences(text):
    return [s.strip() for s in re.split(r"(?<!\bSt\.)(?<!\bMt\.)(?<!\bDr\.)(?<!\be\.g\.)(?<!\bi\.e\.)(?<=[.!?])\s+(?=[A-Z])", text) if s.strip()]


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def price_tiers(wikitext):
    """[(position, tier)] from the guide's Budget / Mid-range / Splurge headings. A top-level heading ends a tier."""
    marks = []
    for heading in re.finditer(r"^(=+)\s*([^=\n]+?)\s*=+\s*$", wikitext, re.M):
        tier = next((t for t in TIERS if heading[2].lower().startswith(t.lower()[:3])), None)
        if tier or len(heading[1]) == 2:
            marks.append((heading.start(), tier))
    return marks


def listings(wikitext, city, area=None):
    """Parse {{see|name=...|lat=...}} blocks, which can hold nested links and templates."""
    places, marks = [], price_tiers(wikitext)
    geo = re.search(r"\{\{geo\|\s*([-\d.]+)\s*\|\s*([-\d.]+)", wikitext)
    for start in re.finditer(r"\{\{\s*(see|do|eat|drink|sleep)\s*(?=\|)", wikitext, re.I):
        depth, fields, piece, i = 1, [], "", start.end()
        while i < len(wikitext) and depth:
            two = wikitext[i:i + 2]
            if two in ("{{", "[["):
                depth, piece, i = depth + 1, piece + two, i + 2
            elif two in ("}}", "]]"):
                depth, piece, i = depth - 1, piece + (two if depth > 1 else ""), i + 2
            elif wikitext[i] == "|" and depth == 1:
                fields.append(piece)
                piece, i = "", i + 1
            else:
                piece, i = piece + wikitext[i], i + 1
        fields.append(piece)
        data = {k.strip().lower(): v.strip() for k, _, v in (f.partition("=") for f in fields)}
        before = bisect(marks, (start.start(), "~")) - 1
        place = {"kind": start.group(1).lower(), "city": city, "area": area or city,
                 "name": clean(data.get("name", "")), "text": clean(data.get("content", "")),
                 "lat": number(data.get("lat")), "lon": number(data.get("long")),
                 "wikidata": data.get("wikidata", ""), "image": clean(data.get("image", "")), "fame": 0, "edited": data.get("lastedit", "")[:4],
                 "tier": marks[before][1] if before >= 0 else None,
                 "hours": shorten(clean(data.get("hours", "")).strip(" ,;:"), 80),
                 "price": shorten(clean(data.get("price", "")).strip(" ,;:"), 80),
                 "addr": shorten(clean(data.get("address", "")).strip(" ,;:"), 80)}
        if (place["lat"] is None or place["lon"] is None) and place["kind"] in ("eat", "drink") and place["addr"] and geo:
            place.update(lat=float(geo[1]), lon=float(geo[2]), approx=True)  # no pin: found by its address, not placed on the map
        if place["name"] and len(place["text"]) > 30 and place["lat"] is not None \
                and place["lon"] is not None and not CLOSED.search(place["text"]):
            places.append(place)
    # a {{marker|name=..|type=do|lat=..|long=..}} pin is followed by its description on the same line
    for m in re.finditer(r"\{\{\s*marker\s*\|([^{}]*)\}\}([^\n]*)", wikitext, re.I):
        data = {k.strip().lower(): v.strip() for k, _, v in (f.partition("=") for f in m[1].split("|"))}
        kind, name, text = data.get("type", "").lower(), clean(data.get("name", "")), clean(m[2]).strip(" ,;:")
        text = f"{name} {text}" if text[:1].islower() else text  # "is a scenic lake..." reads as a sentence with its name
        if kind in ("see", "do", "eat", "drink") and name and len(text) > 30 and not CLOSED.search(text) \
                and number(data.get("lat")) is not None and number(data.get("long")) is not None:
            places.append({"kind": kind, "city": city, "area": area or city, "name": name, "text": text,
                           "lat": number(data["lat"]), "lon": number(data["long"]), "wikidata": data.get("wikidata", ""),
                           "image": "", "fame": 0, "edited": "", "tier": None, "hours": "", "price": ""})
    return places


def add_fame(places):
    """Fame = how many Wikipedia languages cover the place. A failure only loses the labels."""
    ids = list(dict.fromkeys(p["wikidata"] for p in places if re.fullmatch(r"Q\d+", p["wikidata"])))
    entities = {}
    for i in range(0, min(len(ids), 150), 50):  # Wikidata takes 50 at a time
        try:
            entities.update(get_json("www.wikidata.org", action="wbgetentities", props="sitelinks",
                                     ids="|".join(ids[i:i + 50]))["entities"])
        except (OSError, KeyError, ValueError):
            break
    for p in places:
        links = entities.get(p["wikidata"], {}).get("sitelinks") or {}
        p["fame"] = sum(1 for site in links if site.endswith("wiki"))
        p["wp"] = (links.get("enwiki") or {}).get("title", "") if isinstance(links.get("enwiki"), dict) else ""
        if WORLD_FAMOUS.search(p["text"]):
            p["fame"] = max(p["fame"], FAMOUS)


# ---------- understanding the message ----------

READ_PROMPT = """You read a traveller's request for a trip plan. Today is {today}.
Reply with one JSON object and nothing else, with exactly these keys:
place: the city or country they will visit, as a string; if it is misspelt, the real place whose spelling is closest; if they name several cities, the country they are in (and list those cities under cities)
days: number of days, as an integer
people: how many people travel in total, as an integer, counting the traveller and any children (a honeymoon is 2)
kids: true if children come along
budget: the budget for the whole group, as a number; if it is given per person ("each", "pp"), multiply it by people
currency: ISO code such as USD, EUR, INR
budget_covers: "whole trip" (stay, food, transport, tickets), "daily spending" (no stay), or "including flights"
start_date: the arrival date as YYYY-MM-DD; choose the next such date after today if no year is given
likes: short words for what they like, such as "food" or "art"
avoid: short words for what they want to avoid, such as "crowds"
must_see: names of specific places they want to visit for sure; a city or region ("the capital") goes under cities by its real name, not here;
  a famous site far from the cities (Machu Picchu, Angkor Wat) stays here, and its base town goes under cities
quiet: true if they want to avoid crowds or want calm places, else false
budget_level: "low", "mid" or "high" when they describe their budget in words (cheap, backpacking, luxury, money no object), else null
pace: "relaxed", "normal" or "packed" when they say how full the days should be, else null
limited_walking: true if someone in the group cannot walk much (older parents, small children, an injury)
search_terms: up to 8 words a travel guide would use for places they would enjoy, for example
  "they love dinosaurs" gives ["natural history", "paleontology", "fossils", "science museum"]
new_trip: only when there is an earlier message: true if the latest message asks for a different trip
  (another place) or is not about a trip at all, and then read only the latest message; false if it changes the earlier trip
If the (latest) message is not about planning a trip, set place to null.
suggest: only when they want a trip but name no city or country (only "somewhere warm", or a continent such as Europe):
  up to 4 real cities that best fit what they want and the season of their dates, best first; else []
cities: only when place is a country or region, your choice of where to stay, in travel order without doubling back,
  as [{{"name": "Kyoto", "days": 3}}] with days adding up to the trip; follow what they want to see or skip
  (for "the capital", name it); pick the places that best fit what they love and the season of their dates,
  not just the capital or the most famous city (snow in winter: a snowy northern or mountain city; beaches:
  the coast); on a short trip, one or two cities that fit best; [] when place is one city
arrive_time: "HH:MM" (24 h) when they say when they arrive on the first day ("we land at 4pm"), else null
leave_time: "HH:MM" (24 h) when they say when they leave on the last day ("flight home at 6pm"), else null
passport: the traveller's nationality as a 3-letter ISO code when they say it ("I'm Indian" gives "IND",
  "on a UK passport" gives "GBR"), else null
diet: food needs, such as "vegetarian", "vegan", "halal", "kosher", "gluten-free"; [] if none
language: the two-letter code of the language the (latest) message is written in, such as "en", "es", "hi"
quotes: {{"people": the exact words of the message that say who travels, "start_date": the exact words that give the date}},
  copied letter for letter, or null when the message does not say it
Use null (or [] for lists) for anything the traveller did not say. Never guess a number or a date (cities excepted).
If there are several messages, combine them; when they disagree, the latest one wins."""
MODELS = (  # (label, address, key setting, model setting, default model, seconds to wait)
    ("Groq", "https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY", "GROQ_MODEL", "qwen/qwen3.8-27b", 3),
    ("ASI:One", "https://api.asi1.ai/v1/chat/completions", "ASI_ONE_API_KEY", "ASI_ONE_MODEL", "asi1-mini", 4),
)
MODEL_SECONDS = 6  # both models together; the guide needs the rest of the 20 seconds
COVERS = ("whole trip", "daily spending", "including flights")
NUMBERS = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "ten": 10}
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
CURRENCIES = {"$": "USD", "dollar": "USD", "usd": "USD", "€": "EUR", "euro": "EUR", "eur": "EUR", "£": "GBP",
              "pound": "GBP", "gbp": "GBP", "₹": "INR", "rupee": "INR", "inr": "INR", "rs": "INR"}
STOP = (r"for|with|next|and|but|on|i|we|my|who|that|from|during|this|in|without|to|because|avoid\w*|skip\w*|no|"
        r"not|days?|nights?|weeks?|weekend|trip|please|solo|alone|where|which|is|it|before|around|about")
FILLER = set("""the and for with from that this trip trips travel plan want love like really never been have days day
week weeks tourist tourists trap traps avoid skip please country city place places places. first time some into
need help make itinerary visit going you can our are but not who how get all any has was had new one two three four
five six seven ten out off its adults adult people kids children budget everything whole total dollars euros
earlier message latest""".split()) | set(MONTHS)


def read_days(message):
    match = re.search(r"\b(\d+|" + "|".join(NUMBERS) + r")[\s-]*(day|night|week)", message, re.I)
    if match:
        count = int(match[1]) if match[1].isdigit() else NUMBERS[match[1].lower()]
        return max(1, count * (7 if match[2].lower() == "week" else 1))
    return 2 if re.search(r"\bweekend\b", message, re.I) else None


def read_places(message):
    """Guess place names, most likely first. The guide decides which ones are real."""
    name = rf"((?:(?!(?:{STOP})\b)[^\W\d_][\w'’.-]*\s*|\([\w ]+\)\s*){{1,5}})"
    after_word = re.findall(rf"(?=\b(?:to|in|visit|visiting|around|explore|exploring)\s+(?:the\s+)?{name})", message, re.I)
    anywhere = re.findall(rf"\b{name}", message, re.I)
    guesses = []
    for guess in after_word + anywhere:
        words = guess.split()
        for end in range(len(words), 0, -1):  # "Mexico City near the" -> also "Mexico City"
            part = " ".join(words[:end]).strip(" .-'’")
            guesses += [part, part.title()]
    return list(dict.fromkeys(g for g in guesses if len(g) > 2))[:50]


def named_place(message):
    """Every part of the place in "5 days in X" or "trip to X", longest first; [] if the message names none.

    Only these words are tried, so "rock climb" later in the message never becomes the village of Rock."""
    name = rf"((?:(?!(?:{STOP})\b)[^\W\d_][\w'’.-]*\s*){{1,4}})"
    match = re.search(rf"\b(?:\d+|{'|'.join(NUMBERS)})\s*(?:days?|nights?|weeks?)\s+(?:in|to|at|across|around|through)\s+(?:the\s+)?{name}"
                      rf"|\b(?:trip|holiday|vacation|going|heading|headed|travell?ing|flying)\s+(?:to|in)\s+(?:the\s+)?{name}",
                      message, re.I)
    if not match:
        return []
    words, parts = (match[1] or match[2]).split(), []
    for size in range(len(words), 0, -1):
        for begin in range(len(words) - size + 1):
            part = " ".join(words[begin:begin + size]).strip(" .-'’")
            parts += [part, part.title()]
    return list(dict.fromkeys(p for p in parts if len(p) > 2))


def spelled(names):
    """A misspelt place ("lisbn" -> Lisbon): (what they typed, guide titles), or (None, []).

    Only the start of the named words is tried, and a title must look like what they typed, so "k want" never becomes Kuwait."""
    words = names[0].split()
    for size in range(min(len(words), 3), 0, -1):
        typed = " ".join(words[:size])
        found = get_json("en.wikivoyage.org", action="opensearch", search=typed, limit=3, profile="fuzzy")[1]
        close = [t for t in found if SequenceMatcher(None, typed.lower(), t.lower()).ratio() >= 0.75]
        if close:
            return typed, close
    return None, []


def next_date(month, day, today):
    for year in (today.year, today.year + 1):
        try:
            found = date(year, month, day)
        except ValueError:
            return None
        if found >= today:
            return found


def read_by_rules(text, today):
    """Fallback when no AI model answers: simple patterns for the usual ways people write these."""
    request = {"place": None, "days": read_days(text), "people": None, "kids": bool(re.search(r"\bkids?\b|\bchild", text, re.I)),
               "budget": None, "currency": None, "covers": None, "start": None, "avoid": [], "must_see": [],
               "likes": [w for w in re.findall(r"[a-z]{3,}", text.lower()) if w not in FILLER],
               "quiet": bool(re.search(r"crowd|quiet|calm|peace", text, re.I)),
               "budget_level": "low" if LOW_BUDGET.search(text) else None}
    people = re.search(r"\b(\d+|" + "|".join(NUMBERS) + r")\s*(?:people|persons|adults|of us|travell?ers|friends|pax)\b", text, re.I)
    if people:
        request["people"] = int(people[1]) if people[1].isdigit() else NUMBERS[people[1].lower()]
    elif re.search(r"\b(?:solo|alone|by myself)\b", text, re.I):
        request["people"] = 1
    elif re.search(r"\b(?:couple|my (?:gf|bf|girlfriend|boyfriend|wife|husband|partner))\b", text, re.I):
        request["people"] = 2
    money = re.search(r"(\$|€|£|₹|\b(?:usd|eur|gbp|inr|rs)\.?)\s?(\d[\d,]*)|(\d[\d,]*)\s?(\$|€|£|₹|dollars?|euros?|pounds?|rupees?|usd|eur|gbp|inr)\b",
                      text, re.I)
    if money:
        request["budget"] = float((money[2] or money[3]).replace(",", ""))
        symbol = (money[1] or money[4]).lower().rstrip(".s")
        request["currency"] = CURRENCIES.get(symbol) or CURRENCIES.get(symbol + "s") or CURRENCIES.get(symbol[:1])
    if re.search(r"\b(?:everything|total|all[- ]in|whole trip|incl\w* (?:stay|hotel|accommodation))\b", text, re.I):
        request["covers"] = "whole trip"
    elif re.search(r"\b(?:spending money|per day|a day|daily|excluding (?:stay|hotel))\b", text, re.I):
        request["covers"] = "daily spending"
    wanted = re.search(r"\b(?:must[- ]sees?|must visit|have to see|want to see)\b:?\s+(.+?)(?:[.;!?]|$)", text, re.I | re.M)
    if wanted:
        request["must_see"] = [re.sub(r"^the\s+", "", w.strip(), flags=re.I) for w in re.split(r",|\band\b", wanted[1])
                               if w.strip() and not NOT_A_PLACE.match(w.strip())][:8]
    month = "|".join(MONTHS)
    when = re.search(rf"\b(\d{{4}})-(\d\d)-(\d\d)\b|\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({month})\w*|\b({month})\w*\s+(\d{{1,2}})\b", text, re.I)
    if when and when[1]:
        try:
            request["start"] = date(int(when[1]), int(when[2]), int(when[3]))
        except ValueError:
            pass
    elif when:
        name, day = (when[5], when[4]) if when[4] else (when[6], when[7])
        request["start"] = next_date(MONTHS.index(name.lower()[:3]) + 1, int(day), today)
    return request


def minutes_of(value):
    """Minutes after midnight from "HH:MM", else None."""
    found = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value or "").strip())
    return int(found[1]) * 60 + int(found[2]) if found and int(found[1]) < 24 and int(found[2]) < 60 else None


def tidy(data):
    """Keep only well-formed values from the model. Its reply is untrusted input."""
    def count(value, low, high):
        try:
            value = int(float(value))
        except (TypeError, ValueError):
            return None
        return value if low <= value <= high else None

    def words(value):
        return [str(w).strip()[:60] for w in value if str(w).strip()][:8] if isinstance(value, list) else []

    place, currency = data.get("place"), str(data.get("currency") or "").strip().upper()
    try:
        start = date.fromisoformat(str(data.get("start_date")))
    except ValueError:
        start = None
    budget = number(data.get("budget"))
    return {"place": place.strip()[:80] if isinstance(place, str) and place.strip() else None,
            "days": count(data.get("days"), 1, 60), "people": count(data.get("people"), 1, 30),
            "kids": data.get("kids") is True, "budget": budget if budget and budget > 0 else None,
            "currency": currency if re.fullmatch(r"[A-Z]{3}", currency) else None,
            "covers": data.get("budget_covers") if data.get("budget_covers") in COVERS else None,
            "start": start, "likes": words(data.get("likes")), "avoid": words(data.get("avoid")),
            "must_see": words(data.get("must_see")),
            "quotes": {k: str(v)[:80] for k, v in (data.get("quotes") or {}).items() if k in ("people", "start_date") and v}
            if isinstance(data.get("quotes"), dict) else {},
            "quiet": data.get("quiet") if isinstance(data.get("quiet"), bool) else None,
            "budget_level": data.get("budget_level") if data.get("budget_level") in ("low", "mid", "high") else None,
            "pace": data.get("pace") if data.get("pace") in ("relaxed", "normal", "packed") else None,
            "limited_walking": data.get("limited_walking") is True,
            "search_terms": words(data.get("search_terms")),
            "arrive": minutes_of(data.get("arrive_time")), "leave": minutes_of(data.get("leave_time")),
            "diet": words(data.get("diet")),
            "passport": str(data["passport"]).upper() if re.fullmatch(r"[A-Za-z]{3}", str(data.get("passport") or "")) else None,
            "language": str(data.get("language") or "").lower()[:2] if re.fullmatch(r"[a-zA-Z]{2}", str(data.get("language") or "")) else None,
            "new_trip": data.get("new_trip") if isinstance(data.get("new_trip"), bool) else None,
            "suggest": [c.strip()[:60] for c in data.get("suggest") or [] if isinstance(c, str) and c.strip()][:4]
            if isinstance(data.get("suggest"), list) else [],
            "cities": [(c.get("name").strip()[:60], count(c.get("days"), 1, 60)) for c in data.get("cities") or []
                       if isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"].strip()][:5]
            if isinstance(data.get("cities"), list) else []}


def ask_model(text, today):
    """(request, label) from the first model that answers, else (None, what went wrong)."""
    data, how = call_models(READ_PROMPT.format(today=today.isoformat()), text, 700, MODEL_SECONDS)  # cities, quotes and search terms make long answers
    return (tidy(data), how) if data else (None, how)


def call_models(system, user, max_tokens, budget, models=MODELS):
    """(JSON object, label) from the first model that answers in time, else (None, what went wrong)."""
    problems, deadline = [], time.monotonic() + budget
    for label, url, key_setting, model_setting, default, seconds in models:
        seconds = min(seconds, deadline - time.monotonic())
        if seconds < 1:
            problems.append(f"{label}: no time left")
            continue
        key = os.getenv(key_setting, "").strip()
        if not key:
            problems.append(f"{label}: no key")
            continue
        model = os.getenv(model_setting, "").strip() or default
        body = {"model": model, "temperature": 0, "max_tokens": max_tokens, "messages": [
            {"role": "system", "content": system}, {"role": "user", "content": user}]}
        if model.startswith("qwen/qwen3"):
            body["reasoning_effort"] = "none"  # answer straight away: no thinking pass, which would cost seconds
        request = urllib.request.Request(url, json.dumps(body).encode(), {
            "Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": USER_AGENT})
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=seconds) as response:
                left = (getattr(response, "headers", None) or {}).get("x-ratelimit-remaining-requests")
                reply = json.load(response)["choices"][0]["message"]["content"]
            reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.S)
            data = json.loads(re.search(r"\{.*\}", reply, re.S)[0])
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
            return data, f"{label} {model}, {time.monotonic() - started:.1f} s" + (f", {left} left today" if left else "") + \
                (f" (after {'; '.join(problems)})" if problems else "")
        except Exception as error:
            problems.append(f"{label}: {getattr(error, 'code', type(error).__name__)}")
    return None, "; ".join(problems)


def backed(request, field, said):
    """The model's value counts when it quotes words that really are in the message. A date quote must not be
    the trip length or the money ("5 days", "$900"), which a model can copy to dress up a made-up date."""
    flat = lambda t: " ".join(re.findall(r"\w+", t.lower()))
    parts = [flat(part) for part in re.split(r"\.\.\.|…", request.get("quotes", {}).get(field) or "")]
    if not any(parts) or any(f" {part} " not in f" {flat(said)} " for part in parts if part):
        return False  # every quoted piece ("my parents ... my sister is coming too") must be in the message
    if field != "start_date":
        return True
    rest = re.sub(r"\b(?:\d+|an?|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:days?|nights?|weeks?|weekends?)\b|"
                  r"[$€£₹]\s?\d[\d,.]*k?|\b\d[\d,.]*\s?k?\s?(?:usd|eur|gbp|inr|dollars?|euros?|pounds?|rupees?)\b",
                  " ", request["quotes"][field], flags=re.I)
    return bool(set(flat(rest).split()) - {"for", "in", "the", "of", "a", "around", "about", "budget", "trip", "total", "each"})


def read_request(text, today, earlier=""):
    """The AI's reading of the request. Returns (request, how it was read).

    `earlier` is the last plan's message: the AI decides whether the latest one changes it or starts a new trip.
    Code only checks what the AI cannot know for sure: dates in the past, and values with no words behind them.
    """
    request, how = ask_model(f"Earlier message: {earlier}\nLatest message: {text}" if earlier else text, today)
    if not request:  # no AI answered: the simple patterns are the emergency reader
        rules = read_by_rules(text, today)
        if earlier and not named_place(text):
            for key, value in read_by_rules(earlier, today).items():
                if rules[key] in (None, [], False):
                    rules[key] = value
        return rules, f"read by simple patterns ({how})"
    said = text if request.get("new_trip") else f"{earlier} {text}"
    if request["start"] and request["start"] < today:  # "early April" in December means next April
        try:
            request["start"] = request["start"].replace(year=today.year + (request["start"].replace(year=today.year) < today))
        except ValueError:  # 29 Feb
            request["start"] = None
    rules = read_by_rules(said, today)  # a reading the simple patterns agree with stands even when the AI's quote is off
    if request["start"] and not backed(request, "start_date", said) and request["start"] != rules["start"]:
        request["start"] = None  # no words behind the date: say "no dates yet" instead
    if request.get("arrive") is not None and not re.search(r"\b(land|arriv|get (in|there)|fly(ing)? in|flight|train|reach)", said, re.I):
        request["arrive"] = None  # a time with no travel words behind it is a guess
    if request.get("leave") is not None and not re.search(r"\b(leav|depart|fly(ing)? (out|home|back)|flight|train|check.?out)", said, re.I):
        request["leave"] = None
    if request["people"] and not backed(request, "people", said):
        request["people"] = rules["people"]  # no words behind the AI's group: the count in the words, else "I assumed 2 people"
    return request, f"read by {how}"


# ---------- money ----------

@lru_cache(maxsize=50)
def usd_rate(currency):
    """One unit of the currency in US dollars, from the European Central Bank via frankfurter.dev. None if unknown."""
    if currency == "USD":
        return 1.0
    url = "https://api.frankfurter.dev/v1/latest?" + urllib.parse.urlencode({"from": currency, "to": "USD"})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=3) as response:
            return float(json.load(response)["rates"]["USD"])
    except Exception:
        return None


# shortcut: one rough split and fixed dollar limits for every country; a cheap city gets fewer Splurge meals than it could
STAY_SHARE = {"whole trip": 0.45, "including flights": 0.3, "daily spending": 0.0}


def money_plan(request):
    """(nightly stay cap in the traveller's currency or None, meal tiers that fit, a line explaining it)."""
    if not request["budget"]:
        return None, TIERS, "No budget given, so I picked places from every price range."
    currency, covers = request["currency"] or "USD", request["covers"] or "whole trip"
    stay = request["budget"] * STAY_SHARE[covers] / request["days"] if STAY_SHARE[covers] else None
    rest = request["budget"] * (1 - STAY_SHARE[covers]) * (0.75 if covers == "including flights" else 1)
    per_day = rest / request["days"] / request["people"]
    rate = usd_rate(currency)
    if rate is None:
        return stay, TIERS, f"I could not convert {currency}, so I picked places from every price range."
    tiers = TIERS[:1] if per_day * rate < 35 else TIERS[:2] if per_day * rate < 90 else TIERS
    line = (f"Rough split: about {currency} {stay:,.0f} a night for the stay, and {currency} {per_day:,.0f} "
            f"a person a day for food, transport and tickets." if stay else
            f"About {currency} {per_day:,.0f} a person a day for food, transport and tickets.")
    return stay, tiers, f"{line} So I picked {' and '.join(t.lower() for t in tiers)} places to eat."


# ---------- choosing places ----------

def distance_km(a, b):
    rough = a.get("approx") or b.get("approx")  # a place with no map pin sits at its page's centre
    if rough and (a.get("approx") and b.get("approx") or a["lat"] is None or b["lat"] is None):
        return 1.5  # shortcut: two unpinned places are taken as a short ride apart; upgrade by geocoding the address
    dy = (a["lat"] - b["lat"]) * 111
    dx = (a["lon"] - b["lon"]) * 111 * math.cos(math.radians(a["lat"]))
    return max(1.5, math.hypot(dx, dy)) if rough else math.hypot(dx, dy)


def score(place, likes, quiet=False):
    text = f"{place['name']} {place['text']}".lower()
    points = (7 if quiet else 4) if LOCAL.search(text) else 0
    points += 2 * min(2, sum(1 for like in likes if re.search(rf"\b{re.escape(like.lower())}s?\b", text)))
    points += min(len(place["text"]), 400) / 200
    points -= (10 if quiet else 6) if place["fame"] >= FAMOUS else 0
    points -= 12 if quiet and CROWDED.search(text) and not LOCAL.search(text) else 0
    points -= 5 if place.get("foreign") else 0
    points -= 1 if place["edited"] and place["edited"] < "2020" else 0
    return points


def mark_foreign_food(places, text):
    """The cuisine the guide mentions most is the local one. Places that name another one first are foreign."""
    counts = Counter(c.lower() for c in CUISINE.findall(text))
    home = counts.most_common(1)[0][0] if counts else None
    for p in places:
        first = CUISINE.search(f"{p['name']} {p['text']}")
        p["foreign"] = p["kind"] in ("eat", "drink") and bool(first) and first[1].lower() != home


def load_city(title, wikitext):
    """Return (places, guide text). Big cities keep their places on district pages."""
    places, text = listings(wikitext, title), wikitext
    if min(sum(p["kind"] == kind for p in places) for kind in ("see", "eat")) < 5:
        districts = re.findall(rf"\[\[({re.escape(title)}/[^|\]#]+)", wikitext)
        if districts:  # Manhattan also lists "Upper West Side", not "Manhattan/..."; a page of whole boroughs (NYC) has no "City/" links
            districts += re.findall(r"region\d+name\s*=\s*\[\[([^|\]#]+)", wikitext)
        if districts:
            for page, body in read_pages(tuple(dict.fromkeys(districts))[:16]).items():
                places += listings(body, title, page.split("/", 1)[-1])  # a redirect can drop the "City/" part
                text += "\n" + body
    mark_foreign_food(places, text)
    add_fame(places)
    return places, text


def plain(name):
    return unicodedata.normalize("NFKD", name.split(" (")[0]).encode("ascii", "ignore").decode().lower().strip()


def choose_cities(wikitext, days, said="", prefer=(), avoid=(), weather=None):
    """For a country or huge city: the AI's cities (`prefer`, in travel order) when the guide has them,
    else the cities (or boroughs) the traveller named, else the first one listed, then the nearest ones."""
    section = re.search(r"==\s*(?:Cities|Cities and towns|Towns|Boroughs|Districts)\s*==(.*?)(?=\n==[^=]|\Z)", wikitext, re.S)
    if not section:
        return []
    names = [n for n in re.findall(r"\[\[([^|\]#:]+)", section[1])]
    pages = list(read_pages(tuple(dict.fromkeys(names))[:12]).items())
    if not pages:
        return []

    def enough(p):  # big cities keep their places on district pages ("Kyoto/Gion"), so count those too; a base needs meals
        found = listings(p[1], p[0])
        return len(found) >= 10 and sum(x["kind"] in ("eat", "drink") for x in found) >= 5 \
            or len(set(re.findall(rf"\[\[{re.escape(p[0])}/([^|\]#]+)", p[1]))) >= 3

    def spot(body):
        geo = re.search(r"\{\{geo\|\s*([-\d.]+)\s*\|\s*([-\d.]+)", body)
        return {"lat": float(geo[1]), "lon": float(geo[2])} if geo else None

    skipped = {p[0] for p in pages if plain(p[0]) in {plain(a) for a in avoid}}
    pages = [p for p in pages if p[0] not in skipped] or pages  # "skip Tokyo" leaves Tokyo out
    if not pages:
        return []
    if prefer:
        listed = {plain(t): (t, body) for t, body in pages}
        missing = tuple(n for n in prefer if plain(n) not in listed)
        found = {plain(t): (t, body) for t, body in read_pages(missing).items()} if missing else {}
        ours = [listed.get(plain(canon(n))) or found.get(plain(canon(n))) for n in prefer]
        ours = [c for c in dict.fromkeys(c for c in ours if c) if c[0] not in skipped
                and not re.search(r"\{\{\s*disamb", c[1], re.I) and enough(c)]
    else:
        ours = []
    named = [p for p in pages if re.search(rf"\b{re.escape(p[0].split(' (')[0])}\b", said, re.I)]
    first = (ours or named or pages)[0]
    start = spot(first[1])
    others = [p for p in pages if p != first and p not in named and p not in ours and enough(p) and spot(p[1])]
    if start:
        others.sort(key=lambda p: distance_km(start, spot(p[1])))
    if ours:  # the AI's cities, topped up with the nearest ones the guide covers when some have no guide
        ours += [p for p in named if p not in ours and enough(p)]  # the traveller named it, so it stays
        ours = [c for c in ours if not any(c[0].startswith(o[0] + "/") for o in ours)]  # "Lisbon/Belém" is part of Lisbon
        chosen = (ours + others)[:max(min(len(prefer), 4), min(len(ours), 4))]
    else:
        extra = 0 if days < 4 else 1 if days < 7 else 2
        chosen = ([first] + named[1:] + others)[:max(1 + extra, min(len(named), 3))]
    if weather:
        pool = [p for p in pages if p not in chosen and p[0] not in skipped and enough(p) and spot(p[1])]
        chosen = season_swap(chosen, pool, named, weather, spot)
    return travel_order(chosen, spot)


def travel_order(cities, spot):
    """Start where the first city is, then always go to the nearest next one, so the route never doubles back."""
    left, ordered = list(cities[1:]), cities[:1]
    while left:
        here = spot(ordered[-1][1])
        left.sort(key=lambda c: distance_km(here, spot(c[1])) if here and spot(c[1]) else 0)
        ordered.append(left.pop(0))
    return ordered


def name_words(text):
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return set(re.findall(r"\w{3,}", plain)) - {"the", "and"}


GENERIC = set("tower church museum palace castle square park garden gardens market bridge cathedral street "
              "monastery temple fort fortress beach old new city national".split())


def find_must_sees(names, places):
    """Match the traveller's must-sees to guide places by their words. Returns (found, not found)."""
    found, lost = [], []
    sights = [(p, name_words(p["name"]), name_words(p["name"] + " " + p["text"][:120]))
              for p in places if p["kind"] in ("see", "do")]
    for name in names:
        words = name_words(name)
        key = words - GENERIC or words
        matches = [(len(words & seen), p["fame"], p) for p, named, seen in sights if key <= named]
        if matches:
            found.append(max(matches, key=lambda m: m[:2])[2])
        else:
            lost.append(name)
    return list({p["name"]: p for p in found}.values()), lost


WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_NAME = r"(mon|tue|wed|thu|fri|sat|sun)\w*"
NIGHT_ONLY = re.compile(r"sunset|nightlife|night ?club|\bevening (?:show|only)|\bat night\b", re.I)


def days_in(text):
    found = set()
    for first, last in re.findall(rf"{DAY_NAME}(?:\s*[-–]\s*{DAY_NAME})?", text):
        a = WEEKDAYS.index(first)
        b = WEEKDAYS.index(last) if last else a
        found |= {(a + i) % 7 for i in range((b - a) % 7 + 1)}
    return found


RANGE = re.compile(r"\b(\d{1,2})(?:[:.h](\d{2}))?\s*([ap])?\.?m?\.?\s*(?:[-–]|to\b)\s*(\d{1,2})(?:[:.h](\d{2}))?\s*([ap])?", re.I)
SLOT_START = {"Morning": 9 * 60, "Lunch": 12 * 60, "Afternoon": 13 * 60, "Evening": 18 * 60 + 30, "Late": 22 * 60}
LATEST_OPEN = {"Morning": 11 * 60, "Lunch": 13 * 60 + 30, "Afternoon": 16 * 60, "Evening": 20 * 60, "Late": 23 * 60 + 30}
KINDS = {"Morning": ("see", "do"), "Afternoon": ("see", "do"), "Lunch": ("eat",), "Evening": ("eat", "drink"),
         "Late": ("drink", "do", "see", "eat")}


def open_ranges(hours, weekday):
    """[(open, close)] in minutes from the guide's hours for that weekday (every day if weekday is None)."""
    def minutes(hour, minute, half):
        hour = int(hour) % 12 + (12 if half and half.lower() == "p" else 0) if half else int(hour)
        return hour * 60 + int(minute or 0)
    found = []
    for part in re.split(r"[;,]", (hours or "").lower()):
        days = days_in(part)
        if "closed" in part or (days and weekday is not None and weekday not in days):
            continue
        for h1, m1, p1, h2, m2, p2 in RANGE.findall(part):
            start, end = minutes(h1, m1, p1), minutes(h2, m2, p2)
            found.append((start, end if end > start else end + 24 * 60))
    return found


def opens_at(hours, weekday):
    """Minutes after midnight when the guide says the place first opens that day, or None."""
    return min((start for start, _ in open_ranges(hours, weekday)), default=None)


def next_open(hours, weekday, after):
    """Earliest time at or after `after` when the place is open; None if the guide gives no hours; -1 if shut till close."""
    ranges = open_ranges(hours, weekday)
    if not ranges:
        return None
    return min((max(after, start) for start, end in ranges if end > after), default=-1)


def opens_too_late(place, slot, weekday):
    opening = next_open(place.get("hours"), weekday, SLOT_START[slot])
    return opening == -1 or (opening is not None and opening > LATEST_OPEN[slot])


def closed_on(hours, weekday):
    """True when the guide's hours say the place is shut that day ("closed Mon", "Every Saturday"). Unknown means open."""
    text = hours.lower()
    closed = re.search(r"closed ((?:(?:mon|tue|wed|thu|fri|sat|sun)\w*|[\s,&/–-]|and)+)", text)
    if closed and weekday in days_in(closed[1]):
        return True
    only = re.search(rf"\bevery ({DAY_NAME})", text)
    return bool(only) and weekday not in days_in(only[1])


def allowed(places, avoid=(), must=(), tiers=TIERS):
    """Drop traps, what the traveller avoids, and eating places above their budget. Must-sees stay."""
    must_names = {p["name"] for p in must}
    unwanted = re.compile("|".join(rf"\b{re.escape(w.lower())}" for w in avoid if not re.search(r"crowd|trap|tourist", w, re.I)) or "(?!)", re.I)
    places = [p for p in places if p["name"] in must_names or not (AVOID.search(p["text"]) or unwanted.search(p["text"]))]
    return [p for p in places if p["kind"] not in ("eat", "drink") or p["tier"] in tiers
            or not p["tier"] and ("Splurge" in tiers or not PRICEY.search(p["text"]))]


LUNCH_DETOUR_KM = 2  # more than this off the route between the stops around lunch: find a nearer place


def plan_days(places, days, likes, avoid=(), must=(), tiers=TIERS, quiet=False, start=None, ai=(), relaxed=False, reach=6):
    """Each day: the AI's picks (`ai`: one {slot: place} per day) where they pass the checks, else
    start at the best sight left (or a must-see), then take good places near it."""
    must_names = {p["name"] for p in must}
    places = allowed(places, avoid, must, tiers)
    ok = {p["name"] for p in places} | must_names
    ranked = sorted(places, key=lambda p: -score(p, likes, quiet))
    ai_sights = {s[1]["name"] for d in ai for s in d if s[1] and s[0] in ("Morning", "Afternoon", "Late")}
    waiting = [p for p in must if p["name"] not in ai_sights]  # must-sees the AI already placed keep its day
    used, plan = {p["name"] for p in waiting}, []

    def fits(p, slot):  # no distance check: the AI only sees this day's city, and a far sight beats an empty slot
        return p["kind"] in KINDS[slot] and p["name"] in ok \
            and not (weekday is not None and closed_on(p["hours"], weekday)) and not opens_too_late(p, slot, weekday) \
            and not (quiet and p["name"] not in must_names and CROWDED.search(p["text"]) and not LOCAL.search(p["text"])) \
            and not (slot in ("Morning", "Lunch", "Afternoon") and NIGHT_ONLY.search(p["text"])) \
            and not (slot in ("Lunch", "Evening") and p["kind"] == "eat" and snack_only(p))

    def shaped(given, skipped):
        """The AI's own day: its stops, times and lengths where they pass the checks; meals filled in if missing."""
        stops, anchor = [], None
        if waiting and not any(p["name"] in must_names for _, p, *_ in given):
            anchor = waiting.pop(0)
            stops.append(("Morning", anchor))
        for slot, p, at, stay in given:
            if p["name"] in used:
                continue
            if fits(p, slot):
                used.add(p["name"])
                stops.append((slot, dict(p, _at=None if p.get("_far_m") else at, _stay=stay or p.get("_stay"))))
                anchor = anchor or (p if p["kind"] in ("see", "do") else None)
            elif p["name"] in must_names:  # closed that day: the next free morning takes it
                used.add(p["name"])
                waiting.append(p)
        if not any(w in ("Morning", "Afternoon") for w, _ in stops):
            first = take(("see", "do"), anchor, daytime=True, slot="Morning", hub=not anchor)
            stops += [("Morning", first)] if first else []
        if not stops:
            return []
        anchor = anchor or stops[0][1]
        if not relaxed and sum(w in ("Morning", "Afternoon") for w, _ in stops) < 2:  # a normal day has at least two sights
            stops += [("Afternoon", p) for p in [take(("see", "do"), anchor, daytime=True)] if p]
        if not any(w == "Lunch" for w, _ in stops):  # nobody skips lunch
            stops += [("Lunch", p) for p in [take(("eat",), anchor, slot="Lunch")] if p]
        if not any(w == "Evening" for w, _ in stops) and not (relaxed and "Evening" in skipped):
            stops += [("Evening", p) for p in [take(("drink", "eat"), anchor, slot="Evening")] if p]
        return sorted(stops, key=lambda s: (SLOTS.index(s[0]), s[1].get("_at") or 0))

    def chosen(slot, kinds, anchor=None, daytime=False, far_ok=False):
        p = pick.get(slot)
        if not p or p["name"] in used:
            return None
        if p["kind"] in kinds and p["name"] in ok \
                and not (weekday is not None and closed_on(p["hours"], weekday)) and not opens_too_late(p, slot, weekday) \
                and not (quiet and p["name"] not in must_names and CROWDED.search(p["text"]) and not LOCAL.search(p["text"])) \
                and not (daytime and NIGHT_ONLY.search(p["text"])) and not (anchor and not far_ok and distance_km(p, anchor) >= reach) \
                and not (slot in ("Lunch", "Evening") and p["kind"] == "eat" and snack_only(p)):
            used.add(p["name"])
            return p
        if p["name"] in must_names:  # a must-see the AI put on a day it is closed: the next free morning takes it
            used.add(p["name"])
            waiting.append(p)
        return None  # a pick that fails a check stays free for the rules to use elsewhere

    def take(kinds, anchor=None, daytime=False, slot="Afternoon", hub=False):
        options = [p for p in ranked if p["name"] not in used and p["kind"] in kinds
                   and not (weekday is not None and closed_on(p["hours"], weekday))
                   and not opens_too_late(p, slot, weekday)
                   and not (quiet and CROWDED.search(p["text"]) and not LOCAL.search(p["text"]))
                   and not (daytime and NIGHT_ONLY.search(p["text"]))
                   and not (slot in ("Lunch", "Evening") and p["kind"] == "eat" and snack_only(p))]
        if quiet:  # "no crowds": well-known places only when nothing else is left
            options = [p for p in options if p["fame"] < WELL_KNOWN] or options
        if hub:  # start the day where there is more to do nearby, not at a lone sight out of town
            options = [p for p in options if sum(q["name"] not in used and q is not p and not q.get("approx") and distance_km(p, q) < 4
                                                 for q in ranked) >= 3] or options
        if anchor:  # near the day's first stop; a bit further out beats an empty slot
            options = [p for p in options if distance_km(p, anchor) < 6] or [p for p in options if distance_km(p, anchor) < 12]
            options.sort(key=lambda p: distance_km(p, anchor) * 1.5 - score(p, likes, quiet))
        if options:
            used.add(options[0]["name"])
            return options[0]

    def nearer_lunch(stops):
        """A lunch far off the day's route gives way to a good place on the way (Tokyo: 3.6 km out between two stops in one building).
        So does a splurge lunch on a day that already has a splurge dinner (Tokyo: ¥12000 lunch, then a three-star sushi bar)."""
        at = next((i for i, (w, _) in enumerate(stops) if w == "Lunch"), None)
        near = [p for _, p in stops[max(0, at - 1):at] + stops[at + 1:at + 2]] if at is not None else []
        if not near or any(q.get("approx") or q.get("lat") is None for q in near):
            return stops
        detour = lambda p: sum(distance_km(p, q) for q in near) - (distance_km(*near) if len(near) == 2 else 0)
        old = stops[at][1]
        pricey = lambda p: p["tier"] == "Splurge" or not p["tier"] and bool(PRICEY.search(p["text"]))
        second = pricey(old) and any(pricey(p) for w, p in stops if w in ("Evening", "Late") and p["kind"] == "eat")
        if old["name"] in must_names or old.get("approx") or detour(old) <= LUNCH_DETOUR_KM and not second:
            return stops
        options = [p for p in ranked if p["name"] not in used and not p.get("approx") and fits(p, "Lunch") and detour(p) < 1
                   and not (second and pricey(p))]
        if not options:
            return stops
        new = max(options, key=lambda p: score(p, likes, quiet) - detour(p))
        used.discard(old["name"])
        used.add(new["name"])
        return stops[:at] + [("Lunch", dict(new, _at=old.get("_at"), _stay=old.get("_stay")))] + stops[at + 1:]

    famous = max(places, key=lambda p: p["fame"], default=None)
    for day in range(days):
        weekday = (start + timedelta(days=day)).weekday() if start else None
        given = [s for s in (ai[day] if day < len(ai) else []) if s[1]]
        if given:
            stops = shaped(given, {s[0] for s in ai[day] if not s[1]})
            if stops:
                plan.append(nearer_lunch(stops))
                continue
        pick = {}  # the rules plan this day
        worth_it = not ai and day == 0 and not quiet and not must and famous and famous["fame"] >= FAMOUS \
            and famous["kind"] in ("see", "do") and famous["name"] not in used
        if worth_it:
            used.add(famous["name"])
        morning = waiting.pop(0) if waiting else famous if worth_it else \
            chosen("Morning", ("see", "do"), daytime=True) or take(("see", "do"), daytime=True, slot="Morning", hub=True)
        if not morning:
            break
        lighter = lambda slot: relaxed and slot in pick and pick[slot] is None  # the AI left it empty for a slower day
        afternoon = (waiting.pop(0) if waiting and distance_km(waiting[0], morning) < 6 else None) or (None if lighter("Afternoon") else
            chosen("Afternoon", ("see", "do"), morning, daytime=True) or take(("see", "do"), morning, daytime=True)
            or chosen("Afternoon", ("see", "do"), morning, daytime=True, far_ok=True))  # a far pick beats an empty slot
        lunch = chosen("Lunch", ("eat",), morning) or take(("eat",), morning, slot="Lunch") \
            or chosen("Lunch", ("eat",), afternoon or morning, far_ok=True)
        evening = None if lighter("Evening") else \
            chosen("Evening", ("drink", "eat"), afternoon or morning) or take(("drink", "eat"), afternoon or morning, slot="Evening") \
            or chosen("Evening", ("drink", "eat"), afternoon or morning, far_ok=True)
        stops = [("Morning", morning), ("Lunch", lunch), ("Afternoon", afternoon), ("Evening", evening)]
        plan.append(nearer_lunch([(when, p) for when, p in stops if p]))
    return [far_day(d) for d in plan]


def far_day(stops):
    """A must-see far from town (Machu Picchu) takes the whole day: the trip there, the visit, dinner back in town."""
    site = next((p for w, p in stops if p.get("_far_m")), None)
    return stops if not site else [("Morning", site)] + [(w, p) for w, p in stops if w in ("Evening", "Late")]


PICK_PROMPT = """You plan the days of a trip from a travel guide's list of real places.
Read the traveller's message closely and follow all of it: what they love, what they want to avoid or skip,
who is coming (kids, older parents, friends, a couple), their budget, food needs, and the pace they want.
Shape each day for this traveller, not to a template:
- slot: "morning" and "afternoon" take "see" or "do" places, one to three each as the places and the pace allow
  (a square or a viewpoint takes 30 to 45 minutes, a big museum or a hike 2 to 4 hours); "lunch" takes one "eat"
  place; "evening" takes one "eat" or "drink" place for dinner; "late" is optional and takes a "drink", "do" or
  "see" place that is open at night, for nightlife, music, shows or night skies.
- start: "HH:MM" when the stop begins, and minutes: how long to stay there. Eat when locals eat (late dinners in
  Spain or Argentina, for example), put sunset views at sunset and nightlife late (clubs open near midnight).
  Leave free time; a relaxed pace means fewer stops, a packed one more.
- Keep each day's stops close together, closer still if someone cannot walk much.
Use every place at most once, and on each day only places in that day's city. Put every must-see in.
Unless they ask for famous sights, prefer places the guide says locals love over very famous, crowded ones.
Under "missing", list each thing they asked to do or see, in their own words, that no place in the list offers
(never the destination, the trip's length, its dates or its budget).
Under "words", give for each missing wish up to 3 words a travel guide would use for that activity (not food), like
"trekking": ["hiking", "trail", "trek"].
Reply with one JSON object and nothing else, with an entry for every day and only ids from the list.
Each stop is [id, slot, start, minutes]:
{"days": [{"day": 1, "stops": [[12, "morning", "09:30", 90], [30, "lunch", "13:00", 75], [41, "evening", "20:30", 90]]}],
 "missing": ["horse riding"], "words": {"horse riding": ["horseback", "stables", "equestrian"]}}"""
PICK_MODELS = tuple(m[:5] + (m[5] + 2 if m[0] == "Groq" else m[5],) for m in MODELS)  # picking is a longer answer: Groq gets 5 s
PICK_LIMIT = 96  # places shown to the AI per plan; with short snippets this is about 3,000 tokens, and Groq allows 8,000 a minute
SLOTS = ("Morning", "Lunch", "Afternoon", "Evening", "Late")
TOO_LATE = {"Morning": 14 * 60, "Afternoon": 18 * 60 + 30}  # a sight starting later than this is dropped, not squeezed in
CACHE_V = "v7 "  # change when plans change shape, so cached old plans are not served


def snippet(place, likes):
    """What the AI sees of a place: the sentence that matches the traveller's interests, else the start."""
    stems = {w[:5] for like in likes for w in re.findall(r"[a-z]{4,}", like.lower())}
    hits = [t for t in sentences(place["text"]) if any(re.search(rf"\b{re.escape(stem)}", t, re.I) for stem in stems)][:2]
    return " … ".join(shorten(t, 60) for t in hits) if hits else shorten(place["text"], 50)


WISH_VERBS = {"learn", "want", "explore", "visit", "experience", "enjoy", "some", "lots", "lesson", "lessons"}


def stem(word):
    """A rough word root, so "hikes", "hiking" and "hike" meet, but "hitchhiking" and "winter" do not."""
    root = re.sub(r"(?:ing|ers|er|es|ed|e|s)$", "", word.lower())
    return root[:-1] if len(root) > 3 and root[-1] == root[-2] else root  # "trekk" -> "trek"


def matches(text, wish, words=()):
    """The text names the wish: all its key words, or one of the AI's guide words for it."""
    seen = {stem(w) for w in re.findall(r"[a-z]{3,}", text.lower())}
    own = [stem(w) for w in re.findall(r"[a-z]{4,}", wish.lower()) if w not in WISH_VERBS]
    return bool(own) and all(o in seen for o in own) \
        or any(stem(w) in seen for x in words for w in re.findall(r"[a-z]{4,}", x.lower()))


def serves(place, diet):
    """The guide says this place suits the diet (a vegan place also suits vegetarians)."""
    text = f"{place['name']} {place['text']}"
    return matches(text, diet) or plain(diet) == "vegetarian" and matches(text, "vegan")


def met(wish, stops, words=()):
    """True when one planned stop's guide text names the wish ("climbing" in "great for climbing")."""
    return any(matches(f"{p['name']} {p['text']}", wish, words) for p in stops)


def fill_thin(cities, days, started, km=40):
    """A thin guide (a small town) borrows the see and do places of guide towns nearby, same country only."""
    first = cities[0]
    sights = sum(p["kind"] in ("see", "do") for _, places, _ in cities for p in places)
    geo = re.search(r"\{\{geo\|\s*([-\d.]+)\s*\|\s*([-\d.]+)", first[2])
    if sights >= 3 * days or not geo or TOTAL_SECONDS - 6 - (time.monotonic() - started) < 3:
        return cities, []
    try:
        found = get_json("en.wikivoyage.org", action="query", list="search", srlimit=8, srnamespace=0,
                         srsearch=f"nearcoord:{km}km,{geo[1]},{geo[2]}")["query"]["search"]
        loaded = {plain(n) for n, _, _ in cities}
        titles = tuple(r["title"] for r in found if plain(r["title"]) not in loaded and "/" not in r["title"])[:4]
        if not titles:
            return cities, []
        bodies = read_pages(titles)
        land = country_of([first[0], *bodies])
        added = []
        for name, body in bodies.items():
            if land.get(name) and land.get(first[0]) and land[name] != land[first[0]]:
                continue
            extra = [{**p, "city": first[0]} for p in listings(body, name) if p["kind"] in ("see", "do", "eat")]  # days are in the first town
            if sum(p["kind"] in ("see", "do") for p in extra) >= 3:
                add_fame(extra)
                first[1].extend(extra)
                added.append(name)
        return cities, added
    except Exception:  # borrowing is a bonus; the plan stands without it
        return cities, []


RAIN, DRY = 60, 40
OUTDOOR = re.compile(r"\b(park|garden|beach|viewpoint|miradouro|lake|hik(e|ing)|trail|square|plaza|zoo|cliff|mountain|"
                     r"river|promenade|lookout|bridge|waterfront|open.air)", re.I)
INDOOR = re.compile(r"\b(museum|gallery|church|cathedral|mosque|temple|synagogue|palace|aquarium|theat(re|er)|spa|"
                    r"library|market hall|cinema|planetarium|indoor)", re.I)


def rain_by_day(place, start, days):
    """{ISO date: chance of rain %} from Open-Meteo for days within its 16-day forecast, else {}."""
    if not start or (start - date.today()).days > 14 or place.get("lat") is None:
        return {}
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
        "latitude": place["lat"], "longitude": place["lon"], "daily": "precipitation_probability_max", "timezone": "auto",
        "start_date": start.isoformat(), "end_date": min(start + timedelta(days=days - 1), date.today() + timedelta(days=15)).isoformat()})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=2) as r:
            daily = json.load(r)["daily"]
        return {d: p for d, p in zip(daily["time"], daily["precipitation_probability_max"]) if p is not None}
    except Exception:
        return {}


def untimed(place):
    return {k: v for k, v in place.items() if k not in ("_at", "_stay")}


def rain_swaps(built, rain):
    """On a wet day, trade an outdoor sight for an indoor one from a dry day in the same city. Returns the wet days."""
    wet = []
    for b in built:
        chance = rain.get(b["dt"].isoformat()) if b["dt"] else None
        if chance is None or chance < RAIN:
            continue
        b["rain"] = chance
        wet.append(b["n"])
        for slot in ("Morning", "Afternoon"):
            mine = next((i for i, (w, p) in enumerate(b["stops"]) if w == slot), None)
            if mine is None or not OUTDOOR.search(f"{b['stops'][mine][1]['name']} {b['stops'][mine][1]['text'][:200]}"):
                continue
            for other in built:
                if other is b or other["c"] != b["c"] or not other["dt"] or rain.get(other["dt"].isoformat(), 100) >= DRY:
                    continue
                theirs = next((i for i, (w, p) in enumerate(other["stops"]) if w == slot), None)
                if theirs is not None and INDOOR.search(other["stops"][theirs][1]["name"] + " " + other["stops"][theirs][1]["text"][:200]) \
                        and not OUTDOOR.search(other["stops"][theirs][1]["name"]):
                    b["stops"][mine], other["stops"][theirs] = (slot, untimed(other["stops"][theirs][1])), (slot, untimed(b["stops"][mine][1]))
                    break
    return wet


# ---------- extra facts from free services (each one optional: a slow or broken service only drops its line) ----------

SNOW_WISH = re.compile(r"\bsnow|\bski(?:s|ing)?\b|snowboard|winter sports", re.I)
WARM_WISH = re.compile(r"\bbeach|\bswim|sunbath|\bwarm\b|\bsunny\b|\bsunshine|tropical", re.I)
FACTS = ThreadPoolExecutor(8)  # background lookups that run while the AI picks the stops
COUNTRY, ISO3 = {}, {}
GOVUK_SLUG = {"united states": "usa", "united states of america": "usa", "people's republic of china": "china",
              "czechia": "czech-republic", "turkiye": "turkey", "cote d'ivoire": "cote-d-ivoire", "united kingdom": None,
              "the netherlands": "netherlands", "democratic republic of the congo": "democratic-republic-of-the-congo"}
ADVICE = {"avoid_all_travel_to_whole_country": "advises against all travel there",
          "avoid_all_but_essential_travel_to_whole_country": "advises against all but essential travel there",
          "avoid_all_travel_to_parts": "advises against all travel to parts of the country",
          "avoid_all_but_essential_travel_to_parts": "advises against all but essential travel to parts of the country"}


def fetch(url, data=None, timeout=3):
    """JSON from a free service, or None on any failure."""
    try:
        request = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                                                   **({"Content-Type": "application/json"} if data else {})})
        with urllib.request.urlopen(request, timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def geo_of(wikitext):
    geo = re.search(r"\{\{geo\|\s*([-\d.]+)\s*\|\s*([-\d.]+)", wikitext or "")
    return {"lat": float(geo[1]), "lon": float(geo[2])} if geo else None


def last_year(start, days):
    """The trip's dates a year back (two when last year's aren't in the archive yet; it lags about 5 days)."""
    for back in (1, 2):
        try:
            begin = start.replace(year=start.year - back)
        except ValueError:  # 29 Feb
            begin = start.replace(year=start.year - back, day=28)
        end = begin + timedelta(days=min(days, MAX_DAYS) - 1)
        if end <= date.today() - timedelta(days=6):
            return begin, end
    return None


def history(spots, start, days):
    """Each spot's daily weather on the same dates last year (snow depth m, mean °C, rain mm, sunset), from Open-Meteo's
    archive in one call; [] when there are no dates or the call fails."""
    span = last_year(start, days) if start and spots else None
    if not span:
        return []
    data = fetch("https://archive-api.open-meteo.com/v1/archive?" + urllib.parse.urlencode({
        "latitude": ",".join(f"{s['lat']:.3f}" for s in spots), "longitude": ",".join(f"{s['lon']:.3f}" for s in spots),
        "start_date": span[0].isoformat(), "end_date": span[1].isoformat(), "timezone": "auto",
        "daily": "snow_depth_max,temperature_2m_mean,precipitation_sum,sunset"}), timeout=3)
    data = [data] if isinstance(data, dict) else data or []
    return [dict(d.get("daily") or {}, year=span[0].year) for d in data] if len(data) == len(spots) else []


def season_fit(daily, wish):
    """(days that suit the wish, days known): snow on the ground (5 cm or more), or a warm day (22 °C or more on average)."""
    values = [v for v in daily.get("snow_depth_max" if wish == "snow" else "temperature_2m_mean") or [] if v is not None]
    return sum(v >= (0.05 if wish == "snow" else 22) for v in values), len(values)


def season_swap(chosen, pool, keep, weather, spot):
    """Swap each chosen city that had none of the wished weather on these dates last year for a listed city that had
    the most of it. Cities the traveller named stay. Writes what it found to weather["out"]."""
    options = [c for c in chosen if spot(c[1])] + pool
    daily = history([spot(c[1]) for c in options], weather["start"], weather["days"])
    if not daily:
        return chosen
    fits = {c[0]: season_fit(d, weather["wish"]) for c, d in zip(options, daily)}
    spare = sorted((c for c in pool if fits[c[0]][0]), key=lambda c: -fits[c[0]][0])
    new, swaps = list(chosen), []
    for c in chosen:
        if c[0] in fits and not fits[c[0]][0] and c not in keep and spare:
            better = spare.pop(0)
            new[new.index(c)] = better
            swaps.append((c[0], better[0]))
    weather["out"] = {"swaps": swaps, "fits": {c[0]: fits[c[0]] for c in new if c[0] in fits}, "year": daily[0]["year"]}
    return new


def country_at(spot):
    """(ISO 2-letter code, English name) of the country at a point, from OpenStreetMap's Nominatim; cached."""
    key = (round(spot["lat"], 1), round(spot["lon"], 1))
    if key not in COUNTRY:
        address = (fetch("https://nominatim.openstreetmap.org/reverse?" + urllib.parse.urlencode(
            {"format": "jsonv2", "zoom": 3, "accept-language": "en", "lat": spot["lat"], "lon": spot["lon"]})) or {}).get("address") or {}
        if not address.get("country_code"):
            return None
        COUNTRY[key] = (address["country_code"].upper(), address.get("country", ""))
    return COUNTRY[key]


def holidays(iso2, start, days):
    """[(date, name)] of nationwide public holidays during the trip, from Nager.Date."""
    end, found = start + timedelta(days=days), []
    for year in sorted({start.year, (end - timedelta(days=1)).year}):
        for h in fetch(f"https://date.nager.at/api/v3/PublicHolidays/{year}/{iso2}") or []:
            try:
                day = date.fromisoformat(h["date"])
            except (KeyError, TypeError, ValueError):
                continue
            if start <= day < end and h.get("global", True):
                found.append((day, h.get("name") or h.get("localName") or "a public holiday"))
    return found


def advice(country):
    """The UK government's travel advice level for the country, with its page; None when GOV.UK has no page."""
    name = plain(country).replace("’", "'")
    slug = GOVUK_SLUG.get(name, re.sub(r"[^a-z]+", "-", name).strip("-"))
    data = fetch(f"https://www.gov.uk/api/content/foreign-travel-advice/{slug}") if slug else None
    if not data or "details" not in data:
        return None
    status = data["details"].get("alert_status") or []
    said = "; ".join(ADVICE.get(s, s.replace("_", " ")) for s in status) or "has no warnings against travel there"
    return {"t": f"UK travel advice for {country} {said}.", "u": f"https://www.gov.uk/foreign-travel-advice/{slug}",
            "w": bool(status), "up": (data.get("public_updated_at") or "")[:10]}


def visa(passport, iso2):
    """Visa need for this passport, from Can I enter's free check (a secondary source), with the official apply link."""
    if iso2 not in ISO3:
        found = fetch(f"https://api.worldbank.org/v2/country/{iso2}?format=json")
        try:
            ISO3[iso2] = found[1][0]["id"]
        except (TypeError, IndexError, KeyError):
            return None
    if ISO3[iso2] == passport:
        return None
    data = fetch("https://api.canienter.com/free/check?" + urllib.parse.urlencode({"passport": passport, "destination": ISO3[iso2]}))
    if not data or not data.get("requirement_label"):
        return None
    return {"p": (data.get("passport") or {}).get("name") or passport, "t": data["requirement_label"],
            "d": data.get("allowed_stay_days"), "u": (data.get("apply") or {}).get("url") or ""}


def ski_near(iso2, spots, reach_km=150):
    """Up to 2 ski resorts within reach of the trip's cities, from Veabird."""
    near = []
    for r in (fetch("https://veabird.com/api/v1/ski/resorts?" + urllib.parse.urlencode({"query": iso2, "limit": 100})) or {}).get("resorts") or []:
        if r.get("country") != iso2 or r.get("lat") is None:
            continue
        km, city = min((distance_km(s, r), name) for name, s in spots.items())
        if km <= reach_km:
            near.append({"n": r["name"], "km": round(km / 5) * 5, "c": city, "u": r.get("page") or "https://veabird.com/",
                         "v": r.get("verticalFt")})
    return sorted(near, key=lambda r: r["km"])[:2]


def costs(city):
    """Typical daily spend per budget level in US dollars, transit pass, taxi start and tipping custom, from TieredTravel."""
    slug = re.sub(r"[^a-z]+", "-", plain(city)).strip("-")
    data = fetch(f"https://tieredtravel.com/api/v1/destinations/{slug}")
    if not data or not data.get("tier_guides"):
        return None
    tiers = {t["tier"]: [t["daily_cost_min"], t["daily_cost_max"]] for t in data["tier_guides"]
             if t.get("tier") in ("budget", "midrange", "luxury") and t.get("daily_cost_min")}
    return {"c": data.get("name") or city, "ti": tiers, "pass": data.get("transit_day_pass"), "taxi": data.get("taxi_base_fare"),
            "tip": shorten(data.get("tipping_custom") or "", 150), "best": data.get("best_months") or "",
            "u": f"https://tieredtravel.com/destinations/{slug}"} if tiers else None


def country_facts(spot, start, days, passport, wish, spots):
    """Holidays, UK travel advice, visa and nearby ski resorts for the trip's country. Any part may be None."""
    found = country_at(spot) if spot else None
    if not found:
        return {}
    iso2, name = found
    with ThreadPoolExecutor(4) as pool:
        jobs = {"hol": pool.submit(holidays, iso2, start, days) if start else None,
                "adv": pool.submit(advice, name) if name else None,
                "visa": pool.submit(visa, passport, iso2) if passport else None,
                "ski": pool.submit(ski_near, iso2, spots) if wish == "snow" and spots else None}
        out = {"country": name}
        for key, job in jobs.items():
            try:
                out[key] = job.result(timeout=4) if job else None
            except Exception:
                out[key] = None
    return out


def walk_routes(built, timeout=2.0):
    """Fill WALKS with street walking times for the plan's short hops, from the FOSSGIS Valhalla server (OpenStreetMap
    data): one request per day, 3 at a time. Hops it can't route keep the straight-line estimate."""
    def one(points):
        data = fetch("https://valhalla1.openstreetmap.de/route", json.dumps({
            "locations": [{"lat": p["lat"], "lon": p["lon"]} for p in points], "costing": "pedestrian", "units": "km"}).encode(), timeout)
        legs = (data or {}).get("trip", {}).get("legs") or []
        if len(legs) == len(points) - 1:
            for a, b, leg_ in zip(points, points[1:], legs):
                WALKS[(spot_key(a), spot_key(b))] = (leg_["summary"]["length"], leg_["summary"]["time"] / 60)

    days = []
    for b in built:
        points = [p for _, p in b["stops"]] + [b["home"]]
        points = [p for p in points if spot_key(p)]
        if any(distance_km(a, c) <= 2 and (spot_key(a), spot_key(c)) not in WALKS for a, c in zip(points, points[1:])):
            days.append(points)
    if len(WALKS) > 5000:
        WALKS.clear()
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(one, days))
    return bool(days)


def pageviews(places):
    """Wikipedia views in the last 30 days for places with an English article: one batched request (50 at most)."""
    titles = list(dict.fromkeys(p["wp"] for p in places if p.get("wp")))[:50]
    if not titles:
        return
    try:
        data = get_json("en.wikipedia.org", action="query", prop="pageviews", pvipdays=30, redirects=1, titles="|".join(titles))["query"]
        renamed = {r["from"]: r["to"] for key in ("normalized", "redirects") for r in data.get(key, [])}
        views = {p["title"]: sum(v or 0 for v in (p.get("pageviews") or {}).values()) for p in data.get("pages", [])}
    except Exception:
        return
    for p in places:
        title = p.get("wp")
        title = renamed.get(renamed.get(title, title), renamed.get(title, title))
        if title in views and views[title]:
            p["pv"] = views[title]


def short_link(url):
    """An is.gd short link to the plan page (is.gd keeps the long link, which holds the plan but no names), or None."""
    if len(url) > 4900:
        return None
    found = fetch("https://is.gd/create.php?" + urllib.parse.urlencode({"format": "json", "url": url}), timeout=2)
    return (found or {}).get("shorturl")


def daylight_swaps(built, sunsets):
    """When the sun sets before 16:30, swap an outdoor afternoon sight with an indoor morning one. Returns the days changed."""
    moved = []
    for b in built:
        if sunsets.get(b["n"], 24 * 60) >= 16 * 60 + 30:
            continue
        slots = [w for w, _ in b["stops"]]
        if "Morning" in slots and "Afternoon" in slots:
            i, j = slots.index("Morning"), slots.index("Afternoon")
            am, pm = b["stops"][i][1], b["stops"][j][1]
            if OUTDOOR.search(f"{pm['name']} {pm['text'][:200]}") and not OUTDOOR.search(f"{am['name']} {am['text'][:200]}"):
                b["stops"][i], b["stops"][j] = ("Morning", untimed(pm)), ("Afternoon", untimed(am))
                moved.append(b["n"])
    return moved


def country_of(titles):
    """{guide page: its country's Wikidata id}, from Wikidata; {} when the lookup fails."""
    try:
        d = get_json("en.wikivoyage.org", action="query", prop="pageprops", ppprop="wikibase_item", titles="|".join(titles))
        items = {p.get("pageprops", {}).get("wikibase_item"): p["title"] for p in d["query"]["pages"]}
        items.pop(None, None)
        query = "SELECT ?i ?c WHERE { VALUES ?i { %s } ?i wdt:P17 ?c }" % " ".join(f"wd:{q}" for q in items)
        url = "https://query.wikidata.org/sparql?" + urllib.parse.urlencode({"query": query, "format": "json"})
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=4) as r:
            rows = json.load(r)["results"]["bindings"]
        return {items[b["i"]["value"].rsplit("/", 1)[1]]: b["c"]["value"].rsplit("/", 1)[1] for b in rows}
    except Exception:
        return {}


def wish_ideas(wishes, words, cities, started):
    """For wishes the plan cannot meet: the guide's own words about them, from the trip's pages (a day trip, a
    "Go next"), else from guide pages within 150 km in the same country. Returns {wish: idea}."""
    ideas = {}
    for wish in wishes:
        for name, _, text in cities:
            hit = next((t for t in sentences(clean(text)) if 30 < len(t) < 400 and matches(t, wish)), None)
            if hit:
                ideas[wish] = {"w": wish, "q": shorten(hit.lstrip("* "), 200), "pg": name, "km": None}
                break
    geo = re.search(r"\{\{geo\|\s*([-\d.]+)\s*\|\s*([-\d.]+)", cities[0][2]) if cities else None
    rest = [w for w in wishes if w not in ideas][:3]
    if not (rest and geo) or TOTAL_SECONDS - 4 - (time.monotonic() - started) < 3:
        return ideas
    centre, loaded = {"lat": float(geo[1]), "lon": float(geo[2])}, {plain(n) for n, _, _ in cities}
    try:
        found = {}
        for wish in rest:  # the guide's own search, limited to pages near the trip
            own = " ".join(w for w in re.findall(r"[a-z]{4,}", wish.lower()) if w not in WISH_VERBS)
            for term in dict.fromkeys(t for t in (own, *words.get(wish, ())) if t):  # their words first, then the AI's
                d = get_json("en.wikivoyage.org", action="query", list="search", srlimit=5,
                             srsearch=f'"{term}" nearcoord:150km,{centre["lat"]},{centre["lon"]}')
                found[wish] = [r["title"] for r in d.get("query", {}).get("search", []) if plain(r["title"]) not in loaded][:4]
                if found[wish]:
                    break
        titles = tuple(dict.fromkeys(t for ts in found.values() for t in ts))
        if not titles:
            return ideas
        bodies = read_pages(titles)
        home = country_of([cities[0][0], *bodies])
        for wish, titles in found.items():
            w, options = words.get(wish, ()), []
            for title in titles:
                body = bodies.get(title)
                if not body or home.get(title) and home.get(cities[0][0]) and home[title] != home[cities[0][0]]:
                    continue  # across a border: not part of this trip
                place = next((p for p in listings(body, title) if p["kind"] in ("see", "do")
                              and matches(f"{p['name']} {p['text']}", wish, w)), None)
                line = place["text"] if place else next((t for t in sentences(clean(body))
                                                         if 30 < len(t) < 400 and matches(t, wish)), None)
                spot = place or (lambda g: g and {"lat": float(g[1]), "lon": float(g[2])})(
                    re.search(r"\{\{geo\|\s*([-\d.]+)\s*\|\s*([-\d.]+)", body))
                if line:
                    options.append({"w": wish, "q": shorten(line.lstrip("* "), 200), "pg": title,
                                    "km": round(distance_km(centre, spot)) if spot else None, "n": place["name"] if place else "",
                                    "place": place})
            if options:  # a named place beats a general line
                ideas[wish] = min(options, key=lambda o: (not o["n"], o["km"] if o["km"] is not None else 999))
    except Exception as error:  # the extra search is a bonus; the plan stands without it
        print(f"wish search failed: {error}")
    return ideas


def pick_stops(said, cities, shares, must, likes, quiet, budget):
    """Ask the AI to fill every day's slots. cities: [(name, allowed places)]. Returns ([{slot: place}] per day, how)."""
    per_city, candidates, listed = max(24, PICK_LIMIT // len(cities)), [], set()
    for name, places in cities:
        places = [p for p in places if not (quiet and (p["fame"] >= WELL_KNOWN or CROWDED.search(p["text"]) and not LOCAL.search(p["text"])))]
        caps = {"see": per_city // 2, "eat": per_city // 3, "drink": per_city - per_city // 2 - per_city // 3}
        for place in [p for p in must if p["city"] == name] + sorted(places, key=lambda p: -score(p, likes, quiet)):
            kind = "see" if place["kind"] == "do" else place["kind"]
            if id(place) not in listed and (caps.get(kind, 0) > 0 or place in must):
                caps[kind] = caps.get(kind, 0) - 1
                listed.add(id(place))
                candidates.append(place)
    day_city, spans = [], []
    for (name, _), share in zip(cities, shares):
        first = len(day_city) + 1
        day_city += [name] * share
        spans.append(f"day {first} in {name}" if share == 1 else f"days {first}-{len(day_city)} in {name}")
    plan_days_text = "; ".join(s for s, share in zip(spans, shares) if share)
    lines = [f"{i} | {'see' if p['kind'] == 'do' else p['kind']} | {p['city']}: {p['area']} | {p['tier'] or '-'} | "
             f"{p['name']}{' (very famous)' if p['fame'] >= FAMOUS else ' (famous)' if p['fame'] >= WELL_KNOWN else ''}: "
             f"{snippet(p, likes)}"
             for i, p in enumerate(candidates, 1)]
    must_text = ", ".join(f"{candidates.index(p) + 1} ({p['name']})" for p in must if p in candidates) or "none"
    user = (f"Traveller's message: {said.strip()}\nPlan: {plan_days_text}\nMust-see: {must_text}\n"
            "Places, as id | kind | city: area | price | name: what the guide says\n" + "\n".join(lines))
    data, how = call_models(PICK_PROMPT, user, 300 + 150 * len(day_city), budget, PICK_MODELS)
    picks, seen = [[] for _ in day_city], set()
    for entry in (data or {}).get("days") or []:
        n = entry.get("day") if isinstance(entry, dict) else None
        if not isinstance(n, int) or not 1 <= n <= len(day_city):
            continue
        stops = entry.get("stops") if isinstance(entry.get("stops"), list) else \
            [{"id": entry.get(k), "slot": k} for k in (w.lower() for w in SLOTS) if k in entry]  # the older one-per-slot answer
        for stop in stops:
            if isinstance(stop, list) and len(stop) >= 2:
                stop = dict(zip(("id", "slot", "start", "minutes"), stop))
            if not isinstance(stop, dict):
                continue
            slot, i = str(stop.get("slot") or "").capitalize(), stop.get("id")
            place = candidates[i - 1] if isinstance(i, int) and 1 <= i <= len(candidates) else None
            if slot not in SLOTS:
                continue
            if place is None and i is None:
                picks[n - 1].append((slot, None, None, None))  # left empty on purpose
            elif place and id(place) not in seen and place["city"] == day_city[n - 1]:
                at, stay = minutes_of(stop.get("start")), stop.get("minutes")
                if at is not None and slot == "Late" and at < 6 * 60:
                    at += 24 * 60  # "00:30" is after midnight, not before breakfast
                stay = int(stay) if isinstance(stay, (int, float)) and 15 <= stay <= 360 else None
                picks[n - 1].append((slot, place, at, stay))
                seen.add(id(place))
    said_words = name_words(said)
    missing = [w.strip() for w in (data or {}).get("missing") or [] if isinstance(w, str) and w.strip()
               and name_words(w) & said_words]  # only wishes the traveller really wrote
    raw = (data or {}).get("words")
    words = {w: [x.strip().lower() for x in raw.get(w, []) if isinstance(x, str) and x.strip()][:3]
             for w in missing} if isinstance(raw, dict) else {}
    return (picks, how, missing, words) if seen else ([], how if not data else f"{how}, but no usable picks", missing, words)


def quieter_near(place, places):
    options = [p for p in places if p["kind"] in ("see", "do") and p["name"] != place["name"]
               and p["fame"] < FAMOUS and not AVOID.search(p["text"]) and distance_km(p, place) < 3]
    return min(options, key=lambda p: distance_km(p, place), default=None)


# ---------- timing ----------

STAY_MINUTES = {"Morning": 120, "Lunch": 75, "Afternoon": 120, "Evening": 90, "Late": 120}
EARLIEST = {"Morning": 9 * 60, "Lunch": 12 * 60, "Afternoon": 0, "Evening": 18 * 60 + 30, "Late": 21 * 60}
SLACK, FREE_TIME = 10, 60


def round_up(minutes, step=5):
    return int(math.ceil(minutes / step) * step)


WALKS = {}  # (from, to) as rounded coordinates: (km, minutes) on foot along real streets, from Valhalla


def spot_key(p):
    return (round(p["lat"], 4), round(p["lon"], 4)) if p.get("lat") is not None and not p.get("approx") else None


def move(a, b):
    """(how, km, minutes) between two places: street walking time when Valhalla gave one, else a straight line plus 30%."""
    real = WALKS.get((spot_key(a), spot_key(b)))
    km = real[0] if real else distance_km(a, b) * 1.3
    if km <= 1.5:
        return "Walk", km, max(5, round_up(real[1] if real else km / 4.5 * 60))
    return "Public transport or taxi", km, round_up(10 + km / 18 * 60)


def clock(minutes):
    return f"{minutes // 60 % 24}:{minutes % 60:02d}"


def directions(a, b, how):
    """A Maps route link. The @centre makes chat link previews show this place, not the previewing server's location."""
    def spot(p):
        if p.get("approx"):
            return urllib.parse.quote(f"{p['name']}, {p['addr']}, {p['city']}")
        return f"{p['lat']:.5f},{p['lon']:.5f}" if "lat" in p else urllib.parse.quote(p["name"])
    pins = "lat" in a and "lat" in b and not (a.get("approx") or b.get("approx"))
    centre = f"/@{(a['lat'] + b['lat']) / 2:.5f},{(a['lon'] + b['lon']) / 2:.5f},15z" if pins else ""
    return f"https://www.google.com/maps/dir/{spot(a)}/{spot(b)}{centre}/data=!4m2!4m1!3e{2 if how == 'Walk' else 3}"


USUAL = {"Morning": 9 * 60, "Lunch": 12 * 60 + 30, "Afternoon": 14 * 60, "Evening": 18 * 60 + 30, "Late": 22 * 60}
LATEST_START = {"Morning": 11 * 60, "Lunch": 13 * 60 + 45, "Afternoon": 16 * 60 + 30, "Evening": 21 * 60, "Late": 24 * 60}


def fit(stops, start=None, end=None):
    """Drop the slots that a late arrival or an early departure leaves no time for; dinner always stays."""
    kept = [(w, p) for w, p in stops if (start is None or start <= LATEST_START[w])
            and (end is None or USUAL[w] + STAY_MINUTES[w] <= end)]
    return kept or stops[-1:]


def hours_text(minutes):
    return f"{minutes // 60} h {minutes % 60:02d}" if minutes % 60 else f"{minutes // 60} h"


def leg(from_city, from_home, to_city, to_home, guide_text, fly=False):
    """Getting from one city to the next: rough door-to-door time, the guide's own line about it, a link to compare."""
    km = round(distance_km(from_home, to_home) * 1.2 / 10) * 10  # roads and rails bend; round so it reads as an estimate
    if fly and km > 300:  # they asked to avoid long rides
        how, minutes = "Fly", round_up(150 + km / 750 * 60, 15)
    elif km <= 300:
        how, minutes = "Train or bus", round_up(30 + km / 65 * 60, 15)
    elif km <= 700:
        how, minutes = "Train, bus or a short flight", round_up(km / 75 * 60, 15)
    else:
        how, minutes = "Fly, or take an overnight train", round_up(150 + km / 750 * 60, 15)  # airport time included
    get_in = re.search(r"==\s*Get in\s*==(.*?)(?=\n==[^=])", guide_text, re.S)
    short = from_city.split(" (")[0].lower()
    line = next((t for t in sentences(clean(get_in[1])) if short in t.lower()
                 and re.search(r"train|bus|fl(y|ight)|plane|drive|marshrutka|ferry", t, re.I)), "") if get_in else ""
    url = f"https://www.rome2rio.com/map/{urllib.parse.quote(from_city.split(' (')[0])}/{urllib.parse.quote(to_city.split(' (')[0])}"
    return {"f": from_city, "t": to_city, "km": km, "how": how, "m": min(minutes, 12 * 60), "q": shorten(line, 200), "url": url}


def place_ideas(ideas, built, reach_km=40):
    """Put each wish idea that has a map pin and is close enough on the plan, in place of an afternoon stop."""
    for idea in ideas.values():
        place = idea.get("place")
        if not place or idea["km"] is None or idea["km"] > reach_km:
            continue
        options = [b for b in built if any(w == "Afternoon" for w, _ in b["stops"]) and not b.get("wish")]
        if not options:
            continue
        b = min(reversed(options), key=lambda b: distance_km(b["home"], place))  # the closest stay, later days first
        at = next(i for i, (w, _) in enumerate(b["stops"]) if w == "Afternoon")
        b["stops"][at] = ("Afternoon", place)
        b["wish"] = idea["on"] = b["n"]


EARLY_START = 6 * 60


def schedule(stops, weekday=None, start=None):
    """[(arrive, leave, when, place, move to here or None)] with slack after every move and a free hour each day.
    Nobody arrives before the guide's opening time."""
    first = stops[0][1].get("_at") if stops else None
    far = stops[0][1].get("_far_m") if stops else None  # a day trip (Machu Picchu) leaves at 6:00, so dinner is back in town
    rows, now, dined = [], max(EARLY_START if far else min(first, EARLIEST["Morning"]) if first and first >= 6 * 60 else EARLIEST["Morning"], start or 0), False
    for index, (when, place) in enumerate(stops):
        way = move(stops[index - 1][1], place) if index else None
        if way and stops[index - 1][1].get("_far_m"):  # back from the day trip: the same ride as the way out
            way = (way[0], way[1], stops[index - 1][1]["_far_m"])
        if way:
            now += way[2] + SLACK
        if when == "Evening" and not dined:
            now, dined = max(now + FREE_TIME, EARLIEST["Evening"]), True
        wanted = EARLY_START + place["_far_m"] if not rows and place.get("_far_m") else place.get("_at")
        arrive = max(now, wanted if wanted and wanted >= 6 * 60 else EARLIEST[when])  # the AI's time; never before the last stop ends
        opening = next_open(place.get("hours"), weekday, arrive)
        arrive = opening if opening and opening > 0 else arrive  # wait for the guide's opening time, breaks included
        if 0 < arrive - now <= 45 and rows and when not in ("Evening", "Late"):
            rows[-1] = (*rows[-1][:1], rows[-1][1] + arrive - now, *rows[-1][2:])  # a short wait: stay a little longer
        if rows and when in ("Morning", "Afternoon") and arrive > TOO_LATE[when] and "tips" not in place:  # must-sees stay
            now -= way[2] + SLACK if way else 0  # too late in the day for this sight after the travel: leave it out
            continue
        stay = place.get("_stay") or STAY_MINUTES[when]
        rows.append((arrive, arrive + stay, when, place, way))
        now = arrive + stay
    return rows


# ---------- writing the reply ----------

def shorten(text, limit=170):
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def reason(place):
    """The guide's own words: the sentence about locals if there is one, else the first sentence."""
    parts = sentences(place["text"])
    best = next((s for s in parts if LOCAL.search(s)), None) or next((s for s in parts if len(s) > 40), parts[0])
    return shorten(best)


def label(place):
    if place.get("tips") is not None:
        return "your pick"
    if place["fame"] >= FAMOUS:
        return "famous, but worth it"
    return "local favourite" if LOCAL.search(place["text"]) else ""


def warnings(places, text):
    """Trap warnings in the guide's words: named places first, then general advice that stands alone."""
    named = [f"**{p['name']}**: “{shorten(s)}”" for p in places for s in sentences(p["text"])
             if p["kind"] != "sleep" and TRAP.search(shorten(s))]
    prose = re.sub(r"\{\{\s*(?:see|do|eat|drink|buy|sleep|listing)\s*\|.*?\n?\}\}", "", text, flags=re.S | re.I)
    general = [f"“{shorten(s, 220)}”" for line in prose.splitlines() for s in sentences(clean(line.lstrip("*:# ")))
               if re.search(r"tourist[- ]trap|touristy|overpriced", s, re.I) and TRAP.search(s)
               and not re.search(r"\b(?:none|not|never|no)\b[^.]{0,30}(?:overpriced|touristy)", s, re.I)
               and 50 < len(s) < 300 and not re.search(r"[|=#{}]", s) and s.count("(") == s.count(")")
               and not re.match(r"(this|these|they|it|and|but|also|some|as|be|however|there|here|on)\b", s, re.I)]
    general.sort(key=lambda s: not re.search(r"tourist[- ]trap|touristy", s, re.I))
    return list(dict.fromkeys(general[:2] + named))[:3]


def guide_link(title):
    return "https://en.wikivoyage.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"))


def not_found(guess):
    if not guess:
        return INTRO
    names = get_json("en.wikivoyage.org", action="opensearch", search=guess, limit=3, profile="fuzzy")[1]
    if names:
        return f"I could not find a guide for “{guess}”. Did you mean one of these?\n" + \
            "\n".join(f"- {n}" for n in names)
    return f"I could not find a guide for “{guess}”. Check the spelling, or try the nearest big city, like this:\n\n{EXAMPLE}"


def stay_area(stops, sleeps, cap_tiers):
    """The area in the middle of all stops, plus the guide's nearest place to stay as an example."""
    pinned = [p for p in stops if not p.get("approx")] or stops
    middle = {"lat": sum(p["lat"] for p in pinned) / len(pinned), "lon": sum(p["lon"] for p in pinned) / len(pinned)}
    area = min(stops, key=lambda p: distance_km(p, middle))["area"]
    options = [p for p in sleeps if p["tier"] in cap_tiers or not p["tier"]] or sleeps
    example = min(options, key=lambda p: distance_km(p, middle), default=None)
    return area, middle, example


def stay_links(area, city, request, cap):
    query = area if area == city else f"{area}, {city}"
    guests = {"adults": request["people"]}
    dates = {}
    if request["start"]:
        dates = {"checkin": request["start"].isoformat(),
                 "checkout": (request["start"] + timedelta(days=request["days"])).isoformat()}
    money = request["currency"] or "USD"  # without it, Airbnb reads the cap in the visitor's own currency
    airbnb = {**dates, **guests, **({"price_max": int(cap)} if cap else {}), "currency": money}
    booking = {"ss": query, **dates, "group_adults": request["people"], "no_rooms": 1, "group_children": 0,
               "selected_currency": money}
    return (f"https://www.airbnb.com/s/{urllib.parse.quote(query)}/homes?" + urllib.parse.urlencode(airbnb),
            "https://www.booking.com/searchresults.html?" + urllib.parse.urlencode(booking))


@dataclass
class Reply:
    messages: list
    note: str = ""  # for the logs only
    card: dict = None  # an ASI:One card sent with the last message
    trip: dict = None  # the plan as data, for the trip page and for Running late
    request: dict = None  # what the plan was built from, for follow-up buttons


def day_message(number, day_date, city, rows, area, home, travel=None):
    title = f"### Day {number}" + (f" · {day_date:%a %d %b}" if day_date else "") + f" · {city}"
    out = [title, "All times are about. Every move has 10 minutes of slack."]
    if travel:
        out.append(f"**Travel:** {travel['f']} to {travel['t']}, about {travel['km']:,} km. {travel['how']}, about "
                   f"{hours_text(travel['m'])} door to door." + (f" The guide: “{travel['q']}”" if travel["q"] else "")
                   + f" [Compare trains, buses and flights]({travel['url']})")
    previous_leave = None
    for arrive, leave, when, place, way in rows:
        if when == "Evening" and previous_leave is not None:  # a late arrival can leave only dinner
            free = arrive - way[2] - SLACK - previous_leave if way else arrive - previous_leave
            out.append(f"**{clock(previous_leave)}–{clock(previous_leave + free)} · Free time**, about {round(free / 30) / 2:g} h. "
                       "Rest, wander, or catch up if you are running late.")
        if way:
            out.append(f"↓ {way[0]}, {way[1]:.1f} km, about {way[2]} min · "
                       f"[Directions]({directions(previous, place, way[0])})")
        tag = f" ({label(place)})" if label(place) else ""
        meal = {"Lunch": "Lunch: ", "Evening": "Dinner or drinks: ", "Late": "Late: "}.get(when, "")
        out.append(f"**{clock(arrive)} · {meal}{place['name']}**{tag}\n“{reason(place)}”")
        facts = [f"Stay about {(leave - arrive) // 60} h {(leave - arrive) % 60:02d} min".replace(" h 00 min", " h"),
                 f"leave {clock(leave)}"]
        facts += [f"Hours (guide): {place['hours']}"] if place["hours"] else []
        facts += [f"Price (guide): {place['price']}"] if place["price"] else []
        out.append(" · ".join(facts))
        for line in place.get("tips", []):
            out.append(f"_{line}_")
        previous, previous_leave = place, leave
    back = move(previous, home)
    out.append(f"↓ Back to your stay in {area}: {back[0].lower()}, about {back[2]} min · "
               f"[Directions]({directions(previous, home, back[0])})")
    return "\n".join(out)


def add_sites(names, cities):
    """A must-see with its own guide page (Machu Picchu) becomes a stop of the nearest planned city, as a long visit."""
    pages = read_pages(tuple(names)) if names else {}
    for title, body in pages.items():
        here = geo_of(body)
        if not here or plain(title) not in {plain(n) for n in names}:  # a redirect to a district is not the site itself
            continue
        homes = [(distance_km(here, s), c) for c in cities for s in [next(({"lat": p["lat"], "lon": p["lon"]} for p in c[1]
                                                                          if p.get("lat") is not None), None)] if s]
        if not homes or min(homes, key=lambda h: h[0])[0] > 250:
            continue
        city = min(homes, key=lambda h: h[0])[1]
        lead = next(iter(sentences(clean(body.split("==")[0]))), f"{title}, from its own guide page.")
        km, base = min(homes, key=lambda h: h[0])[0], next(({"lat": p["lat"], "lon": p["lon"]} for p in city[1] if p.get("lat") is not None))
        way = leg(city[0], base, title, here, body) if km > 20 else None
        city[1].append({**({"_far_m": way["m"], "_trip": f"About {way['km']} km from {city[0]}: {way['how'].lower()}, about "
                                                    f"{hours_text(way['m'])} each way, so it takes the day. Bring lunch."} if way else {}),"kind": "see", "city": city[0], "area": city[0], "name": title, "text": lead, **here,
                        "wikidata": "", "image": "", "fame": FAMOUS + 1, "edited": "", "tier": None, "hours": "",
                        "price": "", "addr": "", "_stay": 360})


def pick_destination(request):
    """For "somewhere warm in Europe": of the AI's suggestions, the one whose weather on these dates last year fit best."""
    names = request["suggest"]
    wishes = " ".join(request["likes"] + request.get("search_terms", []))
    wish = "snow" if SNOW_WISH.search(wishes) else "warm" if WARM_WISH.search(wishes) else None
    best, why = names[0], ""
    if wish and request["start"]:
        bodies = read_pages(tuple(names))
        spots = [(t, geo_of(b)) for t, b in bodies.items()]
        spots = [(t, s) for t, s in spots if s]
        daily = history([s for _, s in spots], request["start"], min(request["days"] or 3, MAX_DAYS)) if spots else None
        if daily:
            field = "snow_depth_max" if wish == "snow" else "temperature_2m_mean"
            mean = lambda d: sum(v for v in d.get(field) or [] if v is not None) / max(1, sum(v is not None for v in d.get(field) or []))
            fit = {t: (*season_fit(d, wish), mean(d)) for (t, _), d in zip(spots, daily)}
            best = max(fit, key=lambda t: (fit[t][0], fit[t][2]))
            good, known, avg = fit[best]
            why = f", which had {good} of {known} {'snowy' if wish == 'snow' else 'warm'} days on these dates in {daily[0]['year']}" if good else \
                f", the warmest of them on these dates in {daily[0]['year']}, about {avg:.0f} °C" if wish == "warm" else ""
    others = [n for n in names if plain(canon(n)) != plain(best)]
    return best, f"you didn't name a place, so I chose {best}{why}" + (f"; also a good fit: {', '.join(others)}" if others else "")


def answer(text, earlier="", today=None, extra=None, started=None):
    """Turn a request into a Reply. `earlier` is the previous message when the agent asked for missing details.
    `extra` holds changes from follow-up buttons: people, kids, start, budget, currency, covers, days, cheaper.
    `started` is when the message arrived, so the AI's picking never pushes the answer past the time limit."""
    started = started or time.monotonic()
    today = today or datetime.now(timezone.utc).date()
    request, note = read_request(text, today, earlier)
    if earlier and request.get("new_trip"):
        earlier = ""
    for key, value in (extra or {}).items():
        if key not in ("cheaper", "keep", "prefs") and value not in (None, [], False):
            request[key] = value
    remembered = [k for k, v in ((extra or {}).get("prefs") or {}).items() if request.get(k) in (None, [], False) and v]
    for key in remembered:
        request[key] = extra["prefs"][key]
    by_ai = not note.startswith("read by simple patterns")
    chose_for_them = None
    if request.get("suggest"):  # the AI found no city or country named ("somewhere warm in Europe")
        request["place"], chose_for_them = pick_destination(request)
    named = ([request["place"], request["place"].title()] if request["place"] else []) or \
        ([] if by_ai else named_place(text) or named_place(earlier))
    if not named and (by_ai or not TRIP_WORDS.search(f"{text} {earlier}") and not any(request[k] for k in ("days", "budget", "start"))):
        return Reply([INTRO], note=note)  # the model found no trip here ("write me a poem"): don't guess from stray words
    guesses = named or read_places(text) + read_places(earlier)  # only without AI: with it, no place means no trip
    pages = read_pages(tuple(dict.fromkeys(guesses))) if guesses else {}
    first_guide = lambda found: next((t for t, body in found.items() if "{{geo" in body.lower() or listings(body, t)), None)
    title, typed = first_guide(pages), None
    if not title and named:  # the place they named has no guide: fix the spelling, never plan for another word
        typed, names = spelled(named)
        fixed = read_pages(tuple(names)) if names else {}
        title = first_guide(fixed)
        if title:
            pages = fixed
        elif not any(re.search(r"\{\{\s*disamb", body, re.I) for body in pages.values()):
            return Reply([not_found(named[0] if len(named[0].split()) < 3 else named[0].split()[0])], note=note)
    if not title:
        for name, body in pages.items():
            if re.search(r"\{\{\s*disamb", body, re.I):
                options = re.findall(r"^\*+\s*'*\[\[([^|\]#:]+)", body, re.M)[:4]
                if options:
                    return Reply([f"There is more than one {name.split(' (')[0]}. Which one?\n" +
                                  "\n".join(f"- {o}" for o in options)], note=note)
        if not earlier and any(request[k] for k in ("people", "budget", "start")):
            return Reply(["I lost track of where you are going. Send everything in one message, for example:\n\n"
                          + EXAMPLE], note=note)
        if SMALL_TALK.search(text) or not guesses:
            return Reply([INTRO], note=note)
        return Reply([not_found(request["place"] or guesses[0])], note=note)

    if re.search(r"\{\{\s*\w*continent\b", pages[title], re.I):
        section = re.search(r"==\s*Cities\s*==(.*?)(?=\n==[^=]|\Z)", pages[title], re.S)
        examples = re.findall(r"\[\[([^|\]#:]+)", section[1])[:6] if section else []
        return Reply([f"{title} is too big for one plan. Name a country or a city" +
                      (", for example: " + ", ".join(examples) if examples else "") + f".\n\nLike this: {EXAMPLE}"], note=note)

    # Plan first: fill gaps with stated guesses, and let the card's buttons correct them.
    if not typed and not chose_for_them and request["place"] and request["place"].lower() not in f"{text} {earlier}".lower():
        typed_words = (named_place(text) or named_place(earlier) or [""])[0].split()  # the words after "N days in"
        typed = next(iter(get_close_matches(request["place"].lower(), typed_words, 1, 0.4) or
                          get_close_matches(request["place"].lower(), re.findall(r"[^\W\d_]{4,}", f"{text} {earlier}".lower()), 1, 0.6)), None)
    assumed = [f"“{typed}” means {title}"] if typed else []  # say how a misspelt place was read, so it can be corrected
    if chose_for_them:
        assumed.insert(0, chose_for_them)
    if not request["days"]:
        request["days"], _ = 3, assumed.append("3 days")
    if not request["people"]:
        request["people"], _ = 2, assumed.append("2 people")
    if request["budget"] and not request["covers"]:
        request["covers"], _ = "whole trip", assumed.append("the budget covers the whole trip, flights not included")
    if request["budget"] and not request["currency"]:
        request["currency"], _ = "USD", assumed.append("the budget is in US dollars")
    low = not request["budget"] and request.get("budget_level") == "low"
    high = not request["budget"] and request.get("budget_level") == "high"
    if not request["budget"]:
        assumed.append("a low budget, so cheaper places" if low else "a high budget, so mid-range and splurge places" if high
                       else "no budget, so a mix of price ranges")
    if not request["start"]:
        assumed.append("no dates yet, so opening days are not checked")
    if remembered:
        said = {"diet": lambda v: " and ".join(v) + " food", "pace": lambda v: f"a {v} pace", "quiet": lambda v: "no crowds",
                "limited_walking": lambda v: "little walking"}
        assumed.append("from your last trip: " + ", ".join(said[k](request[k]) for k in remembered))
    days = min(request["days"], MAX_DAYS)
    asked_cheaper = int((extra or {}).get("cheaper") or 0)
    cheaper = min(asked_cheaper + (1 if low else 0), 2)

    diet = request.get("diet") or []
    likes = [w for w in request["likes"] if w.lower() not in title.lower()] + request.get("search_terms", []) + diet * 2  # diet counts double
    quiet = bool(request.get("quiet"))
    relaxed = request.get("pace") == "relaxed" or request.get("limited_walking")
    reach = 3 if request.get("limited_walking") else 10 if request.get("pace") == "packed" else 6  # km from the day's first stop
    cap, tiers, money_line = money_plan({**request, "days": days})
    if high:
        tiers, money_line = TIERS[1:], "You said money is no object, so I picked mid-range and splurge places to eat."
    if cheaper:
        tiers = tiers[:max(1, len(tiers) - cheaper)]
        cap = cap * 0.75 ** cheaper if cap else cap
        if asked_cheaper:
            money_line += f" Made cheaper on request: {' and '.join(t.lower() for t in tiers)} places only" + \
                (", and a lower cap for the stay." if cap else ".")
        else:
            money_line = f"You asked for a low budget, so I picked {' and '.join(t.lower() for t in tiers)} places only."

    wishes = " ".join(request["likes"] + request.get("search_terms", []) + request["must_see"])
    wish = "snow" if SNOW_WISH.search(wishes) else "warm" if WARM_WISH.search(wishes) else None
    weather = {"wish": wish, "start": request["start"], "days": days, "out": {}} if wish and request["start"] else None
    cities = [(title, *load_city(title, pages[title]))]
    if len([p for p in cities[0][1] if p["kind"] != "sleep"]) < 8:
        with ThreadPoolExecutor(3) as pool:  # Wikimedia asks for 3 requests at once at most
            chosen = pool.map(lambda c: (c[0], *load_city(*c)), choose_cities(pages[title], days, f"{earlier} {text}",
                                                                              [n for n, _ in request.get("cities") or []],
                                                                              request["avoid"], weather))
            cities = list(chosen) or cities
    cities, borrowed = fill_thin(cities, days, started)
    cities = [c for c in cities if any(p["kind"] in ("see", "do") for p in c[1])]
    if not cities:
        return Reply([f"The guide for {title} has too few places for a plan I would trust.\n"
                      f"Try a bigger city nearby, or read what it does have: {guide_link(title)}"], note=note)

    swapped = {plain(a) for a, _ in ((weather or {}).get("out") or {}).get("swaps", [])}  # left out for the weather, not missing
    lost_cities = [n for n, _ in request.get("cities") or [] if plain(canon(n)) not in {plain(c[0]) for c in cities} | swapped]
    ai_days = {plain(canon(n)): d for n, d in request.get("cities") or [] if d}
    shares = [ai_days.get(plain(n)) for n, _, _ in cities]
    if None in shares or sum(shares) != days:
        shares = [days // len(cities) + (i < days % len(cities)) for i in range(len(cities))]
    if diet:  # meals only where the guide says the diet is served, when it names enough of them for one meal a day
        suits = lambda p: all(serves(p, d) for d in diet)
        cities = [(n, [p for p in ps if p["kind"] != "eat" or suits(p)] if sum(p["kind"] == "eat" and suits(p) for p in ps) >= 2 * share else ps, t)
                  for (n, ps, t), share in zip(cities, shares)]
    add_sites([m for m in request["must_see"] if plain(m) not in {plain(c[0]) for c in cities}], cities)
    every_place = [p for _, places, _ in cities for p in places]
    planned = {plain(c[0]) for c in cities} | {plain(title)}
    must, lost = find_must_sees([m for m in request["must_see"] if plain(m) not in planned], every_place)
    lost += [n for n in lost_cities if len(cities) > 1 or n != title]
    for p in must:
        p["tips"] = [p["_trip"]] if p.get("_trip") else []
        warning = next((s for s in sentences(p["text"]) if AVOID.search(s)), None)
        if warning:
            p["tips"].append(f"The guide warns: “{shorten(warning)}”")
        if warning or p["fame"] >= FAMOUS:
            p["tips"].append("Your pick, so it stays. Get there at opening time, before the crowds.")
            other = quieter_near(p, every_place)
            if other:
                p["tips"].append(f"Quieter nearby: {other['name']}, “{reason(other)}”")

    spots = {n: geo_of(t) or next(({"lat": p["lat"], "lon": p["lon"]} for p in ps if p.get("lat") is not None), None)
             for n, ps, t in cities}
    spots = {n: s for n, s in spots.items() if s}
    late = {"wx": FACTS.submit(history, list(spots.values()), request["start"], days) if request["start"] and spots else None,
            "facts": FACTS.submit(country_facts, next(iter(spots.values()), None) or geo_of(pages[title]), request["start"], days,
                                  request.get("passport"), wish, spots),
            "cost": [FACTS.submit(costs, n.split("/")[0]) for n in dict.fromkeys(c[0] for c in cities)][:4]}
    time_left = lambda: TOTAL_SECONDS - 2.5 - (time.monotonic() - started)  # building and sending the reply takes the rest

    def wait(job, cap=3.0):
        try:
            return job.result(timeout=max(0.05, min(cap, time_left() - 0.3))) if job else None
        except Exception:
            return None  # late or failed: that line is left out

    left = time_left()
    keep = (extra or {}).get("keep")
    picks, how, missing, wish_words = pick_stops(f"{earlier} {text}" + (f"\nKeep these sights on the same days, change only where to eat and drink: {keep}" if keep else ""), [(n, allowed([p for p in places if p["kind"] != "sleep"], request["avoid"],
                                                              [m for m in must if m["city"] == n], tiers))
                                                  for n, places, _ in cities], shares, must, likes, quiet, min(left, 7)) \
        if left >= 2 else ([], "no time left", [], {})
    note += f"; stops picked by {how}" if picks else f"; stops picked by rules ({how})"

    day_texts, skips, day, homes, trip_days, swaps, offset, in_plan, built = [], [], 0, [], [], [], 0, [], []
    for index, (name, places, guide_text) in enumerate(cities):
        share = shares[index]
        city_must = [p for p in must if p["city"] == name]
        plan = plan_days([p for p in places if p["kind"] != "sleep"], share, likes, request["avoid"],
                         city_must, tiers, quiet, request["start"] + timedelta(days=day) if request["start"] else None,
                         picks[offset:offset + share], relaxed, reach)
        offset += share
        if not plan:
            continue
        stops = [p for stops in plan for _, p in stops]
        in_plan += stops
        area, middle, example = stay_area(stops, [p for p in places if p["kind"] == "sleep"], tiers)
        home = {**middle, "name": area}
        homes.append((name, area, example))
        travel = leg(built[-1]["c"], built[-1]["home"], name, home, guide_text,
                     any(re.search(r"\b(?:bus|ride|drive|journey|transit)", a, re.I) for a in request["avoid"])) \
            if built and name.split("/")[0] != built[-1]["c"].split("/")[0] and distance_km(built[-1]["home"], home) > 25 else None
        for i, stops in enumerate(plan):
            day_date = request["start"] + timedelta(days=day) if request["start"] else None
            day += 1
            built.append({"n": day, "dt": day_date, "c": name, "stops": stops, "area": area, "home": home,
                          "tr": travel if i == 0 else None})
        skips += warnings(places, guide_text)
        swaps += trap_swaps(places)

    who = f"{request['people']} {'person' if request['people'] == 1 else 'people'}" + (" with kids" if request["kids"] else "")
    places_named = {plain(x) for x in lost} | {plain(c[0].split("/")[0]) for c in cities} | {plain(n) for n, _ in request.get("cities") or []}
    unmet = [w for w in missing if re.search(r"[^\W\d_]{3}", w) and plain(w) not in places_named
             and not any(re.search(rf"\b{re.escape(n)}\b", plain(w)) for n in places_named | {plain(title)} if n)  # "10 days in Peru"
             and not met(w, in_plan, wish_words.get(w, ()))]
    ideas = wish_ideas(unmet, wish_words, cities, started)
    lost += [w for w in unmet if w not in ideas]
    place_ideas(ideas, built)
    wet = rain_swaps(built, rain_by_day(built[0]["home"], request["start"], len(built))) if built else []
    past = dict(zip(spots, wait(late["wx"], 2) or []))  # city: last year's daily weather on these dates
    sunsets, weather_by_day = {}, {}
    for b in built:
        daily = past.get(b["c"]) or {}
        i = b["n"] - 1
        try:
            sunset = daily["sunset"][i]
            sunsets[b["n"]] = int(sunset[11:13]) * 60 + int(sunset[14:16])
        except (KeyError, IndexError, TypeError, ValueError):
            pass
        try:
            weather_by_day[b["n"]] = [round(daily["temperature_2m_mean"][i]), round((daily["snow_depth_max"][i] or 0) * 100),
                                      round(daily["precipitation_sum"][i] or 0, 1)]
        except (KeyError, IndexError, TypeError):
            pass
    dark = daylight_swaps(built, sunsets)
    jobs = [FACTS.submit(walk_routes, built, min(2.0, time_left() - 1)) if time_left() > 2.5 else None,
            FACTS.submit(pageviews, [p for b in built for _, p in b["stops"]]) if time_left() > 1.5 else None]
    routed = bool(wait(jobs[0], 2.5))
    wait(jobs[1], 1.5)
    arrive, leave = request.get("arrive"), request.get("leave")
    for b in built:
        start = b["tr"]["m"] + 8 * 60 + 30 if b["tr"] else arrive + 90 if arrive and b["n"] == 1 else None
        end = leave - 150 if leave and b["n"] == len(built) else None  # time to reach the airport or station
        rows = schedule(fit(b["stops"], start, end), b["dt"].weekday() if b["dt"] else None, start)
        rows = [r for r in rows if end is None or r[1] <= end] or rows[:1]  # the AI's times can run later than the template
        day_texts.append(day_message(b["n"], b["dt"], b["c"], rows, b["area"], b["home"], b["tr"]))
        trip_days.append({**trip_day(b["n"], b["dt"], b["c"], rows, b["area"], b["home"]), **({"tr": b["tr"]} if b["tr"] else {}),
                          **({"rn": b["rain"]} if b.get("rain") else {}),
                          **({"ss": sunsets[b["n"]]} if b["n"] in sunsets else {}),
                          **({"wx": weather_by_day[b["n"]]} if b["n"] in weather_by_day else {})})
    meals = [p for b in built for w, p in b["stops"] if p["kind"] == "eat"]
    unsure = [d for d in diet if not all(serves(p, d) for p in meals)]
    facts = wait(late["facts"], 2) or {}
    cost = [c for c in (wait(j, 1) for j in late["cost"]) if c]
    out = (weather or {}).get("out") or {}
    word = {"snow": "snow on the ground", "warm": "a warm day (22 °C or more)"}.get(wish)
    season = [f"I swapped {a} for {b}, which had {word} on {out['fits'][b][0]} of {out['fits'][b][1]} days on these dates in {out['year']}"
              for a, b in out.get("swaps", [])]
    holiday_lines = [f"{d:%a %d %b} is {n}, a public holiday: expect crowds, and check opening hours" for d, n in facts.get("hol") or []][:3]
    times = season + holiday_lines + \
        ([f"sunset is early (about {clock(min(sunsets.values()))}), so outdoor sights moved to the morning on day "
          f"{', '.join(map(str, dark))}"] if dark else []) + \
        ([facts["adv"]["t"].rstrip(".")] if facts.get("adv") and facts["adv"]["w"] else []) + \
        ([f"rain is likely on day {', '.join(map(str, wet))}, so indoor sights go there and outdoor ones on drier days"] if wet else []) + \
        ([f"{title}'s guide is short, so I added sights from {', '.join(borrowed)} nearby"] if borrowed else []) + \
        ([f"the guide doesn't say which places here suit {' or '.join(unsure)} diets, so ask when you arrive"] if unsure else []) + \
        ([f"day 1 starts after you arrive at {clock(arrive)}"] if arrive else []) + \
        ([f"the last day ends by {clock(leave - 150)}, in time for your {clock(leave)} departure"] if leave else [])
    idea_lines = [f"**{i['w'][:1].upper()}{i['w'][1:]}:** “{i['q']}” ([{i['pg']} guide]({guide_link(i['pg'])})"
                  + (f", about {i['km']} km away)" if i["km"] else ")") + (f" Added to day {i['on']}." if i.get("on") else "")
                  for i in ideas.values()]
    lost_line = "My travel guide lists no place for: " + ", ".join(
        f"[{w}](https://www.google.com/search?q={urllib.parse.quote_plus(f'{w} {title}')})" for w in lost) + "."
    head = [f"## {days} day{'s' if days > 1 else ''} in {title}, minus the traps",
            f"For {who}" + (f" · from {request['start']:%a %d %b}" if request["start"] else "") +
            (f" · budget {request['currency']} {request['budget']:,.0f} for the {request['covers']}" if request["budget"] else "")]
    if assumed:
        head.append("I assumed: " + "; ".join(assumed) + ". Tell me if that is wrong.")
    if times:
        head.append("Good to know: " + "; ".join(times) + ".")
    if request["days"] > MAX_DAYS:
        head.append(f"I plan up to {MAX_DAYS} days at a time, so here is your first week.")
    for name, area, example in homes:
        place_name = area if area == name else f"{area}, {name}"
        airbnb, booking = stay_links(area, name, {**request, "days": days}, cap)
        terms = [place_name] + ([f"{request['start']:%d %b} to {request['start'] + timedelta(days=days):%d %b}"]
                                if request["start"] else []) + [f"{request['people']} guests"] + \
            ([f"under {request['currency']} {cap:,.0f} a night"] if cap else [])
        head.append(f"\n**Where to stay: {place_name}.** It is closest to most of your stops.")
        if example:
            head.append(f"The guide's nearest pick here: {example['name']}, “{reason(example)}”")
        head.append(f"Search terms: {' · '.join(terms)}\n[Airbnb]({airbnb}) · [Booking.com]({booking})\n"
                    "You choose the place: where you sleep is personal, so I give you the search, not a booking.")
    head.append(f"\n**Money:** {money_line}")
    if lost:
        head.append(lost_line + " They may well exist there: the links search for local tours. Use a free hour for them.")
    if idea_lines:
        head.append("**For your wishes, from the guide** (not on the timed plan, so add them on a free day):\n" + "\n".join(idea_lines))
    head.append("Your days follow, one message each." if SEPARATE_MESSAGES else "Your days follow.")
    if day < days:
        head.append(f"The guide only had enough good places for {day} of your {days} days.")

    page = page_link(trip := {
        "v": 1, "ti": title, "d": day, "pp": request["people"], "k": bool(request["kids"]),
        "st": request["start"].isoformat() if request["start"] else "",
        "bu": f"{request['currency']} {request['budget']:,.0f} for the {request['covers']}" if request["budget"] else "",
        "as": assumed, "gk": times, "nf": lost, "wi": [{k: v for k, v in i.items() if k != "place"} for i in ideas.values()], "ban": banner(pages[title]), "mo": money_line, "qu": bool(request.get("quiet")), "days": trip_days, "sw": swaps[:3],
        "sk": [s.replace("**", "") for s in skips[:4]], "src": [n for n, _, _ in cities],
        "hol": [[d.isoformat(), n] for d, n in facts.get("hol") or []], "adv": facts.get("adv"), "visa": facts.get("visa"),
        "ski": facts.get("ski") or [], "cost": cost, "wy": out.get("year") or (next(iter(past.values()))["year"] if past else None),
        "cr": [c for c, used in (("Open-Meteo", bool(past) or bool(out)), ("OpenStreetMap contributors, routes by Valhalla", routed),
                                 ("Nager.Date", bool(facts.get("hol"))), ("GOV.UK", bool(facts.get("adv"))),
                                 ("TieredTravel", bool(cost)), ("Data: Veabird", bool(facts.get("ski"))),
                                 ("Can I enter", bool(facts.get("visa")))) if used],
        "stay": [{"c": n, "a": a, "ex": {"n": e["name"], "q": reason(e)} if e else None,
                  "links": stay_links(a, n, {**request, "days": days}, cap)} for n, a, e in homes]})
    page = (short_link(page) if time_left() > 1 else None) or page
    head.append(f"\n**See it as a visual plan:** [open it]({page}). Map, photos, day timeline and weather, easy to share with your group.")

    tail = []
    if skips:
        tail += ["### Skip or watch out"] + [f"- {s}" for s in skips[:4]]
    tail.append("Check opening hours before you go. Quotes, hours and prices are from Wikivoyage (CC BY-SA): "
                + ", ".join(f"[{n}]({guide_link(n)})" for n, _, _ in cities))
    # Chat markdown joins single line breaks into one paragraph, so give every line its own.
    messages = [re.sub(r"(?<=[^\n])\n(?=[^\n])", "\n\n", m) for m in ("\n".join(head), *day_texts, "\n".join(tail))]
    if not SEPARATE_MESSAGES:  # one chat message, as short as it gets: the card and the trip page carry every detail
        brief = head[:2] + (["I assumed: " + "; ".join(assumed) + ". Tell me if that is wrong."] if assumed else []) \
            + (["Good to know: " + "; ".join(times) + "."] if times else [])
        brief += [f"Travel day {d['n']}: {d['tr']['f']} to {d['tr']['t']}, about {d['tr']['km']:,} km. {d['tr']['how']}, "
                  f"about {hours_text(d['tr']['m'])}." for d in trip_days if d.get("tr")]
        brief += [line for line in head if line.startswith(("I plan up to", "The guide only had"))]
        brief += [money_line] if asked_cheaper else []
        brief += ["**For your wishes, from the guide:**\n" + "\n".join(idea_lines)] if idea_lines else []
        brief += [lost_line + " They may well exist there: the links search for local tours."] if lost else []
        brief.append(f"**See your full plan:** [open it]({page}). Times, map, photos and directions, easy to share.")
        messages = ["\n\n".join(brief)]
    saved = {k: request[k] for k in ("people", "kids", "budget", "currency", "covers", "days")}
    saved["prefs"] = {k: request.get(k) for k in PREFS if request.get(k) not in (None, [], False)}
    saved["start"], saved["cheaper"] = trip["st"], cheaper
    language = request.get("language")
    if language and language != "en" and TOTAL_SECONDS - 3 - (time.monotonic() - started) >= 2:
        links = re.findall(r"\]\((https?://[^)\s]+)\)", messages[0])
        short = messages[0]
        for i, url in enumerate(links):
            short = short.replace(f"]({url})", f"](L{i})", 1)  # the long page link would not fit the model's answer
        done, how_said = call_models(TRANSLATE_PROMPT.format(language=language), json.dumps({"text": short}, ensure_ascii=False),
                                     400, TOTAL_SECONDS - 3 - (time.monotonic() - started))
        said = (done or {}).get("text")
        if isinstance(said, str) and all(said.count(f"](L{i})") == 1 for i in range(len(links))):  # every link came back, else keep English
            for i, url in enumerate(links):
                said = said.replace(f"](L{i})", f"]({url})")
            messages[0] = said + "\n\n" + "(The full plan and the guide's quotes are in English.)"
            note += f"; reply in {language}"
    return Reply(messages, note=note,
                 card=trip_card(trip, page), trip=trip, request=saved)


# ---------- the plan as data: trip page and card ----------

PAGE = "https://siddkumdev.github.io/skip-the-traps/"


def trip_day(number, day_date, city, rows, area, home):
    """One day as short-keyed data for the trip page link: t arrive, l leave (minutes), mv move to here."""
    stops, free = [], None
    for arrive, leave, when, place, way in rows:
        if when == "Evening" and stops and free is None:
            free = {"at": stops[-1]["l"], "m": arrive - (way[2] + SLACK if way else 0) - stops[-1]["l"]}
        stops.append({"t": arrive, "l": leave, "w": when, "n": place["name"], "q": reason(place), "b": label(place),
                      "k": place["kind"], **({"la": None, "lo": None, "ad": f"{place['addr']}, {place['city']}"} if place.get("approx")
                                             else {"la": round(place["lat"], 5), "lo": round(place["lon"], 5)}),
                      "h": place["hours"], "p": place["price"], "e": place.get("edited", ""),
                      "wd": place.get("wikidata", ""), "im": place.get("image", ""),
                      "mv": [way[0], round(way[1], 1), way[2]] if way else 0, "tp": place.get("tips", []),
                      **({"pv": place["pv"]} if place.get("pv") else {}),
                      **({"qe": shorten(next(x for x in sentences(place["text"]) if QUIET.search(x)))} if QUIET.search(place["text"]) else {})})
    back = move(rows[-1][3], home)
    return {"n": number, "dt": day_date.isoformat() if day_date else "", "c": city, "s": stops, "fr": free,
            "home": {"a": area, "la": round(home["lat"], 5), "lo": round(home["lon"], 5), "mv": [back[0], round(back[1], 1), back[2]]}}


def trap_swaps(places):
    """Each place the guide warns about, paired with the nearest good place of the same sort within 2 km."""
    sort = {"eat": "food", "drink": "food", "see": "sight", "do": "sight"}
    pairs = []
    for trap in places:
        warning = next((x for x in sentences(trap["text"]) if TRAP.search(shorten(x))), None)
        if trap["kind"] not in sort or not warning:
            continue
        options = [p for p in places if sort.get(p["kind"]) == sort[trap["kind"]] and p["name"] != trap["name"]
                   and not AVOID.search(p["text"]) and p["fame"] < FAMOUS and distance_km(p, trap) < 2]
        go = min(options, key=lambda p: distance_km(p, trap) - (1 if LOCAL.search(p["text"]) else 0), default=None)
        pairs.append({"skip": {"n": trap["name"], "q": shorten(warning)},
                      "go": {"n": go["name"], "q": reason(go), "la": round(go["lat"], 5), "lo": round(go["lon"], 5),
                             "km": round(distance_km(go, trap), 1)} if go else None})
    pairs.sort(key=lambda pair: pair["go"] is None)
    return pairs


def banner(wikitext):
    """The guide's wide banner photo, as a link that needs no extra request now."""
    name = re.search(r"\{\{\s*pagebanner\s*\|\s*(?:file:|image:)?([^|}\n]+)", wikitext, re.I)
    return name.group(1).strip() if name else ""


def file_url(name, width=1200):
    return f"https://en.wikivoyage.org/wiki/Special:FilePath/{urllib.parse.quote(name.replace(' ', '_'))}?width={width}"


def pack(data):
    """Data -> short text for a link: JSON, raw deflate, base64url. The trip page unpacks it in the browser."""
    squeeze = zlib.compressobj(9, zlib.DEFLATED, -15)
    raw = squeeze.compress(json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()) + squeeze.flush()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def unpack(text):
    return json.loads(zlib.decompress(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)), -15))


def page_link(trip, day=None):
    """The trip page link. Empty stop fields are left out: the page treats a missing field as empty."""
    slim = {**trip, "days": [{**d, "s": [{k: v for k, v in x.items() if v not in ("", [], None, 0) or k in ("t", "l", "la", "lo")}
                                          for x in d["s"]]} for d in trip["days"]]}
    return PAGE + "#" + (f"d={day}&" if day else "") + "t=" + pack(slim)


def day_title(d):
    return f"Day {d['n']}" + (f" · {date.fromisoformat(d['dt']):%a %d %b}" if d["dt"] else "")


def day_maps(d):
    points = [urllib.parse.quote(f"{s['n']}, {s['ad']}") if s["la"] is None else f"{s['la']},{s['lo']}" for s in d["s"]] \
        + [f"{d['home']['la']},{d['home']['lo']}"]
    return "https://www.google.com/maps/dir/" + "/".join(points) + "/"


def stop_rows(d, quiet=False):
    """Card list rows for one day: time and name, the guide's words, then when to leave and how to get on."""
    items, tr = [], d.get("tr")
    sky = ([f"Sunset about {clock(d['ss'])}"] if d.get("ss") else []) + \
        ([f"same day last year: about {d['wx'][0]} °C" + (f", {d['wx'][1]} cm of snow on the ground" if d["wx"][1] else "")
          + (f", {d['wx'][2]} mm of rain or snow" if d["wx"][2] >= 1 else ", dry")] if d.get("wx") else [])
    if sky:
        items.append({"children": [{"type": "text", "value": " · ".join(sky), "style": "muted"}]})
    if tr:
        items.append({"children": [
            {"type": "heading", "value": f"Travel · {tr['f']} to {tr['t']}", "level": 3},
            {"type": "text", "value": f"About {tr['km']:,} km. {tr['how']}, about {hours_text(tr['m'])} door to door."
                                      + (f" The guide: “{tr['q']}”" if tr["q"] else "")},
            {"type": "text", "value": f"Compare trains, buses and flights: {tr['url']}", "style": "muted"}]})
    for i, x in enumerate(d["s"]):
        meal = {"Lunch": "Lunch: ", "Evening": "Dinner: " if x["k"] == "eat" else "Drinks: ", "Late": "Late: "}.get(x["w"], "")
        if x["w"] == "Evening" and d["fr"] and not any(y["w"] == "Evening" for y in d["s"][:i]):
            items.append({"children": [{"type": "text", "value": f"{clock(d['fr']['at'])}–{clock(d['fr']['at'] + d['fr']['m'])} · Free time, about "
                                        f"{round(d['fr']['m'] / 30) / 2:g} h. Rest, wander, or catch up.", "style": "muted"}]})
        after = d["s"][i + 1]["mv"] if i + 1 < len(d["s"]) else d["home"]["mv"]
        onward = f"{after[0].lower().replace('public transport or taxi', 'transit or taxi')} {after[2]} min"
        children = [{"type": "heading", "value": f"{clock(x['t'])} · {meal}{x['n']}", "level": 3}]
        if x["im"] and x["k"] not in ("eat", "drink"):  # restaurants get no photo rather than a wrong one
            children.append({"type": "image", "src": file_url(x["im"], 600), "alt": x["n"], "aspect_ratio": "16:9"})
        children.append({"type": "text", "value": f"“{x['q']}”"})
        if x["b"]:
            children.append({"type": "badge", "label": x["b"].capitalize(), "variant": "info"})
        if quiet and x.get("qe"):
            children.append({"type": "text", "value": f"Quiet, the guide says: “{x['qe']}”" if x["qe"] != x["q"] else "Quiet, in the guide's words above.", "style": "muted"})
        children.append({"type": "text", "value": (f"Price (guide): {x['p']}" if x["p"] else "No price in the guide")
                         + (f" · about {x['pv']:,} Wikipedia views in 30 days" if x.get("pv") else ""), "style": "muted"})
        children.append({"type": "text", "value": f"Leave {clock(x['l'])} · then {onward}", "style": "muted"})
        items.append({"children": children})
    return items


def trip_card(trip, page):
    """The ASI:One card: the promise, a Skip/Go pair, days that fold open, and buttons that change the plan."""
    who = f"{trip['pp']} {'person' if trip['pp'] == 1 else 'people'}" + (" with kids" if trip["k"] else "")
    facts = [who] + ([f"from {date.fromisoformat(trip['st']):%a %d %b}"] if trip["st"] else []) + \
        ([trip["bu"]] if trip["bu"] else [])
    children = []
    if trip["ban"]:
        children.append({"type": "image", "src": file_url(trip["ban"]), "alt": trip["ti"], "aspect_ratio": "7:1"})
    children += [{"type": "button", "label": "See it as a visual plan", "primary": True,
                  "action": {"selection": {"action": "page"}, "redirect": page}},
                 {"type": "text", "value": "Map, photos, day timeline and weather, on one page you can share. "
                                           "For live bus and metro times, tap Open day in Maps.", "style": "muted"}]
    pair = next((p for p in trip["sw"] if p["go"]), trip["sw"][0] if trip["sw"] else None)
    if pair:
        badges = [{"type": "badge", "label": f"Skip: {pair['skip']['n']}", "variant": "warning"}]
        badges += [{"type": "badge", "label": f"Go: {pair['go']['n']}", "variant": "info"}] if pair["go"] else []
        children.append({"type": "group", "direction": "row", "gap": 8, "children": badges})
    else:
        children.append({"type": "text", "value": "The travel guide warns about no tourist traps for this trip, so there was nothing to swap.", "style": "muted"})
    if trip.get("mo"):
        children.append({"type": "text", "value": "Money: " + trip["mo"] + " Each stop shows the price the guide lists, in local money.", "style": "muted"})
    if trip["as"]:
        children.append({"type": "text", "value": "I assumed: " + "; ".join(trip["as"]) + ".", "style": "muted"})
    if trip.get("gk"):
        children.append({"type": "text", "value": "Good to know: " + "; ".join(trip["gk"]) + ".", "style": "muted"})
    for i in trip.get("wi", []):
        children.append({"type": "text", "value": f"For {i['w']}: “{i['q']}” ({i['pg']} guide"
                                                  + (f", about {i['km']} km away)" if i["km"] else ")")
                                                  + (f". Added to day {i['on']}." if i.get("on") else "")})
    for c in trip.get("cost") or []:
        ti = c["ti"]
        children.append({"type": "text", "style": "muted", "value": f"Typical daily spend in {c['c']}: " + ", ".join(
            f"{label} USD {ti[k][0]}–{ti[k][1]}" for k, label in (("budget", "budget"), ("midrange", "mid-range"), ("luxury", "luxury")) if k in ti)
            + (f". Transit day pass about USD {c['pass']}" if c.get("pass") else "") + (f". Tipping: {c['tip']}" if c.get("tip") else "")
            + f" (TieredTravel: {c['u']})"})
    if trip.get("visa"):
        v = trip["visa"]
        children.append({"type": "text", "value": f"Visa on a {v['p']} passport: {v['t']}" + (f", up to {v['d']} days" if v.get("d") else "")
                         + (f". Official site: {v['u']}" if v.get("u") else "") + ". From Can I enter; check the official site before you book."})
    if trip.get("adv"):
        children.append({"type": "text", "value": f"{trip['adv']['t']} {trip['adv']['u']}", "style": "muted"})
    for r in trip.get("ski") or []:
        children.append({"type": "text", "value": f"Skiing near {r['c']}: {r['n']}, about {r['km']} km away. {r['u']} (Data: Veabird)"})
    if trip.get("nf"):
        children.append({"type": "text", "value": "My travel guide lists no place for: " + ", ".join(trip["nf"]) + ". They may well exist there; look for a local tour.", "style": "muted"})
    items = []
    for d in trip["days"]:
        route = (f"From {d['tr']['f']} · " if d.get("tr") else "") + " → ".join(x["n"] for x in d["s"] if x["w"] not in ("Evening", "Late"))
        item = {"label": f"{day_title(d)} · {d['c']}", "subtitle": route, "default_open": d["n"] == 1,
                "children": [{"type": "list", "items": stop_rows(d, trip.get("qu"))},
                             {"type": "group", "direction": "row", "gap": 8, "children": [
                                 {"type": "button", "label": "Open day in Maps",
                                  "action": {"selection": {"action": "maps", "day": d["n"]}, "redirect": day_maps(d)}},
                                 {"type": "button", "label": "Running late", "action": {"selection": {"action": "late", "day": d["n"]}}}]}]}
        if d["fr"]:
            item["badge"] = {"label": f"{round(d['fr']['m'] / 30) / 2:g} h free", "variant": "info"}
        items.append(item)
    children.append({"type": "accordion", "items": items})
    tune = [{"type": "button", "label": "Make it cheaper", "action": {"selection": {"action": "cheaper"}}},
            {"type": "button", "label": f"{trip['pp'] + 2} people", "action": {"selection": {"action": "people", "people": trip["pp"] + 2}}}]
    if not trip["k"]:
        tune.append({"type": "button", "label": "Add kids", "action": {"selection": {"action": "kids"}}})
    children.append({"type": "group", "direction": "row", "gap": 8, "children": tune})
    children.append({"type": "button", "label": "Open the visual plan",
                     "action": {"selection": {"action": "page"}, "redirect": page}})
    if trip.get("cr"):
        children.append({"type": "text", "value": "Places and quotes: Wikivoyage (CC BY-SA). Also: " + ", ".join(trip["cr"]) + ".", "style": "muted"})
    days = f"{trip['d']} day{'s' if trip['d'] > 1 else ''}"
    return {"root": {"type": "section", "title": f"{days} in {trip['ti']}, minus the traps",
                     "subtitle": " · ".join(facts), "children": children}}


def card_metadata(kind, payload):
    return {"card_protocol_version": "1", "requires_card_interaction": "true", "card_kind": kind,
            "card_payload": json.dumps(payload, ensure_ascii=False), "preferred_drawer_width_px": "560"}


def depth(node):
    """Nesting depth of a card tree, counted the way the 8-level limit counts nodes."""
    if isinstance(node, dict):
        kids = [node[k] for k in ("children", "items") if k in node] + ([node["root"]] if "root" in node else [])
        return 1 + max((depth(k) for k in kids), default=0)
    if isinstance(node, list):
        return max((depth(k) for k in node), default=0)
    return 0


# ---------- running late ----------

def shift_day(d, at, minutes):
    """New times when the traveller leaves stop `at` late. Slack and free time absorb it first; if dinner would
    still move more than 30 minutes, the afternoon stop after `at` is dropped. Returns (new day, dropped name)."""
    def run(stops):
        out, prev = [], None
        for i, x in enumerate(stops):
            x = dict(x)
            if prev is not None and i > at:
                way = x["mv"][2] if x["mv"] else 0
                x["t"], x["l"] = max(x["t"], prev + way), max(x["t"], prev + way) + x["l"] - x["t"]
            if i == at:
                x["l"] += minutes
            out.append(x)
            prev = x["l"]
        return out
    stops, dropped = run(d["s"]), None
    dinner = next((i for i, x in enumerate(d["s"]) if x["w"] == "Evening"), None)
    if dinner is not None and stops[dinner]["t"] - d["s"][dinner]["t"] > 30:
        cut = next((i for i in range(dinner - 1, at, -1) if d["s"][i]["w"] == "Afternoon"), None)
        if cut is not None:
            dropped = d["s"][cut]["n"]
            kept = d["s"][:cut] + d["s"][cut + 1:]
            nxt = dict(kept[cut])
            way = move(*({"lat": x["la"], "lon": x["lo"], "approx": x["la"] is None} for x in (kept[cut - 1], nxt)))
            nxt["mv"] = [way[0], round(way[1], 1), way[2]]
            stops = run(kept[:cut] + [nxt] + kept[cut + 1:])
    new = {**d, "s": stops}
    dinner = next((x for x in stops if x["w"] == "Evening"), None)
    if dinner and d["fr"]:
        before = stops[stops.index(dinner) - 1]
        new["fr"] = {"at": before["l"], "m": max(0, dinner["t"] - (dinner["mv"][2] + SLACK if dinner["mv"] else 0) - before["l"])}
    return new, dropped


def late_form(d):
    choices = [{"value": str(i), "label": f"{clock(x['t'])} · {x['n']}"} for i, x in enumerate(d["s"][:-1])]
    return {"root": {"type": "section", "title": f"Running late on {day_title(d)}",
                     "subtitle": "Pick where you are and how late. You see the new times before anything changes.",
                     "children": [{"type": "text", "value": "Where are you now?", "style": "emphasis"},
                                  {"type": "choice_grid", "name": "at", "layout": "list", "choices": choices},
                                  {"type": "text", "value": "How late?", "style": "emphasis"},
                                  {"type": "choice_grid", "name": "minutes", "layout": "list",
                                   "choices": [{"value": m, "label": f"{m} min"} for m in ("15", "30", "60")]},
                                  {"type": "button", "label": "Show new times", "primary": True,
                                   "action": {"selection": {"action": "late_preview", "day": d["n"]}}}]}}


def late_review(d, new, dropped, at, minutes):
    rows = [{"label": x["n"], "value": f"{clock(x['t'])} → {clock(y['t'])}"}
            for x in d["s"] for y in new["s"] if x["n"] == y["n"] and x["t"] != y["t"]]
    if d["fr"] and new["fr"]:
        rows.append({"label": "Free time", "value": f"{round(d['fr']['m'] / 30) / 2:g} h → {round(new['fr']['m'] / 30) / 2:g} h"})
    if dropped:
        rows.append({"label": "Dropped to keep dinner", "value": dropped})
    if not rows:
        rows = [{"label": "Nothing moves", "value": "Your slack and free time cover it"}]
    keep = {"day": d["n"], "at": at, "minutes": minutes}
    return {"title": f"{minutes} min late on {day_title(d)}", "summary_rows": rows,
            "approve_cta": {"label": "Use new times", "selection": {"action": "late_apply", **keep}, "primary": True},
            "reject_cta": {"label": "Keep the plan", "selection": {"action": "late_keep"}}}


def day_card(d, page):
    return {"root": {"type": "section", "title": f"{day_title(d)} · {d['c']}, new times", "children": [
        {"type": "list", "items": stop_rows(d)},
        {"type": "group", "direction": "row", "gap": 8, "children": [
            {"type": "button", "label": "Open day in Maps", "action": {"selection": {"action": "maps", "day": d["n"]}, "redirect": day_maps(d)}},
            {"type": "button", "label": "Open trip page", "primary": True, "action": {"selection": {"action": "page"}, "redirect": page}}]}]}}


# ---------- follow-ups from buttons ----------

FOLLOW_UP = re.compile(r"\b(cheaper|running late|late_preview|late_apply|late_keep)\b", re.I)  # button names


def read_action(text):
    """A button's selection as a dict: JSON for a direct chat, or the planner's prose. None for a new request."""
    # The planner may wrap the button's selection in a sentence, so also try each {...} inside the text.
    for chunk in [text] + re.findall(r"\{[^{}]*\}", text):
        try:
            data = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(data, dict) and "action" in data:
            return {k: str(v) for k, v in data.items()}
    found = FOLLOW_UP.search(text)
    if not found:  # typed words: the AI reads them with the last plan and says if they start a new trip
        return {"action": "details", "text": text}
    word = found.group(1).lower()
    numbers = {k: m.group(1) for k, pattern in (("day", r"day\D{0,4}(\d+)"), ("at", r"\bat\D{0,4}(\d+)"),
                                                ("minutes", r"(\d+)\s*min")) if (m := re.search(pattern, text, re.I))}
    for name in ("late_preview", "late_apply", "late_keep"):
        if name in word:
            return {"action": name, **numbers}
    if word == "running late":
        return {"action": "late", **numbers}
    if word == "cheaper":
        return {"action": "cheaper"}
    return {"action": "details", "text": text}  # typed words ("with kids", "from 2 May"): the AI reads them with the last plan


# ---------- chat ----------

BUSY = ("The travel guide is busy right now, so I have no plan for you yet. Send the same message "
        "again in a minute, or search the guide yourself: https://en.wikivoyage.org")


async def reply_to(text, earlier="", extra=None):
    text = re.sub(r"^\s*(?:@[\w.-]+[\s,:]*)+", "", text) or text  # ASI:One starts chats with "@skipthetraps "
    try:
        return await asyncio.wait_for(asyncio.to_thread(answer, text, earlier, None, extra, time.monotonic()), TOTAL_SECONDS)
    except (OSError, asyncio.TimeoutError):
        return Reply([BUSY], note="guide busy or too slow")


def count_user(sender):
    """Tell Merry Shipmas someone used the agent. Only a scrambled ID leaves, and a failure never matters.

    Same format as fetch_users_ping.py in github.com/nerdconf/shipmas-starter.
    """
    project, key = os.getenv("MS_PROJECT_ID", "").strip(), os.getenv("MS_INGEST_KEY", "").strip()
    if not (project and key):
        return "off, MS_PROJECT_ID or MS_INGEST_KEY is not set"
    digest = hmac.digest(key.encode(), f"{project}:fetch:{sender.strip()}".encode(), "sha256").hex()
    body = json.dumps({"project_id": project, "channel": "fetch", "hashed_person_id": f"u_{digest[:24]}"})
    request = urllib.request.Request("https://app.merryshipmas.com/api/v1/public/users", body.encode(),
                                     {"Content-Type": "application/json"}, method="POST")
    request.add_unredirected_header("X-MS-Ingest-Key", key)
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return f"HTTP {response.status}"
    except Exception as error:
        return f"failed, {getattr(error, 'code', type(error).__name__)}"


chat = Protocol(spec=chat_protocol_spec)


def say(text, card=None, kind="custom"):
    content = [TextContent(type="text", text=text)]
    if card:
        content.append(MetadataContent(metadata=card_metadata(kind, card)))
    return ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(), content=content)


KEEP_HOURS = 24  # how long the buttons on a plan keep working


async def follow_up(action, saved):
    """(text, card, card kind, Reply or None) for a button press on a saved plan."""
    trip, name = unpack(saved["trip"]), action["action"]
    if name == "page":
        return "Opened your trip page. Use its Share button to send it to your group.", None, "custom", None
    if name == "maps":
        return f"Opened day {action.get('day') or 1} in Google Maps. Tap a leg there for live bus and metro times.", None, "custom", None
    if name == "late_keep":
        return "Kept your plan as it was.", None, "custom", None
    if name.startswith("late"):
        today = date.today().isoformat()
        number = int(action.get("day") or next((d["n"] for d in trip["days"] if d["dt"] == today), 1))
        d = trip["days"][min(max(number, 1), len(trip["days"])) - 1]
        if name == "late":
            return f"Running late on {day_title(d)}? Pick where you are and how late.", late_form(d), "custom", None
        at, minutes = max(0, min(int(action.get("at") or 0), len(d["s"]) - 2)), int(action.get("minutes") or 15)
        new, dropped = shift_day(d, at, minutes)
        if name == "late_preview":
            return f"Here is {day_title(d)} if you leave {d['s'][at]['n']} {minutes} min late.", \
                late_review(d, new, dropped, at, minutes), "review", None
        trip["days"][d["n"] - 1] = new
        lines = [f"{clock(x['t'])} · {x['n']}" for x in new["s"]]
        text = f"New times for {day_title(d)}:\n\n" + "\n\n".join(lines) + (f"\n\nDropped: {dropped}." if dropped else "")
        return text, day_card(new, page_link(trip, d["n"])), "custom", Reply([text], trip=trip, request=saved["request"])
    extra = dict(saved["request"])
    extra["start"] = date.fromisoformat(extra["start"]) if extra.get("start") else None
    if name == "cheaper":
        extra["cheaper"] = min(int(extra.get("cheaper") or 0) + 1, 2)
        extra["keep"] = "; ".join(f"day {d['n']}: " + ", ".join(x["n"] for x in d["s"] if x["w"] in ("Morning", "Afternoon"))
                                  for d in trip["days"])  # only food and drink should change
    elif name == "kids":
        extra["kids"] = True
    elif name == "people":
        extra["people"] = int(action.get("people") or extra["people"])
    else:  # new details in words: the latest message wins, the saved plan fills the gaps
        reply = await reply_to(action.get("text", ""), saved["text"], {"cheaper": extra.get("cheaper")})
        return None, None, "custom", reply
    return None, None, "custom", await reply_to(saved["text"], "", extra)


def changed_text(earlier, action, text):
    """The trip in words after a change, so the next change still knows every earlier one."""
    said = {"details": text, "kids": "We bring kids.",
            "people": f"We are {action.get('people')} people in total."}.get(action["action"], "")
    return f"{earlier}\n{said}"[-1500:] if said else earlier


TRANSLATE_PROMPT = """Translate the "text" value into the language with code {language}. Keep Markdown, link targets such as (L0),
numbers, dates and place names exactly as they are. Reply with JSON only: {{"text": "..."}}"""

CACHE_HOURS, CACHE_SIZE = 24, 40
PREFS = ("diet", "pace")  # how someone travels, kept across their trips; true/false wishes can't be told apart from "not said"


def cached(ctx, text):
    """The same message sent again within a day gets the same plan, at no AI cost (judges all send the example)."""
    try:
        hit = (ctx.storage.get("cache") or {}).get(CACHE_V + " ".join(text.lower().split()))
        if hit and time.time() - hit["at"] < CACHE_HOURS * 3600:
            trip = unpack(hit["trip"])
            return Reply(hit["messages"], note="from the 24 h cache", card=trip_card(trip, page_link(trip)), trip=trip,
                         request={**hit["request"], "prefs": {}})
    except Exception:  # a broken cache only costs the saving
        return None


def remember(ctx, text, reply):
    """Keep only plans the AI both read and picked, with nobody's saved preferences in them."""
    note = reply.note or ""
    if not reply.trip or "cache" in note or note.startswith("read by simple patterns") or "stops picked by rules" in note:
        return
    try:
        store = ctx.storage.get("cache") or {}
        store[CACHE_V + " ".join(text.lower().split())] = {"messages": reply.messages, "trip": pack(reply.trip),
                                                 "request": {**reply.request, "prefs": {}}, "at": time.time()}
        ctx.storage.set("cache", dict(sorted(store.items(), key=lambda kv: kv[1]["at"])[-CACHE_SIZE:]))
    except Exception:
        pass


@chat.on_message(ChatMessage)
async def on_message(ctx: Context, sender: str, msg: ChatMessage):
    await ctx.send(sender, ChatAcknowledgement(timestamp=datetime.now(timezone.utc), acknowledged_msg_id=msg.msg_id))
    text = " ".join(c.text for c in msg.content if isinstance(c, TextContent)).strip()
    text = re.sub(r"@\S+", "", text).strip()[:500]  # ASI:One can put the agent's handle in front
    if not text:
        return
    counting = asyncio.create_task(asyncio.to_thread(count_user, sender))
    chat_id = str(getattr(ctx, "session", "") or "")
    key, latest = f"trip:{sender}:{chat_id}", f"trip:{sender}"  # each chat keeps its own plan
    action = read_action(text)
    saved = ctx.storage.get(key) or (ctx.storage.get(latest) if action and action["action"] != "details" else None) or {}  # a button may come in a new chat
    if time.time() - saved.get("at", 0) > KEEP_HOURS * 3600:
        saved = {}
    card, kind, base = None, "custom", text
    try:
        if action and saved:
            words, card, kind, reply = await follow_up(action, saved)
            if words is not None:
                base = saved["text"]  # Running late, Maps, page: the trip's words stay as they were
                reply = reply or Reply([words])
                reply.messages = [words]
            elif reply.trip and reply.trip["ti"] == unpack(saved["trip"])["ti"]:  # a change: keep every change so far
                base = changed_text(saved["text"], action, text)
        elif action and text.startswith("{"):
            reply = Reply(["That plan has expired. Send your trip again, for example:\n\n" + EXAMPLE])
        else:
            prefs = ctx.storage.get(f"prefs:{sender}") or {}
            reply = (None if prefs else cached(ctx, text)) or await reply_to(text, "", {"prefs": prefs} if prefs else None)
            if not prefs:
                remember(ctx, text, reply)
    except Exception:
        ctx.logger.exception("Could not plan this trip")
        reply = Reply([f"Something broke on my side. Try it like this:\n\n{EXAMPLE}"])
    if reply.trip:
        plan = {"text": base, "request": reply.request, "trip": pack(reply.trip), "at": time.time()}
        ctx.storage.set(key, plan)
        ctx.storage.set(latest, plan)
        if (reply.request or {}).get("prefs"):
            ctx.storage.set(f"prefs:{sender}", reply.request["prefs"])
    card = card or reply.card
    for index, message in enumerate(reply.messages):
        await ctx.send(sender, say(message, card if index == len(reply.messages) - 1 else None, kind))
    ctx.logger.info(f"Request {reply.note}" + (f" · button {action['action']}" if action and saved else "")
                    + f" · chat {str(getattr(ctx, 'session', ''))[:8]}")
    # Agentverse may stop the agent when this function ends, so wait here, after the reply is out.
    ctx.logger.info(f"User counter: {await counting}")


@chat.on_message(ChatAcknowledgement)
async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
    pass


REACH = {"Open-Meteo": "https://archive-api.open-meteo.com/v1/archive?latitude=43&longitude=141&start_date=2026-01-01&end_date=2026-01-01&daily=sunset",
         "Valhalla": "https://valhalla1.openstreetmap.de/status", "Nominatim": "https://nominatim.openstreetmap.org/status?format=json",
         "Nager": "https://date.nager.at/api/v3/AvailableCountries", "GOV.UK": "https://www.gov.uk/api/content/foreign-travel-advice/japan",
         "World Bank": "https://api.worldbank.org/v2/country/JP?format=json", "Can I enter": "https://api.canienter.com/free/check?passport=GBR&destination=JPN",
         "Veabird": "https://veabird.com/api/v1/ski/resorts?query=JP&limit=1", "TieredTravel": "https://tieredtravel.com/api/v1/destinations/tokyo",
         "is.gd": "https://is.gd/create.php?format=json&url=https%3A%2F%2Fsiddkumdev.github.io%2Fskip-the-traps%2F"}


@agent.on_event("startup")
async def services_reachable(ctx: Context):
    """Log once which free services answer from where the agent runs; one that doesn't only drops its line from plans."""
    found = await asyncio.to_thread(lambda: list(FACTS.map(lambda u: fetch(u, timeout=8) is not None, REACH.values())))
    ctx.logger.info("Services reachable: " + ", ".join(f"{k} {'yes' if ok else 'no'}" for k, ok in zip(REACH, found)))


@agent.on_event("startup")
async def keys_present(ctx: Context):
    ctx.logger.info("Keys set: " + ", ".join(f"{k} {'yes' if os.getenv(k, '').strip() else 'no'}"
                                             for k in ("ASI_ONE_API_KEY", "GROQ_API_KEY", "MS_PROJECT_ID", "MS_INGEST_KEY")))


agent.include(chat, publish_manifest=True)

if __name__ == "__main__":
    agent.run()
