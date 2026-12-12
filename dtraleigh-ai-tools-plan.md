# DTRaleigh AI Tools — Planning Doc

**Status:** Revision 14 (2026-12-12).
- **Phase 0 is done** on dev and live: the plugin, the `casa-tagger` account and the application passwords are set up.
- **Phase 1 is done**, deployed to emo-server on 2026-11-24:
  - `dtr_wp_check` passes on dev and live;
  - full syncs complete on both, and every count matches WordPress's, including live's 249 untagged published posts;
  - the 59 tests pass on Postgres;
  - the site switcher works, and `dtraleigh.log` appears on the Logs page.
- **Phase 2 is deployed and signed off (2026-11-24).** Live's cleanup ran on 2026-11-27: every group decided and all approved merges and renames applied.
  - The write test passed on dev, and rollout stage 2 is done there:
    - six merges were applied, one of them with a rename (`capital blvd` + `capital boulevard` → `Capital Boulevard`);
    - a seventh (`Greenway` into `greenways`) was applied and undone, and `Greenway` came back with its slug and its post.
  - **Live (rollout stage 3) is done:** the cleanup was finished on 2026-11-27.
  - No category conversion has run for real yet. As of the evening sync, dev still has "Vicissitudes of the Oak City", with its three posts unchanged. Trying one on dev, and undoing it, before live's ten is still worth doing.
- **Phase 3 is deployed and signed off (2026-11-27).** It writes nothing to WordPress.
  - Every live post has a suggestion. The districts are described and every place-tag guess is confirmed. 33 posts are in the answer key.
  - Signed off at 79% pre-selected precision and 55% recall, against a target of 80% and 50%. See the sign-off checklist under Phase 3.
  - The last tuning:
    - the model's own district picks and its flags are hidden (`SHOW_INFERRED`, `SHOW_FLAGS`);
    - a tag implied only through a model pick starts unselected (`HOLD_MODEL_IMPLIED`);
    - answers are capped at 4,096 tokens and retried once.
  - Because the prompt changed during the rule tweaks, a final regenerate of all posts was started on 2026-11-27.
  - The 141 app tests pass on the server.
- **UI pass before Phase 4 (built 2026-11-27, not deployed yet).**
  - **A Guide tab, leftmost:** how the tool works, this site's progress on the happy path, five Mermaid diagrams, every page, edge cases, every command with its options, settings and a glossary.
  - **Tabs in workflow order:** Guide · 1 Posts · *Clean up tags:* 2 Cleanup, 3 Apply, 4 Change log · *Suggest tags:* 5 Districts, 6 Rules. A line under the tabs gives the step, what the page is for, and the previous and next steps.
  - **Stale warnings:**
    - a banner under the tabs counts the out-of-date suggestions, splits them into "re-apply" and "needs the model", and has a "Re-apply rules" button;
    - changes that alter the prompt (Guidance rules, district descriptions, adding a district) ask before saving;
    - every change says afterwards what it made stale;
    - Apply flags merges that rename a district's tag.
- **Phase 4 is deployed**, and its tests pass on the server. It writes nothing to WordPress. See "As built" and its sign-off checklist under Phase 4.
  - **Three new tabs** under "Review tags": 7 New tags (the inbox), 8 Groups and 9 Review (the keyboard table), plus Stats.
  - **Decisions are saved per post** (`Review`) and per new name (`NewTag`), apart from the suggestions, so regenerating and re-applying keep them.
- **Phase 5 is built (2026-12-06), not deployed yet.** See "As built" under Phase 5.
  - **A new tab, 10 Apply tags:** dry-run the approved posts, then write them, all or the first N. Each run is one batch in the change log.
  - **Undo one post or a whole run.** Undoing puts the post's review back to "approved". A run can also be stopped part-way for good.
  - **`dtr_apply`** gains `--enrich` (with `--limit`), `--undo N --post ID` and `--restore <snapshot>`.
  - **Two new migrations:** `0006_apply_tags` (choices only) and `0007_drop_capitalization_proposals` (below). The 205 tests pass locally (194 app, 11 core).
- **Cleanup no longer proposes capitalization renames** (2026-12-06, your decision). WordPress treats "hotels" and "Hotels" as one tag at one address, and the theme shows tag names in capitals, so case alone isn't worth a rename. A merge's final name now starts as the kept tag's own name. Migration 0007 removes the capitalization proposals still waiting for a decision; approved, applied and dismissed ones stay. See "Deciding" under Phase 2.
- **Approving everything at once (2026-12-11):** a new command, `dtr_approve`, approves every post still to review in one go, as shown or with `--where-suggested` ("Add where suggested" on every line of every group). It only counts unless `--commit`, and writes only to casa. See "As built" under Phase 5.
- **Phase 6 is deferred** (2026-12-11, your decision): the Tag Enrichment flow already covers unpublished posts. The project closes here for now.
- **Recent Sync (2026-12-12, after the merge to main):** the Posts page's "Sync now" button is now "Full Sync" and works as before: it checks every post, refreshes the tag and category lists and drops deleted posts. A new "Recent Sync" button, and `dtr_sync --recent [DAYS]`, asks WordPress only for posts modified in the last 30 days (`modified_after`) and fetches the ones that differ from casa's copy, usually in one or two requests. It skips the tag and category lists, apart from new tags those posts use, and can't notice deleted posts, so a Full Sync now and then is still worth doing. No migration.
- Revision 2 added your first answers: duplicates are merged before enrichment, districts follow the Downtown Raleigh Alliance (DRA), WordPress gets a custom role plugin, modified dates may change, suggestions may run overnight, and dtraleigh.com is the only site.
- Revision 3: district tags are named "… District", a post can have several districts, redirects are dropped, and the role of categories is under discussion.
- Revision 4: all questions are answered.
  - Categories: keep 7 and turn the other 10 into tags.
  - `Glenwood South` is renamed to `Glenwood South District`.
  - The model may propose any number of new tags.
  - The model may flag existing tags but never removes them.
  - Live application passwords get turned on.
  - The model is local Ollama.
  - Drafts get a casa page first.
- Revision 5: the role plugin is written (`ai_lab_dtraleigh/wordpress/mu-plugin/casa-tagger.php`). Beyond the role, it allows the account to sign in only with an application password, limits its REST API use to tag and category changes, and protects post content during tag-only updates (see 0.2).
- Revision 10 (2026-11-27): Phase 3 is signed off, the live cleanup is done, and "golden set" is renamed "answer key".
- Revision 11 (2026-11-27): Phase 4 is built: the New tags inbox, group review, the keyboard Review table and the Stats page.
- Revision 12 (2026-12-06): Phase 4 is deployed, and Phase 5 is built: the Apply tags tab, per-post undo, stopping a run, and restoring from a snapshot. Cleanup no longer proposes capitalization renames.
- Revision 13 (2026-12-11): `dtr_approve` approves every post still to review at once. Phase 6 is deferred, and the project closes here for now.
- Revision 14 (2026-12-12): "Sync now" becomes "Full Sync", and a "Recent Sync" button (`dtr_sync --recent`) reads only posts modified in the last 30 days.

**Where:** casa, in a new Django app `ai_lab_dtraleigh` mounted at `/dtraleigh/`
**First tool:** Tag Enrichment for dtraleigh.com (WordPress)

| Phase | What | Writes to WordPress? | Status |
|---|---|---|---|
| 0 | WordPress setup: custom role plugin, account, application password, verification | — | Done on dev and live (the write test is built and waits for your OK) |
| 1 | DTRaleigh AI Tools section, WordPress connection, read-only sync and posts table | No | Done (deployed 2026-11-24) |
| 2 | Tag cleanup: merge duplicates, fix names, carry out the categories decision. Also builds the safe write path (dry-run, change log, undo). | Yes | Done: signed off 2026-11-24, and the live cleanup ran on 2026-11-27 |
| 3 | Rules (including districts) and the suggestion engine | No | Done: signed off on 2026-11-27 at 79% precision and 55% recall |
| 4 | Review workflow: table, groups, new-tag inbox, keyboard | No | Deployed |
| 5 | Apply enrichment to WordPress | Yes | Built 2026-12-06, not deployed yet |
| 6 | Pre-publish helper for drafts | Yes | Deferred (2026-12-11) |

---

## What this is

DTRaleigh AI Tools is a new casa section for AI helpers used on dtraleigh.com. For now it is a landing page with a list of tools.

The first tool is **Tag Enrichment**. It reads posts from dtraleigh.com through the WordPress REST API and suggests more tags. Suggestions come from a local model (Ollama, as Mycroft uses) together with rules you write. You review the suggestions quickly, and approved tags are written back to WordPress. Every write has a dry-run preview, a change log and an undo.

The tag list gets cleaned up first: duplicates are merged and names are fixed. The model chooses from the existing tags, so a clean list gives cleaner suggestions.

## What the data looks like today

These numbers come from the public REST API on 2026-11-23. Reading published content needs no credentials.

| | |
|---|---|
| Published posts | **1,655** (2007–2026; 40% are from 2007–2011) |
| Tags | **637** |
| Categories | 17 |
| Posts with **no** tags | **249 (15%)**, almost all from 2007–2011 |
| Posts with exactly one tag | 808 (49%) |
| Average tags per post | 1.4 |
| Tags used on only one post | 329 (52% of all tags) |
| Posts whose tag set exactly matches another post's | 865 |
| dev.dtraleigh.com | 1,605 published posts (an older copy). Its REST API works despite maintenance mode. Wordfence is not installed. |

What this means for the design:

- **About 85% of posts are tagged, not 99%.** The 249 untagged posts are the obvious place to start enriching.
- **Groups of posts on the same subject are common.** The largest groups with identical tags are: 24 posts tagged only `Union Station`, 23 only `Restaurants`, 19 only `Charter Square`, 17 only `Moore Square`, 16 only `Seaboard Station` and 16 only `Transit`. One decision per group can cover dozens of posts.
- **The duplicate cleanup is small, so it fits before enrichment.**
  - **Exact matches.** Comparing names after ignoring case, punctuation, a leading "The", plurals and abbreviations such as "blvd" turns up **12 groups covering 24 tags**:
    - `capital blvd` / `capital boulevard`
    - `Acorn` / `The Acorn`
    - `Char Grill` / `Char-Grill`
    - `Diner` / `The Diner`
    - `Greenway` / `greenways`
    - `link apartment` / `Link Apartments`
    - `Meetup` / `Meetups`
    - `Mural` / `Murals`
    - `Pedestrian` / `Pedestrians`
    - `Renovation` / `Renovations`
    - `rockford` / `The Rockford`
    - `ware` / `The Ware`
  - **Typos.** Fuzzy matching adds a few: `Citrix` / `ctrix`, `Smokey Hollow` / `Smoky Hollow`, `Bike Raleigh` / `BikeRaleigh`. It also flags false matches, such as street addresses (`301 Hillsborough` / `320 Hillsborough`) and `Canes` / `Cranes`.
  - **Same thing under different names.** Some duplicates need your judgment, such as `RUS Bus` / `Raleigh Union Station Bus Facility`, `Moore Square Transit Station` / `Moore Square Bus Station`, `Dix Park` / `Dorothea Dix`, and `Warehouse` / `Warehouse District`.
  - **Capitalization.** 68 tags are written entirely in lowercase, and 3 tags share a name with a category (`Restaurants`, `Retail`, `Photography`).

  Altogether this is likely 20–40 merges and a few dozen renames: one sitting, not a project.
- **Some DRA districts already have tags and some don't.** See "Districts" in Phase 3.
- **Application passwords are turned off on live but available on dev.** Dev has no Wordfence and live does, which points to Wordfence. Phase 0 covers the fix.

## Design principles

- **The model only proposes.** Nothing is written to WordPress until you approve it.
- **Read first, write carefully.** Phase 1 only reads. Writing starts in Phase 2 with tag merges. They use the same safe write path as enrichment does later: dry-run preview, change log and undo.
- **Dry-run is the default until we call this done.** Every write goes through one function that checks a kill switch.
- **Every change is logged and can be undone,** including merges.
- **Prefer existing tags.** The model may propose new tags, but they are flagged and never pre-selected.
- **Use code where possible and the model where it helps.** The rules you write (aliases, "X implies Y") are applied by code. The model is not trusted to remember them.
- **Inference stays local** on Ollama on emo-server, as with Mycroft.
- **Own the plumbing.** The tool uses `requests`, Django and Ollama, with no WordPress SDK and no agent framework.
- **Everything is visible.** Each suggestion is stored with the prompt that produced it and the model's raw output.

