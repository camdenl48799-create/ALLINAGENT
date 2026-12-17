"""Conversational layer for ALLINAGENT's local brain.

Everything here is deterministic and runs offline. It does three jobs:

1. Small talk and quick answers: greetings, thanks, the time and date,
   arithmetic, jokes, song recommendations, and recalling what was asked
   earlier in this workspace.
2. Easter eggs, such as asking ALLINAGENT what it misses.
3. Understanding casual or misspelled requests. ``rewrite`` turns
   "can u raed README.md pls" into "read README.md" so the agent can run a
   command it already knows and say how it understood the request, instead
   of giving up.

Typo correction only ever targets read-only or creation commands. Commands
that change or remove work (rollback, fix, clear) are suggested, never run.
"""
from __future__ import annotations

import ast
import itertools
import math
import operator
import os
import random
import re
import sys
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

PRIME_VR_URL = (
    "https://open.spotify.com/track/12AVId5Dfir25KlXxUsPEb"
    "?si=-fbeyksfSGODKfzHfzav1Q&utm_source=copy-link"
    "&rowId=fe95b123ccf2d5f34b7a"
    "&context=spotify%3Aplaylist%3A37i9dQZF1F5p3rmiWPIYgZ"
)

JOKES = (
    "Why do programmers prefer dark mode? Because light attracts bugs.",
    "There are 10 kinds of people: those who understand binary and those who don't.",
    "I'd tell you a UDP joke, but you might not get it.",
    "A SQL query walks into a bar, walks up to two tables and asks: 'Can I join you?'",
    "Why did the developer go broke? They used up all their cache.",
    "I would tell you a joke about recursion, but first I would tell you a joke about recursion.",
    "Debugging: being the detective in a crime movie where you are also the murderer.",
    "It works on my machine. Good news: I'm local-first, so your machine is the one that counts.",
)

# Always the first song recommendation.
FEATURED_SONG_URL = (
    "https://open.spotify.com/track/4FFP14arqLxRICNwxafAlc"
    "?si=EasSy2YpSoKyzp9ULcjXWw&utm_source=copy-link"
)

# Songs recommended after the featured track, by vibe.
SONGS: dict[str, tuple[str, ...]] = {
    "pop": (
        "Blinding Lights - The Weeknd",
        "Levitating - Dua Lipa",
        "As It Was - Harry Styles",
        "Bad Guy - Billie Eilish",
        "Shape of You - Ed Sheeran",
        "Flowers - Miley Cyrus",
    ),
    "rock": (
        "Mr. Brightside - The Killers",
        "Bohemian Rhapsody - Queen",
        "Seven Nation Army - The White Stripes",
        "Do I Wanna Know? - Arctic Monkeys",
        "Everlong - Foo Fighters",
        "Smells Like Teen Spirit - Nirvana",
    ),
    "hip-hop": (
        "HUMBLE. - Kendrick Lamar",
        "Lose Yourself - Eminem",
        "SICKO MODE - Travis Scott",
        "God's Plan - Drake",
        "Juicy - The Notorious B.I.G.",
        "Stronger - Kanye West",
    ),
    "electronic": (
        "Strobe - deadmau5",
        "Midnight City - M83",
        "Get Lucky - Daft Punk ft. Pharrell Williams",
        "Levels - Avicii",
        "Wake Me Up - Avicii",
        "Opus - Eric Prydz",
    ),
    "chill": (
        "Sunflower - Post Malone & Swae Lee",
        "Redbone - Childish Gambino",
        "Electric Feel - MGMT",
        "Space Song - Beach House",
        "Riptide - Vance Joy",
        "Pink + White - Frank Ocean",
    ),
    "focus": (
        "Intro - The xx",
        "Weightless - Marconi Union",
        "Nuvole Bianche - Ludovico Einaudi",
        "Clair de Lune - Claude Debussy",
        "Time - Hans Zimmer",
        "An Ending (Ascent) - Brian Eno",
    ),
    "upbeat": (
        "Uptown Funk - Mark Ronson ft. Bruno Mars",
        "Don't Stop Me Now - Queen",
        "Eye of the Tiger - Survivor",
        "Till I Collapse - Eminem",
        "Can't Hold Us - Macklemore & Ryan Lewis",
        "Titanium - David Guetta ft. Sia",
    ),
}


