"""Trip agent: a day-by-day plan that skips tourist traps, with a quoted reason for each stop.

Every place comes from Wikivoyage, a guide written by travellers. Nothing is invented.
"""
import asyncio
import html
import json
import math
import re
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
from uuid import uuid4

from uagents import Agent, Context, Protocol
from uagents_core.contrib.protocols.chat import (
    ChatAcknowledgement,
    ChatMessage,
    TextContent,
    chat_protocol_spec,
)

EXAMPLE = "3 days in Tbilisi, I love food, no tourist traps"
INTRO = ("I plan trips for first-time visitors and skip the tourist traps. Every stop comes with a quoted reason "
         "from the Wikivoyage travel guide, and I list what to avoid.\n\n"
         f"Tell me a city or country and how many days. For example:\n\n{EXAMPLE}")
SMALL_TALK = re.compile(r"^\W*(?:hi|hello|hey|help|start|thanks?|thank you)\b|\bwho are you|\bhow do you work|"
                        r"\bwhat (?:can|do|are|were) you\b|\byou (?:were |are )?(?:created|made|built)\b", re.I)
REPLY_SECONDS = 14
MAX_DAYS = 7
FAMOUS = 40  # Wikipedia languages covering a place; the Colosseum has well over 100

agent = Agent()
# Wikimedia allows 10 requests a minute without a contact link, and 200 with one.
USER_AGENT = f"trip-agent/1.0 (https://agentverse.ai/agents/details/{agent.address}/profile)"

TRAP = re.compile(
    r"tourist[- ]trap|(?<!less )(?<!not )(?<!non-)\btouristy|\boverpriced|rip-?offs?\b|"
    r"(?:full of|packed with|overrun (?:with|by)|aimed at) (?:foreign )?tourists", re.I)
# Good enough reason to leave a place out of the plan, even if it is not strictly a trap.
AVOID = re.compile(TRAP.pattern + r"|tour (?:groups|bus)|\bpolice\b|pointless|not worth|disappoint|\bscam|off[- ]limits|"
                   r"(?:order|turn)\w* (?:people|visitors|tourists) away", re.I)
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


# ---------- reading the guide ----------

def get_json(host, **params):
    url = f"https://{host}/w/api.php?" + urllib.parse.urlencode({**params, "format": "json", "formatversion": 2})
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=6) as response:
        return json.load(response)


@lru_cache(maxsize=200)
def read_pages(titles):
    """Return {title: wikitext} in the order asked. One request for up to 50 titles."""
    data = get_json("en.wikivoyage.org", action="query", prop="revisions", rvprop="content",
                    rvslots="main", redirects=1, titles="|".join(titles[:50]))["query"]
    renamed = {r["from"]: r["to"] for key in ("normalized", "redirects") for r in data.get(key, [])}
    text = {p["title"]: p["revisions"][0]["slots"]["main"]["content"]
            for p in data.get("pages", []) if p.get("revisions")}
    found = {}
    for title in titles:
        for _ in range(2):
            title = renamed.get(title, title)
        if title in text:
            found[title] = text[title]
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


def listings(wikitext, city):
    """Parse {{see|name=...|lat=...}} blocks, which can hold nested links and templates."""
    places = []
    for start in re.finditer(r"\{\{\s*(see|do|eat|drink)\s*(?=\|)", wikitext, re.I):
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
        place = {"kind": start.group(1).lower(), "city": city, "name": clean(data.get("name", "")),
                 "text": clean(data.get("content", "")), "lat": number(data.get("lat")),
                 "lon": number(data.get("long")), "wikidata": data.get("wikidata", ""), "fame": 0,
                 "edited": data.get("lastedit", "")[:4]}
        if place["name"] and len(place["text"]) > 30 and place["lat"] is not None \
                and place["lon"] is not None and not CLOSED.search(place["text"]):
            places.append(place)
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
        if WORLD_FAMOUS.search(p["text"]):
            p["fame"] = max(p["fame"], FAMOUS)


# ---------- understanding the message ----------

NUMBERS = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "ten": 10}
STOP = (r"for|with|next|and|but|on|i|we|my|who|that|from|during|this|in|without|to|because|avoid\w*|skip\w*|no|"
        r"not|days?|nights?|weeks?|weekend|trip|please|solo|alone|where|which|is|it|before|around|about")
