---
title: NDARA
emoji: "📞"
colorFrom: gray
colorTo: red
sdk: docker
app_port: 7860
pinned: false
license: mit
short_description: Enquetes statistiques par simple appel telephonique
---

# NDARA

*The interviewer that goes where no one can go · L'enquêteur qui va là où personne ne peut aller*

**[The live voice line (English)](#the-live-voice-line)** · **[Le projet NDARA (français)](#le-projet-ndara)**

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

## Le projet NDARA

Un agent conversationnel qui mène de **vraies enquêtes statistiques par simple appel
téléphonique** — en français d'Afrique, en khmer, puis en langues nationales. Pas
d'application, pas d'internet, pas de smartphone, **pas besoin de savoir lire**. Un
téléphone à touches suffit.

L'IA appelle, pose le questionnaire, relance quand la réponse est vague, code les
réponses — et rend un **jeu de données pondéré, contrôlé, accompagné de la mesure de
son erreur**.

---

## La thèse, en trois phrases

**La chaîne vocale s'achète. La validité statistique se construit.**
N'importe qui branche un modèle de langage sur une ligne téléphonique en un week-end.
Presque personne ne sait rendre les données **valides** : base de sondage, traitement
de la non-réponse, pondération, calage, contrôle qualité.

Ce dépôt contient la seconde partie.

> Chaque appel produit trois choses : **une réponse** pour le client qui paie,
> **une observation** pour un baromètre permanent, et **une seconde de parole
> annotée** dans une langue qui n'en a presque pas. Le client paie la première.
> Les deux autres s'accumulent.

---

## Démarrage — trente secondes, zéro installation

Aucune dépendance externe. Python 3.11+ et rien d'autre.

```bash
python -m unittest discover -s tests        # 854 tests, dont 18 ignorés sans les paquets
                                            # de la ligne en direct
python scripts/simulate.py --n 500 --reset  # une vague simulée
python scripts/report.py                    # la note de résultats
python web/server.py                        # http://127.0.0.1:8000
```

* `/` — l'entretien tel qu'il se déroule pendant un appel
* `/dashboard` — terrain, estimations, auto-audit, corpus

---

## Ce qui est déjà branché, et ce qui ne l'est pas

L'interface affiche en permanence l'état réel des composants. **On ne simule jamais
une transcription** : sans clé configurée, le micro enregistre mais la réponse passe
par le clavier ou la saisie, et l'écran le dit.

| Composant | Sans clé | Avec clé |
|---|---|---|
| Moteur d'entretien, filtres, relances | ✅ complet | ✅ |
| Codage des réponses | ✅ règles déterministes | + modèle de langage à **sortie contrainte** |
| Transcription | ⛔ annoncée comme absente | ElevenLabs Scribe / Azure |
| Synthèse vocale | voix du navigateur | Azure `km-KH-SreymomNeural`, `fr-FR-DeniseNeural` |
| Téléphonie | ⛔ dormante | Twilio (TwiML généré) |
| Pondération, calage, jackknife, auto-audit | ✅ complet | ✅ |

Configuration : copier `.env.example`, remplir, exporter. Rien d'autre à changer.

Dès qu'une vraie téléphonie est branchée, `NDARA_ADMIN_TOKEN` (16 caractères au moins) devient
obligatoire pour passer ou arrêter un appel : sans ce mot de passe, n'importe quel visiteur pourrait
dépenser le crédit du compte. Le tableau de bord le demande une fois par onglet.

---

## Les quatre décisions de conception qui portent le projet

### 1. Les libellés sont figés et pré-synthétisés

**Le modèle de langage ne rédige jamais une question, ni une relance.** Il ne fait que
*coder* une réponse, et sa sortie est contrainte à une liste de codes autorisés,
vérifiée à la réception.

Ce n'est pas une précaution technique, c'est une exigence méthodologique : un
enquêteur qui reformule introduit un biais d'enquêteur. Conséquence heureuse — une
question = un fichier audio, réutilisé par tous les appels, donc **coût de synthèse
nul en production** et stimulus rigoureusement identique pour tout l'échantillon.

### 2. L'instrument est conçu autour du taux d'erreur réel de la langue

Le meilleur modèle public annonce **20 à 50 % de taux d'erreur mot en khmer**. On ne
construit donc pas un questionnaire à réponses libres : réponses courtes, vocabulaire
fermé, confirmation, et **repli systématique sur les touches** dès la dernière
relance. La validité ne dépend jamais d'une transcription parfaite.

> *La méthode s'adapte à la ressource — pas l'inverse.*

### 3. Le double consentement est dans le code, pas dans la plaquette

```
1. ANNONCE          « je suis une intelligence artificielle »   ← jamais facultatif
2. CONSENTEMENT 1   participer à l'enquête
3. CONSENTEMENT 2   verser l'enregistrement au corpus public    ← refusable sans
                                                                  aucune conséquence
```

Le refus du consentement 2 a **un seul effet technique** : aucun fichier audio n'est
écrit sur le disque. L'entretien continue, l'incitation est identique. Deux tests
automatisés vérifient précisément cela (`test_no_audio_written_without_corpus_consent`,
`test_corpus_refusal_does_not_stop_interview`).

S'y ajoutent : numéros hachés (HMAC-SHA256 salé, le clair ne touche jamais la base),
transcriptions expurgées avant stockage (téléphone, courriel, nom déclaré), questions
sensibles marquées `corpus_eligible: false` et **exclues du corpus même en cas de
consentement**, et un **droit de retrait effectif** — un code, et les fichiers comme
les lignes de manifeste sont supprimés.

### 4. Le système contrôle ses propres entretiens

Chaque jeu de données part avec son **rapport de qualité** : durées anormales,
réponses en ligne droite, taux de « ne sait pas », relances, repli clavier, valeurs
implausibles, incohérences logiques (dont l'ordre de sévérité de l'échelle
alimentaire). L'audit ne produit jamais une accusation : une **priorité de
revérification**.

---

## La vague omnibus : plusieurs clients, un seul appel

Un client achète un créneau d'une à trois questions dans la vague du mois.
Toutes les questions achetées sont posées pendant le même appel, à la suite du
tronc commun, et chaque client ne reçoit que ses réponses à lui.

Ce n'est pas une idée neuve : c'est le modèle qui fait vivre les instituts de
sondage depuis quarante ans. Ce qui est neuf, c'est de l'apporter automatisé et
vocal là où il n'existe pas. Sa raison d'être tient en une ligne : **le coût
d'un appel se partage, celui d'une question de plus ne se partage pas.**

Trois décisions, et chacune répond à une objection.

**Un créneau qui ne tient pas dans l'appel est refusé avant la vente**, avec le
nombre de secondes restantes et la correction à faire. Au-delà de deux minutes
trente, l'abandon dégrade les données de tous les clients de la vague, pas
seulement celles du dernier arrivé.

**L'ordre des créneaux tourne d'un appel à l'autre.** Le dernier bloc d'un
questionnaire est répondu plus vite, plus souvent par « ne sait pas », et par
un échantillon déjà amputé de ceux qui ont raccroché. Vendre la dernière place
au même prix que la première ne se défend pas. La rotation est cyclique : sur k
appels, chaque bloc occupe chaque position exactement une fois, et sa position
est enregistrée avec l'entretien pour qu'un effet de position reste
contrôlable. Limite connue : une rotation cyclique équilibre les positions,
pas les voisinages ; un plan de Williams le ferait, il n'est pas fait.

**Le tronc commun passe en premier**, à rebours de l'usage en face-à-face. Au
téléphone l'appel peut se couper à n'importe quelle seconde, et un entretien
sans ses variables de calage ne se pondère pas : il est perdu pour tous les
clients, y compris ceux dont les questions avaient déjà été posées.

### Ce que le calcul dit du modèle économique

Vague de démonstration, 137 secondes d'appel, trois commanditaires, six
questions vendues à 500 dollars, 3 000 entretiens aboutis :

| | Twilio, Cameroun | Accord opérateur |
|---|---|---|
| Coût par entretien | 2,79 $ | 0,86 $ |
| Coût de la vague | 8 363 $ | 2 571 $ |
| Recette | 3 000 $ | 3 000 $ |
| **Marge** | **moins 5 363 $** | **429 $** |
| Une question de plus (10 s) | 394 $ | 76 $ |

La dernière ligne est celle qui décide. Une question de plus dans une vague
déjà lancée n'ajoute ni incitation, ni quote-part d'appels échoués, ni
recrutement : elle n'ajoute que des secondes de voix. À tarif de gros public
ces secondes coûtent presque autant que la question se vend ; sous accord
opérateur elles ne coûtent presque rien. **C'est là, et nulle part ailleurs,
que l'omnibus devient un modèle économique**, et c'est pourquoi l'accord de
minutes n'est pas un confort mais la condition de viabilité.

La section « La vague du mois, et qui la paie » du tableau de bord affiche ces
chiffres, calculés et non recopiés.

---

## L'appel, tel qu'il s'entend

Trois réglages décident si un appel automatisé passe pour un entretien ou pour
un robot. Aucun n'est visible dans une capture d'écran, et tous les trois
s'entendent au premier appel.

**On peut couper une question, jamais un consentement.** La lecture de la
question se fait *dans* l'écoute : le répondant peut répondre avant la fin,
comme il le ferait avec un enquêteur. Sans cela, l'écoute ne s'ouvre qu'une
fois la phrase terminée, la première syllabe de la réponse se perd, et chaque
tour porte un blanc qui trahit la machine. Sur l'annonce d'intelligence
artificielle et sur les deux consentements, c'est l'inverse et ce n'est pas
négociable : un « oui » lâché à la moitié d'une phrase n'est pas un
consentement, donc la phrase se dit en entier avant que l'écoute s'ouvre.

**La relance précède la question qu'elle relance, et garde la même voix.**
« Je n'ai pas bien compris », puis la question à nouveau, dans la voix de
studio. Les relances font partie des libellés pré-synthétisés : les faire dire
par la voix de secours du canal reviendrait à changer de locuteur à l'instant
précis où le répondant hésite déjà.

**La reconnaissance sait ce qu'elle doit entendre.** Le moteur connaît les
seules réponses recevables, ce sont les modalités de la question, et il les
passe en indices. C'est gratuit et c'est là que la reconnaissance se trompe le
plus : sur les noms de lieux et les mots régionaux. Le modèle est celui des
réponses brèves, pas celui de la dictée, et le filtre de grossièretés est
désactivé parce qu'une réponse d'enquête censurée en astérisques n'est plus
une donnée.

### Le répondeur, qui est un poste de coût avant d'être un cas statistique

La détection de répondeur ne bloque pas l'appel. En mode bloquant, l'opérateur
retient la ligne le temps de décider si c'est une machine qui a décroché, et
pendant ce verdict la personne dit « allô » dans le vide. Le premier contact
est alors un silence, et c'est ce qui fait dire d'un dispositif qui marche
qu'il ne marche pas.

Le verdict arrive donc de façon asynchrone, sur sa propre route. S'il dit
« machine », l'entretien est classé non-contact et **l'appel est raccroché** :
sans cela un répondeur écoute deux minutes trente de questionnaire, facturées
comme un entretien. Sa route est séparée de celle de la fin d'appel, sans quoi
le compteur d'appels simultanés serait libéré deux fois et la campagne
composerait plus de numéros que son plafond.

### Éprouver tout cela sans compte et sans dépenser une minute

```bash
TWILIO_AUTH_TOKEN=jeton_de_test_1234567890 NDARA_PUBLIC_URL=http://127.0.0.1:8170   python web/server.py --port 8170
python scripts/appel_simule.py http://127.0.0.1:8170 http://127.0.0.1:8170
```

Le script rejoue l'opérateur, signatures HMAC comprises : requête forgée
refusée, appel décroché, entretien complet tour par tour, répondeur détecté en
cours d'appel, dispositions posées. Ce qu'il affiche entre parenthèses,
« coupable », dit quels tours acceptent d'être interrompus.

---

## La chaîne statistique

```
base RDD stratifiée par opérateur
   → poids de sondage et classes de non-réponse
   → calage sur marges (raking / IPF)
   → écrêtement des poids extrêmes
   → estimation
   → intervalle de confiance par jackknife par groupes, avec RECALAGE à chaque réplique
```

**Un point que seuls les statisticiens d'enquête connaissent** : au Cameroun comme au
Cambodge, les préfixes mobiles ne sont pas géographiques. Une base RDD mobile **ne
peut pas** être stratifiée par région. Les strates sont donc les **opérateurs**, la
région est une **question de filtrage**, et la représentativité géographique est
rétablie **a posteriori** par calage. C'est écrit dans le code, pas seulement dans le
dossier.

Et aucune donnée d'abonné n'est utilisée : on tire des numéros au hasard dans les
plages publiées par le régulateur. C'est la réponse à « vous exploitez le fichier
client de l'opérateur ? » — non.

---

## Validation de l'auto-audit

`python scripts/simulate.py --n 900 --sweep --seed 7`

On injecte des entretiens dégradés **à taux connu**, dont deux profils volontairement
difficiles, et on publie ce qui est attrapé — **y compris ce qui ne l'est pas**.

| Profil injecté | Détection |
|---|---|
| Réponses en ligne droite | 100 % |
| Durées impossibles | 100 % |
| Incohérence logique (ordre de sévérité) | 100 % |
| **Accélération discrète** (55 % du temps attendu) | **0 %** |
| **Ligne droite partielle** (3 items sur 5) | **0 %** |
| **Entretiens sains signalés à tort** | **0 %** |

Lecture honnête : **le système attrape la fraude grossière, ne voit pas la fraude
discrète, et n'accuse jamais un entretien sain.** C'est le second chiffre qui décide
de l'adoption — un contrôleur ne rouvre pas un dossier sur une accusation infondée.
Les profils discrets exigent une détection multivariée au niveau du lot, pas de
l'entretien : c'est la feuille de route, pas une promesse.

> ⚠️ Les seuils de l'audit sont fixés par jugement méthodologique, **pas ajustés sur
> la simulation** — les ajuster sur ses propres données synthétiques reviendrait à
> mesurer sa propre invention. Ils devront être recalibrés sur la première vague
> réelle, contre un sous-échantillon réécouté à la main.

---

## Ce qui n'est pas fait, et qui doit l'être

Dit ici plutôt que découvert par un évaluateur :

- **Le questionnaire khmer n'est pas validé** par un locuteur natif. Il est bloqué en
  version `0.9-draft` et l'interface l'affiche comme brouillon. Relecture à demander
  au CADT.
- **Les marges de calage sont provisoires** (`data/margins/cm_margins.json`). À
  remplacer par les marges du RGPH/BUCREP avant toute publication.
- **Les plages de numérotation** doivent être vérifiées auprès du régulateur (ART,
  TRC) avant toute collecte réelle.
- **L'accord de codage n'est pas publiable** tant qu'aucun sous-échantillon n'a été
  recodé à la main. Le rapport le dit à chaque édition, au lieu d'afficher un chiffre
  flatteur.
- **La téléphonie n'a jamais été testée contre un vrai réseau** : l'adaptateur est
  écrit, pas éprouvé.
- **Le corpus est vide** — et il le restera tant qu'il n'y aura pas de parole réelle
  consentie. La simulation ne fabrique aucun audio, par construction : ainsi rien de
  synthétique ne peut contaminer un export.

---

## Coût réel d'un entretien complété (2 min 30)

Tarifs voix relevés **sur le compte Twilio lui-même** le 25 août 2026, et non sur la
page tarifaire publique. Ce ne sont pas des prix uniques mais des fourchettes, parce que
la facturation dépend de l'opérateur qui termine l'appel, et qu'on ne le choisit pas :

| Destination | Tarif à la minute |
|---|---|
| Cameroun `+237` | de **0,410 à 0,787 $** |
| Cambodge `+855` | de **0,112 à 0,132 $** |

Tout ce qui suit retient le **haut** de chaque fourchette. Une économie unitaire qu'on
présente à un jury doit se tromper du côté qui coûte, jamais du côté qui arrange, et la
conclusion ne doit pas dépendre de l'endroit où l'on se place dans la plage.
`tests/test_omnibus.py` refait le calcul au tarif bas et vérifie qu'elle tient.

| | Twilio, Cameroun | Twilio, Cambodge | Partenariat opérateur |
|---|---|---|---|
| Minutes voix (2 min 30) | **1,97 $** | **0,33 $** | ~0,38 $ *(hypothèse)* |
| Transcription | ~0,03 $ | ~0,03 $ | ~0,03 $ |
| Codage | ~0,01 $ | ~0,01 $ | ~0,01 $ |
| Synthèse vocale | 0 $ *(pré-synthétisée)* | 0 $ | 0 $ |
| Incitation au répondant | ~0,35 $ | ~0,35 $ | ~0,35 $ |
| Quote-part des appels qui n'aboutissent pas | ~0,60 $ | ~0,60 $ | ~0,12 $ |
| **Coût par entretien complété** | **≈ 3,00 $** | **≈ 1,32 $** | **≈ 0,90 $** |

La colonne cambodgienne reprend telle quelle la part fixe camerounaise, faute de donnée
propre. Inventer une incitation cambodgienne plausible reviendrait à fabriquer le chiffre
qui décide de la conclusion, et c'est précisément ce que ce projet refuse de faire.

La dernière ligne avant le total est celle que personne ne publie : un répondeur qui
décroche est facturé, un refus qui décroche aussi. Avec un taux d'aboutissement autour
de 20 %, chaque entretien complété porte la facture de ceux qui ont échoué.

Points de comparaison : **20 à 60 $** en face-à-face, **5 à 15 $** en centre d'appels
humain. Le tarif opérateur reste une hypothèse tant qu'aucun accord n'est signé, et
c'est lui qui décide de la viabilité **au Cameroun** : sans accord de minutes, une vague
mensuelle de 3 000 ménages y coûte 8 363 $ pour 3 000 $ de recette.

**Le pays appelé décide autant que l'accord.** La même vague, le même code, le même
opérateur, mais composée au Cambodge, coûte 3 874 $ : elle est presque à l'équilibre
sans qu'aucun accord n'ait été signé, et elle dégage 926 $ de marge dès que la question
se vend 800 $ au lieu de 500. Ces trois chiffres ne sont pas recopiés ici, ils sortent
de `ndara/omnibus.py` et trois tests les tiennent. Un identifiant d'appelant local n'est pas
un confort non plus : c'est une variable de la qualité statistique, parce qu'un numéro
étranger fait chuter le taux de décrochage.

---

## Arborescence

```
ndara/
├── ndara/
│   ├── questionnaire.py   libellés FIXES, validation stricte au chargement
│   ├── engine.py          machine à états, double consentement, relances
│   ├── coding.py          transcription → modalité (règles, puis LLM contraint)
│   ├── sampling.py        base RDD, strates opérateur, taux AAPOR (RR2/RR3, coopération)
│   ├── weighting.py       poids, calage IPF, écrêtement, effet de plan, jackknife
│   ├── audit.py           auto-contrôle, rapport de qualité, accord de codage (kappa)
│   ├── corpus.py          corpus consenti, expurgation, retrait, fiche descriptive
│   ├── analysis.py        estimations publiées + limites publiées
│   ├── omnibus.py         vague omnibus : créneaux, rotation, facturation
│   ├── providers/         ASR · TTS · téléphonie — tous optionnels
│   └── voice/             la ligne en direct (Twilio ConversationRelay et Claude)
├── data/questionnaires/   prix_denrees_cm (fr/en) · prix_denrees_kh (km/en, brouillon)
│                          · voice/food_pulse (en/fr), pour la ligne en direct
├── data/margins/          marges de calage
├── web/                   serveur stdlib + interface entretien + tableau de bord
│                          · page publique de la ligne en direct (live.html)
├── scripts/               simulate · report · build_audio · appel_simule · fiche_relecture
│                          · voice_simulate · voice_owner
├── docs/                  conception de la ligne en direct · audit de validation
└── tests/                 854 tests avec la seule stdlib, 929 avec les paquets de la ligne en direct
```

---

## Licence et statut

Le code est sous [licence MIT](LICENSE).

Prototype de recherche. Le **corpus vocal** produit par ce système n'est pas destiné à
la vente : publication prévue sous licence ouverte, copubliée avec l'institution
partenaire du pays d'enquête.