---

## Architecture

```
Browser (staff only)
  │
  ▼
casa / ai_lab_dtraleigh   (/dtraleigh/)
  ├──▶ WordPress REST API: dtraleigh.com, dev.dtraleigh.com (HTTPS + application password)
  │      wp/v2: posts, tags, categories
  ├──▶ Ollama (localhost:11434): tag suggestions, district guesses, duplicate hints
  └──▶ Postgres (ai_lab database): post and tag cache, rules, merges, suggestions, change log
```

**Why the app name starts with `ai_lab_`:** the router puts every `ai_lab_*` app in the `ai_lab` database. That database also has pgvector, in case embeddings are added later. The URL and the menu say "DTRaleigh", so the prefix only matters to the router.

### App layout

```
ai_lab_dtraleigh/
├── migrations/
├── templates/ai_lab_dtraleigh/
│   ├── index.html              # DTRaleigh AI Tools landing page
│   └── tags/
│       ├── _nav.html           # the tabs in workflow order, the step line, the stale banner
│       ├── guide.html          # the Guide tab
│       ├── posts.html          # every post: sync, filter, generate suggestions
│       ├── post.html           # one post: its suggestion, the prompt, its review, and the answer-key form
│       ├── cleanup.html        # duplicate groups, merges, renames
│       ├── newtags.html        # the New tags inbox
│       ├── groups.html         # groups of posts to review together
│       ├── group.html          # one group: each suggestion with counts, decided once
│       ├── review.html         # the keyboard review table (_review_row.html is one row)
│       ├── stats.html          # how often you kept each source's and rule's suggestions
│       ├── apply_tags.html     # Apply tags: dry-run the approved posts, then write them
│       ├── rules.html          # rules editor
│       ├── districts.html      # map place tags to districts in bulk
│       ├── apply.html          # dry-run preview, then confirm
│       ├── changes.html        # change log, and the runner for queued batches
│       ├── batch.html          # one batch: its changes, run, undo
│       └── draft.html          # pre-publish helper
├── models.py
├── admin.py
├── views.py                    # thin: web concerns only (Phase 1 pages)
├── views_cleanup.py            # Phase 2 pages: cleanup, apply, change log
├── views_suggest.py            # Phase 3 pages: rules, districts, one post
├── views_guide.py              # the Guide tab, and the banner's "Re-apply rules" button
├── views_review.py             # Phase 4 pages: New tags, Groups, Review, Stats
├── views_apply.py              # Phase 5: the Apply tags page
├── templatetags/dtr_nav.py     # tab order and step text, in one place
├── urls.py                     # /dtraleigh/
├── tools.py                    # list of tools shown on the landing page
├── wordpress/
│   ├── client.py               # REST client; the ONLY code that writes to WordPress
│   ├── sync.py                 # copies posts and tags into the local cache
│   ├── checks.py               # what dtr_wp_check runs, including the write test
│   └── mu-plugin/
│       └── casa-tagger.php     # custom role plugin; copied to wp-content/mu-plugins/
├── tagging/
│   ├── text.py                 # HTML to plain text (title, body, captions, alt text)
│   ├── duplicates.py           # finds duplicate tag groups
│   ├── merge.py                # finds candidates; plans merges, renames and category conversions
│   ├── rules.py                # aliases, implications, blocklist, groups
│   ├── candidates.py           # mentions in the text, and which existing tags the model may choose from
│   ├── prompts.py
│   ├── suggest.py              # runs the pipeline for one post; re-apply rules; stale checks
│   ├── staleness.py            # counts stale suggestions; the warnings shown before and after changes
│   ├── districts.py            # sets up the Districts group; guesses districts for place tags
│   ├── evaluate.py             # scores suggestions against the answer key
│   ├── review.py               # review decisions: what ends up on a post, groups, the inbox, the Stats figures
│   ├── enrich.py               # Phase 5: which approved posts are ready, their batches, and restoring a snapshot
│   └── apply.py                # runs batches (write, log), and undo
└── management/commands/
    ├── dtr_wp_check.py         # verify credentials and permissions
    ├── dtr_sync.py
    ├── dtr_find_duplicates.py  # "Find candidates" from the shell (for the slow model pass)
    ├── dtr_suggest.py          # bulk suggestions (run overnight in tmux)
    ├── dtr_districts.py        # --setup the districts; --guess districts for place tags
    ├── dtr_apply.py            # dry-run by default; --commit to write; --enrich, --undo (--post), --restore
    ├── dtr_snapshot.py         # export every post's tags to JSON
    └── dtr_eval.py             # score suggestions against hand-tagged posts
```

As with Mycroft, the `wordpress/` and `tagging/` folders hold the actual logic and `views.py` only handles web requests. The management commands call the same code the views do.

**Ollama:** the tool reuses `_client()` and `complete_chat()` from `ai_lab_chatbot/mycroft/client.py`, with a new optional `format=` argument for structured JSON output. If you would rather the new app not depend on the chatbot app, the client could move to `ai_lab_core`. That move is small and optional.

### Data model

All models live in the `ai_lab` database. `auth.User` lives in `default` and foreign keys cannot cross databases, so these models store `user_id` and `username` the way Mycroft does.

