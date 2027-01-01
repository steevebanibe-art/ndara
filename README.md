---
title: NDARA
emoji: "📞"
colorFrom: gray
colorTo: red
sdk: docker
app_port: 7860
pinned: false
license: mit
short_description: Statistical surveys by a plain phone call
---

# NDARA

*The interviewer that goes where no one can go · L'enquêteur qui va là où personne ne peut aller*

**[The live voice line (English)](#the-live-voice-line)** · **[Le projet NDARA (français)](README.fr.md)**

---

## The live voice line

A survey on food prices usually needs an interviewer at the door, or a person with a smartphone,
mobile data and a form they can read. A phone call needs none of that: any phone will do, and the
questions are spoken. NDARA's aim is to reach people that way and keep the rules of a careful
survey: the same questions for everyone, and no answer that the caller did not give. The survey of
this demo is in US dollars; it is a file, `data/questionnaires/voice/food_pulse.json`.

Dial a number, and an AI interviewer asks you eight short questions about the cost of food, in
English or in French, in about three minutes. You talk as you would to a person: you can cut in,
change an earlier answer, or ask why a question is asked. A public page shows the call as it
happens, with each answer next to the words that support it.

It runs on [Twilio ConversationRelay](https://www.twilio.com/docs/voice/conversationrelay) and
Claude Opus 5.6, and was built for the Twilio Voice AI Hackathon.

**Call it: +1 619 304 1285** · **[Watch the calls live](https://banibe-ndara-voice.hf.space)**

### What it does

A survey is worth something only if every caller gets the same question and nobody makes up an
answer. So the work is split:

- **Claude leads the talk.** It understands free speech, corrections and side questions, and
  answers in its own words.
- **Claude never words a survey question.** The app reads each one aloud exactly as the
  questionnaire has it.
- **Claude never writes data.** It proposes an answer and quotes the caller. The server looks for
  the quote in the transcript and checks that the words can mean that value. "Me, my wife and
  three kids" is read back ("So five people?") and counts only after a yes.
- **The survey engine decides the rest**: the order, the skips, the bounds, and which questions a
  correction opens again.

| On the phone | What happens |
|---|---|
| "Sorry, five, with my mother", over the next question | the voice stops, the earlier answer is corrected, and the question comes back |
| "Why do you want to know that?" | the reason written in the questionnaire, then the question again |
| "I'd rather not say", or `#` | noted as "prefers not to answer", next question |
| "En français, s'il vous plaît", or `9` at the start | the survey goes on in French |
| The end of the survey | once five calls are in, you hear what the others said, then goodbye |
| Digits, or `*` | an answer by keypad, or the question once more |
| "Delete my answers" | the answers are erased and the call leaves the page |
| Nothing | "Are you still there?", then the choices by keypad, then goodbye |

If the model stops answering, the interview goes on with fixed rules and the keypad, and the model
is tried again a few turns later.

### Architecture

```text
caller --- phone network --- Twilio: speech to text, text to speech, end of turn
                               |  POST /voice/incoming   signed webhook, answered with TwiML
                               |  WSS  /voice/relay      signed handshake, JSON text, no audio
                               v
browser -- GET /  + SSE ---  one Python process: python -m ndara.voice
                               app.py         routes, calls in progress, owner actions
                               security.py    signatures, one-time tokens
                               limits.py      who may call, and what a day may cost
                               session.py     one loop per call: phases, floor, timers
                                 speech.py    what was said, and what the caller heard of it
                                 agent.py     Claude: streaming, history, prompt cache
                                 tools.py     the seven tools of the model
                                   interview.py  the only code that writes survey data
                                   evidence.py   did the caller say it?
                                   ndara/engine.py  the survey engine, on SQLite
                               events.py      live feed of the public page
```

- **Cut-ins.** Twilio reports the words played before the caller spoke. The app tells the model
  what was heard, and asks the question again in full if less than 80% of it was. A reply that is
  cancelled never enters the conversation.
- **Response time.** A plain answer ("yes", "about sixty dollars", "the supermarket") is
  recorded at once by strict rules, through the same checks (`NDARA_VOICE_FAST_PATH=exact`, as on
  this line). Anything that needs understanding goes to Claude. The app speaks the questions
  itself, so such a turn needs one short model call. The prompt is cached, and warmed up while the phone rings. The page shows the time of every turn,
  split between our server and the model, and says what our server cannot see.
- **Consent.** The voice says that it is an AI. Nothing counts before the consent text has been
  played to the end, and only a clear yes, or key 1, starts the survey.
- **Cost and abuse.** Webhook and socket are signed. There are limits per number and per day, and a
  daily budget. Refused calls are rejected unanswered, which costs nothing, except for a few short
  "all lines are busy".

The design, with the reason for each choice, is in [docs/voice_design.md](docs/voice_design.md).

### Try it without a phone

No key, no network, and nothing to install beyond Python 3.11:

```bash
python scripts/voice_simulate.py --demo           # watch a whole call
python scripts/voice_simulate.py --demo outage    # the model stops in the middle of the call
python scripts/voice_simulate.py                  # you type what the caller says
```

The session, the checks, the engine and the database are the real ones. Simple rules stand in for
Claude, so the replies are poorer than on a real call.

### Setup

1. **Packages.** On Windows, the second line starts with `.venv\Scripts\python`.

   ```bash
   python -m venv .venv
   .venv/bin/python -m pip install -r requirements-voice.txt
   ```

2. **A public https address** that leads to port 7860. For a first test, a tunnel to your own
   machine will do: `cloudflared tunnel --url http://localhost:7860` or `ngrok http 7860`.

3. **Settings.** Copy `.env.example` to `.env`, fill it in and export it: the commands are at the
   top of the file. The server reads the environment, not the file.

   | Variable | |
   |---|---|
   | `NDARA_PUBLIC_URL` | the https address, without a path |
   | `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | from the Twilio console; used to check that requests come from Twilio |
   | `NDARA_SALT` | a long random text, for the hash of the phone numbers |
   | `ANTHROPIC_API_KEY` | for a server, in the secrets of the host. Without any sign-in, calls run on rules and keypad |
   | `NDARA_ADMIN_TOKEN` | 16 random characters or more, for the owner commands below |
   | `NDARA_VOICE_PHONE_DISPLAY`, `NDARA_VOICE_CONTACT` | the number and the contact shown on the page |

   The first four variables are required to open the phone line. The other settings have a default,
   listed in section 19 of the design. On your own machine you can sign in instead of creating a key:

   ```bash
   ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
   ```

4. **Start.** The log gives the address of the webhook.

   ```bash
   .venv/bin/python -m ndara.voice
   ```

5. **Twilio.** In the console, accept the addendum for AI features, get a voice number, and set
   "A call comes in" to webhook, `https://YOUR-HOST/voice/incoming`, HTTP POST.

To deploy: `docker build -f Dockerfile.voice -t ndara-voice .`. Run a single instance: the calls in
progress and the limits are in memory.

Claude Opus 5.6 needs an organization with 30-day data retention. When its safety classifiers
decline a request, the API hands it to another Claude model (`fallbacks`).

### How to call

Open the page of the server: the number to dial is at the top, with the state of the line. Dial it
and wait for the end of the opening, a little over twenty seconds. Then say "yes" or press 1. Keep
the page open to watch your own call.

| When | Keys |
|---|---|
| Consent | `1` yes, `2` no, `9` other language, `*` repeat |
| A question with choices | the digit of the choice, `*` repeat, `#` prefer not to answer |
| A number | the digits, then `#` |
| The end | `1` change an answer, `2` finish |

With the default limits, a number can call 5 times an hour and 6 times a day, and three people can
be on the line at once.

### Once the call is over

The results quote a caller's own words only after a person has read them. The owner does this, and
can erase any call, from a terminal where `NDARA_PUBLIC_URL` and `NDARA_ADMIN_TOKEN` are set:

```bash
python scripts/voice_owner.py words              # open answers that nobody has read yet
python scripts/voice_owner.py show c_2222abcd    # let the results quote this call
python scripts/voice_owner.py erase c_2222abcd   # delete its answers, take it off the page
```

### Who sees what the caller says

- **Twilio** carries the call, with Deepgram to understand speech and ElevenLabs for the voice.
- **Anthropic** receives the text, even what is said before the caller agrees, and keeps requests
  for 30 days.
- **This server** never receives audio. Before a yes, it neither saves nor shows a word. After it,
  the words appear on the page, and the answers are saved with the words that support them. Phone
  numbers, e-mail addresses, street addresses and announced names are masked first.
- **The caller's number** is never stored. A keyed hash of it stays with the interview, and for 24
  hours in the call log, to limit repeated calls. "Delete my answers" removes it from the
  interview, and the log lets go of it by itself.

### Tests

```bash
.venv/bin/python -m unittest discover -s tests
```

933 tests, offline: Twilio and the model are fakes, driven by a simulated clock. One of them
plays forty random calls, with cut-ins, keys, noises, model failures and lost connections at any
moment, and checks that no call gets stuck and that nothing is written before consent. Without the
four packages, the tests of the server and of the SDK are skipped.

### What is not proven yet

- **The response time at the ear.** On the first real calls (31 December 2026) our server saw a
  median of 1.5 s before the voice came back when every answer went to the model, and 0.16 s with
  the fast path, on one call in French. These figures leave out the time Twilio takes to hear the
  end of a sentence and the path to the caller, and the fast path has not been timed in English on
  a real call.
- **The cost is an estimate**: the server put two full calls at 0.44 and 0.28 USD, model included.
- **The demo is not a representative sample.** People choose to call. These interviews are marked
  as tests and stay out of the estimates that NDARA publishes.
- **The masks do not find every name.** This is why a person reads the words before the results
  quote them.

### Changes made after 1 December 2026

NDARA existed before: its first commit is of 20 August 2026 and the last one before this work is of
24 September 2026. It had the survey engine, the coding of answers, the sampling, weighting and
error estimates, the quality audit, a web interview, a dashboard, and outgoing calls in which the
caller answers after a beep. It could not hold a conversation.

Everything below was made from 27 December 2026 on:

- **The live voice line**: `ndara/voice/`, `requirements-voice.txt`, `Dockerfile.voice`.
- **Its survey**: `data/questionnaires/voice/food_pulse.json`, in English and French.
- **Its public page**: `web/static/live.html`, `live.js`, `live.css`.
- **The survey engine** takes answers that are already coded, corrects an earlier answer and repairs
  the skips that depend on it, changes language, stops early, and erases an interview
  (`ndara/engine.py`, `questionnaire.py`, `storage.py`).
- **The masks** also cover numbers and e-mail addresses said in words, and street addresses
  (`ndara/corpus.py`).
- **The quality audit** no longer counts "don't know" as a contradiction (`ndara/audit.py`).
- **The earlier server** asks for the owner's token before it places or stops a real call, serves
  only its own files, and sends a content security policy (`web/server.py`, the dashboard).
- **Tests and tools**: `tests/test_voice_*.py`, `tests/test_server_access.py`, a call simulator, the
  owner commands, a second CI job.
- **This section**, the design document, and the MIT licence.

---

## License

MIT, see [LICENSE](LICENSE).
