# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- Select new voting arguments from short discussion windows with recent context, rather than treating each brief pause as a completed argument. Keep captions immediate and preserve conditions, source contributions and genuine differences in views.
- Simplify Traditional Chinese transcript controls by removing the original-text checkbox; retain the unchanged original JSON download.

- Handle unexpected snapshots above seven groups with selection-based topic display, unique group labels and complete report description validation, while keeping the analysis capped at seven.

- Support up to seven opinion groups with distinct muted colors, complete report descriptions, collision-free fallback label placement and mobile zoom controls below the plot.

- Use flat group-tinted cards and legend pills, with spacing in place of decorative borders and statement dividers.

- Show actual saved voter dots in new reports and match group colors across map topics, legends and explanation cards, with readable light/dark text shades.

- Handle a WebSocket already closed by a failed broadcast before receiving its next message; verified live/report persistence through a full application restart.

- Keep supported live group themes visible during background refresh and temporary failures, with an update notice; match vote patterns rather than group letters and keep final reports tied to their exact snapshot.

- Add emerging theme labels over opinion clusters, vote-backed descriptions and a shared summary; cache background generation by vote snapshot and freeze report labels with their evidence.

- Enlarge opinion-map participant dots, soften group colours to sage, ochre, slate blue and muted plum, and align the map, controls and vote cards with the site’s shared light/dark theme.

- Keep exact PCA map positions by default and derive soft shading from equally weighted participant positions, replacing the centroid ellipses. Mark overlapping people with counts.

- Make opinion maps participant-first, with individual selectable dots, a personal marker, soft group gradients and an exact-position toggle for overlapping votes.


- Live results and newly generated reports now share one opinion-group analysis,
  including policy evidence and result exports. Early groups remain visible with
  a provisional label. Missing answers stay distinct from neutral, group summaries
  show actual vote counts, and a diagnostic checks information outside the 2D map.
- Report statistics, opinion groups and narrative-selected overlaps use one captured
  set of votes throughout generation. Existing reports retain their saved version.

### Added

- Transcript text and original-data downloads, Traditional Chinese display with an original-text toggle, and documented transcription evaluation tools.
- A Chinese explanation of the September transcription changes and their limitations.

- Open-source release files: license, community health docs, issue/PR templates, Dependabot, and CI.

### Changed

- Keep opinion groups, participant positions and vote evidence consistent between live results and the final report. Generate reports from one captured set of votes.
- Show individual dots in new reports, with matching muted colors across map topics and explanation cards. Support up to seven groups and handle unexpected larger snapshots without dropping groups.
- Explain emerging groups with optional AI topic summaries backed by votes. Keep supported themes visible during refresh and save report themes with their original evidence.
- Keep early groups visible, distinguish missing answers from neutral, and show when the two-dimensional map leaves out important differences.
- Change the project license from MIT to GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`).

### Fixed

- Handle sockets closed during a broadcast without failing the next receive.
- Preserve completed Realtime transcriptions directly instead of replacing them with a second pass over a shared audio buffer.
- Keep short replies, preserve turn order, and wait for final audio acknowledgement when recording stops.
- Retry transcript saves without blocking captions; mark missing segments and recover late results without duplicating entries.
- Use a neutral live-transcription prompt and preserve original model output when displaying Traditional Chinese.
- Expand the vote column to store `strongly_disagree` and migrate older databases without changing existing votes.

## [0.1.0] - 2026-09-01

### Added

- Initial public snapshot of Murmi: live host-recorded transcription, claim extraction, anonymous voting, common-ground mediation, session reports, and optional Postgres persistence.
