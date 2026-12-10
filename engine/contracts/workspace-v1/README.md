# Engine ↔ T3 workspace contract v1

`GET /api/workspace/contract` returns `{"version": 1}`.

| Method and path | Input schema | Success response schema |
| --- | --- | --- |
| `POST /api/workspace/poll` | `poll-request.schema.json` | `poll-response.schema.json` |
| `POST /api/workspace/handoff` | `handoff-request.schema.json` | `handoff-response.schema.json` |
| `POST /api/workspace/report` | `report-request.schema.json` | `report-response.schema.json` |
| `GET /api/workspace/continuation-status` | `continuation-status-query.schema.json` | `continuation-status-response.schema.json` |

Each schema has a matching `*.examples.json` file containing an array of sample instances.
The schemas use JSON Schema Draft 2020-12. The continuation input describes
URL-encoded query parameters. For example, use `?thread=thread-17&run=run-17`.
The other inputs describe JSON request bodies. The response schemas describe
HTTP 200 bodies, including diagnostics the server returns with that status.

POST requests require a writable workbench and the configured local environment
identity in the `X-AutoLoop-Environment-Id` header. Poll can return an empty
job list. Use the job's `attempt` and `thread` when reporting its status.
After launch, continue using the bound `run` for reports and handoff.
When a job includes `fencing_epoch`, echo it on reports and handoff for that
attempt. An out-of-date report with an epoch returns `{"status":"stale_epoch"}`.
An out-of-date handoff returns `status: unavailable` with the `stale_epoch`
diagnostic. Older clients may omit the epoch. The server still checks the
attempt and bound run.
Reports can include an `actual_profile` with the model and, when available,
the provider and reasoning effort observed in T3. Send it on the first status
report that has an observed model. Later reports can omit it and still renew
the heartbeat. The ledger stores the requested and observed profiles separately.
An accepted handoff pins a candidate for host verification. Continuation
status reflects whether delivery has been recorded for the queried run.
