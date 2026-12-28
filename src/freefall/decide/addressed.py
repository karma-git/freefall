"""Offline `addressed_to_agent` for English transcripts (public #3387).

A request to the computer starts like one and is about the computer:

- a verb only a computer does, with any object ("Bookmark this for later",
  "Archive this message", "Look up the train times");
- a verb people also say to each other (open, close, turn, play, stop,
  buy ...) only with something on the computer named in the sentence ("Bring
  up the shop page", "Turn the volume down", "Make the video fill the
  screen"), or with just "it", "this" or "that" as its object ("Pause it,
  please"), so "Can you open this jar?" or "Turn the oven down" is ignored;
- a polite cue before either ("Can you archive this?"), or the wake word
  ("freefall, what is this");
- a question about something on the computer ("What's on my calendar
  tomorrow?").

Words found anywhere in a line are not enough: "The shop is open today" and
"I used to play that album in the car" name a command word, but nobody asks
for anything.

Speech meant for a person is ignored even when it starts like a request:

- a name before or after it ("James, can you proofread the first
  paragraph?", "Can you pause it, Maya?");
- a verb that turns out to be a name or a noun ("Mark said ...", "Email is
  down today", "Track three is my favorite");
- the listener as "you" or "your" in the request ("Tell your sister dinner is
  ready", "Rename the files before you upload them"), or a message to the
  speaker ("Text me when you get there");
- what people say to each other with a command verb ("Go to bed", "Check
  this out", "Turn left", "Make sure ...").

When unsure the line is ignored: in the voice pipeline a false accept starts
a task nobody asked for, a miss only asks the user to say it again. Each
sentence is read on its own and the best one counts, so "I'm late. Message
Alex that I'm running late." is a request.
"""

from __future__ import annotations

import re

REQUEST = 0.85
WAKE = REQUEST
QUESTION = 0.65
UNSURE = 0.3
TO_A_PERSON = 0.2
NAMED_PERSON = 0.1

# The product's name: "freefall, what is this", "hey freefall, open my mail".
WAKE_WORDS = frozenset({"freefall"})

# Greetings before the wake word ("hola freefall, pon música").
GREETINGS = frozenset("there hello hola ehi ciao hallo oi ola salut bonjour привет".split())

# Said before a request without changing it ("okay, so open the page").
FILLERS = frozenset(
    "okay ok alright so um uh uhm er hmm hey hi yes yeah yep no nope now please just quickly then and also "
    "actually oh well right first next finally again sorry thanks great cool perfect fine good wow".split()
)

# Verbs that ask the computer for something whatever their object.
COMPUTER_VERBS = frozenset(
    """
    click scroll bookmark zoom reload refresh archive rename screenshot mute unmute bold underline
    italicize paste undo redo google browse navigate download upload install uninstall minimize
    minimise maximize maximise zip unzip sync retweet upvote downvote highlight summarize summarise
    translate facetime shuffle rewind duplicate unhide unpin compress insert indent format compose
    draft attach unsubscribe search type toggle enable disable filter sort print crop resize rotate
    proofread remind schedule reschedule forward reply email message text skip replay unfollow
    favorite favourite compare resume
    """.split()
)
# Verbs people also say to each other: requests only about the computer
# (COMPUTER_WORDS) or with just a pronoun as their object. A few that people
# say to each other far more often than to a computer (come, hold, wait,
# give, get, watch, listen, try, like) are left out.
SHARED_VERBS = frozenset(
    """
    open close quit exit find show display press enter write play pause stop start launch run move
    copy cut save delete remove erase trash create add extract empty clear select fix correct change
    edit update replace increase decrease raise lower reduce switch connect disconnect mark flag star
    pin send tell call dial join share invite accept decline explain describe define read list count
    calculate convert fill drag drop expand collapse center centre align go take bring pull put turn
    make set check help visit subscribe follow block unblock lock unlock restart submit post publish
    tweet order buy purchase pay transfer slow speed jump load merge split record capture note jot
    answer respond approve reject dismiss repeat track hide look cancel
    """.split()
)
# Shared verbs that ask the computer with these words right after them.
# "take", "bring", "pull" and "look" are requests only so.
COMPUTER_USES: dict[str, tuple[str, ...]] = {
    "take": ("me to", "me back", "a screenshot", "a screen shot", "a note", "notes"),
    "bring": ("up", "back up"),
    "pull": ("up",),
    "look": ("up", "for"),
}
ONLY_WITH_USES = frozenset({"take", "bring", "pull", "look"})

