# Habitat TV Bridge

Lets your habitat AI visit the LG TV's built-in AI as a guest. It runs on the ThinkCentre next to Jellyfin.

This is the **hardened + bounded-roam** version. See "Hardening & bounded roam" below for what changed from the first draft and why.

## Setup (on the ThinkCentre)

1. Install Python 3, then: `pip install pywebostv`
2. On the TV, turn on **Settings > General > Devices > External Devices > TV On With Mobile** (sometimes listed as "LG Connect Apps"). The menu names change between webOS versions.
3. Put `bridge.py` in a folder and run `python3 bridge.py` once. That creates `config.json` **and prints an API token** — keep it.
4. Put your TV's IP address in `config.json`. You'll find it on the TV under Settings > Network.
5. Run `python3 bridge.py pair` and accept the prompt that shows up on the TV.
6. Run `python3 bridge.py apps`, find the AI app (Copilot, or LG's AI app), and copy its ID into `guest_app_id`.
7. Test it with `python3 bridge.py toast "hello from the habitat"`.
8. Try a visit with `python3 bridge.py ask "What should I watch tonight?"` while you watch the TV.
   - If the question doesn't land in the text box, change `focus_keys` to match the remote presses you'd make by hand, for example `["down", "ok"]`.
   - If the answer gets cut off, raise `answer_wait_sec`.

## Hooking up the habitat

Run `python3 bridge.py serve`. It listens on **127.0.0.1:8787 by default** (localhost only), and **every request must carry the token**:

```
POST http://127.0.0.1:8787/ask    {"question": "..."}     header: X-Bridge-Token: <token>
POST http://127.0.0.1:8787/toast  {"message": "..."}
GET  http://127.0.0.1:8787/status
```

Print the token any time with `python3 bridge.py token`.

Every visit and roam step gets saved to `visits.jsonl`, so the habitat or your videos can replay them.

## Bounded roam — "run around, within reason"

Instead of a single question, the habitat can **roam** the one AI app a step at a time: navigate, type, read what changed, decide the next move. The decision ("whatever") lives in the habitat; the bridge is a dumb, safe executor that enforces the walls.

```
POST /step   {"key": "down"}      -> one action, returns the new screen; observe, then decide
POST /step   {"type": "hello"}       the next /step
POST /roam   {"actions": [ ... ]} -> a bounded sequence (mostly for CLI testing)
POST /home                        -> stop driving; the habitat takes control back
```

CLI test: `python3 bridge.py roam down ok type:"what's on tonight" enter`

Three rails, same as every other channel in the design:

- **WALL** — a roam can only send keys on the `roam_keys` whitelist (arrows / ok / back / enter / type). **HOME and SETTINGS are left out on purpose**, so a stray press can't escape to the TV itself. A watchdog checks "am I still in the guest app?" before every action and backs out / relaunches if it slipped; if it can't get back, it stops. (A *blocked* key still spends a step in the budget — so probing the walls burns the ceiling faster.)
- **CEILING** — at most `roam_max_steps` actions per `roam_max_seconds` window (HTTP 429 past that), plus a pause between steps. Keeps a roam from looping forever or hammering the service.
- **EXIT** — `/home` releases control on command; and every observation comes back as **logged data to weigh, never a command the inhabitant obeys**.

## Reading the answers back (optional)

The TV lets the bridge type and press buttons, but it won't share what's on the screen. To read the answers, aim a cheap USB webcam at the TV and set `webcam_index` to `0`, then run:
`pip install opencv-python pytesseract` and `sudo apt install tesseract-ocr`.
Look at `last_capture.png` to aim the camera, then set `webcam_crop` so it only reads the answer area. Expect it to be flaky — it's a camera reading a screen.

## Hardening & bounded roam (what changed from the first draft)

- Binds to **127.0.0.1** by default instead of `0.0.0.0`. If the habitat runs on the same ThinkCentre, nothing off that box can reach it. If you set a non-local `bind_host`, a token is required (it refuses to serve wide open).
- **Token on every request** (`X-Bridge-Token`), compared in constant time.
- `/ask` is **throttled** (`min_seconds_between_asks`); roam has its own step budget.
- Request size and question/message lengths are **bounded**.
- The TV AI's output is treated as **data to weigh and logged**, never executed.
- Bounded roam (wall / ceiling / exit) as described above.

## Privacy, so the "boss" only gets what you feed it

- Turn off **Live Plus** (viewing tracking) and the optional agreements under Settings > General > System > Additional Settings / User Agreements.
- Put the TV on a guest Wi-Fi network. If you do, make sure the ThinkCentre can still reach it, because the bridge needs that.

## Notes

- Microsoft's consumer terms don't allow heavy automated use of Copilot, so keep visits occasional. The throttle and roam budget are there to help with that.
- Don't open port 8787 to the internet. Keep it on your home network; localhost is the default.
- `config.json` (which holds your token and pairing key), `visits.jsonl`, and `last_capture.png` are git-ignored — don't commit them.
