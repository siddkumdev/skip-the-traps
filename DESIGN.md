# Skip the Traps v2: what we agreed (15 Dec)

**Ask:** "4 days in Lisbon, 2 adults, $1200 for everything, from 12 Jan, love food, no crowds, must see Belém Tower"

**The agent must know** trip length, budget, number of people (any kids) and dates.
If any are missing, it asks for all of them in **one** message, then plans.
It asks what the budget covers only when that is unclear. No answer means the whole trip, flights not included.

**The plan**
- Starts on arrival. No flights.
- One chat message per day, plus an opening message (summary and where to stay) and a closing message (what to skip).
- Each stop: arrive, stay, leave, the guide's quoted reason, plus hours and price when the guide has them.
- Each move: how to get there (walk or transit), about how long, and a Google Maps directions link.
- Every time is marked "about". Every move has 10 minutes of slack, and every day has a free hour.
- Places, quotes, hours and prices come only from Wikivoyage. The AI only reads the request.
- Must-sees that are tourist traps are kept, with the guide's warning, a "go early" tip and a quieter option nearby.
- "No crowds" pushes famous places down and local favourites up.

**Stays:** the agent names the area and why, then gives ready-to-use search terms and Airbnb / Booking links with dates, guests and a price cap. The traveller picks the place. That is on purpose: where you sleep is personal.

**AI:** Groq (Qwen3.8 27B) first, ASI:One (asi1-mini) if Groq fails, then simple word matching. Free only, no card. The bigger ASI:One models were too slow (asi1) or refused on the free key (asi1-ultra).

**Later:** changing a plan by replying ("bus is 15 min late"). Luxor reading live timetables, only if time is left by Thursday.

**Keys** go in Agentverse Agent Settings, never in chat or GitHub: `ASI_ONE_API_KEY`, `GROQ_API_KEY`, `MS_PROJECT_ID`, `MS_INGEST_KEY`.
