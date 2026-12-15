# Skip the Traps

Going somewhere for the first time? Say where, how long, who is going, your budget and your dates. You get a timed plan for each day that skips the tourist traps, ready to forward to the rest of your group.

## Try this

`4 days in Lisbon from 12 Jan, 2 adults, $1200 for everything, love food, no crowds`

## What you get

- In ASI:One, a card: days that fold open, a "Skip this, go here" pair, and buttons that change the plan (Make it cheaper, more people, Add kids, Running late)
- **Running late:** pick where you are and how late. You see the new times before and after, and your slack and free time absorb the delay first.
- A trip page to share with your group ([sample](https://siddkumdev.github.io/skip-the-traps/)): a map with numbered stops, a ribbon of the day, photos, weather, calendar and WhatsApp, and a Today mode that says when to leave. The plan is packed into the link, so nothing is stored on a server.
- A whole plan in one message, split by day, with times: arrive, stay, leave, and how to get to the next stop
- A Google Maps directions link for every move, and slack built in so you are never rushing
- A free hour or more every day
- A quoted reason for each stop from the Wikivoyage travel guide, plus its hours and price when the guide has them
- Places to eat that fit your budget, and places locals like, marked "local favourite"
- Your must-sees, even touristy ones, with the guide's warning, a tip to beat the crowds, and a quieter place nearby
- Where to stay and why, with ready-made Airbnb and Booking.com searches for your dates, group and price. You pick the place: where you sleep is personal.
- A "Skip or watch out" list when the guide warns about traps

## Good to know

- If something is missing, you still get a plan at once, with its guesses listed at the top. Fix them with the card's buttons or in words.
- Plans start when you arrive and cover up to 7 days. For a country, you get up to 3 cities.
- Every place, quote, hour and price comes from Wikivoyage. An AI model (ASI:One, or Groq as a backup) only reads your request.
- Times are estimates. Guide entries can be old, so check opening hours before you go.
- Buttons work on your latest plan for 24 hours.
- English only for now.

## Run it

`python test_agent.py` runs the checks offline. `python deploy.py` runs them, then uploads `agent.py` to the hosted agent on Agentverse and restarts it. It reads your Agentverse API key from `~/.agentverse_key`.

Guide text is from [Wikivoyage](https://en.wikivoyage.org), CC BY-SA.
