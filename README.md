# Controlled real-Squid DNS replay

A bounded behavioral comparison of the generated configurations in
[gh-aw-firewall PR 8171](https://github.com/github/gh-aw-firewall/pull/8171).
This is an experiment, not a claim about the cause of historical incidents.
Offline tests are not a live Squid result. Diagnostic A/B/C evaluation is blocked
until a genuine captured Garnet observation is inspected and attributed.

## Scope and immutable source pins

| Configuration | Commit |
|---|---|
| Immediate parent of initial functional patch | [`7ab5c77dc02d98d841694dc2ba4252931d7ae3a7`](https://github.com/github/gh-aw-firewall/commit/7ab5c77dc02d98d841694dc2ba4252931d7ae3a7) |
| Initial patch | [`14a54cc91837c04ff250d5d84414ae098fae7285`](https://github.com/github/gh-aw-firewall/commit/14a54cc91837c04ff250d5d84414ae098fae7285) |
| Corrected head | [`100a90c4ad55e59b5f88123d6d2cfd649150fbd6`](https://github.com/github/gh-aw-firewall/commit/100a90c4ad55e59b5f88123d6d2cfd649150fbd6) |

The parent pin is the empty “Initial plan” commit, immediately before the
functional patch; the preceding branch point is
[`3c5f1195de1b2f5393ef28fc92ac2ab494977430`](https://github.com/github/gh-aw-firewall/commit/3c5f1195de1b2f5393ef28fc92ac2ab494977430).
The replay executes `generateSquidConfig` from each exact checkout using a
locked TypeScript loader. It does **not** hand-recreate the DNS settings.
Both byte-original generator output and the actual runtime configuration
are retained with separate hashes. Three identical, explicit harness adapters
are applied to every revision: append the isolated client's
`acl localnet src 127.77.0.20/32` to the existing trusted-source ACL, and remove
`http_port [::]:` listeners using the exact normalization pattern from the
pinned upstream entrypoint; and set `visible_hostname squid.replay.test`.
The fixed proxy identity prevents parse/startup libc hostname resolution in
the offline namespace: Squid's configuration finalization calls
`uniqueHostname()`/`getMyHostname()`, which otherwise falls back to
`getaddrinfo(gethostname())`. This is a proxy identity setting, not a tested
domain or resolver change:
[Squid 7.6 configuration finalization](https://github.com/squid-cache/squid/blob/SQUID_7_6/src/cache_cf.cc),
[hostname initialization](https://github.com/squid-cache/squid/blob/SQUID_7_6/src/tools.cc).
No DNS directives, domain allow/deny rules, or
native log directives change. Every anchor explicitly disables IPv6 and
verifies that state; this avoids depending on Docker's default IPv6 setting.

The corrected source's `canReachFallbackResolver` test is a timing model,
not an actual DNS/Squid invocation:
[pinned test](https://github.com/github/gh-aw-firewall/blob/100a90c4ad55e59b5f88123d6d2cfd649150fbd6/src/squid/config-sections.test.ts).

## Runtime strategy

Before capture, build the real upstream
[Squid Dockerfile](https://github.com/github/gh-aw-firewall/blob/100a90c4ad55e59b5f88123d6d2cfd649150fbd6/containers/squid/Dockerfile).
Its Dockerfile and entrypoint must byte-match across all three revisions.
Resolve the Alpine base to a registry digest, replace only the Dockerfile's
`FROM` reference, build once, and use the resulting immutable local image SHA
for **every** cell. Record Squid's version, binary SHA-256, all APK versions,
base digest, Python fixture-image digest, configuration/module hashes, host
kernel, runner image version, run ID and exact source commits.
Preserve `docker save` of the actual Squid image in the evidence artifact.

This pins the runtime used by the comparison and preserves its bytes.
It does **not** claim to reproduce the exact unpublished historical image.
The upstream recipe uses mutable APK repositories; rebuilding on a future date
may yield different packages. For an exact rerun, load the saved Squid archive
and compare its SHA/image ID rather than silently rebuilding.
The initial preparation references `alpine:3.24` and `python:3.12-alpine` only
to resolve immutable IDs before capture; runtime never uses mutable tags.

Garnet is pinned to
[`e546567a72e4fede11ec39d6e9f75b539adef22c`](https://github.com/garnet-org/action/commit/e546567a72e4fede11ec39d6e9f75b539adef22c).
Jibril is explicitly `v2.16.0`, with expected binary SHA-256
`4d1032bafb53e0a7e9a5365495da8386297f25d030e2897ef9f6685f8e53870f`,
as published in the [release metadata](https://github.com/garnet-org/jibril-releases/releases/tag/v2.16.0).
The workflow checks the installed digest separately from the action's success
status; that action intentionally tolerates monitoring failure.

## Fixture matrix

All twelve cells execute serially in one `ubuntu-24.04` x86_64 job, sharing
one kernel and one Squid image. Each cell has a fresh Squid and fresh DNS cache.

| Fixture | Primary | Fallback | Client |
|---|---|---|---|
| Healthy | Answer local A; AAAA NODATA | Same | Allowed GET, denied before/after |
| Silent primary | Log query and drop without replying | Answer local A | Measure real fallback query time and HTTP result |
| Transient SERVFAIL | Initially SERVFAIL, then answer | Initially SERVFAIL, then answer | First failed GET, trigger recovery, retry same name for up to 75 seconds; denied throughout |
| Denied control | Healthy | Healthy | Denied before/after plus allowed liveness check |

Both resolvers SERVFAIL during the transient phase so a healthy fallback
cannot hide the negative-cache experiment. Recovery is an atomic fixture
transition after the first HTTP outcome, not a guessed fixed sleep.
The DNS servers implement UDP and TCP, never recurse or forward, and answer
only synthetic `.replay.test` names with the local fixture address. The denied
name would resolve to the fixture if Squid leaked it: denial is not made
vacuously true by a missing DNS record.

Ordinary DNS server ground truth includes request names, types, wire response
bytes, return codes, query IDs, send markers, and host-monotonic/wall clocks.
These fields come from the fixture, **not Garnet**.

## Containment

Every cell uses a Docker `--network none` anchor. Separate primary-resolver,
fallback-resolver, HTTP, Squid, and client containers join only that owned
network namespace. They share loopback networking, **not** PID/mount
namespaces. Addresses are `127.77.0.53`, `.54`, `.80`, `.10`, and `.20`.
The non-default client source lets the unmodified upstream native-log
configuration record requests instead of filtering them as `127.0.0.1`
health checks. The narrow `/32` adapter is essential: Squid's predefined
`localhost` ACL does not admit arbitrary addresses in `127/8`.

No bridge, host network, published port, private infrastructure, Internet
fixture sink, external DNS forwarding, host routing/firewall edits, elevated
capabilities, Docker socket mounts, or credential environment is used inside
the fixtures. All runtime images are immutable local SHA IDs. Containers are
UID/GID 13, capability-free, read-only, no-new-privileges, resource-limited, and
have independent process lifetime limits. The anchor's namespace-local
`ip_unprivileged_port_start=0` permits DNS/HTTP listeners without capabilities.
Readiness inspects only local listener state; it does not prime Squid DNS.
Containment assertions require only loopback and no IPv4 route, and verify
that fixture processes use the anchor's network-namespace inode and disabled
IPv6 state. The first genuine healthy cell must yield allowed HTTP 200,
matching endpoint arrival, native access/cache logs, and denied controls;
failure aborts the remaining comparison rather than continuing a nonfunctional
source-admission experiment.

This is containment against accidental experimental egress, not a hostile-code
container-escape evaluation. Garnet is a host sensor and may see runner/agent
control-plane traffic as well as fixture activity; mere profile presence does
not establish namespace/process attribution.

Preparation probes also use ownership-labelled, resource-limited network-none
containers, created only after cleanup ownership state exists. A 12-second
in-container watchdog plus two-second kill grace bounds each parse/version
probe independently of the host's Docker CLI. Both partial attach output and
container logs are preserved on timeout; exit status is checked and cleanup
runs on successful preparation, failure, or cancellation. Screened probe logs
and a partial runtime manifest are artifact candidates even when capture has
not started. A preparation failure is not a Garnet run.

## Evidence and verdicts

- `evidence/configs/`: byte-exact generated output, explicitly adapted runtime
  configuration, both hashes, identical adapter descriptions, and module hashes.
- `evidence/runtime/`: source/runtime manifest, version/package proof, built image archive.
- `evidence/cases/<revision>/<fixture>/ground-truth/`: synthetic DNS and HTTP records.
- `evidence/cases/<revision>/<fixture>/squid-native/`: original Squid access/cache/console logs.
- `evidence/cases/<revision>/<fixture>/client/`: HTTP status, fixture-body hash, timing, timeouts.
- `evidence/garnet/`: original local Jibril profile/log files and capture status.
- `evidence/verdicts.json`: independent behavior and capture-prerequisite verdicts.

The assertion suite requires all healthy/denied controls and native evidence,
actual corrected fallback success, and corrected transient recovery within a
declared 12-second threshold. The threshold is an experimental acceptance
bound, not a claim that every request takes one second.
An initial-patch failure is a hypothesis: the assertions do not force it to
fail or hide a successful outcome. Parent recovery not observed in the
75-second window is explicitly censored.

Capture distinguishes file availability from validated current-run recording.
Inactive startup or binary mismatch fails **before** workload execution.
The same systemd invocation ID/MainPID/restart count must remain active at
startup, through two-second lifecycle samples and before stop, followed by a
clean bounded termination with recorded final Result/ExecMainCode/Status.
The profile must match current repository/run/attempt/SHA/job, have a supported
timestamp and a file write through workload completion, and contain an actual
supported `network.egress.peers[].proc_trees[]` Squid host-PID association with
a fixture peer. Container PIDs are recorded directly using Docker's host view.
No metadata-only object, truthy scalar/list, unrelated process, old run, or
interrupted collector can turn capture-valid green.

Those checks establish a bounded recording and attributable process/peer
content, not every packet's coverage or DNS semantics. Raw copy exceptions
preserve partial bytes and incremental status. A/B/C remains blocked even
when capture validity passes, until observations and diagnostic utility are
reviewed. Destination sets alone may be insufficient.

Do not build diagnostic arms from these labelled cell folders. A future
evaluation needs blinded/randomized cases, equal source access, no fix
descriptions or fixture truth, fixed model/prompt/tools/budget, repeats,
healthy cases, and measured C-over-B improvement attributable to genuine C
evidence. Nothing in this harness reports agent uplift.

## Cleanup, cancellation, and partial evidence

SIGINT/SIGTERM unwind through cleanup; a workflow `always()` cleanup is a
second path. Workload timeout is 300 seconds plus a 35-second termination
grace, job ceiling 15 minutes. An absolute workload cutoff ten minutes after
the initial identity gate reserves the remaining time for cleanup, flush,
credential screening and artifacts even if preparation consumed its budget.
Every container also has a bounded process
lifetime. Cleanup stops and, if needed, kills only ownership-labelled
children using canonical 64-character IDs from `docker ps --no-trunc`,
verifies stopped state, preserves logs, removes children, and
removes the anchor **last**. A child that cannot be stopped leaves the
contained namespace anchor in place and aborts continuation.
Failed or truncated discovery is not an empty set: it fails cleanup closed.
Final successful discovery must establish that no owned containers remain.
No cleanup path removes a host containment rule because none was added.

Native logs and fixture/client JSONL are bind-backed from first write;
fixture records are flushed/fsynced. Partial files and incomplete-cell
verdicts are screened and staged for `always()` upload before final
assertions can fail the job. The workflow never uploads `evidence/` directly.
Capture is stopped only after fixture cleanup. The pinned action's post hook
can subsequently read its same local profile.
Abrupt runner destruction or a forced cancellation that skips remaining
steps can prevent artifact upload; no workflow can guarantee persistence
after the runner disappears. Ephemeral hosted runners are required.

### Credential-safe publication

`publication.py` creates two new, explicit artifact staging directories.
The summary/config/fixture/native allowlist is screened for the actual
step-scoped `GARNET_API_TOKEN` and built-in GitHub token values, common encoded
representations, and credential-shaped content. The service environment file
is read only into memory to discover Jibril's runtime-issued agent token and
other configured credential values; it is never written, echoed, hashed, or
included in an artifact. Failure to obtain the complete expected runtime
credential set quarantines **all** raw Garnet profile/log candidates.
Any credential match or unknown sensitive JSON field also quarantines the
entire raw capture set. No raw capture directory is created in that case.
An all-clean raw set can be uploaded separately, with the screening report.

The Squid image archive is eligible only if its hash still equals the
pre-capture manifest and its Docker-save members (including gzip blobs) pass
actual-credential checks within a bounded scan. Uncertifiable archives remain
quarantined. Setup logs, raw historical research, service environments, and
arbitrary workspace files are never artifact candidates.
Screening is not a guarantee against every conceivable secret encoding or
unrecognized application secret; it is deliberately fail-closed for missing
known credentials and suspicious capture. A quarantined local file is not
publicly preserved when the ephemeral runner disappears.

## Running and publishing

The only trigger is push to `garnet/landon-dns-replay-20260909`, gated to
existing `garnet-labs/gh-aw`, repository ID `1206359398`, with read-only API
verification of its existing `github/gh-aw` parent ID `1036865607`.
Only run attempt 1 is admitted. There is no inherited workflow copy, PR trigger, default-branch modification,
dispatch, upstream write, or workflow-comment permission.
Only the existing `GARNET_API_TOKEN` Actions secret is supplied to the pinned
action; operator credentials are not embedded or transferred.

Preparation downloads dependencies/source/images before capture. It needs
Docker, Linux x86_64, a supported hosted kernel/systemd for Garnet, and package/
registry availability. For offline validation after fetching pinned sources:

```sh
npm ci --prefix replay/tools --ignore-scripts --no-audit --no-fund
python3 -m unittest discover -s replay/tests -v
node replay/generate.cjs
```

No local Docker or Squid execution is claimed by the presence of this code.
Do not publish local research, raw historical job logs, `upstream/`,
`node_modules/`, generated evidence, or account metadata with the harness.
