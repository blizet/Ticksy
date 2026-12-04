"""The research worker: a wake harness on one model (gpt-6-sol, high effort).

Two wake kinds, following Conduence's wake harness (Load Context -> Reasoning ->
Decision -> Commit):

- ``news``: a trigger fired. The agent plans tool calls, discovers markets the
  news moves, reasons, decides and commits 3-4 cards. Memory is loose context.
- ``right_swipe``: the user took a trade. The agent researches that trade's
  storyline and rewrites its memory (nodes, causal edges, thesis, preferences).

The book worker is ``app.trading.watcher``: it prices the book and exits on
take profit, stop loss, time limit or resolution. It never opens positions.
"""
