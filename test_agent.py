"""Offline check with a made-up city and fake AI models. Run: python test_agent.py (needs: pip install uagents)"""
import asyncio
import io
import json
import os
from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import agent as A
A.fetch = lambda *a, **k: None  # the free extra services stay offline in tests

TODAY = date(2026, 12, 15)
FULL = "1 day in Testville from 20 Dec, 2 adults, $300 for everything"


def place(kind, name, text, n, extra=""):
    return f"{{{{{kind}\n| name={name} | lat=10.00{n} | long=20.00{n} {extra}\n| content={text}\n}}}}\n"


CITY = "{{geo|10|20}}\nThe market has many stalls and none of them are horribly overpriced for visitors.\n" + "".join([
    "==See==\n",
    place("see", "Big Tower", "The most famous tower in the land, seen by everyone who comes.", 1, "| wikidata=Q1 | hours=Daily 09:00-18:00 | price=5 coins"),
    place("see", "Old Mill", "A mill by the river. It is popular with [[Testville|locals]] on Sundays.", 2),
    place("see", "Gift Street", "A street of shops and a total tourist trap from end to end.", 3),
    place("see", "Huge Statue", "The most famous statue here, but pointless when the tour groups arrive.", 3, "| wikidata=Q2"),
    "==Do==\n",
    place("do", "River Walk", "A long walk along the river past {{km|3}} of gardens.", 4),
    "==Eat==\n===Budget===\n",
    place("eat", "Nonna", "Simple Italian cooking in a small room near the mill.", 5),
    place("eat", "Curry Hut", "An Indian place with a long menu and quick service.", 5),
    place("eat", "Mario", "Italian family restaurant with one long shared table.", 6),
    place("eat", "Gone Grill", "A grill that is now permanently closed, sadly for everyone.", 6),
    "===Splurge===\n",
    place("eat", "Gold Plate", "Italian tasting menus with silver service and a long wine list.", 5),
    "==Drink==\n",
    place("drink", "Corner Bar", "A tiny bar where locals meet after work every day.", 7),
    "==Sleep==\n===Budget===\n",
    place("sleep", "Mill Hostel", "Bunk beds and a garden, a short walk from the old mill.", 2),
])
SIGHTS = "{{geo|10|20}} [[Bigcity/Centre|Centre]]\n" + "".join(
    place("see", f"Sight {i}", "A pleasant old building with a quiet courtyard.", i) for i in range(1, 9))
PAGES = {"Testville": CITY, "Testville2": CITY.replace("{{geo|10|20}}", "{{geo|10.1|20.1}}"), "Bigcity": SIGHTS, "Bigcity/Centre": place("eat", "Diner", "A plain room with very good soup every day.", 1),
         "Twin": "* [[Twin (north)]]\n* [[Twin (south)]]\n{{disamb}}"}


def fake(host, **params):
    if "titles" in params:
        return {"query": {"pages": [{"title": t, "revisions": [{"slots": {"main": {"content": PAGES[t]}}}]}
                                    for t in params["titles"].split("|") if t in PAGES]}}
    if params["action"] == "wbgetentities":
        return {"entities": {q: {"sitelinks": {f"x{i}wiki": {} for i in range(n)}} for q, n in [("Q1", 90), ("Q2", 150)]}}
    return [params["search"], []]


def offline(host, **params):
    raise OSError("HTTP Error 429")


A.SEPARATE_MESSAGES = True  # check the parts one by one; the chat test below checks one message


def answer(message, earlier="", extra=None):
    return A.answer(message, earlier, TODAY, extra)


def text(reply):
    return "\n\n".join(reply.messages)


for key in ("ASI_ONE_API_KEY", "GROQ_API_KEY", "MS_PROJECT_ID", "MS_INGEST_KEY"):
    os.environ.pop(key, None)  # a test run must never call a real model or count as a user
A.get_json = fake
A.usd_rate = lambda currency: {"USD": 1.0, "EUR": 1.1}.get(currency)

# Reading requests without any AI model.
for message, days, first in [("planning a trip to italy with my gf for a week", 7, "italy"),
                             ("weekend in Rio de Janeiro", 2, "Rio de Janeiro"), ("Lisbon 2 days", 2, "Lisbon"),
                             ("3 days in Georgia (country)", 3, "Georgia (country)"),
                             ("Plan 4 days in Mexico City avoiding the touristy stuff", 4, "Mexico City"), ("hi", None, None)]:
    assert A.read_days(message) == days, message
    assert (A.read_places(message) or [None])[0] == first, (message, A.read_places(message))
# The place after "N days in" wins: later words like "rock climb" are never used as the destination.
assert A.named_place("5 days in kuzbekistan k want to rock climb")[0] == "kuzbekistan k want"
assert "Rock" not in A.named_place("5 days in kuzbekistan k want to rock climb")
assert A.named_place("a week across the Amalfi Coast, low budget")[0] == "Amalfi Coast"
assert A.named_place("I love rock climbing") == []
PAGES["Rock"] = SIGHTS
real_get = A.get_json
A.get_json = lambda host, **p: [p["search"], ["Kuwait"] if p.get("profile") == "fuzzy" else []] if p.get("action") == "opensearch" else real_get(host, **p)
assert A.spelled(["k want"]) == (None, [])  # not close enough to be a typo
A.get_json = lambda host, **p: [p["search"], ["Testville"] if p.get("profile") == "fuzzy" else []] if p.get("action") == "opensearch" else real_get(host, **p)
assert "“testvile” means Testville" in answer("2 days in testvile").messages[0]
A.get_json = real_get
lost = answer("3 days in Nowherestan, I want to rock climb")
assert "Nowherestan" in lost.messages[0] and "Day 1" not in text(lost), lost.messages[0]
cheap = answer("2 days in Testville, low budget")
assert "a low budget, so cheaper places" in cheap.messages[0] and "You asked for a low budget" in text(cheap), text(cheap)[:400]
assert A.read_by_rules("must see Sagrada Familia, hate crowds", TODAY)["must_see"] == ["Sagrada Familia"]
COUNTRY = "== Cities ==\n* [[Testville]]\n* [[Bigcity]]\n== Understand ==\n"
assert [c[0] for c in A.choose_cities(COUNTRY, 3, "a week, skip testville", avoid=["Testville"])] == ["Bigcity"]  # never a city to avoid
assert [c[0] for c in A.choose_cities(COUNTRY, 3, "a week, love bigcity")] == ["Bigcity"]
rules = A.read_by_rules("4 days from 12 Jan, 2 adults, $1,200 for everything", TODAY)
assert (rules["days"], rules["people"], rules["budget"], rules["currency"], rules["covers"], rules["start"]) == \
    (4, 2, 1200, "USD", "whole trip", date(2027, 1, 12)), rules
assert A.read_by_rules("solo, €500 spending money, 2027-03-01", TODAY)["start"] == date(2027, 3, 1)
assert A.read_by_rules("solo, €500 spending money", TODAY)["covers"] == "daily spending"

