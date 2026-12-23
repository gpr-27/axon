"""What survives when a conversation is compacted.

``messages``      reading a message list: summaries, prompts, tool exchanges, safe places to cut
``excerpt``       the head, the tail and the error lines of a long text
``checkpoint``    the structured record built by code from the conversation and the agent's state
``recent_files``  the re-read copies of edited files, dropped as soon as a file changes again
"""
