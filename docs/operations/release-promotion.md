# Client release promotion

All platform builds and signature checks still run in their own jobs. Only
`promote-release` moves the public client release: it is queued in the repository's
`agent-nexus-production-release-promotion` job-level concurrency group. The queue
does not interrupt running jobs or replace pending jobs. Do not rerun an old tag's
legacy workflow that predates this gate, or edit these three pointers from the
GitHub UI, a second workflow, or the OSS console outside the release protocol.

The promotion job reads the committed OSS `downloads.json` and `latest.json` objects
and GitHub's public Latest. It compares numeric major/minor/patch, not dates, text
order, CI completion time, or enqueue order. Any strictly newer stable pointer
means the old job does no writes. An unreadable or malformed pointer stops the job.
Prereleases only stage their versioned OSS folder and keep a GitHub draft.

The immutable versioned `_promotion.json` records the exact signed candidate's
asset names, SHA-256, sizes, and both public JSON documents. OSS staging confirms
the asset's recorded SHA-256 metadata and size, then also checks public URL size.
GitHub assets are compared to the API's actual asset SHA-256 and size; an unknown,
missing-digest, incomplete, or changed asset fails closed. Do not delete or
overwrite these receipts or bypass the existing signing/privacy/package checks.

The versioned GitHub release is made public without becoming Latest, so its APK
link can be checked before the downloadable manifest goes live. The job then
moves OSS downloads, OSS updater feed, and finally GitHub Latest, in that order.
They are independent services, not one atomic write. If a job loses its response
after writing one pointer, a newer pointer is already a barrier against any
lower tag. A retry of the same promotion job and exact artifacts verifies what
is already present and only moves the remaining pointers forward. Do not rebuild
or re-sign different bytes under the same tag; use a new version if an artifact
must change. An older pre-gate version without an immutable receipt is not adopted
as a same-version retry.

There is no automated downgrade or force flag. For a bad binary, publish a
strictly newer signed tag built from the reverted/fixed source, after the usual
gates. Repointing customers to an older version instead is an incident action:
requires explicit release-owner approval, quiescing all legacy/direct writers
and acquiring this same serialized ownership, confirming the current values of
all three pointers, and validating every target asset/signature and rollback
compatibility first. That operation is intentionally not implemented here; no job
automatically restores previous pointers on failure. Gateway service deployment
and its health rollback are separate from this client feed protocol.

The release Ubuntu system-service smoke is intended for a fresh hosted runner.
It refuses a pre-existing configured service, uses the already-synced checkout
Python for its stand-in gateway, and reaps the private process group before the
runner saves/prunes the shared uv cache.