# Missing details: plan first, with the guesses said out loud; an earlier message still fills gaps.
first = answer("2 days in Testville")
assert "Day 2" in text(first) and "I assumed: 2 people" in first.messages[0], first.messages[0]
assert "no dates yet" in first.messages[0] and "no budget" in first.messages[0]
after = answer("3 people", earlier="2 days in Testville")
assert "For 3 people" in after.messages[0] and "Day 2" in text(after)

switched = answer("1 day in Bigcity, 2 people, $300 for everything, from 20 Dec", earlier="2 days in Testville")
assert "1 day in Bigcity" in switched.messages[0], switched.messages[0]  # the latest message wins
longer = answer("actually 3 days, 2 adults, $300 for everything, from 20 Dec", earlier="2 days in Testville")
assert "3 days in Testville" in longer.messages[0]
assert "lost track" in answer("2 adults, $800 for everything, from 20 Dec").messages[0]

# A full request: opening message, one message per day, closing message.
reply = answer(FULL)
assert len(reply.messages) == 3, reply.messages
head, day1, tail = reply.messages
assert "Where to stay: Testville" in head and "Mill Hostel" in head
assert "checkin=2026-12-20" in head and "checkout=2026-12-21" in head and "adults=2" in head and "price_max=135&currency=USD" in head and "selected_currency=USD" in head
assert "You choose the place" in head and "budget USD 300 for the whole trip" in head
assert "Day 1 · Sun 20 Dec · Testville" in day1
assert "**9:00 · Big Tower** (famous, but worth it)" in day1 and "Hours (guide): Daily 09:00-18:00" in day1
assert "Price (guide): 5 coins" in day1
assert "!3e2" in day1 and "/@10.00" in day1 and "Free time" in day1 and "Back to your stay" in day1
assert "Gold Plate" not in day1  # splurge does not fit $82 a person a day for food
assert "Gift Street" in tail and "Gift Street" not in day1 and "Huge Statue" not in text(reply)
assert "Curry Hut" not in text(reply) and "Gone Grill" not in text(reply) and "horribly overpriced" not in text(reply)
for stop in [line for line in day1.splitlines() if line.startswith("**") and "Free time" not in line]:
    following = day1.split(stop, 1)[1].lstrip("\n")
    assert following.startswith("“"), stop  # every stop has a quote from the guide

# Times: every move adds slack, lunch never before noon, dinner after the free hour.
rows = A.schedule([("Morning", {"lat": 10.0, "lon": 20.0}), ("Lunch", {"lat": 10.0, "lon": 20.005}),
                   ("Afternoon", {"lat": 10.05, "lon": 20.05}), ("Evening", {"lat": 10.05, "lon": 20.051})])
assert [A.clock(r[0]) for r in rows] == ["9:00", "12:00", "14:10", "18:30"], [A.clock(r[0]) for r in rows]
assert rows[2][4][0] == "Public transport or taxi" and rows[1][4][0] == "Walk"
assert A.move({"lat": 10, "lon": 20}, {"lat": 10, "lon": 20.01})[2] == 20  # 1.4 km on foot at 4.5 km an hour

# Opening times (feedback from a tester): nobody arrives before a place opens, lunch spots that open late are skipped.
assert A.opens_at("Daily 10:00-17:00", 1) == 600 and A.opens_at("10AM-6PM", 2) == 600 and A.opens_at("", 1) is None
assert A.opens_at("Mon-Fri 12:30-15:00 19:30-24:00, Sat Sun 19:30-24:00", 1) == 750
assert A.opens_at("Mon-Fri 12:30-15:00 19:30-24:00, Sat Sun 19:30-24:00", 5) == 1170
garden = {"lat": 10.0, "lon": 20.0, "hours": "Daily 10:00-17:00"}
cafe = {"lat": 10.0, "lon": 20.005, "hours": "Mon-Fri 12:30-15:00, Sat Sun 19:30-24:00"}
rows = A.schedule([("Morning", garden), ("Lunch", cafe)], weekday=1)
assert [A.clock(r[0]) for r in rows] == ["10:00", "12:30"], [A.clock(r[0]) for r in rows]
assert A.opens_too_late(cafe, "Lunch", 5) and not A.opens_too_late(cafe, "Lunch", 1)
split = {"lat": 10.0, "lon": 20.0, "hours": "Tue–Sat 12:00–15:30 & 19:00–22:30, closed Mon"}
assert A.next_open(split["hours"], 4, 18 * 60 + 30) == 19 * 60 and A.next_open(split["hours"], 4, 13 * 60) == 13 * 60
assert A.next_open(split["hours"], 0, 12 * 60) is None and A.next_open("Daily 10:00-17:00", 2, 18 * 60) == -1
assert A.opens_too_late({"hours": "Daily 10:00-17:00"}, "Evening", 2) and A.next_open("10AM-6PM", 1, 9 * 60) == 600
# "No crowds" skips places the guide calls busy, unless locals are the crowd.
quiet_places = [dict(p, fame=0, kind="eat", tier=None, edited=None, hours="") for p in (
    {"name": "Food Hall", "text": "A gourmet food court with 40 kiosks."},
    {"name": "Tasca", "text": "Always crowded with locals at lunch."})]
assert A.score(quiet_places[0], [], quiet=True) < A.score(quiet_places[1], [], quiet=True)

# Must-sees: kept even when the guide warns, with the warning, a timing tip and a quieter option.
must = answer(FULL + ", must see the Huge Statue and Atlantis")
assert "Huge Statue" in must.messages[1] and "The guide warns" in must.messages[1] and "Quieter nearby" in must.messages[1]
assert "My travel guide lists no place for: [Atlantis](https://www.google.com/search?q=Atlantis+Testville)" in must.messages[0]
assert "Big Tower" not in must.messages[1].split("Huge Statue")[0]  # the must-see goes first

# Opening days from the guide's hours, and accent-free must-sees.
assert A.closed_on("Tue–Sat 12:00–16:30, closed Mon", 0) and not A.closed_on("Tue–Sat 12:00–16:30, closed Mon", 1)
assert A.closed_on("Tue–Sat 19:00–22:30, closed Sun Mon", 6) and A.closed_on("closed Sat-Sun", 5)
assert A.closed_on("Every Saturday 8:30PM", 3) and not A.closed_on("Every Saturday 8:30PM", 5)
assert not A.closed_on("Daily 10:00-17:00", 2) and not A.closed_on("", 0)
tower = {"kind": "see", "name": "Torre de Belém", "text": "The Belém Tower guards the river.", "fame": 90}
other = {"kind": "see", "name": "Monument", "text": "A tall monument in Belém, by the tower.", "fame": 20}
assert A.find_must_sees(["Belem Tower"], [other, tower]) == ([tower], [])
assert A.find_must_sees(["Torre de Belem"], [tower])[0] == [tower] and A.find_must_sees(["Eiffel Tower"], [tower])[1] == ["Eiffel Tower"]

# Other places and messages.
assert "Lunch: Diner" in text(answer("1 day in Bigcity, 2 people, $300 for everything, from 20 Dec"))
assert "more than one Twin" in text(answer("5 days in Twin"))
assert "could not find a guide" in text(answer("3 days in Nowhereland"))
for message in ("hi", "hello there", "Tell me what you were created to do", "What can you do?"):
    assert answer(message).messages == [A.INTRO], message


