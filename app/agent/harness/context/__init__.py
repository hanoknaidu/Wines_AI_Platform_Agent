"""Context engineering: the compress framework (AGENT_HARNESS_PLAN §10).

* ``history.py``: trigger 1, chat history over N turns -> rolling summary + last K turns.
* ``compaction.py``: trigger 2, tool inventory + tool results over 20% of the working budget.
* ``summarizer.py``: the one summarizer both use (the selected model, no tools).
* ``tokens.py``: offline token estimate.
"""
