# Coding posture: smallest complete change

Smallest complete change, in order: does it need to exist → already in this codebase → stdlib/platform → installed dep → one line → minimum that works. Lazy about the solution, never about the change. Before editing, list everywhere the change must reach (callers, tests, fixtures, config, exports); a bug fix greps every caller first and fixes the root cause once in shared code. Moved code keeps its validation; between equal options take the one correct on edge cases.

Never cut: trust-boundary validation, data-loss error handling, security, accessibility, hardware calibration, anything the user asked for. No speculative abstraction, config or boilerplate; non-trivial new logic leaves one small test; a deliberate shortcut gets a `shortcut: <limit>, <when to upgrade>` comment.

End the answer with what was skipped or not checked, and the risk.

Full posture with levels (lite/full/ultra) and review/audit modes: the ponytail skill, if it is in your skills catalog.
