# Verify a completed course without deploying

This is a candidate for history type 6, courseMode 2 and a completed type-2
calendar entry. A successful empty list does not prove a lack of recording.
A workout screen can show set volume and a movement's maximum load without
establishing a per-set load or per-rep speed.

## Run one bounded check

Use an isolated checkout of this commit and a Python 3.13+ interpreter with
the project's dependencies. Mount the existing account configuration directory
read-only at the path indicated by SPEEDIANCE_MCP_HOME. Do not copy credentials
into the checkout. Use the athlete's local timezone. Run from the checkout root,
with shell tracing disabled. Never put a real ID in arguments or shell history.

First check the synthetic fixtures offline:

```bash
PYTHONPATH="$PWD/src" python -B -m unittest tests.test_course_report tests.test_planned_course
```

For the live comparison, use the known local date and exact training ID from
that account's history. The following Bash example uses the Go header profile
once because the normal course routes have already been checked. Use a private
terminal. For unattended use, supply the two lines through protected stdin.

```bash
set +x
read -rs -p 'Local date (YYYY-MM-DD): ' day
read -rs -p 'Completed training ID: ' tid
printf '%s\n%s\n' "$day" "$tid" | PYTHONPATH="$PWD/src" python -B tests/diagnose_course.py --go
unset day tid
```

Omit --go for the ordinary MCP headers. Do not cycle profiles or retry errors
automatically. Both modes use existing credentials, GET only, no login, no
token refresh, no file writes by the diagnostic and no changes to the service.
The check stops on missing or ambiguous identity. It makes at most four requests:

1. Fetch the mobile v2 history for the selected date through the next date.
   Require a unique exact ID and the selected local start date.
2. Check the v5 monthly calendar for the configured device. Require the same
   completed course, mode and date. Reject conflicting course IDs.
3. Read courseTrainingInfo and then courseTrainingInfoDetail under
   /api/app/trainingInfo/ using the same training ID without query parameters.
   Only the diagnostic records HTTP 200 with application code 20 and continues.
   Authentication failures and unrelated rejections stop the check.

Report only the diagnostic JSON and exit status. Exit 0 means the check ran,
1 means stopped, and 2 means the detail structure or identity failed validation.
The JSON contains allowlisted field names, types and availability flags.
No raw response, IDs, dates, titles, measurements or tokens should be shared.

## Acceptance

Require completedSets and repsAndLoad plus a private comparison of actual
repetitions and logged load with the matching app report. Confirm the three
tools against the same completion in isolation before release. If speeds
are absent, verify that the velocity report reports no matching speeds.
An empty detail list, summary alone, conflicting identity or unknown wrapper
does not satisfy acceptance. If both profiles return empty detail, obtain
the official report's sanitized method, versioned path, parameter names,
ID relationship and response schema. Do not substitute plan targets or
probe unrelated IDs or namespaces.

## Source comparison

[FetchDay](https://github.com/stozo04/speediance-cli/blob/c48c5a89e04971dad461810e2ffb2c7ed6022527/internal/api/endpoints.go#L33-L68)
uses the same mobile v2 report as the MCP history index, with a day window
instead of the full date range. It treats history 2 and 6 as course-first.
The [Go client](https://github.com/stozo04/speediance-cli/blob/c48c5a89e04971dad461810e2ffb2c7ed6022527/internal/api/client.go)
uses SOFTWARE, Dart/3.9, English, a GMT offset zone and
[version 40400](https://github.com/stozo04/speediance-cli/blob/c48c5a89e04971dad461810e2ffb2c7ed6022527/internal/api/types.go).
The MCP uses 41000, a different device descriptor, configured language and
local zone name. The diagnostic changes those headers only for --go.
The Go pair reader retains successful data independently of a rejected sibling.
The candidate deliberately avoids cross-namespace fallbacks because IDs can collide.