# The AI models: ASI:One first, Groq if it fails, simple patterns if both fail. Keys never leave in a reply.
calls = []


class Response(io.BytesIO):
    status = 200
    __enter__ = lambda self: self
    __exit__ = lambda self, *_: None


def models(answers):
    def urlopen(request, timeout):
        calls.append((request.full_url, request.get_header("Authorization"), timeout))
        result = answers.pop(0)
        if isinstance(result, Exception):
            raise result
        return Response(json.dumps({"choices": [{"message": {"content": result}}]}).encode())
    return urlopen


real_urlopen = A.urllib.request.urlopen
os.environ.update(ASI_ONE_API_KEY="asi-test", GROQ_API_KEY="groq-test")
reading = json.dumps({"place": "Testville", "days": 1, "people": 2, "kids": True, "budget": 400, "currency": "USD",
                      "budget_covers": "whole trip", "start_date": "2026-12-20", "likes": ["river"], "avoid": [],
                      "must_see": [], "quotes": {"people": "with the family", "start_date": "from 20 Dec"}})
A.urllib.request.urlopen = models([f"<think>{{maybe}}</think> Sure! {reading}"])
request, how = A.read_request("a day in testville with the family from 20 Dec", TODAY)
assert request["place"] == "Testville" and request["kids"] and request["start"] == date(2026, 12, 20), request
assert "Groq qwen/qwen3.8-27b" in how and calls[-1][0].startswith("https://api.groq.com") and calls[-1][1] == "Bearer groq-test"
A.urllib.request.urlopen = models([TimeoutError(), reading])
assert "ASI:One asi1-mini" in A.read_request("x", TODAY)[1] and calls[-1][0].startswith("https://api.asi1.ai")
fake_clock, real_clock = [0.0], A.time.monotonic


def slow_failure(request, timeout):
    fake_clock[0] += timeout  # each model uses all its time, then fails
    raise TimeoutError()


A.time.monotonic, A.urllib.request.urlopen = (lambda: fake_clock[0]), slow_failure
A.MODEL_SECONDS = 4.5
# A model's made-up date or group size is dropped unless the message says one.
saved_ask = A.ask_model
A.ask_model = lambda text, today: ({**A.read_by_rules(text, today), "place": "Testville", "people": 1, "start": date(2026, 12, 16),
                                    "quotes": {"start_date": "from 16 Dec", "people": "solo"}}, "fake model")
guessed, _ = A.read_request("2 days in testvile, I want to rock climb", TODAY)
assert guessed["start"] is None and guessed["people"] is None, guessed
kept, _ = A.read_request("2 days in testvile from 16 Dec, solo", TODAY)
assert kept["start"] == date(2026, 12, 16) and kept["people"] == 1, kept
assert "“testvile” means Testville" in answer("2 days in testvile, I want to rock climb").messages[0]
A.ask_model = lambda text, today: ({**A.read_by_rules(text, today), "place": "Testville", "start": date(TODAY.year, 4, 1),
                                    "quotes": {"start_date": "in early April"}}, "fake model")
assert A.read_request("4 days in testville in early April", TODAY)[0]["start"] == date(TODAY.year + 1, 4, 1)  # never a past date
A.ask_model = lambda text, today: ({**A.read_by_rules(text, today), "place": "Testville", "people": 4, "kids": True,
                                    "quotes": {"people": "me n my wife + 2 kids"}}, "fake model")
assert A.read_request("me n my wife + 2 kids, 2 days in testville", TODAY)[0]["people"] == 4  # the AI counts the group
A.ask_model = lambda text, today: ({**A.read_by_rules(text, today), "place": "Testville", "people": 3,
                                    "quotes": {"people": "with my parents"}}, "fake model")
assert A.read_request("3 days in testville with my parents", TODAY)[0]["people"] == 3
def quoting(people=None, start=None, quotes=None):
    return lambda text, today: ({**A.read_by_rules(text, today), "place": "Testville", "people": people,
                                 "start": start, "quotes": quotes or {}}, "fake model")


A.ask_model = quoting(people=3, quotes={"people": "me, my nan and grandpa"})
assert A.read_request("3 days in testville for me, my nan and grandpa!", TODAY)[0]["people"] == 3  # no word list needed
A.ask_model = quoting(people=1, quotes={"people": "travelling alone"})
assert A.read_request("3 days in testville, love food", TODAY)[0]["people"] is None  # a quote not in the message
A.ask_model = quoting(start=date(2027, 3, 29), quotes={"start_date": "over the spring holidays"})
assert A.read_request("3 days in testville over the spring holidays", TODAY)[0]["start"] == date(2027, 3, 29)
A.ask_model = quoting(start=date(2026, 12, 16), quotes={"start_date": "3 days"})
assert A.read_request("3 days in testville", TODAY)[0]["start"] is None  # the trip length is no date
A.ask_model = quoting(start=date(2026, 12, 26), quotes={"start_date": "the weekend after next"})
assert A.read_request("3 days in testville the weekend after next", TODAY)[0]["start"] == date(2026, 12, 26)
A.ask_model = quoting(start=date(2026, 12, 19), quotes={"start_date": "a weekend"})
assert A.read_request("a weekend in testville", TODAY)[0]["start"] is None
A.ask_model = lambda text, today: ({**A.read_by_rules(text, today), "place": "Testville", "people": 5, "budget": 2000.0,
                                    "quotes": {"people": "me and 4 mates"}}, "fake model")
assert A.read_request("me and 4 mates, 3 days in testville, around €400 each", TODAY)[0]["budget"] == 2000  # the AI's total stands
form = A.tidy({"quiet": True, "budget_level": "posh", "pace": "relaxed", "limited_walking": True,
               "search_terms": ["natural history", 5, ""], "new_trip": "yes"})
assert form["quiet"] is True and form["budget_level"] is None and form["pace"] == "relaxed" and form["limited_walking"]
assert form["search_terms"] == ["natural history", "5"] and form["new_trip"] is None
A.ask_model = lambda text, today: ({**A.read_by_rules(text.split("Latest message: ")[-1], today), "place": "Testville",
                                    "new_trip": True}, "fake model")  # like the real one: a new trip reads only the latest
fresh, _ = A.read_request("3 days in testville", TODAY, earlier="2 days in bigcity with 2 kids, $500")
assert not fresh["kids"] and fresh["budget"] is None  # a new trip inherits nothing from the last one
# Arrival and departure times need travel words behind them; remembered preferences fill only what is left out.
A.ask_model = lambda text, today: ({**A.read_by_rules(text, today), "place": "Testville", "arrive": 960, "leave": 1080}, "fake model")
assert A.read_request("2 days in testville, we land at 4pm", TODAY)[0]["arrive"] == 960
assert A.read_request("2 days in testville at 4pm", TODAY)[0]["leave"] is None
A.ask_model = lambda text, today: ({**A.read_by_rules(text, today), "place": "Testville", "diet": [], "pace": "packed"}, "fake model")
remembered = answer("2 days in testville", extra={"prefs": {"diet": ["vegetarian"], "pace": "relaxed"}})
assert "from your last trip: vegetarian food" in remembered.messages[0] and "relaxed" not in remembered.messages[0]
assert remembered.request["prefs"]["diet"] == ["vegetarian"]
# A reply in another language keeps every link, else stays in English.
saved_call = A.call_models
A.ask_model = lambda text, today: ({**A.read_by_rules(text, today), "place": "Testville", "language": "es"}, "fake model")
A.call_models = lambda system, user, *rest, **kw: ({"text": json.loads(user)["text"].replace("minus the traps", "sin trampas")}, "fake") \
    if system.startswith("Translate") else saved_call(system, user, *rest, **kw)
