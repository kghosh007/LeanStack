# LeanStack fleet API v1

FL-01 supplies an optional controller, a private HTTP API and a durable SQLite
record of authorized requests. Installation starts no daemon and opens no port.
Local `lsctl`, `cpctl` and the [management terminal](OPERATIONS_MANUAL.md#local-management-terminal)
do not consult the controller.

The API authorizes requests and stores results. A separate SSH command or
outbound HTTPS agent delivers the work. Both use the same installed worker
for `watcher:status` and `site:pool`. No API field accepts a shell command.
Operators can use the [private management PWA](#private-management-pwa)
or the [native Android client](../mobile/android/README.md) to submit
requests and read their results. Enroll each phone separately so that
revoking one device leaves other operators and hosts connected.

## Start a private controller

Use a dedicated unprivileged account. Anyone who can write its files has
controller administrator access. Keep this account separate from tenants,
host credentials and operator credentials. Both installed CLI names support
the same owner commands. The examples assume a service account with a
private home and an existing installation of Gunicorn in its environment.

```bash
umask 077
export LEANSTACK_FLEET_DIR="$HOME/fleet"
mkdir -m 700 "$LEANSTACK_FLEET_DIR"
lsctl fleet init
gunicorn --chdir /etc/lsctl/lib --workers 2 --umask 0077 \
  --bind "unix:$LEANSTACK_FLEET_DIR/controller.sock" fleet:application
```

Run `init` once. It refuses an existing file. Use the same absolute directory
for the WSGI gateway and owner commands. The default directory is
`/var/lib/leanstack-fleet` if provisioned separately. The owner must control
the directory and the private regular database file. Avoid writable parent
directories and symlinks. No WSGI server is installed by LeanStack.

Keep the socket private. Do not give clients a shell under the controller
account. A trusted local client or gateway can use the socket. Never expose
the application over plaintext TCP. An agent gateway must authenticate
the server with TLS, restrict access, enforce request timeouts and rate limits,
and exclude authorization headers and request bodies from logs.

## Bind a host and operators

1. Each client creates its own credential under its own account. Run
   `lsctl fleet key "$HOME/east.key"` in a private home. This command writes a
   new 0600 file without overwriting an existing file. It prints only the
   `sha256:` pin. Generate a separate key for each host and operator.
2. Verify each pin and identity independently with the responsible host or
   operator. Only the public pin crosses the administrative channel. The
   bearer secret stays with its owner. Never pass the secret in an argument,
   URL, environment variable, issue or log.
3. The controller owner authorizes the pins. Names start with a lowercase
   letter and contain up to 63 lowercase ASCII letters, digits, underscores
   and hyphens. Host and operator names share a namespace.

```bash
lsctl fleet invite east "$EAST_PIN"
lsctl fleet operator enterprise "$ENTERPRISE_PIN"
lsctl fleet operator agency "$AGENCY_PIN"
```

The host must present its bearer to `/v1/enroll` within 600 seconds. The
invitation is consumed once. A missed window requires another invitation
with a new pin. The enrolled credential remains valid until rotated or
revoked. Identity means possession of the preapproved secret. This does
not attest the machine's hardware, Git checkout or installed configuration.

All requests use POST with a JSON object, explicit length up to 32,768 bytes,
`Content-Type: application/json` and `Authorization: Bearer TOKEN`. The token
is the 64 lowercase hex characters in the private key file. No query string,
chunked body, duplicate JSON keys or extra fields are accepted. Send secrets
only through the trusted gateway. For a private lab with a controlled client,
read the header from standard input and disable curl tracing and proxies.

```bash
sed 's/^/Authorization: Bearer /' "$HOME/east.key" | \
  curl -q --noproxy '*' --unix-socket "$LEANSTACK_FLEET_DIR/controller.sock" \
  --fail-with-body --header @- --json @inventory.json http://localhost/v1/enroll
```

Example inventory for a test client. Replace the illustrative version with
the actual 40-character lowercase Git commit ID. Use the host registry's
positive numeric IDs. An ID is local to that host. A domain is insufficient.

```json
{
  "host": "east",
  "version": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "sites": [
    {"site": 1, "actions": ["watcher:status"]},
    {"site": 2, "actions": ["site:pool", "watcher:status"]}
  ]
}
```

Send a complete inventory on each heartbeat. The limit is 256 registrations
per host. Missing sites or actions withdraw their grants, including delegated
grants. An empty list withdraws them all. Reappearance does not restore
permission. A changed build cancels pending work and sends running work to
review. The controller records Unix seconds. After 300 seconds without
contact, or on a future timestamp, discovery and status show `stale: true`.
New submissions, remote delegation and claims stop until fresh contact.

## Scope access

The controller owner grants each host, registration and action separately.
There are no wildcard scopes. Operators can have grants on several hosts.

```bash
lsctl fleet grant enterprise east 1 watcher:status
lsctl fleet grant enterprise east 2 site:pool --delegate
```

The second grant allows the enterprise operator to delegate that exact
permission to the agency. Post the following JSON to `/v1/delegate` as
`enterprise`. The recipient cannot delegate it again. Send the same body
to `/v1/withdraw` to withdraw the child grant.

```json
{"host":"east","site":2,"action":"site:pool","operator":"agency"}
```

A site grant does not allow reading another operator's requests. Grant only
the minimum necessary actions. A worker cap is an absolute request between
1 and 999,999,999. Local registration matching, capacity checks and the
maintenance lease remain mandatory at execution.

## Operation protocol

Every successful response is HTTP 200 with `api: 1`. Errors return only
`api` and a fixed `error` category. Responses have `Cache-Control: no-store`.

| Endpoint | Caller and required fields | Result |
| --- | --- | --- |
| `/v1/enroll` | Invited host sends the complete inventory | Host name, build and contact time |
| `/v1/heartbeat` | Enrolled host sends the complete inventory | Updated build and contact time |
| `/v1/capabilities` | Operator sends `host` | Host, version, contact, stale flag and permitted site/action pairs with `can_delegate` set to 0 or 1 |
| `/v1/delegate`, `/v1/withdraw` | Delegating operator sends `host`, `site`, `action`, `operator` | Scope change acknowledgement |
| `/v1/submit` | Operator sends the request below | Durable pending receipt or the identical earlier request's current state |
| `/v1/claim` | Enrolled host sends its own `host` | Oldest authorized pending request, now running, or `{"api":1,"operation":null}` |
| `/v1/claim` with `operation` | Enrolled host sends `host` and a previously claimed ID | Authorized running or terminal receipt for this ID alone. A pending ID returns 409. |
| `/v1/report` | Claiming host sends `host`, `operation`, `state`, `observed` | Final receipt. An identical report is safe to repeat |
| `/v1/status` | Original operator with a current grant sends `host` and `operation` | Receipt and current stale flag |

Generate a unique 32-character lowercase hexadecimal operation ID, for
example with `python3 -c 'import secrets; print(secrets.token_hex(16))'`.
Keep it through retries. Copy the version from discovery.

```json
{
  "host": "east",
  "site": 2,
  "action": "site:pool",
  "workers": 1,
  "version": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "operation": "0123456789abcdef0123456789abcdef"
}
```

A `watcher:status` request must supply `workers: null`. A successful health
report accepts only `ready`, `degraded` or `unknown` as the observation.
A successful pool report must match the requested integer cap. Other host
results are `busy`, `conflict`, `failed` or `review`, with `observed: null`.
The controller alone can mark pending work `cancelled`.

Receipts include the operation ID, host, registration, action, version,
workers, state, observed value, update time and retry guidance. They exclude
credentials, raw output and free-form diagnostics. Poll while pending or
running. Never blindly repeat an uncertain change. Only one pending or
running request per host and registration is allowed. A lost claim stays
running for reconciliation. A busy report permits a new reviewed request
with a fresh ID. Conflicting reuse returns 409.

HTTP 400, 404, 405, 413 and 415 indicate invalid input or routing. HTTP 401
requires valid credentials. HTTP 403 denies access. HTTP 409 requires checking
state, build and scope. HTTP 503 means the private store is unavailable or
busy. Check status with the original ID before resubmitting.

## Private management PWA

Deploy the contents of [core/pwa](../core/pwa/) as static files at the
root of a dedicated private HTTPS origin. No build or extra production
package is required. The host installer does not publish these files.
Keep the public website, tenant content and third-party scripts on other
origins. Any code on this origin can act as the operator.

1. Use a trusted certificate and limit access to the management network.
   Serve `index.html` at `/`, JavaScript with its correct MIME type and
   `app.webmanifest` as `application/manifest+json`. Send
   `Content-Security-Policy: frame-ancestors 'none'` and
   `X-Content-Type-Options: nosniff`. Allow revalidation of `sw.js`.
   The worker fetches static files without cookies. Use network access
   controls that permit these requests.
2. Forward only POST requests to `/v1/capabilities`, `/v1/submit` and
   `/v1/status` to the controller socket on this origin. Preserve the
   bearer header, body length and no-store responses. Disable caching,
   retries, redirects and request logging of headers or bodies. Keep host
   enrollment, delivery and administrator access separate. Configure
   [delivery](#deliver-one-operation) for each managed host.
3. Open the origin in a secure browser and use its install command where
   supported. Enter one to eight enrolled host names, separated by commas.
   Select your private **operator** key file on a trusted device. Each
   tab keeps its own key in memory. Sign out or close the tab when done.
   Signing out does not revoke a key. Use the owner commands below if a
   key or device is lost.
4. Check the host name, build and numeric registration before confirming
   a health check or absolute PHP worker cap. A site ID belongs to one
   host. Grants, build and capacity are checked again during processing.
   A pending request waits for SSH or an agent. Refresh shows current
   permissions. Stale hosts cannot take new work.
5. Save the operation ID. The tab shows up to 20 receipts. While offline,
   results are last known values. New writes stop. On reconnect the tab
   checks the original ID without repeating the submission. The offline
   cache holds only the shell. After a reload, connect again and enter
   the original host and ID under **Audit receipts**. The controller
   returns only your own receipts under a current grant.

An unconfirmed submission may have reached the controller. If lookup
fails, ask the controller owner to check the ID before taking any further
action. For `review`, follow [reconciliation](#recover-lost-reply).
Preserve pending IDs before deploying a new shell. Change the cache name
in `sw.js` with every asset update, deploy the files together, then close
all old tabs and reopen the client.

## Deliver one operation

Use the standard Git installation in `/opt/leanstack`. On the managed
host, run `sudo lsctl fleet bind east` once. This binds the name to the
local machine ID in the root-only directory `/var/lib/leanstack-fleet-node`.
Never share this directory, machine ID or host keys between hosts. A clone
needs a new identity. A missing binding, changed machine ID, dirty tracked
CLI or library code, or mismatched installed fleet helpers stops delivery.

Choose one path. Create the host bearer on the machine running that
transport and invite its pin as described above. Keep credentials in
owner-only regular files under trusted directories. Configure the SSH key
or TLS gateway separately. Replace the example paths and addresses.

### SSH from the controller

Run as the owner of `LEANSTACK_FLEET_DIR`. Use a separate SSH identity per
host. Obtain its Ed25519 host key through an independent trusted channel.
The private known-hosts file must contain exactly one line in the form
`east ssh-ed25519 BASE64_PUBLIC_KEY`. Use the fleet name even for a custom
port. Ambient SSH settings, agent keys and global known-hosts files are disabled.

Use a dedicated account on the managed host. Restrict the authorized key
with `restrict,command="sudo -n /usr/local/bin/lsctl fleet receive"`.
Permit passwordless sudo for that exact command only. Anyone allowed to
invoke this receiver can request either action for any local registration.
Keep the key under controller administration. Never give it to a tenant or
an API operator. The bearer stays on the controller.

```bash
deliver=(lsctl fleet ssh east --token "$HOME/east.key"
  --address 192.0.2.10 --user fleet --port 22
  --identity "$HOME/east.ssh" --known-hosts "$HOME/east.known")
"${deliver[@]}" --enroll
```

### Outbound agent on the managed host

Use an access-restricted HTTPS gateway in front of the private controller.
Set a root-controlled CA file and a matching certificate hostname. The
agent connects directly, refuses redirects and opens no listening port.

```bash
deliver=(sudo lsctl fleet agent east --token /root/east.key
  --url https://fleet.example.net --ca /etc/leanstack/fleet-ca.pem)
"${deliver[@]}" --enroll
```

For either path, enrollment publishes inventory only. Apply grants after
enrollment. Run `"${deliver[@]}"` without `--enroll` to refresh inventory
and claim at most one request. For unattended polling, schedule this
command more frequently than the 300-second freshness limit. Monitor
both the process exit and the JSON state. A successful exchange can
deliver a refusal or a result requiring review. Exit 75 signals contention.

### Compatibility

Keep the exact build reported for each host. Different v1 builds may
coexist. Use only advertised and granted actions. A version change cancels
queued work and marks running work for review. The worker checks the build
and numeric registration again under the maintenance lock before execution.
The original FL-01 controller supports ordinary v1 delivery but refuses
explicit recovery. Upgrade the controller and restart its WSGI workers
before using `--operation`. An incompatible protocol fails closed.

## Recover a lost reply

Check the original ID with `lsctl fleet status "$OPERATION_ID"` under the
controller account or use the authorized status endpoint.

1. For `pending`, run a normal delivery. The queue selects the oldest request.
2. For `running`, run `"${deliver[@]}" --operation "$OPERATION_ID"`.
   The controller rechecks the host and grant. A lost claim can reach
   the worker for the first time. An identical completed request returns
   the saved receipt. A conflicting request fails. A terminal controller
   receipt needs no execution.
3. For `review`, inspect the registration, `site:placement`, pending pool
   recovery and the private receipt. An interrupted worker may have changed
   the pool. Resolve that state locally before submitting new work. Never
   assign a new ID just to retry an uncertain change.

The worker syncs an intent before invoking the CLI and a final receipt
after readback. Transport waits occur outside the maintenance lock. A crash
between those writes leaves `review` and blocks re-execution. Keep the
node directory and controller history intact. If either is lost or restored
from an older backup, stop delivery and reconcile outstanding operations
first. The single-application guarantee depends on those records.

## Rotate, revoke and investigate

```bash
lsctl fleet rotate agency "$NEW_AGENCY_PIN"
lsctl fleet withdraw enterprise east 2 site:pool
lsctl fleet revoke east
lsctl fleet status 0123456789abcdef0123456789abcdef
```

Rotation immediately invalidates the old key for subsequent transactions.
SSH admission is separate. Remove the authorized key and sudo permission
on the managed host when retiring that transport.
Revoke disables a host or operator permanently. Neither a retired pin nor a
revoked name can be reused. Withdrawal cascades to derived grants. Work
pending under a lost grant is cancelled. A running operation moves to
`review` because an external effect may have happened already. Revocation
cannot undo such an effect. The controller owner can still inspect the
receipt and actor locally after access is withdrawn.

Maintain the controller database separately from site backups. It retains
receipts and used pins. Monitor disk space. Stop the gateway and take a
consistent SQLite backup before moving state. Restoring an older snapshot
can restore revoked access. Reconcile keys, grants and outstanding operations
before reconnecting any client.
