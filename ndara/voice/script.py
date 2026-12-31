"""Everything the app says, in both languages (design, sections 10 to 15).

No model text here, and no survey question either: those come from the questionnaire. Texts are
written for the ear, with numbers in words, because Twilio sends them to the voice as they are.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from .quantities import number_words
from .types import DeskReply, Lang, OpenQuestion, SpokenItem

HEARD_ENOUGH = 0.8
"""From this share of the question on, it is asked again in its short form (section 12.4)."""

_PHRASES: dict[str, dict[str, str]] = {
    # Acknowledgements. Neutral on purpose: an interviewer who approves of an answer biases the
    # next one.
    "ack_1": {"en": "Thank you.", "fr": "Merci."},
    "ack_2": {"en": "Got it.", "fr": "D'accord."},
    "ack_3": {"en": "Okay, noted.", "fr": "C'est noté."},
    "ack_skip": {"en": "No problem.", "fr": "Pas de problème."},
    "filler": {"en": "One moment.", "fr": "Un instant."},

    # Opening and consent
    "other_language_hint": {"en": "For English, press nine.",
                            "fr": "Pour le français, tapez neuf."},
    "early_answer": {
        "en": "Thank you. Now that you have heard everything: do you agree to take part?",
        "fr": "Merci. Maintenant que vous avez tout entendu : acceptez-vous de participer ?"},
    "consent_again": {"en": "So, do you agree to take part? Please say yes or no.",
                      "fr": "Alors, acceptez-vous de participer ? Dites oui ou non."},
    "consent_how": {
        "en": "You can say yes or no, or press one for yes, two for no.",
        "fr": "Vous pouvez dire oui ou non, ou taper un pour oui, deux pour non."},

    # During the questions
    "let_me_finish": {"en": "Let me finish the question.", "fr": "Je termine la question."},
    "not_understood": {"en": "Sorry, I didn't get that.",
                       "fr": "Pardon, je n'ai pas bien compris."},
    "out_of_range": {"en": "I can take a number from {low} to {high}.",
                     "fr": "Je peux noter un nombre de {low} à {high}."},
    "say_it": {"en": "Please say your answer.", "fr": "Dites votre réponse à voix haute."},
    "already_noted": {"en": "I already have that, thank you.", "fr": "C'est déjà noté, merci."},
    "still_there": {"en": "Are you still there?", "fr": "Vous êtes toujours là ?"},
    # Before a question answered by yes or no, where "yes" to "Are you still there?" would count
    # as an answer.
    "not_heard": {"en": "Sorry, I didn't hear you.", "fr": "Pardon, je ne vous ai pas entendu."},
    "glad": {"en": "Good, thank you.", "fr": "Très bien, merci."},
    # A choice that the model understood and the caller did not name. The same words for every
    # choice, so that nothing in them suggests an answer.
    "say_back": {"en": "So I'll note: {label}. Is that right?",
                 "fr": "Je note donc : {label}. C'est bien ça ?"},
    "technical_problem": {"en": "Sorry, I had a small technical problem.",
                          "fr": "Pardon, j'ai eu un petit problème technique."},
    "back_to_survey": {"en": "Let's get back to the survey.", "fr": "Revenons à l'enquête."},
    "why_generic": {"en": "It helps us understand how people cope with the cost of food.",
                    "fr": "Cela aide à comprendre comment chacun fait face au coût de la "
                          "nourriture."},
    "language_switched": {"en": "Okay, let's go on in English.",
                          "fr": "D'accord, continuons en français."},

    # Wrap-up
    "anything_to_change": {
        "en": "That was the last question. Would you like to change any answer? Yes or no?",
        "fr": "C'était la dernière question. Voulez-vous changer une réponse ? Oui ou non ?"},
    "anything_else": {"en": "Anything else to change?", "fr": "Autre chose à changer ?"},
    "which_answer": {"en": "Which answer would you like to change?",
                     "fr": "Quelle réponse voulez-vous changer ?"},
    "wrap_up_keys": {"en": "Press one to change an answer, or two to finish.",
                     "fr": "Tapez un pour changer une réponse, ou deux pour terminer."},

    # Given back to the caller before the goodbye
    "so_far": {
        "en": "Before you go: so far, {more} callers out of {total} say they pay more for the "
              "same food.",
        "fr": "Avant de partir : jusqu'ici, {more} appelants sur {total} disent payer plus cher "
              "pour la même nourriture."},

    # Endings
    "time_almost_over": {"en": "We have less than a minute left.",
                         "fr": "Il nous reste moins d'une minute."},
    "out_of_time": {
        "en": "We are out of time, so I have to stop here. Thank you for your answers. Goodbye.",
        "fr": "Le temps est écoulé, je dois m'arrêter ici. Merci pour vos réponses. Au revoir."},
    "goodbye_silence": {
        "en": "I can't hear anyone, so I am going to hang up. Thank you, and goodbye.",
        "fr": "Je n'entends personne, alors je vais raccrocher. Merci, et au revoir."},
    "goodbye_unclear": {
        "en": "I'm sorry, I did not get a clear answer, so we stop here. Thank you for calling, "
              "and goodbye.",
        "fr": "Désolé, je n'ai pas eu de réponse claire, alors on s'arrête là. Merci d'avoir "
              "appelé, et au revoir."},
    "goodbye_stopped": {"en": "Of course, we stop here. Thank you for your time, and goodbye.",
                        "fr": "Bien sûr, on s'arrête là. Merci pour votre temps, et au revoir."},
    "erased": {"en": "Your answers are deleted. Thank you for calling, and goodbye.",
               "fr": "Vos réponses sont effacées. Merci d'avoir appelé, et au revoir."},
    "restart": {
        "en": "Sorry, our system is restarting and I have to end this call. Please call back in "
              "a few minutes. Goodbye.",
        "fr": "Désolé, notre système redémarre et je dois terminer cet appel. Rappelez dans "
              "quelques minutes. Au revoir."},

    # Spoken by Twilio itself, outside the conversation
    "line_busy": {"en": "All our lines are busy. Please call back in a few minutes. Goodbye.",
                  "fr": "Toutes nos lignes sont occupées. Rappelez dans quelques minutes. "
                        "Au revoir."},
    "line_closed": {"en": "The line is closed for today. Thank you for calling, and goodbye.",
                    "fr": "La ligne est fermée pour aujourd'hui. Merci de votre appel, et au "
                          "revoir."},
    "connection_lost": {
        "en": "Sorry, we have a technical problem and this call has to end. Please call back in "
              "a few minutes. Goodbye.",
        "fr": "Désolé, un problème technique nous oblige à terminer cet appel. Rappelez dans "
              "quelques minutes. Au revoir."},

    # Pieces of the keypad menu and of the list of choices
    "menu_first": {"en": "Press {key} for {label}", "fr": "Tapez {key} pour {label}"},
    "menu_next": {"en": "{key} for {label}", "fr": "{key} pour {label}"},
    "menu_number": {"en": "Type the number on your keypad, then press the pound key.",
                    "fr": "Tapez le nombre sur votre clavier, puis la touche dièse."},
    "menu_one_digit": {"en": "Press a key from {low} to {high}.",
                       "fr": "Tapez un chiffre de {low} à {high}."},
    "menu_skip": {"en": "If you prefer not to answer, press the pound key.",
                  "fr": "Si vous préférez ne pas répondre, tapez dièse."},
    "menu_skip_number": {"en": "If you prefer not to answer, press the pound key alone.",
                         "fr": "Si vous préférez ne pas répondre, tapez dièse tout seul."},
    "choices": {"en": "The choices are: {choices}.", "fr": "Les choix sont : {choices}."},
    "choices_yes_no": {"en": "You can say yes, no, or skip.",
                       "fr": "Vous pouvez dire oui, non, ou passer."},
    "choices_open": {"en": "Any food, in your own words.",
                     "fr": "N'importe quel aliment, avec vos mots."},
    "or": {"en": "or", "fr": "ou"},
}


def phrase(key: str, lang: Lang, /, **values: str) -> str:
    """One text of the app. KeyError for an unknown key. `values` may hold a {key} of the keypad."""
    text = _PHRASES[key][lang]
    return text.format(**values) if values else text


def _listed(parts: list[str], lang: Lang) -> str:
    """ "a, b, or c"."""
    if len(parts) < 2:
        return "".join(parts)
    comma = "," if lang == "en" and len(parts) > 2 else ""
    return f"{', '.join(parts[:-1])}{comma} {phrase('or', lang)} {parts[-1]}"


SHARE_BACK_STEP, SHARE_BACK_OPTION = "price_change", "more"
SHARE_BACK_FROM = 5
"""With fewer answers than this, a share says nothing."""


def so_far(counts: Mapping[str, int], lang: Lang) -> str:
    """What the callers have said, for the one who is leaving. Empty when there is too little."""
    total, more = sum(counts.values()), counts.get(SHARE_BACK_OPTION, 0)
    if total < SHARE_BACK_FROM or more < 2:
        return ""
    return phrase("so_far", lang, more=number_words(more, lang),
                  total=number_words(total, lang))


def out_of_range(question: OpenQuestion, lang: Lang) -> str:
    """The numbers that the open question accepts."""
    return phrase("out_of_range", lang, low=number_words(question.minimum or 0, lang),
                  high=number_words(question.maximum or 0, lang))


def _one_digit(question: OpenQuestion) -> bool:
    return question.maximum is not None and question.maximum < 10


def keypad_menu(question: OpenQuestion, lang: Lang) -> str:
    """How to answer the open question with the keys, spoken."""
    if question.type == "open_short":
        return f"{phrase('say_it', lang)} {phrase('menu_skip', lang)}"
    if question.type == "numeric":
        if _one_digit(question):
            keys = phrase("menu_one_digit", lang, low=number_words(question.minimum or 0, lang),
                          high=number_words(question.maximum or 0, lang))
            return f"{keys} {phrase('menu_skip', lang)}"
        return f"{phrase('menu_number', lang)} {phrase('menu_skip_number', lang)}"
    entries = [(o["dtmf"], o["label"]) for o in question.options if o.get("dtmf")]
    parts = [phrase("menu_first" if n == 0 else "menu_next", lang,
                    key=number_words(float(key), lang), label=label)
             for n, (key, label) in enumerate(entries)]
    return f"{_listed(parts, lang)}. {phrase('menu_skip', lang)}"


def _choices(question: OpenQuestion, lang: Lang) -> str:
    if question.type == "yes_no":
        return phrase("choices_yes_no", lang)
    if question.type == "numeric":
        return out_of_range(question, lang)
    if question.type == "open_short":
        return phrase("choices_open", lang)
    return phrase("choices", lang, choices=_listed([o["label"] for o in question.options], lang))


def question_item(question: OpenQuestion, *,
                  form: Literal["full", "short", "choices", "keypad"], lang: Lang) -> SpokenItem:
    """The open question, ready to be spoken. Always the text of the questionnaire."""
    text = {
        "full": lambda: question.text,
        "short": lambda: question.short_text,
        "choices": lambda: f"{question.short_text} {_choices(question, lang)}",
        "keypad": lambda: f"{question.short_text} {keypad_menu(question, lang)}",
    }[form]()
    return SpokenItem("question", text, step_id=question.step_id)


def notice(key: str, lang: Lang, /, **values: Any) -> SpokenItem:
    return SpokenItem("notice", phrase(key, lang, **values))


def closing(text: str) -> SpokenItem:
    """The goodbye. The caller cannot cut it: they would hear only half of it before the end."""
    return SpokenItem("closing", text, interruptible=False)


def acknowledgement(reply: DeskReply, lang: Lang) -> str:
    if reply.recorded is None:                         # the agreement to take part
        return phrase("ack_1", lang)
    if reply.recorded.kind in ("refused", "dont_know"):
        return phrase("ack_skip", lang)
    if reply.previous is not None:                     # a correction: say that it was taken
        return phrase("ack_3", lang)
    # After the last answer comes the goodbye, which says thank you itself.
    turn = reply.question.position if reply.question else 1
    return phrase(f"ack_{1 + turn % 3}", lang)


def after(reply: DeskReply, *, lead: str, lang: Lang, question_fraction: float = 0.0,
          wrap_up: bool = True) -> tuple[SpokenItem, ...]:
    """What the app says once the engine has accepted something: `lead` (or a fixed
    acknowledgement), then the next question, the wrap-up or the goodbye."""
    items = [SpokenItem("ack", lead or acknowledgement(reply, lang))]
    if reply.question is not None:
        short = reply.same_question and question_fraction >= HEARD_ENOUGH
        items.append(question_item(reply.question, form="short" if short else "full", lang=lang))
    elif wrap_up:
        items.append(notice("anything_to_change" if reply.previous is None else "anything_else",
                            lang))
    else:
        items.append(closing(reply.closing_text))
    return tuple(items)
