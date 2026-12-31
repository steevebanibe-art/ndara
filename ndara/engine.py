"""Moteur d'entretien : la machine à états d'un appel NDARA.

Séquence imposée, dans cet ordre, sans exception :

    1. ANNONCE      — « je suis une intelligence artificielle »  (jamais facultatif)
    1bis. CALIBRAGE — au téléphone seulement, et seulement si le questionnaire
                      l'a fait traduire et synthétiser. Un tour d'essai à
                      valeur statistique NULLE : « si vous m'entendez, appuyez
                      sur une touche, ou dites oui après le signal ». Rien
                      n'est collecté, aucun tour n'est écrit ; on apprend
                      seulement au répondant le geste qu'on lui demandera
                      vingt fois, et on mesure laquelle de ses deux voies
                      fonctionne AVANT de lui demander un consentement.
    2. CONSENTEMENT 1 — participer à l'enquête
    3. CONSENTEMENT 2 — verser l'enregistrement au corpus public
                        → REFUSABLE SANS CONSÉQUENCE : la personne participe
                          quand même et reçoit la même incitation.
    4. QUESTIONS
    5. REMERCIEMENT + code de retrait

Le refus du consentement 1 met fin à l'appel immédiatement.
Le refus du consentement 2 n'a qu'un seul effet technique : aucun fichier
audio n'est écrit sur le disque. Rien d'autre ne change.
"""
from __future__ import annotations

import math
import random
import string
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .coding import Coder, CodingResult, RulesCoder, normalize
from .corpus import CorpusWriter, redact_text
from .models import (
    CODE_DONTKNOW,
    CODE_REFUSED,
    CODE_SKIPPED,
    CODE_UNCLEAR,
    AnswerMethod,
    Channel,
    Consent,
    Disposition,
    Interview,
    Turn,
    hash_msisdn,
    new_id,
    utcnow,
)
from .questionnaire import Questionnaire, Step
from .storage import Store

CONSENT_STEPS = ("__announce__", "__consent_survey__", "__consent_corpus__")

CODE_NUMBER = "__num__"
CODE_VERBATIM = "__verbatim__"


@dataclass
class Prompt:
    """Ce que le canal (web ou téléphone) doit restituer au répondant."""

    kind: str                     # announce | consent | question | end
    step_id: str
    text: str                     # libellé FIXE, issu du questionnaire
    audio_url: str | None = None  # audio pré-synthétisé si disponible
    options: list[dict[str, Any]] = field(default_factory=list)
    allow_voice: bool = True
    allow_dtmf: bool = False
    input_type: str = "choice"    # choice | number | open | consent | none
    unit: str | None = None
    progress: float = 0.0
    done: bool = False
    interview_id: str | None = None
    note: str | None = None       # message d'accompagnement (relance, accusé)
    note_audio_url: str | None = None
    """Le même message, en voix de studio.

    Une relance dite par la voix de secours du canal, au milieu d'un entretien
    mené en voix de studio, s'entend immédiatement : la machine se dénonce au
    moment précis où le répondant hésite déjà. Les relances font partie des
    libellés pré-synthétisés, il suffisait de dire lequel."""

    invite_text: str = ""
    invite_audio_url: str | None = None
    """Le passage de tour : ce qu'on demande, et par quel geste.

    Dernier segment dit avant l'écoute, toujours le même, toujours à la même
    place : « Appuyez sur le chiffre de votre réponse, ou dites-la après le
    signal. » Le canal téléphonique y ajoute le signal lui-même.

    C'est la pièce qui manquait, et son absence n'était pas un défaut de
    confort. Rien, ni à l'écran ni dans l'oreille, ne disait au répondant que
    c'était son tour : il répondait pendant la phrase, n'était pas entendu,
    recevait une relance, et raccrochait. Ce qui se perdait là n'était pas de
    l'agrément, c'était le taux de réponse, donc la valeur statistique de tout
    ce que NDARA produit.

    Une enquête ougandaise sur les abandons en serveur vocal (Oxford Open
    Digital Health, 2025) chiffre la cause : 25,4 % des abandons déclarent
    n'avoir pas compris la consigne, contre moins de 1 % pour la qualité
    sonore. Le problème est une question de CONSIGNE avant d'être une question
    de signal — d'où le fait que ce champ porte une phrase, et pas seulement
    un bip.

    Facultatif : un questionnaire qui ne l'a pas fait traduire et synthétiser
    n'en reçoit aucun, et l'appel se déroule comme avant."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "step_id": self.step_id, "text": self.text,
            "audio_url": self.audio_url, "options": self.options,
            "allow_voice": self.allow_voice, "allow_dtmf": self.allow_dtmf,
            "input_type": self.input_type, "unit": self.unit,
            "progress": round(self.progress, 3), "done": self.done,
            "interview_id": self.interview_id, "note": self.note,
            "note_audio_url": self.note_audio_url,
            "invite_text": self.invite_text,
            "invite_audio_url": self.invite_audio_url,
        }


class AnswerRejected(ValueError):
    """The engine refuses. Nothing was written.

    `reason` is one of: closed, not_announced, already_consented, no_consent, unknown_step,
    not_current, unknown_code, need_number, out_of_range, need_text, not_answered, unchanged,
    unknown_language.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Correction:
    """What changed when a caller corrected an earlier answer."""

    step_id: str
    old: Turn                            # as it was before the correction
    new: Turn
    reopened: tuple[str, ...]
    dropped: tuple[str, ...]
    prompt: Prompt                       # what to ask now