FILLER = set("""the and for with from that this trip trips travel plan want love like really never been have days day
week weeks tourist tourists trap traps avoid skip please country city place places places. first time some into
need help make itinerary visit going you can our are but not who how get all any has was had new one two three four
five six seven ten out off its""".split())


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


# ---------- choosing places ----------

def distance_km(a, b):
    dy = (a["lat"] - b["lat"]) * 111
    dx = (a["lon"] - b["lon"]) * 111 * math.cos(math.radians(a["lat"]))
    return math.hypot(dx, dy)


def score(place, likes):
    text = f"{place['name']} {place['text']}".lower()
    points = 4 if LOCAL.search(text) else 0
    points += 2 * min(2, sum(1 for like in likes if re.search(rf"\b{like}s?\b", text)))
    points += min(len(place["text"]), 400) / 200
    points -= 6 if place["fame"] >= FAMOUS else 0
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
        if districts:
            for page, body in read_pages(tuple(dict.fromkeys(districts))[:8]).items():
                places += listings(body, title)
                text += "\n" + body
    mark_foreign_food(places, text)
    add_fame(places)
    return places, text


def choose_cities(wikitext, days):
    """For a country: start at the first city listed, then add the nearest ones with enough to do."""
    section = re.search(r"==\s*Cities\s*==(.*?)(?=\n==[^=]|\Z)", wikitext, re.S)
    if not section:
        return []
    names = [n for n in re.findall(r"\[\[([^|\]#:]+)", section[1])]
    pages = list(read_pages(tuple(dict.fromkeys(names))[:12]).items())
    if not pages:
        return []

    def spot(body):
        geo = re.search(r"\{\{geo\|\s*([-\d.]+)\s*\|\s*([-\d.]+)", body)
        return {"lat": float(geo[1]), "lon": float(geo[2])} if geo else None

    first, start = pages[0], spot(pages[0][1])
    others = [p for p in pages[1:] if len(listings(p[1], p[0])) >= 10 and spot(p[1])]
    if start:
        others.sort(key=lambda p: distance_km(start, spot(p[1])))
    return [first] + others[:0 if days < 4 else 1 if days < 7 else 2]


def plan_days(places, days, likes):
    """Each day: start at the best sight left, then take good places near it."""
    places = [p for p in places if not AVOID.search(p["text"])]
    ranked = sorted(places, key=lambda p: -score(p, likes))
    used, plan = set(), []

    def take(kinds, anchor=None):
        options = [p for p in ranked if p["name"] not in used and p["kind"] in kinds]
        if anchor:
            options = [p for p in options if distance_km(p, anchor) < 6]
            options.sort(key=lambda p: distance_km(p, anchor) * 1.5 - score(p, likes))
        if options:
            used.add(options[0]["name"])
            return options[0]

    famous = max(places, key=lambda p: p["fame"], default=None)
    for day in range(days):
        worth_it = day == 0 and famous and famous["fame"] >= FAMOUS and famous["kind"] in ("see", "do")
        if worth_it:
            used.add(famous["name"])
        morning = famous if worth_it else take(("see", "do"))
        if not morning:
            break
        stops = [("Morning", morning), ("Lunch", take(("eat",), morning)),
                 ("Afternoon", take(("see", "do"), morning)), ("Evening", take(("drink", "eat"), morning))]
        plan.append([(when, p) for when, p in stops if p])
    return plan


# ---------- writing the reply ----------

def shorten(text, limit=170):
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def reason(place):
    """The guide's own words: the sentence about locals if there is one, else the first sentence."""
    parts = sentences(place["text"])
    best = next((s for s in parts if LOCAL.search(s)), None) or next((s for s in parts if len(s) > 40), parts[0])
    return shorten(best)


def label(place):
    if place["fame"] >= FAMOUS:
        return "famous, but worth it"
    return "local favourite" if LOCAL.search(place["text"]) else ""


def warnings(places, text):
    """Trap warnings in the guide's words: named places first, then general advice that stands alone."""
    named = [f"**{p['name']}**: “{shorten(s)}”" for p in places for s in sentences(p["text"])
             if TRAP.search(shorten(s))]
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
    names = get_json("en.wikivoyage.org", action="opensearch", search=guess, limit=3)[1]
    if names:
        return f"I could not find a guide for “{guess}”. Did you mean one of these?\n" + \
            "\n".join(f"- 3 days in {n}" for n in names)
    return f"I could not find a guide for “{guess}”. Check the spelling, or try the nearest big city, like this:\n\n{EXAMPLE}"