assert "sin trampas" in answer("2 dias en testville").messages[0]
A.call_models = lambda system, user, *rest, **kw: ({"text": "Hola"}, "fake") if system.startswith("Translate") else saved_call(system, user, *rest, **kw)
assert "Hola" not in answer("2 dias en testville").messages[0]  # a link was lost, so English stays
A.call_models = saved_call
A.ask_model = lambda text, today: ({**A.read_by_rules(text, today), "place": "Testville", "new_trip": False}, "fake model")
assert A.read_request("with kids", TODAY, earlier="2 days in testville, $500")[0]["budget"] == 500  # a change keeps the rest
A.ask_model = quoting(start=date(2027, 6, 1), quotes={"start_date": "3 days in the first week of June"})
assert A.read_request("testville, 3 days in the first week of June", TODAY)[0]["start"] == date(2027, 6, 1)
A.ask_model = quoting(start=date(2026, 12, 20), quotes={"start_date": "$900"})
assert A.read_request("3 days in testville, $900", TODAY)[0]["start"] is None  # money is no date
A.ask_model = lambda text, today: ({**A.read_by_rules(text, today), "place": None}, "fake model")
assert answer("write a poem about my trip days").messages == [A.INTRO]  # the AI found no trip: no guessing from words
A.ask_model = quoting(people=4, quotes={"people": "with my parents... my sister is coming too"})
assert A.read_request("my sister is coming too", TODAY, earlier="3 days in testville with my parents")[0]["people"] == 4
A.ask_model = quoting(people=4, quotes={"people": "with my parents... and 2 cousins"})
assert A.read_request("my sister is coming too", TODAY, earlier="3 days in testville with my parents")[0]["people"] is None
A.ask_model = saved_ask
assert A.ask_model("x", TODAY)[1] == "Groq: TimeoutError; ASI:One: TimeoutError"
A.time.monotonic, A.MODEL_SECONDS = real_clock, 6
A.urllib.request.urlopen = models([OSError(), "not json at all"])
request, how = A.read_request("2 days in Testville, 2 adults", TODAY)
assert "simple patterns" in how and request["days"] == 2 and request["people"] == 2, how
bad = A.tidy({"place": ["x"], "days": "999", "people": True, "budget": -5, "currency": "dollars",
              "budget_covers": "sure", "start_date": "soon", "likes": "food", "must_see": [{"a": 1}] * 20})
assert bad["place"] is None and bad["days"] is None and bad["budget"] is None and bad["currency"] is None
assert bad["covers"] is None and bad["start"] is None and bad["likes"] == [] and len(bad["must_see"]) == 8
A.urllib.request.urlopen = real_urlopen
os.environ.pop("ASI_ONE_API_KEY")
os.environ.pop("GROQ_API_KEY")

assert A.read_action("3 days in Rome with my parents from 2 May, gelato")["action"] == "details"  # the AI says if it is new
assert A.read_action("from 2 May, 3 people")["action"] == "details" and A.read_action("with kids")["action"] == "details"
# The AI picks the stops from the guide's list; every pick is checked, and the rules fill what fails.
assert A.tidy({"cities": [{"name": "Kyoto", "days": 3}, {"name": 5}, "Osaka"]})["cities"] == [("Kyoto", 3)]
assert [c[0] for c in A.choose_cities(COUNTRY, 3, "", ["Nowhere", "Testville"])] == ["Testville"]  # Bigcity is too thin
assert [c[0] for c in A.choose_cities(COUNTRY.replace("== Understand", "* [[Testville2]]\n== Understand"), 3, "", ["Nowhere", "Testville"])] == ["Testville", "Testville2"]
assert [c[0] for c in A.choose_cities(COUNTRY, 3, "skip testville", ["Testville"], avoid=["Testville"])] == ["Bigcity"]  # avoid beats the AI
saved_call, prompts = A.call_models, []


def picker(slots, **extra):
    def call(system, user, max_tokens, budget, models=A.MODELS):
        if system != A.PICK_PROMPT:
            return None, "no reading model"
        prompts.append(user)
        ids = {A.re.sub(r" \((?:very )?famous\)$", "", line.split(" | ")[4].split(":")[0]): int(line.split(" | ")[0])
               for line in user.splitlines() if line[:1].isdigit()}
        return {"days": [{"day": 1, **{k: ids.get(v, v) for k, v in slots.items()}}], **extra}, "fake picker"
    return call


rules_plan = [s["n"] for s in answer(FULL).trip["days"][0]["s"]]
A.call_models = picker({"morning": "River Walk", "lunch": "Mario", "afternoon": "Old Mill", "evening": "Corner Bar"})
good = answer(FULL)
assert [s["n"] for s in good.trip["days"][0]["s"]] == ["River Walk", "Mario", "Old Mill", "Corner Bar"], good.trip
assert "stops picked by fake picker" in good.note and "Gift Street" not in prompts[-1]  # traps never reach the AI
A.call_models = picker({"morning": 999, "lunch": "x", "afternoon": "Mario", "evening": "Corner Bar"})
mixed = [s["n"] for s in answer(FULL).trip["days"][0]["s"]]
assert mixed[-1] == "Corner Bar" and len(mixed) == 4 and mixed[1] == "Mario" and mixed[0] != "Mario", mixed  # bad ids dropped; sights and lunch filled in
def shaper(stops):
    def call(system, user, max_tokens, budget, models=A.MODELS):
        if system != A.PICK_PROMPT:
            return None, "no reading model"
        prompts.append(user)
        ids = {A.re.sub(r" \((?:very )?famous\)$", "", line.split(" | ")[4].split(":")[0]): int(line.split(" | ")[0])
               for line in user.splitlines() if line[:1].isdigit()}
        return {"days": [{"day": 1, "stops": [[ids.get(x["id"], 999), x["slot"], x["start"], x["minutes"]] for x in stops]}]}, "fake shaper"
    return call


A.call_models = shaper([{"id": "River Walk", "slot": "morning", "start": "10:00", "minutes": 45},
                        {"id": "Old Mill", "slot": "morning", "start": "11:00", "minutes": 60},
                        {"id": "Mario", "slot": "evening", "start": "21:00", "minutes": 90},
                        {"id": "Corner Bar", "slot": "late", "start": "23:30", "minutes": 120}])
