"""What Axon says to the model when a reply ended before its work did: cut off, silent, or announced and not done."""
from __future__ import annotations

import re

MAX_STREAM_CUTS = 3              # times one turn goes on after a lost connection
CONTINUE_AFTER_LIMIT = "[Your last reply was cut off by the output limit. Continue exactly where you stopped, without repeating or apologising.]"
CONTINUE_AFTER_CUT = ("[Your last reply was cut off by a connection problem. Continue exactly where you stopped, without repeating or apologising. "
                      "A tool call you had begun did not run: make it again.]")
ANSWER_NOW = "[Your last reply used up the output limit on thinking, so no answer arrived. Think only briefly and answer now.]"
SAY_SOMETHING = "[Your last reply was empty. Go on with the task: call a tool, or write your answer.]"
CALL_AGAIN = "[Your last tool call could not be read. Make it again, with one valid JSON object of arguments.]"
DO_IT_NOW = ("[Your last reply announced a next step, but no tool was called. If the task needs that step, take it now. "
             "If you are finished or waiting for the user, say so in one sentence.]")

_ANNOUNCED = re.compile(
    r"(?:(?:ok|okay|sure|great|good|perfect|alright|right|understood|got it|now|next|first|then|so)[,.!:]?\s+)*"
    r"(?:i'll|i will|let me|let's|i'm going to|i am going to)\s+"
    r"(?:(?:now|first|next|then|also|just|quickly|start by|begin by|go ahead and|proceed to|continue by)\s+)*"
    r"(?:read|check|look|search|run|open|create|write|edit|update|list|inspect|examine|fetch|execute|fix|add|install|explore|find|"
    r"review|analy[sz]e|test|implement|modify|view|see|scan|grep|navigate|click|apply|remove|delete|rename|verify|investigate|"
    r"load|build|start|gather|use|call|try|take|get)(?:ing)?\b", re.IGNORECASE)
_WAITS_FOR_THE_USER = re.compile(r"\?|\b(?:if you|once you|when you|after you|before i|unless|let me know|would you|whenever|from now on|later|in future|"
                                 r"next time|your (?:approval|confirmation|permission|answer))\b", re.IGNORECASE)


def announces_a_step(text: str) -> bool:
    """True when a short reply ends by saying which tool work comes now ("Let me read the config:") and nothing else."""
    text = " ".join(re.sub(r"[*_`#>]", "", text).replace("\u2019", "'").split())
    if not text or len(text) > 700 or _WAITS_FOR_THE_USER.search(text[-300:]):
        return False
    last = re.split(r"(?<=[.!:])\s+(?=[A-Z])", text)[-1]
    return len(last) <= 300 and bool(_ANNOUNCED.match(last))
