# LeanStack Fleet for Android

This native Java client uses Android 12 or newer (API 31+). The verified
target is Android 15, API 35. It requires a secure screen lock and the
[private fleet v1 controller](../../docs/FLEET_API.md). No browser,
host credential, background agent or app service is involved.

## Pair a device

1. Configure the private gateway with a system-trusted HTTPS certificate
   and restrict access to the management network. Forward the same three
   POST routes as the [PWA](../../docs/FLEET_API.md#private-management-pwa).
   The phone must be able to reach that origin. Configure delivery on each
   host separately.
2. Enter the controller origin, for example `https://fleet.example.org`.
   Do not add a path, query, user information or trailing slash. Tap
   **Create device identity**. The app generates a random 256-bit
   credential. It displays the public SHA-256 pin for enrollment.
3. The controller owner should verify the pin with the device holder
   independently. Use a unique operator name per device. For example,
   after setting `PHONE_PIN` to that public pin, run these commands as the
   controller account for an enrolled host named `east`.

```bash
lsctl fleet operator phone01 "$PHONE_PIN"
lsctl fleet grant phone01 east 1 site:pool
lsctl fleet grant phone01 east 2 watcher:status
```

4. Enter the enrolled name and tap **Load permissions**. Only current
   grants for this device appear. Check the registration on that host,
   the build and the requested action before confirming. A PHP worker cap
   is an absolute integer. The host still enforces capacity and ownership.

## Recovery and retirement

Before submission, the app saves the proposal and operation ID with the
credential and controller origin. Android Keystore holds the non-exportable
AES key. The app encrypts the record with AES-GCM and commits it in private
no-backup storage. The key requires an unlocked device. Keep the OS and
screen lock secure. A compromised or already unlocked phone may be able
to use its grants. Hardware-backed protection depends on the device.

- **Check last status** reads the last ID. Reopening the app also requests
  its status. Pending work waits for SSH or agent delivery. There is no
  background polling or automatic resubmission.
- **Retry same request** can submit the saved request if it never arrived.
  It preserves the same ID, host, site, action, build and worker count.
  Confirm only after checking the original ID. New requests are blocked
  while the outcome is unresolved. A running operation can require
  [operator reconciliation](../../docs/FLEET_API.md#recover-lost-reply).
- **Look up receipt** reads a saved ID for the selected host. Retain IDs
  outside the app if you need history. Only the latest proposal stays
  on the device. The controller owns audit history. A removed grant
  blocks readback. The owner can still use `lsctl fleet status ID`.
- For loss, replacement or retirement, run `lsctl fleet revoke phone01`
  first. A revoked identity cannot be reused. **Forget device** removes
  the local key and record. It does not revoke the remote operator,
  reverse applied work or transfer ownership of old receipts. Removing
  the screen lock, clearing app data or losing the key can require
  reconciliation and a new device enrollment.

## Build and verify

From the checkout root, use JDK 17, Android SDK Platform 35 and Build
Tools 35.0.0. Set `ANDROID_HOME` to the SDK. The build requires a new
absolute output directory and uses no downloaded app dependencies.

```bash
out=$(mktemp -d)
bash mobile/android/build.sh "$out/build"
tools="$ANDROID_HOME/build-tools/35.0.0"
"$tools/apksigner" sign --ks "$SIGNING_KEYSTORE" --out "$out/leanstack.apk" \
  "$out/build/leanstack-unsigned.apk"
"$tools/apksigner" verify --verbose --print-certs "$out/leanstack.apk"
```

Use an authorized signing key for distribution. Keep it outside the
checkout and allow the signer to prompt. Verify the expected signer
fingerprint before installing. Keep the same signer for upgrades.

The [integration check](../../tests/integration/android.py) uses a clean,
unlocked, disposable Android 15 AVD named `ui03` with a secure screen lock.
Use English, the hardware keyboard with the on-screen keyboard hidden,
and a portrait display (tested at 900 × 2040, 285 dpi). Use no personal
account. Put the SDK platform tools and build tools on PATH.

```bash
. ./devtools/.venv/bin/activate
export PATH="$ANDROID_HOME/platform-tools:$ANDROID_HOME/build-tools/35.0.0:$PATH"
export ANDROID_SERIAL=emulator-5580
export TMPDIR=$(mktemp -d "$HOME/.ls.XXXXXX")
umask 022
python3 tests/integration/android.py
```

The check creates a disposable signing key and a real local fleet store.
First it installs the production manifest and verifies TLS refusal.
A temporary test copy then trusts only a generated lab certificate and
allows inspection of its own files. Never distribute that build.
The fixture uses synthetic host claims and reports, removes the app and
closes the loopback forward. Dispose of the test AVD afterward.
