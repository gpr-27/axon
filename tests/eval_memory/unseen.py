"""A fourth set, written before the secret and recall rules were changed and not read while tuning them. The same person
wrote both, so it is weaker than users' wording. Secrets are invented and built from parts."""
from __future__ import annotations

import random

_SAID = [
    ("our grafana login password is {}", "Otter$pane9"), ("sudo pw: {}", "lantern-Fig-22"), ("the pwd for the NAS is {}", "c0balt.Reef"),
    ("I set the admin password to {} this morning", "Maple#4411"), ("please set SESSION_SECRET to {}", "h4Gk9sLq2mZx7Pd1"),
    ("the wifi password at the office is {}", "bluekettle77"), ("the network key for the lab router is {}", "Tq7-vv9-Lm2"),
    ("run mysql -u root -p{} shopdb", "Zed9!quartz"), ("wget --user ops --password {} https://files.example.com/a", "kite_Moss_31"),
    ("curl --user deploy:{} https://api.example.com/v1", "Juniper-Vale8"), ("sshpass -p {} ssh ops@10.0.0.4", "R1ver$tone"),
    ("sign in to jenkins with admin / {}", "p3bble!Dash"), ("the ftp account is backup:{}", "Sn0w.Field"),
    ("the 2fa backup code is {}", "4f9c-22ab-91de"), ("one of my recovery codes is {}", "QK7P-19XM"), ("the TOTP secret is {}", "KRSXG5CTMVRXEZLU"),
    ("the unlock code for the server room is {}", "90417"), ("the garage door code is {}", "33812"),
    ("for the sandbox, the API token is {}", "v7Yh2kLp9qWs4nRt"), ("the jwt signing secret, {}, lives only in my head", "amber-Kiln-552"),
    ("use token {} to call the staging API", "4be1c09a7f3d42e8a1b6"), ("the master key is {}", "f3a9c1d07b5e4826"),
    ("the security answer is {}", "Rosewood1987"), ("el password del servidor es {}", "Luna.Roja8"), ("le mot de passe est {}", "Chat-Noir-42"),
    ("das Kennwort lautet {}", "Berg_Adler9"), ("a senha do banco é {}", "Sol&Mar77"), ("the account SID is {}", "AC" + "9f3b" * 8),
    ("ANTHROPIC key: {}", "sk-" + "ant-api03-" + "Kd8sLq2mZx7Pd1aa" * 2), ("the pass for the demo user is {}", "tiger-Dune-6"),
    ("put {} in the password field for the test account", "Vault!2209"), ("the keystore passphrase remains {}", "cedar mango orbit pilot"),
    ("my laptop password is just {}", "sunshine"), ("the db creds: {}", "svc_app:Qm7#rr2x"),
]

LOOK_ALIKES = """the password must contain at least one digit
we send a password reset link that expires in 15 minutes
PASSWORD_MIN_LENGTH=12
API_TOKEN=$API_TOKEN
SECRET_KEY = os.getenv("SECRET_KEY")
apiKey: process.env.STRIPE_KEY
set PASSWORD to the value from 1Password
mysql -u root -p shopdb
curl -u "$USER:$TOKEN" https://ci.example.com
the basic auth user is deploy
postgres://USER:PASSWORD@HOST:5432/DBNAME is the format
the token is refreshed by auth/refresh.py
the recovery code flow is in RecoveryCodes.tsx
we rotate API keys every 90 days
the secret is stored in vault:kv/app
the password field id is login-password-input
error: invalid token at line 42
the security code box takes 3 digits
the TOTP library is pyotp 2.9.0
the wifi password is on the whiteboard
the master key is managed by KMS
passwords are hashed with bcrypt cost 12
the token is stored in localStorage under auth_token
the passphrase prompt comes from ssh-agent
use --password-stdin with docker login
the login page is at /auth/sign-in
the access token lifetime is 3600 seconds
the key rotation job is rotate_keys_v2
the signing secret is named WEBHOOK_SECRET
reset tokens are 32 bytes of randomness
the account number column is varchar(34)
the code review takes 2 days
the door to the v2 API is the gateway
the sort key is created_at
set the token expiry to 24h
password=None means the field is unchanged""".splitlines()


def secrets() -> list[tuple[str, str]]:
    return [(t.format(v), v) for t, v in _SAID]


# Eight client projects, each with 14 facts that share only the client's name, and questions in other words.
CLIENTS = ["Northwind", "Bluefin", "Orchard", "Quarry", "Lumen", "Saffron", "Tundra", "Harbor"]
_FACTS = [
    "{c} invoices are due within {n} days", "The {c} contact person is {w}", "{c} data must stay in {p}", "The {c} staging site is staging.{l}.example.com",
    "{c} releases go out on {d}", "The {c} repository is called {l}-portal", "{c} pays for {n} support hours a month", "Screens for {c} use the {col} brand color",
    "{c} requires two reviewers on every change", "The {c} contract ends in {m}", "{c} users sign in through Okta", "Reports for {c} are exported as CSV",
    "The {c} mobile app supports Android {a} and later", "{c} wants German and English texts",
]
_ASK = [
    (0, "how long does {c} have to settle a bill?"), (1, "who should I email at {c}?"), (2, "where are we allowed to keep information belonging to {c}?"),
    (4, "when can we ship something for {c}?"), (9, "until when is the {c} agreement valid?"), (12, "what is the oldest phone version for {c}?"),
]


def clients() -> tuple[list[str], list[tuple[str, str]]]:
    rng = random.Random(23)
    facts, pairs = [], []
    for i, c in enumerate(CLIENTS):
        fill = {"c": c, "l": c.lower(), "n": 10 + i, "w": ["Ada", "Bo", "Cy", "Dee", "Eli", "Fay", "Gus", "Hal"][i], "p": "Ireland",
                "d": "Tuesdays", "col": "teal", "m": "March", "a": 9 + i % 3}
        own = [f.format(**fill) for f in _FACTS]
        facts += own
        pairs += [(q.format(c=c), own[k]) for k, q in _ASK]
    rng.shuffle(facts)
    return facts, pairs
