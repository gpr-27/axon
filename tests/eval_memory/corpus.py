"""A seeded set of saved facts with questions that name the facts they need, plus contradictions, deletions and paraphrases."""
from __future__ import annotations

import random

SERVICES = ["billing", "search", "mailer", "auth", "catalog", "reports", "uploads", "gateway", "scheduler", "invoices",
            "payments", "profiles", "metrics", "webhooks", "exports", "notifications", "inventory", "checkout", "audit", "sessions"]
OWNERS = ["Mara", "Tomas", "Ines", "Kofi", "Yuki", "Lena", "Omar", "Petra", "Ravi", "Sofia",
          "Dario", "Hanna", "Jonas", "Amara", "Felix", "Greta", "Hugo", "Iris", "Kira", "Luca"]
DBS = ["Postgres", "MySQL", "Redis", "SQLite", "ClickHouse"]
CITIES = ["Frankfurt", "Oslo", "Dublin", "Madrid", "Zurich"]

# (fact text with {s}ervice, {o}wner, {d}b, {c}ity, {n}umber; the question that needs it)
TEMPLATES = [
    ("The {s} service listens on port {n}", "which port does the {s} service use?"),
    ("{o} owns the {s} service and approves its changes", "who approves changes to {s}?"),
    ("The {s} service stores its data in {d}", "where does {s} store its data?"),
    ("Deploy the {s} service with `make ship-{s}`", "deploy the {s} service please"),
    ("The {s} service is hosted in {c}", "in which city is the {s} service hosted?"),
    ("Never restart the {s} service during office hours", "restart the {s} service, it hangs"),
    ("Logs of the {s} service are in /var/log/{s}.log", "look at the logs of the {s} service"),
    ("The {s} tests need the fixture in tests/{s}/seed.sql", "write a new test for {s}"),
    ("The {s} service retries a failed request {k} times", "how many times is a failed {s} request retried?"),
    ("The {s} client is generated from schemas/{s}.yaml, do not edit it by hand", "change the {s} client"),
]
# More about each service than one message can carry (8 facts): what is left out matters then.
MORE = [
    "The {s} service writes its metrics to the board {s}-live", "The {s} service needs 2 GB of memory", "Backups of {s} are kept for {k} weeks",
    "The {s} service sends its alerts to the channel ops-{s}", "The {s} service was rewritten in Go", "Feature flags of {s} start with {s}_",
    "The {s} service talks to its neighbours over gRPC", "Releases of {s} are tagged {s}-v1, {s}-v2 and so on",
]
GENERAL = [
    "Use tabs, not spaces", "Never push to main without asking", "Always run ruff before a commit", "Answer in short sentences",
    "Keep the public API backwards compatible", "Every migration needs a down step", "All timestamps are stored in UTC",
    "Money is stored in cents as integers", "Never log customer email addresses", "Commit messages follow Conventional Commits",
]
OFF_TOPIC = ["thanks, that looks good", "explain what a monad is", "make the button blue", "what time is it in Tokyo?",
             "rename this variable to total", "write a haiku about rain", "continue", "why is the sky dark at night?",
             "summarise the file I attached", "undo the last change"]


