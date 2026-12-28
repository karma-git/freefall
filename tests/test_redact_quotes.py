"""A secret in a header or key-value pair is scrubbed however it is quoted.

A Python dict repr (the headers an HTTP library quotes back in its error)
writes single quotes; JSON writes double quotes; a raw header has none.
Every value here is synthetic and built at runtime. Public issue #3202.
"""

import pytest

from freefall.providers.base import ProviderError
from freefall.redact import MARK, error_text, redact

SECRET = "mysecret" + "key123456"
LONG = "Zq7" + "x" * 20 + "9Lw"

NAMES = ["x-api-key", "X-Goog-Api-Key", "api_key", "api-key", "access_token", "Authorization"]


def test_the_reported_dict_repr_is_scrubbed():
    assert redact("{'x-api-key': '" + SECRET + "'}") == "{'x-api-key': '" + MARK + "'}"


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    "form",
    [
        "{{'{n}': '{v}'}}",  # Python dict repr
        '{{"{n}": "{v}"}}',  # JSON
        "{n}: {v}",  # raw header
        "{n}={v}",  # key=value
        "'{n}':'{v}'",  # no space
        "\"{n}\": '{v}'",  # mixed quotes
    ],
)
def test_every_quote_form_is_scrubbed(name, form):
    text = form.format(n=name, v=SECRET)
    out = redact(text)
    assert SECRET not in out, out
    assert name in out and MARK in out, out


def test_several_single_quoted_headers_are_all_scrubbed_and_the_rest_kept():
    headers = {
        "host": "api.example.com",
        "x-api-key": SECRET,
        "x-goog-api-key": LONG,
        "authorization": "Token " + LONG[::-1],
        "content-type": "application/json",
    }
    out = redact(repr(headers))
    for v in (SECRET, LONG, LONG[::-1]):
        assert v not in out, out
    assert "'host': 'api.example.com'" in out
    assert "'content-type': 'application/json'" in out
    assert "'authorization': 'Token " + MARK + "'" in out


def test_a_known_scheme_in_quotes_keeps_its_space_and_scheme():
    for q in ("'", '"'):
        text = f"{{{q}Authorization{q}: {q}Token {LONG}{q}}}"
        assert redact(text) == f"{{{q}Authorization{q}: {q}Token {MARK}{q}}}"


@pytest.mark.parametrize("name", ["signature", "AccountKey", "SharedAccessKey", "SharedAccessSignature"])
@pytest.mark.parametrize("form", ["{{'{n}': '{v}'}}", '{{"{n}": "{v}"}}', "{n}={v}", "'{n}'='{v}'"])
def test_signatures_and_account_keys_in_any_quotes(name, form):
    out = redact(form.format(n=name, v=LONG))
    assert LONG not in out and MARK in out, out


def test_a_sentence_about_a_signature_is_kept():
    text = "invalid signature: expected HMAC over the body"
    assert redact(text) == text


def test_an_unknown_auth_scheme_in_single_quotes_leaves_nothing():
    out = redact("{'Authorization': 'Custom-Scheme " + LONG + "'}")
    assert LONG not in out and "Custom-Scheme" not in out, out
    assert out.endswith("'}"), out


def test_error_text_and_provider_error_scrub_a_dict_repr():
    exc = RuntimeError("request failed, headers={'x-api-key': '" + SECRET + "'}")
    assert SECRET not in error_text(exc)
    err = ProviderError("gateway said 401 for {'api_key': '" + SECRET + "'}")
    assert SECRET not in str(err) and SECRET not in error_text(err)
