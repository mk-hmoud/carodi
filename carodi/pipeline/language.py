"""Which language does this job need?

Two signals, neither needing a model: the language the posting is written in,
and an explicit demand inside an English one ("fluent German required"). Both
only ever hold a role back, never delete it, so a wrong guess costs a look at
/held rather than an opportunity.
"""

from __future__ import annotations

import re

NAMES = {
    "en": "English", "de": "German", "sv": "Swedish", "fr": "French", "nl": "Dutch",
    "es": "Spanish", "it": "Italian", "pt": "Portuguese", "da": "Danish", "no": "Norwegian",
    "fi": "Finnish", "pl": "Polish", "cs": "Czech", "tr": "Turkish", "ar": "Arabic",
}

#: Common function words. Chosen to be frequent and, as far as possible, unique
#: to one language in the list.
_STOPWORDS = {
    "en": "the and of to with for you our we are is will as your this be on have",
    "de": "und die der wir mit für sie das von den ist ein eine zu bei auf dich deine oder",
    "sv": "och att som är vi för av på med du ett till det har kommer inom eller dig",
    "fr": "et les des vous nous une dans pour sur est avec votre au du aux notre qui",
    "nl": "het een en van je wij voor met zijn aan bij ons jouw naar wordt ook onze",
    "es": "y los las una para con del que nuestro en por como se tu más",
    "it": "e gli della per con una che del sono nel alla di il nostro",
    "pt": "e os as uma para com do da que em você nosso dos na",
    "da": "og at er vi til af på med du det som har vores dig ikke",
    "no": "og å er vi til av på med du det som har våre deg ikke",
    "pl": "i w z na do oraz się jest dla że od pracy",
    "tr": "ve bir için ile bu olarak en veya çalışma olan",
}
_STOPWORDS = {code: frozenset(words.split()) for code, words in _STOPWORDS.items()}
_WORD = re.compile(r"[^\W\d_]+")

_BY_NAME = {name.casefold(): code for code, name in NAMES.items() if code != "en"}
_NAME = "|".join(_BY_NAME)
_LEVEL = r"(?:fluent|fluency|proficien\w+|native|business[- ]level|c1|c2|b2)"
_DEMAND = re.compile(
    rf"\b{_LEVEL}\b(?:\s+(?:in|level|or|and|english|both|written|spoken|command|of)\b|[\s,&/])*\s*"
    rf"({_NAME})\b"
    rf"|\b({_NAME})\b\s*(?:\(|language|skills|at|on|level|-|:|,|\s)*\s*{_LEVEL}\b",
    re.IGNORECASE,
)


def detect(text: str) -> str | None:
    """The language a text is written in, or None when there is too little to tell."""
    words = _WORD.findall((text or "").casefold())[:600]
    if len(words) < 25:
        return None
    share = {
        code: sum(w in stop for w in words) / len(words) for code, stop in _STOPWORDS.items()
    }
    best = max(share, key=share.__getitem__)
    return best if share[best] >= 0.08 else None


def demanded(text: str) -> set[str]:
    """Languages an otherwise readable posting explicitly insists on."""
    return {_BY_NAME[(a or b).casefold()] for a, b in _DEMAND.findall(text or "")}


def missing(text: str, stated: list | None, spoken: set[str]) -> list[str]:
    """Names of the languages this role needs that you do not speak.

    `stated` is what the LLM read, when it ran. It replaces the regex, which
    cannot tell "fluent German" from "fluent German is a plus", but not the
    written language: a posting in German is a German-speaking job.
    """
    if not spoken:
        return []
    needed = {str(c).casefold() for c in stated} if stated is not None else demanded(text)
    if written := detect(text):
        needed.add(written)
    return sorted(NAMES.get(c, c) for c in needed - spoken)
