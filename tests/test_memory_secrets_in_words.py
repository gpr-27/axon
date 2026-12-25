"""Secrets said in words, live key formats and card numbers never reach memory or a model; look-alikes stay as they are."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from axon.agent import auto_memory as am
from axon.agent.memory import distill_and_learn
from axon.features import memory_dream as md
from axon.features import memory_files as mf
from axon.providers.base import AssistantTurn, TextBlock
from axon.session.store import SessionStore
from tests.fakes import FakeProvider

# Built from parts, so secret scanners do not flag this file.
STRIPE = "sk_" + "live_" + "4eC39HqLyjWDarjtT1zdp7dc"
CARD = "4111 1111 " + "1111 1111"

SECRETS = [
    ("the staging db password is hunter2-staging", "hunter2-staging"),
    ("Our root password is Tr0ub4dor&3.", "Tr0ub4dor&3"),
    ("the password for the staging db is hunter2", "hunter2"),
    ("My password's banana.", "banana"),
    ("the wifi password is \"correct horse\"", "correct horse"),
    ("the passphrase is correct horse battery staple", "horse battery"),
    ("the admin password was changed to N3wPass!", "N3wPass"),
    ("log in as admin with password s3cr3tpw", "s3cr3tpw"),
    ("hunter2 is the root password", "hunter2"),
    ("credentials are admin / S3cret99", "S3cret99"),
    ("the password is 902144", "902144"),
    ("the api key is abc123def456ghi", "abc123def456ghi"),
    ("the client secret for staging is 9f8a7b6c5d", "9f8a7b6c5d"),
    ("my PIN is 4821", "4821"),
    ("the pin code for the door is 48 21 09", "48 21 09"),
    ("the CVV is 123", "123"),
    ("the bank account number is 12345678", "12345678"),
    ("account no. 1234-5678-90", "1234-5678-90"),
    ("my SSN is 078-05-1120", "078-05-1120"),
    ("pay to GB82 WEST 1234 5698 7654 32", "1234 5698"),
    (f"use {STRIPE} for payments", STRIPE),
    ("the card is " + CARD, CARD),
    ("the card is " + CARD.replace(" ", "-"), "1111-1111"),
    ("amex 3782 822463 " + "10005 for travel", "822463"),
    ("npm token npm_" + "a1B2" * 9, "npm_a1B2"),
    ("redis://:" + "n1ghtOwl55@cache.internal:6379", "n1ghtOwl55"),        # a URL with no user name
    ("SendGrid key SG." + "a1B2" * 5 + "." + "c3D4" * 8, "a1B2a1B2"),
    ("curl -u admin:Sable-Crane3 https://ci.example.com", "Sable-Crane3"),
    ("sshpass -p R1ver$tone ssh ops@10.0.0.4", "R1ver$tone"),
    ("mysql -u root -pZed9!quartz shopdb", "Zed9!quartz"),
    ("the basic auth is deploy:Vel0city-77", "Vel0city-77"),
    ("the pw is daisyChain_5", "daisyChain_5"),
    ("set API_TOKEN to tk_9d8c7b6a5f4e3d2c", "tk_9d8c7b6a5f4e3d2c"),
    ("the password, brick-Moon-31, is shared by the team", "brick-Moon-31"),
    ("one of my recovery codes is QK7P-19XM", "QK7P-19XM"),
    ("the guest wifi key is sunflower2026", "sunflower2026"),
    ("das Passwort ist Schnee-Eule-7", "Schnee-Eule-7"),
    ("la contraseña es gato-Azul-12", "gato-Azul-12"),
    ("the account SID is AC" + "9f3b" * 8, "9f3b9f3b"),
    # The general rule: a sentence about a credential that carries a value.
    ("the printer code is 5093", "5093"),
    ("server room code: 77120", "77120"),
    ("the staging password walnut", "walnut"),
    ("sign in with password 'harbor'", "harbor"),
    ("redis-cli -a Pebble9x ping", "Pebble9x"),
    ("htpasswd -b /etc/nginx/users ana Mango-Reef4", "Mango-Reef4"),
    ("docker login -u ci -p Quill$77 registry.local", "Quill$77"),
    ("openssl rsa -passin pass:Cedar_Vault8 -in k.pem", "Cedar_Vault8"),
    ("la clave del wifi es mesa-Verde-3", "mesa-Verde-3"),
    ("ldap bind uses Kp9#rowan for reads", "Kp9#rowan"),
    ("note that the password is juniper and it rotates", "juniper"),
    ("admin/admin123 is the login", "admin123"),
    ("login is root:toor", "toor"),
    ("wifi: HomeNet / sunflower99", "sunflower99"),
    ("the passwords are alpha1 and beta2", "alpha1"),
    ("the passwords are alpha1 and beta2", "beta2"),
    ("the key to the API is zz81kqpl0dm2", "zz81kqpl0dm2"),
    ("my social is 078-05-1120", "078-05-1120"),
    ("passport K1234567", "K1234567"),
    ("the safe combination is 32-14-7", "32-14-7"),
    ("the answer to my security question is Fluffy", "Fluffy"),
]

LOOK_ALIKES = [
    "the password field is required",
    "the passwords are hashed with sha256",
    "the login is handled by auth/session",
    "the key to the cache is consistent naming",
    "The password is required.",
    "the password is stored in 1Password",
    "Our password manager is 1Password",
    "passwords are bcrypt hashed",
    "the password is hashed with argon2id",
    "the password is 12 characters long",
    "The password is at least 8-64 characters",
    "If the password is weak, reject it",
    "make sure the password is unique",
    "the db password is in the DB_PASSWORD variable",
    "the db password is $DB_PASSWORD",
    "the password comes from os.getenv(\"DB_PASSWORD\")",
    "the password is config.db.password",
    "the password is read from secrets/staging.yml",
    "reset your password to continue",
    "Auth0 is the password provider",
    "the token is valid for 15 minutes",
    "the access token is short-lived",
    "the api key is required for every request",
    "the token is a JWT signed with RS256",
    "token = None",
    "if token is None or password is None:",
    "the fix is in commit 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b",
    "Reverted in 3f2a9c1, see 1a12196",
    "sha256 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "pin numpy to 1.26.4",
    "the version pin is 2024",
    "The LED is on GPIO pin 13",
    "the account number field is numeric",
    "the build takes 1234567890 ms",
    "order id 4111 1111 1111 1112 failed",          # card shape, wrong check digit
    "timestamp 1700000000000 and id 1234567890123456",
    "uuid 550e8400-e29b-41d4-a716-446655440000",
    "the secret is to keep functions small",
    "use sk_test_... keys in development",
    "PIN entry has 4 digits",
    "the db password is hunter2-... (cut in the docs)",
    'the resume token is "approval-123" in the example',
    "tests run on port 8080 and 9090",
    "DB_PASSWORD=${DB_PASSWORD}",
    "DB_PASSWORD=changeme in the example file",
    'password=os.environ["SMTP_PASSWORD"]',
    "use postgres://user:password@localhost/db as the template",
    "the password for db01.internal is in the vault",
    "the login test test_oauth2_flow fails on localhost:5432",
    "docker run -u 1000:1000 alpine",
    "ticket PROJ-12345 tracks the password reset",
    "the exit code is 137",
    "the status code for login failures is 401",
    "the password rotation policy",
    "open the password manager and search",
    "the login code path is in auth.py",
    "redis-cli -a $REDIS_PASSWORD ping",
    "htpasswd -c users.txt ana",
]


@pytest.fixture(autouse=True)
def _home(isolate_user_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AXON_HOME", str(isolate_user_home / ".axon"))


@pytest.mark.parametrize("text,value", SECRETS)
def test_a_stated_secret_is_found_and_only_the_value_goes(text: str, value: str) -> None:
    assert mf.scan_secrets(text)
    out = mf.redact(text)
    assert value not in out and "[REDACTED]" in out
    assert mf.redact(out) == out                              # stable: a second pass changes nothing


@pytest.mark.parametrize("text", LOOK_ALIKES)
def test_a_look_alike_is_left_alone(text: str) -> None:
    assert mf.scan_secrets(text) == [] and mf.redact(text) == text


def test_the_words_around_the_secret_stay() -> None:
    assert mf.redact("the staging db password is hunter2-x, ask Ana") == "the staging db password is [REDACTED], ask Ana"
    two = mf.redact(f"the password is {STRIPE} and the pin is 4821.")
    assert two == "the password is [REDACTED] and the pin is [REDACTED]."


@pytest.mark.parametrize("text,value", SECRETS)
def test_capture_and_a_direct_write_keep_the_secret_out(workspace: Path, text: str, value: str) -> None:
    am.capture(workspace, f"Remember that {text}")
    mf.write_memory(workspace, "project", name="Access", body=f"- {text}", file="access.md")
    for p in mf.scope_dir(workspace, "project").glob("*.md"):
        assert value not in p.read_text(encoding="utf-8")


def test_distill_never_sends_the_secret_and_still_reports_it(workspace: Path) -> None:
    prov = FakeProvider([AssistantTurn(blocks=[TextBlock(json.dumps({"title": "DB", "category": "conventions",
                                                                     "content": "Staging db access"}))], stop_reason="end_turn")])
    item = distill_and_learn(prov, f"the staging db password is hunter2-staging, card {CARD}", workspace, scope="auto", model="m")
    sent = json.dumps([prov.requests[0]["system"], prov.requests[0]["messages"]])
    assert "hunter2" not in sent and "4111" not in sent and "staging db password is" in sent
    assert "password" in item.redaction


def test_dream_input_has_no_stated_secret_even_where_a_message_is_cut(workspace: Path) -> None:
    st = SessionStore(workspace)
    st.append_user("the staging db password is hunter2-staging and we always run pytest")
    st.append_user("x " * 290 + f"use {STRIPE} for payments")          # the 600-character cut falls inside the key
    text, _n = md.read_transcripts(workspace)
    assert "always run pytest" in text and "hunter2" not in text and STRIPE[:14] not in text


def test_a_long_hostile_text_is_scanned_quickly() -> None:
    import time
    t0 = time.monotonic()
    for text in ("password is" + " " * 60_000, "password for " * 6_000, "pass " + "a,b1," * 20_000, "account number 1" + "2 " * 20_000):
        mf.scan_secrets(text)
    assert time.monotonic() - t0 < 10
