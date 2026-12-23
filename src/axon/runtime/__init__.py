"""The durable part of a server that runs chats: which messages came in, which turns run, what waits for an answer.

``session.jsonl`` stays the truth about a conversation. The database here (``AXON_HOME/run/axon.db``) is an index and a
delivery log beside it.

- :mod:`axon.runtime.api`: the way in (``open_core``, :class:`~axon.runtime.api.RuntimeCore`)
- :mod:`axon.runtime.store`: the tables and every change to them
- :mod:`axon.runtime.states`: what may follow what, and the Agent Client Protocol's words for it
- :mod:`axon.runtime.recovery`: after a crash

Nothing is imported here: the agent loop uses :mod:`axon.runtime.asking`, and the store uses the agent's lock."""