def answer(message):
    guesses = read_places(message)
    pages = read_pages(tuple(guesses)) if guesses else {}
    asked = read_days(message)
    days = min(asked or 3, MAX_DAYS)
    title = next((t for t, body in pages.items() if "{{geo" in body.lower() or listings(body, t)), None)
    if not title:
        for name, body in pages.items():
            if re.search(r"\{\{\s*disamb", body, re.I):
                options = re.findall(r"^\*+\s*'*\[\[([^|\]#:]+)", body, re.M)[:4]
                if options:
                    return f"There is more than one {name.split(' (')[0]}. Which one?\n" + \
                        "\n".join(f"- {days} days in {o}" for o in options)
        return INTRO if SMALL_TALK.search(message) else not_found(guesses[0] if guesses else "")

    place_words = set(re.findall(r"\w+", title.lower()))
    likes = {w.removesuffix("s") for w in re.findall(r"[a-z]{3,}", message.lower())
             if w not in FILLER and w not in place_words}

    cities = [(title, *load_city(title, pages[title]))]
    if len(cities[0][1]) < 8:
        with ThreadPoolExecutor(3) as pool:  # Wikimedia asks for 3 requests at once at most
            chosen = pool.map(lambda c: (c[0], *load_city(*c)), choose_cities(pages[title], days))
            cities = list(chosen) or cities
    cities = [c for c in cities if any(p["kind"] in ("see", "do") for p in c[1])]
    if not cities:
        return (f"The guide for {title} has too few places for a plan I would trust.\n"
                f"Try a bigger city nearby, or read what it does have: {guide_link(title)}")

    out = [f"## {days} day{'s' if days > 1 else ''} in {title}, minus the traps"]
    if not asked:
        out.append("You did not say how long, so I planned 3 days.")
    elif asked > MAX_DAYS:
        out.append(f"I plan up to {MAX_DAYS} days at a time, so here is your first week.")

    day, skips = 0, []
    for index, (name, places, text) in enumerate(cities):
        share = days // len(cities) + (index < days % len(cities))
        for stops in plan_days(places, share, likes):
            day += 1
            out.append(f"\n### Day {day}" + (f": {name}" if len(cities) > 1 else ""))
            for when, p in stops:
                tag = f" ({label(p)})" if label(p) else ""
                out.append(f"- **{when}: {p['name']}**{tag}. “{reason(p)}”")
            route = "/".join(f"{p['lat']},{p['lon']}" for _, p in stops)
            out.append(f"- [Open this day in Google Maps](https://www.google.com/maps/dir/{route})")
        skips += warnings(places, text)
    if day < days:
        out.append(f"\nThe guide only had enough good places for {day} of your {days} days.")
    if skips:
        out.append("\n### Skip or watch out")
        out += [f"- {s}" for s in skips[:4]]
    out.append("\nCheck opening hours before you go. Quotes are from Wikivoyage (CC BY-SA): "
               + ", ".join(f"[{n}]({guide_link(n)})" for n, _, _ in cities))
    return "\n".join(out)


# ---------- chat ----------

async def reply_to(message):
    try:
        return await asyncio.wait_for(asyncio.to_thread(answer, message), REPLY_SECONDS)
    except (OSError, asyncio.TimeoutError):
        return ("The travel guide is busy right now, so I have no plan for you yet. Send the same message "
                "again in a minute, or search the guide yourself: https://en.wikivoyage.org")


chat = Protocol(spec=chat_protocol_spec)


@chat.on_message(ChatMessage)
async def on_message(ctx: Context, sender: str, msg: ChatMessage):
    await ctx.send(sender, ChatAcknowledgement(timestamp=datetime.now(timezone.utc), acknowledged_msg_id=msg.msg_id))
    text = " ".join(c.text for c in msg.content if isinstance(c, TextContent)).strip()
    text = re.sub(r"@\S+", "", text).strip()[:500]  # ASI:One can put the agent's handle in front
    if not text:
        return
    try:
        reply = await reply_to(text)
    except Exception:
        ctx.logger.exception("Could not plan this trip")
        reply = f"Something broke on my side. Try it like this:\n\n{EXAMPLE}"
    await ctx.send(sender, ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                                       content=[TextContent(type="text", text=reply)]))


@chat.on_message(ChatAcknowledgement)
async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
    pass


agent.include(chat, publish_manifest=True)

if __name__ == "__main__":
    agent.run()
