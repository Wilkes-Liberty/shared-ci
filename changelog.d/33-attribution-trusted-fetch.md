---
section: Fixed
---
Attribution fetches a missing virtual pull-request head with the trusted
helper. The helper is read from the trusted scripts ref, and the workflow
token is passed to the metadata request. A fork head is not fetched, and
the scan is not skipped.