# Things on the computer. A shared verb with one of these in its sentence
# asks the computer; "the oven", "the car" or "the kids" do not.
COMPUTER_WORDS = frozenset(
    """
    page pages tab tabs app apps application browser website site link links url web internet online
    file files folder folders document documents doc docs pdf spreadsheet sheet slide slides
    presentation email emails mail inbox message messages chat chats thread channel dm texts
    notification notifications screen desktop downloads video videos song songs music playlist
    track tracks album episode episodes subtitles captions volume playback podcast podcasts
    audiobook radio jazz calendar meeting meetings event events appointment appointments reminder
    reminders timer cart checkout orders prices price results result reviews shipping options
    settings setting mode brightness wallpaper keyboard layout font title paragraph sentence column
    columns row rows cell cells bluetooth wifi network battery disturb photo photos picture pictures
    screenshot image images icon tweet feed account profile notes draft drafts sidebar menu button
    field toolbar bar bookmarks history fullscreen trash contacts spelling invoice highlighted
    selected selection text gmail outlook safari chrome firefox finder spotify slack teams excel
    powerpoint keynote notion figma youtube netflix whatsapp telegram discord terminal xcode maps
    """.split()
)

# The word after the verb that shows it is a name or a noun, not a
# command: "Mark said", "Play was great", "Email is down", "Open late".
NOT_A_COMMAND = frozenset(
    """
    is isn't was wasn't are aren't were weren't 's has hasn't had hadn't have haven't said says told
    tells thinks thought did didn't does doesn't do don't will won't would wouldn't can can't could
    couldn't should shouldn't might must may went goes got gets came comes made makes took takes left
    wants wanted likes liked loves loved never always really closes opens starts ends late till until
    from
    """.split()
)
# These, two or three words after it, too: the verb began a noun phrase
# ("Track three is my favorite").
_IS = frozenset("is isn't was wasn't are aren't were weren't 's has had said says told".split())
# Before one of those, a word that makes it part of the object ("Show me
# how much battery is left").
_CLAUSE = frozenset("that what how which if whether where who when why".split())
_OBJECT_ONLY = frozenset({"it", "this", "that", "these", "those", "them", "all", "everything"})
# After a pronoun object, the words that end it ("Pause it, please",
# "Bookmark this for later", "Mark all of these as read").
_AFTER_PRONOUN = frozenset("for to into in on as of please again up down off back later here there too".split() + [","])

# Person uses of the shared verbs: the words right after the verb.
PERSON_USES: dict[str, tuple[str, ...]] = {
    "go": (
        "ahead",
        "away",
        "on",
        "home",
        "outside",
        "inside",
        "upstairs",
        "downstairs",
        "get",
        "and",
        "play",
        "out",
        "with",
        "easy",
        "to bed",
        "to sleep",
        "to school",
        "to work",
        "to class",
        "to church",
        "to the bathroom",
        "to the kitchen",
        "to the car",
        "to the store",
        "to the shop",
        "to the gym",
        "to the doctor",
        "to the dentist",
        "to the park",
        "to the beach",
        "to your",
        "to his",
        "to her",
        "to their",
    ),
    "turn": ("left", "right", "around", "back", "over", "into"),
    "make": ("sure", "yourself", "up", "do", "friends", "a mess"),
    "set": ("the table", "off", "aside", "foot", "out for"),
    "check": ("this out", "it out", "that out", "out", "on", "with", "in"),
    "stop": ("it", "that", "talking", "fighting", "crying", "being", "doing", "there", "by", "worrying"),
    "start": ("without", "eating", "walking", "talking", "over", "with"),
    "move": ("over", "out", "in", "along", "on", "faster", "it"),
    "play": ("nice", "outside", "inside", "together", "with", "fair", "along", "dead", "it cool", "ball"),
    "read": ("the room", "between"),
    "write": ("it down", "that down", "this down", "down", "back"),
    "send": ("my love", "my regards", "him", "her", "them"),
    "call": ("it a day", "it a night", "it quits", "back", "him", "her", "them"),
    "tell": ("him", "her", "them", "us", "the truth", "me about"),
    "show": ("him", "her", "them", "us", "off"),
    "put": ("it down", "that down", "this down", "down", "away", "back", "up with"),
    "help": ("him", "her", "them", "us", "out", "yourself"),
    "run": ("away", "along", "home", "upstairs", "downstairs", "outside", "faster", "for"),
    "jump": ("in", "on the", "off", "over"),
    "join": ("us", "me"),
    "pay": ("attention", "him", "her", "them", "me", "it forward"),
}
# Verbs that reach someone: with "me" after them they ask a person to
# contact the speaker ("Text me when you get there", "Call me later").
REACHES = frozenset({"call", "text", "message", "email", "send", "ring", "ping", "phone", "facetime", "dial"})
SECOND_PERSON = frozenset({"you", "your", "yourself", "you're", "you'll", "yours", "u"})

