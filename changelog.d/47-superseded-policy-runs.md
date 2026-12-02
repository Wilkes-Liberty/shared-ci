---
section: Added
---
Add an opt-in coordinator that cancels queued attribution and
agent-perspective runs for heads a pull request has left. Same-head
duplicates, in-progress runs, comment scans and the required current-head
check stay. Those scans keep their configured runners.
