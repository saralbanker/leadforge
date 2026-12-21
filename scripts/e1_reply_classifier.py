"""Pure reply classifier for the E-1 / E-0 reconcile step. No I/O, no mailbox, no LeadForge imports.

classify_reply(subject, body, headers) -> Verdict(category, rule_id, reason)

Categories, in precedence order (first that applies wins; ambiguity always fails closed):

  UNSUBSCRIBE      an explicit do-not-contact request. Wins over every other signal in the message.
  NEGATIVE_REPLY   a clear decline with no do-not-contact request (the templates tell the reader to
                   reply "no", so a bare "no" is a decline by design).
  AMBIGUOUS_REPLY  anything not classified with confidence: mixed signals, deferrals, non-English
                   text, hostile wording, empty or unreadable bodies, and any classifier exception.
  HUMAN_REPLY      other human engagement.

Only text the sender wrote is read: quoted lines, the quoted-original block, and our own template
sentence are removed first. An UNSUBSCRIBE in the lines below the quote always wins. A reply with nothing
above the quote is read from those lines: any other result is AMBIGUOUS (A_BOTTOM_POSTED) unless it is a
decline under a '>'-quoted original. The verdict never carries message text; `reason` is a fixed phrase per rule.
`headers` is accepted for interface stability and is not read: auto-replies and DSNs are decided upstream.
"""

import re
import unicodedata
from dataclasses import dataclass
from email.message import Message
from html.parser import HTMLParser

UNSUBSCRIBE = "UNSUBSCRIBE"
NEGATIVE_REPLY = "NEGATIVE_REPLY"
AMBIGUOUS_REPLY = "AMBIGUOUS_REPLY"
HUMAN_REPLY = "HUMAN_REPLY"
CATEGORIES = (UNSUBSCRIBE, NEGATIVE_REPLY, AMBIGUOUS_REPLY, HUMAN_REPLY)

MAX_NEGATIVE_WORDS = 60   # a longer message is never accepted as a plain decline
NON_ASCII_LETTER_RATIO = 0.2


@dataclass(frozen=True)
class Verdict:
    category: str
    rule_id: str
    reason: str


def dsn_original_messages(parts, parse_headers):
    for part in parts:
        if part.get_content_type() == "text/rfc822-headers":
            yield parse_headers(part.get_payload(decode=True) or b"")
        elif part.get_content_type() == "message/rfc822":
            payload = part.get_payload()
            if isinstance(payload, list):
                yield from (message for message in payload if isinstance(message, Message))


# --- text preparation -----------------------------------------------------------------------

_QUOTE_CUT_RES = [
    re.compile(r"^\s*on\b[^\n]{0,200}(?:\n[^\n]{0,200})?\bwrote:", re.M),
    re.compile(r"^\s*-{2,}\s*(?:original message|forwarded message|reply above)[^\n]*$", re.M),
    re.compile(r"^\s*_{5,}\s*$", re.M),
    re.compile(r"^\s*from:\s[^\n]*\n\s*(?:sent|date|to):", re.M),
]
_TEMPLATE_SENTENCE_RE = re.compile(r"if this isn'?t relevant,?\s*reply\s*\"?no\"?\s*and i won'?t write again\.?")
_SIGNOFF_LINE_RE = re.compile(r"^\s*sent from my [^\n]*$", re.M)
_HEADER_LINE_RE = re.compile(r"^\s*(?:from|sent|to|cc|bcc|subject|date)\s*:")   # Outlook-style quoted header block


