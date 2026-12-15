# Architecture deep dive

This document covers the three protocols the bridge speaks (Axis VAPIX events, Axis VAPIX audio, and the
xAI Grok Voice realtime API), the state machine that ties them together, and the things worth verifying on
the real device.

## 1. Call flow

```mermaid
sequenceDiagram
    participant V as Visitor
    participant I as AXIS I8116-E
    participant A as AXIS Camera Station
    participant P as iPhone
    participant B as Bridge
    participant G as Grok Voice
    participant W as Doorman webhook
    V->>I: press call button
    I-->>B: Call/StateChange Initiated, Call/State Calling
    I->>A: VMS call
    A->>P: CallKit ring
    Note over I,P: ~30 s with no answer
    I-->>B: Call/StateChange NoAnswer, Call/State Idle
    B->>I: GET receive.cgi (mic, G.711)
    B->>I: POST transmit.cgi (speaker, audio/basic)
    B->>G: wss session.update (pcmu, rex, tool)
    G-->>B: audio delta (greeting)
    B->>I: 160-byte frames, paced 20 ms
    V->>I: speaks
    I-->>B: mic frames
    B->>G: input_audio_buffer.append
    G-->>B: function_call log_visitor_message
    B->>G: function_call_output
    B->>I: goodbye audio, drain, hang up
    B->>W: signed visit summary
```

## 2. VAPIX events

**Transport.** WebSocket at `ws(s)://<ip>/vapix/ws-data-stream?sources=events`.
Authentication is one of:

- a session token from `GET /axis-cgi/wssession.cgi` (valid about 15 s) passed as `?wssession=<token>`, or
- HTTP Digest on the upgrade request (the fallback if the token endpoint is unavailable).

**Subscribe.** After connecting, send:

```json
{"apiVersion":"1.0","context":"doorman","method":"events:configure",
 "params":{"eventFilterList":[{"topicFilter":"tnsaxis:Call/State"},{"topicFilter":"tnsaxis:Call/StateChange"}]}}
```

If the device rejects those filters, the client retries with `tnsaxis:Call//.` and then with an unfiltered
subscription whose content filter matches anything with data. Events then arrive as `events:notify`:

```json
{"method":"events:notify","params":{"notification":{"topic":"tnsaxis:Call/StateChange",
  "timestamp":1,"message":{"data":{"Reason":"NoAnswer","CallId":"9"}}}}}
```

**Topics.**

| Topic | Kind | Values |
| --- | --- | --- |
| `tnsaxis:Call/State` | stateful property | `Idle`, `Calling`, `Active` |
| `tnsaxis:Call/StateChange` | stateless event | `Reason`: `Initiated`, `NoAnswer`, `Busy`, `Failed`, `Denied`, `AcceptedByRemote`, `AcceptedByDevice`, `Terminated` |

The parser matches topics by suffix and reads data items case-insensitively, so namespace prefixes and
capitalization differences do not matter.

**Why NoAnswer.** For the VMS call button the device counts a call as answered when audio is sent to it
(`AcceptedByRemote` or `AcceptedByDevice`). It reports `NoAnswer` when the VMS timeout elapses
(30 s by default, configurable with `axcall:SetVMSCallConfiguration`). The Axis fallback contact is not
documented to fire for an unanswered VMS recipient, so the bridge watches the event stream instead of
depending on it.

## 3. The state machine

`CallStateMachine` returns "start Grok" at most once per unanswered call:

1. `Initiated` / `Calling` open a call and remember its id.
2. `AcceptedByRemote`, `AcceptedByDevice`, or `Active` mark that call answered. It can never trigger afterwards, even if a later `NoAnswer` arrives for the same id.
3. `NoAnswer` on an unanswered call triggers the bridge, unless a cooldown (default 60 s) is running or a session is active.
3b. Optional early pickup (PICKUP_AFTER_SECONDS > 0): a new outgoing ring sets a deadline. Doorman sleeps until it and calls `tick()`, which triggers if the call is still unanswered. Answers, Terminated and Idle clear the deadline. The later NoAnswer for the same call id is ignored. Incoming (VMS preview) events never count as an answer.
4. `begin_session()` and `end_session()` suppress events for the length of the Grok conversation plus the cooldown. This is essential: opening the mic and speaker streams can create a new device call, and the bridge must not answer its own call.

## 4. VAPIX audio

**Microphone.** `GET /axis-cgi/audio/receive.cgi?audiocodec=g711` with Digest auth. The response is a continuous
stream of raw µ-law bytes after the headers. The parser also copes with a WAV header (format tag 7, mono, 8000 Hz) and
with multipart framing, because firmware differs. Bytes are re-chunked into 160-byte frames (20 ms).

**Speaker.** `POST /axis-cgi/audio/transmit.cgi` with `Content-Type: audio/basic`, a very large
`Content-Length` (the body never "ends"), and raw µ-law as the body. The bridge writes this over a raw asyncio
socket so it fully controls headers and pacing:

- frames go out every 20 ms, never faster, so a barge-in can cancel at most about one frame of queued audio;
- when Grok is silent the bridge sends µ-law silence (`0xFF`) as a keepalive so the device does not close the stream;
- `clear()` drops queued audio on barge-in; `drain()` waits for the queue to play before hanging up.

