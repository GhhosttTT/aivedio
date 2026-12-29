# Local shuohao production modules

Unmodified script modules from [shuohao-skills](https://github.com/eternityspring/shuohao-skills/tree/254d5a883717786d151a74d7df12d62a20077564/skills). See LICENSE and NOTICE.

scripts/audit_local_storyboard.mjs runs one CPU-only Node.js 18+ process per audit.
It uses novel-outline for inventory, novel-characters and novel-art for cast and
location/prop seeds, novel-script for estimated dialogue/action timing,
novel-staging for per-shot cast, character-refs for view anchors, and
novel-storyboard for selected gates and statistics. No upstream CLI, downloads
or remote model calls. No additional GPU jobs are scheduled.

The project script stores storyboard_audit.production. Reuse location_id across
shots for a shared setting; blocking and lighting are shot-specific. Only visible
characters participate in staging. Reference views are requests to the existing
album selector, not evidence that an image exists or matches. Missing Node
returns unavailable. Audio duration and actual image quality require separate checks.
