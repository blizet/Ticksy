"""The research worker: a wake harness on one model (gpt-6-sol, high effort).

News wakes follow Conduence's wake harness (Load Context -> Reasoning ->
Decision -> Commit): a trigger fired, the agent plans tool calls, discovers
markets the news moves, reasons, decides and commits 3-4 cards. Memory is loose
context. Right swipes update memory through Shape (``app.agent.shape``), not here.

The book worker is ``app.trading.watcher``: it prices the book and exits on
take profit, stop loss, time limit or resolution. It never opens positions.
"""
