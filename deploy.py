"""Put agent.py live on Agentverse: run the checks, save a copy of the live code, upload, restart.

The Agentverse API key is read from the AGENTVERSE_API_KEY variable or the file ~/.agentverse_key.
It is never printed. Usage: python deploy.py
"""
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.request

ADDRESS = "agent1qg9wun9kkzjxlrlayvejvjsszz36rqahnaxpdxzgad3x8r8psqt3vrfy66c"
API = f"https://agentverse.ai/v2/hosting/{ADDRESS}"
HERE = pathlib.Path(__file__).parent
KEY_FILE = pathlib.Path.home() / ".agentverse_key"


def key():
    value = os.environ.get("AGENTVERSE_API_KEY") or (KEY_FILE.read_text().strip() if KEY_FILE.exists() else "")
    if not value:
        sys.exit(f"No Agentverse key. Save it in {KEY_FILE} first.")
    return value


def call(method, path, body=None):
    request = urllib.request.Request(API + path, method=method, headers={
        "Authorization": f"Bearer {key()}", "Content-Type": "application/json",
        "User-Agent": "skip-the-traps-deploy/1.0"},  # the default Python one is blocked (403, error 1010)
        data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            text = response.read().decode()
            return json.loads(text) if text else {}
    except urllib.error.HTTPError as error:
        sys.exit(f"Agentverse said {error.code} on {method} {path}: {error.read().decode()[:300]}")


def main():
    if subprocess.run([sys.executable, str(HERE / "test_agent.py")], env={**os.environ, "PYTHONIOENCODING": "utf-8"}).returncode:
        sys.exit("Checks failed, so nothing was uploaded.")

    live = call("GET", "/code")
    files = json.loads(live["code"])
    backup = HERE.parent / f"agent_live_backup_{time.strftime('%Y%m%d_%H%M%S')}.json"
    backup.write_text(json.dumps(files, indent=1), encoding="utf-8")

    new = (HERE / "agent.py").read_text(encoding="utf-8")
    entry = next((f for f in files if f.get("name") == "agent.py"), None)
    if entry is None:
        sys.exit(f"No agent.py on Agentverse; files there: {[f.get('name') for f in files]}. Nothing uploaded.")
    if entry.get("value") == new:
        return print("Agentverse already has this agent.py.")
    else:
        entry["value"] = new
        call("POST", "/stop")  # Agentverse refuses new code while the agent runs
        call("PUT", "/code", {"code": json.dumps(files)})
        print(f"Uploaded agent.py. Copy of the old live code: {backup.name}")
    state = call("POST", "/start")
    print("Agent is running." if state.get("running") else f"Agent did not report running: {state}")


if __name__ == "__main__":
    main()
