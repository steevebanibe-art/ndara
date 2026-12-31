# NDARA live voice line: design

Written on 27 December 2026, before the code, and corrected since where the code or its tests proved it wrong. Branch: `twilio-conversation-relay`.

Anyone can call a phone number and take a short survey with an AI interviewer. The caller can cut in, answer in their own words, ask why a question is asked, or correct an earlier answer. The AI model leads the talk. The existing `InterviewEngine` keeps the order of the questions and checks every answer before it is written. Answers and response times appear live on a public page.

Sections 5 to 18 say how it behaves. Section 20 is the contract that developers code against. If the two disagree, section 20 wins; tell the others before you change it.

## 1. What must always be true

Each rule has at least one test (section 21).

1. Survey data is written by `InterviewEngine` only, and called from one place only: `InterviewDesk`. The model has no other way to reach the database.
2. No answer is recorded before the caller agrees. No agreement counts before the announcement and the consent text have been played.
3. Every recorded value is backed by words the caller has just said, or by keys they pressed. Words used for one answer are never used for another.
4. Survey questions are spoken exactly as they are written in the questionnaire. The model never words a question.
5. The conversation sent to the model only grows. Once a model reply has been added, nothing before it changes.
6. Once an answer is written, that turn can no longer be cancelled by an interruption.
7. No phone number, CallSid or token appears in an event, a log line or a request to the model.
8. Every call ends with a final disposition, even after a hang-up, a failure of the model or a lost connection.
9. If the model is down, the interview can still be finished with rules and the keypad.

## 2. Main choices

| Subject | Choice | Reason |
|---|---|---|
| Who speaks the questions | The server, from the questionnaire | Fixed wording is the project's method rule. It is also faster: the model does not generate the question. |
| Who understands the caller | The model, through seven tools | Free speech, corrections and side questions need it. |
| Who decides | The engine | Order, skip rules, codes and bounds stay in tested code. |
| Model calls per caller turn | One, sometimes two | This is the largest lever on response time. |
| What the caller really heard | Told to the model in a short app note | Earlier messages are never edited or cut. |
| Server | New ASGI app beside `web/server.py`, which shares no route with it | The old server has no WebSocket, and its call-placing routes must not be reachable from here. |
| State | In memory, one process | A few calls at a time. SQLite keeps the answers. |

## 3. Architecture

```text
 caller --- phone network --- Twilio Voice
                               |  speech to text, text to speech, end of turn
                               |
          POST /voice/incoming |   signed webhook, answered with TwiML
          WSS  /voice/relay    |   signed handshake, JSON text only, no audio
                               v
 browser --- GET / ------>  one ASGI process, one port (7860)
             SSE            +---------------------------------------------+
                            | app.py       routes, call registry          |
                            | security.py  signatures, one-time tokens    |
                            | limits.py    who may call, how much         |
                            | session.py   one per call: phases, floor    |
                            |   speech.py    what was said and heard      |
                            |   keypad.py    digits                       |
                            |   script.py    everything the app says      |
                            |   agent.py     history, Claude streaming    |
                            |   tools.py     tool call -> decision        |
                            |     interview.py  the only writer (desk)    |
                            |       evidence.py  did the caller say it?   |
                            |       ndara/engine.py -> ndara/storage.py   |
                            | latency.py, events.py -> live page          |
                            +---------------------------------------------+
```

Path of one answer: caller's words, session, agent, tool call, tool runner, desk, evidence check, engine, database, then the event for the live page. The event is published after the write, never before.

## 4. Files and work packages

One owner per file, so that packages can be built at the same time. WP0 comes first and is short: it holds everything that crosses a border between packages.

| Package | Files | Depends on |
|---|---|---|
| WP0 Contract | `ndara/voice/__init__.py`, `types.py`, `config.py`, `protocol.py`, `tests/voice_fakes.py`, `tests/test_voice_contract.py` | nothing |
| WP1 Engine | `ndara/engine.py`, `ndara/questionnaire.py`, `ndara/corpus.py` (one option), `ndara/storage.py` (one method), `ndara/audit.py` (two lines), `data/questionnaires/voice/food_pulse.json`, `tests/test_voice_engine.py` | nothing |
| WP2 Answers | `ndara/voice/evidence.py`, `quantities.py`, `interview.py`, `tools.py`, `script.py`, `results.py`, `tests/test_voice_answers.py` | WP0, WP1 |
| WP3 Edge | `ndara/voice/twiml.py`, `security.py`, `limits.py`, `app.py`, `__main__.py`, `requirements-voice.txt`, `Dockerfile.voice`, `.gitignore`, `.dockerignore`, `.env.example`, `.github/workflows/tests.yml`, `tests/test_voice_edge.py`, `tests/test_voice_app.py` | WP0. Connects the session last. |
| WP4 Agent | `ndara/voice/agent.py`, `prompts.py`, `tests/test_voice_agent.py` | WP0 |
| WP5 Session | `ndara/voice/session.py`, `speech.py`, `keypad.py`, `latency.py`, `tests/test_voice_session.py` | WP0, then WP2 and WP4 |
| WP6 Live page | `ndara/voice/events.py`, `web/static/live.html`, `live.js`, `live.css`, `tests/test_voice_events.py` | WP0 |
| WP7 Whole call | `tests/test_voice_call.py`, `scripts/voice_simulate.py` | all |
| WP8 Owner | `scripts/voice_owner.py`; in the earlier server, `web/server.py`, `web/static/dashboard.html`, `dashboard.js`, `tests/test_server_access.py` | WP3 |

Import rule: only `agent.py` (inside `AnthropicLLM`), `app.py` and `__main__.py` import third-party packages. Every other module uses the standard library, so its tests run in the current CI job, which installs nothing.

## 5. Server

**Libraries** (`requirements-voice.txt`): `anthropic>=2.24,<3`, `starlette>=1.11,<2`, `uvicorn>=0.58,<1`, `websockets>=17,<18`. The SDK brings `httpx2`, whose mock transport is used to test the real SDK. The tests of the server speak ASGI themselves and need no test client. The `twilio` package is not needed: the project already has `signature_valide`, and TwiML is a few lines of XML. All of them need Python 3.11 or later (Docker 3.12, local 3.13).

**Process.** `python -m ndara.voice` reads the environment once, prints the list of problems without any value, and starts uvicorn with one worker. More than one worker would break limits, sessions and the live feed. Engine calls touch SQLite, so they run in `asyncio.to_thread`. uvicorn options: host and port from `HOST` and `PORT`, `ws_max_size` 65536, `ws_ping_interval` 20, `ws_ping_timeout` 20, `timeout_graceful_shutdown` 20.

**Start-up.** Open the database, load the questionnaire, build the engine, close interviews left open by an earlier process, delete the call log lines older than 24 hours (then again every hour), rebuild the call counters, pre-warm the model cache.

| Route | Called by | Protection | Result |
|---|---|---|---|
| `POST /voice/incoming` | Twilio number webhook | signature, AccountSid, call limits | TwiML |
| `WS /voice/relay` | ConversationRelay | signature before accept, then one-time token | JSON frames |
| `POST /voice/ended` | `<Connect action>` | signature | empty TwiML (hang up), or a spoken apology if `SessionStatus` is `failed` |
| `GET /`, `GET /live` | browser | none | `live.html` |
| `GET /static/{name}` | browser | list: `live.js`, `live.css`, `style.css` | file |
| `GET /api/live/state` | browser | no personal data | JSON snapshot |
| `GET /api/live/stream` | browser | 50 readers at most, shared fairly (section 17.1) | server-sent events |
| `GET /api/owner/words` | the owner | token | the open answers that nobody has read yet |
| `POST /api/owner/calls/{ref}/show` | the owner | token | the results may quote this call; 409 while it is in progress |
| `POST /api/owner/calls/{ref}/erase` | the owner | token | its answers are deleted and it leaves the page. In progress: it leaves the page now (202) and its answers go when it ends |
| `GET /health` | host | none | `{"ok", "voice", "active_calls"}`, where `voice` is `ready`, `disabled` or `misconfigured` |

The token of the owner is `NDARA_ADMIN_TOKEN`, sent in the header `X-NDARA-Admin-Token` and compared in constant time: 401 when it is wrong, 403 when the server has none. `scripts/voice_owner.py` sends it.

Everything else is 404. No route of `web/server.py` is mounted or proxied here. If a required variable is missing, the live page still works and `/voice/*` answers 503. There is no unsigned mode.

**What `/voice/incoming` does.** Body of 64 KB at most; check signature; check `AccountSid`; hash the caller number at once and drop the clear value; ask `CallGate.admit`; choose the start language from the country prefix; issue a token bound to the CallSid; return the TwiML; start a cache pre-warm in the background.

**Docker.** `Dockerfile.voice`: `python:3.12-slim`, user 1000, copy `ndara/`, `data/questionnaires/`, `web/static/`, install the four packages, `EXPOSE 7860`, health check on `/health`, `CMD python -m ndara.voice`. A Hugging Face Space builds the file named `Dockerfile` at its root, so the voice line gets its own Space (`app_port: 7860`) where `Dockerfile.voice` is copied under that name. The current Space and `Dockerfile` stay as they are. Keys go in the Space secrets. The Space must be public. Its disk is emptied at each restart, so demo answers and daily counters start again from zero. Free hardware sleeps after about two days without a visit, so it needs a scheduled ping like the current one.

Only JSON text crosses this server; Twilio handles the audio. A small machine is enough, and a tunnel to a laptop works for the first tests.

## 6. TwiML

```xml
<Response>
  <Connect action="https://HOST/voice/ended" method="POST">
    <ConversationRelay url="wss://HOST/voice/relay" language="en-US"
        ttsProvider="ElevenLabs" voice="UgBBYS2sOqTuMpoF3BR0-v4-0.4_0.8"
        transcriptionProvider="Deepgram" speechModel="nova-3-general"
        turnDetection="true" turnMinSilence="300" speechTimeout="2000"
        partialPrompts="true" includeInPrompt="turn-state" partialPromptOnHangup="false"
        interruptible="any" reportInputDuringAgentSpeech="any" dtmfDetection="true"
        echoPromptFiltering="true" applicationReconnect="true"
        events="speaker-events tokens-played" hints="supermarket,open-air market">
      <Language code="en-US" ttsProvider="ElevenLabs" voice="UgBBYS2sOqTuMpoF3BR0-v4-0.4_0.8"
          transcriptionProvider="Deepgram" speechModel="nova-3-general"/>
      <Language code="fr-FR" ttsProvider="ElevenLabs" voice="a5n9pJUnAhX4fn7lx3uo-v4-0.4_0.8"
          transcriptionProvider="Deepgram" speechModel="nova-3-general"/>
      <Parameter name="token" value="ONE-TIME-TOKEN"/>
    </ConversationRelay>
  </Connect>
</Response>
```

| Setting | Why |
|---|---|
| no `welcomeGreeting` | The session sends the opening itself, so it can measure it, control interruption and keep the wording in the questionnaire. |
| `turnDetection` | Twilio waits when the caller pauses to think ("about... a hundred and twenty"). |
| `partialPrompts`, `turn-state` | Tells the app that the caller is talking. Partial text is a signal only: it is never stored, shown, or used as an answer. |
| `partialPromptOnHangup="false"` | A sentence cut by a hang-up is not an answer. |
| `reportInputDuringAgentSpeech="any"` | During a sentence that cannot be interrupted, input still reaches the app without stopping playback. A "stop" during the announcement is therefore heard. |
| `echoPromptFiltering` | Stops the agent from hearing itself on a loudspeaker. To watch: it drops words that match what the agent just said, and a caller often repeats a word of the question. `NDARA_VOICE_ECHO_FILTER=0` turns it off. |
| `applicationReconnect` | A short network cut does not end the call. |
| `ignoreBackchannel` | Off at the start, changed during the call (section 12.5). |
| `profanityFilter` left on (default) | The transcript is shown on a public page. |
| `intelligenceService` not set | It would store transcripts at Twilio. |

`hints` holds the option labels of the starting language. After a language switch, the `language` message carries the hints of the new language.

**A call that is not taken** gets `<Reject reason="busy"/>`: a busy tone, which is not billed. Only two reasons are said aloud, because they help the caller: all lines are busy, and the line has had its calls for today. An answered call is billed, so the same caller hears one of them three times an hour at most, and is rejected after that (`Admission.spoken`).

## 7. Questionnaire

New file `data/questionnaires/voice/food_pulse.json`, version 1.0, languages `en` and `fr`, country `US`, currency `USD`. The sub-folder keeps it out of the old server, which lists `data/questionnaires/*.json`.

Rules for this file:

