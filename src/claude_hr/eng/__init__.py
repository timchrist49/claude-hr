"""The engineering workflow (opt-in, per enrolled project): what was asked, what is missing, what actually passed,
what changed during an interruption, and what the next session should do.

Design and contracts: docs/ENGINEERING.md. Everything here is standard library only, imports lazily and fails open
where a hook calls it (the launcher and the hooks must stay fast and must never block `claude`).
"""
