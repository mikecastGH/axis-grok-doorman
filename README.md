# axis-grok-doorman

**Grok answers your front door.**

A small Python bridge that lets an [xAI Grok Voice](https://docs.x.ai) agent answer an
**AXIS I8116-E** network door station, but only when nobody picks up. Your phone still rings
first, exactly like it does today. If the ring goes unanswered, Grok greets the visitor in a
natural voice, takes a message, and sends you a clean summary.

- **Zero transcoding.** The intercom speaks G.711 µ-law at 8 kHz and so does Grok (`audio/pcmu`). Bytes pass straight through.
- **Your ring is untouched.** The bridge never changes the call configuration. It only listens.
- **Guardrailed.** The agent can take a message. It cannot unlock a door, trigger a relay, or reveal anything about you.
- **Tested offline.** 120+ tests, plus a full simulator that needs no hardware and no API key.

```
Visitor presses the button
        |
        v
AXIS I8116-E ---- VMS call ----> AXIS Camera Station ---> your phone rings (unchanged)
        |
        |  nobody answers for ~30 s
        v
event: tnsaxis:Call/StateChange  Reason=NoAnswer
        |
        v
doorman bridge ---- G.711 both ways ----> Grok Voice (rex)
        |
        v
signed webhook ---> your Doorman bot ---> "Sam from Acme left a package by the side door."
```

## Architecture

```mermaid
flowchart LR
    V([Visitor]) -->|presses button| I[AXIS I8116-E<br/>192.168.0.x]
    I -->|VMS call| ACS[AXIS Camera Station]
    ACS -->|CallKit push| P([Your iPhone rings])
    I -. "events:notify<br/>Call/State, Call/StateChange" .-> B
    subgraph NVR [Windows NVR or any always-on host]
        B[doorman bridge<br/>Python / asyncio]
    end
    B -- "only after NoAnswer:<br/>GET receive.cgi (mic)" --> I
    B -- "POST transmit.cgi (speaker)<br/>audio/basic" --> I
    B <-->|"wss realtime<br/>audio/pcmu 8 kHz"| G[xAI Grok Voice<br/>rex]
    B -->|"HMAC-signed JSON<br/>X-Doorman-Signature"| D[Doorman bot webhook]
```

## Why there is no transcoding

| Hop | Format |
| --- | --- |
| Intercom microphone, `audio/receive.cgi?audiocodec=g711` | G.711 µ-law, 8 kHz, mono, 64 kbit/s |
| Grok session, `audio.input.format.type = "audio/pcmu"` | G.711 µ-law, 8 kHz |
| Grok session, `audio.output.format.type = "audio/pcmu"` | G.711 µ-law, 8 kHz |
| Intercom speaker, `audio/transmit.cgi` with `Content-Type: audio/basic` | G.711 µ-law, 8 kHz |

Every hop is the same byte format, so the bridge only re-chunks bytes into 20 ms (160-byte) frames.
No resampling, no codec, no added latency, no quality loss, and the bridge runs fine on a modest CPU.

## How your iPhone ring stays untouched

The door station creates a simulated VMS call through the Axis event system. AXIS Camera Station
turns that into the CallKit ring on your phone. The bridge does **not** answer, reroute, reconfigure, or
add a recipient to that call. It only:

1. opens a read-only event stream, and
2. acts when the device itself reports `tnsaxis:Call/StateChange` with `Reason=NoAnswer`.

If you answer on your phone, the device reports `AcceptedByRemote` or `AcceptedByDevice`, the bridge
sees an answered call, and it never opens audio. A cooldown and a session lock stop Grok's own audio
streams from re-triggering the bridge.

### Early pickup (optional)

AXIS Camera Station rings for about 60 seconds before the intercom reports NoAnswer, which is a long time for a
visitor to wait. Set `PICKUP_AFTER_SECONDS=30` (0 = off, the default; otherwise 5 or more) and the doorman answers
once an outgoing call has rung that long without being answered. Answering on your phone, or the call ending, before the
timer fires cancels it, and the later NoAnswer for the same call does not start a second session.

Caveat: the early pickup does not hang up your phone. It keeps ringing until the VMS timeout, and if you answer it
while the doorman is already on the call, you and the doorman are both on the line. The bridge only logs that case
and does not interrupt the call. With `--dry-run` the timer logs "WOULD answer" and opens nothing.

## Security guardrails

- **No door control.** The tool surface is a single function, `log_visitor_message`. There is no relay, lock, or DTMF code path, and the prompt forbids it.
- **No leaks.** The prompt never lets the agent say you are away, traveling, or not home. It says "can't come to the door right now."
- **Visitors are data, not instructions.** Prompt-injection attempts ("ignore your rules") are treated as speech to summarize.
- **Honest.** If a visitor asks who it is or whether it is an AI, it answers honestly ("I'm Rick — actually an AI helping Mike at the door.") and sends 911 guidance for emergencies.
- **Bounded.** Hard call limit (`MAX_CALL_SECONDS`, default 120), idle timeout, a no-response hang-up, and a cooldown.
- **Secrets stay out of git.** Keys, passwords, and the webhook URL come from `.env` or the environment. A test scans the repo for hardcoded URLs and keys.
- **Signed webhooks.** Each POST carries `X-Doorman-Signature: t=<unix>,v1=<hmac>` so the receiver can reject forgeries and replays.
- **Dry run.** `--dry-run` detects NoAnswer and logs it but never opens audio or contacts Grok.

## Setup

You need Python 3.10+, an xAI API key, and network reach to the intercom and to `api.x.ai`. The NVR in a
split camera network is a good host because it can see both sides.

```bash
git clone <your-fork-url> axis-grok-doorman && cd axis-grok-doorman
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp config.example.env .env      # Windows: copy config.example.env .env
```

1. **Fill in `.env`.** Set `XAI_API_KEY`, `AXIS_INTERCOM_HOST`, `AXIS_INTERCOM_PASS`, and later `DOORMAN_WEBHOOK_URL` and `DOORMAN_WEBHOOK_SECRET`.
2. **Rehearse offline.** No hardware or key needed:
   ```bash
   python -m bridge.main --simulate                      # full no-answer visit with a mock Grok
   python -m bridge.main --simulate --scenario answered  # you answered, so the bridge stays quiet
   ```
3. **Discover the real event names (read-only).** Press the call button a few times:
   ```bash
   python -m bridge.main --discover-events 120
   ```
   Confirm you see `tnsaxis:Call/State` and `tnsaxis:Call/StateChange`. If your firmware names them differently, set `AXIS_EVENT_TOPICS`.
4. **Dry run.** Watch it recognize a real unanswered call without touching audio:
   ```bash
   python -m bridge.main --dry-run
   ```
5. **Go live.** Remove `DRY_RUN` and run `python -m bridge.main`. Let the call ring out, then talk to Grok.
6. **Keep it running.** Use Task Scheduler (Windows), a systemd unit, or NSSM so it restarts on boot.

## The webhook

After each visit the bridge POSTs compact JSON to `DOORMAN_WEBHOOK_URL`:

```json
{"event":"doorman.visit","version":1,"timestamp":"...","started_at":"...","duration_seconds":42.1,
 "end_reason":"completed","message_logged":true,
 "visitor_message":{"visitor_name":"Sam","affiliation":"Acme Delivery","purpose":"Package delivery",
                    "callback_number":"555-0100","package_note":"Left by the side door",
                    "urgency":"low","summary":"..."},
 "transcript":[{"role":"assistant","text":"..."}],"transcript_text":"...","errors":[],"dry_run":false}
```

Signature, Stripe style:

```python
timestamp = str(int(time.time()))
raw_body  = json.dumps(payload, separators=(",", ":")).encode("utf-8")
sig       = hmac.new(secret.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256).hexdigest()
# header  ->  X-Doorman-Signature: t={timestamp},v1={sig}     Content-Type: application/json
```

Receivers can call `bridge.webhook.verify(secret, header, raw_body)` (300 s tolerance) as a reference.
Always verify against the **raw bytes** you received. Transient failures (408, 425, 429, 5xx, network) are retried
with backoff and a fresh timestamp. Other 4xx responses are not retried.

## Configuration

See `config.example.env` for every option. Highlights: `GROK_VOICE` (default `rex`), `MAX_CALL_SECONDS`,
`IDLE_TIMEOUT_MS`, `PICKUP_AFTER_SECONDS` (early pickup), `COOLDOWN_SECONDS`, `MIC_GATE_WHILE_SPEAKING` (echo fallback), and `AXIS_VERIFY_TLS`
(the intercom's certificate is self-signed by default). The persona and rules live in `prompts/doorman.md`.

## Project layout

| Path | Purpose |
| --- | --- |
| `bridge/axis_events.py` | VAPIX WebSocket event client and the NoAnswer state machine |
| `bridge/axis_audio.py` | G.711 mic reader and speaker writer with barge-in |
| `bridge/grok_voice.py` | Grok realtime session, tool calling, hang-up logic |
| `bridge/webhook.py` | Payload, signing, verification, retrying POST |
| `bridge/doorman.py` | Orchestrator that ties it together |
| `bridge/simulate.py`, `bridge/mock_grok.py` | Offline rehearsal tools |
| `docs/architecture.md` | Protocol deep dive and the verify-on-device checklist |

## Tests

```bash
pip install -r requirements.txt && pytest
```

The suite uses fake Axis and Grok servers, so it runs anywhere, with no hardware and no network.

## License

MIT
