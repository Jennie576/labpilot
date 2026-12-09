# Local HTTP API

Base: http://127.0.0.1:8765. /health and static console are public.
All /api routes require Authorization: Bearer TOKEN printed by serve.
JSON POST bodies are required, including {} for actions without parameters.
Responses are JSON unless noted. Expected validation errors: 400; authentication: 401.

| Method | Route | Body / result |
|---|---|---|
| GET | /health | Liveness and version |
| GET | /api/runs | Up to 200 most recent run summaries |
| POST | /api/runs | ExperimentSpec or {"spec": ExperimentSpec}; returns pending plan |
| GET | /api/runs/{id} | State, spec, tasks, artifacts and todo |
| POST | /api/runs/{id}/approve | {"spec_hash":"hash from plan"} |
| POST | /api/runs/{id}/cancel | {} |
| POST | /api/runs/{id}/resume | {}; retained costs and historical attempts |
| GET | /api/runs/{id}/events?after=0 | Durable event cursor pagination |
| GET | /api/runs/{id}/stream?after=0 | SSE updates with monotonic id; reconnect after 15 s |
| GET | /api/runs/{id}/manifest | Export JSON evidence manifest |
| POST | /api/runs/{id}/chat | {"prompt":"question"}; optional configured real model |
| POST | /api/runs/{id}/schedule | {"interval_seconds":86400} |
| GET | /api/schedules | List durable schedules |
| POST | /api/schedules/{id}/disable | {} |
| GET | /api/artifacts/{id} | Integrity-checked file download |
| GET | /api/skills | Skill catalog |
| GET | /api/datasets | Imported datasets |
| POST | /api/datasets | {"name":"course-data","csv":"a,b,label\n..."} |

Run states:
awaiting_approval -> running -> completed / failed
awaiting_approval or running -> cancelling -> cancelled
completed / failed / cancelled -> resume -> running

Task states:
pending -> running -> completed
running -> retry pending / failed / cancelled
pending with failed dependency -> blocked

Example using PowerShell:

~~~powershell
$headers = @{Authorization='Bearer 终端显示的TOKEN'}
$body = @{name='课程实验';use_worktrees=$false;epochs=6;seeds=@(11,23)} | ConvertTo-Json
$run = Invoke-RestMethod http://127.0.0.1:8765/api/runs -Method Post -Headers $headers -ContentType application/json -Body ([Text.Encoding]::UTF8.GetBytes($body))
$approval = @{spec_hash=$run.spec_hash} | ConvertTo-Json
Invoke-RestMethod "http://127.0.0.1:8765/api/runs/$($run.id)/approve" -Method Post -Headers $headers -ContentType application/json -Body $approval
~~~

MCP configuration is only read from a trusted host file; HTTP clients cannot install
MCP executables or grant tools authority. API tokens are not URL query parameters.
