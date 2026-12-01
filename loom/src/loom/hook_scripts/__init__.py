"""Shipped example hook scripts — real external commands per context-package §7.

Each module reads a JSON hook event on stdin and returns a verdict via exit code
(2 = block, stderr = reason) + optional JSON stdout. They are ordinary programs
runnable as ``python -m loom.hook_scripts.<name>``; :mod:`loom.hooks` wires them
into a :class:`~loom.hooks.HookRegistry`.
"""