class InterviewEngine:
    def __init__(self, store: Store, questionnaire: Questionnaire,
                 coder: Coder | None = None, corpus: CorpusWriter | None = None, *,
                 offer_corpus: bool = True) -> None:
        self.store = store
        self.q = questionnaire
        self.coder = coder or RulesCoder()
        self.corpus = corpus or CorpusWriter(store)
        self.offer_corpus = offer_corpus
        """False on a line that receives no audio: the recording consent is then never asked.
        "Never asked" is kept apart from "refused" (`meta["corpus_offered"]`)."""

    # ------------------------------------------------------------------
    # Démarrage
    # ------------------------------------------------------------------

    def start(self, *, language: str, stratum: str, channel: str = Channel.WEB.value,
              msisdn: str | None = None, respondent_hash: str | None = None,
              trial: bool = False, reference: str = "") -> Prompt:
        if language not in self.q.languages:
            language = self.q.languages[0]
        rhash = respondent_hash or (hash_msisdn(msisdn) if msisdn else new_id("anon"))
        iv = Interview(
            id=new_id("iv"),
            questionnaire_id=self.q.id,
            language=language,
            channel=channel,
            respondent_hash=rhash,
            stratum=stratum,
            consent_version=self.q.consent_version,
        )
        if trial:                        # same marks as the test calls of web/server.py
            iv.meta["essai"] = True
            iv.flags = [*iv.flags, "essai"]
        if not self.offer_corpus:
            iv.meta["corpus_offered"] = False
        if reference:                    # the name of the call on a public page, never the caller's
            iv.meta["reference"] = reference
        self.store.save_interview(iv)
        self.store.log("interview_started", iv.id, stratum=stratum, language=language,
                       channel=channel)
        return self._announce_prompt(iv)

    # ------------------------------------------------------------------
    # Étapes de consentement
    # ------------------------------------------------------------------

    def _audio(self, key: str, language: str) -> str:
        """Adresse du libellé pré-synthétisé.

        L'annonce et les deux consentements sont les phrases qui engagent le
        répondant : elles doivent être entendues dans la même voix que le
        reste, pas lues par la synthèse du navigateur. Si le fichier n'existe
        pas, le client retombe tout seul sur la voix du navigateur.
        """
        return f"/audio/{self.q.audio_dir_id()}/{language}/{key}.mp3"

    def _announce_prompt(self, iv: Interview) -> Prompt:
        return Prompt(
            kind="announce",
            step_id="__announce__",
            text=self.q.prompt("announce", iv.language),
            audio_url=self._audio("announce", iv.language),
            input_type="none",
            allow_voice=False,
            interview_id=iv.id,
            progress=0.0,
        )

    # ------------------------------------------------------------------
    # Le passage de tour
    # ------------------------------------------------------------------

    def _poser_invite(self, p: Prompt, iv: Interview) -> Prompt:
        """Colle à l'invite le geste attendu, dans la voix de studio.

        Trois formulations seulement, réutilisées partout : aucun coût de
        synthèse par question, et surtout une convention STABLE. Un répondant
        n'apprend pas une règle qui change de forme à chaque tour.

        LE CLAVIER EST NOMMÉ EN PREMIER, ET CE N'EST PAS UN DÉTAIL DE STYLE.
        Patel et al. (Stanford, CHI 2009-2010, Avaaj Otalo, 51 agriculteurs
        suivis sept mois) : le clavier a été préféré à la voix chaque semaine
        du pilote, et le taux d'achèvement de tâche y est significativement
        supérieur. Au Cameroun s'y ajoute un atout déjà payé par quelqu'un
        d'autre : *126# et les menus USSD des opérateurs ont entraîné la
        population entière, y compris analphabète, à la séquence « écouter une
        liste, appuyer sur un chiffre ». C'est le seul modèle mental
        d'interface que toute la cible partage. La voix reste offerte partout
        — elle est indispensable aux questions ouvertes et au corpus — mais
        elle cesse d'être la voie annoncée en tête.
        """
        if p.input_type == "number":
            cle = "invite_nombre"
        elif p.allow_dtmf and p.options:
            cle = "invite_touches"
        elif p.allow_voice:
            cle = "invite_parole"
        else:
            return p
        texte = self.q.prompt_optionnel(cle, iv.language)
        if texte is None:
            return p
        p.invite_text = texte
        p.invite_audio_url = self._audio(cle, iv.language)
        return p

    # ------------------------------------------------------------------
    # Tour de calibrage
    # ------------------------------------------------------------------

    def _calibrage_disponible(self, iv: Interview) -> bool:
        return self.q.prompt_optionnel("calibrage", iv.language) is not None

    def _calibrage_requis(self, iv: Interview) -> bool:
        """Un tour d'essai, au téléphone seulement, et une seule fois.

        Sur le web il n'a aucun sens : l'écran montre les boutons, le geste est
        visible. Au téléphone rien n'est visible, et c'est le seul dispositif
        dont l'efficacité est documentée à grande échelle — Viamo a constaté,
        en pré-testant son service 3-2-1 pays par pays, un manque de
        familiarité avec le clavier dans un menu vocal, et a fait du module qui
        l'enseigne une brique standard de ses déploiements.
        """
        return (iv.channel == Channel.PHONE.value
                and self._announced(iv)
                and not iv.meta.get("calibrage")
                and self._calibrage_disponible(iv))

    def _calibrage_prompt(self, iv: Interview, note: str = "") -> Prompt:
        """Le seul tour de l'appel dont la réponse n'est pas une donnée.

        Il ne demande rien de personnel, il ne précède aucun engagement, et
        rien de ce qui y est dit n'entre dans un `Turn` ni dans le
        dénominateur du taux de réponse. Il précède le consentement, et c'est
        volontaire : quelqu'un qui ne sait pas encore comment on répond ne peut
        pas consentir valablement. Il ne déplace pas l'annonce d'intelligence
        artificielle, qui reste la toute première phrase de l'appel.
        """
        p = Prompt(
            kind="calibrage",
            step_id="__calibrage__",
            text=self.q.prompt("calibrage", iv.language),
            audio_url=self._audio("calibrage", iv.language),
            input_type="consent",
            allow_voice=True,
            allow_dtmf=True,
            options=[
                {"code": "yes", "dtmf": "1",
                 "label": self.q.prompt("yes_label", iv.language)},
                {"code": "no", "dtmf": "2",
                 "label": self.q.prompt("no_label", iv.language)},
            ],
            interview_id=iv.id,
            progress=0.02,
        )
        if note:
            p.note = self.q.prompt(note, iv.language)
            p.note_audio_url = self._audio(note, iv.language)
        return self._poser_invite(p, iv)

    def _lire_calibrage(self, iv: Interview, *, text: str | None,
                        dtmf: str | None) -> Prompt:
        """Ce qui est mesuré ici n'est pas une compréhension, c'est un passage.

        On ne cherche pas à savoir si le répondant a dit « oui ». On cherche à
        savoir si sa voix arrive transcrite et si ses touches arrivent, avant
        de bâtir tout un entretien sur une voie qui ne passe pas. N'importe
        quelle touche compte, n'importe quel mot compte. Rien n'est deviné :
        on note ce qui est arrivé, y compris quand rien n'arrive.
        """
        essais = int(iv.meta.get("calibrage_essais") or 0) + 1
        iv.meta["calibrage_essais"] = essais
        if dtmf:
            modalite = "dtmf"
        elif (text or "").strip():
            modalite = "voix"
        else:
            modalite = "aucune"

        if modalite == "aucune" and essais < 2:
            # Une seule insistance, et elle ne redemande pas la même chose :
            # elle réduit la demande au geste le plus sûr.
            self.store.save_interview(iv)
            self.store.log("calibrage_sans_reponse", iv.id, essai=essais)
            return self._calibrage_prompt(iv, note="calibrage_clavier")

        iv.meta["calibrage"] = modalite
        self.store.save_interview(iv)
        self.store.log("calibrage", iv.id, modalite=modalite, essais=essais)

        p = self._consent_prompt(iv, "survey")
        cle = "calibrage_ok" if modalite != "aucune" else "calibrage_repli"
        if self.q.prompt_optionnel(cle, iv.language) is not None:
            p.note = self.q.prompt(cle, iv.language)
            p.note_audio_url = self._audio(cle, iv.language)
        return p

    def _consent_prompt(self, iv: Interview, which: str) -> Prompt:
        key = "consent_survey" if which == "survey" else "consent_corpus"
        return self._poser_invite(Prompt(
            kind="consent",
            step_id=f"__consent_{which}__",
            text=self.q.prompt(key, iv.language),
            audio_url=self._audio(key, iv.language),
            input_type="consent",
            allow_voice=True,
            allow_dtmf=True,
            options=[
                {"code": "yes", "dtmf": "1",
                 "label": self.q.prompt("yes_label", iv.language)},
                {"code": "no", "dtmf": "2",
                 "label": self.q.prompt("no_label", iv.language)},
            ],
            interview_id=iv.id,
            progress=0.05 if which == "survey" else 0.08,
        ), iv)

    # ------------------------------------------------------------------
    # Soumission d'une réponse
    # ------------------------------------------------------------------

    def submit(self, interview_id: str, *, text: str | None = None,
               dtmf: str | None = None, audio_bytes: bytes | None = None,
               audio_ext: str = "webm", asr_confidence: float | None = None,
               duration_ms: int | None = None) -> Prompt:
        iv = self.store.get_interview(interview_id)
        if iv is None:
            raise KeyError(f"Entretien inconnu : {interview_id}")
        if iv.disposition not in (Disposition.IN_PROGRESS.value,):
            return self._end_prompt(iv)

        # -- 1. Annonce : simple accusé, aucune donnée collectée --
        if iv.consent_survey == Consent.PENDING.value and iv.cursor == 0 and not self._announced(iv):
            iv.meta["announced_at"] = utcnow()
            self.store.save_interview(iv)
            if self._calibrage_requis(iv):
                return self._calibrage_prompt(iv)
            return self._consent_prompt(iv, "survey")

        # -- 1bis. Tour de calibrage : on apprend le geste avant de demander --
        #
        # Placé ici, et pas ailleurs : après l'annonce, qui reste la première
        # phrase de l'appel, et avant le consentement, parce qu'un accord
        # donné par quelqu'un qui ne sait pas encore comment on répond n'a pas
        # la valeur qu'on lui prête. Aucun `Turn` n'est écrit : ce tour ne
        # produit pas d'observation et ne doit peser sur aucun dénominateur.
        if self._calibrage_requis(iv):
            return self._lire_calibrage(iv, text=text, dtmf=dtmf)

        # -- 2. Consentement à l'enquête --
        if iv.consent_survey == Consent.PENDING.value:
            granted = self._read_consent(text, dtmf, iv.language)
            if granted is None:
                p = self._consent_prompt(iv, "survey")
                p.note = self.q.prompt("relance_dtmf", iv.language)
                p.note_audio_url = self._audio("relance_dtmf", iv.language)
                p.allow_dtmf = True
                return p
            if not granted:
                iv.consent_survey = Consent.REFUSED.value
                iv.disposition = Disposition.REFUSAL.value
                iv.ended_at = utcnow()
                self.store.save_interview(iv)
                self.store.log("consent_survey_refused", iv.id)
                return self._refusal_prompt(iv)
            iv.consent_survey = Consent.GRANTED.value
            self.store.save_interview(iv)
            self.store.log("consent_survey_granted", iv.id)
            if not self._corpus_offered(iv):
                return self._next_prompt(iv)
            return self._consent_prompt(iv, "corpus")

        # -- 3. Consentement au corpus (refusable sans conséquence) --
        if iv.consent_corpus == Consent.PENDING.value and self._corpus_offered(iv):
            granted = self._read_consent(text, dtmf, iv.language)
            if granted is None:
                p = self._consent_prompt(iv, "corpus")
                p.note = self.q.prompt("relance_dtmf", iv.language)
                p.note_audio_url = self._audio("relance_dtmf", iv.language)
                return p
            iv.consent_corpus = (Consent.GRANTED.value if granted else Consent.REFUSED.value)
            self.store.save_interview(iv)
            self.store.log("consent_corpus", iv.id, granted=bool(granted))
            nxt = self._next_prompt(iv)
            nxt.note = self.q.prompt("consent_corpus_ack", iv.language)
            nxt.note_audio_url = self._audio("consent_corpus_ack", iv.language)
            return nxt

        # -- 4. Questions --
        return self._handle_answer(iv, text=text, dtmf=dtmf, audio_bytes=audio_bytes,
                                   audio_ext=audio_ext, asr_confidence=asr_confidence,
                                   duration_ms=duration_ms)

    def _announced(self, iv: Interview) -> bool:
        return bool(iv.meta.get("announced_at"))

    def _corpus_offered(self, iv: Interview) -> bool:
        return self.offer_corpus and iv.meta.get("corpus_offered") is not False

    def _read_consent(self, text: str | None, dtmf: str | None, lang: str) -> bool | None:
        if dtmf in ("1", "2"):
            return dtmf == "1"
        if not text:
            return None
        res = RulesCoder().code_answer(
            Step(id="c", type="yes_no", text={lang: ""},
                 options=_yes_no_options()), text, lang)
        if res.code == "yes":
            return True
        if res.code == "no" or res.code == CODE_REFUSED:
            return False
        return None

    # ------------------------------------------------------------------
    # Traitement d'une réponse à une question
    # ------------------------------------------------------------------

    def _handle_answer(self, iv: Interview, *, text, dtmf, audio_bytes,
                       audio_ext, asr_confidence, duration_ms) -> Prompt:
        step = self._current_step(iv)
        if step is None:
            return self._finish(iv)

        seq = len(self.store.turns(iv.id))
        prior = [t for t in self.store.turns(iv.id) if t.step_id == step.id]
        relances = prior[-1].relances if prior else 0

        # Une transcription reste une transcription, que le moteur tourne sur
        # le serveur ou dans le navigateur du répondant : dès qu'une confiance
        # de reconnaissance accompagne le texte, le tour est une réponse parlée
        # et non une saisie. Le nom du moteur est affiché à l'écran, jamais
        # deviné, et rien n'est jamais inventé faute de moteur.
        method = AnswerMethod.DTMF.value if dtmf else (
            AnswerMethod.VOICE.value if (audio_bytes or asr_confidence is not None)
            else AnswerMethod.TEXT.value)

        # Rien n'est arrivé du tout : ni texte, ni touche, ni son.
        rien_recu = not (text or "").strip() and not dtmf and not audio_bytes

        # Repli clavier : la modalité est certaine, on ne passe pas par le codeur.
        if dtmf:
            opt = step.option_by_dtmf(dtmf)
            if opt:
                res = CodingResult(opt.code, confidence=1.0, coder="dtmf")
            elif step.type == "numeric":
                res = CodingResult("__num__", value_num=float(dtmf), confidence=1.0, coder="dtmf")
            else:
                res = CodingResult(CODE_UNCLEAR, coder="dtmf")
        else:
            res = self.coder.code_answer(step, text or "", iv.language)

        # Relance : libellé fixe, jamais généré. Dernière relance = passage au clavier.
        if res.code == CODE_UNCLEAR and relances < step.max_relances:
            turn = Turn(interview_id=iv.id, step_id=step.id, seq=seq,
                        answered_at=utcnow(), duration_ms=duration_ms,
                        raw_text=redact_text(text or ""), code=CODE_UNCLEAR,
                        confidence=res.confidence, asr_confidence=asr_confidence,
                        method=method, relances=relances + 1,
                        flags=res.flags + ["relance", *(["silence"] if rien_recu else [])])
            self.store.save_turn(turn)
            last = (relances + 1) >= step.max_relances

            # « Rien n'est arrivé » et « je n'ai pas compris » ne sont pas la
            # même panne, et les confondre fait mentir la machine.
            #
            # Twilio ne dit jamais qu'il n'a pas reconnu. Mais il dit autre
            # chose, qui suffit : avec `actionOnEmptyResult`, un tour où
            # personne n'a été entendu revient SANS `SpeechResult` et sans
            # `Digits`, là où une parole mal transcrite revient avec un texte.
            # La distinction est donc lisible sans rien inventer.
            #
            # Elle compte parce que les deux cas appellent des mots opposés.
            # Dire « je n'ai pas bien compris » à quelqu'un qui a parlé
            # PENDANT la question — le cas le plus fréquent, et le point de
            # départ de tout ce chantier — est faux : il n'y avait rien à
            # comprendre. Ce qu'il faut lui dire, c'est quand parler.
            if last:
                cle = "relance_dtmf"
            elif rien_recu and self.q.prompt_optionnel("relance_silence", iv.language):
                cle = "relance_silence"
            else:
                cle = "relance_unclear"

            # Une relance ne reprend pas tout depuis le début. Le répondant a
            # entendu le préambule ; il lui manque les modalités. La forme
            # brève sert aux relances intermédiaires ; la DERNIÈRE rejoue la
            # question entière, parce que c'est elle qui énumère les touches
            # et que c'est vers le clavier qu'on bascule.
            p = self._prompt_for_step(iv, step, court=not last)
            p.note = self.q.prompt(cle, iv.language)
            p.note_audio_url = self._audio(cle, iv.language)
            p.allow_dtmf = last or p.allow_dtmf
            return self._poser_invite(p, iv)

        audio_path = None
        if audio_bytes and iv.consent_corpus == Consent.GRANTED.value and step.corpus_eligible:
            audio_path = self.corpus.store_audio(iv, step, audio_bytes, audio_ext)

        turn = Turn(
            interview_id=iv.id, step_id=step.id, seq=seq, answered_at=utcnow(),
            duration_ms=duration_ms, raw_text=redact_text(text or ""),
            code=res.code, value_num=res.value_num, confidence=res.confidence,
            asr_confidence=asr_confidence, method=method, relances=relances,
            audio_path=audio_path, flags=res.flags,
        )
        self.store.save_turn(turn)

        if audio_path:
            self.corpus.register(iv, step, turn)

        if res.code == CODE_REFUSED and step.id in ("region", "sex", "age_group"):
            self.store.log("refusal_on_key_var", iv.id, step=step.id)

        iv.cursor = self._index_of(step) + 1
        self.store.save_interview(iv)
        return self._next_prompt(iv)

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------

    def _index_of(self, step: Step) -> int:
        return next(i for i, s in enumerate(self.q.steps) if s.id == step.id)

    def _current_step(self, iv: Interview) -> Step | None:
        idx = iv.cursor
        codes = self._codes(iv)
        closed = self._closed_steps(iv)
        while idx < len(self.q.steps):
            step = self.q.steps[idx]
            # A step that already has its answer is passed over. It only happens after a
            # correction has moved the cursor back: otherwise the cursor is past it.
            if step.id not in closed:
                if self._should_ask(step, codes):
                    return step
                self._record_skip(iv, step, idx)
            idx += 1
            iv.cursor = idx
        return None

    def _open_step(self, iv: Interview) -> Step | None:
        """Same answer as `_current_step`, without writing anything."""
        codes = self._codes(iv)
        closed = self._closed_steps(iv)
        for step in self.q.steps[iv.cursor:]:
            if step.id not in closed and self._should_ask(step, codes):
                return step
        return None

    def _last_turns(self, iv: Interview) -> dict[str, Turn]:
        """The last turn that counts for each step. A turn without a code was superseded."""
        return {t.step_id: t for t in self.store.turns(iv.id) if t.code is not None}

    def _closed_steps(self, iv: Interview) -> set[str]:
        """Steps that will not be asked again: answered, skipped, or given up after the last
        relance. An unclear turn flagged `relance` leaves its question open."""
        return {sid for sid, t in self._last_turns(iv).items()
                if t.code != CODE_UNCLEAR or "relance" not in t.flags}

    def _codes(self, iv: Interview) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for t in self.store.turns(iv.id):
            if t.code and t.code != CODE_UNCLEAR:
                out[t.step_id] = t.value_num if t.code == "__num__" else t.code
        return out

    def _should_ask(self, step: Step, codes: dict[str, Any]) -> bool:
        if not step.ask_if:
            return True
        cond = step.ask_if
        actual = codes.get(cond["step"])
        if "equals" in cond:
            return actual == cond["equals"]
        if "in" in cond:
            return actual in cond["in"]
        if "not_equals" in cond:
            return actual != cond["not_equals"]
        return True

    def _record_skip(self, iv: Interview, step: Step, idx: int) -> None:
        seq = len(self.store.turns(iv.id))
        # A superseded skip turn no longer counts: the step needs a new one.
        if any(t.step_id == step.id and t.code is not None for t in self.store.turns(iv.id)):
            return
        self.store.save_turn(Turn(interview_id=iv.id, step_id=step.id, seq=seq,
                                  answered_at=utcnow(), code=CODE_SKIPPED,
                                  method="filter", confidence=1.0))

    def _next_prompt(self, iv: Interview) -> Prompt:
        step = self._current_step(iv)
        self.store.save_interview(iv)
        if step is None:
            return self._finish(iv)
        return self._prompt_for_step(iv, step)

    def _prompt_for_step(self, iv: Interview, step: Step, court: bool = False) -> Prompt:
        total = max(1, len(self.q.steps))
        texte, suffixe = step.prompt(iv.language), ""
        if court:
            bref = step.prompt_court(iv.language)
            if bref:
                texte, suffixe = bref, "_court"
        return self._poser_invite(Prompt(
            kind="question",
            step_id=step.id,
            text=texte,
            audio_url=(f"/audio/{self.q.audio_dir_id()}/{iv.language}/"
                       f"{step.id}{suffixe}.mp3"),
            options=[{"code": o.code, "dtmf": o.dtmf, "label": o.label_for(iv.language)}
                     for o in step.options],
            allow_voice=True,
            allow_dtmf=bool(step.options),
            input_type={"numeric": "number", "open_short": "open"}.get(step.type, "choice"),
            unit=step.unit,
            progress=0.1 + 0.9 * (self._index_of(step) / total),
            interview_id=iv.id,
        ), iv)

    # ------------------------------------------------------------------
    # Clôture
    # ------------------------------------------------------------------

    def _outcome(self, iv: Interview) -> tuple[str, int]:
        """Disposition from the share of answered steps, and the number of answers."""
        answered = [t for t in self.store.turns(iv.id)
                    if t.code not in (None, CODE_UNCLEAR, CODE_SKIPPED)]
        substantive = [s for s in self.q.steps if s.id not in CONSENT_STEPS]
        ratio = len(answered) / max(1, len(substantive))
        return (Disposition.COMPLETE.value if ratio >= 0.8
                else Disposition.PARTIAL.value if ratio >= 0.5
                else Disposition.BREAKOFF.value), len(answered)

    def _finish(self, iv: Interview) -> Prompt:
        iv.disposition, answered = self._outcome(iv)
        iv.withdrawal_code = iv.withdrawal_code or _withdrawal_code()
        iv.ended_at = utcnow()
        self.store.save_interview(iv)
        self.store.log("interview_finished", iv.id, disposition=iv.disposition,
                       answered=answered)
        return self._end_prompt(iv)

    def _refusal_prompt(self, iv: Interview) -> Prompt:
        return Prompt(kind="end", step_id="__end__",
                      text=self.q.prompt("refusal_ack", iv.language),
                      audio_url=self._audio("refusal_ack", iv.language),
                      input_type="none", allow_voice=False, done=True,
                      interview_id=iv.id, progress=1.0)

    def _end_prompt(self, iv: Interview) -> Prompt:
        thanks = self.q.prompt("thanks", iv.language)
        audio = self._audio("thanks", iv.language)
        if iv.consent_corpus == Consent.GRANTED.value and iv.withdrawal_code:
            thanks += " " + self.q.prompt("withdrawal", iv.language).replace(
                "{code}", iv.withdrawal_code)
            # Le code de retrait change à chaque entretien : il ne peut pas être
            # pré-synthétisé. Plutôt que de faire entendre un remerciement
            # amputé de son code, on rend toute la phrase au client, qui la lit.
            audio = None
        return Prompt(kind="end", step_id="__end__", text=thanks, audio_url=audio,
                      input_type="none", allow_voice=False, done=True,
                      interview_id=iv.id, progress=1.0)

    # ------------------------------------------------------------------
    # Droit de retrait
    # ------------------------------------------------------------------

    def withdraw(self, code: str) -> dict[str, Any]:
        """Efface les enregistrements d'un répondant à partir de son code de retrait."""
        row = self.store.conn.execute(
            "SELECT id, respondent_hash FROM interviews WHERE withdrawal_code=?", (code,)
        ).fetchone()
        if not row:
            return {"found": False, "deleted": 0}
        deleted = self.corpus.withdraw(row["respondent_hash"])
        self.store.conn.execute(
            "UPDATE interviews SET consent_corpus=? WHERE respondent_hash=?",
            (Consent.WITHDRAWN.value, row["respondent_hash"]),
        )
        self.store.conn.commit()
        self.store.log("corpus_withdrawn", row["id"], deleted=deleted)
        return {"found": True, "deleted": deleted}

    # ------------------------------------------------------------------
    # Coded answers (live voice line)
    #
    # `submit` takes raw words or keys and codes them itself. The methods below take an answer
    # that is already coded, and only check it: right state, right order, known code, bounds.
    # They never call the coder, and they refuse with AnswerRejected before writing anything.
    # An unknown interview raises KeyError.
    # ------------------------------------------------------------------

    def _load(self, interview_id: str) -> Interview:
        iv = self.store.get_interview(interview_id)
        if iv is None:
            raise KeyError(f"Unknown interview: {interview_id}")
        return iv

    def _closed_prompt(self, iv: Interview) -> Prompt:
        if iv.disposition == Disposition.REFUSAL.value:
            return self._refusal_prompt(iv)
        return self._end_prompt(iv)

    def mark_announced(self, interview_id: str) -> Prompt:
        """The announcement and the consent text were heard. A second call changes nothing.

        Do not use `submit(id)` for this: its second call is read as an answer.
        """
        iv = self._load(interview_id)
        if iv.disposition == Disposition.IN_PROGRESS.value and not self._announced(iv):
            iv.meta["announced_at"] = utcnow()
            self.store.save_interview(iv)
        return self.current(interview_id)

    def current(self, interview_id: str) -> Prompt:
        """What must be asked now. Writes nothing."""
        iv = self._load(interview_id)
        if iv.disposition != Disposition.IN_PROGRESS.value:
            return self._closed_prompt(iv)
        if iv.consent_survey == Consent.PENDING.value:
            if not self._announced(iv):
                return self._announce_prompt(iv)
            if self._calibrage_requis(iv):
                return self._calibrage_prompt(iv)
            return self._consent_prompt(iv, "survey")
        if iv.consent_corpus == Consent.PENDING.value and self._corpus_offered(iv):
            return self._consent_prompt(iv, "corpus")
        step = self._open_step(iv)
        return self._prompt_for_step(iv, step) if step else self._end_prompt(iv)

    def record_consent(self, interview_id: str, *, granted: bool, method: str,
                       raw_text: str = "") -> Prompt:
        """Consent to the survey. Agreeing needs the announcement to have been heard; refusing
        does not. The words of an agreement are kept with the interview, where `erase` can
        remove them. The log gets the method only."""
        iv = self._load(interview_id)
        if iv.disposition != Disposition.IN_PROGRESS.value:
            raise AnswerRejected("closed", "The interview is over.")
        if iv.consent_survey != Consent.PENDING.value:
            raise AnswerRejected("already_consented", "The caller has already agreed.")
        if granted and not self._announced(iv):
            raise AnswerRejected("not_announced",
                                 "The caller has not heard the whole consent text yet.")
        iv.meta["consent"] = {"method": method, "at": utcnow(),
                              "words": redact_text(raw_text, spoken_answer=True) if granted else ""}
        if not granted:
            iv.consent_survey = Consent.REFUSED.value
            iv.disposition = Disposition.REFUSAL.value
            iv.ended_at = utcnow()
            self.store.save_interview(iv)
            self.store.log("consent_survey_refused", iv.id, method=method)
            return self._refusal_prompt(iv)
        iv.consent_survey = Consent.GRANTED.value
        self.store.save_interview(iv)
        self.store.log("consent_survey_granted", iv.id, method=method)
        if self._corpus_offered(iv):
            return self._consent_prompt(iv, "corpus")
        return self._next_prompt(iv)

    def submit_coded(self, interview_id: str, *, step_id: str, code: str | None = None,
                     value_num: float | None = None, raw_text: str = "", method: str = "voice",
                     confidence: float | None = None, asked_at: str | None = None,
                     duration_ms: int | None = None, probes: int = 0,
                     flags: Sequence[str] = ()) -> Prompt:
        """Record the answer to the open question, already coded.

        `code` is an option code, "__verbatim__", "__dk__" or "__ref__". For a number, give
        `value_num` only.
        """
        iv, step = self._open_question(interview_id, step_id)
        code, value, extra = self._check_value(step, code, value_num, raw_text)
        self.store.save_turn(self._new_turn(
            iv, step, code=code, value_num=value, raw_text=raw_text, method=method,
            confidence=confidence, asked_at=asked_at, duration_ms=duration_ms,
            relances=self._relances(iv, step) + max(0, probes), flags=[*flags, *extra]))
        if code == CODE_REFUSED and step.id in ("region", "sex", "age_group"):
            self.store.log("refusal_on_key_var", iv.id, step=step.id)
        iv.cursor = self._index_of(step) + 1
        return self._next_prompt(iv)

    def submit_unclear(self, interview_id: str, *, step_id: str, raw_text: str = "",
                       method: str = "voice", asked_at: str | None = None,
                       duration_ms: int | None = None, flags: Sequence[str] = ()) -> Prompt:
        """An answer that could not be used. Same rule as an unclear answer in `submit`: the
        question comes back until `max_relances`, then the non-response is recorded and the
        interview moves on."""
        iv, step = self._open_question(interview_id, step_id)
        relances = self._relances(iv, step)
        again = relances < step.max_relances
        self.store.save_turn(self._new_turn(
            iv, step, code=CODE_UNCLEAR, raw_text=raw_text, method=method, confidence=None,
            asked_at=asked_at, duration_ms=duration_ms, relances=relances + (1 if again else 0),
            flags=[*flags, *(["relance"] if again else [])]))
        if not again:
            iv.cursor = self._index_of(step) + 1
            return self._next_prompt(iv)
        last = relances + 1 >= step.max_relances
        prompt = self._prompt_for_step(iv, step, court=not last)
        prompt.note = self.q.prompt("relance_dtmf" if last else "relance_unclear", iv.language)
        prompt.allow_dtmf = last or prompt.allow_dtmf
        return prompt

    def correct(self, interview_id: str, *, step_id: str, code: str | None = None,
                value_num: float | None = None, raw_text: str = "", method: str = "voice",
                confidence: float | None = None, flags: Sequence[str] = ()) -> Correction:
        """Change an earlier answer, then repair the skip pattern.

        The old turn stays, without its code: it is marked `superseded` and `was:<old>`. A new
        turn carries the new value. Steps that depend on it are then dropped or asked again.
        """
        iv = self._load(interview_id)
        if iv.disposition not in (Disposition.IN_PROGRESS.value, Disposition.COMPLETE.value,
                                  Disposition.PARTIAL.value):
            raise AnswerRejected("closed", "The interview is over.")
        if iv.consent_survey != Consent.GRANTED.value:
            raise AnswerRejected("no_consent", "The caller has not agreed to take part.")
        step = self._known_step(step_id)
        # A question given up after its last relance can be answered after all: it is closed,
        # and the caller has come back to it.
        old = self._last_turns(iv).get(step.id)
        if old is None or old.code == CODE_SKIPPED or (
                old.code == CODE_UNCLEAR and "relance" in old.flags):
            raise AnswerRejected("not_answered", f"{step.id} has no answer yet.")
        code, value, extra = self._check_value(step, code, value_num, raw_text)
        words = redact_text(raw_text, spoken_answer=True)
        if code == old.code and value == old.value_num and (
                code != CODE_VERBATIM or words == (old.raw_text or "")):
            raise AnswerRejected("unchanged", f"{step.id} already has this answer.")

        self._supersede(old)
        new = self._new_turn(iv, step, code=code, value_num=value, raw_text=raw_text,
                             method=method, confidence=confidence, relances=0,
                             flags=[*flags, *extra, "correction"])
        self.store.save_turn(new)
        reopened, dropped = self._repair_skips(iv)

        finished = iv.disposition != Disposition.IN_PROGRESS.value
        if reopened:
            iv.cursor = min(iv.cursor, *(self._index_of(self.q.step(s)) for s in reopened))
            iv.disposition = Disposition.IN_PROGRESS.value
            iv.ended_at = None
        elif finished:
            iv.disposition, _ = self._outcome(iv)
        self.store.save_interview(iv)
        self.store.log("answer_corrected", iv.id, step=step.id, reopened=list(reopened),
                       dropped=list(dropped))
        prompt = (self._end_prompt(iv) if finished and not reopened else self._next_prompt(iv))
        return Correction(step.id, old, new, reopened, dropped, prompt)

    def set_language(self, interview_id: str, language: str) -> Prompt:
        """Go on in another language. While consent is pending, the announcement and the consent
        text must be heard again: an agreement to a text in a language one does not speak is
        not an agreement."""
        iv = self._load(interview_id)
        if iv.disposition != Disposition.IN_PROGRESS.value:
            raise AnswerRejected("closed", "The interview is over.")
        if language not in self.q.languages:
            raise AnswerRejected("unknown_language",
                                 f"Available languages: {', '.join(self.q.languages)}.")
        if language != iv.language:
            iv.meta["languages"] = [*(iv.meta.get("languages") or [iv.language]), language]
            iv.language = language
            if iv.consent_survey == Consent.PENDING.value:
                iv.meta.pop("announced_at", None)
            self.store.save_interview(iv)
        return self.current(interview_id)

    def close(self, interview_id: str, *, reason: str) -> Prompt:
        """End early. Before consent the interview is a breakoff; after it, the share of answered
        steps decides, as at a normal end. No effect if it is already over."""
        iv = self._load(interview_id)
        if iv.disposition != Disposition.IN_PROGRESS.value:
            return self._closed_prompt(iv)
        iv.meta["close_reason"] = reason
        self.store.log("interview_closed", iv.id, reason=reason)
        if iv.consent_survey == Consent.GRANTED.value:
            return self._finish(iv)
        iv.disposition = Disposition.BREAKOFF.value
        iv.ended_at = utcnow()
        self.store.save_interview(iv)
        return self._end_prompt(iv)

    def erase(self, interview_id: str) -> Prompt:
        """The caller asks to delete everything, at any moment, even after the end.

        The rows stay, so that the call still counts as a refusal, but nothing in them says
        what was answered, nor by whom.
        """
        iv = self._load(interview_id)
        for turn in self.store.turns(iv.id):
            self.store.save_turn(replace(turn, raw_text=None, code=None, value_num=None,
                                         confidence=None, asr_confidence=None, audio_path=None,
                                         flags=["erased"]))
        if iv.consent_corpus == Consent.GRANTED.value:
            self.corpus.withdraw(iv.respondent_hash)
            iv.consent_corpus = Consent.WITHDRAWN.value
        iv.respondent_hash = ""
        iv.withdrawal_code = None            # nothing is left to withdraw
        if isinstance(iv.meta.get("consent"), dict):
            iv.meta["consent"] = {**iv.meta["consent"], "words": ""}
        iv.meta["close_reason"] = "erased"
        iv.consent_survey = Consent.WITHDRAWN.value
        iv.disposition = Disposition.REFUSAL.value
        iv.ended_at = iv.ended_at or utcnow()
        self.store.save_interview(iv)
        self.store.log("interview_erased", iv.id)
        return self._refusal_prompt(iv)

    def answers(self, interview_id: str) -> dict[str, Turn]:
        """The answer that counts for each step, don't know and refused included."""
        return {sid: t for sid, t in self._last_turns(self._load(interview_id)).items()
                if t.code not in (CODE_UNCLEAR, CODE_SKIPPED)}

    def why(self, step_id: str, language: str) -> str | None:
        """The approved reason for a question, in this language, or None."""
        step = self.q.step(step_id)
        return step.why_for(language) if step else None

    # -- checks and small tools --

    def _known_step(self, step_id: str) -> Step:
        step = self.q.step(step_id)
        if step is None:
            raise AnswerRejected("unknown_step", f"There is no question named {step_id!r}.")
        return step

    def _open_question(self, interview_id: str, step_id: str) -> tuple[Interview, Step]:
        """The interview and the question, when an answer to it can be taken now."""
        iv = self._load(interview_id)
        if iv.disposition != Disposition.IN_PROGRESS.value:
            raise AnswerRejected("closed", "The interview is over.")
        if iv.consent_survey != Consent.GRANTED.value:
            raise AnswerRejected("no_consent", "The caller has not agreed to take part.")
        if iv.consent_corpus == Consent.PENDING.value and self._corpus_offered(iv):
            raise AnswerRejected("no_consent", "The recording consent has not been asked yet.")
        step = self._known_step(step_id)
        current = self._open_step(iv)
        if current is None or current.id != step.id:
            raise AnswerRejected("not_current", f"{step.id} is not the open question. "
                                 + (f"The open question is {current.id}." if current
                                    else "No question is open."))
        return iv, step

    def _check_value(self, step: Step, code: str | None, value: float | None,
                     raw_text: str) -> tuple[str, float | None, list[str]]:
        """Code, number and extra flags to store. Raises AnswerRejected."""
        if code in (CODE_DONTKNOW, CODE_REFUSED):
            return code, None, []
        if step.type == "numeric":
            if code not in (None, CODE_NUMBER):
                raise AnswerRejected("need_number", f"{step.id} needs a number.")
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value)):
                raise AnswerRejected("need_number", f"{step.id} needs a number.")
            if ((step.min is not None and value < step.min)
                    or (step.max is not None and value > step.max)):
                raise AnswerRejected("out_of_range", f"{step.id} accepts numbers from "
                                                     f"{_plain(step.min)} to {_plain(step.max)}.")
            low, high = step.plausible or (None, None)
            odd = (low is not None and value < low) or (high is not None and value > high)
            return CODE_NUMBER, float(value), ["hors_plage_plausible"] if odd else []
        if step.type == "open_short":
            if code != CODE_VERBATIM:
                raise AnswerRejected("unknown_code", f"{step.id} takes the caller's own words.")
            if not (raw_text or "").strip():
                raise AnswerRejected("need_text", f"{step.id} needs the caller's own words.")
            return CODE_VERBATIM, None, []
        option = step.option_by_code(code or "")
        if option is None:
            raise AnswerRejected("unknown_code", f"{step.id} accepts: "
                                 f"{', '.join(o.code for o in step.options)}.")
        return option.code, None, []

    def _relances(self, iv: Interview, step: Step) -> int:
        """How many times this question has already come back since it was opened."""
        last = self._last_turns(iv).get(step.id)
        return last.relances if last and last.code == CODE_UNCLEAR else 0

    def _new_turn(self, iv: Interview, step: Step, *, code: str, value_num: float | None = None,
                  raw_text: str = "", method: str = "voice", confidence: float | None = None,
                  asked_at: str | None = None, duration_ms: int | None = None,
                  relances: int = 0, flags: Sequence[str] = ()) -> Turn:
        now = utcnow()
        return Turn(interview_id=iv.id, step_id=step.id, seq=len(self.store.turns(iv.id)),
                    asked_at=asked_at or now, answered_at=now, duration_ms=duration_ms,
                    raw_text=redact_text(raw_text or "", spoken_answer=True), code=code,
                    value_num=value_num, confidence=confidence, method=method,
                    relances=relances, flags=list(dict.fromkeys(flags)))

    def _supersede(self, turn: Turn) -> None:
        """Keep the turn as a trace, but take its value out of every calculation."""
        was = _plain(turn.value_num) if turn.code == CODE_NUMBER else turn.code
        self.store.save_turn(replace(turn, code=None, value_num=None,
                                     flags=[*turn.flags, "superseded", f"was:{was}"]))

    def _repair_skips(self, iv: Interview) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Check the conditional steps again, in order, until nothing changes.

        Returns the steps to ask after all, and those whose answer no longer applies.
        `_record_skip` is no help here: it does nothing for a step that already has an answer.
        """
        reopened: list[str] = []
        dropped: list[str] = []
        for _ in self.q.steps:                      # enough for any chain, and always ends
            changed = False
            for step in self.q.steps:
                if not step.ask_if:
                    continue
                last = self._last_turns(iv).get(step.id)
                if last is None:
                    continue                        # not reached yet: decided when it is
                applies = self._should_ask(step, self._codes(iv))
                if last.code == CODE_SKIPPED and (
                        applies or step.ask_if["step"] not in self._closed_steps(iv)):
                    # Without its condition, which is itself to be asked again, nobody can say
                    # yet whether this step applies: that is decided when it is reached.
                    self._supersede(last)
                    if applies:
                        reopened.append(step.id)
                elif not applies and last.code != CODE_SKIPPED:
                    if last.code != CODE_UNCLEAR:
                        self._supersede(last)
                        dropped.append(step.id)
                    self.store.save_turn(Turn(
                        interview_id=iv.id, step_id=step.id, seq=len(self.store.turns(iv.id)),
                        answered_at=utcnow(), code=CODE_SKIPPED, method="filter", confidence=1.0))
                else:
                    continue
                changed = True
            if not changed:
                break
        # A step can be reopened then dropped within a chain: only the final state counts. A turn
        # that failed before the correction (`relance`) leaves its question open.
        closed = self._closed_steps(iv)
        return (tuple(s for s in dict.fromkeys(reopened) if s not in closed),
                tuple(s for s in dict.fromkeys(dropped) if s in closed))


def _withdrawal_code() -> str:
    alphabet = string.ascii_uppercase.replace("O", "").replace("I", "") + "23456789"
    return "".join(random.choice(alphabet) for _ in range(6))


def _plain(value: float | None) -> str:
    """A number as people write it: 4 rather than 4.0."""
    return "any" if value is None else f"{value:g}"


def _yes_no_options():
    from .questionnaire import YES_NO_OPTIONS, Option
    return [Option(code=o["code"], dtmf=o["dtmf"], labels=o["labels"]) for o in YES_NO_OPTIONS]