def _normalise(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    s = (s.replace("‘", "'").replace("’", "'").replace("“", '"').replace("”", '"')
          .replace("–", "-").replace("—", "-"))
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ")
    return s.lower()


def _sender_text(lines) -> str:
    """The sender's words from some lines of a body: our template sentence and sign-off removed, spaces collapsed."""
    out = "\n".join(lines)
    out = _TEMPLATE_SENTENCE_RE.sub(" ", out)
    out = _SIGNOFF_LINE_RE.sub(" ", out)
    return re.sub(r"[ \t]+", " ", out).strip()


def strip_quoted(text: str) -> str:
    """The part of a normalised body the sender wrote: no '>' lines, nothing after a quote marker."""
    cut = len(text)
    for rx in _QUOTE_CUT_RES:
        m = rx.search(text)
        if m:
            cut = min(cut, m.start())
    return _sender_text(ln for ln in text[:cut].split("\n") if not ln.lstrip().startswith(">"))


def _below_quote(text: str):
    """(the sender's words below the first quote marker, whether that quote is '>'-prefixed).

    ("", False) when there is no marker. Not the sender's words: '>' lines, and a marker's own lines: its
    attribution, an Outlook 'From/Sent/To/Subject' block directly after it, and any further nested marker.
    """
    lines = text.split("\n")
    spans = [m.span() for rx in _QUOTE_CUT_RES for m in rx.finditer(text)]
    if not spans:
        return "", False

    def line_of(pos):
        return text.count("\n", 0, pos)

    marker_lines = set()
    for start, end in spans:
        last = line_of(end)
        marker_lines.update(range(line_of(start), last + 1))
        j = last + 1
        while j < len(lines) and _HEADER_LINE_RE.match(lines[j]):
            marker_lines.add(j)
            j += 1
    below = range(line_of(min(spans)[1]) + 1, len(lines))
    prefixed = any(lines[i].lstrip().startswith(">") for i in below)
    kept = [lines[i] for i in below if i not in marker_lines and not lines[i].lstrip().startswith(">")]
    return _sender_text(kept), prefixed


def _clean_subject(subject: str) -> str:
    s = _normalise(subject).replace("\n", " ")
    while True:
        t = re.sub(r"^\s*(?:re|fwd?|aw|sv)\s*:\s*", "", s)
        if t == s:
            return s.strip()
        s = t


class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style", "head", "title", "blockquote"}   # blockquote: the quoted original, not the sender's words
    _BREAK = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "hr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self._skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BREAK:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in self._BREAK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in self._BREAK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    """Plain text from an HTML body: script/style/quoted blocks dropped, br/p/div become newlines, tags stripped,
    entities decoded. Used only when a reply has no text/plain part."""
    p = _TextExtractor()
    p.feed(html or "")
    p.close()
    return re.sub(r"\n\s*\n+", "\n", "".join(p.parts)).strip()


# --- UNSUBSCRIBE rules ----------------------------------------------------------------------

_V_CONTACT = r"(?:contact|e-?mail|mail|message|text|call|phone|bother|spam|write(?:\s+to)?|reach(?:\s+out\s+to)?)"
_V_CONTACTED = r"(?:contacted|e-?mailed|mailed|messaged|called|phoned|disturbed|bothered|solicited)"
_NOT = r"(?:do\s+not|don'?t|dont|never)"
_OBJ = r"(?:(?:to\s+)?(?:me|us)\b|again\b|any\s?more\b|further\b|this\s+(?:address|e-?mail|number)\b)"
_MSGS = r"(?:e-?mails?|mails?|messages?|mailers?|correspondence|communications?|outreach|newsletters?)"

# (rule_id, regex, needs_guard). A guarded rule is a verb phrase that a negation, condition or
# question in the same clause turns into something other than a request.
_UNSUB_RULES = [
    ("U1_UNSUBSCRIBE", re.compile(r"\bun-?subscri(?:be|bed|bing|ption)\b|\bunsub\b"), True),
    ("U2_REMOVE_ME", re.compile(
        r"\b(?:remove|delete|erase|drop)\s+(?:me|us|my|our)\b|\btake\s+(?:me|us)\s+(?:off|out)\b"
        r"|\btake\s+(?:my|our)\s+(?:name|e-?mail|address|number|details)\s+(?:off|out)\b"), True),
    ("U3_STOP_CONTACT", re.compile(
        r"\bstop\s+(?:e-?mailing|mailing|contacting|messaging|writing|sending|texting|calling|bothering|spamming|"
        r"pinging|reaching|disturbing)\b"
        r"|\bstop\s+(?:these|those|the|this|all|your)?\s*" + _MSGS + r"\b"), True),
    ("U4_DO_NOT_CONTACT", re.compile(
        _NOT + r"\s+(?:ever\s+)?" + _V_CONTACT + r"\s+" + _OBJ), False),
    ("U5_NO_MORE_EMAILS", re.compile(
        r"\bno\s+more\s+" + _MSGS + r"\b"
        r"|" + _NOT + r"\s+(?:ever\s+)?send(?:\s+(?:me|us))?\s+(?:any\s+)?(?:more|further|future)\b"), False),
    ("U6_OPT_OUT", re.compile(r"\bopt(?:ed|ing)?[\s-]*(?:me\s+|us\s+)?out\b|\boptout\b"), True),
    ("U7_REMOVE_FROM_LIST", re.compile(
        r"\b(?:remove|removed|delete|deleted|take|taken)\b[^.\n]{0,30}\b(?:from|off)\s+(?:your|the|this|ur)\s+"
        r"(?:mailing\s+|distribution\s+|contact\s+|e-?mail\s+)?(?:list|database|records)\b"), True),
    ("U9_DONT_WANT_CONTACT", re.compile(
        _NOT + r"\s+(?:want|wish|need|like)\s+(?:you|anyone|your\s+\w+)\s+to\s+" + _V_CONTACT + r"\b"
        r"|" + _NOT + r"\s+(?:want|wish)\s+to\s+be\s+" + _V_CONTACTED + r"\b"
        r"|" + _NOT + r"\s+(?:want|wish|care)\s+to\s+(?:receive|get|hear)\s+(?:any\s+|more\s+|further\s+|your\s+|"
        r"these\s+|such\s+|marketing\s+|promotional\s+|unsolicited\s+)*(?:" + _MSGS + r"|calls?|from\s+(?:you|your))\b"),
     False),
]
_BARE_KEYWORD_RE = re.compile(r"^(?:please\s+)?(?:stop|unsubscribe|remove|opt[\s-]?out)[\s.!]*$")

_GUARD_WORDS = frozenset(
    "not don't dont never if how whether unless didn't didnt won't wont cannot can't cant why should "
    "shouldn't without".split())
_GUARD_TRAILING_RE = re.compile(r"^\s*(?:link|links|button|option|page|footer|instructions?)\b")


# Process / information words guard only inside a question sentence ("What do I need to do to be removed?"), so a
# statement such as "We are asking you to remove us" is not mistaken for a question. Bare are/is/does/do do NOT guard:
# "Are you able to remove us?" and "Do you mind removing us?" are polite requests. how/why/whether/should/if and the
# negations (above, _GUARD_WORDS) guard in any sentence.
_QUESTION_WORDS = frozenset("what where when which who".split())
_QUESTION_PHRASES_RE = re.compile(r"\b(?:is there|is it|does it|does this|does that|do i|do we|am i)\b")


def _guarded(text: str, m: "re.Match") -> bool:
    before = re.split(r"[,.;:!?\n]", text[:m.start()])[-1]
    clause = before.split()
    if any(w in _GUARD_WORDS for w in clause[-4:]):
        return True
    if _GUARD_TRAILING_RE.match(text[m.end():]):
        return True
    end = re.search(r"[.!?\n]", text[m.end():])
    if not (end and end.group() == "?"):
        return False
    # A polite request ("Can you remove me from your list?") is a request; a process or information question is not.
    return any(w in _QUESTION_WORDS for w in clause) or bool(_QUESTION_PHRASES_RE.search(before))


def _find_unsubscribe(text: str):
    """(rule_id, guarded_rule_id). rule_id is an unguarded match; guarded_rule_id a match that was disqualified."""
    guarded_hit = None
    stripped = text.strip()
    if _BARE_KEYWORD_RE.match(stripped):
        return "U8_BARE_KEYWORD", None
    for rule_id, rx, needs_guard in _UNSUB_RULES:
        for m in rx.finditer(text):
            if needs_guard and _guarded(text, m):
                guarded_hit = guarded_hit or rule_id
                continue
            return rule_id, None
    return None, guarded_hit


# --- NEGATIVE, AMBIGUOUS and engagement signals ---------------------------------------------

_BARE_NO_RE = re.compile(r"^[\s\"'`*]*(?:no|nope|nah)[\s.!\"'`*]*$")
_OPENS_WITH_NO_RE = re.compile(r"^\W*(?:no|nope|nah)\b")
_NEG_RULES = [
    ("N2_NO_THANKS", re.compile(r"\b(?:thanks,?\s+but\s+)?(?:no|nope),?\s*thank(?:s|\s*you)\b|\bno\s+thx\b")),
    ("N3_NOT_INTERESTED", re.compile(
        r"\bnot\s+(?:really\s+|very\s+|at\s+all\s+|that\s+|so\s+|particularly\s+|too\s+)?interested\b"
        r"|\bno\s+(?:interest|need)\b|\buninterested\b|\bnot\s+looking\b")),
    ("N4_NOT_RELEVANT", re.compile(
        r"\bnot\s+(?:really\s+|very\s+|at\s+all\s+|that\s+)?(?:relevant|applicable|required|needed|useful|"
        r"a\s+(?:good\s+)?fit|for\s+us)\b|\birrelevant\b|\bdoes(?:n'?t|\s+not)\s+(?:apply|concern)\b")),
    ("N5_DONT_NEED", re.compile(
        r"\b(?:we|i)\s+(?:do\s+not|don'?t|dont)\s+(?:need|want|require|use)\s+(?:this|it|that|any|your|a|an|the)\b")),
    ("N6_DECLINE", re.compile(
        r"\b(?:we|i)(?:\s+will|\s+shall|'ll)?\s+(?:pass(?=\s+on\b|\s+thanks\b|\s+for\b|\s*[.!,\n]|\s*$)|decline\b)")),
]
_DEFERRAL_RE = re.compile(
    r"\bnot\s+(?:right\s+)?now\b|\bright\s+now\b|\bat\s+the\s+moment\b|\bmaybe\b|\bperhaps\b|\blater\b"
    r"|\bnext\s+(?:quarter|month|year|week|season)\b|\bin\s+(?:the\s+)?future\b|\bbusy\b|\brevisit\b"
    r"|\bget\s+back\b|\bcircle\s+back\b|\bsome\s+other\s+time\b|\bfor\s+now\b|\bcurrently\b|\bat\s+this\s+time\b")
_HOSTILE_RE = re.compile(
    r"\bspam(?:mer|ming|med)?\b|\bphishing\b|\bscam\b|\breport(?:ed|ing)?\s+(?:you|this|it|u)\b|\blegal\b|\blawyer\b|\bsue\b"
    r"|\bcomplain(?:t|ed|ing)?\b|\bgdpr\b|\bharass(?:ment|ing)?\b|\billegal\b|\bpolice\b|\bcyber\s*crime\b")
_ROMANISED_RE = re.compile(
    r"\b(?:nahi|nahin|nhi|zaroorat|zarurat|chahiye|dhanyavaad|dhanyawad|shukriya|haan|bilkul|"
    r"mat\s+(?:karo|bhejo|bhejiye)|band\s+kar\w*)\b")
# Words that, next to a decline, make the message a mixed signal. "interested" only counts once the
# decline phrase itself ("not interested") has been removed from the text.
_MIXED_RE = re.compile(
    r"\b(?:yes|yeah|yep|sure|ok|okay|but|however|though|although|except|send|share|details?|info|information|"
    r"call|phone|number|price|pricing|cost|quote|proposal|demo|sample|brochure|catalogue?|meet|meeting|"
    r"schedule|tell|explain|how|what|who|when|why|which|interested|sounds|let's)\b|\?")
_ENGAGE_RE = re.compile(
    r"\b(?:yes|yeah|yep|sure|ok|okay|please\s+(?:send|share|call)|send\s+(?:me\s+|us\s+)?(?:the\s+|more\s+|some\s+)?"
    r"(?:details?|info|information|note|proposal|price|pricing|demo|sample|brochure)|call\s+(?:me|us)|ring\s+(?:me|us)|"
    r"who\s+are\s+you|who\s+is\s+this|tell\s+(?:me|us)\s+more|interested|sounds\s+good|let's\s+(?:talk|meet|connect)|"
    r"how\s+much|what\s+is\s+this|schedule|meeting)\b")


def _find_negative(text: str):
    """[(rule_id, start, end)] for every decline phrase found."""
    hits = []
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if lines and _BARE_NO_RE.match(lines[0]) and len(" ".join(lines[1:]).split()) <= 6:
        start = text.index(lines[0])
        hits.append(("N1_BARE_NO", start, start + len(lines[0])))
    for rule_id, rx in _NEG_RULES:
        for m in rx.finditer(text):
            hits.append((rule_id, m.start(), m.end()))
    return hits


def _remove_spans(text: str, spans) -> str:
    out, pos = [], 0
    for s, e in sorted(spans):
        if s >= pos:
            out.append(text[pos:s])
            pos = e
    out.append(text[pos:])
    return " ".join(out)


def _v(category, rule_id, reason):
    return Verdict(category, rule_id, reason)


def _classify(subject, body):
    text = _normalise(body)
    new_text = strip_quoted(text)
    below, gt_quoted = _below_quote(text)
    subj = _clean_subject(subject)

    # 1. UNSUBSCRIBE wins over everything, including a subject-line request with an unrelated body. The sender's
    #    words below the quote count as body: a request there wins even when the reply also has text above the quote.
    for source, part in (("body", new_text), ("body", below), ("subject", subj)):
        rule_id, _ = _find_unsubscribe(part)
        if rule_id:
            return _v(UNSUBSCRIBE, rule_id, f"explicit do-not-contact request ({source})")
    guarded = _find_unsubscribe(new_text)[1] or _find_unsubscribe(subj)[1]
    if guarded:
        return _v(AMBIGUOUS_REPLY, "A_GUARDED_UNSUB", "contact-request wording that is negated, conditional or a question")

    # 1b. Bottom-posted: nothing above the quote, so the sender's words are the ones below it. A decline is recorded
    #     only under a '>'-prefixed quote, because an unprefixed quote can carry our own template text. Anything else
    #     that is not a request needs a human.
    if below and not any(c.isalpha() for c in new_text):
        v = _classify_text(below)
        if v.category == NEGATIVE_REPLY and gt_quoted:
            return v
        return _v(AMBIGUOUS_REPLY, "A_BOTTOM_POSTED", "reply is below the quoted original: needs a human")
    return _classify_text(new_text)


def _classify_text(new_text):
    """Steps 2-5 on the sender's own text, once no do-not-contact request has been found in it."""
    # 2. Unreadable.
    letters = [c for c in new_text if c.isalpha()]
    if not new_text:
        return _v(AMBIGUOUS_REPLY, "A_EMPTY", "no new text/plain content from the sender")
    if not letters:
        return _v(AMBIGUOUS_REPLY, "A_NO_TEXT", "no letters in the new content")
    if sum(1 for c in letters if ord(c) > 127) / len(letters) > NON_ASCII_LETTER_RATIO or _ROMANISED_RE.search(new_text):
        return _v(AMBIGUOUS_REPLY, "A_NON_ENGLISH", "text is not (only) English: needs a human")
    if _HOSTILE_RE.search(new_text):
        return _v(AMBIGUOUS_REPLY, "A_HOSTILE", "complaint or legal/spam wording without a clear request")

    # 3. Decline, unless mixed with anything else.
    neg = _find_negative(new_text)
    words = len(new_text.split())
    if neg:
        rest = _remove_spans(new_text, [(s, e) for _, s, e in neg])
        if _DEFERRAL_RE.search(new_text):
            return _v(AMBIGUOUS_REPLY, "A_DEFERRAL", "decline mixed with a deferral")
        if _MIXED_RE.search(rest) or words > MAX_NEGATIVE_WORDS:
            return _v(AMBIGUOUS_REPLY, "A_MIXED_NEGATIVE", "decline mixed with other content")
        return _v(NEGATIVE_REPLY, neg[0][0], "clear decline without a do-not-contact request")

    # 3b. Opens with a refusal word but is not a plain decline ("no, but ...", "no we ..."): mixed signal.
    if _OPENS_WITH_NO_RE.match(new_text):
        return _v(AMBIGUOUS_REPLY, "A_MIXED_NEGATIVE", "opens with a refusal word but is not a plain decline")

    # 4. Deferral on its own.
    if _DEFERRAL_RE.search(new_text):
        return _v(AMBIGUOUS_REPLY, "A_DEFERRAL", "deferral: not a decision")

    # 5. Human engagement.
    if _ENGAGE_RE.search(new_text):
        return _v(HUMAN_REPLY, "H_ENGAGE", "engagement wording")
    return _v(HUMAN_REPLY, "H_DEFAULT", "readable English text with no decline, request or ambiguity marker")


def classify_reply(subject, body, headers=None) -> Verdict:
    """Classify one human reply. Never raises: any failure is an AMBIGUOUS_REPLY (fail closed)."""
    try:
        return _classify(subject if isinstance(subject, str) else str(subject or ""),
                         body if isinstance(body, str) else "")
    except Exception as e:  # noqa: BLE001 - fail closed on anything at all
        return _v(AMBIGUOUS_REPLY, "A_ERROR", f"classifier failed ({type(e).__name__})")


ALL_RULE_IDS = (
    "U1_UNSUBSCRIBE", "U2_REMOVE_ME", "U3_STOP_CONTACT", "U4_DO_NOT_CONTACT", "U5_NO_MORE_EMAILS", "U6_OPT_OUT",
    "U7_REMOVE_FROM_LIST", "U8_BARE_KEYWORD", "U9_DONT_WANT_CONTACT",
    "N1_BARE_NO", "N2_NO_THANKS", "N3_NOT_INTERESTED", "N4_NOT_RELEVANT", "N5_DONT_NEED", "N6_DECLINE",
    "A_GUARDED_UNSUB", "A_EMPTY", "A_NO_TEXT", "A_NON_ENGLISH", "A_HOSTILE", "A_DEFERRAL", "A_MIXED_NEGATIVE",
    "A_BOTTOM_POSTED", "A_ERROR",
    "H_ENGAGE", "H_DEFAULT",
)