**Digest.** Implemented by hand (RFC 2617 and 7616, MD5 and SHA-256, `qop=auth`), including the RFC 2617 sample vector in the tests.

## 5. Grok Voice session

Connect to `wss://api.x.ai/v1/realtime?model=grok-voice-latest` with `Authorization: Bearer <XAI_API_KEY>`.
The first event is `session.update`:

```json
{"type":"session.update","session":{
  "voice":"rex","instructions":"<prompts/doorman.md>",
  "turn_detection":{"type":"server_vad"},
  "audio":{"input":{"format":{"type":"audio/pcmu"},"transcription":{"model":"grok-transcribe","language_hint":"en"}},
           "output":{"format":{"type":"audio/pcmu"}}},
  "tools":[{"type":"function","name":"log_visitor_message","parameters":{"...":"..."}}]}}
```

| Direction | Event | Use |
| --- | --- | --- |
| client | `input_audio_buffer.append` | base64 mic frames |
| client | `response.create` | greeting (after `session.updated`, on an empty conversation), and right after each cue below |
| client | `conversation.item.create` (user text, "Door system: ...") | cue to speak again: silence check-in, goodbye request, wrap-up |
| client | `response.cancel` | barge-in while a response is active |
| client | `conversation.item.create` | `function_call_output` reply to the tool call |
| server | `response.output_audio.delta` (or `response.audio.delta`) | base64 µ-law for the speaker |
| server | `input_audio_buffer.speech_started` | barge-in trigger |
| server | `conversation.item.input_audio_transcription.*` | visitor transcript |
| server | `response.function_call_arguments.done` | the tool call |
| server | `response.done`, `error` | lifecycle |

**Tool calling and hang-up.** The agent's one tool is `log_visitor_message` (required: `visitor_name`, `purpose`, `urgency`, `summary`).
Grok can deliver the call after its goodbye audio, so the bridge:

1. validates the arguments (bad JSON is answered with an error output and the call continues);
2. returns a `function_call_output` so the conversation stays consistent;
3. if at least 6000 bytes (about 0.75 s) of audio already played this turn, treats that as the goodbye and hangs up after the speaker drains;
4. otherwise cues one short goodbye, then hangs up.

**Cues, and why they are user messages.** A bare `response.create`, or one with only `response.instructions`, is silently ignored
once the conversation already ends on an assistant turn (checked live against the real API: no response events at all). A new
user-role text item does trigger a turn, so every bridge-initiated utterance is a text item beginning `Door system:` followed by a
plain `response.create`. The prompt tells Grok to follow those cues and never to treat visitor speech as one.

**Silence.** The bridge, not the server's `idle_timeout_ms` (whose re-engagement turn carries no instructions), watches for a quiet
visitor. Once Grok's audio has finished playing it waits `IDLE_TIMEOUT_MS` (default 15 s). If nobody has spoken it cues a gentle
"Hello? I'm here..." (the call ends after three agent turns with no visitor speech). If the visitor spoke earlier it cues a fresh
check-in, twice, then a wrap-up. Visitor speech or a new response cancels the timer.

**Other end conditions.** `max_duration` (a wrap-up nudge is sent 15 s, or a quarter of the limit, earlier),
`no_response` (three agent turns with no visitor speech), `mic_closed`, `error`, and `completed`.

## 6. Webhook

See the README for the payload and the Stripe-style signature. The signed string is `"<t>." + raw_body`; the header is
`X-Doorman-Signature: t=<unix>,v1=<hex hmac-sha256>`. If a call fails (speaker or session cannot start) a payload
with `end_reason="error"` is still posted, so a missed visitor is never silent.

## 7. Verify on the real device

These are the points that documentation cannot settle. Check each from the host that can reach `192.168.0.x`.

1. **Event names and shape.** Run `--discover-events` and confirm `tnsaxis:Call/State` and `tnsaxis:Call/StateChange` with `Reason=NoAnswer`. Override `AXIS_EVENT_TOPICS` if not.
2. **Mic stream format.** Raw, WAV, or multipart from `receive.cgi`. The parser handles all three, but the log shows which one it saw.
3. **Speaker stream.** Does `transmit.cgi` accept a very large `Content-Length` without chunked encoding? If not, the bridge needs chunked or a different length.
4. **Does opening audio create a new Active call?** If ACS reacts to it (for example, a second ring on your phone), tune `COOLDOWN_SECONDS` and check the iPhone side.
5. **Ring length.** The VMS timeout is 30 s by default. If you want Grok to pick up at about 20 s, lower the timeout with `axcall:SetVMSCallConfiguration` (this changes how long your phone rings, so it is a deliberate choice).
6. **Echo.** Use full-duplex audio. If the speaker bleeds into the mic and interrupts Grok, set `MIC_GATE_WHILE_SPEAKING=true`.
7. **Client limit.** The device may return 503 when its maximum audio client count is reached; confirm ACS and the bridge can coexist.
8. **xAI options.** Confirm the account accepts `grok-transcribe` and that `response.cancel` behaves as expected. Per-response instruction overrides do not start a turn by themselves (see Cues).
9. **xAI plan limits.** Confirm that the key you use has Voice Agent API access and enough free credit.
