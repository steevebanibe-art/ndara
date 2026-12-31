"use strict";

/* The public page of the live line (docs/voice_design.md, section 17).
 *
 * 1. State: the snapshot of the server, then one event at a time. Same rules as
 *    ndara/voice/events.py: a test runs both on the same calls and compares them.
 * 2. View: each part of the page is drawn from the state, and only what has changed is rebuilt.
 *    What callers say is always inserted as text, never as HTML.
 * 3. Feed: load the snapshot, follow the stream, start again when it breaks.
 */

// ---------------------------------------------------------------- 1. State

const TYPES = [
  "call.started", "call.phase", "call.language", "call.mode", "call.consent",
  "question.asked", "question.explained", "caller.said", "agent.said", "agent.interrupted",
  "keypad.input", "answer.recorded", "answer.corrected", "answer.rejected", "turn.latency",
  "call.ended", "call.erased", "limits", "results", "resync",
];

const MAX_CALLS = 20;
const MAX_LINES = 200; // The server keeps 40. A page that saw the call begin keeps all of it.
const MAX_TURNS = 40;
const EMPTY = { seq: 0, calls: [] };

/** The state once this event has happened. Nothing is changed in place. */
function applyEvent(state, event) {
  if (event.seq <= state.seq) return state; // already in the snapshot
  const next = { ...state, seq: event.seq };
  switch (event.type) {
    case "limits":
    case "results":
      return { ...next, [event.type]: event.data };
    case "call.started":
      return { ...next, calls: [begin(event), ...state.calls].slice(0, MAX_CALLS) };
    case "call.erased":
      return { ...next, calls: state.calls.filter((c) => c.call !== event.call) };
    default:
      return {
        ...next,
        calls: state.calls.map((c) => (c.call === event.call ? after(c, event) : c)),
      };
  }
}

function begin({ call, ts, data }) {
  return {
    call, started_at: ts, language: data.language, phase: "opening", mode: "llm", consent: null,
    question: null, answers: [], transcript: [], latency: [], ended: null,
  };
}

/** One call, once this event has happened. */
function after(call, event) {
  const { type, ts, data } = event;
  const { question } = call;
  const sameStep = question !== null && question.step_id === data.step_id;
  switch (type) {
    case "call.phase":
      return { ...call, phase: data.phase, question: null };
    case "call.language":
      return { ...call, language: data.language };
    case "call.mode":
      return { ...call, mode: data.mode };
    case "call.consent":
      return { ...call, consent: data };
    case "call.ended":
      return { ...call, ended: data };
    case "question.asked":
      return { ...call, question: { ...data, refused: sameStep ? question.refused : [] } };
    case "caller.said":
    case "keypad.input":
    case "agent.said":
      return { ...call, transcript: [...call.transcript, lineOf(call, event)].slice(-MAX_LINES) };
    case "agent.interrupted":
      return { ...call, transcript: cut(call.transcript, data) };
    case "answer.recorded":
    case "answer.corrected":
      return { ...call, answers: withAnswer(call, event) };
    case "answer.rejected":
      if (data.gave_up) return { ...call, answers: withAnswer(call, event) };
      if (!sameStep) return call;
      return { ...call, question: { ...question, refused: [...question.refused, data.reason] } };
    case "turn.latency":
      return { ...call, latency: [...call.latency, { ...data, ts }].slice(-MAX_TURNS) };
    default:
      return call;
  }
}

/** One line of the transcript. `heard` stays null unless the caller cut the agent there. */
function lineOf(call, { type, seq, ts, data }) {
  const line = { seq, ts, lang: call.language, heard: null };
  const step = call.question?.step_id ?? null;
  if (type === "agent.said") { // it may offer the other language
    return {
      ...line, who: "agent", kind: data.kind, text: data.text, step_id: data.step_id,
      lang: data.language || line.lang,
    };
  }
  if (type === "keypad.input") {
    return {
      ...line, who: "caller", kind: "keys", text: data.digits, step_id: step,
      accepted: data.accepted,
    };
  }
  return {
    ...line, who: "caller", kind: "words", text: data.text, step_id: step,
    over_speech: data.over_speech,
  };
}

/** The transcript once the caller has cut in. `heard` is the beginning of the whole speech, which
 *  may cover several lines. Lines after the one that was cut were not heard at all. */