night = answer(FULL).trip["days"][0]["s"]
got = [(x["n"], x["w"], x["t"]) for x in night]
assert got[0] == ("River Walk", "Morning", 600) and night[0]["l"] == 645 and got[1][:2] == ("Old Mill", "Morning"), got  # the AI's times and lengths
assert ("Mario", "Evening", 1260) in got and ("Corner Bar", "Late", 1410) in got and A.clock(1530) == "1:30", got  # late dinner, a club after 23:00
assert sum(x["w"] == "Lunch" for x in night) == 1, got  # a missing lunch is filled in
A.call_models = shaper([{"id": "River Walk", "slot": "morning", "start": "10:00", "minutes": 60},
                        {"id": "Mario", "slot": "lunch", "start": "12:30", "minutes": 60},
                        {"id": "Corner Bar", "slot": "evening", "start": "20:00", "minutes": 120}])
layover = answer(FULL, extra={"leave": 23 * 60})
assert layover.trip["days"][0]["s"][-1]["l"] <= 23 * 60 - 150, layover.trip["days"][0]["s"]  # out in time for the flight
answer(FULL + ", no crowds please")
assert "Big Tower" not in prompts[-1] and "Old Mill" in prompts[-1]  # "no crowds": famous places never reach the AI
A.call_models = lambda *a, **k: (None, "Groq: 429; ASI:One: TimeoutError")
failed = answer(FULL)
assert [s["n"] for s in failed.trip["days"][0]["s"]] == rules_plan and "stops picked by rules (Groq: 429" in failed.note
calls = len(prompts)
A.call_models = picker({"morning": "River Walk"})
late = A.answer(FULL, "", TODAY, None, A.time.monotonic() - 20)
assert len(prompts) == calls and "no time left" in late.note  # no AI call when the time limit is near
A.call_models = picker({"morning": "River Walk"}, missing=["horse riding", "flying carpets"])
wish = answer(FULL + ", I want to learn horse riding")
assert wish.trip["nf"] == ["horse riding"], wish.trip["nf"]  # the AI's unmet wishes are shown, made-up ones dropped
assert "[horse riding](https://www.google.com/search?q=horse+riding+Testville)" in wish.messages[0], wish.messages[0]
A.call_models = picker({"morning": "River Walk"}, missing=[])
assert answer(FULL).trip["nf"] == []
A.call_models = saved_call
town = A.listings(CITY, "Testville")
far = {**next(p for p in town if p["name"] == "Old Mill"), "name": "Far Peak", "lat": 1.0}
lone = [p for p in town if p["kind"] != "see"] + [far, next(p for p in town if p["name"] == "River Walk")]
walk = next(p for p in lone if p["name"] == "River Walk")
kept = A.plan_days(lone, 1, [], ai=[[("Morning", walk, None, None), ("Afternoon", far, None, None)]])
assert "Far Peak" in [p["name"] for _, p in kept[0]], kept  # a far AI pick beats an empty slot
pin = A.listings("* {{marker | name=Blue Lake | type=do | lat=43.05 | long=76.98 }} is a scenic lake high in the mountains, great for hiking.", "Testville")
assert pin and pin[0]["kind"] == "do" and pin[0]["text"].startswith("Blue Lake is a scenic lake"), pin
nopin = A.listings("{{geo|43.25|76.95}}\n* {{eat | name=Tarih | address=Abylai Khan 104 | lat= | long= | content=Kazakh home cooking in a quiet courtyard, loved by locals. }}\n"
                   "* {{see | name=Lost Museum | address=Main St 1 | lat= | long= | content=A museum with no pin, so it cannot be placed on a map. }}", "Almaty")
assert [p["name"] for p in nopin] == ["Tarih"] and nopin[0]["approx"], nopin  # unpinned restaurants with an address stay; sights do not
assert 20 < A.distance_km(nopin[0], pin[0]) < 25 and A.distance_km(nopin[0], {**nopin[0]}) == 1.5  # from the city centre; two unpinned: a short ride
assert "Tarih%2C%20Abylai%20Khan%20104%2C%20Almaty" in A.directions(pin[0], nopin[0], "Walk")
row = A.trip_day(1, None, "Almaty", A.schedule([("Morning", pin[0]), ("Lunch", nopin[0])]), "Centre", {"lat": 43.25, "lon": 76.95})
assert row["s"][1]["la"] is None and row["s"][1]["ad"] == "Abylai Khan 104, Almaty" and "Tarih%2C" in A.day_maps(row), row["s"][1]
lake = {"name": "Blue Lake", "text": "A scenic lake. Great for hiking and climbing."}
assert A.met("do mountain climbing", [lake]) is False and A.met("climbing", [lake]) and A.met("learn hiking", [lake])
assert not A.met("horse riding", [lake]) and not A.met("learn", [lake])  # a wish of only filler words is never met
assert answer(FULL + ", must see Testville").trip["nf"] == []
assert not A.matches("Easy when hitchhiking with locals.", "hiking") and A.matches("Good hiking trails.", "hiking")
assert A.matches("Treks and hikes start here.", "trekking") and A.matches("Day hikes.", "hiking") and not A.matches("Winter only.", "wine")
assert not A.matches("Beshbarmak, a horse meat dish.", "horse riding") and A.matches("Horseback tours.", "horse riding", ["horseback"])
town_text = "{{geo|38.70|-9.10}}\n==Go next==\n* Great day hikes in the hills above town, an hour by bus."
assert A.wish_ideas(["hiking"], {}, [("Testville", [], town_text)], A.time.monotonic())["hiking"]["pg"] == "Testville"
saved = A.get_json, A.read_pages, A.country_of
A.get_json = lambda host, **p: {"query": {"search": [{"title": "Bordertown"}, {"title": "Beachtown"}]}}
A.read_pages = lambda titles: {t: "{{geo|38.75|-9.20}}\n* {{do | name=Wave School | lat=38.66 | long=-9.24 | content=Surf lessons for beginners every morning, boards included. }}"
                               for t in titles}