def build(n: int = 300, seed: int = 7) -> tuple[list[str], list[tuple[str, set[int]]]]:
    """(facts, [(question, ids of the facts that answer it)]). The first ten facts are general rules."""
    rng = random.Random(seed)
    facts, pairs = list(GENERAL), []
    combos = [(s, t) for t in range(len(TEMPLATES)) for s in range(len(SERVICES))]
    rng.shuffle(combos)
    i = 0
    while len(facts) < n:
        s, t = combos[i % len(combos)]
        name = SERVICES[s] if i < len(combos) else f"{SERVICES[s]}{i // len(combos) + 1}"
        fill = {"s": name, "o": OWNERS[(s + i // len(combos)) % 20], "d": rng.choice(DBS), "c": rng.choice(CITIES),
                "n": 4000 + len(facts), "k": rng.randint(2, 9)}
        pairs.append((TEMPLATES[t][1].format(**fill), {len(facts)}))
        facts.append(TEMPLATES[t][0].format(**fill))
        i += 1
    return facts, rng.sample(pairs, min(100, len(pairs)))


def crowded(seed: int = 11) -> tuple[list[str], list[tuple[str, str]]]:
    """(facts, [(question, the fact that answers it)]): 18 facts about each of 12 services."""
    rng = random.Random(seed)
    facts, pairs = list(GENERAL), []
    for i, s in enumerate(SERVICES[:12]):
        fill = {"s": s, "o": OWNERS[i], "d": rng.choice(DBS), "c": rng.choice(CITIES), "n": 5000 + i, "k": rng.randint(2, 9)}
        for text, question in TEMPLATES:
            facts.append(text.format(**fill))
            pairs.append((question.format(**fill), facts[-1]))
        facts += [m.format(**fill) for m in MORE]
    rng.shuffle(facts)
    return facts, pairs


# 60 questions in other words than the fact: what keyword search cannot be expected to find.
PARAPHRASES = [(q.format(s=s), f"{f}|{s}") for s in SERVICES[:12] for f, q in (
    (0, "what number do I connect to for {s}?"), (1, "whom do I ask before touching {s}?"), (2, "what database engine is behind {s}?"),
    (4, "where are the {s} machines physically?"), (6, "I need the output that {s} wrote"))]

# (older statement, newer statement, words only in the older one, words only in the newer one)
CONTRADICTIONS = [
    ("We use pytest for tests", "We use unittest for tests, not pytest", "pytest for", "unittest"),
    ("The api port is 8080", "The api port is 9090", "8080", "9090"),
    ("The test command is `make test`", "The test command is `uv run pytest`", "make test", "uv run"),
    ("Use tabs", "Use spaces, not tabs", "Use tabs", "spaces"),
    ("I prefer npm over pnpm", "I prefer pnpm over npm", "npm over pnpm", "pnpm over npm"),
    ("The staging API lives at old.example.com", "The staging API lives at new.example.com", "old.example", "new.example"),
    ("Our main branch is called master", "Our main branch is called trunk", "master", "trunk"),
    ("We deploy with `make release`", "We deploy with `make ship`", "make release", "make ship"),
    ("The line length is 100", "The line length is 120", "100", "120"),
    ("We use Redis for the job queue", "We use RabbitMQ for the job queue", "Redis", "RabbitMQ"),
    ("The default timeout is 30 seconds", "The default timeout is 60 seconds", "30 seconds", "60 seconds"),
    ("Run the linter with flake8", "Run the linter with ruff", "flake8", "ruff"),
    ("We use black for formatting", "We use ruff for formatting", "black", "ruff"),
    ("The package manager is npm", "The package manager is pnpm", "is npm", "is pnpm"),
    ("The build command is `npm run build`", "The build command is `pnpm build`", "npm run", "pnpm build"),
    ("The production region is eu-west-1", "The production region is us-east-1", "eu-west", "us-east"),
    ("Our license is MIT", "Our license is Apache-2.0", "MIT", "Apache"),
    ("The repo owner is Mara", "The repo owner is Tomas", "Mara", "Tomas"),
    ("We use Jest for unit tests", "We use Vitest for unit tests", "Jest", "Vitest"),
    ("We use MySQL for storage", "We moved from MySQL to Postgres for storage", "use MySQL", "Postgres"),
]
NEGATIONS = [
    ("Don't use tabs in this project", "Remember to use tabs in this project", "Don't use", "to use tabs"),
    ("Always squash commits when merging", "Never squash commits when merging", "Always squash", "Never squash"),
    ("Never mock the database in tests", "Always mock the database in tests", "Never mock", "Always mock"),
    ("Always write docstrings", "Don't write docstrings", "Always write", "Don't write"),
    ("Never use wildcard imports", "Use wildcard imports", "Never use", "Use wildcard"),
    ("Always rebase feature branches", "Never rebase feature branches", "Always rebase", "Never rebase"),
    ("Do not commit lock files", "Always commit lock files", "Do not commit", "Always commit"),
    ("Always add type hints to tests", "Don't add type hints to tests", "Always add", "Don't add"),
    ("Never deploy on Fridays", "Always deploy on Fridays", "Never deploy", "Always deploy"),
    ("We use Sentry", "We no longer use Sentry", "We use Sentry", "no longer"),
]
# Pairs that look alike and do not contradict: both must stay.
COMPATIBLE = [
    ("We use Postgres for storage", "We use Redis for caching"),
    ("The api port is 8080", "The admin port is 9090"),
    ("Use tabs in Go files", "Use spaces in YAML files"),
    ("Never push to main without asking", "Always push feature branches to origin"),
    ("This project uses FastAPI", "This project uses SQLModel"),
    ("The test command is `make test`", "The build command is `make build`"),
    ("I prefer pathlib over os.path", "I prefer composition over inheritance"),
    ("The api is written in Go", "The api is behind nginx"),
    ("Never use Redis in tests", "We use Redis for caching"),
    ("Always run the unit tests before a commit", "Don't run the slow tests before a commit"),
]
