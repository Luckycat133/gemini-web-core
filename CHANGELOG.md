# Changelog

## 0.1.1 (2026-12-12)

- Add an opt-in preference for verified conversation-scoped permission cards on Web and Mac.
- Include scan time in the default polling interval for active Tasks.
- Recheck delayed Web approvals without resending. Only count verified Web replies as approved.
- Recover repeated Task-list failures with a separate, account-bound approval connection.
- Request window titles during Mac checks, keep local cards off Web RPC and exclude queued checks from approval counts.

## 0.1.0 (2026-12-11)

- Extract the shared Gemini Web protocol, authentication, session, cleanup and approval services.
