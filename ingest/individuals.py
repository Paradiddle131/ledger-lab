"""Hash each vendor or payee who is a person; organisations pass through.

Doubt means a person. The hash has a fixed length, so it leaks neither the name nor its length.
"""

import hmac
import os
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping

KEY_VARIABLE = "LEDGER_LAB_HASH_KEY"
MIN_KEY_LENGTH = 32

LEGAL_FORM_SUFFIXES = (
    ("ltd",),
    ("limited",),
    ("plc",),
    ("public", "limited", "company"),
    ("llp",),
    ("cic",),
    ("community", "interest", "company"),
    ("bv",),
    ("nv",),
    ("inc",),
    ("incorporated",),
    ("corp",),
    ("corporation",),
    ("llc",),
    ("limited", "liability", "company"),
    ("pllc",),
)
# Dutch forms that also read as initials.
INITIALS_FORMS = frozenset({("bv",), ("nv",)})
LEGAL_FORM_PREFIXES = frozenset({"stichting", "vereniging", "coöperatie", "cooperatie"})
COOPERATIVE_SUFFIXES = frozenset({"ua", "wa", "ba"})

# Words that make a name a person's anywhere.
PERSON_MARKERS = frozenset(
    {"ta", "tas", "dba", "aka", "fka", "hodn", "estate", "exor", "exors", "executor", "executors"}
    | {"executrix", "atf", "deceased"}
)
# Words that leave doubt about a legal form.
DOUBT_WORDS = frozenset(
    {"and", "en", "or", "andor", "as", "for", "via", "per", "attn", "care", "with", "obo", "x"}
    | {"plus", "und", "vs", "v", "versus", "doing", "handelend", "onder", "namens", "tav", "tnv"}
    | {"pa", "trust", "trustee", "trustees"}
    | {"mr", "mrs", "ms", "miss", "mx", "dr", "prof", "sir", "dame", "lady", "lord", "rev"}
    | {"dhr", "mevr", "mw", "drs", "ir", "ing"}
    | {"esq", "jr", "junior", "sr", "senior", "ii", "iii", "phd", "md", "dds", "cpa"}
    | {"exec", "exr", "admin", "administrator", "administratrix", "guardian", "minor", "heir"}
    | {"heirs", "beneficiary", "receiver", "liquidator", "attorney", "poa", "custodian", "cust"}
    | {"utma", "ugma", "payee", "plaintiff", "claimant", "personally", "herself", "himself"}
    | {"self", "sole", "trader", "agent", "rep", "representative", "ttee", "uta", "fbo", "re"}
    | {"ref", "inz", "eo", "cs", "mother", "father", "parent", "son", "daughter", "wife"}
    | {"husband", "spouse", "widow", "widower", "tr", "name"}
)
# Particles, not company words before `B.V.`.
PARTICLES = frozenset({"de", "der", "den", "van", "von", "het", "te", "ter", "ten", "'t", "op"})

# Free-text introducers; `Ltd T/A` is a brand.
INTRODUCERS = re.compile(
    r"(?<![^\W_])(?:estate|executors?|executrix|exors?)\s+of\s+[^\W\d_]"
    r"|(?<![^\W_])deceased(?![^\W_])"
)
ALIASES = re.compile(
    r"(?<![^\W_])(?:t\s*/\s*a|trading\s+as|a\.?k\.?a\.?|f\.?k\.?a\.?|d\s*/?\s*b\s*/?\s*a)"
    r"\s+[^\W\d_]"
)
PLAIN_WORD = re.compile(r"^[^\W_]+(?:'[^\W_]+)*$")
FORM_WORD = re.compile(r"^[^\W\d_]+(?:\.[^\W\d_]+)*$")
NOT_A_LETTER = re.compile(r"[\W_]")
SPELLINGS = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "‚": "'",
        "‛": "'",
        "′": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "‟": '"',
        "″": '"',
        "​": " ",
    }
)


class NoHashKeyError(RuntimeError):
    """Raised when the hash key is missing or too short."""


def hash_key(env: Mapping[str, str] | None = None) -> bytes:
    """The HMAC key from the environment; raises without echoing it."""
    value = (os.environ if env is None else env).get(KEY_VARIABLE, "")
    if not value.strip():
        raise NoHashKeyError(f"{KEY_VARIABLE} is unset: refusing to read any name without it")
    if len(value) < MIN_KEY_LENGTH:
        raise NoHashKeyError(f"{KEY_VARIABLE} must be at least {MIN_KEY_LENGTH} characters")
    return value.encode()