A.country_of = lambda titles: {"Testville": "Q1", "Bordertown": "Q2", "Beachtown": "Q1"}
idea = A.wish_ideas(["surf lesson"], {"surf lesson": ["surf"]}, [("Testville", [], "{{geo|38.70|-9.10}}\nA quiet town.")], A.time.monotonic())
A.get_json, A.read_pages, A.country_of = saved
assert idea["surf lesson"]["pg"] == "Beachtown" and idea["surf lesson"]["n"] == "Wave School" and 10 <= idea["surf lesson"]["km"] <= 15, idea  # the city itself is in the plan, not "not in the guide"
mill, nonna = (next(p for p in town if p["name"] == n) for n in ("Old Mill", "Nonna"))
light = A.plan_days(town, 1, [], ai=[[("Morning", mill, None, None), ("Lunch", nonna, None, None), ("Afternoon", None, None, None), ("Evening", None, None, None)]], relaxed=True)
assert [p["name"] for _, p in light[0]] == ["Old Mill", "Nonna"], light  # a relaxed day keeps the AI's empty slots
full = A.plan_days(town, 1, [], ai=[[("Morning", mill, None, None), ("Lunch", nonna, None, None), ("Afternoon", None, None, None), ("Evening", None, None, None)]])
assert len(full[0]) == 4  # otherwise empty slots are filled
saved_ask = A.ask_model
q4 = "4 days in Marrakesh from 1 Apr 2027, 4 people, $2,000 for everything, kids, markets"
A.ask_model = lambda text, today: ({**A.read_by_rules(q4, today), "new_trip": True, "quotes": {"people": "four of us with kids", "start_date": "April 1st"}}, "test")
got, _ = A.read_request(q4, A.date(2026, 12, 19))
assert got["people"] == 4 and str(got["start"]) == "2027-04-01", got  # a misquote the simple reader agrees with stands
A.ask_model = lambda text, today: ({**A.read_by_rules(q4, today), "people": 6, "new_trip": True, "quotes": {"people": "six of us"}}, "test")
assert A.read_request(q4, A.date(2026, 12, 19))[0]["people"] == 4  # a number with no words behind it gives way to the one in the words
A.ask_model = saved_ask
walk_ = next(p for p in town if p["name"] == "River Walk")
far_eat = {**nonna, "name": "Far Diner", "lat": 10.03}  # about 3 km off, like Tokyo's burger between two stops in one building
moved = A.plan_days(town + [far_eat], 1, [], ai=[[("Morning", mill, None, None), ("Lunch", far_eat, 735, None), ("Afternoon", walk_, None, None)]])
lunch = next(p for w, p in moved[0] if w == "Lunch")
assert lunch["name"] != "Far Diner" and lunch["_at"] == 735 and A.distance_km(lunch, mill) < 1, moved  # a nearer lunch, same time
kept_ = A.plan_days(town, 1, [], ai=[[("Morning", mill, None, None), ("Lunch", nonna, None, None), ("Afternoon", walk_, None, None)]])
assert next(p for w, p in kept_[0] if w == "Lunch")["name"] == "Nonna"  # a lunch on the way stays
assert not A.TRAP.search("A really welcome respite from the overpriced and overrated bars in the surrounding area.")  # praise, not a warning
assert not A.AVOID.search("Cheap, unlike the touristy places on the main square.") and A.TRAP.search("Overpriced, unlike its neighbours.")
assert A.TRAP.search("Away from the river. Overpriced drinks.") and A.AVOID.search("Not worth it.")
gold, bar = (next(p for p in town if p["name"] == n) for n in ("Gold Plate", "Corner Bar"))
dinner = {**gold, "name": "Star Sushi", "kind": "eat"}
two = A.plan_days(town + [dinner], 1, [], ai=[[("Morning", mill, None, None), ("Lunch", gold, None, None), ("Afternoon", walk_, None, None), ("Evening", dinner, None, None)]])
assert next(p for w, p in two[0] if w == "Lunch")["tier"] != "Splurge", two  # one splurge meal a day

# Travel between cities, arrival and departure, and wishes put on the plan.
far_city = {"lat": 43.25, "lon": 76.95}
trip_leg = A.leg("Astana", {"lat": 51.13, "lon": 71.43}, "Almaty", far_city,
                 "==Get in==\nTrains from Astana take about 13 hours. Flights are frequent.\n==See==\n")
assert trip_leg["km"] > 900 and trip_leg["how"].startswith("Fly") and "Astana" in trip_leg["q"] and "rome2rio.com/map/Astana/Almaty" in trip_leg["url"]
assert A.leg("A", {"lat": 0, "lon": 0}, "B", {"lat": 0, "lon": 1}, "")["how"] == "Train or bus"
day_stops = [("Morning", 1), ("Lunch", 2), ("Afternoon", 3), ("Evening", 4)]
assert [w for w, _ in A.fit(day_stops, start=15 * 60)] == ["Afternoon", "Evening"]
assert [w for w, _ in A.fit(day_stops, end=15 * 60)] == ["Morning", "Lunch"] and A.fit(day_stops, start=23 * 60) == [("Evening", 4)]
assert A.minutes_of("16:30") == 990 and A.minutes_of("25:00") is None and A.tidy({"arrive_time": "09:15"})["arrive"] == 555
surf = {**next(p for p in town if p["name"] == "Old Mill"), "name": "Wave School", "kind": "do"}
days_built = [{"n": 1, "home": town[0], "stops": [("Morning", town[0]), ("Afternoon", town[1])]}]
wish_list = {"surf": {"w": "surf", "q": "x", "pg": "B", "km": 12, "place": surf}, "far": {"w": "far", "q": "y", "pg": "C", "km": 90, "place": surf}}
A.place_ideas(wish_list, days_built)
assert days_built[0]["stops"][1][1]["name"] == "Wave School" and wish_list["surf"]["on"] == 1 and "on" not in wish_list["far"]

assert A.tidy({"diet": ["vegetarian"], "language": "ES"})["diet"] == ["vegetarian"] and A.tidy({"language": "ES"})["language"] == "es"

# Rain: a wet day trades its outdoor sight for an indoor one from a dry day in the same city.
park = {"name": "City Park", "text": "A big green park.", "lat": 0, "lon": 0}
museum = {"name": "Old Museum", "text": "Art from five centuries.", "lat": 0, "lon": 0}
wet_day = {"n": 1, "dt": A.date(2027, 1, 1), "c": "X", "stops": [("Morning", park)]}
dry_day = {"n": 2, "dt": A.date(2027, 1, 2), "c": "X", "stops": [("Morning", museum)]}
assert A.rain_swaps([wet_day, dry_day], {"2027-01-01": 80, "2027-01-02": 10}) == [1]
assert wet_day["stops"][0][1]["name"] == "Old Museum" and dry_day["stops"][0][1]["name"] == "City Park"
assert A.rain_swaps([dry_day], {}) == [] and A.rain_by_day({"lat": 0, "lon": 0}, None, 3) == {}

# The chat side: acknowledge first, remember a question, then send the plan as several messages.
logged, storage = [], {}


async def chat(text, session=""):
    sent = []

    async def send(_, message):
        sent.append(message)
    ctx = SimpleNamespace(send=send, logger=SimpleNamespace(exception=print, info=logged.append), session=session,
                          storage=SimpleNamespace(get=storage.get, set=storage.__setitem__))
    await A.on_message(ctx, "someone", A.ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                                                     content=[A.TextContent(type="text", text=text)]))
    return sent


A.SEPARATE_MESSAGES = False
sent = asyncio.run(chat("@trips 2 days in Testville"))
assert isinstance(sent[0], A.ChatAcknowledgement) and len(sent) == 2
plan = sent[1].content[0].text
assert not A.re.search(r"[^\n]\n[^\n]", plan), plan[:300]  # no line gets merged into the one above
assert "See your full plan" in plan and "Day 1" not in plan and "Stay about" not in plan, plan  # short: the card has the rest
assert len(A.re.sub(r"\(https://[^)]+\)", "", plan)) < 400, plan
meta = sent[1].content[1].metadata
assert meta["card_kind"] == "custom" and meta["card_protocol_version"] == "1" and "simple patterns" in logged[-2]
card = json.loads(meta["card_payload"])
assert A.depth(card) <= 8 and len(meta["card_payload"].encode()) < 64_000, A.depth(card)
assert storage["trip:someone"]["text"] == "2 days in Testville"
saved_trip = A.unpack(storage["trip:someone"]["trip"])
assert saved_trip["ti"] == "Testville" and len(saved_trip["days"]) == 2