function cut(lines, { heard, kind, step_id: step }) {
  if (heard === null || kind === null) return lines; // private words, or nothing was being said
  let first = lines.length;
  while (first > 0 && lines[first - 1].who === "agent") first -= 1;
  let place = first; // when the caller spoke before these lines
  let part = "";
  for (let n = first; n < lines.length; n += 1) {
    if (lines[n].kind === kind && lines[n].step_id === step) {
      const found = endOf(heard, lines[n].text ?? "");
      if (found.length >= part.length) [place, part] = [n, found];
    }
  }
  return lines.map((line, n) => (n < place ? line : { ...line, heard: n === place ? part : "" }));
}

/** The longest beginning of `text` that ends `heard`. */
function endOf(heard, text) {
  for (let size = Math.min(heard.length, text.length); size > 0; size -= 1) {
    if (heard.endsWith(text.slice(0, size))) return text.slice(0, size);
  }
  return "";
}

/** The answers with a new one, or with a question that was given up. */
function withAnswer(call, { ts, data }) {
  const before = call.answers.find((a) => a.step_id === data.step_id);
  const label = data.label ?? "";
  const old = before ? before.label : data.old_label;
  let said = null;
  if (data.kind) said = (data.method === "dtmf" ? lastKeys : lastWords)(call.transcript);
  const answer = {
    step_id: data.step_id, kind: data.kind ?? "unclear", code: data.code ?? null,
    number: data.number ?? null, label, unit: data.unit ?? null, method: data.method ?? null,
    path: data.path ?? null, flags: data.flags ?? [], said,
    previous: [...(before?.previous ?? []), ...(old && old !== label ? [old] : [])],
    dropped: false, ts,
  };
  const dropped = data.dropped ?? [];
  const answers = call.answers.map(
    (a) => (dropped.includes(a.step_id) ? { ...a, dropped: true } : a));
  if (!before) return [...answers, answer];
  return answers.map((a) => (a.step_id === data.step_id ? answer : a));
}

function lastKeys(lines) {
  return lines.findLast((line) => line.kind === "keys")?.text ?? null;
}

/** What the caller said since the app last asked something. A reply of the model is not a new
 *  question: "Me and my three kids", "So four, right?", "Yes" is one answer. */
function lastWords(lines) {
  const said = [];
  for (const line of lines.toReversed()) {
    if (line.who === "caller") {
      if (line.kind === "words" && line.text) said.unshift(line.text);
    } else if (said.length && !["reply", "ack", "filler"].includes(line.kind)) {
      break;
    }
  }
  return said.join(" / ") || null;
}

// ----------------------------------------------------------------- 2. View

const PHASES = {
  opening: "Opening", consent: "Asking for consent", interview: "Interview",
  wrap_up: "Last corrections", closing: "Saying goodbye", closed: "Over",
};
const ENDINGS = {
  completed: "The interview is complete",
  refused: "The caller said no to the survey",
  stopped: "The caller asked to stop",
  hangup: "The caller hung up",
  silence: "There was no clear answer, so the app said goodbye",
  max_duration: "The time limit was reached",
  error: "A technical problem ended the call",
  restart: "The server restarted during the call",
};
const PATHS = { rules: "read by a simple rule", keypad: "by keypad" };
const FLAGS = {
  read_back: "said back and confirmed",
  approximate: "approximate",
  interpreted: "interpreted",
  barge_in: "cut in",
  question_cut: "question cut short",
  hors_plage_plausible: "unusual value",
};
const REFUSALS = {
  nothing_heard: "the caller has not said anything yet",
  quote_not_found: "the caller did not say these words",
  question_not_heard: "the caller had not heard the question",
  number_not_heard: "the caller did not say this number",
  alternatives: "the caller gave two answers",
  conflict: "the caller's words say something else",
  not_named: "the caller did not name this choice, so the app asks",
  unknown_code: "this is not one of the choices",
  need_number: "a number is needed",
  need_text: "words are needed",
  out_of_range: "the number is out of bounds",
  not_current: "this question is not the open one",
  not_answered: "this question has no answer to change",
  unchanged: "this is already the answer",
  unknown_step: "there is no such question",
  no_consent: "the caller has not agreed yet",
  closed: "the interview is over",
  silence: "the caller said nothing",
  bad_key: "this key is not one of the choices",
  not_understood: "the answer was not understood",
  model_down: "the model did not reply",
};
/** Short names for some codes of the food survey. The other codes read well as they are. */
const NAMES = {
  food_spend_week: "Food spending, last 7 days",
  ate_less: "Ate less or skipped a meal",
  cut_first: "Cut down on first",
  veg_days: "Days with fruit or vegetables",
  hardest_food: "Hardest to afford",
  meat_fish: "Meat or fish",
  fruit_veg: "Fruit or vegetables",
};
const LANGUAGES = { en: "in English", fr: "in French" };
const READERS = [["llm", "The model"], ["rules", "Simple rules"], ["keypad", "The keypad"]];
const HIDDEN = { TEL: "number", NOM: "name", EMAIL: "e-mail", ADRESSE: "address", ID: "id" };
const LETTER = /[\p{L}\p{N}]/u;