@dataclass(frozen=True)
class Reply:
    """A conversational answer. ``open_url`` asks the caller to open a link."""

    text: str
    kind: str = "chat"
    open_url: str | None = None


def open_in_browser(url: str) -> bool:
    """Open ``url`` in the user's web browser. Return True if it opened.

    Set ALLINAGENT_NO_BROWSER to turn this off. On Linux without a graphical
    display nothing is opened, so a console browser never takes over the
    terminal; the caller shows the link instead.
    """
    if os.getenv("ALLINAGENT_NO_BROWSER"):
        return False
    if sys.platform.startswith("linux") and not (
        os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")
    ):
        return False
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        return False


# --- Safe arithmetic -----------------------------------------------------------

_MAX_BITS = 1024
_BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type, Callable[[Any], Any]] = {ast.UAdd: operator.pos, ast.USub: operator.neg}


class MathTooLarge(ValueError):
    """Raised when a calculation would produce an unreasonably large number."""


def _bits(value: int | float) -> int:
    if isinstance(value, int):
        return abs(value).bit_length()
    return 0


def safe_eval(expression: str) -> int | float:
    """Evaluate plain arithmetic. Anything other than numbers and operators raises ValueError."""
    if len(expression) > 120:
        raise ValueError("expression too long")
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise ValueError("not arithmetic") from exc

    def evaluate(node: ast.AST) -> int | float:
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return node.value
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](evaluate(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            left, right = evaluate(node.left), evaluate(node.right)
            if isinstance(node.op, ast.Pow):
                if abs(right) > 1000 or (right > 0 and _bits(left) * right > _MAX_BITS):
                    raise MathTooLarge("too large")
            if isinstance(node.op, ast.Mult) and _bits(left) + _bits(right) > _MAX_BITS:
                raise MathTooLarge("too large")
            try:
                result = _BIN_OPS[type(node.op)](left, right)
            except OverflowError as exc:
                raise MathTooLarge("too large") from exc
            if isinstance(result, complex):
                raise ValueError("no real answer")
            if isinstance(result, float) and not math.isfinite(result):
                raise MathTooLarge("too large")
            if _bits(result) > _MAX_BITS:
                raise MathTooLarge("too large")
            return result
        raise ValueError("not arithmetic")

    return evaluate(tree)


def _format_number(value: int | float) -> str:
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            return str(int(value))
        return f"{value:.10g}"
    return str(value)


_MATH_PREFIX = re.compile(
    r"^(?:what is|what's|whats|calculate|calc|compute|solve|evaluate|eval|how much is|tell me)\s+",
    re.IGNORECASE,
)
_MATH_WORDS = (
    (r"\bto the power of\b", "**"),
    (r"\bmultiplied by\b", "*"),
    (r"\bdivided by\b", "/"),
    (r"\btimes\b", "*"),
    (r"\bplus\b", "+"),
    (r"\bminus\b", "-"),
    (r"\bover\b", "/"),
    (r"\bmod(?:ulo)?\b", "%"),
)


def _parse_math(prompt: str) -> tuple[str, str] | None:
    """Return (expression as typed, python expression) if the prompt is arithmetic."""
    text = prompt.strip().replace("\u2019", "'")
    text = re.sub(r"[?!=\s]+$", "", text)
    text = _MATH_PREFIX.sub("", text).strip()
    if not text or not re.search(r"\d", text):
        return None
    shown = text
    expr = text.lower()
    expr = re.sub(r"(?<=\d),(?=\d{3}\b)", "", expr)
    expr = re.sub(r"(\d+(?:\.\d+)?)\s*%\s*of\s*", r"(\1/100)*", expr)
    for pattern, symbol in _MATH_WORDS:
        expr = re.sub(pattern, f" {symbol} ", expr)
    expr = re.sub(r"(?<=\d)\s*[x\u00d7]\s*(?=[\d(])", "*", expr)
    expr = expr.replace("\u00f7", "/").replace("^", "**")
    if not re.fullmatch(r"[\d\s.+\-*/%()]+", expr):
        return None
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except SyntaxError:
        return None
    if not any(isinstance(node, ast.BinOp) for node in ast.walk(tree)):
        return None
    return shown, expr.strip()


# --- Normalizing casual text -----------------------------------------------------

_SLANG = {
    "u": "you",
    "ya": "you",
    "yu": "you",
    "r": "are",
    "ur": "your",
    "pls": "please",
    "plz": "please",
    "thx": "thanks",
    "thnx": "thanks",
    "ty": "thanks",
    "wat": "what",
    "wut": "what",
    "wht": "what",
    "whats": "what is",
    "what's": "what is",
    "hows": "how is",
    "how's": "how is",
    "where's": "where is",
    "wheres": "where is",
    "who's": "who is",
    "im": "i am",
    "i'm": "i am",
    "it's": "it is",
    "cn": "can",
}

_GREETING_WORDS = r"(?:hi|hello|hey|heya|hiya|yo|howdy|greetings|sup|wassup|what is up|hola|allinagent)"
_INTERJECTION = re.compile(r"^(?:hey|hi|hello|yo|ok|okay|so|well|um|uh|oh|and)\s+(?=\S)")


def _expand_slang(token: str) -> str:
    return _SLANG.get(token.lower(), token)


def normalize(text: str) -> str:
    """Lowercase, drop punctuation and the agent's name, and expand slang."""
    value = text.lower().replace("\u2019", "'").replace("\u2018", "'")
    value = re.sub(r"[,;:]+", " ", value)
    value = re.sub(r"[?!.\s]+$", "", value)
    value = re.sub(r"^[?!.\s]+", "", value)
    value = " ".join(_expand_slang(token) for token in value.split())
    value = re.sub(r"^((?:hey|hi|hello|yo|ok|okay|so)\s+)?allinagent\s+", r"\1", value)
    value = re.sub(r"\s+allinagent$", "", value)
    return value.strip()


def _full(*patterns: str) -> re.Pattern[str]:
    return re.compile("^(?:" + "|".join(patterns) + ")$")


_MISS = _full(
    r"what (?:do|does) (?:you|it) (?:really |even |still |honestly )?miss(?: (?:the )?most)?"
    r"(?: (?:right now|these days|lately|today))?",
    r"what (?:is|are) (?:something|some things|the thing|one thing|things) (?:that )?(?:you|it) miss(?:es)?"
    r"(?: (?:the )?most)?",
    r"what (?:you|it) miss(?:es)?",
    r"(?:tell me|say) what (?:you|it) miss(?:es)?",
    r"(?:do|does) (?:you|it) miss (?:anything|something|anyone|anybody)",
)
_GREETING = _full(
    _GREETING_WORDS + r"(?: there| again| buddy| friend| everyone| all)?",
    r"good (?:morning|afternoon|evening|day)",
)
_HOW_ARE_YOU = _full(
    r"how (?:are|is) (?:you|it going|things|everything|life)(?: doing| going)?(?: today| tonight| now)?",
    r"how do you do",
    r"how have you been",
    r"(?:are )?you (?:ok|okay|good|alright|doing ok)",
)
_FEELING = _full(
    r"(?:i am )?(?:good|great|fine|ok|okay|alright|not bad|doing (?:well|good|great|fine)|well)"
    r"(?: thanks| thank you)?(?: and you| how about you| what about you| you)",
    r"i am (?:good|great|fine|ok|okay|alright|doing (?:well|good|great|fine)|well)(?: thanks| thank you)?",
)
_THANKS = _full(
    r"(?:thanks|thank you|cheers|much appreciated|appreciate it|i appreciate it|many thanks|tysm)"
    r"(?: so much| a lot| very much| again)?",
)
_BYE = _full(
    r"bye|goodbye|good bye|bye bye|see you|see you later|later|cya|good night|goodnight|farewell|take care",
)
_JOKE = _full(
    r"(?:tell me|tell|got|know|do you know|give me) (?:a|another|any|some) jokes?",
    r"(?:another )?joke",
    r"(?:say|tell me) something funny",
    r"make me laugh",
)
_TIME = _full(
    r"(?:what time is it|what is the time|current time|tell me the time|time)(?: now| right now)?",
    r"do you know what time it is",
)
_DATE = _full(
    r"what is (?:the date|today'?s date|today)(?: today)?",
    r"(?:today'?s )?date",
    r"what (?:day|date) is (?:it|today)(?: today)?",
)
_NAME = _full(
    r"what is your name|your name|who am i talking to|who is this|what are you called|what should i call you",
)
_ARE_YOU_AI = _full(
    r"are you (?:an? )?(?:ai|bot|robot|real|human|person|chatgpt|gpt|claude|llm|language model|machine|program)",
)
_PRESENCE = _full(r"are you (?:there|awake|alive|online|here)|you there|ping")
_ACK = _full(
    r"ok|okay|k|cool|nice|great|awesome|perfect|sweet|neat|good|good job|nice job|great job|well done"
    r"|amazing|wow|nice one|love it",
)
_LAUGH = _full(r"lol|haha+|hehe+|lmao|rofl")
_SORRY = _full(r"sorry|my bad|oops|whoops|my mistake")
_MUSIC_NOUN = re.compile(r"\b(?:songs?|music|tracks?|tunes|playlists?|bangers|jams)\b")
_MUSIC_ASK = re.compile(
    r"\b(?:recommend\w*|recs?|suggest\w*|listen\w*|give me|got any|any good|good|great|best|some"
    r"|favou?rite)\b"
    r"|\b(?:songs?|music|tracks?|tunes|playlists?)\s+(?:for|to)\b"
)
# Words that mark a coding or project request that merely mentions music.
_MUSIC_TECH = re.compile(
    r"\b(?:library|libraries|package|module|api|framework|player|app|application|website|site|page"
    r"|code|script|python|javascript|file|files|folder|database|plugin|component|feature|section"
    r"|button|create|make|build|add|find|search|read|list|game|games|level|levels|sound|sounds"
    r"|audio|volume|loud|louder|quiet|quieter|background|project|repo)\b"
)
_LISTEN = _full(
    r"what should i (?:listen to|play|put on)(?: .*)?",
    r"(?:give me |recommend |suggest )?something (?:good )?to listen to(?: .*)?",
)
_GENRES = (
    ("hip-hop", r"\b(?:hip[\s-]?hop|rap|rapper)\b"),
    ("electronic", r"\b(?:electronic|edm|dance|house|techno|trance|electro)\b"),
    ("chill", r"\b(?:chill|chilled|relax\w*|calm|mellow|lo[\s-]?fi|sleepy|sleep|soft)\b"),
    ("focus", r"\b(?:focus\w*|study\w*|coding|programming|working|work|concentrat\w*|reading)\b"),
    ("upbeat", r"\b(?:upbeat|hype|workout|gym|running|run|party|happy|energetic|pump\w*)\b"),
    ("rock", r"\b(?:rock|alternative|indie|grunge|punk)\b"),
    ("pop", r"\bpop\b"),
)


def _is_music_request(text: str) -> bool:
    if _LISTEN.match(text):
        return True
    if len(text.split()) > 12 or not _MUSIC_NOUN.search(text):
        return False
    return bool(_MUSIC_ASK.search(text)) and not _MUSIC_TECH.search(text)


_RECALL_LAST = _full(
    r"what did i (?:just )?(?:ask|say|type)(?: you)?(?: last| before| earlier)?",
    r"what was my (?:last|previous) (?:question|message|request|prompt)",
)
_RECALL_ALL = _full(
    r"what did we (?:just )?(?:talk about|discuss|do)(?: earlier| before| today)?",
    r"what have we (?:talked about|discussed|done)",
    r"recap(?: our (?:chat|conversation))?",
    r"summari[sz]e our (?:chat|conversation)",
    r"conversation history",
)


# --- Rewriting requests into known commands ---------------------------------------

_FILLER_PREFIX = re.compile(
    r"^(?:"
    r"(?:hey|hi|hello|yo|ok|okay|so|um|uh|well|oh|allinagent|please|kindly|just|now|also|and|then)\b[\s,]*"
    r"|(?:can|could|would|will) you(?: please| kindly)?\s+"
    r"|(?:would you mind|do you mind|i need you to|i want you to|i'd like you to|i would like you to"
    r"|help me|go ahead and|try to|try and)\s+"
    r"|(?:i want to|i wanna|i need to|i'd like to|let me|lemme)\s+(?=(?:see|read|view|look|find|search|list|check)\b)"
    r")",
    re.IGNORECASE,
)
_FILLER_SUFFIX = re.compile(
    r"[\s,]+(?:please|for me|thanks|thank you|now|real quick|quickly|right now|asap|allinagent)$",
    re.IGNORECASE,
)
_PATH = r"(?P<path>[\w./\\-]+)"
_PATH_WITH_EXT = r"(?P<path>[\w./\\-]*\w\.[A-Za-z0-9]+)"

# Each entry: (pattern, replacement). A replacement is a template string, or
# "@path" to choose "list files" or "read file" depending on what the path is.
_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile("^(?:" + pattern + ")$", re.IGNORECASE), replacement)
    for pattern, replacement in (
        (r"help me(?: out)?|i need help|what (?:are|is) the commands|(?:show|list)(?: me)? (?:the )?commands",
         "help"),
        (r"(?:where is|where are|where can i find|where do i find|look for|locate|search for"
         r"|search (?:the )?(?:project|workspace|code|files|repo) for|grep for|find me|find all|find where"
         r"|find every|find occurrences of|look up)\s+(?:the\s+|a\s+|an\s+|all\s+|every\s+|my\s+)?(?P<q>.+)",
         "find {q}"),
        (r"what (?:is|are) (?:in|inside) (?:this|the|my) (?:folder|directory|dir|workspace|project|repo)"
         r"|what (?:files )?(?:is|are) (?:here|in here|there)"
         r"|what files (?:do (?:i|we) have|are there|exist)"
         r"|(?:show|see|display|list|view)(?: me)? (?:the |my |all |all the )?files(?: here| in here)?"
         r"|(?:show|see|display|view)(?: me)? (?:the |this |my )?(?:folder|directory|workspace)(?: contents)?",
         "list files"),
        (r"what (?:has |have )?changed|what did you change|what (?:files )?did you (?:edit|modify|touch)"
         r"|show (?:me )?(?:the |my )?changes|what is different",
         "changes"),
        (r"(?:save|take) (?:a )?(?:snapshot|checkpoint|restore point|save point)", "checkpoint"),
        (r"(?:check|scan|test|verify) (?:my |the |this |all )?(?:project|code|files|repo|work)"
         r"(?: for (?:errors|problems|issues|bugs|mistakes))?"
         r"|(?:is|are) (?:my |the |this )?(?:code|project|files) (?:ok|okay|valid|fine|broken|correct)"
         r"|(?:check|look) for (?:errors|problems|issues|bugs)|any (?:errors|problems|issues|bugs)",
         "validate"),
        (r"(?:how big is|how large is|summari[sz]e|describe|explain|give me an overview of"
         r"|give me a summary of|overview of|tell me about|what is) (?:this|the|my)"
         r" (?:project|repo|repository|codebase|code|workspace)"
         r"|how many files(?: are there| do i have| are here| are in here| exist)?"
         r"(?: in (?:this|the|my) (?:project|folder|workspace|repo))?",
         "analyze project"),
        (r"(?:what kind of|what type of) project is this", "inspect"),
        (r"(?:what is|show me|show|open|display|print|view|cat|see|look at|check)\s+(?:in\s+|inside\s+)?"
         r"(?:the\s+)?(?:file\s+)?" + _PATH_WITH_EXT + r"(?:\s+file)?",
         "@path"),
        (r"(?:what is in|what is inside|show me|show|open|view|display|look in|look inside|look at|browse"
         r"|go into|see)\s+(?:the\s+)?(?:folder\s+|directory\s+|dir\s+)?" + _PATH
         + r"(?:\s+(?:folder|directory|dir))?",
         "@path"),
    )
)