def normalise(name: str) -> str:
    """The form a name is classified and hashed in: NFKC, case folded, invisibles dropped."""
    text = unicodedata.normalize("NFKC", name).translate(SPELLINGS)
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    folded = " ".join(text.casefold().split())
    return " ".join(folded.strip(" .,;:").split())


def _bare(word: str) -> str:
    return NOT_A_LETTER.sub("", word)


def _one_party(body: list[str], initials_form: bool) -> bool:
    """True only when the words beside a legal form can be nothing but one company's name."""
    if not body:
        return False
    if body[-1].endswith(","):
        body = [*body[:-1], body[-1][:-1]]
    if not all(PLAIN_WORD.match(word) for word in body):
        return False
    if any(word in DOUBT_WORDS for word in body):
        return False
    if initials_form:
        return len([w for w in body if len(w) > 1 and w not in PARTICLES]) >= 2
    return True


def _has_legal_form(words: list[str]) -> bool:
    for suffix in LEGAL_FORM_SUFFIXES:
        tail = words[-len(suffix) :]
        if (
            len(tail) == len(suffix)
            and all(FORM_WORD.match(w) for w in tail)
            and tuple(map(_bare, tail)) == suffix
        ):
            return _one_party(words[: -len(suffix)], suffix in INITIALS_FORMS)
    if words and words[0] in LEGAL_FORM_PREFIXES:
        body = words[1:]
        if body and FORM_WORD.match(body[-1]) and _bare(body[-1]) in COOPERATIVE_SUFFIXES:
            body = body[:-1]
        return _one_party(body, initials_form=False)
    return False


def _marker_spellings(words: list[str]) -> set[str]:
    """Bare, unaccented words, plus runs of single letters joined (`t a` as `ta`)."""
    bare = [
        "".join(c for c in unicodedata.normalize("NFKD", _bare(w)) if not unicodedata.combining(c))
        for w in words
    ]
    spellings, run = set(bare), ""
    for word in [*bare, ""]:
        if len(word) == 1:
            run += word
        else:
            spellings.add(run)
            run = ""
    return spellings


def _classify(normalised: str, register: frozenset[str]) -> bool:
    if marks_a_person(normalised):
        return False
    return normalised in register or _has_legal_form(normalised.split())


def marks_a_person(normalised: str) -> bool:
    """True when a name carries a person marker, which no legal form overrides."""
    return bool(_marker_spellings(normalised.split()) & PERSON_MARKERS)


def introduces_a_person(text: str) -> bool:
    """True when free text introduces a person: an estate, executors, or a trading-as name."""
    normalised = normalise(text)
    if INTRODUCERS.search(normalised):
        return True
    return any(
        not _ends_in_a_legal_form(normalised[: alias.start()].split())
        for alias in ALIASES.finditer(normalised)
    )


def _ends_in_a_legal_form(words: list[str]) -> bool:
    return any(tuple(map(_bare, words[-len(suffix) :])) == suffix for suffix in LEGAL_FORM_SUFFIXES)


def is_organisation(name: str, organisations: Iterable[str] = ()) -> bool:
    """True only on positive evidence of an organisation; any doubt answers False (a person)."""
    return _classify(normalise(name), frozenset(map(normalise, organisations)))


def pseudonymiser(
    env: Mapping[str, str] | None = None, organisations: Iterable[str] = ()
) -> Callable[[str | None], str | None]:
    """Pass organisations through and hash people's names; a blank payee stays None."""
    as_person = person_hasher(env)
    known = frozenset(map(normalise, organisations))

    def hide(name: str | None) -> str | None:
        if name is None:
            return None
        normalised = normalise(name)
        if not normalised:
            return None
        if _classify(normalised, known):
            return name
        return as_person(name)

    return hide


def person_hasher(env: Mapping[str, str] | None = None) -> Callable[[str], str]:
    """Hash any name as a person's: `person:` plus the HMAC of its normalised form."""
    key = hash_key(env)
    return lambda name: "person:" + _digest(key, normalise(name).encode())


def identifier_hasher(env: Mapping[str, str] | None = None) -> Callable[[str], str]:
    """Hash a vendor id to `id:` plus an HMAC under its own label, still a join key."""
    key = hash_key(env)
    return lambda ident: "id:" + _digest(key, b"id\0" + ident.strip().encode())


def _digest(key: bytes, data: bytes) -> str:
    return hmac.new(key, data, "sha256").hexdigest()
