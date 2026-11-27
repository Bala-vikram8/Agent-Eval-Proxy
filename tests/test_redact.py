"""Unit tests for the redaction hook shared by the proxy and the eval worker."""
import sys

from conftest import ROOT

sys.path.insert(0, str(ROOT / "proxy"))
from redact import luhn_valid, redact_text, redact_value  # noqa: E402


def test_identifiers_are_replaced_with_labelled_placeholders():
    text, count = redact_text("jane.doe@example.com, +1 (415) 555-0199, 4111-1111-1111-1111, 123-45-6789, "
                              "sk-abcdefghijklmnopqrstuvwxyz, Bearer abcdefghijklmnopqrstuvwxyz")
    assert text == ("[redacted email], [redacted phone], [redacted card], [redacted ssn], "
                    "[redacted api_key], [redacted bearer]")
    assert count == 6


def test_money_short_ids_and_dates_are_left_alone():
    text = "Account 4471 was billed $1,303.00 on 2026-11-21 at 10:00; latency 1397 ms; order 10000."
    assert redact_text(text) == (text, 0)


def test_only_luhn_valid_digit_runs_count_as_cards():
    assert luhn_valid("4111111111111111") and luhn_valid("5500000000000004")
    assert not luhn_valid("1234567890123")
    assert redact_text("card 4111111111111111 ok") == ("card [redacted card] ok", 1)
    # A millisecond timestamp has 13 digits too; without the Luhn check it would be a card.
    assert redact_text("at 1234567890123 ms") == ("at 1234567890123 ms", 0)
    assert redact_text("ref 1234 5678 9012 3456") == ("ref 1234 5678 9012 3456", 0)


def test_phone_numbers_at_the_end_of_a_sentence_are_redacted():
    assert redact_text("Call me at 415-555-0199.") == ("Call me at [redacted phone].", 1)
    assert redact_text("Call (415) 555-0199, thanks") == ("Call [redacted phone], thanks", 1)
    assert redact_text("reading 4155550199.50 units") == ("reading 4155550199.50 units", 0)


def test_large_blobs_are_scanned_in_linear_time():
    """The first email pattern was quadratic on undelimited runs: a 100 KB hex tool result
    held the interpreter lock for seconds inside the writer thread and stalled every request."""
    import time
    for blob in ("a1b2c3d4e5f6" * 20000, "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo_-" * 6000, "x" * 240000):
        started = time.perf_counter()
        redacted, count = redact_text(blob)
        assert time.perf_counter() - started < 0.5
        assert (redacted, count) == (blob, 0)


def test_nested_values_are_walked_and_keys_kept():
    value = {"messages": [{"role": "user", "content": "mail a@b.co"}],
             "tool_calls": [{"function": {"arguments": '{"email": "a@b.co"}'}}], "n": 3}
    redacted, count = redact_value(value)
    assert redacted == {"messages": [{"role": "user", "content": "mail [redacted email]"}],
                        "tool_calls": [{"function": {"arguments": '{"email": "[redacted email]"}'}}], "n": 3}
    assert count == 2
    assert value["messages"][0]["content"] == "mail a@b.co", "the input is not mutated"
