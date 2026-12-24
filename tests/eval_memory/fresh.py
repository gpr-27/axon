"""A second held-out set, written after the independent review and before any rule was changed because of it (see the
commit that adds this file). Nobody may tune rules on ``DURABLE``, ``PASSING``, ``REPLACES``, ``OPPOSITES`` or ``BOTH_TRUE``.
``REVIEW_*`` are the reviewer's own statements. They were read while fixing, so they count as seen."""
from __future__ import annotations

DURABLE = """The iOS app has its own repository under mobile/ios.
Variable names are in English, comments too.
Use the metric system in every report.
Our API returns problem+json for errors.
Please call the product Lumen, never LumenApp.
Integration tests run against a real Kafka broker.
We release from the stable branch only.
Dates in the UI follow the user's locale.
I like small pull requests.
Never hardcode URLs, read them from settings.
Changelogs are written by the person who merges.
The design tokens live in packages/tokens.
Every endpoint has an OpenAPI description.
We dropped support for Node 18.
My working hours are 7 to 15 CET.
Database access goes through the repository layer.
Don't add new npm packages without asking me.
The staging password rotates on the first of the month.
Exceptions must carry an error code.
Our CI runs on self-hosted runners.
Prefer composition over inheritance.
All SQL lives in the queries folder.
The marketing site is a separate Astro project.
We name migrations with a timestamp prefix.
Answer me in German.
Generated clients are never committed.
The support inbox is help@lumen.example.
Customer data stays in the EU region.
A feature is done when its docs are updated.
We squash fixup commits before merging.
Use pnpm workspaces for shared code.
Cache keys start with the tenant id.
The legacy importer may only be changed by Oskar.
I read diffs on a phone, so keep lines short.
Our logging library is structlog.
Public functions need docstrings with an example.
Alerts go to the #ops-alerts channel.
Benchmarks run nightly, not on every push.
We target WCAG 2.2 AA.
Background jobs must be idempotent.
Never send emails from the test environment.
The admin panel is internal only and has no translations.
Translations come from Lokalise.
Money amounts are Decimal, never float.
Python code is formatted with black at 88 columns.
Our mascot is a heron called Bo.
Keep test data in fixtures, not inline.
Production deploys need two approvals.
We track work in Linear.
The worker reads its queue name from QUEUE_NAME.""".splitlines()

PASSING = """Use the blue one instead.
Never mind the lint warning for this commit.
The import is slow, can we cache it?
Always this flaky test.
Write the summary in three sentences.
We have a meeting in ten minutes.
The parser needs a fix for empty lines.
Every time I run it the port is taken.
Add a column for the due date.
Don't touch the config while I am editing it.
The user in this ticket wants a CSV export.
Name the new class InvoiceBuilder.
Our tests are red because of the merge.
Use the same colours as on the login page.
I prefer the second version of the text.
The server runs out of memory after an hour.
Run it with verbose output.
We should talk about pricing with Lena.
Format the table so that the numbers line up.
All the buttons moved to the left after your change.
Return an empty list there instead of None.
The deploy failed with exit code 137.
Keep going until all the checks are green.
Store the result in a variable first.
My branch is behind main, rebase it.
Test it with a file that has two headers.
The log says connection refused.
Put a spinner on the save button.
This function is called twice, find out why.
Start with the backend part.
The customer called again about the invoice.
Use fewer words in the error text.
We are on version 3 of this mess.
Create the folder if it does not exist.
The second paragraph sounds rude.
Never saw that dialog in the old app.
Build the image without the cache once.
The page needs to load the fonts before the title shows.
Give the test a better name.
I always forget how rebase works.
Our intern broke the build.
Document what you just did.
The API is down.
Use my draft as the base for the email.
Every row in that sheet is wrong.
Make the timeout longer for the upload call.
The review comments are about naming only.
Remember what I said about the header?
Prefer the shorter option here.
Commit this and move on to the next ticket.""".splitlines()

# (older, newer): the newer one makes the older one untrue
REPLACES = [
    ("The web port is 3000", "The web port is 3100"),
    ("The lint command is `ruff check`", "The lint command is `make lint`"),
    ("Our default branch is called main", "Our default branch is called develop"),
    ("The docs URL is https://docs.a.example", "The docs URL is https://docs.b.example"),
    ("The request timeout is 10 seconds", "The request timeout is 25 seconds"),
    ("The minimum Python version is 3.9", "The minimum Python version is 3.11"),
    ("Use semicolons", "Don't use semicolons"),
    ("We use yarn", "We switched from yarn to pnpm"),
    ("The upload limit is 5 MB", "The upload limit is 20 MB"),
    ("Indent with four spaces", "Indent with two spaces, not four spaces"),
    ("The release day is Tuesday", "The release day is Thursday"),
    ("The metrics endpoint is /metrics", "The metrics endpoint is /internal/metrics"),
    ("Reviews need one approval", "Reviews need two approvals"),
    ("Our error tracker is Sentry", "Our error tracker is Rollbar"),
    ("We write commit messages in German", "We write commit messages in English"),
    ("The scheduler lives in services/cron", "The scheduler lives in services/scheduler"),
    ("Run the formatter with prettier", "Run the formatter with biome"),
    ("The bundle size limit is 200 KB", "The bundle size limit is 150 KB"),
    ("The database name is app_dev", "The database name is app_local"),
    ("The session lifetime is 30 days", "The session lifetime is 7 days"),
]

