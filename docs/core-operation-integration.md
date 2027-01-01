# Core operation integration

Connected dbpm installs, upgrades, reinstalls, and resumes use Core 3.6.0's
`PKG_CORE_OPERATION` API. Core generates the operation ID and fencing token;
dbpm supplies the normalized plan digest and scope set. The root application
is the primary scope. Every affected application is a participant, and runtime
work adds `SCHEMA_RUNTIME`. Environment reset claims `SCHEMA_LIFECYCLE`.

Before Core start, dbpm writes a uniquely named pending lifecycle receipt in
`.dbpm/lifecycle/pending` (or the configured lifecycle cache). It records the
connected target, digest, scopes, and Core ID in that receipt before executing
work. The installed receipt remains in place until runtime activation and
validation succeed. Promotion retains the previous installed receipt under
`.dbpm/lifecycle/history` and atomically replaces the active receipt. dbpm
records `COMPOSITE_COMPLETE` before calling Core completion.

Resume reads Core's current operation for the primary scope. It requires one
matching pending or installed receipt, verifies the plan digest, target, and
stored scope set, then resumes that exact ID. A pending receipt with no ID can
be attached after a crash between Core start and receipt update. Multiple
matching receipts fail closed. A crash after promotion but before Core
completion is recovered through the installed receipt. Runtime reconciliation
records the original deployment mode in its own digest-bound plan, so a failed
reconciliation can resume its Core operation without replaying database work.
The runtime-only flag must agree with those digest-bound plan fields before
dbpm can skip the database phase.

Step history across attempts controls database recovery. A Core
`DATABASE_COMPLETE` step is required to skip the script, and it must agree with
fresh installed state. Installed status and version alone may describe an older
install, including a same-version reinstall. If a script may have started but
its completion step is missing, dbpm stops for manual reconciliation. Failure releases the lease while leaving the Core
operation recoverable; success completes it. Database-only operations use the
same contract without runtime activation.

Development reset and direct graph reinstall are fenced with Core scopes.
A failed reset remains recoverable and reserves `SCHEMA_LIFECYCLE` until an
operator resolves or abandons it through the supported Core API. There is no
migration of the older `DBPM_OP_*` dictionary entries.
