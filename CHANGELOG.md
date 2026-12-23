# Changelog

## Unreleased

- Added `update_workout_weights` with a preview, stale edit detection, explicit per-exercise
  conversion to Customize, and read-back verification. Template edits now accept movement-wide
  integer `completionMethod` and `countType` fields alongside per-set lists.

- `browse_programs(courses_only=true)` pages through the configured device's official courses
  without requiring a search term. Program summaries include `deviceType`. Details flag empty
  course lists and warn when the schedule lacks course information.

## 0.3.0

- Python 3.13 is now the minimum; Python 3.10–3.12 are no longer supported.
  CI tests CPython 3.13, 3.14 and 3.15 ([#3](https://github.com/willtho89/speediance-mcp/pull/3), @willtho89).
- Added six read-only analyses ([#8](https://github.com/willtho89/speediance-mcp/pull/8), @willtho89):
  `get_weekly_training_summary` compares training days, minutes and volume across up to 52 weeks;
  `get_rep_analysis`, `get_velocity_loss` and `get_strength_balance` report per-cable measurements
  and comparisons; `get_training_load_trend` compares daily load with Speediance's target range;
  `get_strength_assessment` reports regional scores and can compare recent 1RM estimates.
  Thanks to labatt for the [community API notes](https://github.com/labatt/speediance-api/blob/main/docs/verified.md)
  on the load and strength-score routes.
- The wheel and source distribution ship inline types and `py.typed`. The existing 36 MCP tools
  retain their JSON-text contracts. CI runs strict mypy and Ruff. Invalid reports and unusable
  exercise-statistics pages now raise errors, and malformed exercise caches are refreshed (#8).
- Custom workout changes reject ambiguous codes or IDs and incomplete inventories, keep the same
  account and device scope, and check the result against fresh data. Writes are not automatically
  replayed. If a change cannot be confirmed, check the app before retrying
  ([#2](https://github.com/willtho89/speediance-mcp/pull/2) by @willtho89, integrated via #8).
- Dependabot updated Docker Login Action to 4.8.0 ([#4](https://github.com/willtho89/speediance-mcp/pull/4)),
  the container base to Python 3.15.3 slim-bookworm ([#5](https://github.com/willtho89/speediance-mcp/pull/5)),
  Setup Python to 7.1.0 ([#6](https://github.com/willtho89/speediance-mcp/pull/6)) and Checkout to 7.0.1
  ([#7](https://github.com/willtho89/speediance-mcp/pull/7)) where used by the updated workflows.

## 0.2.0

The fork retains the `speediance-mcp` command, package name, data paths, and standard stdio and OAuth HTTP modes. See [installation and rollback](README.md#upgrade-and-run-in-a-container).

| Contribution | Integration |
|---|---|
| [#1 Recovery and health](https://github.com/labatt/speediance-mcp/pull/1) | Dedicated opt-in read tools, no background or snapshot fetch. |
| [#2 Counterweights](https://github.com/labatt/speediance-mcp/pull/2) | Preserve untouched template prescriptions, including legacy counterweights. |
| [#3 Official courses](https://github.com/labatt/speediance-mcp/pull/3) | Keep the prior bounded catalog, stable `courseCode`, current `courseId`, and unbooked GET path; add explicit booking/removal. |
| [#4 Personal bests](https://github.com/labatt/speediance-mcp/pull/4) | Surface app-supplied historical PB flags without extra requests. |
| [#5 Unilateral barbell](https://github.com/labatt/speediance-mcp/pull/5) | Use both cables only for the flagged barbell; preserve unilateral grip and Free Lift semantics. |
| [#6 Planned sessions](https://github.com/labatt/speediance-mcp/pull/6) | Calendar selectors for booked and AI plans; they do not broaden the default official GET path. |
| [#7 Template modes](https://github.com/labatt/speediance-mcp/pull/7) | Standard/chain/eccentric, Customize writes and the kg half-step correction. |
| [#8 Language](https://github.com/labatt/speediance-mcp/pull/8) | Explicit choice; existing English defaults and equipment exclusions remain in force. The overlap in #1 is not replayed. |
| [#9 Variants and completion](https://github.com/labatt/speediance-mcp/pull/9) | Preserve exact variant and completion settings, including rename-only edits. |
| [#10 Custom kg writes](https://github.com/labatt/speediance-mcp/pull/10) | Combine with #7: scale once at the wire boundary, validate kg steps, and don't mark clipped weights verified. |
| [#13 RM prescriptions](https://github.com/labatt/speediance-mcp/pull/13) | Apply the RM change on top of #7 only once, with separate direct-load and RM checks. |

Thanks to upstream maintainer labatt, Ian P. Christian (pookey), Stephen Bradshaw (greenimpala), and onuremrekaradag. From DGollings' fork, adapted the [kg profile lifetime total](https://github.com/DGollings/speediance-mcp/commit/8b0ca4442108348755e8f27b716ebacaf38a7272) and the [Barbell / Barbell Bar alias](https://github.com/DGollings/speediance-mcp/commit/5da53f76ed9afbbd5e1ac440f411bfcedb52ed4a). Left out stored 1RM recommendations (different recommendation model and provenance), rep/form heuristics (limited ground truth and more personal telemetry), local archive/report and Nix (separate workflows), and cloud mirroring entirely. No private upstream fixtures were copied.

New: nonroot Compose deployment, per-instance tool allowlists, Python/container CI and pinned release publication. Python archives select source and documentation, not local cache, credentials or SQLite state. Remote/AI coverage is synthetic; this release does not control active devices.