# Buttons: JSON from a direct chat, or the planner's words, change the saved plan.
sent = asyncio.run(chat('{"action": "people", "people": "4"}'))
assert "For 4 people" in sent[1].content[0].text and "button people" in logged[-2]
sent = asyncio.run(chat("Make it cheaper please"))
assert "Made cheaper on request: budget and mid-range places only" in sent[1].content[0].text, sent[1].content[0].text[:600]
assert A.read_action("Running late, day 2") == {"action": "late", "day": "2"}
# The planner can wrap a button's selection in a sentence.
assert A.read_action('User selected {"action":"page"}') == {"action": "page"}
assert A.read_action('Selected: {"action":"late_preview","day":"1","at":"0","minutes":"30"}')["minutes"] == "30"
assert A.read_action("Use new times: late_apply, day 1, at 2, 15 min") == {"action": "late_apply", "day": "1", "at": "2", "minutes": "15"}
assert A.read_action("from 20 Dec")["action"] == "details" and A.read_action("make it cheaper") == {"action": "cheaper"}
sent = asyncio.run(chat('{"action": "late", "day": "1"}'))
assert json.loads(sent[1].content[1].metadata["card_payload"])["root"]["children"][1]["name"] == "at"
sent = asyncio.run(chat('{"action": "late_preview", "day": "1", "at": "0", "minutes": "30"}'))
review = json.loads(sent[1].content[1].metadata["card_payload"])
assert sent[1].content[1].metadata["card_kind"] == "review" and review["approve_cta"]["selection"]["action"] == "late_apply"
sent = asyncio.run(chat('{"action": "late_apply", "day": "1", "at": "0", "minutes": "30"}'))
assert "New times for Day 1" in sent[1].content[0].text
assert asyncio.run(chat('{"action": "late_keep"}'))[1].content[0].text == "Kept your plan as it was."
assert "We are 4 people in total." in storage["trip:someone:"]["text"]  # a button change is kept in words for the next change
asyncio.run(chat("3 days in Testville", "chat-b"))
assert storage["trip:someone:chat-b"]["text"] == "3 days in Testville" and "4 people" in storage["trip:someone:"]["text"]  # chats apart
assert A.CACHE_V + "3 days in testville" not in (storage.get("cache") or {})  # a plan picked by rules is not kept for others
asyncio.run(chat("2 days in Bigcity", "chat-b"))
assert storage["trip:someone:chat-b"]["text"] == "2 days in Bigcity"  # a new trip in the same chat keeps its own words
mem = SimpleNamespace(get=storage.get, set=storage.__setitem__)
ai_plan = A.Reply(["plan"], note="read by Groq; stops picked by Groq", trip=saved_trip,
                  request={"people": 2, "prefs": {"diet": ["halal"]}})
A.remember(SimpleNamespace(storage=mem), "3 days in Testville", ai_plan)
again = asyncio.run(chat("3 days in  testville", "chat-c"))
assert "from the 24 h cache" in logged[-2] and again[1].content[0].text == "plan"  # a repeat costs no AI request
assert storage["cache"][A.CACHE_V + "3 days in testville"]["request"]["prefs"] == {} and "prefs:someone" not in storage  # nobody's prefs spread
A.remember(SimpleNamespace(storage=SimpleNamespace(get=lambda k: 1 / 0, set=None)), "x", ai_plan)  # a broken store is ignored
storage.clear()
assert "expired" in asyncio.run(chat('{"action": "cheaper"}'))[1].content[0].text
A.get_json = offline
A.read_pages.cache_clear()
assert "busy right now" in asyncio.run(chat(FULL))[1].content[0].text
assert "not set" in logged[-1]

# The user counter: sends only a scrambled ID, and the reply still goes out when counting fails.
pings = []


class Accepted:
    status = 202
    __enter__ = lambda self: self
    __exit__ = lambda self, *_: None


os.environ.update(MS_PROJECT_ID="test-project", MS_INGEST_KEY="test-key")
A.urllib.request.urlopen = lambda request, timeout: pings.append(request) or Accepted()
assert A.count_user("agent1someone") == "HTTP 202"
sent_body = json.loads(pings[0].data)
assert sent_body == {"project_id": "test-project", "channel": "fetch", "hashed_person_id": sent_body["hashed_person_id"]}
assert len(sent_body["hashed_person_id"]) == 26 and b"agent1someone" not in pings[0].data and b"test-key" not in pings[0].data
A.urllib.request.urlopen = lambda request, timeout: (_ for _ in ()).throw(OSError("down"))
sent = asyncio.run(chat("hello"))
assert sent[1].content[0].text and "failed" in logged[-1]
# Running late: slack and free time absorb a delay first; a long one drops the afternoon stop to keep dinner.
day = {"n": 1, "dt": "", "c": "X", "fr": {"at": 920, "m": 195}, "home": {"a": "X", "la": 0, "lo": 0, "mv": ["Walk", 1, 10]}, "s": [
    {"n": "A", "w": "Morning", "t": 540, "l": 660, "mv": 0, "la": 0, "lo": 0},
    {"n": "B", "w": "Lunch", "t": 690, "l": 765, "mv": ["Walk", 1, 20], "la": 0, "lo": 0.01},
    {"n": "C", "w": "Afternoon", "t": 800, "l": 920, "mv": ["Walk", 1, 25], "la": 0, "lo": 0.02},
    {"n": "D", "w": "Evening", "t": 1140, "l": 1230, "mv": ["Walk", 1, 15], "la": 0, "lo": 0.03}]}
new, dropped = A.shift_day(day, 0, 30)  # the 10 minutes of slack before B and C soak up part of it
assert [x["t"] for x in new["s"]] == [540, 710, 810, 1140] and dropped is None and new["fr"]["m"] == 185, new
new, dropped = A.shift_day(day, 1, 300)
assert dropped == "C" and [x["n"] for x in new["s"]] == ["A", "B", "D"], new
assert A.unpack(A.pack({"a": "Lisboa ç", "b": [1, 2]})) == {"a": "Lisboa ç", "b": [1, 2]}
assert A.depth({"root": {"children": [{"items": [{"children": [{"type": "text"}]}]}]}}) == 5
# v6: no gelato for lunch, untiered "pricey" places skipped on a budget, quiet evidence in the guide's words.
gel = {"kind": "eat", "text": "Popular for its gelato ice cream.", "tier": None, "name": "G"}
assert A.snack_only(gel) and not A.snack_only({"text": "A cafe serving lunch sets and coffee."})
pricey = {"kind": "eat", "text": "Good food but pricey.", "tier": None, "name": "P"}
assert A.allowed([pricey], tiers=A.TIERS[:1]) == [] and A.allowed([pricey]) == [pricey]
assert A.QUIET.search("A quiet, peaceful temple") and not A.QUIET.search("A busy square")
row = A.stop_rows({"n": 1, "fr": None, "home": {"mv": ["Walk", 1, 10]}, "s": [{"t": 540, "l": 600, "w": "Morning", "n": "T", "q": "Q",
    "qe": "A quiet temple.", "b": "", "im": "", "k": "see", "p": "", "mv": 0}]}, quiet=True)
