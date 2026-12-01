---
section: Fixed
---
When an open pull request has no virtual head ref, attribution can fetch
the same-repository branch only if that object matches fresh head metadata
and the event SHA. A fork head is not fetched, and the scan is not skipped.