let state = EMPTY;
const view = {
  picked: null, // call chosen by the visitor; otherwise the newest one is shown
  erased: false, // the call on screen has just been deleted
  drawn: null, // call on screen
  follow: true, // the transcript stays at its last line, until the visitor scrolls up
  clock: 0, // clock of the server minus clock of this browser, in milliseconds
  scale: 2000, // right end of the time axis, in milliseconds
};

// -- small helpers --

const $ = (id) => document.getElementById(id);
const figure = (value) => value.toLocaleString("en-US", { maximumFractionDigits: 1 });
const ms = (value) => (value === null ? "none yet" : `${figure(value)} ms`);
const count = (n, one, many = `${one}s`) => `${figure(n)} ${n === 1 ? one : many}`;
const share = (value) => `${Math.min(100, (100 * value) / view.scale)}%`;
const write = (id, text) => { // a message already on screen is not read aloud again
  if ($(id).textContent !== text) $(id).textContent = text;
};
const readable = (text) => text.replace(
  /\[(TEL|NOM|EMAIL|ADRESSE|ID)\]/g, (_, mark) => `[${HIDDEN[mark]} hidden]`);

/** The name of a question or of a choice: "main_shop" is "Main shop". */
function plain(code) {
  const text = code.replaceAll("_", " ");
  return NAMES[code] ?? text.charAt(0).toUpperCase() + text.slice(1);
}