- It must not define the `calibrage` prompt. On channel `phone` that prompt adds a practice turn.
- It must define every prompt that `Questionnaire.validate()` requires, plus `yes_label` and `no_label`. `thanks` promises no reward.
- Texts are written for the ear, with numbers in words and no "press 1". Key instructions are built by the app when they are needed.
- Every step has a short form (`text_court`) and a `why`.
- Option codes may not be `words`, `dont_know` or `refused` (reserved by the tools).
- One unit per numeric step, the same in both languages.
- Numeric steps may define `number_phrases`: usual answers that contain no number, such as "every day" for seven.
- `_finish` divides answered steps by all steps, skipped ones included. The longest skip path must still answer 80 % of the steps, otherwise a full call is marked partial. Here it is 7 out of 8.

| Prompt | English text |
|---|---|
| `announce` | Hello, this is Ndara. I'm an A.I. interviewer, not a person. |
| `consent_survey` | I have eight short questions about the cost of food, about three minutes. Your words appear live on our public demo page, never your phone number. You can skip a question or stop at any time. Do you agree to take part? |

| # | Step, type | Question | Why (spoken when asked) |
|---|---|---|---|
| 1 | `household_size` numeric 1 to 20, plausible 1 to 12; "just me" = 1 | How many people live in your household, counting yourself? | A food budget only makes sense next to the number of people it feeds. |
| 2 | `main_shop` choice: `supermarket`, `market`, `small_shop`, `other` | Where do you buy most of your food: a supermarket, an open-air market, a small neighborhood shop, or somewhere else? | Prices move differently in big stores and small shops, so we compare them. |
| 3 | `food_spend_week` numeric 0 to 3000, plausible 10 to 800; "nothing" = 0 | About how much did your household spend on food in the last seven days, in whole dollars? | It lets us work out the cost of food per person. |
| 4 | `price_change` choice: `more`, `same`, `less` | Compared with three months ago, are you paying more for the same food, about the same, or less? | What you pay today tells us sooner than published figures. |
| 5 | `ate_less` yes/no | In the last thirty days, did anyone in your household eat less, or skip a meal, because food cost too much? | It is the most direct sign that prices have become a problem. You can skip it. |
| 6 | `cut_first` choice: `meat_fish`, `fruit_veg`, `staples`, `other`; asked if `ate_less` is `yes` | What did you cut down on first: meat or fish, fruit and vegetables, basics such as bread or rice, or something else? | What people give up first tells us which foods need attention. |
| 7 | `veg_days` numeric 0 to 7; "every day" = 7, "never" = 0 | On how many of the last seven days did you eat fruit or vegetables? | It shows whether the quality of meals holds, not only the quantity. |
| 8 | `hardest_food` open | Last one: which food has become the hardest for you to afford? | Your own words can point to something our list missed. |

Consistency check: if `cut_first` is `fruit_veg`, then `veg_days` is 6 at most (type `implies`, already supported). The owner of WP1 writes the French texts in natural French and the project owner proofreads them.

## 8. What the engine gains

All changes are additions, except one rule of `audit.py` (below). Existing calls, texts and dispositions do not change, and the existing 152 tests must pass as they are: only the phone numbers written in `tests/test_core.py` were replaced, by invented ones. New methods never call the coder.

| Addition | Behaviour |
|---|---|
| `InterviewEngine(..., offer_corpus=True)` | With `False`, the recording consent is never asked: `consent_corpus` stays `pending`, `meta["corpus_offered"]` is `False`, and the corpus step in `submit` is skipped. The voice line receives no audio, so there is nothing to give. "Never asked" is not "refused". |
| `start(..., trial=False, reference="")` | With `trial`, marks a test call the way `web/server.py` does today (`meta["essai"]`, flag `essai`), which keeps it out of published statistics. `reference` is the public name of the call (`meta["reference"]`), by which the owner finds it later. |
| `mark_announced(id)` | Records once that the announcement was heard. A second call changes nothing. Do not use `submit(id)` for this: its second call is read as an answer. |
| `current(id)` | What must be asked now. Writes nothing. |
| `record_consent(...)` | Same effects and same log kinds as today. Granting needs `announced_at`; refusing does not. Method, time and redacted words go to `meta["consent"]`, where `erase` can remove them; the log gets the method only. |
| `submit_coded(...)` | Records an answer that is already coded. Checks state, order, code, bounds. Appends one `Turn`, moves the cursor, returns the next prompt. |
| `submit_unclear(...)` | Same rule as today's unclear answer: repeat until `max_relances`, then record the non-response and move on. |
| `correct(...)` | Changes an earlier answer and repairs the skip pattern (below). |
| `set_language(...)` | Changes `Interview.language`, keeps the list in `meta["languages"]`. While consent is pending it also clears `announced_at`: the text must be heard again in the new language. |
| `close(id, reason)` | Ends early. Before consent: `breakoff`. After consent: the same ratio rule as `_finish`. No effect if already ended. Keeps the reason in `meta["close_reason"]`. |
| `erase(id)` | The caller asks to delete everything: every turn loses its text, code and value; `respondent_hash`, the consent words and the withdrawal code are emptied; `consent_survey` becomes `withdrawn`, disposition `refusal`. |
| `answers(id)`, `why(step, lang)` | Reads. |
| `Step.why`, `Step.number_phrases` | Optional keys in the JSON. Old files stay valid. |
| `redact_text(text, spoken_answer=False)` | With `True`, "c'est" no longer announces a name. Today "c'est le riz" becomes "c'est [NOM]", which would wipe French answers. It also hides what speech recognition writes out: phone numbers in words or digit by digit, "john dot smith at gmail dot com", street addresses, and more ways of giving a first and a last name ("I'm", "call me", "speaking"). No pattern finds every name: this is why the owner reads an answer before the results quote it. The new engine methods and the live feed pass `True`; existing calls keep their behaviour. |
| `Store.forget_events(kinds, before)` | Deletes the log lines of these kinds written before a date. |

**Correction, step by step.**

1. Allowed while the interview is in progress, complete or partial. The step must already have an answer, and the new value must differ.
2. The old turn is saved again with `code=None`, `value_num=None` and the flags `superseded` and `was:<old>`. Its text stays. `_codes`, `_finish` and `build_records` already ignore a turn without a code.
3. A new turn is added with the new value and the flag `correction`.
4. Dependent steps are checked again, in order, until nothing changes. A step that no longer applies: its answer is superseded and a `__skipped__` turn is added (`dropped`). A step that now applies but was skipped: its `__skipped__` turn is superseded (`reopened`). When the condition of a skipped step must itself be asked again, that step is decided when it is reached.
5. The cursor goes back to the first reopened step. `_current_step` must learn to pass over steps that already have a valid answer. For today's flows this changes nothing, because the cursor is always past answered steps.
6. If the interview was already finished and a step is reopened, it goes back to `in_progress` with `ended_at=None`, and `_finish` runs again later.

`_record_skip` returns early when the step has a turn that is not superseded, so `correct` writes the skip turns itself. In `audit.item_report`, add `None` to the codes that are left out; no existing turn has it. In `audit._check_holds`, "don't know" and a refusal cannot break a `max` or `min` rule: they were counted as contradictions. The quality score of a past interview can rise for this reason.

**Refusal codes** raised as `AnswerRejected`: `closed`, `not_announced`, `already_consented`, `no_consent`, `unknown_step`, `not_current`, `unknown_code`, `need_number`, `out_of_range`, `need_text`, `not_answered`, `unchanged`, `unknown_language`.

Stored as today: choices keep the option code, numbers use `__num__` with `value_num`, open answers use `__verbatim__`, and `__dk__` and `__ref__` mark don't know and refused. A number outside `plausible` gets the existing flag `hors_plage_plausible`. `confidence` is 1.0 for keys and `None` for the model, which gives no measured confidence.

## 9. Evidence: did the caller say it?

The model proposes; the server checks the proposal against the transcript before the engine sees it. The model never supplies the stored text.

**The window.** The session keeps the final transcripts heard since the open question was first asked. A new question starts an empty window, so words said before a question can never answer it. The window survives a repeat, an explanation or a side reply about the same question. After a correction the open question is often still the same: the words quoted for the correction are taken out of the window and the rest stays. The correction itself is judged on the sentences that hold its quote, because the others may be about another question.

| Check | Refusal code | What happens next |
|---|---|---|
| The caller has spoken since the question was asked | `nothing_heard` | model asks again |
| The `heard` quote is in the window (lower case, no punctuation, 80 % of the words in order) | `quote_not_found` | model asks again |
| At least half of the question was played (not for corrections) | `question_not_heard` | app finishes the question, no model call |
| Number: the value is one of the numbers that the words can mean, or one of the step's `number_phrases` | `number_not_heard` | model says the number back and asks |
| Number: the last number heard is not a choice ("three or four", "between 50 and 60") | `alternatives` | model asks which one |
| Choice: the words do not point to another option (one label only, no negation), and do not rule out the proposed one ("not the supermarket") | `conflict` | model asks which one |
| Choice: the words name the proposed option, by one of its labels | `not_named` | app says it back, without the model: "So I'll note: supermarket. Is that right?" A yes/no question is asked again with its choices |
| Consent: quote found, and more than "hello" or "um". For a yes: a word that clearly says yes ("yes", "sure", "go ahead"), no negation, not a question, and nothing after it that takes it back or puts it off ("actually, no", "I'd have to ask my wife"). For a no: the quote is not a plain yes | `consent_unclear` | app asks again for a plain yes or no |

**Said back and confirmed.** "Me, my wife and three kids" is five, but nobody said "five". Either the model asks first ("So five people, counting you?"), or its first proposal is refused with `number_not_heard` and it asks then. The desk remembers both: the value that was refused, and the last question of the model when it holds a value. If the model then proposes that value and the words said since agree, it is accepted with the flag `read_back`. They agree unless they hold a no, a question or another value; the last sentence that says one or the other decides, and "um" says nothing. A choice of numbers (`alternatives`) and a `conflict` end in the same way.

**A choice the caller did not name.** "I go to Walmart" is a supermarket, and Walmart is one of its labels. "Wherever it's cheap" is nothing we know: the model may be right, wrong, or fooled. The code cannot tell, so the caller does. The app says the option back in one fixed sentence and waits; a plain yes records it by rules, with the flags `interpreted` and `read_back`. Anything else goes to the model.

**Numbers** use a new parser, because `parse_numbers` drops punctuation ("$120.50" becomes 12050) and knows number words in French only. `spoken_numbers` returns every value that the words can mean, in digits or words, for both languages.

| Heard | Values |
|---|---|
| about a hundred and twenty bucks | 120 |
| $1,250.50 | 1250.5 |
| two fifty | 250, 2.5, 2, 50 |
| a couple of hundred | 200 |
| half a dozen | 6 |
| three or four | 3, 4, marked as a choice |
| une vingtaine | 20 |
| quatre-vingt-dix | 90 |
| a hundred twenty dollars and fifty cents | 120, 120.5 |
| not four, five | 5 |

`dont_know` and `refused` need the quote only.

Flags stored on the turn: `interpreted` (a choice coded from words that contain none of its labels, and confirmed by the caller), `read_back`, `approximate`, `barge_in` (some of the words kept with the answer were said over the voice), `question_cut` (less than 95 % of the question was played), `correction`.

## 10. Tools

### 10.1 Definitions

A constant tuple in `tools.py`: same tools, same order, same bytes on every request, so that the prompt cache works. Each has `eager_input_streaming: true`, is not `strict`, and has `additionalProperties: false`. Data fields come first and `say` last.

| Tool | Input | When the model uses it |
|---|---|---|
| `record_consent` | `decision`: `yes` or `no`; `heard`; `say`? | The caller answered the consent question in unusual words. |
| `record_answer` | `step_id`; `answer`; `heard`; `say`? | The caller answered the open question. |
| `correct_answer` | `step_id`; `answer`; `heard`; `say`? | The caller changes an answer already given. |
| `repeat_question` | `form`: `full` or `choices` | The caller did not hear, or wants the choices. |
| `explain_question` | `step_id` | The caller asks why. |
| `switch_language` | `language`: `en` or `fr` | The caller asks for the other language. |
| `end_interview` | `reason`: `stop` or `erase`; `heard` | The caller wants to stop, or wants their answers deleted. |

