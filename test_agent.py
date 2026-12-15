"""Offline check with a made-up city and fake AI models. Run: python test_agent.py (needs: pip install uagents)"""
import asyncio
import io
import json
import os
from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import agent as A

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
PAGES = {"Testville": CITY, "Bigcity": SIGHTS, "Bigcity/Centre": place("eat", "Diner", "A plain room with very good soup every day.", 1),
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


def answer(message, earlier=""):
    return A.answer(message, earlier, TODAY)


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
rules = A.read_by_rules("4 days from 12 Jan, 2 adults, $1,200 for everything", TODAY)
assert (rules["days"], rules["people"], rules["budget"], rules["currency"], rules["covers"], rules["start"]) == \
    (4, 2, 1200, "USD", "whole trip", date(2027, 1, 12)), rules
assert A.read_by_rules("solo, €500 spending money, 2027-03-01", TODAY)["start"] == date(2027, 3, 1)
assert A.read_by_rules("solo, €500 spending money", TODAY)["covers"] == "daily spending"

# Missing details: one question listing all of them, then a plan with the gaps assumed.
question = answer("2 days in Testville")
assert question.asked and len(question.messages) == 1
assert all(w in question.messages[0] for w in ("how many people", "budget", "date you arrive")), question.messages[0]
assert "how many days" not in question.messages[0]
after = answer("3 people", earlier="2 days in Testville")
assert not after.asked and "For 3 people" in after.messages[0] and "Day 2" in text(after)

switched = answer("1 day in Bigcity, 2 people, $300 for everything, from 20 Dec", earlier="2 days in Testville")
assert "1 day in Bigcity" in switched.messages[0], switched.messages[0]  # the latest message wins
longer = answer("actually 3 days, 2 adults, $300 for everything, from 20 Dec", earlier="2 days in Testville")
assert "3 days in Testville" in longer.messages[0]
assert "lost track" in answer("2 adults, $800 for everything, from 20 Dec").messages[0]

# A full request: opening message, one message per day, closing message.
reply = answer(FULL)
assert not reply.asked and len(reply.messages) == 3, reply.messages
head, day1, tail = reply.messages
assert "Where to stay: Testville" in head and "Mill Hostel" in head
assert "checkin=2026-12-20" in head and "checkout=2026-12-21" in head and "adults=2" in head and "price_max=135&currency=USD" in head and "selected_currency=USD" in head
assert "You choose the place" in head and "budget USD 300 for the whole trip" in head
assert "Day 1 · Sun 20 Dec · Testville" in day1
assert "**9:00 · Big Tower** (famous, but worth it)" in day1 and "Hours (guide): Daily 09:00-18:00" in day1
assert "Price (guide): 5 coins" in day1
assert "travelmode=walking" in day1 and "Free time" in day1 and "Back to your stay" in day1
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

# Must-sees: kept even when the guide warns, with the warning, a timing tip and a quieter option.
must = answer(FULL + ", must see the Huge Statue and Atlantis")
assert "Huge Statue" in must.messages[1] and "The guide warns" in must.messages[1] and "Quieter nearby" in must.messages[1]
assert "Not in the guide, so not timed: Atlantis" in must.messages[0]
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
                      "must_see": []})
A.urllib.request.urlopen = models([f"Sure! {reading}"])
request, how = A.read_request("a day in testville with the family", TODAY)
assert request["place"] == "Testville" and request["kids"] and request["start"] == date(2026, 12, 20), request
assert "ASI:One asi1-mini" in how and calls[-1][0].startswith("https://api.asi1.ai") and calls[-1][1] == "Bearer asi-test"
A.urllib.request.urlopen = models([TimeoutError(), reading])
assert "Groq llama-3.1-8b-instant" in A.read_request("x", TODAY)[1] and calls[-1][0].startswith("https://api.groq.com")
fake_clock, real_clock = [0.0], A.time.monotonic


def slow_failure(request, timeout):
    fake_clock[0] += timeout  # ASI:One uses all its time, then fails
    raise TimeoutError()


A.time.monotonic, A.urllib.request.urlopen = (lambda: fake_clock[0]), slow_failure
A.MODEL_SECONDS = 4.5
assert A.ask_model("x", TODAY)[1] == "ASI:One: TimeoutError; Groq: no time left"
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

# The chat side: acknowledge first, remember a question, then send the plan as several messages.
logged, storage = [], {}


async def chat(text):
    sent = []

    async def send(_, message):
        sent.append(message)
    ctx = SimpleNamespace(send=send, logger=SimpleNamespace(exception=print, info=logged.append),
                          storage=SimpleNamespace(get=storage.get, set=storage.__setitem__))
    await A.on_message(ctx, "someone", A.ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                                                     content=[A.TextContent(type="text", text=text)]))
    return sent


sent = asyncio.run(chat("@trips 2 days in Testville"))
assert isinstance(sent[0], A.ChatAcknowledgement) and "I still need" in sent[1].content[0].text and len(sent) == 2
assert storage["asked:someone"]["text"] == "2 days in Testville"
A.SEPARATE_MESSAGES = False
sent = asyncio.run(chat("from 20 Dec, 2 adults, $400 for everything"))
plan = sent[1].content[0].text
assert "\n\n“" in plan and not A.re.search(r"[^\n]\n[^\n]", plan), plan[:300]  # no line gets merged into the one above
assert len(sent) == 2 and "Day 2" in plan and "Skip or watch out" in plan and "\n---\n" in plan, [m.content[0].text[:40] for m in sent[1:]]
assert storage["asked:someone"] == {} and "simple patterns" in logged[-2]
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
print("all checks passed")
