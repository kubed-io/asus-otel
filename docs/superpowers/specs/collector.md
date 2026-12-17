# Collector

Reading the router: one session, a poll loop, the data categories, what a failure does, and the
rule that the collector only ever reads. This area covers `kubed.asus_otel.collector`.

## Use cases

- Every 30 seconds the collector reads the router's state, and the meters report the latest
  reading.
- The router reboots. Polls fail while it is down, the up gauge drops to 0, and the first poll
  after it returns logs in again and carries on.
- A model lacks a category (no DSL, no AiMesh). The collector says so once at start and never asks
  again.
- Someone mistypes the password. The collector backs off instead of tripping the router's login
  lockout.

## The router

**COL-1.** One process reads one router, through one `asusrouter.AsusRouter` and one
HTTP session that lives as long as the process. The library logs in again when the router expires
the session.

**COL-2.** The collector only reads. It calls `async_connect`, `async_get_identity`,
`async_get_data` and `async_disconnect`, and nothing else on `AsusRouter`: no action, no setting, no
service, no reboot. `async_get_data` is always called with `force=True`, so the library never
answers from its own cache. REPO-17 holds this.

**COL-3.** *(proposed)* The collector coexists with an admin using the router's web interface:
while it runs, an admin can still sign in, and an admin signing in never stops it for more than one
poll. *(Unverified on stock firmware; the first live check settles it.)* Stock firmware refuses a
second browser sign-in rather than ending the first (error 9, "another user is logged in"), but
it keeps app sign-ins, which AsusRouter's are, apart from browser ones.

## The poll

**COL-4.** A poll reads every enabled category (CFG-7) one after another, never in
parallel, each under `ASUS_OTEL_TIMEOUT`, plus a one-second grace for a library call that ignores
cancellation. Polls start every `ASUS_OTEL_INTERVAL` seconds, measured from the start of the last;
a poll that overruns, by however long its reads took, delays the next rather than overlapping it.

**COL-5.** A poll produces a snapshot: the reading of each category that succeeded,
when each read returned on the collector's monotonic clock, and the time it was taken. The meters
read only the latest snapshot, and the event detector each snapshot as it is taken; no meter
callback ever calls the router.

**COL-6.** A category that fails keeps its previous reading out of the snapshot: its
instruments report nothing for that poll rather than a stale value. The other categories are
unaffected.

**COL-13.** A read counts as fresh only when the collector can tell the router
answered it this poll, through the request outcomes observed on the aiohttp session the collector
creates and hands to `AsusRouter`. A reading that is the very object the category returned last
poll is stale: the library hands back its previous object when it answers from its own state, and
a fresh update is always a new one. A reading the library returned from its cache after an error
is a failure under COL-6. The collector reads no private attribute of the library and does not
subclass it.

**COL-15.** The router's client list drops a connected device for a poll now and then,
wired devices behind a switch most often, and sometimes gives a device's MAC as its name. The
collector smooths the clients reading before the meters and the event detector see it. A client the
router listed as connected (MET-11) within the last `ASUS_OTEL_CLIENT_HOLD` seconds (CFG-13) is
reported as it was then, connected and over that connection, whether the router now lists it as
disconnected or not at all. A client whose name is empty or is its own MAC keeps the last other
name the router gave it while the process runs. A hold of 0 passes the reading through unchanged,
names included. The hold is judged on the collector's monotonic clock (COL-5).

## Categories

**COL-7.** Each metric group (MET-1) maps to the AsusRouter data categories it reads.
Only the categories an enabled group needs are read.

**COL-8.** At start, the collector reads each needed category until it first
answers: a read that fails or times out is no answer, and the category is tried again next poll. A
category the model does not support, which AsusRouter reports as not implemented or answers with
nothing, is logged once at `INFO` with the group it belongs to and is not read again until the
process restarts. Only that first answer can retire a category: a later empty answer leaves that
poll's reading out and nothing more. `speedtest_result` is the exception: it is empty until a speed
test has run, so an empty answer never retires it; it is read every poll and reports nothing while
empty, and only "not implemented" retires it.

## Failures

**COL-9.** A poll in which the router cannot be reached, or the login fails, sets
`asus.router.up` to 0 (MET-5) and is counted (MET-21). The process keeps running. A router that
stops answering mid-session ends the poll early: after two reads in a row fail to reach it (a
connection error or a timeout, the library's or the collector's own), the poll reads no further
category, and the next poll makes one bounded login attempt before reading. A single slow or
failing category between answers never ends the poll; the router counts as up for any poll that
read a category.

**COL-10.** After a refused login, the collector waits before trying again, doubling
the wait from one interval up to five minutes, and resets it on the next successful login. A
refused login is an `AsusRouterAccessError` whose innermost cause is not a certificate error and
that carries the router's reason: wrong credentials, the router's try-again lockout, a captcha. A
refusal is logged at `ERROR` once per streak, not once per poll, with the router's reason. While
it waits, the collector still starts a poll every interval (RUN-4), and that poll reports the
router down without trying to log in. A router that cannot be reached is not a refusal, and nor
is an access error without the router's reason, such as a login answered with a 5xx status: each
is tried again at the next interval and logged at `WARNING` once per streak. A certificate that
fails (COL-14) is tried again at the next interval too, and logged at `ERROR` once per streak.
Inside one read, the library's own re-login after an expired session is bounded by
`ASUS_OTEL_TIMEOUT` (CFG-6); when the router refuses it, the poll reads no further category and
the collector waits as above.

**COL-11.** An error's log line names the category and the error's type. It never
contains the password, the session token or a request body.

**COL-12.** `async_disconnect` is called once on shutdown (RUN-6), so the router does
not keep a dead session until its own timeout.

**COL-14.** The connection never downgrades. The collector sets AsusRouter's
`verify_ssl` from `ASUS_OTEL_VERIFY_SSL` (the library's own default is off), turns `strict_ssl` on
and `allow_fallback` off, and verifies against `ASUS_OTEL_CA_FILE`, when set, through the SSL
context of the connector it creates. A certificate that fails verification is a failed poll
(COL-9), never a retry over plain HTTP or without verification. With `ASUS_OTEL_CA_FILE` set, that
context leaves out OpenSSL's strict X.509 flag, which Python 3.13 and later turn on: a stock
router's own CA does not mark its Basic Constraints critical, and strict mode refuses it. The chain
and the hostname are still verified.