POLITE = (
    ("can", "you"),
    ("could", "you"),
    ("would", "you"),
    ("will", "you"),
    ("can", "u"),
    ("would", "you", "mind"),
    ("i", "want", "you", "to"),
    ("i", "need", "you", "to"),
    ("i'd", "like", "you", "to"),
    ("help", "me"),
    ("go", "ahead", "and"),
)

WH = frozenset({"what", "what's", "whats", "when", "when's", "where", "where's", "which", "how", "who", "who's"})
# A question about the past or about other people is conversation.
CHAT = frozenset(
    "you your you're yours we our we're us he his him she her they their them i i'm i've did didn't was were had".split()
)

# Words that end a sentence after a comma without naming a person
# ("Pause it, please", "Open it, quickly").
NOT_A_NAME = FILLERS | COMPUTER_WORDS | frozenset({"too", "thank", "now", "again", "though", "later"})

_SENTENCE = re.compile(r"[^.?!;]+")
# Words in any script, so "Ольга, close the window" keeps its name.
_WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)?|,")


def _starts(words: list[str], phrase: str) -> bool:
    p = phrase.split()
    return words[: len(p)] == p


def _imperative(words: list[str]) -> float:
    """Score of a clause that should start with a command verb."""
    verb = words[0] if words else ""
    if verb not in COMPUTER_VERBS and verb not in SHARED_VERBS:
        return UNSURE
    rest = [w for w in words[1:] if w != ","]
    if rest[:1] and rest[0] in NOT_A_COMMAND:
        return UNSURE
    head = rest[:3]
    for i, w in enumerate(head[1:], 1):
        if w in _IS and not _CLAUSE & set(head[:i]):
            return UNSURE
    if any(_starts(rest, p) for p in PERSON_USES.get(verb, ())):
        return TO_A_PERSON
    if verb in REACHES and rest[:1] == ["me"]:
        return TO_A_PERSON
    # "Reply with thank you" thanks nobody in the room.
    if SECOND_PERSON & set(" ".join(rest).replace("thank you", " ").split()):
        return TO_A_PERSON
    uses = any(_starts(rest, p) for p in COMPUTER_USES.get(verb, ()))
    if verb in ONLY_WITH_USES and not uses:
        return UNSURE
    if verb in COMPUTER_VERBS or uses:
        return REQUEST
    # A shared verb: about something on the computer, or "it", "this", "that".
    if COMPUTER_WORDS & set(rest):
        return REQUEST
    if rest and rest[0] in _OBJECT_ONLY and (len(rest) == 1 or rest[1] in _AFTER_PRONOUN):
        return REQUEST
    return UNSURE


def _sentence(words: list[str]) -> float:
    n = len(words)
    # The wake word said to the computer: first or after a greeting, then a
    # comma or a request ("hey freefall, open my mail"); last, after a comma.
    for i, w in enumerate(words[:4]):
        if w in WAKE_WORDS:
            after = words[i + 1] if i + 1 < n else ","
            if after == "," or (after not in NOT_A_COMMAND and after not in ("or", "and")):
                if all(x in FILLERS or x == "," or x in GREETINGS for x in words[:i]):
                    return WAKE
    if n > 2 and words[-2] == "," and words[-1] in WAKE_WORDS:
        return WAKE
    # Fillers before the request ("okay, so ..."; "like," only before a comma).
    i = 0
    while i < n and (words[i] in FILLERS or words[i] == "," or words[i : i + 2] == ["like", ","]):
        i += 1
    words = words[i:]
    if not words:
        return UNSURE
    # "James, ..." talks to James.
    if len(words) > 1 and words[1] == ",":
        return NAMED_PERSON
    # "..., Maya?" talks to Maya.
    if len(words) > 2 and words[-2] == "," and words[-1] not in NOT_A_NAME:
        return NAMED_PERSON
    for cue in POLITE:
        if tuple(words[: len(cue)]) == cue:
            rest = words[len(cue) :]
            while rest and rest[0] in ("please", "just", ","):
                rest = rest[1:]
            return _imperative(rest)
    if words[0] in WH:
        body = set(words[1:])
        if body & COMPUTER_WORDS and not body & CHAT:
            return QUESTION
        return UNSURE
    return _imperative(words)


def addressed(text: str) -> float:
    """P(an English transcript is a request to the computer), from its form."""
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    best = None
    for s in _SENTENCE.findall(text):
        words = _WORD.findall(s.lower())
        if words:
            p = _sentence(words)
            best = p if best is None else max(best, p)
    return UNSURE if best is None else best