| Model | What it holds |
|---|---|
| `Site` | key (`live` or `dev`), display name, base URL, the environment-variable prefix for its credentials, last sync time |
| `WPTag` | site, WordPress tag ID, name, slug, description, post count |
| `WPCategory` | the same fields for categories, plus the parent category. Added in Phase 1, so the posts table can show category names and filter by them. |
| `WPPost` | site, WordPress post ID, title, status, published and modified dates, link, categories and tags (as links to `WPCategory` and `WPTag`), raw content, plain text, content hash, enrichment status. The raw content is kept so the plain text can be rebuilt without another sync, for example when Phase 3 adds alt text. Enrichment status arrives with suggestions in Phase 3. |
| `TagMerge` | site, the tag to keep, the tags to fold into it, its final name, how the group was found (exact match, typo, model hint, manual, capitalization (no longer proposed), rename), status (to review, later, approved, not duplicates, applied, undone). A group of one tag is a rename. Tags are stored as WordPress IDs, so the record outlives the tags a merge deletes. |
| `CategoryConversion` | site, the category, the tag it becomes, the fallback category for posts left with none, status. Added in Phase 2. |
| `TagRule` | rule type (implies, alias, never, guidance), source tag or phrase, target tag, text, active flag, notes, and the merge batch that created it. Phase 2 creates only aliases. |
| `TagGroup`, `TagGroupMember` | a group such as "Districts", with its description and a maximum per post (empty for no limit). Each member has its own description and points at its tag by WordPress ID, or by name until the tag exists. `Capital District` points at the `Government District` tag until Phase 2 renames it. |
| `GroupGuess` | the model's guess of a place tag's district, for the bulk mapping, with its reason and status (to confirm, rule made, no district). Confirming one creates an Implies rule. Added in Phase 3. |
| `Suggestion` | post, whether it's the current one, status (suggested or error; the review status is on `Review`), model, prompt version, the hashes for stale checks (the post's content and tags, the rules, the prompt), prompt, raw output, the names it left out and why, error, time taken, who made it |
| `SuggestedTag` | suggestion, tag (or a new tag's name), kind (an addition, or a flag on an existing tag), source, reason, tag group, selected flag |
| `GoldenPost` | a post you tagged by hand: its tags when you marked it, the full set it should have, and any new tag names. It is a separate record rather than a flag on a suggestion, so the answer survives regenerating. Merges and their undos keep its tag IDs up to date. Added in Phase 3. |
| `Review` | one per post: status (to review, approved, skipped, applied, with the date applied), the tags to add, the suggestions turned down, the current tags to remove, the post's tags when decided, the suggestion reviewed, and a copy of what it offered (for Stats). Tags are `{"id", "name"}` entries, with `id` null for a new tag. Kept apart from `Suggestion` so regenerating keeps it; merges and their undos keep its tag IDs up to date. Added in Phase 4. |
| `NewTag` | one decision per proposed new tag name (normalized like duplicates): approved (with its final name), merged into an existing tag, or rejected. A row exists only once decided. Added in Phase 4. |
| `ChangeBatch`, `Change` | per batch: its kind (merge, rename, category, apply tags, restore, undo, write test), who, when, site, dry-run flag, status, and the batch it undoes, if any. Per change: its type (a post's tags and categories, tag create, tag rename, tag delete, category create, category delete), what it was meant to do, the state before and after, and when it was undone. A post's tags and categories change in one request, so they share one change. An Apply tags change also records the post's review and when it was decided, so a decision changed after planning is left alone; one post's change can be undone on its own. |

### URL layout

| Method | URL | Purpose |
|---|---|---|
| GET | `/dtraleigh/` | DTRaleigh AI Tools landing page |
| POST | `/dtraleigh/site/` | Switch between live and dev (remembered for the session) |
| GET | `/dtraleigh/tags/guide/` | The Guide: how the tool works, this site's progress, every page and command |
| GET | `/dtraleigh/tags/` | Posts table: sync, filter, generate suggestions |
| POST | `/dtraleigh/tags/reapply/` | The stale banner's "Re-apply rules" button: re-applies the rules to suggestions whose rules or tags changed |
| GET/POST | `/dtraleigh/tags/cleanup/` | Duplicate groups, merges and renames |
| GET/POST | `/dtraleigh/tags/new-tags/` | The New tags inbox: approve, rename, merge or reject each proposed name |
| GET | `/dtraleigh/tags/groups/` | Groups of posts still to review: same tags, or every post with a tag |
| GET/POST | `/dtraleigh/tags/groups/group/?same=…` or `?tag=…` | One group: decide each suggestion once; save, or save and approve all |
| GET | `/dtraleigh/tags/review/` | The keyboard review table |
| POST | `/dtraleigh/tags/review/<id>/` | Approve, skip or reopen one post (JSON in and out; returns the new row) |
| GET | `/dtraleigh/tags/review/<id>/row/` | One row, after regenerating |
| POST | `/dtraleigh/tags/review/reapply/` | Re-apply the rules to the ticked posts |
| GET | `/dtraleigh/tags/stats/` | How often you kept each source's and each Implies rule's suggestions |
| GET/POST | `/dtraleigh/tags/apply-tags/` (`?post=<id>` for one post) | Apply tags: what the approved posts would write; dry run, or apply all or the first N |
| GET/POST | `/dtraleigh/tags/rules/` | Rules editor |
| GET/POST | `/dtraleigh/tags/districts/` | Describe the districts; map place tags to districts in bulk |
| POST | `/dtraleigh/tags/districts/guess/` | One model call of district guesses (25 tags). The page calls it until none are left. |
| POST | `/dtraleigh/tags/sync/` | Sync posts and tags from WordPress |
| GET/POST | `/dtraleigh/tags/posts/<id>/` | One post: its suggestion with sources and reasons, the prompt and raw answer, re-apply rules, and the answer-key form |
| POST | `/dtraleigh/tags/posts/<id>/suggest/` | Create or regenerate suggestions for one post |
| GET/POST | `/dtraleigh/tags/apply/` | Dry-run preview, then confirm (for merges and enrichment) |
| GET | `/dtraleigh/tags/changes/` | Change log |
| GET | `/dtraleigh/tags/changes/<batch>/` | One batch: every change, before and after |
| POST | `/dtraleigh/tags/changes/<batch>/run/` | Run about 20 seconds of a batch. The page calls it until the batch is done. |
| POST | `/dtraleigh/tags/changes/<batch>/undo/` | Plan an undo of a batch (or, with `change`, of one post of it), as a new batch to check and then run |
| POST | `/dtraleigh/tags/changes/<batch>/stop/` | Stop an Apply tags or restore batch for good: what it hasn't sent is left out |
| GET/POST | `/dtraleigh/tags/draft/` | Pre-publish helper |

Every page requires login **and** staff status, because casa.leoandjen.com is reachable from the internet. Every request that changes something is a POST with a CSRF token.

**Navigation:** a new "DTRaleigh" dropdown in the navbar, built like the Mycroft one, with two items: "All tools" and "Tag Enrichment".

### Settings (`.env`)

```bash
# Credentials. Never stored in the database and never logged.
DTR_LIVE_WP_USER=casa-tagger
DTR_LIVE_WP_APP_PASSWORD=xxxxxxxxxxxxxxxxxxxxxxxx   # spaces optional; WordPress ignores them
DTR_DEV_WP_USER=casa-tagger
DTR_DEV_WP_APP_PASSWORD=xxxxxxxxxxxxxxxxxxxxxxxx

# Kill switch. Stays False until we call this done.
DTR_WP_WRITES_ENABLED=False

DTR_TAGGER_MODEL=llama3.1:8b     # defaults to OLLAMA_CHAT_MODEL
DTR_WP_TIMEOUT=20
```

- **Context size:** the tagger uses the same `num_ctx` as Mycroft (8192). Ollama reloads a model whenever the context size changes, so matching it avoids repeated reloads when both tools are in use.
- **Logging:** a new `dtraleigh` file handler writes to `/var/log/django/dtraleigh.log`. The Logs page lists every file handler, so this log appears there automatically.

---

## Phase 0: WordPress setup

**Goal:** casa can read drafts and edit and merge tags through a dedicated account that can do nothing else.

Do every step on **dev first**, then repeat it on live.

### 0.1 Check the WordPress version

Go to Dashboard → Updates. You need version 5.7 or later: application passwords arrived in 5.6, and the `modified_after` filter used for incremental sync arrived in 5.7. Your sites almost certainly already meet this.

### 0.2 Install the custom role plugin

The plugin is `ai_lab_dtraleigh/wordpress/mu-plugin/casa-tagger.php`. It is a must-use plugin, which WordPress always loads; it cannot be deactivated from the admin screens.

**To install it:** copy the file to `wp-content/mu-plugins/` using SFTP or your host's file manager, and create that folder if it doesn't exist. Nothing needs activating.

**What it does:** everything below applies only to accounts with the `casa_tagger` role; your own account is unaffected.

1. **Role:** adds the `casa_tagger` role with only the permissions in the table below.
2. **Application passwords only:** password sign-ins through `wp-login.php` and XML-RPC are refused, and the refusal happens before WordPress checks the password, so guessing it gets nowhere. The account works only through the REST API with an application password.
3. **REST API allowlist:**
   - Reads under `/wp/v2/` are allowed, and WordPress's normal permission checks still apply to them.
   - The only writes allowed are setting a post's tags and categories, and creating, renaming and deleting tags and categories.
   - Each allowed write accepts only its own fields. A post update that also sends `content`, `title` or `status` is refused, for example.
   - Everything else returns 403 `casa_tagger_forbidden`: comments, users, media, pages, the account's own profile, and creating more application passwords.
   - So a leaked password can change tags and nothing else.
4. **Post content protection** (found while writing the plugin):
   - When a request changes only a post's tags, WordPress still saves the post's whole content again.
   - For accounts without the `unfiltered_html` permission, WordPress also runs that content through its HTML filter (kses). Kses strips iframes, embed scripts and some inline styles, and re-encodes characters such as `&`.
   - Without protection, enriching about 1,400 posts could quietly damage every embedded map or video.
   - The allowlist means a tag update can never carry content, so the plugin turns kses off for exactly those requests, as it already is for your admin account. Granting `unfiltered_html` would have been the alternative, but a leaked password could then inject scripts into posts.
5. **Optional IP lock** (see 0.7).
6. **Status endpoint:** `GET /wp-json/casa-tagger/v1/status` reports the plugin version, the role's permissions and the IP lock. `dtr_wp_check` reads it.

**Permissions:**

| Permission | Why the tool needs it |
|---|---|
| `read` | Basic access |
| `edit_posts` | Assign tags (and categories) to posts, and read drafts through the API |
| `edit_others_posts`, `edit_published_posts` | The posts belong to your account and are mostly published |
| `edit_private_posts`, `read_private_posts` | Private posts, if there are any |
| `manage_categories` | Create, rename and delete tags and categories, which merges require |

The role cannot delete posts, publish posts, upload media, manage users, or change plugins and settings.

The role is rebuilt only when the plugin's version number changes, so changing the permissions or the allowlist later means editing the file and bumping that number. It appears twice: in the header and as `CASA_TAGGER_VERSION`.

### 0.3 Create the dedicated user

Go to Users → Add New User and fill in:

- **Username:** `casa-tagger`, or any name you like. It appears in logs, not on the site.
- **Email:** an address or alias you control.
- **Role:** casa Tagger.
- **Password:** long and random, kept in your password manager. The plugin refuses password sign-ins for this account, so you will never use it.

**Why not use your own admin account?** The application password is a long-lived credential stored on emo-server. With a separate account:

- a leaked password can only do what the role in 0.2 allows;
- you can revoke it without touching your own login;
- WordPress records which changes came from casa.

Editing tags does not change a post's author.

### 0.4 Turn on application passwords on live

Live does not offer application passwords right now. `https://dtraleigh.com/wp-json/` lists no authentication methods, while dev lists `application-passwords`. Dev has no Wordfence, so the likely causes, most likely first, are:

1. **Wordfence.** Go to Wordfence → Login Security → Settings and uncheck "Disable WordPress application passwords".
2. Another plugin or theme snippet that uses the `wp_is_application_passwords_available` filter.
3. WordPress does not detect that it is served over HTTPS. It only offers application passwords over HTTPS, and this detection can fail behind a proxy that handles TLS. The fix goes in `wp-config.php`: treat requests with `X-Forwarded-Proto: https` as HTTPS.

**To check:**

```bash
curl -s https://dtraleigh.com/wp-json/ | python3 -c "import json,sys; print(json.load(sys.stdin).get('authentication'))"
```

The output should show `{'application-passwords': {...}}`, as dev's does.

**Done on live on 2026-11-23:** Opalstack support confirmed that Wordfence was the cause. After unticking the setting, live's `/wp-json/` lists `application-passwords`.

### 0.5 Create the application password

1. Log in as your admin account.
2. Go to Users → casa-tagger → Edit → Application Passwords.
3. Name it `casa emo-server tag tool` and click Add.
4. Copy the password right away. WordPress shows it only once.

Make one password on dev and a separate one on live.

### 0.6 Store the passwords on emo-server

1. Add the variables from "Settings" above to `/home/leo/workspace/casa/.env`. That file is already gitignored.
2. Run `chmod 600 .env` so only your user can read it.

### 0.7 Optional hardening

- **Accept the password only from emo-server's IP.** This is only worth doing if your home IP address rarely changes.
  1. After casa's first successful request, look at the "Last IP" column in the user's Application Passwords table. It must show emo-server's public address. If it shows a proxy or CDN address, the lock can't work on that host, so skip it.
  2. Add `define( 'CASA_TAGGER_ALLOWED_IPS', '<that address>' );` to `wp-config.php`, above "That's all, stop editing!". Separate several addresses with commas.
  3. The plugin then refuses this account's application-password sign-ins from any other address. If your IP changes, update the line.
- **Wordfence:** if requests start getting 403 errors or rate limits, add emo-server's public IP under Firewall → Allowlisted IPs and look at Live Traffic.
- **Retiring the tool:** revoke the application password, then delete the user and the plugin file. The unused role stays in the database; `wp role delete casa_tagger` removes it.

### 0.8 Verify

Run `python manage.py dtr_wp_check --site dev`, then `--site live`. It never prints the password. It reads the expected plugin version and permissions from the plugin file in the repo, so it stays correct when the plugin changes. It:

- confirms the connection uses HTTPS with a valid certificate;
- signs in through `GET /wp/v2/users/me?context=edit` and prints the username and role;
- reads `/casa-tagger/v1/status`. It fails if the plugin is missing, if the site's copy is older than the repo's, or if the role's permissions differ from 0.2;
- reads published posts, drafts and private posts with `context=edit`, plus the tag and category lists;
- confirms the allowlist works by sending 13 requests it must refuse (expecting `casa_tagger_forbidden`) and 6 it must let through.
  - Every one aims at an ID that doesn't exist, so even a request that got through would change nothing.
  - They are sent only after the account is confirmed to have exactly the `casa_tagger` role.
- with `--sign-in-probes`, also checks that `wp-login.php` and XML-RPC refuse the account. These are off by default, because Wordfence may count each one as a failed sign-in.
- with `--write-test` (dev only, and only while `DTR_WP_WRITES_ENABLED=True`), runs a round trip:
  1. creates two temporary tags, `casa-test-a` and `casa-test-b`;
  2. adds `casa-test-a` to one post, preferably one with an embed or iframe;
  3. replaces it with `casa-test-b`, as a merge would;
  4. puts the original tags back, as undoing the merge would, and checks that the post's tags and raw content are back as they were, byte for byte;
  5. deletes both tags.

  If any step fails, the post's tags are restored and both tags are deleted anyway. Phase 1 sends these steps straight through the client. Once Phase 2 has merge and undo, the test switches to that code.

**Troubleshooting:**

- **401 `rest_not_logged_in` with what should be the correct password:** check these, in this order.
  1. **The password in `.env`.** This was the cause on 2026-11-23: the wrong password had been pasted into `.env`, and both sites signed in once it was fixed. Check that:
     - the `.env` username is the account's username;
     - the password is the one WordPress showed when you created it;
     - the password belongs to that site's `casa-tagger` account.
  2. **Application passwords turned off** (see 0.4).
  3. **The server removing the `Authorization` header.** Tools → Site Health → "Authorization header" tests this from the server's side. It passes on dev.
  - **A wrong password is not a reliable test.** In theory, a header that reaches WordPress gets `incorrect_password`. But on 2026-11-23, dev answered `rest_not_logged_in` even to a made-up username, while Site Health showed the header reaching PHP.
  - **Opalstack needs no server fix.**
    - Dev and live are both on `opal7.opalstack.com`.
    - Live is an Nginx/PHP-FPM app. Dev was made with the newer "WordPress" app type.
    - Both pass the header through, so neither needs a `.htaccess` change or a switch to Apache.
  - **On other hosts running Apache, the usual fix** goes in the site's root `.htaccess`, above `# BEGIN WordPress` so WordPress never overwrites it:

    ```apache
    # Pass the Authorization header to PHP (needed for application passwords).
    <IfModule mod_rewrite.c>
    RewriteEngine On
    RewriteRule .* - [E=HTTP_AUTHORIZATION:%{HTTP:Authorization}]
    </IfModule>
    ```

  - **If that line is already in the WordPress block,** try adding `CGIPassAuth On` instead.
  - **If there is no `.htaccess`** (nginx only), the host has to pass the header through.
- **401 `casa_tagger_ip_not_allowed`:** the IP lock is on and the request came from another address (see 0.7).
- **403 `casa_tagger_forbidden`:** the plugin's allowlist refused the request. The message names the route and any fields that aren't allowed. If casa really needs it, add a rule to `casa_tagger_write_rules()` and bump the version.
- **Any other 403:** the role is missing a permission, the plugin is not in `mu-plugins/`, or Wordfence is blocking the request.

---

## Phase 1: Section, connection and read-only sync

**Goal:** `/dtraleigh/` exists, and you can browse every post with its current tags. Nothing is written to WordPress, and the model is not used yet.

What ships:

- **The `ai_lab_dtraleigh` app:** migrations, the navbar dropdown, and the landing page. The page is generated from the list in `tools.py` (name, one-line description, link, status). It starts with one entry, Tag Enrichment, and future DTRaleigh tools get added to the same list.
- **The `Site` model and its admin page,** with `live` (https://dtraleigh.com) and `dev` (https://dev.dtraleigh.com). The database stores only each site's URL and the prefix of its environment variables. The credentials are read from `.env` at runtime.
- **The WordPress client** (`wordpress/client.py`), built on `requests`. It:
  - refuses `http://` URLs and verifies TLS certificates;
  - uses timeouts and an identifiable User-Agent (`casa-dtraleigh-tagger`);
  - spaces out its requests and retries with backoff on 429 and 5xx errors;
  - never logs the `Authorization` header or the password;
  - decodes HTML entities in tag and category names, because WordPress stores and returns `&` as `&amp;`;
  - **routes every write through one guard.** The write methods are `create_tag`, `rename_tag`, `delete_tag`, `set_post_tags`, `set_post_categories` and `delete_category`; the last two are used only if categories change. Each one checks `DTR_WP_WRITES_ENABLED` and a per-call `dry_run` flag. In dry-run they log what they would have sent and return a simulated result. No other code can write to WordPress.
- **Sync,** through `dtr_sync` or a "Sync now" button. It copies:
  - all tags;
  - all posts in every status (publish, draft, pending, future, private), fetched with `context=edit`;
  - for each post: title, status, dates, link, categories, tags, the raw content, the content as plain text, and a hash of the content.

  **A full sync** takes 25 requests: 17 pages of posts, 7 of tags and 1 of categories. It took 22–29 seconds per site.

  **Later syncs** fetch only new and changed posts. They took 12 seconds on live, with 25 small requests:
  1. They list every post's ID and modified date, which takes 17 small requests.
  2. They fetch only the posts whose dates differ from casa's copy.
  3. Posts missing from the list were deleted or trashed in WordPress. Before removing one, sync asks for it by ID. A post deleted while the list is being paged shifts the pages and can hide a different post, so a missing post isn't proof of deletion.

  This replaced the planned `modified_after` filter, which can't detect deletions. It also compares dates in WordPress's own time zone, which is easy to get wrong.

  Sync asks only for the fields it needs, for example `content.raw` rather than the whole `content`. That keeps WordPress from rendering every post's HTML.
- **The posts table,** read-only in this phase.
  - Columns: date, title (linking to the post and to its WordPress edit screen), categories, tags shown as chips, status.
  - Filters: status, category, year, has a given tag, untagged only, title search.
  - 50 posts per page.
- **A site switcher with two badges that are always visible:** **DEV / LIVE** and **DRY RUN / WRITES ON**.
- **The `dtr_wp_check` and `dtr_snapshot` commands.** `dtr_sync --verify` also compares casa's counts with WordPress's own: posts in each status, tags, categories, and published posts with no tags. WordPress has no "untagged" filter, so the last count asks it for published posts that have none of its tags.

**Done when:**

- `dtr_wp_check` passes on dev and live;
- a full sync completes on both sites;
- the "untagged only" filter on live shows the same number of untagged posts as WordPress does;
- the tests pass.

**Results on 2026-11-24** (run from Windows into a local SQLite copy):

- **`dtr_wp_check`:** 32 checks passed on each site, with the sign-in probes off.
- **Dev full sync:** 1,607 posts (1,605 published and 2 drafts), 631 tags and 17 categories. Every count matched WordPress, including 251 untagged published posts.
- **Live full sync:** 1,658 posts (1,655 published and 3 drafts), 637 tags and 17 categories. Every count matched, including **249 untagged published posts**. The posts table's "untagged only" filter shows the same 249.
- **Tests:** all 59 pass.

**On emo-server, the same day, against Postgres:** the same results.
- `dtr_wp_check` passed 32 checks on each site.
- Every count matched WordPress's after the full syncs, which took 27s on dev and 21s on live.
- The 59 tests passed.
- The site switcher works, and `dtraleigh.log` appears on the Logs page.

### Deploying Phase 1

1. In `/home/leo/workspace/casa/.env` on emo-server:
   - add the four `DTR_*` credential lines;
   - add `DTR_WP_WRITES_ENABLED=False`;
   - then run `chmod 600 .env` (step 0.6).
2. Run the usual deploy steps (see "Server deploy steps" under Testing). The migrations are in the repo, so `makemigrations` should report no changes. The second migration creates the `live` and `dev` sites.
3. Run `python manage.py dtr_wp_check --site dev` and `--site live`.
4. Run `python manage.py dtr_sync --site dev --verify` and `--site live --verify`. The first sync of each site takes about 30 seconds. After that, the "Sync now" button is enough.
5. Run the tests: `python manage.py test ai_lab_dtraleigh --keepdb`.
6. Open `/dtraleigh/` and try the site switcher, the filters and "Sync now".
7. Check that `dtraleigh.log` appears on the Logs page after a sync.

---

## Phase 2: Tag cleanup (before enrichment)

**Goal:** a clean tag list on live, with no duplicates and consistent names. This is also where the write path gets built and tested on small, low-risk changes, before enrichment touches more than a thousand posts.

### Finding duplicates

`/dtraleigh/tags/cleanup/` lists candidate groups. Each group says how it was found:

| How it was found | Example | Reliability |
|---|---|---|
| **Exact match** after ignoring case, punctuation, a leading "The", plurals and abbreviations (blvd, st, ave …) | `capital blvd` / `capital boulevard` | High. 13 groups on live: this plan's 12, plus two tags both named `St. Mary's Street`. |
| **Typo** (one or two letters apart, ignoring tags that differ in a number) | `Citrix` / `ctrix`, `Smokey Hollow` / `Smoky Hollow` | Medium. 6 groups on live: this plan's three, plus three false matches to dismiss (`R-Line` / `M-Line`, `Pizza` / `zpizza`, `Bicycles` / `B-cycle`). |
| **Model hint.** One pass in which the local model reads the full tag list, with each tag's post count, and proposes "these look like the same thing". Post titles were left out, because they don't fit in the 8K context alongside 637 tag names. Run it with "Also ask the model" or `dtr_find_duplicates --model`. | `RUS Bus` / `Raleigh Union Station Bus Facility`, `Dix Park` / `Dorothea Dix` | Low. Every one needs your judgment. Not yet tried against Ollama. |
| **Manual.** You pick any tags and merge them. | | — |

"Find candidates" also lists the two district renames and the ten categories to convert (until 2026-12-06 it also listed capitalization renames; see below). A group, rename or category is listed only once, so whatever you decide about it sticks.

Each group shows every tag with its post count, a few sample post titles, and how often the tags appear on the same posts. Tags that often appear together are probably related rather than duplicates.

### Deciding

For each group you can:

- **Merge:** choose the tag to keep (the one with the most posts is pre-selected) and edit its final name, for example `capital boulevard` → `Capital Boulevard`;
- **Not duplicates:** remembered, so the group doesn't come back;
- **Later.**

Separately, a **capitalization list** proposes title-case names for the 68 lowercase tags. You edit the names and approve them in bulk. A tag that is in an open duplicate group is left off the list, because the group's final name covers it, so live shows 60.

**Changed 2026-12-06:** the capitalization list is dropped. WordPress treats "hotels" and "Hotels" as the same tag (both addresses show the same posts), and the theme shows tag names in capitals, so only the tag archive's browser title shows the stored case. Find candidates no longer proposes capitalization renames, and a merge's final name starts as the kept tag's own name instead of a title-cased one, so a merge doesn't also rename it unless you type another name. Matching stays case-insensitive everywhere. "Rename another tag" can still change case if you want to.

A tag can be in only one approved group at a time. Approving a second group that shares a tag is refused.

**Renaming vs. merging:**

- **Renaming** changes a tag's name, and its slug to match (`capital-blvd` → `capital-boulevard`), so names and URLs stay consistent.
- **Merging** moves posts to the tag you keep and deletes the others.

Old tag URLs are not preserved: by your decision there are no redirects. The old address of a deleted or renamed tag simply stops working.

### How a merge is applied

Merges go through the same preview → confirm → log steps as every other write. For a group with tag `W` to keep and tags `L1…Ln` to fold in:

1. For each post that has any of the `L` tags:
   1. read its current tags from WordPress;
   2. write `final = (current − L tags) + W`;
   3. log the change.
2. For each `L` tag:
   1. ask WordPress whether any post still uses it, and move those posts too;
   2. log its name, slug, description and post list;
   3. delete it.
3. If `W`'s name changed, rename it.
4. Add an **Alias rule** (Phase 3): old name ⇒ `W`. A future post that mentions "capital blvd" then gets `Capital Boulevard`. Names that differ from the final name only in case get no alias. Rules that pointed at a deleted `L` tag are moved to `W`.

**Why the rename comes last** (the plan first had it first): the new name's slug often belongs to an `L` tag. For example, keeping `capital blvd` as `Capital Boulevard` needs the slug `capital-boulevard`, which is taken until `capital boulevard` is deleted.

**How a batch runs:**
- **One batch per item.** Each merge, rename or category conversion is its own batch, so each can be undone on its own.
- **Planned at the start.** The plan is made from casa's copy of the site just before the batch starts, so an earlier merge in the same run is already accounted for.
- **Short steps.** The web page runs a batch about 20 seconds at a time, because nginx stops a request after 60. A batch that stops on an error keeps its place: "Continue" retries from the change that failed. `dtr_apply` runs batches to the end without steps.
- **Casa's copy follows along.** It is updated as each change lands, so no sync is needed afterwards.
- **No double runs.** A lock keeps two windows from running the same batch.

**Undoing a merge** reverses each step, newest first:

- rename `W` back;
- recreate each `L` tag with the same name, slug and description (it gets a new WordPress ID);
- put the `L` tags back on the posts that had them;
- remove `W` from posts that didn't have it before;
- remove the alias rule.

**How undo works:**
- **It's a new batch.** It is worked out from what the original batch recorded, not from casa's copy of the site. It appears as its own batch to check before you run it, and it can be dry-run first.
- **It keeps later edits.** Like every change, it re-reads WordPress first, so tags added since the merge stay.
- **It removes only what the batch made.** Undoing a category conversion deletes the tag it created only if no post uses it any more, and never deletes a tag that existed before.

**Scale:** merges and renames touch a few hundred posts at most. Posts' modified dates will change, which you said is fine.

### Categories: keep 7, turn 10 into tags

You chose option B (see "Categories" under Decisions). It is carried out in this phase, before enrichment, because it changes which tags enrichment can draw on.

**Kept as categories:** New Construction, Featured, Pic of the Week, Planning DT Raleigh, Transit/Transportation, Downtown Culture, News. The sidebar Topics list shortens on its own.

**Turned into tags with the same names:**

| Category | Where a post goes if it has no category left |
|---|---|
| Restaurants, Retail, Events, Things To Do, Just For Fun, Photography, History, Vicissitudes of the Oak City | Downtown Culture |
| New Projects | New Construction |
| Data | Planning DT Raleigh |

A post moves to the mapped category only if it would otherwise have no category, because WordPress requires at least one. You can edit the mapping on the cleanup page before anything is applied.

Each conversion uses the same preview → confirm → log → undo path as a merge:

1. Add the tag to every post in the category. `Restaurants`, `Retail` and `Photography` tags already exist, so those posts join the existing tags. That also resolves those duplicates.
2. Remove the category from those posts, adding the mapped category to any post that would otherwise have none.
3. Delete the category once it is empty.

**Done when:**

- every exact-match group is merged or dismissed on live;
- the typo and model-hint groups have been reviewed;
- ~~the capitalization list is applied~~ (dropped on 2026-12-06);
- the 10 dormant categories are tags, and only the 7 kept categories remain;
- the district renames are done (`Government District` → `Capital District`, `Glenwood South` → `Glenwood South District`; see Phase 3);
- the change log shows every step, and undoing one merge on dev restored it completely.

**Results on 2026-11-24** (Windows, local SQLite copy, no writes):

- **Finding candidates** on live: 13 exact groups, 6 typo groups, 60 capitalization renames, 2 district renames, and the 10 categories to convert. On dev: 14 exact groups, 6 typo groups, the same 60 capitalization renames and 2 district renames, and the same 10 categories.
- **Dry runs against dev's real WordPress**, with the kill switch off:
  - a merge (`Mural` / `Murals`);
  - a capitalization rename (`survey` → `Survey`);
  - the `Government District` rename;
  - turning "Vicissitudes of the Oak City" into a tag: its one post with no other category falls back to Downtown Culture, and the two that also have Featured keep Featured.
- **Tests** run against a fake WordPress: merge, rename, category conversion and undo. Undo puts back every post's tags and categories, and the tags' names, slugs and descriptions. Changes made in WordPress meanwhile are kept, a dry run sends nothing, and a stopped batch resumes. All 98 pass.

### Deploying and running Phase 2

1. **Deploy** with the usual server steps (see Testing). There is one new migration, `0003`:
   1. `python manage.py makemigrations ai_lab_dtraleigh` (it should report no changes);
   2. `python manage.py migrate ai_lab_dtraleigh --database=ai_lab`;
   3. `python manage.py showmigrations ai_lab_dtraleigh --database=ai_lab` should show `[X] 0003_cleanup_and_change_log`.

   Passing tests don't prove this step was done: `--keepdb` applies new migrations to the test database by itself. The write test now refuses to start while a migration is missing.
2. **Run the tests:** `python manage.py test ai_lab_dtraleigh --keepdb`.
3. **Run the write test on dev** (needs your OK):
   1. set `DTR_WP_WRITES_ENABLED=True` in `.env`;
   2. run `python manage.py dtr_wp_check --site dev --write-test`. It now goes through the real merge and undo code, and both batches appear in dev's change log.
4. **Rollout stage 2, on dev with writes on** (needs your OK):
   1. on the Cleanup page, click "Find candidates";
   2. approve 3–5 merges and some renames;
   3. on the Apply page, dry-run them, then apply them;
   4. check the tag pages on dev.dtraleigh.com;
   5. undo one merge from its batch page, and check that the tag and its posts are back.
5. **Try one category conversion on dev,** since stages 2 and 3 above don't include one. Still with writes on:
   1. on the Cleanup page, approve the smallest conversion, "Vicissitudes of the Oak City";
   2. dry-run it, then apply it;
   3. check on dev that its posts have the new tag and still have a category, and that the category is gone;
   4. undo it, and check that the category and its posts are back.
6. **Set `DTR_WP_WRITES_ENABLED=False` again,** then `sudo systemctl restart gunicorn-casa` so the web app sees it.
7. **Rollout stage 3, live.** The Apply button only appears while writes are on, so:
   1. run `python manage.py dtr_snapshot --site live` first;
   2. set `DTR_WP_WRITES_ENABLED=True` and restart gunicorn-casa;
   3. sync live, then click "Find candidates" on live's Cleanup page;
   4. apply in small batches, dry-running each first, and spot-check the tag pages on dtraleigh.com;
   5. set `DTR_WP_WRITES_ENABLED=False` and restart gunicorn-casa when you stop for the day.

**Results on dev, 2026-11-24** (read back from dev's REST API afterwards):

- **Applied:**
  - `Acorn` → `The Acorn`;
  - `Char-Grill` → `Char Grill`;
  - `The Diner` → `Diner`;
  - `link apartment` → `Link Apartments`;
  - `Meetup` → `Meetups`;
  - `capital blvd` and `capital boulevard`, kept as `Capital Boulevard`. Post 3832 had both and now has one.
- **Applied and undone:** `Greenway` into `greenways`. `Greenway` came back with the same slug (`greenway`) and the same post (11792), under a new ID (721), as designed.
- **Dev now has:** 8 exact groups left (live has 13), and the same 6 typo groups. Dev's extra exact group, `R Line` / `R-Line`, exists only on dev.
- **Not yet run for real:** a category conversion and a capitalization-only rename.

---

## Phase 3: Rules and the suggestion engine

**Goal:** casa stores suggestions that you mostly agree with. Nothing is written to WordPress in this phase.

### Rules

Your district example involves two separate problems. Sometimes you already know a building's district; sometimes the model has to guess. So there are two kinds of rule, plus a few helpers:

| Rule type | Example | Applied by |
|---|---|---|
| **Implies** | `Charter Square` ⇒ `Fayetteville Street` (district) | Code. Fires every time. |
| **Alias** | "Raleigh Union Station" or "RUS" ⇒ `Union Station`. Merges in Phase 2 create these automatically. | Code. If the phrase appears in the post, the tag is suggested. |
| **Tag group** | "Districts": each member tag has a short description (boundaries, landmarks), with a limit per post | The model, as a best guess when no Implies rule applies |
| **Never suggest** | `video`, `blue`, or any tag named like a category | Code. These tags are filtered out. |
| **Guidance** | "Prefer `Transit` over `Bus`." "Tag restaurants by name, not by cuisine." | The model. The text goes into the prompt. |

### Districts

**The tag group.** The "Districts" group starts with DRA's six districts, as listed at downtownraleigh.org/districts.

- **Naming:** every district tag ends in "District", so a district never shares a name with a street, park or building.
- **Several per post:** a post can have any number of districts, since round-up posts often cover several.
- **Loose boundaries:** you said these don't need to be strict. Each district gets a starter description below, which you correct on the rules page.

| District tag | Starting point | Starter description (edit freely) |
|---|---|---|
| `Capital District` | Rename `Government District` (8 posts), which is the same area, in Phase 2 | State Capitol, Legislative Building, state government buildings and museums, Halifax Mall |
| `Fayetteville Street District` | New tag. `Fayetteville Street` (23) stays as the tag for the street itself. | Fayetteville Street between the Capitol and the Convention Center, City Plaza and the office towers along it |
| `Glenwood South District` | Rename `Glenwood South` (23) in Phase 2, since that tag already refers to the area | Glenwood Avenue north of Hillsborough Street toward Peace Street; bars, restaurants, apartments |
| `Moore Square District` | New tag. `Moore Square` (30) stays as the tag for the park. | The blocks around Moore Square park, City Market, GoRaleigh Station, Marbles |
| `Warehouse District` | Already exists (16). `Warehouse` (1 post) is a merge candidate. | West of downtown's core around Raleigh Union Station, The Dillon, CAM Raleigh, Citrix |
| `Seaboard + Person Street District` | New tag. `Seaboard Station` (21) and `Person Street` (4) stay as place tags. | North and east of downtown: Seaboard Station, the Person Street shops, Peace Street east |

**Rules for the place tags that stay.** These Implies rules are created right away:

- `Moore Square` ⇒ `Moore Square District`
- `Fayetteville Street` ⇒ `Fayetteville Street District`
- `Seaboard Station` ⇒ `Seaboard + Person Street District`
- `Person Street` ⇒ `Seaboard + Person Street District`

Any of them can be edited or removed.

New district tags are created in WordPress the first time an approved post uses one.

**How the district example works:**

1. A post mentions a building that has no Implies rule yet.
2. The model guesses a district from your descriptions and the post's text.
3. The guess is labeled **inferred** in the review table and is not pre-selected.
4. If you accept the guess, the page offers a one-click rule, for example "Always: `The Dillon` ⇒ `Warehouse District`".
5. From then on the rule applies, without the model, to every post that has that building's tag.

**Mapping place tags in bulk** (`/dtraleigh/tags/districts/`). Most district rules can be made before any post is reviewed:

1. The page lists every place or building tag: `Charter Square`, `301 Hillsborough`, `The Dillon`, `Union Station`, and so on.
2. For each tag, the model guesses a district from the tag's name and the titles of its posts.
3. You confirm or correct each guess, in bulk.
4. Each confirmed row becomes an Implies rule.

A few hundred rows take one sitting. After that, most district tags come from rules rather than guesses. For example, one `Union Station` ⇒ `Warehouse District` rule covers all 38 posts with that tag.

**Changing a rule does not require new suggestions.** "Re-apply rules" recalculates the rule-based tags in every suggestion within seconds. Each suggestion also records a hash of the rules it was made with, so older suggestions show as stale after a rule change.

### Pipeline (for each post)

1. **Text.** The title and body as plain text, plus image captions, alt text and file names. The image details matter for the 339 "Pic of the Week" posts, which are mostly photos. The text is shortened if needed to fit the model's context window.
2. **Tags found by code:**
   - alias matches;
   - existing tag names that appear in the text, matched as whole words (short or generic tag names are not matched automatically);
   - Implies rules, applied to the post's existing tags and to the matches above.
3. **The list of tags the model may choose from:**
   - tags used on 3 or more posts (about 200 tags after cleanup);
   - any tag mentioned in the text;
   - the members of each tag group, with their descriptions.

   This keeps the prompt well within 8K tokens. If quality later calls for it, an embedding-based shortlist using pgvector could replace this step.
4. **The model call** through Ollama, with a JSON schema (`format=`) and temperature 0. The model returns:
   - tags chosen from the list, each with a short reason;
   - proposed new tags, each with a reason. There is no fixed limit, because the new-tag inbox reviews them all;
   - group picks (such as a district), marked as inferred;
   - any existing tags on the post that look wrong, each with a reason. These are only flags.
5. **Post-processing in code:**
   - match each returned name to a tag ID, ignoring case and allowing aliases;
   - drop any name that was not on the list, so the model cannot invent tags that look like existing ones;
   - apply Implies rules again, this time to the model's picks;
   - remove blocklisted tags and tags the post already has;
   - enforce the per-post limits of each tag group.
6. **Storage.** The suggestion is saved with the prompt, the raw output, any flags on existing tags, and each suggested tag's source (rule, alias, mention, model, inferred or new) and reason.

**What is pre-selected in the review table:**

- **Pre-selected:** tags from rules, tags from aliases, and existing tags the model chose.
- **Not pre-selected:** inferred group picks and new tags.
- **Never acted on automatically:** flags on existing tags. A flagged tag is removed only if you click to remove it.

You can change these defaults for each source once the acceptance statistics show which sources are reliable.

### Running it

- **Overnight, in bulk:** for example, `python manage.py dtr_suggest --site live --status untouched` in tmux. All 1,655 posts might take 3–5 hours on the RTX 2070; we will measure it on dev. Overnight also keeps the run from competing with Mycroft for the GPU during the day. The command picks up where it stopped if interrupted, and `--limit` caps a run.
- **From the review page:** select some posts, a filter or a group, then click "Generate". The page sends one post at a time to the server and fills in each row as its result arrives. This is for regenerating after a rule change, or for small batches. Each post takes about 5–15 seconds; that is an estimate, and the first one after the model loads is slower.

Generating suggestions writes only to casa's own database, never to WordPress.

### Measuring quality

`dtr_eval` lets us choose a model and tune the prompt from evidence rather than guesswork:

1. Tag about 30 posts by hand in the review page and add them to the answer key.
2. Run any combination of model, prompt and rules against those posts.
3. The command reports precision, recall and how often new tags were proposed.

Any installed Ollama chat model can be tested; these are the same models Mycroft's model selector lists. Do this before the first overnight run on live, so the run uses the chosen model.

### As built (2026-11-24)

**Where suggestions come from.** Each source has a default that decides whether it starts selected. The defaults are `PRESELECT` in `tagging/suggest.py`, to be changed once `dtr_eval` and the Phase 4 acceptance figures show which sources to trust.

| Source | What it is | Starts selected |
|---|---|---|
| Rule | An Implies rule fired on the post's tags, or on a tag that starts selected. Chains are followed. | Yes |
| Alias | An alias phrase appears in the post | Yes |
| **Link** (new) | The post links to that tag's page in its own text: 158 live posts link to a tag they don't have, 275 links in all | Yes |
| Model | The model chose an existing tag from its list | Yes |
| Mention | The tag's name appears in the post, but the model didn't choose it | No |
| Inferred | The model chose a tag-group member, such as a district | No |
| New | The model proposed a tag that doesn't exist | No |

**What the pipeline reads.**
- The text includes alt text and image file names, alongside the captions that Phase 1 already kept. File names are cleaned: `ralcon_Oct_26_nc_education_campus-1024x683.jpg` becomes "nc education campus", and `chartersquare3.jpg` matches Charter Square.
- Mentions follow these rules:
  - names of two or more words match in any case;
  - one-word names need four or more letters, and must be capitalized mid-sentence, so "Parking is free" doesn't match `Parking`;
  - the longest name wins, so "Warehouse District" doesn't also match `Warehouse`;
  - "The Dillon" also matches plain "Dillon".

**The model's list.**
- It holds tags on 3 or more posts (223 on live), plus anything found in the post. Blocked tags, tags named like a category, and the post's own tags are left out.
- District members are listed separately, with their descriptions.
- Measured on 400 recent live posts:
  - a prompt is 7,100 characters at the median (about 1,800 tokens), 10,500 at the 90th percentile, and 18,600 at most (about 4,600 tokens), which fits the 8K context;
  - post text is cut at 12,000 characters.

**Checking the answer.**
- A name that isn't on the list is dropped and recorded, with the reason, under "Left out" on the post page.
- A "new" tag that already exists becomes that existing tag.
- A district chosen as an ordinary tag counts as Inferred.
- If the model call fails, the suggestion is saved with status Error, and with what code found.

**Stale and re-apply.**
- Each suggestion records:
  - the post's content hash and tags;
  - a hash of the rules code applies: aliases, Implies, Never, category names, and the groups' members and limits;
  - a hash of what else goes into every prompt: the guidance, the group descriptions and the prompt version.
- What fixes each kind of stale:
  - "post edited" and "prompt changed" need regenerating;
  - "rules changed" and "tags changed" need only "Re-apply rules", which re-runs the code steps on the stored answer.
- Re-applying after a rule change took 7.7 seconds for all 1,658 live posts, and 0.6 seconds when nothing had changed (Windows, SQLite).

**Districts.**
- "Set up the districts" (or `dtr_districts --setup`) creates:
  - the six districts with the starter descriptions above;
  - the four Implies rules where the place tag exists;
  - Never rules for `video` and `blue`.
- `Capital District` and `Glenwood South District` point at the `Government District` and `Glenwood South` tags until Phase 2 renames them on live, so no duplicate tag is ever created. The other three new districts are suggested as new tags, from their rules.
- The bulk mapping:
  - sends the model 25 tags per call, each with up to three post titles, most-used tags first;
  - leaves out tags that are already districts, already mapped, blocked, or named like a category;
  - turns each confirmed row into an Implies rule.

**Merges keep everything pointing at the right tag.** When a Phase 2 merge deletes a tag, Implies rules that start from it, district members and answer-key posts move to the kept tag. Undo moves them to the recreated tag's new ID.

This also fixes a Phase 2 bug. Undo used to point aliases back at the old ID, which no longer exists once the tag is recreated.

**Answer key and `dtr_eval`.**
- Mark a post on its page: tick the tags it should have and add any others. A name that isn't an existing tag counts as a new tag.
- `dtr_eval` runs each answer-key post as it was when you marked it, and saves nothing. It reports:
  - pre-selected precision and recall;
  - the same for all suggestions;
  - flags;
  - new tags proposed;
  - how often each source was right.
- It compares any mix of `--model`, `--prompt` and `--rules on|off|both`.

**Proposed target, for you to confirm or change:**
- at least **80% pre-selected precision**, meaning 4 of every 5 pre-selected tags are ones you keep;
- at least **50% pre-selected recall**;
- both on 30 answer-key posts.

Precision matters more, since it decides whether review is mostly pressing `a`.

**Speed.** The code steps take about 3 ms a post; the model call is the rest.

- **Measured on 2026-11-25:** the first `dtr_suggest --limit 20` on the server took 1.9 minutes for 20 posts, an average of 5.7 seconds each, with 0 errors. This was with the default model.
- That is at the fast end of the plan's 5–15 second estimate.
- At that rate, all 1,658 live posts take about 2.6 hours, so one overnight run covers the whole site with room to spare.
- A larger model or a longer prompt would change this, so measure again after picking a model with `dtr_eval`.

**Not built yet** (Phase 4): the fast review table with chip editing and keyboard shortcuts, group review, and the new-tag inbox. For now, suggestions are shown read-only on the posts table and the post page.

### Deploying and running Phase 3

Nothing in Phase 3 writes to WordPress, so writes can stay off throughout.

1. **Deploy** with the usual server steps (see Testing). There is one new migration, `0004`:
   1. `python manage.py makemigrations ai_lab_dtraleigh` (it should report no changes);
   2. `python manage.py migrate ai_lab_dtraleigh --database=ai_lab`;
   3. `python manage.py showmigrations ai_lab_dtraleigh --database=ai_lab` should show `[X] 0004_rules_and_suggestions`;
   4. `sudo systemctl restart gunicorn-casa`.
2. **Run the tests:** `python manage.py test ai_lab_dtraleigh --keepdb`.
3. **Choose the site.** Rules, districts and answer-key posts belong to one site. Phase 3 never writes to WordPress, so I suggest doing this work on **live**, where it's needed. Done on dev, it would have to be redone for live. Dev stays the place to test writes in Phase 5.
4. **Set up the districts:** on the Districts page, click "Set up the districts", then correct the six descriptions.
5. **First real model calls:**
   1. tick 3–5 posts on the posts page and click "Generate";
   2. open each post's page and read the prompt, the raw answer and anything "Left out".
6. **Measure:** `python manage.py dtr_suggest --site live --limit 20` prints seconds per post and the time left. Multiplied out, that gives the overnight estimate.
7. **Map place tags:** run `python manage.py dtr_districts --site live --guess` (about 25 calls), then confirm the guesses on the Districts page.
8. **Answer key:** tag about 30 varied posts by hand on their post pages. Include untagged old posts, Pic of the Week posts and round-ups.
9. **Evaluate:** run `python manage.py dtr_eval --site live --rules both`, and try `--model` for any other installed model. Agree the target, then adjust `PRESELECT`, the prompt or the rules until it's met.
10. **Overnight run:** `python manage.py dtr_suggest --site live` in tmux, when Mycroft is idle.

**Done when:**

- the districts are described;
- the place-tag mapping is done;
- the answer-key evaluation meets a target we agree on first, for example "most pre-selected tags are ones you keep";
- an overnight run on live has produced suggestions for every post.

### Phase 3 sign-off checklist

Kept up to date as results come in. Last updated 2026-11-25.

**Done**

- [x] Deployed `0004` and ran the tests. The one failure was the DRY RUN test, which is fixed below.
- [x] Set up the districts and wrote fuller descriptions for them.
- [x] First real model calls, from the posts page.
- [x] Measured speed: 20 posts in 1.9 minutes, 5.7 seconds each, 0 errors.
- [x] `dtr_districts --guess`: the guesses are made.
- [x] Decided not to add Guidance rules for now.

**To do, in order**

1. [x] **Deploy this session's fixes.** Done on 2026-11-26: 134 tests, all OK. Still check that the chips are readable.
   - The fixes: the tick-all box for renames, the DRY RUN test fix, page styles reaching the header (the white-on-white chips) and the chip key on the posts table.
   - Pull, then `sudo systemctl restart gunicorn-casa`, then `python manage.py test ai_lab_dtraleigh --keepdb`.
   - Expect 134 tests, all OK.
   - Check that suggested chips are readable on the Posts tab.
2. [x] **Full run on live** (2026-11-25).
   - 1,632 posts in 333.5 minutes, 12.3 seconds each, with 12 errors.
   - That's twice the 20-post test's speed per post. Likely causes: the longer district descriptions in every prompt, longer posts, or Mycroft using Ollama at the same time.
3. [x] **Retry the failed posts.** Done on 2026-11-26.
   - With the fix, all three succeeded.
   - 12389 and 7971 took about 75 seconds each, which fits the cap stopping a loop and the retry succeeding. 8925 succeeded on the first try in 4.4 seconds.
   - Every live post now has a suggestion, with 0 errors.
   - On the first retry, 9 of the 12 succeeded.
   - Three posts time out at the 900-second limit every time, while similar posts take 5–10 seconds: 12389 "Pic of the Week", 8925 "FNB Tower Video Rendering" and 7971 "Baseball in Downtown Sketch". This points to the model looping.
   - **Fix:** answers are now capped at 4,096 tokens (`MAX_ANSWER_TOKENS`). An answer that isn't valid JSON is retried once at temperature 0.3 with a repeat penalty, and if that also fails, its raw text is kept.
   - Deploy, run `dtr_suggest --site live --status error`.
   - Failed posts still keep the tags code found.
4. [x] **Regenerate what's stale.** Done on 2026-11-27: only 23 posts were stale (3.1 minutes, 0 errors), and "Stale" and "None" are now empty for published posts. The 23-post output was from an earlier run. On 2026-11-27 `--status stale` reported "Nothing to do", and `--reapply` then ran without problems.
5. [x] **Spot-check post pages.** Done on 2026-11-27: the suggestions are good enough to accept as they are.
   - Read the suggestions, the reasons and anything "Left out".
   - Note anything consistently wrong: a tag suggested everywhere, a district picked wrongly, junk new-tag names.
   - Each pattern becomes a Never, Alias or Implies rule.
6. [x] **Confirm the district guesses** on the Districts page. Done on 2026-11-26: re-guessed with `--redo` and all of them confirmed.
   - To guess again with the newer descriptions, run `dtr_districts --site live --guess --redo`.
   - It deletes the guesses still "To confirm" and makes them again. Confirmed guesses (now rules) and "No district" ones are kept.
   - Then run `dtr_suggest --site live --reapply`, which takes seconds and makes no model calls, so the district tags show up on every post.
7. [x] **Renamed "answer key" to "answer key"** on the pages, in the filter and in the command output (2026-11-26).
   - The code and database names (`GoldenPost`, `?golden=1`) are unchanged, so no migration was needed.
8. [x] **Build the answer key.** Done on 2026-11-27: about 30 posts tagged by hand.
   - Tag about 30 varied posts by hand on their post pages.
   - Include untagged old posts, Pic of the Week posts and round-ups.
9. [x] **Agree the target.** Signed off on 2026-11-27 at 79% pre-selected precision and 55% recall (the target was 80% and 50%).
   - Proposed: at least 80% of pre-selected tags are ones you keep, and at least 50% of your tags are pre-selected.
10. [x] **Evaluate:** `dtr_eval --site live --rules both`, plus `--model` for any other installed model worth trying.
    - First run on 2026-11-27: 33 posts, default model, 7.3 seconds a post.
    - With rules on: pre-selected precision 70% (target 80%) and recall 69% (target 50%). All suggestions: precision 48%, recall 92%.
    - With rules off: precision 69%, recall 46%. The rules add 23 points of recall at the same precision, so they stay on.
    - By source, with rules on:

      | Source | Suggested | Right |
      |---|---|---|
      | alias | 6 | 100% |
      | link | 10 | 80% |
      | model | 92 | 74% |
      | rule | 47 | 57% |
      | new | 29 | 45% |
      | mention | 88 | 24% |
      | inferred | 31 | 6% |

    - Flags: 1 right out of 12.
    - Precision is short mainly because of rule picks: 20 of the 47 were wrong, almost all districts.
    - `dtr_eval` now lists every Implies rule that fired, with how often it was right and wrong, so the bad ones can be found.
    - Decided on 2026-11-27: hide the model's own district picks (inferred) and its flags (`SHOW_INFERRED` and `SHOW_FLAGS` in `suggest.py`). Districts now come only from confirmed Implies rules.
      - The prompt still asks for both, so turning either back on needs only `--reapply`.
      - Apply it to stored suggestions with `dtr_suggest --site live --reapply`.
11. [x] **Tune until the target is met.**
    - Second run on 2026-11-27, with inferred picks and flags hidden: pre-selected precision 68%, recall 60%.
      - Recall moved 9 points between runs with no change to the prompt, so with 33 posts, differences of a few points are noise.
      - The model's plain tag list could still name a district. That is hidden now too.
    - Rule picks: 46 at 57% right. The losers are Implies rules from topic tags (Apartments, Hotels, Art, Public Art) and from West and Person Streets. Turning those off was the next step.
    - Third run on 2026-11-27, after you tuned the rules: pre-selected precision 75%, recall 58%. Rule picks: 32, 75% right.
      - Still misfiring: Beer and bars (topic tags). Proposed: turn them off.
      - Fayetteville Street → Fayetteville Street District is correct: the street lies entirely in that district. Its 2 wrong picks come from the model wrongly picking Fayetteville Street (posts 11538 and 12545 in the first run), which the rule then chains to the district.
    - Fourth run on 2026-11-27, after more rule tweaks: precision 77%, recall 56%. Rule picks: 30, 80% right.
    - Built on 2026-11-27: `HOLD_MODEL_IMPLIED` in `suggest.py`, off for now.
      - When it's on, a tag implied only through a model pick is still suggested but starts unselected ("held").
      - `dtr_eval --model-implies both` scores both settings on the same model answers, so run-to-run variation doesn't blur the difference.
    - Fifth run on 2026-11-27, `--model-implies both` on the same answers:
      - "selected": 77% precision, 56% recall (88 right, 26 wrong);
      - "held": 79% precision, 55% recall (87 right, 23 wrong).
      - "Held" won, so `HOLD_MODEL_IMPLIED` is now True. Apply it with `dtr_suggest --site live --reapply`.
      - Still to judge: Platform, The Acorn and City Market.
      - About 21 of the 31 wrong pre-selected picks come from the model itself.
    - Signed off on 2026-11-27 at 79% pre-selected precision and 55% recall, against the 80% and 50% target. Guidance rules were left for later.
    - Even with every wrong rule pick gone, precision would be about 79%, because the model's own wrong picks (about 23) set a floor. 80% would also need a better model or Guidance rules, and Guidance rules mean a full regenerate.
    - Rule changes only need `--reapply`.
    - A model or prompt change needs a full regenerate overnight: `--status stale`, or `--status all --model …`.
12. [x] **Final check.**
    - `--reapply` updated 1,655 suggestions. After that, `--status stale` still listed every post: the prompt had changed during the rule tweaks.
    - A full regenerate was started on 2026-11-27 (`dtr_suggest --site live --status stale`, about 3 hours). Once it ends, retry any errors with `--status error`.
13. [x] **Commit** (you), done at sign-off on 2026-11-27.

**Phase 3 signed off on 2026-11-27.**

**Not blocking Phase 3**

- **Live tag cleanup** (Phase 2, rollout stage 3): done on 2026-11-27. Every group was decided, with 0 left to review, and all approved merges and renames were applied to live. `--reapply` was run afterwards.
- **A real category conversion.** None has run anywhere yet.

---

## Phase 4: Review workflow

**Goal:** you can review hundreds of posts in one sitting and still check each change.

### Enrichment status

| Status | Meaning |
|---|---|
| Not started | No suggestion yet |
| Suggested | Waiting for review |
| Approved | Reviewed and queued to be written to WordPress |
| Applied | Written to WordPress (the date is shown) |
| Skipped | Reviewed; no changes wanted |
| Stale | The post was edited in WordPress, or the rules changed, after the suggestion was made |
| Error | The suggestion failed; the error message is shown |

### Posts table

The columns are: select box, date, title, categories, existing tags, proposed tags, status and actions.

- **Proposed tags** appear as chips. Click a chip to select or deselect it, or click × to remove it. The chip's color shows where the suggestion came from, and hovering shows the model's reason. New tags are outlined and carry a "new" badge.
- **Existing tags** can be removed, but only when you click to remove one. If the model thinks an existing tag doesn't fit, that chip shows a warning, and hovering shows the model's reason. Nothing is removed unless you click.
- **To add a tag,** type in the add-tag box; it autocompletes from the full tag list. A name that does not exist yet becomes a pending new tag.
- **Row actions:** Approve, Skip, Regenerate, Open in WordPress.
- **Bulk actions** for selected rows: Approve as shown, Skip, Regenerate, Re-apply rules.
- **Keyboard shortcuts:**

  | Key | Action |
  |---|---|
  | `j` / `k` | next / previous post |
  | `1`–`9` | select or deselect a chip |
  | `a` | approve, then move to the next post |
  | `s` | skip |
  | `r` | regenerate |
  | `/` | jump to the add-tag box |

### Ways to go faster

1. **Untagged posts first.** These are the 249 posts with no tags.
2. **Group review.** Posts are grouped by identical tag set, or by "every post with tag X". The largest identical groups are Union Station (24), Restaurants (23) and Charter Square (19).
   - Each group shows how many of its posts received each suggestion, for example "Warehouse District 24/24 (rule)", "Transit 18/24", "Bus Rapid Transit 3/24".
   - For each suggestion you can accept it for the whole group, accept it only on the posts it was suggested for, or reject it for all of them. Then you look only at the exceptions.
   - This covers your "same subject, different date" case: one decision handles dozens of posts.
3. **New-tag inbox.** Proposed new tags are collected across all posts, for example "Food Hall: proposed for 9 posts".
   - You approve, rename, merge into an existing tag or reject each one once, and the decision applies to every post where it was proposed.
   - This also stops one-off tags from piling up; 329 tags are already used on only one post.
4. **Rules first.** The district mapping from Phase 3 covers hundreds of posts without any model calls.
5. **Pre-selection by source.** For most posts, reviewing means glancing at the row and pressing `a`.
6. **Acceptance statistics.** For each source and each rule, the tool shows how often you kept its suggestions, so you can see which sources to trust.

**Done when** you can do all of the following, still without writing to WordPress:

- work through a page of 50 posts with the keyboard;
- review a group as one unit;
- approve new tags from the inbox.

### As built (2026-11-27)

Nothing in Phase 4 writes to WordPress. The pages are new tabs, in the order I suggest using them:

| Tab | What you do there |
|---|---|
| 7 New tags | Every proposed name that isn't a tag yet, from the model or typed by you, most-proposed first. Names that differ only in capitals, plurals or a leading "The" share one decision. Approve with the name in the box: edit it to rename, or type an existing tag's name to merge into it. Reject keeps it off every post. Tick several to approve or reject them together. New tags that a rule or district plans are listed apart and need no decision. |
| 8 Groups | Posts still to review with exactly the same tags (the untagged posts are one group), or every post with a given tag. A group's page lists each suggestion with how many posts it was suggested for, starts selected on, and would be added to now. For each: leave as is, add where suggested, add to every post, or reject for all. "Save choices", or "Save and approve all". |
| 9 Review | The plan's posts table, as its own tab: posts still to review, fewest tags first, 50 a page. Chips toggle on click or with 1–9; current tags can be marked for removal; the add-tag box autocompletes. Keys: j/k, 1–9, a, s, r, /. Row actions: approve, skip, regenerate, reopen, open in WordPress. Bulk: approve as shown, skip, regenerate, re-apply rules. |
| Stats | From every approved and skipped post: how often you kept each source's suggestions (split by whether they started selected) and each Implies rule's. |

**How a decision works** (the rules are in `tagging/review.py`):

- Approving saves the row as it shows. A pre-selected tag you turned off is saved as turned down. A tag that simply stayed unselected isn't, so approving it later in New tags still reaches the post.
- What ends up on a post, by the first rule that applies: a new tag rejected in New tags, never; a skipped post, nothing; your own choice for the post or its group; a new tag approved or merged in New tags; for an approved post, nothing else; otherwise, as it started.
- Regenerating or re-applying replaces a suggestion but not your decisions. A suggestion that arrives after you approved isn't added; the Review page counts it as "new since you approved" and can filter for those posts.
- A group's choices reach only posts still to review, so a group never changes a post you approved.
- Merges in the cleanup (and their undos) move review decisions and inbox merges to the kept tag, as they already did for rules and the answer key.

**Different from the plan above:**

- The review table is its own **Review** tab (step 9), not the Posts table. Posts stays the place to sync, browse and generate, and shows an "approved" or "skipped" badge.
- **Approve with nothing selected is not Skip.** An approved post can still get a new tag approved later in New tags; a skipped post is left alone for good.
- **Only posts still to review are grouped**, so groups shrink as you go.
- **Stale** is a badge on the row rather than a status: a stale post can still be approved, and its decisions survive regenerating.
- The 50-post page, the group and the inbox each work without the model; only "Regenerate" calls it.

**Checked locally** on the scratch copy of live (1,655 fake suggestions):

- Every page renders in 170–550 ms. The largest is the untagged group of 249 posts, at 550 ms and 560 KB.
- The Review page's script was run in jsdom against a fake server: 28 checks of the keys, clicks, typed tags, approve-and-next, skip, regenerate and bulk approve, all passing.
- The Guide's six Mermaid diagrams parse.

### Deploying Phase 4

1. **Deploy** with the usual server steps. There is one new migration, `0005_review_and_new_tags`:
   1. `python manage.py makemigrations ai_lab_dtraleigh` (it should report no changes);
   2. `python manage.py migrate ai_lab_dtraleigh --database=ai_lab`;
   3. `python manage.py showmigrations ai_lab_dtraleigh --database=ai_lab` should show `[X] 0005_review_and_new_tags`;
   4. `sudo systemctl restart gunicorn-casa`.
2. **Run the tests:** `python manage.py test ai_lab_dtraleigh --keepdb`. Expect 173 tests, all OK.
3. Writes can stay off throughout.

### Phase 4 sign-off checklist

1. [ ] **Deploy and run the tests** (above).
2. [ ] **Look at the pages.** No browser was available while building, so check the new tabs, the chips, the highlighted row and a narrow window.
3. [ ] **New tags:** decide the names proposed for two or more posts; reject the one-offs you don't want.
4. [ ] **Groups:** review one large group as a unit, for example Union Station, and approve it.
5. [ ] **Review:** work through one page of 50 posts with the keyboard. Note anything slow or awkward.
6. [ ] **Stats:** after a few hundred posts, check which sources and rules you keep. Decide whether `PRESELECT` or any rule should change (then `--reapply`).
7. [ ] **Commit** (you).

---

## Phase 5: Apply enrichment to WordPress

**Goal:** approved tags reach WordPress safely and can be reversed. The write path, change log and undo already exist from Phase 2. This phase adds the per-post enrichment flow on top of them.

### How applying works

1. **Preview.** "Apply approved" (or `dtr_apply`) shows, for each post, the tags to add, the tags to remove and any new tags to create. This preview is the dry run, and it always comes first.
2. **Confirm.** If `DTR_WP_WRITES_ENABLED` is False, the confirm button is replaced by a "dry run only" notice and nothing is sent.
3. **Write.** For each post, in order:
   1. Create any new tags first. If WordPress reports that a tag already exists, use the existing one.
   2. Read the post's current tags from WordPress again.
   3. Combine the changes: `final = (current tags + tags to add) − tags to remove`. Tags someone added in WordPress since the last sync are kept, so nothing is overwritten. The re-read matters because the REST API replaces a post's entire tag list on every update.
   4. If nothing changes, skip the post. Otherwise, send the update and check that WordPress's response matches.
   5. Log the change.

   Writes go out at about one per second.
4. **Record.** Each run is saved as a batch in the change log: the state before and after for each post, the tags created, who ran it, when, on which site, and whether it was a dry run.

### Undo

You can undo a single post or a whole batch. Undo removes the tags that were added and restores the ones that were removed. It works from the post's current tags using the same combining step, and it also goes through preview and confirm. It can optionally delete tags the batch created if no post uses them any more.

As a backup to the change log, `dtr_snapshot` exports every post's tag list (and the tag list itself) to JSON. Take one before Phase 2's first write to live, and another before this phase's. `dtr_apply --restore <file>` can put every post back as it was; it too runs as a dry run unless you pass `--commit`.

### Things to know

- **Modified dates change.** Updating a post through the REST API sets its "last modified" date to now, even if only its tags changed. You said this is fine, so no workaround is planned.
- **Posts open in the WordPress editor.** If a post is open in the block editor while casa changes its tags, reload the editor before you save there again. Otherwise the editor could save its old tag list back.
- **New tags create new pages.** Each new tag gets its own `/tag/<slug>/` archive page, which is one more reason new tags go through the inbox.

**Done when** the live rollout in the Testing section is under way without surprises.

### As built (2026-12-06)

A new tab, **10 Apply tags**, after Review. The Change log (step 4) holds its batches next to the cleanup's.

| Part | What it does |
|---|---|
| The page | Three figures: posts **ready to write** (tags to add and remove, new tags to create), posts **waiting for New tags** (a selected new tag is undecided) and posts **approved with nothing to write**. Then "How many posts" (empty for all), **Dry run** and **Apply** (only with writes on, and it asks first), and a preview of the first 200 posts. On live it shows the newest snapshot, or warns that there's none. `?post=<id>` limits it to one post; a post's page links there with "Apply this post". |
| Order | Fewest tags first, then the order you approved them, so untagged posts go first. |
| A run | One batch: new tags first, once each (an existing tag of the same name is used), then each post: its tags are read again, then `(current − removed) + added`. The client now sends at most one write a second. |
| As each post lands | Its review becomes **applied**, with the date. Its suggestion is re-applied to its new tags (no model call), so applying doesn't leave hundreds of suggestions stale. |
| Safety | A post whose decision changed after the batch was planned (reopened, skipped or approved again) is left alone, with a note. An applied post can't be skipped; it's undone instead. |
| Undo | **Undo this post** on its batch's page or its own page, or undo the whole batch (or "the rest"), which can also delete the new tags it created once no post uses them. Undoing puts the review back to **approved**. |
| Stopping | **Stop: don't send the rest** finishes a batch part-way; the posts it didn't reach stay approved. Without it, a half-run batch's posts aren't offered again until it's finished or undone. |
| `dtr_approve` (added 2026-12-11) | Approves every post still to review at once, like "Save and approve all" on every Groups page. As shown by default; `--where-suggested` also adds every suggestion nobody decided (mentions, held model picks, new tags). Counts per source unless `--commit`. Your own decisions and New tags rejections stay; posts whose suggestion failed are left alone. |
| `dtr_apply` | `--enrich [--limit N]`, `--undo N --post WP_ID`, and `--restore FILE [--post WP_ID]`, all dry runs unless `--commit`. A restore sets each post's tags back to the snapshot's (tags only); a tag deleted since is found by its slug, and one that can't be found is listed and left out. |

**Decisions made while building** (none changes what was planned for the site):

- **All or nothing per post.** A post waits while one of its selected new tags is undecided in New tags, rather than being written in two parts.
- **"Approved with nothing to write" stays approved,** so a new tag you approve later in New tags still reaches it, as Phase 4 promised.
- **An applied post is closed to later New tags decisions.** They show as "new since you approved", like later suggestions. Applying records what New tags added on the post as your own choice, so the Stats page still counts it.
- **A new name that a tag now has is that tag.** Once Apply tags creates "Food Hall" (or a tag a rule or district planned), other posts' suggestions treat it as an existing tag with nothing to decide. Creating a planned tag changes the rules, so the banner then offers "Re-apply rules" (seconds).

**Checked locally:**

- 205 tests pass (194 app, 11 core), including 21 new ones against the fake WordPress: writing, tags added in WordPress meanwhile, new and planned tags, dry runs, a decision changed after planning, undoing one post then the rest, keeping or deleting created tags, stopping part-way, the pages, and the command with `--restore`.
- On a scratch database shaped like live (1,655 posts, 637 tags, 1,100 approved): the Apply tags page renders in 0.8 s (206 KB), and the other pages in 0.1–0.2 s.
- The Guide's seven Mermaid diagrams parse.
- Not checked: how the pages look (no browser), and anything against a real WordPress.

### Deploying Phase 5

1. **Deploy** with the usual server steps. There are two new migrations: `0006_apply_tags` only changes choices and help text, and `0007_drop_capitalization_proposals` is written by hand (makemigrations won't recreate it, so it has to arrive with the pull). It deletes the capitalization proposals still to review or put off for later:
   1. `python manage.py makemigrations ai_lab_dtraleigh` (it should report no changes);
   2. `python manage.py migrate ai_lab_dtraleigh --database=ai_lab`;
   3. `python manage.py showmigrations ai_lab_dtraleigh --database=ai_lab` should show `[X] 0006_apply_tags` and `[X] 0007_drop_capitalization_proposals`;
   4. `sudo systemctl restart gunicorn-casa`.
2. **Run the tests:** `python manage.py test ai_lab_dtraleigh --keepdb`. Expect 207 tests, all OK (200 before Recent Sync was added).
3. Writes stay off until the dev stage below.

### Phase 5 sign-off checklist

These follow rollout stages 4, 6 and 7 in the Testing section. Every step that writes needs your OK, as before.

1. [ ] **Deploy and run the tests** (above).
2. [ ] **Look at the pages:** Apply tags, a batch page with "Undo this post", and a post's Review card.
3. [ ] **Dev, writes on:** approve 10–20 posts on dev, dry-run them on Apply tags, apply them, and check them on dev.dtraleigh.com. Undo one post from its page, apply it again, then undo the batch. Turn writes off and restart gunicorn-casa.
4. [ ] **Live pilot:** `python manage.py dtr_snapshot --site live`; turn writes on; on Apply tags, "How many posts" 10, dry run, then apply. Check the 10 posts on dtraleigh.com and their tag pages. Undo one post and apply it again.
5. [ ] **Live rollout:** the rest in a few runs, untagged posts first (they come first anyway), then the big groups, then everything else. Take a snapshot before each day's runs. Turn writes off when you stop.
6. [ ] **Commit** (you).

---

## Phase 6: Pre-publish helper (drafts)

**Deferred on 2026-12-11** (your decision): the Tag Enrichment flow already works for unpublished posts, so this waits for a future round.

**Goal:** get tag suggestions for a post before it is published.

- `/dtraleigh/tags/draft/` lists draft, pending and scheduled posts. Sync already fetches these with `context=edit`.
- When you pick a post, casa fetches its latest saved content, or its most recent autosave if that is newer. The post then goes through the same suggestion pipeline, review and Apply step as everything else, and is logged the same way.
- **The workflow:**
  1. Write the post in WordPress and click Save draft.
  2. In casa, click "Suggest".
  3. Review the tags and click Apply.
  4. Reload the WordPress editor.
  5. Publish.
- **A "paste text" box** gives suggestions for content that is not in WordPress yet. These cannot be applied, since there is no post to apply them to.

**Possible later addition:** a button inside the WordPress editor itself, as a small sidebar plugin for the block editor that calls casa. It would be smoother, but it needs a WordPress plugin, cross-site requests (CORS) and a way for WordPress to sign in to casa. It can wait until the casa page has proven useful.

---

## Later and optional

- **Embedding-based shortlist** (pgvector), if the list of candidate tags grows too long for the prompt.
- **Image descriptions** from a local vision model, for photo-heavy posts.
- **Scheduled incremental sync.**
- **A periodic duplicates check,** so new near-duplicate tags are caught as they appear.
- **More tools** on the DTRaleigh AI Tools landing page, for example the blog-post drafting project in `ai-lab-plan.md`.

---

## Testing

### Unit tests (no network, no GPU)

The tests replace WordPress and Ollama with mocks. Every `TestCase` declares `databases = {'default', 'ai_lab'}`.

| Test class | What it checks |
|---|---|
| `WordPressClientTests` | HTTPS-only; the auth header is sent; the password is never logged; the kill switch and dry-run block every write method; retries and backoff; handling of WordPress's "tag already exists" error (`term_exists`) |
| `SyncTests` | paging; incremental sync; posts deleted in WordPress; recent sync (only recently modified posts, new tags they use, falls back to a full first sync; `dtr_sync --recent`) |
| `DuplicateFinderTests` | normalization (case, punctuation, "The", plurals, abbreviations); street-number differences are not flagged; dismissed groups stay dismissed |
| `MergeTests` | the merge plan (rename, move posts, delete, alias); changes made in WordPress meanwhile are kept; undo restores the tags, slugs and post assignments; turning a category into a tag leaves every post with at least one category |
| `RuleEngineTests` | aliases; Implies rules, including chains; blocklist; group limits; rules hash and stale detection |
| `SuggestionPipelineTests` | building the candidate list; dropping invented tags; not re-suggesting tags the post already has; assigning sources |
| `ApplyTests` | the combining step keeps changes made in WordPress; posts with no change are skipped; undo restores the original tags; a dry run sends nothing |
| `ApproveAllTests` | `dtr_approve`: a dry run saves nothing; as shown vs. where suggested; your decisions and New tags rejections stay; failed and finished posts are left alone |
| `ApplyTagsTests`, `ApplyTagsPageTests`, `ApplyTagsCommandTests` (Phase 5) | which approved posts are ready; writing them; new and planned tags; a changed decision is left alone; undoing one post, then the rest; stopping part-way; the pages; `dtr_apply --enrich`, `--undo --post` and `--restore` |
| `ViewTests` | login and staff status required; writes accepted only by POST |

Run one class at a time, with `--keepdb`:

```
"C:\Users\leo\miniconda3.12\envs\casa_env\python.exe" manage.py test ai_lab_dtraleigh.tests.MergeTests --keepdb
```

The custom role plugin is tested by hand on dev with `dtr_wp_check`:

- the permissions it grants work;
- the permissions it withholds are refused;
- password sign-in at `wp-login.php` is refused for the account;
- a tag-only update leaves the post's raw content unchanged.

### Rollout in stages

| Stage | Site | Writes | What happens |
|---|---|---|---|
| 1 | dev | off | install the plugin; `dtr_wp_check`; full sync; review the duplicate groups |
| 2 | dev | **on** | `dtr_wp_check --write-test`; apply 3–5 merges and some renames; check the tag pages on dev; undo one merge and confirm the tag and its posts are back |
| 3 | live | off → **on** | install the plugin; `dtr_wp_check`; `dtr_snapshot`; merges, renames and the categories decision, in small batches; spot-check tag pages |
| 4 | dev | off → **on** | describe the districts; map place tags; answer key and `dtr_eval`; generate suggestions for about 50 posts; apply 10–20; check; undo the batch |
| 5 | live | off | overnight `dtr_suggest`; review the untagged posts and a few large groups |
| 6 | live | **on** | `dtr_snapshot`; a 10-post pilot; check on the site; undo one post; re-apply it |
| 7 | live | on | roll out one queue at a time: untagged posts, then the large groups, then everything else |

"Done" means stage 7 is under way without surprises. At that point `DTR_WP_WRITES_ENABLED=True` becomes the normal setting, and the dry-run preview stays as the first step of every apply.

### Server deploy steps (for each phase that changes models)

```bash
cd /home/leo/workspace/casa && source .venv/bin/activate
git pull
pip install -r requirements.txt                 # only if requirements changed
python manage.py makemigrations ai_lab_dtraleigh
python manage.py migrate ai_lab_dtraleigh --database=ai_lab
python manage.py collectstatic --noinput        # only if static files changed
sudo systemctl restart gunicorn-casa
```

Phase 1 also adds `ai_lab_dtraleigh` to `INSTALLED_APPS` and adds the variables to `.env`.

**nginx:** a single post's suggestion request normally finishes well within nginx's default 60-second timeout. If loading a model from cold ever pushes a request past that, give these URLs their own `location` block with a longer timeout, as `/mycroft/send/` already has.

---

## Decisions

### Made

| Question | Decision |
|---|---|
| Modified dates changing on tag edits | Fine. No workaround. |
| Generating suggestions overnight | Yes. Nothing is written to WordPress without approval. |
| Merging duplicates | Before enrichment, as Phase 2 |
| Redirects for merged or renamed tags | Not needed. Old tag URLs may stop working. |
| Districts | DRA's six districts, with loose boundaries. Tag names end in "District". `Government District` becomes `Capital District`. |
| Districts per post | No limit |
| WordPress account | Custom `casa_tagger` role, installed as a must-use plugin |
| Sites | dtraleigh.com only, plus dev for testing |
| Categories | Option B: keep 7, turn 10 into tags. Posts left without a category move to the closest kept one (see Phase 2). |
| `Glenwood South` tag | Renamed to `Glenwood South District` |
| New tags from the model | Allowed with no limit. Always flagged, never pre-selected, and approved through the inbox. |
| Removing existing tags | The model may flag tags that look wrong, with a reason. Nothing is removed unless you click. |
| Live application passwords | You will turn them on in Wordfence (step 0.4) |
| Model | Local Ollama, chosen with `dtr_eval` |
| Drafts | A casa page first; a button inside the WordPress editor maybe later |

### Categories (decided: B)

The question was whether you still need categories once posts are well tagged. You chose B. The analysis is kept here for reference.

**What categories do on the site today:**

- **WordPress requires them.** Every post must have at least one category, so they can't be removed completely. "No categories" really means one catch-all category.
- **The theme shows them in three places:**
  - the sidebar "Topics" list, which shows all 17 categories;
  - the category label on each post in the homepage list;
  - most likely, the featured-posts widget, which appears to be driven by the `Featured` category. Check this under Appearance → Widgets.
- **Post URLs don't include the category** (`/2026/11/post-name/`), so changing categories never changes a post's link.
- **They mix two jobs.** Some say what kind of post it is (`Pic of the Week`, `News`, `Featured`); others say what it's about (`Restaurants`, `Retail`, `Transit/Transportation`). After enrichment, tags will cover "what it's about" in much more detail.
- **Most categories are barely used now:**

| Category | All posts | Since 2021 |
|---|---|---|
| New Construction | 649 | 181 |
| Featured | 101 | 63 |
| Pic of the Week | 339 | 63 |
| Planning DT Raleigh | 159 | 30 |
| Transit/Transportation | 187 | 27 |
| Downtown Culture | 59 | 19 |
| News | 134 | 18 |
| History | 29 | 8 |
| Restaurants | 152 | 8 |
| Just For Fun | 49 | 6 |
| Retail | 40 | 5 |
| Data | 16 | 5 |
| Events | 84 | 2 |
| Things To Do | 26 | 1 |
| New Projects | 28 | 1 |
| Vicissitudes of the Oak City | 3 | 1 |
| Photography | 44 | 0 |

**Options:**

| Option | What it means | Effort |
|---|---|---|
| **A. Keep them as they are** | The tool manages tags only. The three tags named like categories (`Restaurants`, `Retail`, `Photography`) are removed, since the categories cover them. | Almost none |
| **B. Keep the sections you still use (recommended)** | Keep the 7 categories you've used regularly since 2021, from `New Construction` to `News` in the table. Turn the other 10 into tags with the same names. Posts left with no category move to the closest kept category. The Topics list shortens on its own, with no theme change. | One cleanup batch |
| **C. Retire categories** | One catch-all category, and tags handle all navigation. The Topics list and the featured widget need replacing, for example with a hand-picked tag list and sticky posts. | The most work, mostly in the theme |

**Why B:** categories still do one thing tags don't. They are a short, fixed list of sections for the sidebar, and they drive the featured posts. What you don't need is two overlapping subject lists to keep in step. B keeps the sections you actually post in. It turns the dormant subject categories into tags, where enrichment keeps them consistent. It also settles the `Restaurants`, `Retail` and `Photography` duplicates.

### Still open

None. The plan is ready for Phase 0.