function duration(seconds) {
  const whole = Math.max(0, Math.floor(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

/** The time of a call where the visitor is, with the date when it is not today. */
function when(iso) {
  const date = new Date(iso);
  const today = date.toDateString() === new Date().toDateString();
  return date.toLocaleString("en-US", {
    ...(today ? {} : { month: "short", day: "numeric" }), hour: "numeric", minute: "2-digit",
  });
}

/** Nearest-rank percentile: always a time that was really measured. */
function percentile(values, part) {
  const ordered = [...values].sort((a, b) => a - b);
  return ordered[Math.max(0, Math.ceil(part * ordered.length) - 1)] ?? null;
}

/** A new element. Children are nodes or texts; empty ones are left out. */
function el(tag, attributes, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes ?? {})) {
    if (value !== null && value !== undefined && value !== false) node.setAttribute(name, value);
  }
  const parts = children.flat(Infinity);
  node.append(...parts.filter((c) => c !== null && c !== undefined && c !== ""));
  return node;
}

/** Positions go through the style object: the security policy of the page refuses style
 *  attributes. */
function place(node, values) {
  for (const [name, value] of Object.entries(values)) node.style.setProperty(name, value);
  return node;
}

/** One child per item, in order. A child is rebuilt only when its item has changed: what is
 *  already on screen does not move, does not lose the focus and is not read aloud again. */
function fill(parent, items, build) {
  const old = new Map([...parent.children].map((node) => [node.dataset.key, node]));
  let focus = null;
  const nodes = items.map((item) => {
    const look = JSON.stringify(item);
    const known = old.get(String(item.key));
    if (known?.look === look) return known;
    const node = build(item);
    node.dataset.key = item.key;
    node.look = look;
    if (known) node.classList.add("changed");
    if (known?.contains(document.activeElement)) focus = node;
    return node;
  });
  const wanted = new Set(nodes);
  for (const node of [...parent.children]) if (!wanted.has(node)) node.remove();
  nodes.forEach((node, n) => {
    if (parent.children[n] !== node) parent.insertBefore(node, parent.children[n] ?? null);
  });
  focus?.querySelector("button")?.focus();
}

// -- the phone number and the line --

function lineState({ server, limits }) {
  if (server?.status === "misconfigured") return ["shut", "The line is not connected yet."];
  if (server?.status !== "ready") return ["shut", "The line is closed for now."];
  if (!limits) return ["open", "The line is open."];
  const { active, max_concurrent: lines, calls_today: today, max_calls_day: most } = limits;
  if (limits.closed) { // every call of the day is taken, or the money of the day is spent
    return ["shut", "The line is closed for today. It opens again at midnight UTC."];
  }
  if (active >= lines) return ["busy", "All lines are busy. Please call back in a few minutes."];
  return ["open", `The line is open. ${active} of ${lines} lines in use, `
    + `${today} of ${most} calls today.`];
}

function drawInvite() {
  $("jump").hidden = !state.calls.some((call) => call.ended === null);
  if (!state.server) return;
  const phone = state.server.phone_display;
  fill($("number"), [{ key: "phone", phone }], () => (phone
    ? el("a", { href: `tel:${phone.replace(/[^\d+]/g, "")}` }, phone)
    : el("span", null, "The phone number will appear here when the line opens.")));
  const [kind, text] = lineState(state);
  $("line").className = `line-state ${kind}`;
  write("line", text);
  const { model } = state.server;
  if (model) write("made-with", `Built on Twilio ConversationRelay and Claude (${model}).`);
}

// -- the last calls --

const isKept = (answer) => !answer.dropped && answer.kind !== "unclear";

function shownCall() {
  const picked = state.calls.find((c) => c.call === view.picked);
  return picked ?? (view.erased ? null : state.calls[0] ?? null);
}

function pick(call) {
  view.picked = call;
  view.erased = false;
  draw();
}

function drawCalls(shown) {
  const steps = state.questionnaire?.steps ?? [];
  const items = state.calls.map((call) => {
    const kept = new Set(call.answers.filter(isKept).map((answer) => answer.step_id));
    return {
      key: call.call, at: when(call.started_at), lang: call.language, live: call.ended === null,
      dots: steps.map((step) => kept.has(step.step_id)), shown: call === shown,
    };
  });
  fill($("calls"), items, callNode);
  $("newest").hidden = !state.calls.length || shown === state.calls[0];
}

function callNode({ key, at, lang, live, dots, shown }) {
  const answers = count(dots.filter(Boolean).length, "answer");
  const label = [at, LANGUAGES[lang], live ? "live" : "", answers];
  const button = el(
    "button", {
      type: "button", "aria-label": label.filter(Boolean).join(", "),
      "aria-current": shown ? "true" : null,
    },
    el("span", null, at, live ? el("b", null, "live") : el("small", null, lang)),
    el("span", { class: "dots", "aria-hidden": "true" },
      dots.map((on) => el("i", { class: on ? "on" : null }))));
  button.addEventListener("click", () => pick(key));
  return el("li", null, button);
}

// -- what is said --

function talkNote(call) {
  if (!call) {
    if (view.erased) {
      return "This caller asked us to delete their answers. The call has left this page.";
    }
    return lineState(state)[0] === "shut" ? "No call to show yet."
      : "No call yet. Call the number above: what you say and what the interviewer answers will "
        + "appear here.";
  }
  if (call.mode !== "rules") return "";
  return state.server.model
    ? "The model stopped replying during this call. Simple rules and the keypad took over."
    : "No model is connected. This call runs on simple rules and the keypad.";
}

function lineItems(call) {
  const lines = call.transcript;
  const firstQuestion = lines.findIndex((line) => line.kind === "question");
  const items = lines.map((line, n) => {
    const before = n < firstQuestion || firstQuestion < 0;
    return {
      key: line.seq, who: line.who, kind: line.kind, lang: line.lang, text: line.text,
      heard: line.heard, accepted: line.accepted, before,
      over: !before && line.over_speech, // the opening cannot be cut
      at: duration((Date.parse(line.ts) - Date.parse(call.started_at)) / 1000),
      turn: n === 0 || lines[n - 1].who !== line.who,
    };
  });
  // This page was opened late in a long call: the server keeps the last lines only.
  if (lines.length && lines[0].kind !== "announcement") items.unshift({ key: "start" });
  return items;
}

/** Where to draw the cut. Never inside a word: the place is often an estimate. */
function cutPlace(text, heard) {
  let at = heard.length;
  while (at > 0 && LETTER.test(text.charAt(at - 1)) && LETTER.test(text.charAt(at))) at -= 1;
  return at;
}

function agentWords({ text, heard }) {
  if (text === null) return [el("span", { class: "not-shown" }, "(words not shown)")];
  const at = heard === null ? text.length : cutPlace(text, heard);
  if (!LETTER.test(text.slice(at))) return [readable(text)];
  return [
    readable(text.slice(0, at)), el("i", { class: "tick", "aria-hidden": "true" }),
    el("span", { class: "lost" }, el("span", { class: "sr" }, "Not heard: "),
      readable(text.slice(at))),
  ];
}

function callerWords({ kind, text, accepted, before }) {
  if (kind === "keys") { // a key that answers nothing may be a part of a number typed by mistake
    if (text === null) return [el("span", { class: "not-shown" }, "(a key that is not a choice)")];
    return [
      el("span", { class: "sr" }, "Pressed "), [...text].map((key) => el("kbd", null, key)),
      accepted ? null : el("span", { class: "not-shown" }, " not taken"),
    ];
  }
  if (text !== null) return [readable(text)];
  return [el("span", { class: "not-shown" },
    before ? "(not shown before the caller agrees)" : "(words not shown)")];
}

function lineNode(line) {
  if (line.key === "start") {
    return el("li", { class: "line not-shown" }, "(the beginning of this call is no longer shown)");
  }
  const agent = line.who === "agent";
  return el(
    "li", { class: `line ${line.who}${line.turn ? " turn" : ""}` },
    el("span", { class: "who" }, agent ? "Ndara" : "Caller",
      line.over ? el("span", { class: "over" }, " cuts in") : null),
    el("span", { class: "at" }, line.at),
    el("p", { lang: line.lang }, agent ? agentWords(line) : callerWords(line),
      line.kind === "reply" ? el("span", { class: "mark", lang: "en" }, "model") : null));
}

const atEnd = (box) => box.scrollHeight - box.scrollTop - box.clientHeight < 40;

/** The end of the transcript stays in view, also when the box changes height. */
function keepEnd() {
  const box = $("talk");
  if (view.follow) box.scrollTop = box.scrollHeight;
  $("latest").hidden = atEnd(box);
}

function drawTalk(call) {
  const box = $("talk");
  const other = view.drawn !== (call?.call ?? null);
  if (other) view.follow = true;
  box.setAttribute("aria-live", other ? "off" : "polite"); // do not read a whole call aloud
  const note = talkNote(call);
  write("talk-note", note);
  $("talk-note").hidden = !note;
  fill($("lines"), call ? lineItems(call) : [], lineNode);
  keepEnd();
  $("call-state").textContent = call ? callState(call) : "";
  view.drawn = call?.call ?? null;
  drawClock();
}

function callState({ ended, question, phase }) {
  if (ended) {
    const { reason, answered, total } = ended;
    // In a complete interview, a missing answer is a question that did not apply.
    const answers = reason === "completed" ? count(answered, "answer")
      : `${answered} of ${total} answers`;
    return `${ENDINGS[reason] ?? "The call is over"}. ${answers}.`;
  }
  return question ? `Question ${question.position} of ${question.total}` : PHASES[phase] ?? "";
}

function drawClock() {
  const call = shownCall();
  const running = call && (Date.now() + view.clock - Date.parse(call.started_at)) / 1000;
  $("call-time").textContent = call ? duration(call.ended?.duration_s ?? running) : "";
}

// -- what is written down --

function consentItem(call) {
  const row = {
    key: "consent", rank: "", name: "Consent",
    under: "Asked first. Nothing said before a yes is saved or shown.",
  };
  const given = call?.consent;
  if (given) {
    return {
      ...row, state: "kept", value: given.granted ? "agreed" : "said no",
      tags: [given.method === "dtmf" ? "by keypad" : "by voice"],
    };
  }
  if (!call) return { ...row, state: "next" };
  return call.ended ? { ...row, state: "none", value: "not given" } : { ...row, state: "open" };
}

function valueOf(answer) {
  if (answer.dropped) return "no longer applies";
  if (answer.kind === "unclear") return "no clear answer";
  if (answer.kind === "words") return answer.label ? "" : "words not shown";
  return [answer.label, answer.unit].filter(Boolean).join(" ");
}

function recordItems(steps, call) {
  const open = call && !call.ended ? call.question : null;
  const here = steps.findIndex((step) => step.step_id === open?.step_id);
  const over = call?.phase === "wrap_up" || call?.ended?.reason === "completed";
  return [consentItem(call), ...steps.map((step, n) => {
    const answer = call?.answers.find((a) => a.step_id === step.step_id);
    const row = {
      key: step.step_id, rank: n + 1, name: plain(step.step_id), under: step.text,
    };
    if (n === here && (!answer || answer.dropped)) {
      return {
        ...row, state: "open", under: open.text, lang: call.language,
        old: answer ? [...answer.previous, answer.label] : [],
        refused: open.refused.map((reason) => REFUSALS[reason] ?? plain(reason)),
      };
    }
    if (answer) {
      const words = answer.kind === "words" ? answer.label : answer.said;
      const cutShort = answer.flags.includes("question_cut"); // then "cut in" goes without saying
      const flags = answer.flags.filter((flag) => flag !== "barge_in" || !cutShort);
      return {
        ...row, state: isKept(answer) ? "kept" : "none", value: valueOf(answer), under: "",
        old: answer.dropped ? [...answer.previous, answer.label] : answer.previous,
        words: words || null, keys: answer.method === "dtmf", lang: call.language,
        tags: [PATHS[answer.path], ...flags.map((flag) => FLAGS[flag])].filter(Boolean),
      };
    }
    if (over || n < here) return { ...row, state: "none", value: "not asked", under: "" };
    if (call?.ended && call.consent?.granted) {
      return { ...row, state: "none", value: "not reached", under: "" };
    }
    return { ...row, state: "next" };
  })];
}

function rowNode(row) {
  const old = (row.old ?? []).filter(Boolean).map((label) => el("s", null, readable(label)));
  let under = row.under ? el("p", { class: "under", lang: row.lang }, row.under) : null;
  if (row.words) {
    under = row.keys
      ? el("p", { class: "under quote" }, "pressed ", [...row.words].map((k) => el("kbd", null, k)))
      : el("p", { class: "under quote", lang: row.lang }, `\u201c${readable(row.words)}\u201d`);
  }
  const tags = row.tags?.length ? el("p", { class: "tags" }, row.tags.join(", ")) : null;
  const isAnswer = row.state === "kept"; // the other values are words of this page, in English
  return el(
    "li", { class: `entry ${row.state}` },
    el("span", { class: "rank" }, String(row.rank)),
    el("span", { class: "name" }, row.name),
    old.length || row.value ? el("span", { class: "value", lang: isAnswer ? row.lang : null },
      old.length ? el("span", { class: "sr" }, "changed from ") : null, old,
      row.value ? el("b", null, readable(row.value)) : null) : null,
    under || tags ? el("div", { class: "below" }, under, tags) : null,
    row.refused?.length
      ? el("p", { class: "refused" }, `Not written yet: ${row.refused.at(-1)}.`) : null);
}

function drawRecord(call) {
  $("survey").textContent = state.questionnaire?.title ?? "";
  fill($("record"), recordItems(state.questionnaire?.steps ?? [], call), rowNode);
  placeCursor();
}

/** The red square stands on the line between the two columns, beside the open question. On a
 *  phone the line is horizontal, and the square goes from left to right. */
function placeCursor() {
  const rows = [...$("record").children];
  const at = rows.findIndex((row) => row.classList.contains("open"));
  $("cursor").hidden = at < 0;
  if (at < 0) return;
  place($("cursor"), {
    "--y": `${rows[at].offsetTop}px`, "--x": `${(100 * (at + 0.5)) / rows.length}%`,
  });
}

// -- response time --

function lastTurns() {
  const turns = state.calls.flatMap((call) => call.latency);
  return turns.sort((a, b) => (a.ts < b.ts ? -1 : 1)).slice(-200);
}

/** The last turn that the model read, because rules and keys take a few milliseconds only: as the
 *  main figure of the page, they would flatter us. */
function lastTurnNode({ turn, voice }) {
  if (!turn) return el("p", { class: "vide" }, "No turn has been measured yet.");
  const parts = turn.path !== "llm" ? [["our server, no model call", turn.server_ms, "ours"]] : [
    ["our server, before the model", turn.server_ms, "ours"],
    ["waiting for the model", turn.model_ms, "model"],
    [turn.rounds > 1 ? "checks, a second model call, first words" : "checks and first words",
      turn.output_ms, "ours"],
  ];
  const notes = [
    turn.filler ? "\u201cOne moment\u201d was said first." : "",
    turn.fallback ? "The backup model answered." : "",
    voice === null ? "" : `Twilio reported the voice after ${ms(voice)}.`,
  ];
  return el(
    "div", { class: "last-turn" },
    el("p", { class: "last-total" }, el("b", null, figure(turn.total_ms)), " ms",
      el("small", null, turn.path === "llm" ? "last turn read by the model" : "last turn")),
    el("div", null,
      place(el("div", { class: "parts", "aria-hidden": "true" }, parts.map(
        ([, time, kind]) => place(el("i", { class: kind }), { "--part": Math.max(time, 1) }))),
      { "--width": share(turn.total_ms) }),
      el("ul", { class: "part-list" }, parts.map(([name, time, kind]) => el(
        "li", { class: kind }, name, " ", el("b", null, ms(time))))),
      el("p", { class: "hint" }, notes.filter(Boolean).join(" "))));
}

function timeNode({ name, n, times, median, most, last, target }) {
  const marks = times.map((time) => place(el("i", { class: "turn-mark" }), { "--x": share(time) }));
  if (last !== null) marks.push(place(el("i", { class: "turn-mark now" }), { "--x": share(last) }));
  if (n) {
    marks.push(place(el("i", { class: "median-mark" }), { "--x": share(median) }));
    marks.push(place(el("i", { class: "most-mark" }), { "--x": share(most) }));
  }
  return el(
    "tr", { role: "row" },
    el("th", { role: "rowheader", scope: "row" }, name, el("small", null, count(n, "turn"))),
    el("td", { role: "cell", class: "plot", "data-name": name }, el("span", { class: "sr" },
      n ? `From ${ms(Math.min(...times))} to ${ms(Math.max(...times))}` : "No turn yet"),
    place(el("i", { class: "target-mark" }), { "--x": share(target) }), marks),
    el("td", { role: "cell", "data-label": "Median" }, ms(median)),
    el("td", { role: "cell", "data-label": "95% under" }, ms(most)));
}

function drawTimes() {
  const turns = lastTurns();
  const last = turns.at(-1) ?? null;
  const main = turns.findLast((turn) => turn.path === "llm") ?? last;
  const targets = state.latency?.targets ?? {};
  const target = targets.median_ms ?? 1100;
  const rows = READERS.map(([path, name]) => {
    const times = turns.filter((turn) => turn.path === path).map((turn) => turn.total_ms);
    return {
      key: path, name, n: times.length, times, median: percentile(times, 0.5),
      most: percentile(times, 0.95), last: last?.path === path ? last.total_ms : null, target,
    };
  });
  const longest = Math.max(main?.total_ms ?? 0, ...rows.map((row) => row.most ?? 0));
  view.scale = Math.min(6000, Math.max(2000, Math.ceil(longest / 500) * 500));
  const scale = view.scale;
  const step = scale > 3000 ? 1000 : 500;
  const marks = Array.from({ length: scale / step + 1 }, (_, n) => n * step)
    .filter((value) => value <= scale);

  fill($("last"), [{ key: "last", turn: main, voice: main?.speaking_ms ?? null, scale }],
    lastTurnNode);
  fill($("axis"), [
    ...marks.map((value) => ({ key: value, value, scale })),
    { key: "target", target, scale },
  ], (mark) => (mark.key === "target"
    ? place(el("i", { class: "goal" }, `our target ${ms(target)}`), { "--x": share(target) })
    : place(el("i", null, figure(mark.value)), { "--x": share(mark.value) })));
  fill($("times"), rows.map((row) => ({ ...row, scale })), timeNode);
  drawCounters(turns);
  if (targets.twilio_turn_gap_ms) $("turn-gap").textContent = figure(targets.twilio_turn_gap_ms);
  if (targets.twilio_mouth_to_ear_ms) {
    $("mouth-to-ear").textContent = figure(targets.twilio_mouth_to_ear_ms);
  }
}

function drawCounters(turns) {
  const total = (value) => turns.reduce((sum, turn) => sum + Number(value(turn)), 0);
  const tokens = total((turn) => turn.input_tokens);
  const cached = total((turn) => turn.cache_read_tokens);
  const of = `of the last ${count(turns.length, "turn")}`;
  const items = turns.length === 0 ? [] : [
    { key: "fillers", name: "\u201cOne moment\u201d first", n: total((t) => t.filler), of },
    { key: "second", name: "Second model call", n: total((t) => t.rounds > 1), of },
    { key: "fallback", name: "Backup model", n: total((t) => t.fallback), of },
    { key: "cache", name: "Read from the cache",
      n: tokens ? `${Math.round((100 * cached) / tokens)}%` : "none yet",
      of: "of the words sent to the model" },
  ];
  fill($("counters"), items, ({ name, n, of: base }) => el(
    "div", { class: "ch" }, el("span", { class: "ch-k" }, name),
    el("span", { class: "ch-v" }, String(n)), el("span", { class: "ch-s" }, base)));
}

/** The turn nearest to the pointer, in place of the legend. The table holds the same figures for
 *  everyone. */
function point(event) {
  const plot = event.target.closest(".plot");
  const row = plot && READERS.find(([, name]) => name === plot.dataset.name);
  const turns = row ? lastTurns().filter((turn) => turn.path === row[0]) : [];
  $("legend").hidden = turns.length > 0;
  $("pointed").hidden = turns.length === 0;
  if (!turns.length) return;
  const box = plot.getBoundingClientRect();
  const time = ((event.clientX - box.left) / box.width) * view.scale;
  const nearest = turns.reduce((best, turn) => (
    Math.abs(turn.total_ms - time) < Math.abs(best.total_ms - time) ? turn : best));
  const about = nearest.step_id ? `, on \u201c${plain(nearest.step_id)}\u201d` : "";
  $("pointed").textContent = `${ms(nearest.total_ms)}${about}, ${when(nearest.ts)}`;
}

// -- results --

function resultItems() {
  return (state.questionnaire?.steps ?? []).map((step) => {
    const found = state.results?.steps?.[step.step_id] ?? { n: 0 };
    return {
      key: step.step_id, question: step.text, n: found.n, median: found.median ?? null,
      counts: Object.entries(found.counts ?? {}), recent: found.recent ?? [],
      waiting: found.waiting ?? 0,
    };
  });
}

function resultNode({ question, n, median, counts, recent, waiting: unread }) {
  let answer = null;
  if (n && median !== null) answer = el("p", { class: "ch-v" }, figure(median));
  else if (n && counts.length) {
    answer = el("ul", { class: "bars" }, counts.map(([code, times]) => el(
      "li", null, el("span", null, plain(code)),
      place(el("i", { "aria-hidden": "true" }), { "--width": `${(100 * times) / n}%` }),
      el("b", null, figure(times)))));
  } else if (n && recent.length) {
    answer = el("ul", { class: "quotes" },
      recent.map((words) => el("li", null, `\u201c${readable(words)}\u201d`)));
  }
  const answers = n ? count(n, "answer") : "No answer yet";
  const more = unread ? `. ${figure(unread)} not quoted yet: a person reads them first` : "";
  return el("li", null, el("h3", null, question), answer,
    el("p", { class: "ch-s" }, n && median !== null ? `median of ${answers}` : answers + more));
}

function drawResults() {
  const calls = state.results?.calls ?? 0;
  $("results-n").textContent = calls
    ? `${count(calls, "caller")} agreed to take part.`
    : "They begin with the first caller who agrees to take part.";
  fill($("result-list"), resultItems(), resultNode);
}

// -- your words --

/** Whom to ask once a call is over, and what to tell them. */
function drawWords(call) {
  if (state.server?.contact) write("contact", state.server.contact);
  write("reference", call ? `${call.call} for the call on screen` : "it begins with c_");
}

// -- the whole page --

function draw() {
  const call = shownCall();
  drawInvite();
  drawWords(call);
  drawCalls(call);
  drawRecord(call);
  drawTalk(call); // after the record, which gives the box its height
  drawTimes();
  drawResults();
}

let waiting = null;

/** Events come in groups: draw once for all of them. */
function drawSoon() {
  waiting ??= setTimeout(() => {
    waiting = null;
    draw();
  }, 40);
}

// ----------------------------------------------------------------- 3. Feed

let source = null;
let failures = 0;

function setFeed(kind, text) {
  $("feed").className = `pouls ${kind}`;
  write("feed", text);
}

/** Load the snapshot, then follow the stream from its number. */
async function follow() {
  source?.close();
  try {
    const answer = await fetch("/api/live/state", { cache: "no-store" });
    if (!answer.ok) throw new Error(`state: ${answer.status}`);
    const now = Date.parse(answer.headers.get("date"));
    if (!Number.isNaN(now)) view.clock = now - Date.now();
    state = await answer.json();
  } catch {
    setFeed("off", "offline");
    retry();
    return;
  }
  draw();
  source = new EventSource(`/api/live/stream?since=${state.seq}`);
  source.addEventListener("open", () => {
    failures = 0;
    setFeed("on", "connected");
  });
  source.addEventListener("error", () => {
    setFeed("wait", "reconnecting");
    // After a network cut the browser tries again by itself. After a refusal it does not.
    if (source.readyState === EventSource.CLOSED) retry();
  });
  for (const type of TYPES) source.addEventListener(type, receive);
}

function retry() {
  source?.close();
  setTimeout(follow, Math.min(15000, 1000 * 2 ** failures));
  failures += 1;
}

function receive(message) {
  if (message.type === "resync") { // events are missing: load everything again
    retry();
    return;
  }
  const event = JSON.parse(message.data);
  if (event.type === "call.started") view.erased = false;
  if (event.type === "call.erased" && shownCall()?.call === event.call) {
    view.erased = true;
    view.picked = null;
  }
  state = applyEvent(state, event);
  drawSoon();
}

function start() {
  $("newest").addEventListener("click", () => pick(null));
  $("latest").addEventListener("click", () => {
    view.follow = true;
    keepEnd();
    $("talk").focus();
  });
  $("talk").addEventListener("scroll", () => {
    view.follow = atEnd($("talk"));
    $("latest").hidden = view.follow;
  });
  $("times").addEventListener("pointermove", point);
  $("times").addEventListener("pointerleave", () => {
    $("legend").hidden = false;
    $("pointed").hidden = true;
  });
  new ResizeObserver(placeCursor).observe($("record"));
  new ResizeObserver(keepEnd).observe($("talk"));
  setInterval(drawClock, 1000);
  follow();
}

if (typeof document !== "undefined") start();
else module.exports = { TYPES, EMPTY, applyEvent, cutPlace, lineState, percentile, recordItems };
