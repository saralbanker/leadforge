"""Unit tests for the pure E-1 reply classifier (scripts/e1_reply_classifier.py)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import e1_reply_classifier as C  # noqa: E402

U, N, A, H = C.UNSUBSCRIBE, C.NEGATIVE_REPLY, C.AMBIGUOUS_REPLY, C.HUMAN_REPLY

QUOTE = ('\n\nOn Tue, 17 Nov 2026 at 11:00, Orvion <orvion@example.com> wrote:\n> Hello,\n> \n'
         '> If this isn\'t relevant, reply "no" and I won\'t write again.\n')
# Bottom-posted: the sender's words come after a '>'-quoted original (Gmail / Apple Mail style).
BOTTOM_QUOTE = ('On Tue, 13 Oct 2026 at 11:02, Saral Banker <orvionstudio.co@gmail.com> wrote:\n> Hello,\n'
                '> I was looking at the ACME website.\n'
                '> If this isn\'t relevant, reply "no" and I won\'t write again.\n\n')
# Outlook style: the quoted original is not '>'-prefixed, so our own template sits unprefixed in the text.
OUTLOOK_HEADER = ("From: Orvion <orvionstudio.co@gmail.com>\nSent: Tuesday, 13 October 2026 11:02\n"
                  "To: Saral Banker <saral@example.com>\nSubject: ACME: how do website enquiries reach your team?\n\n")

# (subject, body, category, rule_id): at least one positive example per rule.
CASES = [
    # UNSUBSCRIBE
    ("", "Please unsubscribe me", U, "U1_UNSUBSCRIBE"),
    ("", "Unsubscribed. Thanks", U, "U1_UNSUBSCRIBE"),
    ("", "Could you please remove us from this", U, "U2_REMOVE_ME"),
    ("", "Take me off", U, "U2_REMOVE_ME"),
    ("", "Please delete my email address", U, "U2_REMOVE_ME"),
    ("", "Stop emailing us.", U, "U3_STOP_CONTACT"),
    ("", "stop sending these emails", U, "U3_STOP_CONTACT"),
    ("", "Don't contact me again", U, "U4_DO_NOT_CONTACT"),
    ("", "Please do not email us", U, "U4_DO_NOT_CONTACT"),
    ("", "Never contact this address again.", U, "U4_DO_NOT_CONTACT"),
    ("", "no more emails please", U, "U5_NO_MORE_EMAILS"),
    ("", "Do not send us any more", U, "U5_NO_MORE_EMAILS"),
    ("", "We would like to opt out", U, "U6_OPT_OUT"),
    ("", "Remove our name from your mailing list", U, "U2_REMOVE_ME"),
    ("", "Please remove the company from your mailing list", U, "U7_REMOVE_FROM_LIST"),
    ("", "stop", U, "U8_BARE_KEYWORD"),
    ("", "Please stop.", U, "U8_BARE_KEYWORD"),
    ("", "REMOVE", U, "U8_BARE_KEYWORD"),
    ("", "I don't want you to contact me", U, "U9_DONT_WANT_CONTACT"),
    ("", "We do not want to receive any more emails", U, "U9_DONT_WANT_CONTACT"),
    # UNSUBSCRIBE wins over every other signal in the same message
    ("", "Not interested. Please stop emailing us.", U, "U3_STOP_CONTACT"),
    ("", "Yes send details, but then never contact me again", U, "U4_DO_NOT_CONTACT"),
    ("Re: unsubscribe", "Yes please send the details", U, "U8_BARE_KEYWORD"),
    ("UNSUBSCRIBE", "", U, "U8_BARE_KEYWORD"),
    ("Please unsubscribe us from this", "", U, "U1_UNSUBSCRIBE"),
    ("", "Hi\n\nStop emailing us.\n" + QUOTE, U, "U3_STOP_CONTACT"),
    # NEGATIVE_REPLY
    ("", "no", N, "N1_BARE_NO"),
    ("", "No.", N, "N1_BARE_NO"),
    ("", '"No"', N, "N1_BARE_NO"),
    ("", "NO!!", N, "N1_BARE_NO"),
    ("", "No\n\nRegards,\nRam", N, "N1_BARE_NO"),
    ("", "no" + QUOTE, N, "N1_BARE_NO"),
    ("", "No thanks", N, "N2_NO_THANKS"),
    ("", "Thanks, but no thanks.", N, "N2_NO_THANKS"),
    ("", "Not interested", N, "N3_NOT_INTERESTED"),
    ("", "We are not really interested, sorry.", N, "N3_NOT_INTERESTED"),
    ("", "Not relevant for us", N, "N4_NOT_RELEVANT"),
    ("", "This is not applicable to our business.", N, "N4_NOT_RELEVANT"),
    ("", "We don't need this", N, "N5_DONT_NEED"),
    ("", "I don't want it", N, "N5_DONT_NEED"),
    ("", "We'll pass", N, "N6_DECLINE"),
    ("", "I decline.", N, "N6_DECLINE"),
    # AMBIGUOUS_REPLY
    ("", "", A, "A_EMPTY"),
    ("", "   \n\n ", A, "A_EMPTY"),
    ("", "> only quoted text\n> more quoted text", A, "A_EMPTY"),
    ("", "\U0001f44d", A, "A_NO_TEXT"),
    ("", "...", A, "A_NO_TEXT"),
    ("", "नहीं चाहिए धन्यवाद", A, "A_NON_ENGLISH"),
    ("", "Nahi chahiye", A, "A_NON_ENGLISH"),
    ("", "Please do not remove me from the list", A, "A_GUARDED_UNSUB"),
    ("", "How do I unsubscribe?", A, "A_GUARDED_UNSUB"),
    ("", "I don't want to unsubscribe", A, "A_GUARDED_UNSUB"),
    ("", "What do I need to do to be removed from your list?", A, "A_GUARDED_UNSUB"),
    ("", "Can you tell me how to unsubscribe?", A, "A_GUARDED_UNSUB"),
    ("", "Is there a way to unsubscribe?", A, "A_GUARDED_UNSUB"),
    ("", "Where do I opt out?", A, "A_GUARDED_UNSUB"),
    ("", "Does this unsubscribe me?", A, "A_GUARDED_UNSUB"),
    ("", "Does that mean you will stop emailing us?", A, "A_GUARDED_UNSUB"),
    ("", "Do I need to unsubscribe?", A, "A_GUARDED_UNSUB"),
    ("", "Is it possible to unsubscribe?", A, "A_GUARDED_UNSUB"),
    ("", "Do we have to opt out somewhere?", A, "A_GUARDED_UNSUB"),
    ("", "Am I able to unsubscribe from this?", A, "A_GUARDED_UNSUB"),
    # polite requests are requests
    ("", "Can you remove me from your list?", U, "U2_REMOVE_ME"),
    ("", "Could you please stop emailing us?", U, "U3_STOP_CONTACT"),
    ("", "Can I be removed from your list?", U, "U7_REMOVE_FROM_LIST"),
    ("", "Are you able to remove us from your list?", U, "U2_REMOVE_ME"),
    ("", "Do you mind removing me, please remove me?", U, "U2_REMOVE_ME"),
    ("", "This is spam", A, "A_HOSTILE"),
    ("", "Not interested, I will report you", A, "A_HOSTILE"),
    ("", "not now", A, "A_DEFERRAL"),
    ("", "Maybe later", A, "A_DEFERRAL"),
    ("", "Let's talk next quarter", A, "A_DEFERRAL"),
    ("", "Not interested right now", A, "A_DEFERRAL"),
    ("", "No, but send details", A, "A_MIXED_NEGATIVE"),
    ("", "No thanks, but who are you?", A, "A_MIXED_NEGATIVE"),
    ("", "No\nPlease send details", A, "A_MIXED_NEGATIVE"),
    ("", "No, we are fine", A, "A_MIXED_NEGATIVE"),
    ("", "Not interested. " + "word " * 70, A, "A_MIXED_NEGATIVE"),
    # HUMAN_REPLY
    ("", "yes", H, "H_ENGAGE"),
    ("", "Send details", H, "H_ENGAGE"),
    ("", "Call me tomorrow", H, "H_ENGAGE"),
    ("", "Who are you?", H, "H_ENGAGE"),
    ("", "Its working..", H, "H_DEFAULT"),
    ("", "Thanks", H, "H_DEFAULT"),
    ("", "Thanks!" + QUOTE, H, "H_DEFAULT"),
    ("Re: Acme: how do enquiries reach your team?", "Got it, will look at the site", H, "H_DEFAULT"),
    # bottom-posted: the sender's words are below the quote; A_BOTTOM_POSTED is the human-review result
    ("", BOTTOM_QUOTE + "Please remove me from your list.", U, "U2_REMOVE_ME"),
    ("", BOTTOM_QUOTE + "unsubscribe", U, "U8_BARE_KEYWORD"),
    ("", BOTTOM_QUOTE + "no", N, "N1_BARE_NO"),
    ("", BOTTOM_QUOTE + "Yes please send the note", A, "A_BOTTOM_POSTED"),
    ("", "Thanks, will check\n\n" + BOTTOM_QUOTE + "please stop emailing me", U, "U3_STOP_CONTACT"),
    ("", 'On Tue, 13 Oct 2026 at 11:02, Saral Banker <orvionstudio.co@gmail.com> wrote:\n'
         '> If this isn\'t relevant, reply "no" and I won\'t write again.\n', A, "A_EMPTY"),
]


@pytest.mark.parametrize("subject,body,category,rule_id", CASES)
def test_classification(subject, body, category, rule_id):
    v = C.classify_reply(subject, body, {})
    assert (v.category, v.rule_id) == (category, rule_id)
    assert v.reason and v.reason not in body  # a fixed phrase per rule, never message text


def test_every_rule_has_a_positive_example():
    assert {rule for _, _, _, rule in CASES} | {"A_ERROR"} == set(C.ALL_RULE_IDS)


# (body, category, rule that must NOT be the verdict): look-alikes that must not fire the rule.
NEAR_MISSES = [
    ("Please send the details", U, "U1_UNSUBSCRIBE"),
    ("I will remove the old file", U, "U2_REMOVE_ME"),
    ("We stopped by your website yesterday", U, "U3_STOP_CONTACT"),
    ("Do you have a number I can call?", U, "U4_DO_NOT_CONTACT"),
    ("Send us more details about the offer", U, "U5_NO_MORE_EMAILS"),
    ("We opted for another vendor last year", U, "U6_OPT_OUT"),
    ("Please remove the watermark from the sample", U, "U7_REMOVE_FROM_LIST"),
    ("Stop by our office sometime", U, "U8_BARE_KEYWORD"),
    ("We don't want to wait for the sample", U, "U9_DONT_WANT_CONTACT"),
    ("Notice received, thank you", N, "N1_BARE_NO"),
    ("Thanks, noted", N, "N2_NO_THANKS"),
    ("We are interested in the note", N, "N3_NOT_INTERESTED"),
    ("This is relevant to us", N, "N4_NOT_RELEVANT"),
    ("We need this", N, "N5_DONT_NEED"),
    ("We will pass this to our manager", N, "N6_DECLINE"),
]


@pytest.mark.parametrize("body,category,rule_id", NEAR_MISSES)
def test_look_alikes_do_not_fire_the_rule(body, category, rule_id):
    v = C.classify_reply("", body, {})
    assert v.rule_id != rule_id and v.category != category


def test_unsubscribe_word_that_is_not_a_request_is_ambiguous_not_human():
    assert C.classify_reply("", "no unsubscribe link in your email", None).category == A


def test_bare_no_is_negative_even_with_punctuation_and_quotes():
    for b in ("no", "No", "NO", "no.", "No!", '"no"', "'no'", "“no”", " no \n", "no\n\n-- \nRam"):
        assert C.classify_reply("Re: x", b, {}).category == N, b


def test_our_own_template_sentence_in_the_quote_is_not_the_replys_content():
    only_quote = "> If this isn't relevant, reply \"no\" and I won't write again.\n"
    assert C.classify_reply("", only_quote, {}).rule_id == "A_EMPTY"
    # also when a mail client drops the '>' markers
    flat = 'Thanks!\n\nIf this isn\'t relevant, reply "no" and I won\'t write again.'
    assert C.classify_reply("", flat, {}).category == H
    # inline-quoted text after a marker is ignored, the sender's own words are used
    assert C.classify_reply("", "Yes please" + QUOTE, {}).category == H


def test_precedence_unsubscribe_over_negative_over_ambiguous_over_human():
    assert C.classify_reply("", "no thanks. remove me", {}).category == U
    assert C.classify_reply("", "not interested", {}).category == N
    assert C.classify_reply("", "not interested, maybe later", {}).category == A
    assert C.classify_reply("", "maybe later", {}).category == A
    assert C.classify_reply("", "yes", {}).category == H
    assert C.classify_reply("", "yes, never contact me again", {}).category == U


def test_non_english_without_an_explicit_english_request_is_ambiguous():
    for b in ("मुझे दिलचस्पी नहीं है", "No me interesa, gracias", "Nicht interessiert", "mujhe nahi chahiye"):
        v = C.classify_reply("", b, {})
        assert v.category != U and v.category != N
    assert C.classify_reply("", "नहीं चाहिए धन्यवाद", {}).category == A


def test_empty_none_and_non_string_inputs_are_ambiguous_not_errors():
    for subject, body in (("", ""), (None, None), ("x", None), ("x", b"bytes"), (None, 123)):
        assert C.classify_reply(subject, body, None).category == A


def test_classifier_exception_yields_ambiguous(monkeypatch):
    def boom(subject, body):
        raise RuntimeError("secret text must not leak")

    monkeypatch.setattr(C, "_classify", boom)
    v = C.classify_reply("s", "no", {})
    assert (v.category, v.rule_id) == (A, "A_ERROR")
    assert "secret" not in v.reason


def test_regex_failure_in_a_rule_yields_ambiguous(monkeypatch):
    class Bad:
        def finditer(self, *_):
            raise ValueError("x")

        def search(self, *_):
            raise ValueError("x")

        def match(self, *_):
            raise ValueError("x")

    monkeypatch.setattr(C, "_UNSUB_RULES", [("U1_UNSUBSCRIBE", Bad(), True)])
    assert C.classify_reply("", "remove me please", {}).rule_id == "A_ERROR"


def test_subject_only_request_is_honoured_and_reply_prefixes_are_ignored():
    assert C.classify_reply("Re: RE: Fwd: Stop", "", {}).category == U
    assert C.classify_reply("Re: Acme: how do enquiries reach your team?", "Thanks", {}).category == H


def test_verdict_is_immutable_and_categories_listed():
    v = C.classify_reply("", "no", {})
    with pytest.raises(Exception):
        v.category = "X"
    assert set(C.CATEGORIES) == {U, N, A, H}


@pytest.mark.parametrize("body", ["Can you remove me from your list?", "Could you please stop emailing us?",
                                  "Can I be removed from your list?", "Are you able to remove us from your list?",
                                  "Do you mind if I ask you to remove us from your list?", "Is there anything you can do, remove us?"])
def test_polite_question_form_requests_are_unsubscribe(body):
    assert C.classify_reply("", body, {}).category == U


@pytest.mark.parametrize("body", ["How do I unsubscribe?", "What do I need to do to be removed from your list?",
                                  "Can you tell me how to unsubscribe?", "Is there a way to unsubscribe?",
                                  "Where do I opt out?", "Do I need to unsubscribe?"])
def test_process_and_information_questions_stay_guarded(body):
    v = C.classify_reply("", body, {})
    assert (v.category, v.rule_id) == (A, "A_GUARDED_UNSUB")


def test_interrogative_words_guard_only_inside_a_question_sentence():
    assert C.classify_reply("", "We are asking you to remove us from your list.", {}).category == U
    assert C.classify_reply("", "Why are you emailing me? Remove me.", {}).category == U


def test_html_to_text_drops_script_style_and_quotes_breaks_lines_and_decodes_entities():
    html = ("<html><head><style>p{color:red}</style><title>t</title></head><body><script>var x='remove me';</script>"
            "<div>Hello&nbsp;there,<br>Please stop &amp; desist emailing us</div><p>Thanks</p>"
            "<blockquote>If this isn't relevant, reply \"no\"</blockquote></body></html>")
    text = C.html_to_text(html)
    assert text.splitlines() == ["Hello\xa0there,", "Please stop & desist emailing us", "Thanks"]
    assert "color" not in text and "var x" not in text and "relevant" not in text


@pytest.mark.parametrize("marker", ["-----Original Message-----\n", "________________________________\n", ""])
@pytest.mark.parametrize("footer", ['If this isn\'t relevant, reply "no" and I won\'t write again.',
                                    "Reply 'no' and I won't write again."])
def test_unprefixed_quote_of_our_template_does_not_self_trigger(marker, footer):
    body = marker + OUTLOOK_HEADER + "I was looking at the ACME website.\n" + footer + "\n"
    v = C.classify_reply("", body, {})
    assert (v.category, v.rule_id) == (A, "A_BOTTOM_POSTED")


def test_unsubscribe_below_an_unprefixed_quote_still_wins():
    body = "-----Original Message-----\n" + OUTLOOK_HEADER + "Please remove me from your list."
    assert C.classify_reply("", body, {}).category == U


def test_decline_below_an_unprefixed_quote_is_reviewed_not_recorded_as_negative():
    body = "-----Original Message-----\n" + OUTLOOK_HEADER + "no"
    assert C.classify_reply("", body, {}).rule_id == "A_BOTTOM_POSTED"


def test_trigger_words_in_the_quoted_header_block_are_not_the_senders_words():
    body = ("-----Original Message-----\nFrom: Orvion <orvionstudio.co@gmail.com>\n"
            "Subject: Please remove me from your list\n\nI was looking at the ACME website.\n")
    assert C.classify_reply("", body, {}).rule_id == "A_BOTTOM_POSTED"


def test_top_posted_reply_uses_only_the_text_above_except_that_an_unsubscribe_below_wins():
    assert C.classify_reply("", "Thanks, will check\n\n" + BOTTOM_QUOTE + "no", {}).rule_id == "H_DEFAULT"
    assert C.classify_reply("", "Yes please send the details\n\n" + BOTTOM_QUOTE + "no", {}).rule_id == "H_ENGAGE"
    assert C.classify_reply("", "no\n\n" + BOTTOM_QUOTE + "please remove me", {}).rule_id == "U2_REMOVE_ME"


def test_gt_quoted_template_alone_is_never_a_decline_and_a_no_typed_below_it_is():
    template = 'If this isn\'t relevant, reply "no" and I won\'t write again.'
    assert C.classify_reply("", "On Tue, X wrote:\n> > " + template + "\n>\n", {}).rule_id == "A_EMPTY"
    assert C.classify_reply("", "> Hello,\n> " + template + "\nno\n> more", {}).rule_id == "N1_BARE_NO"
    assert C.classify_reply("", "On Tue, X wrote:\n> Hello,\n> " + template + "\n\n>\nno", {}).rule_id == "N1_BARE_NO"


@pytest.mark.parametrize("body", ["On", "wrote:", "On x wrote:\nwrote:\n", "-----", "-----original message-----",
                                  "________________________________", "from: a\nsent:", "From: a\n", "> ",
                                  "\n\n\n", "On x\n> wrote:\nno", "On x wrote:\n\n\n", "x\n_____\n",
                                  "\x00 no On x wrote:"])
def test_odd_quote_shapes_never_raise(body):
    v = C.classify_reply("", body, {})
    assert v.rule_id != "A_ERROR" and v.category in C.CATEGORIES


def test_failure_while_reading_below_the_quote_is_ambiguous(monkeypatch):
    def boom(text):
        raise RuntimeError("secret text must not leak")

    monkeypatch.setattr(C, "_below_quote", boom)
    v = C.classify_reply("", BOTTOM_QUOTE + "no", {})
    assert (v.category, v.rule_id) == (A, "A_ERROR") and "secret" not in v.reason
