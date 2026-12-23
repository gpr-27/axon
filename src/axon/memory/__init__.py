"""Axon's memory store: one SQLite database next to the Markdown notes people edit.

* :mod:`~axon.memory.db`        the database, its schema, the cross-process write lock, the revision counter
* :mod:`~axon.memory.text`      Markdown <-> statements, and what two statements say about each other (no I/O)
* :mod:`~axon.memory.store`     facts, versions, sources, tombstones and proposals; keeps files and database in step
* :mod:`~axon.memory.importer`  first use of a folder: back up, read, verify
* :mod:`~axon.memory.retrieve`  what goes into the prompt, and why
* :mod:`~axon.memory.purge`     erasing a text from every copy Axon keeps

The notes on disk stay the copy a person reads and edits. The database adds what a file cannot hold: who said a fact, how
sure it is, what it replaced, and that it was deleted on purpose. ``AXON_MEMORY_STORE=files`` switches it off.
"""
