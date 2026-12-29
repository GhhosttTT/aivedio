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

## Integration boundaries

| Skill | Used in production planning | Still outside this adapter |
| --- | --- | --- |
| novel-outline | Chapter/volume index, inventory, budget and numbered episode beat gaps | Automatic adaptation of every volume |
| novel-characters | Unique explicit aliases, ambiguity hints, relationship graph | Inferred identity merges |
| novel-art | Fixed set anchors, lighting, prop scale checks | Visual inspection of generated scenery |
| novel-script | Per-shot timing, episode duration, dialogue, action and hook checks | Actual spoken duration |
| novel-staging | Screen coordinates, overlap, eyelines and axis changes | Measured 3D room geometry |
| character-refs | Optional imported character_refs manifest checks and local album revisions | Automatic generation of missing pictures |
| novel-storyboard | Timing, recipes, direction text, optional h3_prompt checks | External provider execution |

Read storyboard_audit.production.review for advisory checks, graph, source
index and per-shot notes. Explicit direction conflicts enter the repair loop.
Direction text is a planning artifact; local renders use the compact bindings.
The album API returns a revision, recent history and regenerate_views.
Regenerate sequentially after approving a changed identity master.

GET /api/projects/{project_id}/storyboard-pack exports planning instructions,
audit and attachment requirements only. Missing counts describe this archive,
not the project's on-disk library. Shots keep project-wide sequential IDs.
For multi-episode pacing supply episode_number (集号) and story_beat per shot.

Use the project's compile-shot-contracts endpoint to refresh a legacy script.
For group shots use one named clause per visible actor, e.g.
`林：画左，右45度；周：画右，侧脸`. The renderer requests one album view
per actor; the planner does not generate missing views. Explicit characters=[]
keeps the frame empty even when an offscreen speaker is present.

Lighting fills gaps only on consecutive shots with the same location and
no declared environment reset. Across cutaways, the local continuity check
compares matching attributes of stable asset IDs. Set inherits_previous=false
or record a transition_note for intentional changes. Only explicit state
conflicts enter the repair loop; missing evidence is not a visual pass.