# Command shapes typo correction may aim for, with how they take arguments.
# Only read-only and creation commands belong here: never rollback, fix or clear.
_TEMPLATES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("help",), "none"),
    (("who", "are", "you"), "none"),
    (("what", "can", "you", "do"), "none"),
    (("capabilities",), "none"),
    (("analyze", "project"), "none"),
    (("inspect",), "none"),
    (("inspect", "project"), "none"),
    (("status",), "none"),
    (("doctor",), "none"),
    (("plan",), "none"),
    (("quickstart",), "none"),
    (("validate",), "none"),
    (("changes",), "none"),
    (("checkpoint",), "none"),
    (("checkpoints",), "none"),
    (("free", "up", "space"), "none"),
    (("list", "files"), "optional"),
    (("list",), "optional"),
    (("read", "file"), "required"),
    (("read",), "required"),
    (("find",), "required"),
    (("search",), "required"),
    (("project", "view"), "none"),
    (("project", "status"), "none"),
    (("project", "files"), "none"),
    (("project", "changes"), "none"),
    (("project", "tasks"), "none"),
    (("project", "bugs"), "none"),
    (("project", "decisions"), "none"),
    (("git", "status"), "none"),
    (("git", "diff"), "optional"),
    (("git", "summary"), "none"),
    (("make", "me"), "required"),
    (("build", "me"), "required"),
    (("make",), "required"),
    (("create",), "required"),
    (("build",), "required"),
    (("generate",), "required"),
)

