"""Table-driven redaction tests: true positives and false positives."""

import pytest

from agentgate.redaction.detectors import iban_valid, luhn_valid
from agentgate.redaction.engine import Redactor

PRIVATE_KEY = (
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo\n"
    "4lgOEePzNm0tRgeLezV6ffAt0gunVTLw7onLRnrq0\n-----END RSA PRIVATE KEY-----"
)
JWT = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
       "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U")

TRUE_POSITIVES = [
    # (text, entity, sensitive value)
    ("mail jane.doe+x@example.co.uk now", "EMAIL", "jane.doe+x@example.co.uk"),
    ("call +1 415-555-2671 now", "PHONE", "+1 415-555-2671"),
    ("call (415) 555-2671", "PHONE", "(415) 555-2671"),
    ("uk +44 20 7946 0958", "PHONE", "+44 20 7946 0958"),
    ("in +91 98765 43210", "PHONE", "+91 98765 43210"),
    ("card 4111 1111 1111 1111 ok", "CARD", "4111 1111 1111 1111"),
    ("card 4111-1111-1111-1111", "CARD", "4111-1111-1111-1111"),
    ("mc 5500005555555559", "CARD", "5500005555555559"),
    ("amex 378282246310005", "CARD", "378282246310005"),
    ("iban DE89 3704 0044 0532 0130 00", "IBAN", "DE89 3704 0044 0532 0130 00"),
    ("iban GB82WEST12345698765432", "IBAN", "GB82WEST12345698765432"),
    (f"bearer {JWT}", "JWT", JWT),
    ("id AKIAIOSFODNN7EXAMPLE", "AWS_KEY", "AKIAIOSFODNN7EXAMPLE"),
    ("aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "AWS_SECRET",
     "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"),
    ("key sk-proj-abcdefghijklmnopqrstuvwx1234", "API_KEY", "sk-proj-abcdefghijklmnopqrstuvwx1234"),
    ("gh ghp_" + "a1B2" * 9, "API_KEY", "ghp_" + "a1B2" * 9),
    ("slack xoxb-1234567890-abcdefghij", "API_KEY", "xoxb-1234567890-abcdefghij"),
    ("api_key=Zx9qL2mN8vB4kR7tY1wP", "SECRET", "Zx9qL2mN8vB4kR7tY1wP"),
    ('"password": "hQ7#x"; token: "Kd83jfP0qLm2Zx7v"', "SECRET", "Kd83jfP0qLm2Zx7v"),
    (f"key:\n{PRIVATE_KEY}\nend", "PRIVATE_KEY", PRIVATE_KEY),
]

FALSE_POSITIVES = [
    "order ORD-2024-000123 shipped",
    "order #100234567 and invoice INV-99887766",
    "versions 1.2.3, 10.15.7, v2024.12.1 and 3.12.0-final",
    "uuid 123e4567-e89b-12d3-a456-426614174000",
    "at 2026-12-19T10:30:00Z and 2026-12-19 10:30:00 and 19/12/2026 10:30",
    "epoch ms 1734567890123 and s 1734567890",
    "bad luhn 4111 1111 1111 1112",
    "bad luhn 5500005555555558",
    "ip 192.168.1.100 port 8080",
    "bad iban DE89 3704 0044 0532 0130 01",
    "commit 9fceb02d0ae598e95dc970b74767f19372d61af8",
    "password: changeme",
    "token = aaaaaaaaaaaaaaaaaaaa",
    "price $1,234,567.89 qty 12",
    "call me at extension 1234",
]


@pytest.mark.parametrize(("text", "entity", "value"), TRUE_POSITIVES)
def test_true_positive(text: str, entity: str, value: str) -> None:
    out, events = Redactor().redact_payload({"messages": [{"content": text}]})
    redacted = out["messages"][0]["content"]
    assert value not in redacted
    assert f"[{entity}_1]" in redacted
    event = next(e for e in events if e.entity_type == entity)
    start, end = event.spans[0]
    assert text[start:end] == value
    assert value not in event.model_dump_json()


@pytest.mark.parametrize("text", FALSE_POSITIVES)
def test_false_positive_is_untouched(text: str) -> None:
    out, events = Redactor().redact_payload({"messages": [{"content": text}]})
    assert out["messages"][0]["content"] == text
    assert events == []


def test_placeholders_are_stable_within_a_request() -> None:
    payload = {
        "model": "a@b.com",  # never redacted
        "user": "x@y.org",
        "messages": [
            {"role": "user", "content": "a@b.com wrote to c@d.com"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"function": {"name": "send", "arguments": '{"to": "c@d.com", "n": 1}'}}]},
            {"role": "user", "content": [{"type": "text", "text": "again a@b.com"}]},
        ],
        "temperature": 0.2,
    }
    out, events = Redactor().redact_payload(payload)
    assert out["model"] == "a@b.com" and out["temperature"] == 0.2
    assert out["user"] == "[EMAIL_1]"
    assert out["messages"][0]["content"] == "[EMAIL_2] wrote to [EMAIL_3]"
    assert out["messages"][1]["tool_calls"][0]["function"]["arguments"] == (
        '{"to": "[EMAIL_3]", "n": 1}')
    assert out["messages"][2]["content"][0]["text"] == "again [EMAIL_2]"
    paths = {e.path: e.count for e in events}
    assert paths == {"user": 1, "messages[0].content": 2,
                     "messages[1].tool_calls[0].function.arguments": 1,
                     "messages[2].content[0].text": 1}


def test_overlap_resolved_by_priority() -> None:
    text = "aws_secret_access_key=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    out, events = Redactor().redact_payload({"m": text})
    assert [e.entity_type for e in events] == ["AWS_SECRET"]
    assert out["m"] == "aws_secret_access_key=[AWS_SECRET_1]"


def test_from_names_limits_detectors() -> None:
    redactor = Redactor.from_names(["email"])
    out, _ = redactor.redact_payload({"m": "a@b.com 4111 1111 1111 1111"})
    assert out["m"] == "[EMAIL_1] 4111 1111 1111 1111"
    assert Redactor.from_names(None).redact_payload({"m": "a@b.com"})[0]["m"] == "[EMAIL_1]"


def test_validators() -> None:
    assert luhn_valid("4111111111111111") and not luhn_valid("4111111111111112")
    assert not luhn_valid("")
    assert iban_valid("GB82 WEST 1234 5698 7654 32") and not iban_valid("GB82")