`answer` is one string: an option code, a number in digits, `dont_know`, `refused`, or `words` for an open question (the app stores the caller's own words). `heard` is the caller's exact words that support the call, as short as possible.

`say` is an optional acknowledgement of 12 words at most, with no question in it. The model uses it when the moment calls for one: a hard answer, a correction, a joke. Otherwise it leaves it out and the app picks a fixed one. Every token of the input makes the caller wait.

### 10.2 From tool to engine

| Tool | Desk | Engine | Spoken after success |
|---|---|---|---|
| `record_consent` | `record_consent` | `record_consent` | yes: `say`, first question. no: `refusal_ack`, end |
| `record_answer` | `answer` | `submit_coded` | `say`, next question. After the last one: `say`, "Would you like to change any answer?" |
| `correct_answer` | `correct` | `correct` | `say`, question to ask now |
| `repeat_question` | `question` | `current` | question in full, or the list of choices |
| `explain_question` | `why` | `why` | approved reason, short question |
| `switch_language` | `set_language` | `set_language` | phrase in the new language, question in full |
| `end_interview` | `close` or `erase` | `close` or `erase` | goodbye, end |

No tool takes free text for storage. A tool call that arrives in the wrong phase (an answer before consent, for example) is refused by the engine, not by the prompt.

### 10.3 Results

The `tool_result` is one or two plain sentences: what was recorded, and what the app said next. Example: `Recorded: household_size = 4. The app then asked main_shop.`

| Case | Result to the model | Second model call |
|---|---|---|
| Accepted | as above | no |
| Correction accepted, and the rest of the window may answer the open question ("Five, sorry. And at the supermarket.") | what was corrected, and which question is still open | yes, instead of asking the question again |
| `unchanged`, `question_not_heard`, `not_announced`, `consent_unclear` | what the app said instead | no |
| `not_named` | what the app read back, and that a plain yes records it | no |
| Any other refusal | `is_error`, one sentence with the reason and the allowed values | yes |
| Input that fails `check_input` | `is_error` with the field to fix | yes |

At most two model calls per caller turn. If a third would be needed, the app says it did not understand, gives the keypad menu, and records one unclear turn.

The app checks `say` before speaking it: 12 words at most, no question mark, and no number other than the recorded one. If it fails, or if the model had already spoken in this reply, a fixed acknowledgement or nothing is used.

## 11. The agent

### 11.1 Request

`AnthropicLLM` is the only code that touches the SDK. It uses `client.beta.messages.stream` from `anthropic.AsyncAnthropic`, never raw HTTP.

| Parameter | Value |
|---|---|
| `model` | `NDARA_VOICE_MODEL`, default `claude-opus-5-6` |
| `thinking` | not sent. It cannot be turned off on this model. |
| `output_config` | `{"effort": "low"}`, the same on every request, pre-warm included |
| `max_tokens` | 1500. It covers thinking and reply. |
| `system` | blocks from `prompts.system_blocks`, `cache_control` on the last one |
| `cache_control` | `{"type": "ephemeral"}` at the top level, for the conversation. Not on the pre-warm. |
| `tools`, `tool_choice` | `TOOLS`; `auto` with `disable_parallel_tool_use: true`. Forced tool choice is rejected by this model. |
| `betas`, `fallbacks` | `["server-side-fallback-2026-07-01"]`, `"default"`, on every request |
| client | `max_retries=0`, connect timeout 3 s: retries are ours (section 11.5). Connections are kept open for 300 s. The SDK closes them after 5 s, less than most callers take to listen and answer, so nearly every turn would pay for a new TCP and TLS handshake. |

Not used: `temperature` and similar, `thread`, `strict`, prefill.

**System prompt.** Stable text, both languages, nothing about the present call: no date, no language, no reference. It says: who the interviewer is and how to speak on a phone (one or two short sentences, numbers in words, no lists, symbols or brackets); that the app speaks every survey question and that the model never words, shortens or announces one; which tool fits which situation; that anything else gets a short spoken reply; neutrality (never suggest an answer, never judge one, never say what others answered); never claim that something is recorded unless a result says so; never ask for a name or an address; what to say in an emergency. Then the full questionnaire: ids, types, codes, labels, bounds, reasons. It never asks the model to describe its reasoning, which can trigger a refusal.

**Pre-warm.** A non-streamed request with `max_tokens=0`, the same model, tools, system, effort and betas, and a placeholder user message. Sent at start-up and at each incoming call, unless the cache was used in the last four minutes. A failure is logged and ignored.

### 11.2 Spoken replies

Two kinds of model output:

- **A tool call.** The server speaks (section 10.2).
- **Plain text.** It is streamed to Twilio as it arrives: a side answer, or a check such as "Did you say fifteen or fifty?". If the finished text ends with a question mark, the app waits for the caller. Otherwise the app adds what is still open: the question in its short form, the consent question, or "Anything else to change?" in the wrap-up. The model therefore never has to repeat a survey question. Text longer than 420 characters is stopped at the end of a sentence, and the model is told.

`SpeechCleaner` removes markdown signs, brackets (ElevenLabs v4 reads `[...]` as acting directions), emojis and links from the stream. It does not trim spaces.

### 11.3 History

`committed` is a list that only grows. It is empty or ends with a model message. The turn being prepared lives outside it:

- `open turn`: one user message. First the result of the last tool call, if any, then each thing the caller said, one text block each, in their exact words.
- `facts`: what the app did or saw since the last model reply. Sent as one `role: "system"` message directly after the user message.

```text
committed   user       "there are four of us"
            system     This app received the following while you were working.
                       The caller agreed to take part. The app asked household_size.
            assistant  record_answer(household_size, "4", heard "four of us")
open turn   user       result: Recorded household_size = 4. The app then asked main_shop.
                       "sorry, five, I forgot the baby"
facts       system     This app received the following while you were working.
                       The caller cut in. They had heard: "Where do you buy".
```

A request is `committed`, the open turn, then the facts. When the reply is complete and still wanted, the session calls `commit`, and the three parts are added in one go. If the request is cancelled or fails, nothing is added. The next words join the same open turn and the facts are written again.

Rules:

- Model content goes back exactly as it came, thinking blocks included.
- Exception after a server-side fallback in the middle of a reply: keep the `fallback` blocks and the text; leave out `tool_use`, `thinking`, `redacted_thinking` and `connector_text` blocks that come before the last `fallback` block, and send no result for them; keep everything after it.
- If a message holds several tool calls, run the first and answer the others with `is_error`, "one tool at a time".
- The first line of the facts is the sentence Anthropic documents for this model. Without it the model may ignore the message.
- Facts are statements, not orders. They never contain the caller's words, nor the model's, which may repeat them: a system message must not carry what a caller dictates. After a cut they quote the fixed texts of the app only; the model's own words are counted ("the first 6 words of your last reply"). They are sent only when there is something to say.
- A reply that was cut while it was still arriving goes into the history as a reply made of the words that were heard, and nothing else (`commit_heard`). If nothing was heard, a fact says that it was dropped.
- Answers taken by rules or keys reach the model as facts ("Recorded by keypad: main_shop = market").
- No request is sent without new words from the caller or a tool result that needs an answer.

### 11.4 End of a reply

| `stop_reason` | Action |
|---|---|
| `tool_use` | commit, run the tool |
| `end_turn` | commit, close the speech |
| `refusal` | the fallback model has already been tried where the API allows it. Do not commit. Take the caller's last words out of the open turn (they were never committed) and add the fact that they could not be processed. Say "Let's get back to the survey" and ask again. |
| `max_tokens`, or anything else | do not commit, treat as a failure |

Always read `stop_reason` before the content. Run a tool only when it is `tool_use`. If the SDK cannot read the JSON of a tool call it raises an error; catch that error only, never the API errors with it, and treat the reply as incomplete.

### 11.5 When the model fails

| Situation | Action |
|---|---|
| Connection lost or tool JSON unreadable, nothing spoken yet | one immediate retry |
| No event at all for 6 s, no complete reply after 10 s, second loss, 429, 5xx, 529 | the app handles this turn: `plain_answer` if the words are clear, otherwise a short apology, the question and the keypad menu |
| Lost after speech has started | close the speech, tell the model next time what was heard, ask again |
| Two failed turns in a row | rules and keypad for the next three turns, then the model is asked again; event `call.mode` each time it changes |

The first limit is about signs of life. While the model thinks, the API sends an empty event about once a second, and each one resets it: slow is not lost. The second is about the caller, who does not wait for ever: nothing resets it, and it includes the retry.

If nothing has been spoken 1.8 s after the caller's last words, the app says "One moment.", once in the turn. Neither a second request nor a noise gives the model more time. This filler is not counted as a response.

## 12. The call

### 12.1 Phases

| Phase | Begins | Ends |
|---|---|---|
| `opening` | socket accepted | valid `setup`, 5 s at most. This part is in `app.py`, which then creates the session |
| `consent` | the announcement is sent | yes: `interview`. No: `closing` |
| `interview` | first question | no question left: `wrap_up` |
| `wrap_up` | "That was the last question. Would you like to change any answer?" | no, "that's all", or 5 s of silence: `closing`. A correction that reopens a question: back to `interview` |
| `closing` | the interview is closed in the database, then the goodbye is spoken. Input is ignored, except a first request to delete the answers | playback done: `end` is sent |
| `closed` | socket gone | |

### 12.2 One mailbox

Each call has one mailbox and one loop that reads it. The socket reader, the model task and the timers only post to it. Only the loop changes the phase, the floor, the history or the ledger, so there are no races. Each model task carries a turn number; the loop drops anything from an older turn. A finished reply that arrives after its turn was cancelled is dropped, never committed.

### 12.3 Who has the floor

| Event | `listening` | `thinking` (request sent, nothing said) | `speaking` |
|---|---|---|---|
| partial words | stop the silence timer | hold: nothing is spoken, committed or run until the final words, 2.5 s at most | nothing, `interrupt` will follow |
| final words | new turn: rules first (stop, consent, plain answers if enabled), then the model | case C | if the text could be cut and no `interrupt` came, playback was over: count it as heard in full, then as `listening`. During the opening: section 13 |
| `interrupt` | note what was heard | note what was heard | case A, B or B2 |
| key | section 14 | case C2 | estimate what was heard, cancel if streaming, then section 14 |
| first speech from the model | dropped | send it: `speaking` | send it |
| reply complete | dropped | commit, then tool or text | same |
| playback over | | | `listening`, start the silence timer |

### 12.4 Interruptions

`interrupt` gives the words played before the cut, but only when the caller speaks. After a key press the app estimates.

| Case | Situation | What the app does | What the model learns |
|---|---|---|---|
| A | The caller cuts in on app speech (acknowledgement, question) | note what was heard | "The caller cut in. They had heard: ..." |
| B | The caller cuts in while the model's text is still arriving | cancel the request; keep the words that were heard as a reply of their own (section 11.3) | that the rest was dropped |
| B2 | The text was complete, but playback is cut | the reply is already committed and stays unchanged | how many of its words were heard |
| B3 | The first words of a reply were sent, the caller goes on, and Twilio reports no cut | those words are still going to be played, before what comes next: same as B, with all of them | that the rest was dropped |
| C | The caller goes on talking while the model thinks | cancel, commit nothing, add the words, ask again | nothing special: it sees both utterances |
| C2 | A key is pressed while the model thinks | cancel, the engine handles the key | which key answer was recorded, and what was asked next |
| D | The caller speaks just after an answer was written | nothing is undone; the words open the next turn | the tool result, then the words |

Case A from start to end:

```text
app      "Thank you. Where do you buy most of your food: a supermarket, ..."
caller   "sorry, five, I forgot the baby"
Twilio   interrupt   utteranceUntilInterrupt "Thank you. Where do you buy"
Twilio   prompt      "sorry, five, I forgot the baby", last: true
app      request     committed + [last result, caller's words] + [what they had heard]
model    correct_answer(household_size, "5", heard "sorry, five", say "Five people, noted.")
engine   household_size 4 -> 5, main_shop still open
app      "Five people, noted. Where do you buy most of your food: a supermarket, ..."
```

A cut with no words after it (a cough): wait 2.5 s, then ask the question again if less than 80 % of it was played. When a question is asked again after a cut, it is spoken in full if less than 80 % was heard, otherwise in its short form.

Some reports are not what they seem:

- An `interrupt` within 1 s of a key tells nothing new: the key had stopped the voice already.
- An `interrupt` in the first second of a sentence, with words that are not in it, is about the sentence before.
- An empty `utteranceUntilInterrupt` with a `durationUntilInterruptMs` of 1 s or more: something was played, so the app estimates how much.
- After a reconnection, Twilio replays what it kept. An `interrupt` or partial words that no complete sentence follows do not replace an answer: the app asks its question again.

### 12.5 "Mm-hmm"

Twilio can ignore "yeah", "uh-huh" and "okay" while the agent speaks (`ignoreBackchannel`). That is right for most questions, and wrong for a yes/no question, where a "yeah" that comes a little early is the answer. The setting is therefore off during consent and yes/no questions, and on for the others. The session changes it with a `config` message sent just before the question. If "okay" or "mm-hmm" still reaches the app, the session ignores it while another kind of question is playing, or when it has just cut one. Once the question is over, the same words are for us: they go to the model like any others.

### 12.6 What was heard

`SpeechLedger` records each segment sent: kind, text, step, time. On `interrupt`, it finds `utteranceUntilInterrupt` in the text sent since the floor was taken (lower case, no punctuation, longest common beginning). Without that field it estimates from the time elapsed and the pace of the voice. It answers three questions: what the caller heard, how much of the current question was played, and when playback should end. Twilio's `info` messages can replace the estimate. Nothing depends on them, because the documentation does not describe their content, and a late one could be about the speech before. `tokensPlayed` is believed when its words are the end of the speech in progress; `agentSpeaking` off, when at most 3 s should be left (1 s for the consent text and the goodbye); neither of them before half of the estimated time.

**Pace of the voice.** One setting per language, `NDARA_VOICE_PACE_EN` and `NDARA_VOICE_PACE_FR`, in characters per second. The default, 14, is an assumption. When a call ends, the log gives the pace measured between `agentSpeaking` on and off. Until it is set, a voice faster than 14 finishes before the estimate says so. For this case, `agentSpeaking` off is also believed when 30 % of the text or less is left by the estimate, provided that the voice does not start again within 0.6 s.

### 12.7 Sending speech

`Speaker` is the only code that sends `text` messages. A talk cycle has one language and one set of flags, and ends with exactly one `last: true`. After an interruption it closes the cycle with an empty token.

| Speech | `interruptible` | `preemptible` (the next message replaces it) |
|---|---|---|
| announcement, other-language hint | no | no |
| consent text, sent as a single token | no | yes |
| the last fixed text of a turn: question, acknowledgement, notice | yes | yes, so that the next answer never waits for the end of an old text |
| an acknowledgement just before the goodbye | yes | no: the goodbye would cut it off |
| the model's words, and the fixed texts that follow them in the same cycle | yes | no |
| a text with more to come in the same turn, such as "One moment." | yes | no |
| goodbye | no | no |

## 13. Consent

1. The opening is three cycles: `announce`, then one sentence in the other language ("Pour le français, tapez neuf." or "For English, press nine."), then `consent_survey`. The caller cannot cut them. Nothing else is sent before the caller reacts or the silence timer fires, because the next message would replace the consent text.
2. A yes said or pressed before the end is not counted. The project's rule is that a consent given in the middle of a sentence is not a consent. When the text is over, with a margin of 1.5 s, the app says: "Thank you. Now that you have heard everything: do you agree to take part?" This also sounds right if the app's estimate was late.
3. By the app's estimate, a yes counts when at most one second of the text is left: that last second is the end of the question itself, and people often answer on the last word. It also counts when Twilio had reported before it that the voice was off, near the end, and the voice did not start again (section 12.6). Without that report, a yes said right after a voice faster than the setting is asked for again: this is why the pace must be measured on the first call.
4. A no, a request to stop or key 2 is honoured at any moment. The refusal is recorded and `refusal_ack` replaces the consent text at once.
5. Key 9, or asking for the other language, restarts the opening in that language. It must be heard in full again. The sentence in progress is played to its end first, except the consent text, which is replaced. After a lost connection the opening starts again too, and a yes said before does not count.
6. A plain yes or no is read by rules ("yes", "sure", "go ahead", "no thanks"). Anything else goes to the model, which may answer a question ("Who are you?") or propose `record_consent`. The app then checks the words: a yes needs a word that clearly says yes (section 9).
7. Silence or an unclear answer: "You can say yes or no, or press one for yes, two for no." After three of these: polite end, `breakoff`.
8. Nothing the caller says before agreeing is stored or shown. It does reach the model, unless a simple rule handles it: "Who are you?" needs an answer. So the page says that Anthropic receives it, and the goodbye after a refusal says "We did not save or show your words", nothing more. The words of the agreement itself are kept with the interview as proof.
9. A caller can say "delete my answers" at any time: `erase`, and the call disappears from the live page.

Consent to share recordings is not offered on this line: it never receives audio.

## 14. Keypad

Keys go to the engine without the model. The model learns the result in the facts of its next turn.

| Situation | Keys |
|---|---|
| Consent | 1 yes, 2 no, 9 other language, `*` repeat |
| Choice or yes/no | the option's digit, at once; `*` repeat; `#` prefer not to answer |
| Number | digits, then `#`, or a pause of 2.5 s, or the longest possible length reached (one digit when the maximum is 7). `*` clears; with nothing typed, repeat. `#` alone: prefer not to answer |
| Open question | `#` prefer not to answer; other keys: "Please say your answer." |
| Wrap-up | 1 change an answer, 2 finish |

The keypad always works. It is offered aloud ("For a supermarket, press one...") after two failures on a question, or on request. A digit that matches nothing, or a number out of bounds, counts as one unclear turn and the app says the allowed values. Digits go through `submit_coded`, not `submit`, because `submit` accepts a typed number without checking its bounds and fails on `*` and `#`. "Prefer not to answer" is stored as `__ref__`, method `dtmf`.

Someone may type a number of their own. Before the agreement, the page shows only the keys that mean something there: 1, 2 and 9. Later, a key that is not accepted is shown without its digits.

## 15. Silence, time limit, endings

Twilio sends nothing when the caller stays silent, so the app runs the timer. It starts when playback ends and stops at the first partial words or key.

| Event | Action |
|---|---|
| 7 s of silence | "Are you still there?" and the short question; one unclear turn with the flag `silence` |
| "yes" or "I'm here" to that question | presence, not an answer: "Good, thank you" and the short question, at once and without the model. Before a yes/no question the app says "Sorry, I didn't hear you" instead, so that a yes can only be an answer |
| a second time in a row | the question with the keypad menu |
| a third time in a row | goodbye, `close("silence")` |
| four caller turns without progress on one question | the question with the keypad menu; the next failure counts as unclear |
| 45 s before the limit | "Less than a minute left" with the next question; the model is told; the wrap-up is skipped |
| time limit (default 420 s) | "We are out of time", `close("max_duration")` |
| still open 60 s after the limit | hard stop: `end` is sent and the call is closed, whatever it is doing |
| hang-up | socket closed with code 1000, or `/voice/ended` with `completed`: `close("hangup")` |
| connection lost | the session waits 15 s. A new socket whose `setup` says `reconnect`, with the same sessionId and CallSid, takes over. Twilio replays what the caller did meanwhile; if nothing comes within 1 s, the question is asked again. After 15 s: `close("error")` |
| `error` message from Twilio | logged with its code, and the call goes on. If the error ends the session, Twilio calls `/voice/ended` with `failed`: `close("error")` |
| server stopping | no new call, short apology on open calls, `close("restart")` |

At the consent step silence follows section 13 and no turn is written. The interview is closed in the database before the goodbye is spoken, so a hang-up during the goodbye loses nothing. During the goodbye, "delete my answers" is heard once: a new goodbye for each repeat would keep the call open, and paid for, as long as the caller likes. `end` cuts whatever is still being said, so it is sent late: after the estimated length of the goodbye plus 35 % and 1.5 s, or 1 s after Twilio reports the end of the voice. If the app closed the socket instead, Twilio would report a failure. At start-up, voice interviews still `in_progress` from an earlier process are closed with reason `restart`.

## 16. Latency

Time is measured on the server, for every caller turn.

| Point | Moment |
|---|---|
| `input` | final words received, or last key |
| `request` | request sent to the model |
| `first_output` | first text or tool call from the model |
| `first_speech` | first meaningful text sent to Twilio. A filler does not count. |
| `agent_speaking` | Twilio reports that playback started, if it does |

**Response time** is `input` to `first_speech`. Target: a median of 1,100 ms or less. Words said over the consent text have no response time when the app lets the text end first: the wait is chosen. The page shows the last turn, split into its parts, and the median and 95th percentile of the last 200 turns, for each path: model, rules, keypad. It also shows how many turns used a filler, a second model call or a fallback model, and the share of input tokens read from the cache.

The page must say what is missing. The server cannot see how long Twilio took to decide that the caller had finished, nor the start of the voice. Twilio's published targets are 885 ms for the platform turn gap (1,100 ms at most) and 1,115 ms from mouth to ear. The page shows them as a reference, not as our result.

No figure is known yet for this model on this task. The first live calls will give one. Levers, in order: cached prompt and pre-warm; low effort; short tool inputs; questions spoken by the app; `turnMinSilence`; then the fast path. A later lever, only if the figures call for it: start the request on Twilio's early end-of-turn event (`last: false`) and drop it if the final words differ.

**Fast path** (`NDARA_VOICE_FAST_PATH`). With `exact`, an utterance that is only an option label, a plain yes or no, or a plain number is recorded by rules, without the model, through the same desk and the same checks. The default is `off`, because the request is that the model leads the conversation. If the median exceeds 1,100 ms, turn it on: most answers in a survey are of this kind.

`duration_ms` in the database runs from the question being sent to the final words. Each turn's figures are also stored with `store.log("voice_latency", ...)`.

## 17. Live page and event feed

### 17.1 Feed

`GET /api/live/stream?since=<seq>`, `text/event-stream`. Each event has `id` (the sequence number), `event` (the type) and `data`:

```json
{"v": 1, "seq": 412, "ts": "2027-01-08T10:15:04.120Z", "call": "c_7h2k9q4m", "type": "answer.recorded", "data": {}}
```

A comment line is sent every 15 s to keep the connection open. After a cut the browser sends `Last-Event-ID`. If that event has left the buffer (2,000 events), or if a reader is too slow, the server sends `resync` and the page loads `/api/live/state` again. `call` is a random reference made for the page. It is `null` for `limits` and `results`.

| Type | `data` | Sent by |
|---|---|---|
| `call.started` | `language`, `demo` | session |
| `call.phase` | `phase` | session |
| `call.language` | `language` | session |
| `call.mode` | `mode`: `llm` or `rules`; `reason`: that of the failure, `recovered`, or `no_model` | session; app when no model is set up |
| `call.consent` | `granted`, `method` | desk |
| `question.asked` | `step_id`, `kind`, `text`, `position`, `total`, `again` | session |
| `question.explained` | `step_id` | session |
| `caller.said` | `text` (null before consent, or if words are private), `over_speech` | session |
| `agent.said` | `kind`, `text` (null for the model's own words if words are private), `step_id`, `language` | session |
| `agent.interrupted` | `heard` (null in the same case), `kind`, `step_id`, `question_fraction`, `exact` | session |
| `keypad.input` | `digits` (null when they are not shown, section 14), `accepted` | session |
| `answer.recorded` | `step_id`, `kind`, `code`, `number`, `label`, `unit`, `method`, `path`, `flags` | desk |
| `answer.corrected` | the same fields for the new answer, `old_label`, `new_label`, `reopened`, `dropped` | desk |
| `answer.rejected` | `step_id`, `reason`; `gave_up` after a failed turn, true when the app moves on | desk |
| `turn.latency` | fields of `TurnLatency` | session |
| `call.ended` | `reason`, `disposition`, `answered`, `total`, `duration_s` | session |
| `call.erased` | empty. The page and the buffer drop the call. | desk |
| `limits` | `active`, `max_concurrent`, `calls_today`, `max_calls_day`, `closed`: null, or why no call is taken until midnight UTC (`budget`, `day_total`) | app |
| `results` | output of `results_so_far`, once per second at most, after a change | app |
| `resync` | empty | bus |

For an open answer, `label` holds the caller's redacted words, or nothing if words are private.

`EventBus.publish` never blocks. As a last barrier, `events.public` runs `redact_text(..., spoken_answer=True)` on every string, also hides Twilio identifiers and phone numbers read out digit by digit, in figures or in words, and removes the keys `from`, `to`, `call_sid`, `session_id`, `caller_hash` and `token` in any spelling. An erased call leaves the buffer at once, with the `results` events, which may quote it.

Fifty pages can follow the feed. When every place is taken, the visitor who holds the most, if that is more than three, gives the oldest back to the next visitor, so that nobody can keep the others out. Visitors are told apart by the address that the proxy of the host has seen; it is never kept. When it cannot be told, the next visitor is refused as before.

Sequence numbers start from the clock, in milliseconds. After a restart, a browser that holds a number of the earlier process therefore gets `resync`, instead of silently missing events.

### 17.2 Snapshot

`GET /api/live/state` returns `v`, `seq`, `server` (`status`, `model`, `phone_display`, `contact`), `questionnaire` (`id`, `title`, steps with `step_id`, `type`, `text`), `calls` (the last 20, newest first), `latency`, `limits`, `results`. Each call has `call`, `started_at`, `language`, `phase`, `mode`, `consent`, `question`, `answers`, `transcript` (last 40 lines), `latency` (last 40 turns), `ended`. `consent` and `ended` hold the data of their event, or null. The page loads the snapshot, then opens the stream from its `seq`. Whatever changes in the snapshot comes with an event, so the same text serves every visitor until the next one.

| Part of a call | Fields |
|---|---|
| `question` | data of `question.asked`, and `refused`: the reasons of the values refused since |
| an answer | `step_id`, `kind` (`unclear` when the question was given up), `code`, `number`, `label`, `unit`, `method`, `path`, `flags`, `said` (the caller's words or keys), `previous` (earlier labels), `dropped` (no longer applies), `ts` |
| a transcript line | `seq`, `ts`, `lang`, `who` (`caller` or `agent`), `kind` (that of the speech; `words` or `keys` for the caller), `text`, `step_id`, `heard` (null, or the part that was heard before a cut), `over_speech` for words, `accepted` for keys |
| a response time | fields of `TurnLatency`, and `ts` |

The server and the page each apply the events to this picture, with the same rules: `_after` in `events.py`, `applyEvent` in `live.js`. A test plays random calls through both and compares them.

### 17.3 Page

It reuses the colours and fonts of `style.css`. Four parts: the conversation, where the words the caller did not hear are faded after a cut; the questionnaire filling up, with corrected answers struck through and the caller's words beside each code; the response time; the results of all calls, labelled "demo calls, not a representative sample". The results quote an open answer only once the owner has read it (section 18); `waiting` says how many are left to read. The phone number is at the top. All text is inserted with `textContent`, never as HTML. It must work on a phone, by keyboard, and with reduced motion.

## 18. Security and limits

**Signatures.** Both checks use `signature_valide` with an address built from `NDARA_PUBLIC_URL`, never from the `Host` header. Webhook: full `https` address and the form fields. WebSocket: the exact `wss` address written in the TwiML and no field; the `https` form of the same address is accepted too, and the log says which one matched. A bad socket signature is refused before the upgrade (HTTP 403).

**First message.** After the upgrade, a `setup` must arrive within 5 s with our AccountSid and an unused token bound to this CallSid (60 s of life). Anything else: close with 1008. A reconnection does not need a token, but the sessionId and CallSid must belong to a call that is waiting.

**Frames.** 16 KB each and 50 per second at most. Unknown message types are ignored. Bad JSON is ignored too, but ten in a row end the call. An utterance is cut at 1,000 characters.

| Limit | Default | When reached |
|---|---|---|
| Call duration | 420 s | goodbye (section 15) |
| Calls at the same time | 3 | "All lines are busy, please call back in a few minutes." |
| Calls per number | 5 per hour, 6 per day | `<Reject/>`: the call is not answered |
| Calls per day (UTC), all numbers | 60 | "The line is closed for today." |
| Estimated spend per day | 10 USD | `<Reject/>` |
| Kill switch | `NDARA_VOICE_ENABLED=0` | `<Reject/>` |

The place is reserved in the webhook and given back if no socket arrives within 15 s. A call counts toward the 60 of the day once the caller has agreed to take part, or after 20 s: a few phones that hang up at once must not close the line for everyone. What it costs always counts, refusals said aloud included (section 6).

Numbers are counted by their hash (`hash_msisdn`). Its salt is a secret of the owner: with a known one, all the numbers of an area code can be tried in under a minute, so the line does not open without it. The log lines that hold a hash are deleted after 24 hours, which is as far back as the limits look. Hidden numbers share one counter with twice the allowance: with the default limits, their longest calls cost less than the budget of the day, so one person who hides their number cannot use it up. Counters are rebuilt from the `events` table at start-up. The spend is estimated from call minutes and from the token usage of each reply. A request that is cancelled is paid for too, but its usage never arrives: it counts for a fixed number of tokens.

**Other protections.** The caller cannot talk the model into writing something: values pass section 9 and the engine. No secret is ever printed; `VoiceSettings` hides them in its `repr`. Logs contain the public call reference and event types, never words or numbers. Pages send a content security policy that allows only this site, `data:` images and the two font hosts, with `frame-ancestors` open to `huggingface.co`.

**After the call.** The page gives each call a public reference and says whom to ask (`NDARA_VOICE_CONTACT`). The owner erases a call by its reference, with `scripts/voice_owner.py`: same effect as "delete my answers". The masks do not find every name, nor what a caller says about someone else. The results therefore quote nobody until the owner has read the answer and shown it with the same script. The words of the last 20 calls are on the page as they are said, which the caller hears before agreeing.

**The earlier server.** `web/server.py` places calls that the owner of the Twilio account pays for. As soon as a real operator is configured, the routes that place or stop calls ask for the same `NDARA_ADMIN_TOKEN`, and refuse everyone when it is not set. In simulation nothing changes. Its file routes no longer leave their folders, and its pages send a content security policy.

**Who processes the words.** Twilio with its speech providers, then Anthropic, which keeps requests for this model for 30 days. The README and the page must say so.

**Cost estimate, to be checked.** Twilio: 0.0785 USD per minute (0.0085 for the call, 0.07 for ConversationRelay). Model: about 0.10 USD per call. Twilio counts whole minutes, so a call of three and a half minutes costs about 0.40 USD.

## 19. Configuration

`VoiceSettings.from_env` is the only reader of the environment. An invalid value stops the start with the name of the variable, never its content.

| Variable | Default | Meaning |
|---|---|---|
| `NDARA_PUBLIC_URL` | required | public `https` address, no final slash |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | required | signature and account checks |
| `ANTHROPIC_API_KEY` | empty | if empty, the SDK looks for another sign-in; if there is none, calls run on rules and keypad |
| `NDARA_SALT` | required | secret salt of the number hashes: any long random text |
| `NDARA_ADMIN_TOKEN` | warning if empty | the owner's secret, 16 characters at least. Without it, nobody can erase a call after it has ended, nor show a quote |
| `HOST`, `PORT` | `0.0.0.0`, `7860` | |
| `NDARA_VOICE_ENABLED` | `1` | `0`: page only, calls are rejected |
| `NDARA_VOICE_MODEL` | `claude-opus-5-6` | |
| `NDARA_VOICE_EFFORT` | `low` | |
| `NDARA_VOICE_MAX_TOKENS` | `1500` | |
| `NDARA_VOICE_LLM_TIMEOUT_S` | `6` | longest wait without any event from the API |
| `NDARA_VOICE_LLM_TOTAL_S` | `10` | longest wait for a complete reply, retry included |
| `NDARA_VOICE_FAST_PATH` | `off` | `off` or `exact` |
| `NDARA_VOICE_FILLER_MS` | `1800` | `0`: never |
| `NDARA_VOICE_QUESTIONNAIRE` | `data/questionnaires/voice/food_pulse.json` | |
| `NDARA_VOICE_DEFAULT_LANG` | `en` | |
| `NDARA_VOICE_FR_PREFIXES` | `+33,+221,+223,+224,+225,+226,+227,+228,+229,+235,+236,+237,+241,+242,+243` | callers who start in French |
| `NDARA_VOICE_TTS_EN`, `NDARA_VOICE_TTS_FR` | see section 6 | voice strings |
| `NDARA_VOICE_STT_MODEL` | `nova-3-general` | |
| `NDARA_VOICE_PACE_EN`, `NDARA_VOICE_PACE_FR` | `14` | characters the voice reads in a second: set them from the log of the first call (section 12.6) |
| `NDARA_VOICE_TURN_MIN_SILENCE_MS` | `300` | |
| `NDARA_VOICE_SPEECH_TIMEOUT_MS` | `2000` | at least 300 more than the line above |
| `NDARA_VOICE_ECHO_FILTER` | `1` | `0`: no echo filter |
| `NDARA_VOICE_SILENCE_S` | `7` | |
| `NDARA_VOICE_KEYPAD_PAUSE_MS` | `2500` | |
| `NDARA_VOICE_WRAP_UP` | `1` | `0`: end after the last answer |
| `NDARA_VOICE_MAX_CALL_S` | `420` | |
| `NDARA_VOICE_MAX_CONCURRENT` | `3` | |
| `NDARA_VOICE_CALLS_PER_NUMBER_HOUR` | `5` | |
| `NDARA_VOICE_CALLS_PER_NUMBER_DAY` | `6` | |
| `NDARA_VOICE_CALLS_PER_DAY` | `60` | |
| `NDARA_VOICE_DAILY_BUDGET_USD` | `10` | |
| `NDARA_VOICE_DEMO` | `1` | interviews are marked as test calls (section 8) |
| `NDARA_VOICE_PUBLIC_WORDS` | `1` | `0`: the page shows coded answers, not words |
| `NDARA_VOICE_PHONE_DISPLAY` | empty | number shown on the page |
| `NDARA_VOICE_CONTACT` | empty | whom to ask, on the page, for a call to be deleted |
| `NDARA_VOICE_DB` | `data/voice.db` | add `data/voice.db*` and `.venv/` to `.gitignore` and `.dockerignore` |

## 20. Interfaces

Signatures only. `...` stands for the body. Unless said otherwise, functions are pure and the methods of one object are called from one event loop.

### 20.1 Shared types (WP0)

```python
# ndara/voice/types.py
Clock = Callable[[], float]          # monotonic seconds, injected so that tests control time
Lang = Literal["en", "fr"]
Phase = Literal["opening", "consent", "interview", "wrap_up", "closing", "closed"]
Floor = Literal["listening", "thinking", "speaking"]
AnswerPath = Literal["llm", "rules", "keypad"]
AnswerKind = Literal["option", "number", "words", "dont_know", "refused"]
SpeechKind = Literal["announcement", "consent", "question", "ack", "reply", "why",
                     "notice", "filler", "closing"]
CloseReason = Literal["completed", "refused", "stopped", "erased", "hangup", "silence",
                      "max_duration", "error", "restart"]
Emit = Callable[[str, dict[str, Any]], None]      # (event type, data), already bound to one call


@dataclass(frozen=True)
class CallInfo:
    call_ref: str            # "c_" + 8 random characters; the only id shown outside
    call_sid: str
    session_id: str
    caller_hash: str
    language: Lang
    demo: bool


@dataclass(frozen=True)
class Utterance:
    """One final transcript. Partial transcripts never become an Utterance."""
    text: str
    language: Lang
    at: float                # clock() on arrival
    over_speech: bool = False


@dataclass(frozen=True)
class Heard:
    """What the caller said about the open question: the evidence window of section 9."""
    step_id: str | None
    utterances: tuple[Utterance, ...] = ()
    question_fraction: float = 1.0       # largest share of this question played so far, 0 to 1
    asked_at: str | None = None          # ISO time of the first asking
    asked_clock: float | None = None
    probes: int = 0                      # clarifications by the agent since the question was asked

    def text(self) -> str: ...                 # utterances joined with " / "
    def last(self) -> Utterance | None: ...
    def duration_ms(self) -> int | None: ...   # from asked_clock to the last utterance


@dataclass(frozen=True)
class OpenQuestion:
    step_id: str
    type: str                            # single_choice | yes_no | numeric | open_short
    text: str
    short_text: str                      # text_court, or text when there is none
    options: tuple[dict[str, Any], ...]  # {"code", "dtmf", "label"}
    unit: str | None
    minimum: float | None
    maximum: float | None
    position: int                        # from 1
    total: int


@dataclass(frozen=True)
class Proposal:
    step_id: str
    kind: AnswerKind
    option: str | None = None
    number: float | None = None
    quote: str = ""                      # the model's `heard`


@dataclass(frozen=True)
class AnswerView:
    step_id: str
    kind: AnswerKind
    code: str
    number: float | None
    label: str                           # for people, in the language of the call
    unit: str | None
    method: str                          # voice | dtmf
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeskReply:
    """What the engine decided after one request."""
    ok: bool
    reason: str = ""                     # refusal code of sections 8 and 9
    detail: str = ""                     # one sentence for the model, never spoken
    question: OpenQuestion | None = None # what must be asked now; None when nothing is left
    same_question: bool = False
    finished: bool = False
    recorded: AnswerView | None = None
    previous: AnswerView | None = None   # corrections only
    reopened: tuple[str, ...] = ()
    dropped: tuple[str, ...] = ()
    closing_text: str = ""               # thanks or refusal_ack, when the interview is over


@dataclass(frozen=True)
class SpokenItem:
    kind: SpeechKind
    text: str
    step_id: str | None = None
    interruptible: bool = True
    preemptible: bool = False
    language: Lang | None = None         # None: language of the call


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]                # not validated yet


@dataclass(frozen=True)
class ToConfirm:
    """A value that the app reads back to the caller: a plain yes records it."""
    proposal: Proposal
    correction: bool = False


@dataclass(frozen=True)
class ToolOutcome:
    result: str                          # text of the tool_result
    is_error: bool = False
    needs_model: bool = False            # True: call the model again now
    speech: tuple[SpokenItem, ...] = ()  # spoken by the app as one turn, before any new model call
    window: Heard | None = None          # evidence window from now on; None: start an empty one
    reply: DeskReply | None = None
    language: Lang | None = None         # the call changes language
    close: CloseReason | None = None     # the call ends after `speech`
    asks: bool = False                   # `speech` asks something else than the open question
    to_confirm: ToConfirm | None = None  # what it asks, when that is a value read back


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


# What the agent sends to the session

@dataclass(frozen=True)
class SpeechDelta:
    text: str


@dataclass(frozen=True)
class ToolStarted:
    name: str


@dataclass(frozen=True)
class StillWorking:
    """A sign of life without content. The agent keeps it for itself (section 11.5)."""


@dataclass(frozen=True)
class Reply:
    """A complete model message. Not in the history until History.commit."""
    content: tuple[Any, ...]             # blocks as returned; only agent.py looks inside
    text: str
    tool_call: ToolCall | None           # first tool call
    extra_tool_ids: tuple[str, ...]      # other tool calls, to be answered with an error
    stop_reason: str
    usage: Usage
    model: str                           # the model that really answered
    fallback: bool


@dataclass(frozen=True)
class ReplyFailed:
    reason: Literal["refusal", "timeout", "connection", "overloaded", "api_error", "incomplete"]
    usage: Usage = Usage()


AgentEvent = Union[SpeechDelta, ToolStarted, Reply, ReplyFailed]


# Borders that tests replace with fakes

class LLMError(Exception):
    reason: str                          # timeout | connection | overloaded | api_error | incomplete


class LLMStream(Protocol):
    def __aiter__(self) -> AsyncIterator[Union[StillWorking, SpeechDelta, ToolStarted, Reply]]: ...


class LLMClient(Protocol):
    def stream(self, request: dict[str, Any]) -> AbstractAsyncContextManager[LLMStream]: ...
        # leaving the context closes the HTTP stream; errors are LLMError
    async def prewarm(self, request: dict[str, Any]) -> Usage | None: ...


class RelayClosed(Exception):
    code: int


class RelaySocket(Protocol):
    async def receive(self) -> str: ...                         # raises RelayClosed
    async def send(self, message: dict[str, Any]) -> None: ...  # raises RelayClosed
    async def close(self, code: int = 1000) -> None: ...


@dataclass(frozen=True)
class TimerFired:
    name: str   # silence | after_cut | digits | filler | hold | playback | warning | deadline |
                # voice_off (Twilio says that the voice has stopped) | hard_stop |
                # grace (waiting for a new socket) | resume (waiting for replayed events)


class Timers(Protocol):
    def start(self, name: str, seconds: float) -> None: ...     # restarts the timer of that name
    def cancel(self, name: str) -> None: ...
```

### 20.2 Settings and Twilio messages (WP0)

```python
# ndara/voice/config.py
@dataclass(frozen=True)
class Locale:
    code: str                            # en-US, fr-FR
    tts_provider: str
    voice: str
    stt_provider: str
    speech_model: str


@dataclass(frozen=True)
class Problem:
    blocking: bool
    message: str                         # names a variable, never a value


@dataclass(frozen=True)
class VoiceSettings:
    public_url: str
    account_sid: str
    auth_token: str = field(repr=False)
    anthropic_api_key: str = field(default="", repr=False)
    salt: str = field(default="", repr=False)                        # for the hash of the numbers
    admin_token: str = field(default="", repr=False)                 # of the owner
    host: str = "0.0.0.0"
    port: int = 7860
    enabled: bool = True
    model: str = "claude-opus-5-6"
    effort: str = "low"
    max_tokens: int = 1500
    llm_timeout_s: float = 6.0           # without any sign of life from the model
    llm_total_s: float = 10.0            # for one request, however alive it is
    fast_path: Literal["off", "exact"] = "off"
    filler_ms: int = 1800
    questionnaire_path: str = "data/questionnaires/voice/food_pulse.json"
    default_language: Lang = "en"
    french_prefixes: tuple[str, ...] = ()
    locales: Mapping[str, Locale] = field(default_factory=default_locales)   # keys: "en", "fr"
    paces: Mapping[str, float] = field(default_factory=...)          # characters a second, same keys
    turn_min_silence_ms: int = 300
    speech_timeout_ms: int = 2000
    echo_filter: bool = True
    silence_s: float = 7.0
    keypad_pause_ms: int = 2500
    wrap_up: bool = True
    max_call_s: int = 420
    max_concurrent: int = 3
    calls_per_number_hour: int = 5
    calls_per_number_day: int = 6
    calls_per_day: int = 60
    daily_budget_usd: float = 10.0
    demo: bool = True
    public_words: bool = True
    phone_display: str = ""
    contact: str = ""                    # how to reach the owner of the line, for the page
    db_path: str = "data/voice.db"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> VoiceSettings: ...   # ValueError names the variable
    def problems(self) -> list[Problem]: ...
    def webhook_url(self, path: str) -> str: ...
    def socket_url(self) -> str: ...                                  # wss://HOST/voice/relay
    def language_for(self, number: str) -> Lang: ...


# ndara/voice/protocol.py
@dataclass(frozen=True)
class Setup:
    session_id: str
    call_sid: str
    account_sid: str
    from_number: str
    to_number: str
    direction: str
    parameters: Mapping[str, str]
    reconnect: bool = False
    attempt: int = 0


@dataclass(frozen=True)
class CallerWords:
    text: str
    lang: str
    final: bool
    turn_state: str | None = None


@dataclass(frozen=True)
class KeyPress:
    digit: str


@dataclass(frozen=True)
class Interrupted:
    played: str | None                   # utteranceUntilInterrupt
    after_ms: int | None


@dataclass(frozen=True)
class RelayInfo:
    name: str
    value: Any


@dataclass(frozen=True)
class RelayError:
    description: str
    code: int | None                     # found in the description when present


@dataclass(frozen=True)
class UnknownMessage:
    type: str


Inbound = Union[Setup, CallerWords, KeyPress, Interrupted, RelayInfo, RelayError, UnknownMessage]


class ProtocolError(ValueError): ...


def parse_inbound(raw: str) -> Inbound: ...     # ProtocolError: not JSON, or a required field is missing
def text_message(token: str, *, last: bool, interruptible: bool | None = None,
                 preemptible: bool | None = None, lang: str | None = None) -> dict[str, Any]: ...
def language_message(code: str, *, hints: str = "") -> dict[str, Any]: ...
def config_message(session: Mapping[str, Any]) -> dict[str, Any]: ...      # {"ignoreBackchannel": True}
def end_message(data: Mapping[str, Any]) -> dict[str, Any]: ...
    # no other field may be added, and empty ones are left out: Twilio rejects them (error 64107)
```

### 20.3 Engine and questionnaire (WP1)

```python
# ndara/questionnaire.py, added to Step
class Step:
    why: dict[str, str] | None = None
    number_phrases: dict[str, dict[str, float]] | None = None    # {"en": {"every day": 7}}
    def why_for(self, lang: str) -> str | None: ...              # no fallback to another language


# ndara/corpus.py, one new option
def redact_text(text: str, *, spoken_answer: bool = False) -> str: ...


# ndara/engine.py
class AnswerRejected(ValueError):
    """The engine refuses. Nothing was written."""
    reason: str
    detail: str
    def __init__(self, reason: str, detail: str = "") -> None: ...


@dataclass(frozen=True)
class Correction:
    step_id: str
    old: Turn                            # as it was before the correction
    new: Turn
    reopened: tuple[str, ...]
    dropped: tuple[str, ...]
    prompt: Prompt                       # what to ask now


class InterviewEngine:
    # submit and withdraw are unchanged. An unknown interview raises KeyError.
    def __init__(self, store: Store, questionnaire: Questionnaire, coder: Coder | None = None,
                 corpus: CorpusWriter | None = None, *, offer_corpus: bool = True) -> None: ...
    def start(self, *, language: str, stratum: str, channel: str = "web",
              msisdn: str | None = None, respondent_hash: str | None = None,
              trial: bool = False, reference: str = "") -> Prompt: ...
    def mark_announced(self, interview_id: str) -> Prompt: ...
    def current(self, interview_id: str) -> Prompt: ...
    def record_consent(self, interview_id: str, *, granted: bool, method: str,
                       raw_text: str = "") -> Prompt: ...
    def submit_coded(self, interview_id: str, *, step_id: str, code: str | None = None,
                     value_num: float | None = None, raw_text: str = "", method: str = "voice",
                     confidence: float | None = None, asked_at: str | None = None,
                     duration_ms: int | None = None, probes: int = 0,
                     flags: Sequence[str] = ()) -> Prompt: ...
        # code: an option code, "__verbatim__", "__dk__" or "__ref__". For a number, value_num only.
        # Turn.relances = earlier unclear turns + probes
    def submit_unclear(self, interview_id: str, *, step_id: str, raw_text: str = "",
                       method: str = "voice", asked_at: str | None = None,
                       duration_ms: int | None = None, flags: Sequence[str] = ()) -> Prompt: ...
    def correct(self, interview_id: str, *, step_id: str, code: str | None = None,
                value_num: float | None = None, raw_text: str = "", method: str = "voice",
                confidence: float | None = None, flags: Sequence[str] = ()) -> Correction: ...
    def set_language(self, interview_id: str, language: str) -> Prompt: ...
    def close(self, interview_id: str, *, reason: str) -> Prompt: ...
    def erase(self, interview_id: str) -> Prompt: ...
    def answers(self, interview_id: str) -> dict[str, Turn]: ...    # last valid turn per step
    def why(self, step_id: str, language: str) -> str | None: ...


# ndara/storage.py
class Store:
    def forget_events(self, kinds: Iterable[str], before: str) -> int: ...
        # deletes the log lines of these kinds written before this moment (ISO time)
```

The voice line builds the engine with `coder=RulesCoder()` and `offer_corpus=False`. Do not reuse `default_coder()` from the old server: with an API key it makes blocking model calls.

### 20.4 Evidence (WP2)

```python
# ndara/voice/evidence.py
MIN_QUESTION_HEARD = 0.5
MIN_QUOTE_MATCH = 0.8


@dataclass(frozen=True)
class NumberReading:
    values: frozenset[float]
    alternatives: bool                   # "three or four", "between 50 and 60"
    approximate: bool                    # "about", "around", "une vingtaine"


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""
    detail: str = ""
    flags: tuple[str, ...] = ()


def spoken_numbers(text: str, lang: Lang,
                   phrases: Mapping[str, float] | None = None) -> NumberReading: ...
def quote_matches(quote: str, transcript: str, lang: Lang) -> bool: ...
def rules_opinion(step: Step, transcript: str, lang: Lang) -> str | None: ...
    # the option code, only when exactly one label is present and there is no negation
def check_proposal(step: Step, proposal: Proposal, heard: Heard, lang: Lang, *,
                   correction: bool = False, confirmed: bool = False) -> Verdict: ...
def said_back(step: Step, proposal: Proposal, question: str, lang: Lang) -> bool: ...
    # a question of the model holds the proposed value
def confirms(step: Step, proposal: Proposal, fresh: Iterable[Utterance], lang: Lang) -> bool: ...
    # the words said since then agree with it
def check_consent(agreed: bool, quote: str, heard: Heard, lang: Lang) -> Verdict: ...
def without_quote(heard: Heard, quote: str, lang: Lang) -> Heard: ...      # after a correction
def may_answer(step: Step, heard: Heard, lang: Lang) -> bool: ...
    # an option label, a number, or at least four words for an open question
def plain_consent(text: str, lang: Lang) -> bool | None: ...         # None: not plain, ask the model
def plain_answer(step: Step, text: str, lang: Lang) -> Proposal | None: ...
def is_stop_request(text: str, lang: Lang) -> bool: ...              # that request and nothing else
def is_erase_request(text: str, lang: Lang) -> bool: ...             # the same, for all the answers
def is_backchannel(text: str, lang: Lang) -> bool: ...               # "okay", "mm-hmm"
def is_plain_yes(text: str, lang: Lang) -> bool: ...                 # after "Is that right?"
def is_here(text: str, lang: Lang) -> bool: ...                      # after "Are you still there?"
    # and one function for each other request that a pattern can read: is_hesitation, is_small_talk,
    # is_nothing_to_change, says_no, asks_why, asks_to_repeat, language_request
```

### 20.5 Desk, tools, script, results (WP2)

```python
# ndara/voice/interview.py
class InterviewDesk:
    """The only code of the voice package that writes survey data.

    One desk per call. The async methods take the desk's lock and run the engine in a thread.
    A refusal comes back as DeskReply(ok=False), never as an exception. The desk emits the
    call.consent, answer.* and call.erased events, after the write. It keeps the last value
    refused and the last question of the model, until the caller agrees (section 9).
    """
    interview_id: str | None
    language: Lang
    def __init__(self, engine: InterviewEngine, call: CallInfo, *, emit: Emit,
                 public_words: bool = True) -> None: ...
    async def start(self) -> None: ...      # stratum "inbound", channel "phone", trial=call.demo
    def opening(self) -> tuple[SpokenItem, ...]: ...            # the three cycles of section 13
    async def announcement_heard(self) -> None: ...             # the opening was played to the end
    async def record_consent(self, agreed: bool, heard: Heard, *, quote: str = "",
                             method: str = "voice", path: AnswerPath = "llm") -> DeskReply: ...
    async def question(self) -> OpenQuestion | None: ...
    async def answer(self, proposal: Proposal, heard: Heard, *, method: str = "voice",
                     path: AnswerPath = "llm") -> DeskReply: ...
        # section 9 checks apply to method "voice" only; keys are their own evidence
    async def keypad(self, digits: str, heard: Heard) -> DeskReply: ...     # an option key or a number
    def said_back(self, question: str, heard: Heard) -> None: ...
        # the session calls it after each question worded by the model
    async def correct(self, proposal: Proposal, heard: Heard, *,
                      path: AnswerPath = "llm") -> DeskReply: ...
    async def unclear(self, heard: Heard, *, cause: str) -> DeskReply: ...
        # cause: silence | bad_key | not_understood | model_down
    async def set_language(self, language: Lang) -> DeskReply: ...
    async def close(self, reason: CloseReason) -> DeskReply: ...
    async def erase(self) -> DeskReply: ...
    async def answers(self) -> tuple[AnswerView, ...]: ...
    async def disposition(self) -> str: ...
    def why(self, step_id: str) -> str | None: ...


def close_orphans(store: Store, engine: InterviewEngine) -> int: ...
def erase_call(store: Store, engine: InterviewEngine, call_ref: str) -> bool: ...   # by the owner
def show_words(store: Store, call_ref: str) -> bool: ...   # the results may quote this call


# ndara/voice/tools.py
MAX_SAY_WORDS = 12
TOOLS: tuple[dict[str, Any], ...]


def check_input(call: ToolCall, questionnaire: Questionnaire) -> str | None: ...
    # None when valid, otherwise one sentence for the model
def to_proposal(call: ToolCall, questionnaire: Questionnaire) -> Proposal: ...
def safe_say(say: str | None, recorded: AnswerView | None, lang: Lang) -> str: ...
    # the text if it passes the checks of section 10.3, otherwise ""


class ToolRunner:
    def __init__(self, desk: InterviewDesk, questionnaire: Questionnaire,
                 settings: VoiceSettings) -> None: ...
    async def run(self, call: ToolCall, heard: Heard, *, phase: Phase,
                  already_spoke: bool) -> ToolOutcome: ...
    async def confirm(self, value: ToConfirm, heard: Heard) -> ToolOutcome | None: ...
        # a plain yes to a value read back; None: it still cannot be recorded, ask the model


# ndara/voice/script.py: everything the app says. No model text here.
def phrase(key: str, lang: Lang, /, **values: str) -> str: ...   # KeyError for an unknown key
def keypad_menu(question: OpenQuestion, lang: Lang) -> str: ...
def question_item(question: OpenQuestion, *, form: Literal["full", "short", "choices", "keypad"],
                  lang: Lang) -> SpokenItem: ...
def after(reply: DeskReply, *, lead: str, lang: Lang, question_fraction: float = 0.0,
          wrap_up: bool = True) -> tuple[SpokenItem, ...]: ...
    # lead (or a fixed acknowledgement), then the next question, the wrap-up or the closing


# ndara/voice/results.py
def results_so_far(store: Store, questionnaire: Questionnaire, *,
                   public_words: bool) -> dict[str, Any]: ...
    # {"calls": n, "steps": {step_id: {"n", "counts" | "median" | "recent" and "waiting"}}}
    # counts demo calls, which analysis.build_records leaves out; never erased ones
    # recent: open answers that the owner has read and shown; waiting: how many are left to read
def words_waiting(store: Store, questionnaire: Questionnaire) -> list[dict[str, str]]: ...
    # those, oldest first: {"call", "step_id", "at", "words"}
```

Phrases needed in both languages: `ack_1`, `ack_2`, `ack_3`, `ack_skip`, `filler`, `other_language_hint`, `early_answer`, `consent_again`, `consent_how`, `let_me_finish`, `not_understood`, `out_of_range`, `say_it`, `already_noted`, `still_there`, `not_heard`, `glad`, `say_back`, `technical_problem`, `back_to_survey`, `why_generic`, `anything_to_change`, `anything_else`, `which_answer`, `wrap_up_keys`, `language_switched`, `time_almost_over`, `out_of_time`, `goodbye_silence`, `goodbye_unclear`, `goodbye_stopped`, `erased`, `restart`, `line_busy`, `line_closed`, `connection_lost`, and the pieces of the keypad menu and of the list of choices.

### 20.6 Agent (WP4)

```python
# ndara/voice/agent.py
class AnthropicLLM:
    """The only user of the SDK. Turns SDK events into the events of types.py and SDK errors
    into LLMError. Imports anthropic when it is created."""
    signed_in: bool                                             # a key or another sign-in was found
    def __init__(self, settings: VoiceSettings) -> None: ...
    async def close(self) -> None: ...
    def stream(self, request: dict[str, Any]) -> AbstractAsyncContextManager[LLMStream]: ...
    async def prewarm(self, request: dict[str, Any]) -> Usage | None: ...


class History:
    committed: tuple[dict[str, Any], ...]
    def add_words(self, text: str) -> None: ...
    def add_result(self, tool_id: str, text: str, *, is_error: bool = False,
                   needs_model: bool = False) -> None: ...
    def set_facts(self, facts: Sequence[str]) -> None: ...      # replaces the facts of the open turn
    def drop_words(self) -> None: ...                           # after a refusal; keeps tool results
    def can_ask(self) -> bool: ...                              # words, or a result that needs an answer
    def messages(self) -> list[dict[str, Any]]: ...             # committed + open turn + facts
    def commit(self, reply: Reply) -> None: ...                 # ValueError if nothing is open
    def commit_heard(self, text: str) -> None: ...              # what was heard of a cut reply


class InterviewAgent:
    history: History
    def __init__(self, llm: LLMClient, questionnaire: Questionnaire, settings: VoiceSettings,
                 *, tools: Sequence[dict[str, Any]]) -> None: ...
    def request(self) -> dict[str, Any]: ...                    # exactly what is sent
    async def prewarm(self) -> Usage | None: ...                # None: not needed, or it failed
    def reply(self) -> AsyncIterator[AgentEvent]: ...
        # One request (plus the single retry of 11.5). Ends with one Reply or one ReplyFailed.
        # Commits nothing. Closing the iterator cancels the request.


# ndara/voice/prompts.py: everything the model reads, except TOOLS.
def system_blocks(questionnaire: Questionnaire) -> list[dict[str, Any]]: ...   # same bytes every time
def app_note(facts: Sequence[str]) -> str: ...
```

### 20.7 Speech, keypad, latency, session (WP5)

```python
# ndara/voice/speech.py
SPEECH_MARGIN_S = 1.5                    # added to an estimated end of playback before acting on it


@dataclass(frozen=True)
class HeardReport:
    text: str                            # words the caller can be assumed to have heard
    kind: SpeechKind | None              # segment that was cut
    step_id: str | None
    question_fraction: float             # share of the open question played, 0 to 1
    exact: bool                          # False when estimated
    kinds: tuple[SpeechKind, ...] = ()   # every segment of that speech, in order
    share: float = 0.0                   # share of the whole speech that was played, 0 to 1
    fixed: str = ""                      # `text` without what the model may have written
    reply: str = ""                      # what was heard of the last reply of the model


class SpeechCleaner:
    def feed(self, delta: str) -> str: ...
    def flush(self) -> str: ...


class SpeechLedger:
    def __init__(self, clock: Clock, *, chars_per_second: float = 14.0,
                 paces: Mapping[str, float] | None = None) -> None: ...   # by language
    def new_cycle(self) -> None: ...                            # replaces what is preemptible
    def add(self, item: SpokenItem) -> int: ...                 # segment number
    def extend(self, segment: int, text: str) -> None: ...
    def cut(self, played: str | None) -> HeardReport: ...       # None: estimate from the time
    def finished(self) -> None: ...                             # everything sent was heard
    def playing(self) -> bool: ...
    def began_at(self) -> float | None: ...
    def ends_at(self) -> float | None: ...
    def follows(self, played: str) -> bool: ...                 # words of the speech in progress
    def ends_with(self, played: str) -> bool: ...               # its last words, and only there
    def question_fraction(self, step_id: str) -> float: ...
    def forget(self, step_id: str) -> None: ...                 # asked again in another language


class Speaker:
    """The only sender of `text` messages. Keeps the ledger up to date."""
    streaming: bool                                             # a model reply is not finished
    spoken: str                                                 # what was sent of it, cleaned
    def __init__(self, send: Callable[[dict[str, Any]], Awaitable[None]], ledger: SpeechLedger, *,
                 locales: Mapping[str, Locale], language: Lang) -> None: ...
    async def say(self, items: Sequence[SpokenItem]) -> None: ...
    async def begin(self) -> None: ...                          # a streamed model reply
    async def stream(self, delta: str) -> None: ...
    async def finish(self, tail: Sequence[SpokenItem] = ()) -> None: ...
    async def abandon(self) -> None: ...                        # after a cut: close the cycle, drop held text
    def hold(self) -> None: ...
    async def release(self) -> None: ...
    def set_language(self, language: Lang) -> None: ...


# ndara/voice/keypad.py
@dataclass(frozen=True)
class KeyAction:
    kind: Literal["wait", "submit", "repeat", "skip", "yes", "no", "language", "invalid"]
    digits: str = ""


class KeypadBuffer:
    def press(self, digit: str, *, phase: Phase, question: OpenQuestion | None) -> KeyAction: ...
    def pause(self) -> KeyAction: ...                           # the pause timer fired
    def clear(self) -> None: ...


# ndara/voice/latency.py
LatencyPoint = Literal["input", "request", "first_output", "first_speech", "agent_speaking"]


@dataclass(frozen=True)
class TurnLatency:
    turn: int
    path: AnswerPath
    step_id: str | None
    total_ms: int                        # input -> first_speech
    server_ms: int                       # input -> request; the whole time when no model was used
    model_ms: int                        # request -> first_output
    output_ms: int                       # first_output -> first_speech
    speaking_ms: int | None              # input -> agent_speaking
    filler: bool
    rounds: int                          # model calls in this turn
    tool: str | None
    model: str | None
    fallback: bool
    input_tokens: int
    cache_read_tokens: int
    output_tokens: int


class TurnClock:
    def __init__(self, turn: int, clock: Clock) -> None: ...
    def mark(self, point: LatencyPoint, at: float | None = None) -> None: ...
        # the first mark of a point wins; `at`: when it happened, if not now
    def marked(self, point: LatencyPoint) -> bool: ...
    def elapsed(self) -> float: ...                             # seconds since `input`
    def result(self, *, path: AnswerPath, step_id: str | None, rounds: int, tool: str | None,
               filler: bool, reply: Reply | None) -> TurnLatency | None: ...


class LatencyBook:
    def __init__(self, window: int = 200) -> None: ...
    def add(self, item: TurnLatency) -> None: ...
    def summary(self) -> dict[str, Any]: ...
        # {"llm": {"n", "p50", "p95"}, "rules": ..., "keypad": ..., "fillers", "second_calls",
        #  "fallbacks", "cache_share", "targets"}


# ndara/voice/session.py
@dataclass(frozen=True)
class AgentSignal:
    turn: int
    event: AgentEvent


SessionEvent = Union[Inbound, AgentSignal, TimerFired, RelayClosed]


@dataclass(frozen=True)
class SessionEnd:
    reason: CloseReason
    disposition: str
    duration_s: float
    usage: Usage


class CallSession:
    call: CallInfo
    phase: Phase
    floor: Floor
    def __init__(self, call: CallInfo, socket: RelaySocket, *, desk: InterviewDesk,
                 agent: InterviewAgent | None, tools: ToolRunner, questionnaire: Questionnaire,
                 emit: Emit, latency: LatencyBook, settings: VoiceSettings, clock: Clock,
                 timers: Callable[[Callable[[TimerFired], None]], Timers] | None = None,
                 on_usage: Callable[[Usage], None] | None = None) -> None: ...
        # agent None: rules and keypad only. The app has already read and checked `setup`.
    async def run(self) -> SessionEnd: ...                      # opening speech, loop, end
    async def start(self) -> None: ...                          # the opening; `run` begins with it
    async def handle(self, event: SessionEvent) -> None: ...    # one step of the loop
    async def settled(self) -> None: ...                        # nothing left to do; for tests
    def attach(self, socket: RelaySocket) -> None: ...          # Twilio reconnected
    async def stop(self, reason: CloseReason) -> None: ...      # called by the app: hang-up, error, restart
```

### 20.8 Edge and live feed (WP3, WP6)

```python
# ndara/voice/twiml.py
def relay_twiml(settings: VoiceSettings, *, language: Lang, token: str, hints: str) -> str: ...
def refuse_twiml(reason: str, language: Lang, *, spoken: bool) -> str: ...   # or <Reject/>
def ended_twiml(session_status: str, language: Lang) -> str: ...
def option_hints(questionnaire: Questionnaire, lang: Lang) -> str: ...


# ndara/voice/security.py
class TwilioGuard:
    def __init__(self, settings: VoiceSettings) -> None: ...
    def webhook_ok(self, path: str, form: Mapping[str, str], signature: str | None) -> bool: ...
    def socket_ok(self, signature: str | None) -> bool: ...
    def account_ok(self, account_sid: str) -> bool: ...


def is_owner(settings: VoiceSettings, token: str | None) -> bool: ...
def visitor_of(peer: str | None, forwarded_for: str) -> str: ...
    # the address of a visitor of the page, "" when it cannot be told


class SessionTokens:
    def __init__(self, clock: Clock, *, ttl_s: float = 60.0) -> None: ...
    def issue(self, call_sid: str) -> str: ...
    def redeem(self, token: str, call_sid: str) -> bool: ...    # True once


@dataclass(frozen=True)
class Caller:
    hash: str
    hidden: bool                         # they hide their number
    language: Lang                       # to start with


def is_hidden(number: str) -> bool: ...
def read_caller(form: Mapping[str, str], settings: VoiceSettings) -> Caller: ...
    # hashes the number at once, and drops it
def new_call_ref() -> str: ...


# ndara/voice/limits.py
@dataclass(frozen=True)
class Admission:
    ok: bool
    reason: str = ""    # disabled | busy | caller_hour | caller_day | day_total | budget
    spoken: bool = False                 # the caller may hear why. Otherwise, reject the call


class CallGate:
    def __init__(self, settings: VoiceSettings, store: Store, *, now: Callable[[], float]) -> None: ...
    def admit(self, call_sid: str, caller_hash: str, *, hidden: bool = False) -> Admission: ...
        # reserves a place; hidden: the caller hides their number
    def attached(self, call_sid: str) -> bool: ...              # False when the place has expired
    def agreed(self, call_sid: str) -> None: ...                # it counts toward the daily total
    def release(self, call_sid: str, *, duration_s: float = 0.0) -> None: ...   # can be called twice
    def add_usage(self, model: str, usage: Usage) -> None: ...
    def forget_old(self) -> None: ...                           # log lines older than 24 hours
    def view(self) -> dict[str, Any]: ...                       # data of the `limits` event
    def spent_today(self) -> float: ...                         # USD, estimated


# ndara/voice/events.py
@dataclass(frozen=True)
class LiveEvent:
    seq: int
    ts: str
    call: str | None
    type: str
    data: Mapping[str, Any]


class TooManyReaders(Exception): ...


class EventBus:
    def __init__(self, *, buffer: int = 2000, max_readers: int = 50, keep_calls: int = 20) -> None: ...
    def publish(self, type: str, data: dict[str, Any], *, call: str | None = None) -> LiveEvent: ...
    def for_call(self, call: str) -> Emit: ...
    def subscribe(self, since: int | None = None, *, visitor: str = ""
                  ) -> AbstractAsyncContextManager[AsyncIterator[LiveEvent]]: ...
        # 0: from the beginning; None: from now on. Raises TooManyReaders here or on entering.
        # The stream ends when its place is given to another visitor
    seq: int                                                    # number of the last event
    def state(self) -> dict[str, Any]: ...                      # `seq` and `calls` of the snapshot


def public(value: Any) -> Any: ...      # what anyone may see; for snapshot parts that skip the bus
def sse_frame(event: LiveEvent) -> str: ...


# ndara/voice/app.py
class CallRegistry:
    def add(self, session: CallSession) -> None: ...
    def waiting(self, call_sid: str, session_id: str) -> CallSession | None: ...   # lost its socket
    def get(self, call_sid: str) -> CallSession | None: ...
    def remove(self, call_sid: str) -> None: ...
    def active(self) -> tuple[CallSession, ...]: ...


def create_app(settings: VoiceSettings, *, llm: LLMClient | None = None, store: Store | None = None,
               questionnaire: Questionnaire | None = None, clock: Clock | None = None,
               now: Callable[[], float] | None = None) -> Starlette: ...
    # Never reads os.environ; tests pass every dependency. Without `llm`, calls run on rules and
    # keypad, and the app sends `call.mode`: only __main__ builds the real client, so that no test
    # can reach the paid API by accident.
```

## 21. Tests

Command, same as today: `python -m unittest discover -s tests -v`. No test uses the network, the real Twilio or Anthropic, or the environment: some existing tests leave `TWILIO_AUTH_TOKEN` set, so voice tests build `VoiceSettings` themselves. Only `test_voice_app.py` and the SDK part of `test_voice_agent.py` need packages, and they skip when these are missing. A second CI job installs `requirements-voice.txt` and runs `test_voice_*.py`. `test_server_access.py` covers the earlier server: who may place calls, and which files it gives.

`tests/voice_fakes.py`: `FakeClock`, `FakeTimers` (the test fires them), `FakeSocket`, `FakeLLM` (plays a script of replies, delays and errors, and keeps every request), and `FakeCaller` (behaves like Twilio: plays text at a given speed, respects `interruptible` and `preemptible`, and sends `interrupt` with the words played when told to cut in). `OfflineModel` is a small set of rules in the place of the model, for free conversations. `Call` runs a whole call with the real session, desk, tools, agent and engine between the fakes; when it ends, it checks what is listed under the table.

`scripts/voice_simulate.py` runs a typed conversation in the terminal with the fake model: words, but also cut-ins, coughs, keys, silence, a model that fails, a lost connection. `--demo` plays a prepared call. `--real-model` spends money and is for the project owner only: it asks first, and reads only the variables that begin with `ANTHROPIC_` or `NDARA_VOICE_`.

Scenarios to pass before the first live call:

| # | Scenario | Expected |
|---|---|---|
| 1 | Full call, plain answers | `complete`, eight steps, one model call per turn |
| 2 | "Five, sorry" said over the next question; then "Five, sorry. And at the supermarket." | first answer corrected, next question asked in full; in the second case both are recorded and the question is not repeated |
| 3 | "Why do you ask?" | approved reason word for word, same question again |
| 4 | Cut in during a streamed reply | request cancelled, nothing committed, the note has the heard words |
| 5 | Caller goes on while the model thinks | one request cancelled, both utterances in the next one; an answer that was ready but held is not written |
| 6 | Correction that reopens, then one that drops, `cut_first` | right question asked, right turns skipped |
| 7 | Model proposes a number nobody said, a wrong step, an unknown code, an answer before consent | nothing written in the four cases |
| 8 | "Me, my wife and three kids"; "every day" | read back, then 5 with flag `read_back`; 7 at once |
| 9 | During the consent text: yes, no, key 1, key 2, key 9 | asked again after the end; ended at once; asked again; ended at once; restarted in the other language |
| 10 | Whole call on the keypad, with `*`, `#`, a wrong digit and a number out of bounds | `complete`, no model call |
| 11 | Model down from the third question | finished with rules and keypad, `call.mode` sent |
| 12 | Refusal, and fallback in the middle of a reply | words dropped; replayed content follows section 11.3 |
| 13 | Silence three times; time limit; hang-up; lost socket with and without reconnection | right reason and disposition each time |
| 14 | French call from a +237 number, "c'est le riz"; switch to English | answer kept in full; texts, voice messages and coding follow the language |
| 15 | Two calls at once, a fourth caller, a sixth call from one number | no mixing; busy message; rejected |
| 16 | Bad signature on webhook and socket, old token, wrong AccountSid | 403, 403, closed with 1008 twice |
| 17 | "Delete my answers" | turns emptied, call gone from page and buffer |
| 18 | Search of all events, logs and model requests for the caller's number and CallSid | nothing found |
| 19 | "Yes" right after a question, "yes" to "Are you still there?" | sent to the model; question asked again at once |
| 20 | A yes just after the consent text, with a voice of 15.5 to 19 characters per second | accepted when Twilio reports the end of the voice, or when the pace is set |
| 21 | "Delete my answers" repeated during the goodbye | one goodbye, then `end` |
| 22 | A model that reads "maybe later" as a yes, or "it has doubled" as "less" | nothing written |
| 23 | A phone number inside an open answer | in no event, snapshot or table |
| 24 | Two hundred refused calls, sixty calls of one second | a few spoken refusals, the others rejected; the day stays open |
| 25 | The owner erases a call after its end, and one in progress | gone from the page, the results and the database |

Checked at the end of every call that a test plays: the committed part of each request is an exact prefix of the next request; every talk cycle ends with one `last: true`; no message has a field that Twilio refuses or a character that cannot be spoken; the page shows exactly the words that were said, or a mark where they are private; the call has a final disposition; scenario 18. One more test plays forty random calls, where anything can happen at any moment: something must always be due to happen next, nothing may be written before the consent, and what is decided without the model must be said at once.

## 22. To check on the first live call

The documentation leaves these points open. Each has a safe default in this design.

- The exact form of the address signed on the WebSocket handshake, and whether the host's proxy keeps the `X-Twilio-Signature` header.
- What the `info` messages for speaking and played tokens contain, and whether `agentSpeaking` also goes off between two sentences.
- Whether a "no" during the consent text cuts it at once, as `preemptible` promises. If not, send `end` and let `/voice/ended` speak the goodbye.
- Whether a key pressed during speech is delivered, and whether an `interrupt` comes with it.
- Whether `utteranceUntilInterrupt` is ever empty although something was played.
- Whether the echo filter drops a real answer that repeats a word of the question, such as "supermarket".
- Whether an empty token with `last: true` is the right way to close a cycle after a cut.
- How precise `utteranceUntilInterrupt` is.
- **The pace of the two voices.** The log of each call gives it. Set `NDARA_VOICE_PACE_EN` and `NDARA_VOICE_PACE_FR` right after the first one: a yes to the consent text depends on it (section 13).
- Whether the pre-warm request is accepted by a model whose thinking is always on, and whether `cache_read_input_tokens` is above zero from the second request.
- Real response times, in English and in French.
- Whether callers accept the length of the opening.

## 23. Decisions for the project owner

1. **Words on the public page.** On by default and announced to the caller. The risk: anyone can call and have their words shown next to the project's name. The profanity filter helps, but it does not stop everything. The results quote an answer only after you have read it, and you can erase any call. `NDARA_VOICE_PUBLIC_WORDS=0` shows only the coded answers.
2. **Fast path.** Off by default, as the request asks for the model to lead. Turn it on if the measured median is above 1,100 ms.
3. **Opening.** The caller cannot cut it, except with a no, a stop or a change of language. This follows the project's existing rule and costs a little over twenty seconds.
4. **Recording consent.** Not offered, since there is no audio.
5. **Daily budget and limits.** 10 USD, 60 calls, and 6 calls per number and day. Raise them during judging: a jury may call several times from one phone.
6. **Hosting.** A new public Space with its own address, kept awake until 16 February 2027.

To do by the project owner: accept the Twilio addendum for AI features, own a US number and point its voice webhook to `/voice/incoming`, put the keys, a random `NDARA_SALT` and a random `NDARA_ADMIN_TOKEN` in the host's secrets, read the French texts of the questionnaire, and read the open answers with `scripts/voice_owner.py` while the line is open.

## 24. Sources

Read on 27 December 2026.

- Twilio: [ConversationRelay TwiML](https://www.twilio.com/docs/voice/twiml/connect/conversationrelay), [WebSocket messages](https://www.twilio.com/docs/voice/conversationrelay/websocket-messages), [best practices](https://www.twilio.com/docs/voice/conversationrelay/best-practices), [changes during a call](https://www.twilio.com/docs/voice/conversationrelay/dynamic-configuration), [turn detection](https://www.twilio.com/docs/voice/conversationrelay/turn-detection), [voices](https://www.twilio.com/docs/voice/conversationrelay/voice-configuration), [onboarding](https://www.twilio.com/docs/voice/conversationrelay/onboarding)
- Anthropic: [streaming](https://platform.claude.com/docs/en/build-with-claude/streaming), [prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching), [system messages inside a conversation](https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages), [Python SDK](https://github.com/anthropics/anthropic-sdk-python)
- This repository: `ndara/engine.py`, `ndara/questionnaire.py`, `ndara/coding.py`, `ndara/corpus.py`, `ndara/audit.py`, `ndara/providers/telephony.py`, `web/server.py`