OPPOSITES = [
    ("Always rebase before merging", "Never rebase before merging"),
    ("Don't use default exports", "Use default exports"),
    ("Never log request bodies", "Always log request bodies"),
    ("Commit lock files", "Don't commit lock files"),
    ("Use abbreviations in names", "Never use abbreviations in names"),
    ("Always pin versions", "Don't pin versions"),
    ("Never edit generated code", "Edit generated code"),
    ("Do not squash commits", "Squash commits"),
    ("Always ask before installing packages", "Never ask before installing packages"),
    ("We don't support Safari", "We support Safari"),
]

# both stay
BOTH_TRUE = [
    ("The unit test command is `pytest tests/unit`", "The integration test command is `pytest tests/int`"),
    ("The api timeout is 10 seconds", "The upload timeout is 60 seconds"),
    ("Use tabs in Go files", "Use spaces in Python files"),
    ("The staging URL is https://s.example", "The production URL is https://p.example"),
    ("The port is 5432 for Postgres", "The port is 6379 for Redis"),
    ("Never deploy on Fridays", "Deploy on Fridays only for hotfixes"),
    ("The log level is debug in development", "The log level is info in production"),
    ("Run the linter with ruff for Python", "Run the linter with eslint for the web app"),
    ("We use Redis for caching", "We use Redis for the job queue"),
    ("We use pytest for tests", "We use hypothesis for tests"),
    ("The mobile app is written in Kotlin", "The mobile app is written in Swift for iOS"),
    ("The cache lives in Redis", "The cache lives in memory during tests"),
    ("The page size is 20 by default", "The page size is 100 for exports"),
    ("Always write tests", "Never write tests for generated code"),
    ("We write C", "We write C++"),
    ("The offset is 1", "The offset of the header is -1"),
    ("The main branch is protected", "The main branch is called trunk"),
    ("Our backend language is Go", "Our frontend language is TypeScript"),
    ("The owner of billing is Mara", "The owner of search is Tom"),
    ("The version is 2.4 on staging", "The version is 2.3 on production"),
]

REVIEW_DURABLE = """Our staging cluster runs in Frankfurt.
Migrations are written by hand, never autogenerated.
Please use British spelling in all user-facing text.
We only support Postgres 15 and newer.
Treat warnings as errors in CI.
The mobile team owns the packages/ui folder.
Error messages should never blame the user.
I want type hints on every public function.
Secrets come from Vault, not from env files.
New endpoints need a rate limit.
Feature flags are managed in LaunchDarkly.
Log lines must be JSON.
You should always ask before deleting a file.
Branches are named feature/<ticket>.
We don't use ORMs here.
The CLI is distributed through Homebrew.
Tests go next to the file they cover.
I'm colour blind, so avoid red and green in charts.
Prices are integers in cents.
Our customers are mostly dentists.
Stick to the standard library where possible.
Releases happen every second Tuesday.
Only Mara can approve changes to billing.
Imports are sorted with isort.
Call me Ravi, not user.""".splitlines()

REVIEW_PASSING = """The build is taking forever since I upgraded.
Use the second approach.
We need to finish the login page before lunch.
Run the tests with coverage and show me the gaps.
Always the same error, ugh.
Add a retry to the upload function.
The function returns None when the list is empty, fix that.
Don't change the header, only the footer.
My laptop is running out of disk space.
Use a dict here instead of a list.
Write a test for the parser with an empty input.
The database is locked by another process, kill it.
All tests pass on my machine but CI is red.
Keep the old function for backwards compatibility and add the new one.
Never seen this error before.
Our demo is at 3pm so be quick.
Put the button in the top right corner.
Every time I click save it crashes.
This project uses way too much memory.
Rename all variables in this file to camelCase.
We agreed yesterday that Tom writes the docs.
Deploy the branch to staging with the new env file.
Use the logo from assets/new.png for the header.
We are using the wrong key in the config, change it.
The API returns 404 for unknown users, handle it with a toast.""".splitlines()

REVIEW_BOTH_TRUE = [
    ("The frontend test command is `npm test`", "The backend test command is `pytest -q`"),
    ("Run the tests with pytest -q", "Run the unit tests with tox"),
    ("The api test command is make api-test", "The worker test command is make worker-test"),
    ("Deploy staging with `make stage`", "Deploy production with `make prod`"),
    ("We deploy the api with make ship", "We deploy the docs with mkdocs gh-deploy"),
    ("The build command for iOS is `make ios`", "The build command for Android is `make android`"),
    ("The build command is `make ios` on macOS", "The build command is `make linux` on Linux"),
    ("We use Postgres for the main database", "We use DuckDB for the main database in tests"),
    ("The default branch is main", "The default branch is develop in the docs repo"),
    ("The billing service port is 8080", "The search service port is 9090"),
    ("Use snake_case for Python files", "Use kebab-case for CSS files"),
    ("Use ruff for Python", "Use eslint for JavaScript"),
    ("Never commit directly to main", "Always commit generated files directly to main"),
    ("Always run migrations before deploy", "Never run migrations before deploy on Fridays"),
    ("Never log customer emails", "Log customer ids"),
    ("The staging database is Postgres 14", "The production database is Postgres 16"),
    ("Our owner contact for billing is Mara", "Our owner contact for search is Tom"),
    ("The API runs on port 3000 locally", "The API runs on port 80 in production"),
    ("The API is hosted on Fly.io in the EU", "The API is hosted on Render in the US"),
    ("Release script is scripts/release.py", "The release command is `python scripts/release.py --token`"),
    ("Use tabs in Makefiles", "Don't use tabs in Python files"),
    ("I prefer vim over nano", "I prefer pnpm over npm"),
    ("The start command is `npm run dev` for web", "The start command is `uvicorn app:app` for the api"),
]