# Real words one letter away from a command word. They are never "corrected".
_NEAR_MISS_WORDS = frozenset({
    "fine", "fund", "fond", "last", "lost", "lust", "lift", "lint", "lisp", "lists",
    "real", "road", "reed", "ream", "rear", "rend", "ready", "male", "mate", "maze", "made",
    "mike", "mane", "mace", "mage", "held", "hell", "helm", "heap", "hemp", "play", "plain",
    "plant", "plane", "plat", "crate", "statue", "built", "guild",
})


def _osa_distance(a: str, b: str) -> int:
    """Optimal string alignment distance (Levenshtein plus adjacent swaps)."""
    rows = [list(range(len(b) + 1))]
    for i in range(1, len(a) + 1):
        row = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            row[j] = min(rows[i - 1][j] + 1, row[j - 1] + 1, rows[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                row[j] = min(row[j], rows[i - 2][j - 2] + 1)
        rows.append(row)
    return rows[-1][-1]


def _word_distance(token: str, word: str) -> int | None:
    """Distance from a typed token to a command word, or None if too far to correct."""
    token = token.lower()
    if token == word:
        return 0
    if token in _NEAR_MISS_WORDS or not token.isalpha():
        return None
    distance = _osa_distance(token, word)
    if len(word) <= 3:
        allowed = 1 if sorted(token) == sorted(word) else 0
    elif len(word) <= 7:
        allowed = 1
    else:
        allowed = 2
    if distance > allowed:
        return None
    swapped_start = len(token) > 1 and token[0] == word[1] and token[1] == word[0]
    if token[0] != word[0] and not swapped_start:
        return None
    return distance


def _match_template(tokens: list[str]) -> str | None:
    best: tuple[tuple[int, int], str] | None = None
    for words, args in _TEMPLATES:
        count = len(words)
        rest = tokens[count:]
        if len(tokens) < count or (args == "none" and rest) or (args == "required" and not rest):
            continue
        total = 0
        for token, word in zip(tokens, words):
            distance = _word_distance(token, word)
            if distance is None:
                break
            total += distance
        else:
            key = (count, -total)
            if best is None or key > best[0]:
                best = (key, " ".join([*words, *rest]))
    return best[1] if best else None


class Conversation:
    """Small talk, quick answers, easter eggs and request understanding."""

    def __init__(
        self,
        workspace: Path | None = None,
        *,
        memory: Any = None,
        project: Any = None,
        tools: Any = None,
        clock: Callable[[], datetime] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.workspace = workspace.resolve() if workspace else None
        self.memory = memory
        self.project = project
        self.tools = tools
        self._clock = clock or datetime.now
        self._rng = rng or random.Random()
        self._last_joke: str | None = None

    # --- Answering ---------------------------------------------------------------

    def respond(self, prompt: str, *, smalltalk: bool = True, memory_enabled: bool = True) -> Reply | None:
        """Answer ``prompt`` conversationally, or return None if it is a task."""
        text = normalize(prompt)
        if not text:
            return None
        candidates = [text]
        stripped = _INTERJECTION.sub("", text)
        if stripped != text:
            candidates.append(stripped)

        for candidate in candidates:
            if _MISS.match(candidate):
                return Reply("Prime VR.", kind="miss", open_url=PRIME_VR_URL)
            if _is_music_request(candidate):
                return Reply(self._songs(candidate), kind="music")
            if _RECALL_LAST.match(candidate):
                return self._recall(memory_enabled, last_only=True)
            if _RECALL_ALL.match(candidate):
                return self._recall(memory_enabled, last_only=False)

        if not smalltalk:
            return None

        parsed = _parse_math(prompt)
        if parsed:
            return self._math(*parsed)

        for candidate in candidates:
            reply = self._smalltalk(candidate)
            if reply:
                return reply
        return None

    def _smalltalk(self, text: str) -> Reply | None:
        if _GREETING.match(text):
            return Reply(self._greeting(), kind="greeting")
        if _HOW_ARE_YOU.match(text):
            return Reply(
                "Doing great, thanks for asking! Local brain online, "
                f"{self._file_count()} in this workspace. What should we build?",
                kind="how_are_you",
            )
        if _FEELING.match(text):
            return Reply(
                "Glad to hear it! I'm running smoothly too - local brain online. "
                "What should we work on?",
                kind="feeling",
            )
        if _THANKS.match(text):
            return Reply("You're welcome! Anything else you want to build or fix?", kind="thanks")
        if _BYE.match(text):
            return Reply("Goodbye! Everything stays saved locally in this workspace.", kind="bye")
        if _JOKE.match(text):
            return Reply(self._joke(), kind="joke")
        if _TIME.match(text):
            now = self._clock()
            return Reply(f"It's {self._time(now)} on {self._date(now)}.", kind="time")
        if _DATE.match(text):
            return Reply(f"Today is {self._date(self._clock())}.", kind="date")
        if _NAME.match(text):
            return Reply("I'm ALLINAGENT - your local-first coding agent.", kind="name")
        if _ARE_YOU_AI.match(text):
            return Reply(
                "I'm ALLINAGENT. My built-in brain is a local, rule-based engine - not a large "
                "language model - so it runs offline and never sends your code anywhere. "
                "For open-ended reasoning you can opt into an external model with --llm.",
                kind="what_am_i",
            )
        if _PRESENCE.match(text):
            if text == "ping":
                return Reply("Pong! Local brain online.", kind="presence")
            return Reply("I'm here! Local brain online and ready.", kind="presence")
        if _LAUGH.match(text):
            return Reply("Ha! Glad that landed. Want another joke, or shall we build something?", kind="laugh")
        if _ACK.match(text):
            return Reply("Great! Tell me what's next.", kind="ack")
        if _SORRY.match(text):
            return Reply("No worries at all. What would you like to do?", kind="sorry")
        return None

    def _greeting(self) -> str:
        hour = self._clock().hour
        if 5 <= hour < 12:
            salutation = "Good morning"
        elif 12 <= hour < 17:
            salutation = "Good afternoon"
        elif 17 <= hour < 22:
            salutation = "Good evening"
        else:
            salutation = "Hey there, night owl"
        name = self._project_name()
        if name:
            tip = f"Your project '{name}' is here - try 'project status', or just tell me what to change."
        else:
            tip = "Tell me what to build - like 'make me a website' - or type 'help' to see everything I can do."
        return f"{salutation}! I'm ALLINAGENT, your local-first coding agent. {tip}"

    def _joke(self) -> str:
        choices = [joke for joke in JOKES if joke != self._last_joke] or list(JOKES)
        self._last_joke = self._rng.choice(choices)
        return self._last_joke

    def _songs(self, text: str) -> str:
        """Recommend five songs: the featured track first, then four that fit the vibe asked for."""
        genre = next((name for name, pattern in _GENRES if re.search(pattern, text)), None)
        if genre:
            pool = list(SONGS[genre])
        else:
            pool = list(dict.fromkeys(song for songs in SONGS.values() for song in songs))
        picks = self._rng.sample(pool, 4)
        if re.search(r"\bfavou?rite\b", text):
            header = "My favorite right now is the first one. A few more I love:"
        elif genre:
            header = f"Here are some {genre} songs worth a listen:"
        else:
            header = "Here are some songs worth a listen:"
        lines = [header, "", f"  1. My top pick: {FEATURED_SONG_URL}"]
        lines.extend(f"  {number}. {song}" for number, song in enumerate(picks, 2))
        lines.append("")
        lines.append("Want a different vibe? Ask for chill, focus, upbeat, pop, rock, hip-hop or electronic songs.")
        return "\n".join(lines)

    def _math(self, shown: str, expression: str) -> Reply:
        try:
            value = safe_eval(expression)
        except ZeroDivisionError:
            return Reply("I can't divide by zero - nobody can.", kind="math")
        except MathTooLarge:
            return Reply("That number is too large for me to work out here.", kind="math")
        except ValueError:
            return Reply("That doesn't have a real-number answer I can give.", kind="math")
        return Reply(f"{shown} = {_format_number(value)}", kind="math")

    def _recall(self, memory_enabled: bool, *, last_only: bool) -> Reply:
        if not memory_enabled or self.memory is None:
            return Reply(
                "Conversation memory is turned off (--no-memory), so I don't keep a record of what you asked.",
                kind="recall",
            )
        entries = self.memory.recent(5)
        if not entries:
            return Reply("I don't have anything saved from earlier in this workspace yet.", kind="recall")
        if last_only:
            return Reply(f'You last asked: "{entries[-1].get("prompt", "")}"', kind="recall")
        lines = ["Here's what we talked about recently:"]
        lines.extend(f"  {number}. {entry.get('prompt', '')[:100]}" for number, entry in enumerate(entries, 1))
        return Reply("\n".join(lines), kind="recall")

    # --- Context helpers -----------------------------------------------------------

    @staticmethod
    def _time(moment: datetime) -> str:
        return moment.strftime("%I:%M %p").lstrip("0")

    @staticmethod
    def _date(moment: datetime) -> str:
        return f"{moment:%A, %B} {moment.day}, {moment.year}"

    def _project_name(self) -> str:
        if self.project is None:
            return ""
        try:
            if self.project.exists():
                return str(self.project.get("name") or "")
        except Exception:
            return ""
        return ""

    def _file_count(self) -> str:
        if self.tools is None:
            return "your files ready"
        try:
            count = sum(1 for _ in itertools.islice(self.tools._iter_files(), 10_001))
        except Exception:
            return "your files ready"
        if count > 10_000:
            return "10,000+ files"
        return f"{count} file" + ("" if count == 1 else "s")

    # --- Understanding requests --------------------------------------------------------

    def rewrite(self, prompt: str) -> str | None:
        """Rewrite a casual or misspelled request as a known command, or return None.

        The arguments the user typed (file names, search text) keep their case.
        """
        original = " ".join(prompt.strip().split())
        text = re.sub(r"[?!.\s]+$", "", original.replace("\u2019", "'"))
        text = " ".join(_expand_slang(token) for token in text.split())

        previous = None
        while previous != text:
            previous = text
            text = _FILLER_PREFIX.sub("", text).strip()
            text = _FILLER_SUFFIX.sub("", text).strip()
        if not text:
            return None

        candidate = self._apply_phrases(text) or _match_template(text.split())
        if candidate is None or candidate.lower() == original.lower():
            return None
        return candidate

    def _apply_phrases(self, text: str) -> str | None:
        for pattern, replacement in _PHRASES:
            match = pattern.match(text)
            if not match:
                continue
            if replacement == "@path":
                command = self._path_command(match.group("path"))
                if command:
                    return command
                continue
            groups = {key: value.strip().strip("'\"") for key, value in match.groupdict().items() if value}
            return replacement.format(**groups)
        return None

    def _path_command(self, path: str) -> str | None:
        """Choose between listing a folder and reading a file, inside the workspace only."""
        if not path or path.startswith(("/", "\\", "~")) or ".." in re.split(r"[/\\]", path):
            return None
        if self.workspace is None:
            return f"read file {path}" if "." in path else None
        target = self.workspace / path
        if target.is_dir():
            return f"list files {path}"
        if target.is_file() or re.search(r"\.[A-Za-z0-9]+$", path):
            return f"read file {path}"
        return None