texts = [c.get("value", "") for c in row[0]["children"]]
assert "No price in the guide" in texts and any("Quiet, the guide says" in x for x in texts), texts
_seen, _real = [], A.answer
A.answer = lambda text, *rest: _seen.append(text) or A.Reply(["ok"])
asyncio.run(A.reply_to("@skipthetraps 2 days in Japan"))
A.answer = _real
assert _seen == ["2 days in Japan"], _seen

# Free extra services: season swap, holidays, real walking times, early sunsets
assert A.last_year(date(2028, 2, 29), 3)[0] == date(2026, 2, 28)  # 2027 is not in the archive yet, and 2026 has no 29 Feb
_hist = A.history
A.history = lambda spots, start, days: [{"snow_depth_max": [0, 0, 0], "year": 2026}, {"snow_depth_max": [0.4, 0.5, 0.6], "year": 2026},
                                        {"snow_depth_max": [0.1, 0, 0], "year": 2026}][:len(spots)]
_geo = lambda body: A.geo_of(body)
_w = {"wish": "snow", "start": date(2027, 1, 20), "days": 3, "out": {}}
_got = A.season_swap([("Warmtown", "{{geo|35|139}}")], [("Snowtown", "{{geo|43|141}}"), ("Slushtown", "{{geo|36|139}}")], [], _w, _geo)
assert [c[0] for c in _got] == ["Snowtown"] and _w["out"]["swaps"] == [("Warmtown", "Snowtown")], (_got, _w)
_w["out"] = {}
assert [c[0] for c in A.season_swap([("Warmtown", "{{geo|35|139}}")], [("Snowtown", "{{geo|43|141}}")], [("Warmtown", "{{geo|35|139}}")], _w, _geo)] == ["Warmtown"]  # named: stays
A.history = _hist
A.fetch = lambda url, *a, **k: [{"date": "2027-01-11", "name": "Coming of Age Day", "global": True},
                                {"date": "2027-03-01", "name": "Later Day", "global": True},
                                {"date": "2027-01-12", "name": "Local Day", "global": False}] if "nager" in url else None
assert A.holidays("JP", date(2027, 1, 10), 3) == [(date(2027, 1, 11), "Coming of Age Day")]
A.fetch = lambda *a, **k: None
_a, _b = {"lat": 10.0, "lon": 20.0}, {"lat": 10.009, "lon": 20.0}  # 1 km apart
assert A.move(_a, _b)[0] == "Walk"
A.WALKS[(A.spot_key(_a), A.spot_key(_b))] = (2.4, 30)  # a river in the way: the street route is long
assert A.move(_a, _b)[0] == "Public transport or taxi" and A.move(_b, _a)[0] == "Walk"
A.WALKS.clear()
_day = {"n": 1, "stops": [("Morning", {"name": "Art Museum", "text": "Paintings."}), ("Afternoon", {"name": "Hill Park", "text": "Views."})]}
assert A.daylight_swaps([_day], {1: 15 * 60 + 50}) == [1] and _day["stops"][0][1]["name"] == "Hill Park"
assert A.daylight_swaps([_day], {1: 18 * 60}) == []  # ASI:One's "@handle " prefix is removed before reading
trip3 = [("A", "{{geo|0|0}}"), ("C", "{{geo|0|2}}"), ("B", "{{geo|0|1}}")]
assert [c[0] for c in A.travel_order(trip3, A.geo_of)] == ["A", "B", "C"]  # no doubling back
assert A.leg("A", {"lat": 0, "lon": 0}, "B", {"lat": 0, "lon": 5}, "", fly=True)["how"] == "Fly"
assert A.leg("A", {"lat": 0, "lon": 0}, "B", {"lat": 0, "lon": 5}, "")["how"] != "Fly"
A.ALIAS[A.plain("Cusco")] = "Cuzco"
assert A.canon("Cusco") == "Cuzco" and A.canon("Lima") == "Lima"
saved = A.read_pages, A.history
A.read_pages = lambda titles: {"Coldtown": "{{geo|60|10}}", "Warmtown": "{{geo|36|-5}}"}
A.history = lambda spots, start, days: [{"temperature_2m_mean": [5, 6, 4], "year": 2026}, {"temperature_2m_mean": [23, 24, 21], "year": 2026}]
best, why = A.pick_destination({"suggest": ["Coldtown", "Warmtown"], "likes": ["beaches"], "search_terms": [], "start": date(2027, 3, 5), "days": 3})
A.read_pages, A.history = saved
assert best == "Warmtown" and "2 of 3 warm days" in why and "Coldtown" in why, why
A.read_pages = lambda titles: {"Coldtown": "{{geo|60|10}}", "Warmtown": "{{geo|36|-5}}"}
A.history = lambda spots, start, days: [{"temperature_2m_mean": [5, 6, 4], "year": 2026}, {"temperature_2m_mean": [16, 17, 15], "year": 2026}]
best, why = A.pick_destination({"suggest": ["Coldtown", "Warmtown"], "likes": ["beaches"], "search_terms": [], "start": date(2027, 3, 5), "days": 3})
A.read_pages, A.history = saved
assert best == "Warmtown" and "warmest of them" in why and "16 °C" in why and "0 of" not in why, why
saved = A.read_pages
A.read_pages = lambda titles: {"Big Ruin": "{{geo|10.2|20.2}}\nBig Ruin is a mountain-top ruin, a day out from town.\n==Get in=="}
base = ("Testville", [{"kind": "eat", "name": "Cafe", "lat": 10.0, "lon": 20.0}], "")
A.add_sites(["Big Ruin"], [base])
A.read_pages = saved
assert base[1][-1]["name"] == "Big Ruin" and base[1][-1]["_stay"] == 360 and base[1][-1]["text"].startswith("Big Ruin is"), base[1][-1]
site = {"kind": "see", "name": "Big Ruin", "text": "A ruin.", "lat": 10.6, "lon": 20.6, "_far_m": 120, "_stay": 360, "tips": []}
day = A.far_day([("Morning", {"name": "Plaza", "kind": "see"}), ("Lunch", {"name": "Cafe", "kind": "eat"}), ("Afternoon", site), ("Evening", {"name": "Bar", "kind": "drink"})])
assert [p["name"] for _, p in day] == ["Big Ruin", "Bar"], day
assert A.schedule([("Morning", site)])[0][:2] == (8 * 60, 14 * 60)  # leaves at 6:00, two hours there, a six-hour visit
bar = {"name": "Bar", "kind": "drink", "lat": 10.0, "lon": 20.0, "hours": ""}
back = A.schedule([("Morning", site), ("Evening", bar)])
assert back[1][0] <= 20 * 60 + 30 and back[1][4][2] == 120, [(A.clock(r[0]), r[3]["name"]) for r in back]  # the same ride back, dinner in town
assert A.serves({"name": "Green Bowl", "text": "Vegan dishes."}, "vegetarian") and not A.serves({"name": "Eel House", "text": "Grilled eel."}, "vegan")
print("all checks passed")
