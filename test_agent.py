"""Offline check with a made-up city. Run: python test_agent.py (needs: pip install uagents)"""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import agent as A


def place(kind, name, text, n, extra=""):
    return f"{{{{{kind}\n| name={name} | lat=10.0{n} | long=20.0{n} {extra}\n| content={text}\n}}}}\n"


CITY = "{{geo|10|20}}\nThe market has many stalls and none of them are horribly overpriced for visitors.\n" + "".join([
    place("see", "Big Tower", "The most famous tower in the land, seen by everyone who comes.", 1, "| wikidata=Q1"),
    place("see", "Old Mill", "A mill by the river. It is popular with [[Testville|locals]] on Sundays.", 2),
    place("see", "Gift Street", "A street of shops and a total tourist trap from end to end.", 3),
    place("see", "Huge Statue", "The most famous statue here, but pointless when the tour groups arrive.", 3, "| wikidata=Q2"),
    place("do", "River Walk", "A long walk along the river past {{km|3}} of gardens.", 4),
    place("eat", "Nonna", "Simple Italian cooking in a small room near the mill.", 5),
    place("eat", "Curry Hut", "An Indian place with a long menu and quick service.", 5),
    place("eat", "Mario", "Italian family restaurant with one long shared table.", 6),
    place("eat", "Gone Grill", "A grill that is now permanently closed, sadly for everyone.", 6),
    place("drink", "Corner Bar", "A tiny bar where locals meet after work every day.", 7),
])
SIGHTS = "{{geo|10|20}} [[Bigcity/Centre|Centre]]\n" + "".join(
    place("see", f"Sight {i}", "A pleasant old building with a quiet courtyard.", i) for i in range(1, 9))
PAGES = {"Testville": CITY, "Bigcity": SIGHTS, "Bigcity/Centre": place("eat", "Diner", "A plain room with very good soup every day.", 1), "Twin": "* [[Twin (north)]]\n* [[Twin (south)]]\n{{disamb}}"}


def fake(host, **params):
    if "titles" in params:
        return {"query": {"pages": [{"title": t, "revisions": [{"slots": {"main": {"content": PAGES[t]}}}]}
                                    for t in params["titles"].split("|") if t in PAGES]}}
    if params["action"] == "wbgetentities":
        return {"entities": {q: {"sitelinks": {f"x{i}wiki": {} for i in range(n)}} for q, n in [("Q1", 90), ("Q2", 150)]}}
    return [params["search"], []]


def offline(host, **params):
    raise OSError("HTTP Error 429")


A.get_json = fake
for message, days, first in [("planning a trip to italy with my gf for a week", 7, "italy"),
                             ("weekend in Rio de Janeiro", 2, "Rio de Janeiro"), ("Lisbon 2 days", 2, "Lisbon"),
                             ("3 days in Georgia (country)", 3, "Georgia (country)"),
                             ("Plan 4 days in Mexico City avoiding the touristy stuff", 4, "Mexico City"), ("hi", None, None)]:
    assert A.read_days(message) == days, message
    assert (A.read_places(message) or [None])[0] == first, (message, A.read_places(message))

assert "in Testville," in A.answer("I have 2 days in Testville. Build a plan near the river")
plan = A.answer("1 day in Testville")
itinerary, skip = plan.split("### Skip or watch out")
assert "Big Tower** (famous, but worth it)" in itinerary
assert "popular with locals on Sundays" in plan or "River Walk" in plan
assert "horribly overpriced" not in plan
assert "Gift Street" in skip and "Gift Street" not in itinerary
assert "Huge Statue" not in plan  # more famous, but the guide warns about it
assert "Curry Hut" not in plan and "Gone Grill" not in plan
assert "Old Mill** (local favourite)" in A.answer("2 days in Testville")
assert "only had enough good places" in A.answer("7 days in Testville")
assert "Lunch: Diner" in A.answer("1 day in Bigcity")  # meals live on the district page
assert "5 days in Twin (north)" in A.answer("5 days in Twin")
assert "could not find a guide" in A.answer("3 days in Nowhereland")
for message in ("hi", "hello there", "Tell me what you were created to do", "What can you do?"):
    assert A.answer(message) == A.INTRO, message


# The chat side: acknowledge first, then one reply, even when the guide is down.
async def chat(text):
    sent = []

    async def send(_, message):
        sent.append(message)
    ctx = SimpleNamespace(send=send, logger=SimpleNamespace(exception=print))
    await A.on_message(ctx, "someone", A.ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                                                     content=[A.TextContent(type="text", text=text)]))
    return sent

sent = asyncio.run(chat("@trips 1 day in Testville"))
assert isinstance(sent[0], A.ChatAcknowledgement) and "Big Tower" in sent[1].content[0].text and len(sent) == 2
A.get_json = offline
A.read_pages.cache_clear()
assert "busy right now" in asyncio.run(chat("2 days in Testville"))[1].content[0].text
print("all checks passed")
