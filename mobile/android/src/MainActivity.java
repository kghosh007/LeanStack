package dev.leanstack.fleet;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.KeyguardManager;
import android.graphics.Insets;
import android.graphics.Typeface;
import android.os.Bundle;
import android.text.InputType;
import android.view.View;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.Date;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Native operator console. All credential use, durable writes and HTTP calls are serialized. */
public final class MainActivity extends Activity {
    private static final ExecutorService WORK = Executors.newSingleThreadExecutor();
    private static final int INK = 0xff261f1b;
    private static final int RUST = 0xffac3706;
    private static final int GREEN = 0xff096649;
    private LinearLayout panel;
    private boolean busy;

    /** Keep screenshots and task previews private and reconcile saved work after recreation. */
    @Override protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        ScrollView scroll = new ScrollView(this);
        scroll.setOnApplyWindowInsetsListener((view, insets) -> {
            Insets bars = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom);
            return insets;
        });
        panel = new LinearLayout(this);
        panel.setOrientation(LinearLayout.VERTICAL);
        int pad = Math.round(22 * getResources().getDisplayMetrics().density);
        panel.setPadding(pad, pad, pad, pad);
        scroll.addView(panel);
        setContentView(scroll);
        run("open", "", "", null);
    }

    /** Add a heading, result or instruction to the current screen. */
    private TextView text(String value, int size, int color) {
        TextView line = new TextView(this);
        line.setText(value);
        line.setTextSize(size);
        line.setTextColor(color);
        if (size >= 20) line.setTypeface(Typeface.DEFAULT_BOLD);
        line.setPadding(0, 12, 0, 12);
        panel.addView(line);
        return line;
    }

    /** Add a private field. No credential ever passes through an input method. */
    private EditText field(String hint, String value, boolean numeric) {
        EditText input = new EditText(this);
        input.setSingleLine();
        input.setHint(hint);
        input.setText(value);
        input.setSaveEnabled(false);
        input.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS);
        input.setInputType(numeric ? InputType.TYPE_CLASS_NUMBER :
                InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
        panel.addView(input);
        return input;
    }

    /** Add a native action with a single accessible label. */
    private void button(String label, View.OnClickListener click) {
        Button control = new Button(this);
        control.setText(label);
        control.setAllCaps(false);
        control.setTextColor(INK);
        control.setOnClickListener(click);
        panel.addView(control);
    }

    /** Start a new screen with a fixed application identity and no cached permission controls. */
    private void header(String title) {
        panel.removeAllViews();
        text("LEANSTACK    /    FLEET", 14, RUST).setLetterSpacing(0.12f);
        text(title, 26, INK);
        ((ScrollView) panel.getParent()).scrollTo(0, 0);
    }

    /** Require an explicit decision before erasing the key or submitting a mutation. */
    private void confirm(String title, String message, String label, Runnable accepted) {
        new AlertDialog.Builder(this).setTitle(title).setMessage(message)
                .setNegativeButton("Cancel", null)
                .setPositiveButton(label, (dialog, which) -> accepted.run()).show();
    }

    /** Only an explicit reset can discard an unreadable vault or an outstanding ID. */
    private void forget() {
        button("Forget device", v -> confirm("Remove this identity?",
                "Save your operation ID and revoke this device on the controller first. Local removal cannot cancel work.",
                "Forget", () -> run("forget", "", "", null)));
    }

    /** Pair once, with a public origin and a credential generated inside the app. */
    private void setup(String message) {
        header("Connect a device");
        if (!message.isEmpty()) text(message, 16, RUST);
        text("Enter your private HTTPS controller. Only the public pin goes to your administrator.", 16, INK);
        EditText url = field("https://fleet.example.org", "", false);
        button("Create device identity", v -> run("pair", url.getText().toString().trim(), "", null));
    }

    /** Collect only safe UI data on the worker. Never retain the bearer in the view hierarchy. */
    private static final class Screen {
        String origin = "", pin = "", host = "", notice = "", result = "";
        JSONObject last;
        JSONObject capabilities;
        boolean active, denied;
    }

    /** Run one command off the UI thread. No background service or automatic submission. */
    private void run(String command, String target, String id, JSONObject proposal) {
        if (busy) return;
        busy = true;
        header("Checking device…");
        WORK.execute(() -> {
            Screen screen = new Screen();
            try {
                Device device = new Device(getApplicationContext());
                if (command.equals("forget")) device.forget();
                if (!getSystemService(KeyguardManager.class).isDeviceSecure()) {
                    screen.denied = true;
                    screen.notice = "Set a secure Android screen lock and reopen Fleet.";
                } else {
                    JSONObject state = command.equals("pair") ? device.pair(target) : device.load();
                    if (state != null) {
                        screen.origin = state.getString("origin");
                        screen.pin = Device.pin(state);
                        screen.host = command.equals("pair") ? "" : target;
                        exchange(device, state, screen, command, id, proposal);
                    }
                }
            } catch (Fleet.Refusal refusal) {
                screen.capabilities = null;
                screen.result = "";
                screen.denied = refusal.code == 401;
                screen.notice = screen.denied ? "Device unrecognized or revoked. Verify the pin with the owner." :
                        refusal.code == 403 ? "Access denied or unknown ID. Check grants before retrying." :
                        "Conflict or stale build. Check status and review before another request.";
            } catch (Exception failure) {
                screen.capabilities = null;
                if (command.equals("pair") && (failure instanceof java.net.URISyntaxException
                        || failure instanceof IllegalArgumentException)) {
                    screen.notice = "Enter a valid HTTPS origin without a path.";
                } else if (screen.pin.isEmpty()) {
                    screen.denied = true;
                    screen.notice = "Device storage unavailable. Unlock the device and reopen Fleet.";
                } else {
                    screen.notice = "Unable to verify the result. Reconnect and check status before retrying.";
                }
            }
            runOnUiThread(() -> {
                if (isDestroyed() || isFinishing()) return;
                busy = false;
                show(screen);
            });
        });
    }

    /** Persist intent before POST. A lost reply can only be retried with the stored immutable proposal. */
    private void exchange(Device device, JSONObject state, Screen screen, String command,
                          String id, JSONObject proposal) throws Exception {
        screen.last = state.optJSONObject("last");
        screen.active = state.optBoolean("active", false);
        if (screen.last != null && screen.host.isEmpty()) screen.host = screen.last.getString("host");
        if (screen.host.isEmpty()) return;
        if (command.equals("submit")) {
            Fleet.require(!screen.active && proposal != null);
            state.put("last", proposal).put("active", true);
            device.save(state);
            screen.last = proposal;
            screen.active = true;
        }
        boolean submit = command.equals("submit") || command.equals("retry");
        boolean lookup = command.equals("lookup");
        if (submit || lookup || (screen.last != null && command.equals("open"))) {
            String operation = lookup ? id : screen.last.getString("operation");
            boolean current = screen.last != null && operation.equals(screen.last.getString("operation"));
            JSONObject request = new JSONObject().put("host", screen.host).put("operation", operation);
            if (submit) {
                Fleet.require(screen.active && screen.host.equals(screen.last.getString("host"))
                        && operation.equals(id));
                request = screen.last;
            }
            JSONObject row;
            try {
                row = Fleet.post(state, submit ? "submit" : "status", request);
            } catch (Fleet.Refusal failure) {
                // A first submission explicitly refused before acceptance has no outstanding effect.
                if (command.equals("submit")) {
                    state.put("active", false);
                    device.save(state);
                    screen.active = false;
                }
                throw failure;
            }
            boolean pending = Fleet.receipt(row, operation, current ? screen.last : null);
            if (current && screen.active && !pending) {
                state.put("active", false);
                device.save(state);
                screen.active = false;
            }
            screen.result = describe(row) + "\n" + row.getString("state")
                    + (row.isNull("observed") ? "" : " · Observed " + row.getString("observed"))
                    + (row.getBoolean("stale") ? " · Stale host" : "")
                    + (row.getString("retry").equals("review") ? "\nReview with the owner before submitting again." : "")
                    + "\n" + new Date(row.getLong("updated") * 1000L)
                    + "\nOperation " + operation + "\nBuild " + row.getString("version");
        }
        JSONObject caps = Fleet.post(state, "capabilities", new JSONObject().put("host", screen.host));
        Fleet.require(caps.get("contact") instanceof Long);
        JSONArray grants = caps.getJSONArray("scopes");
        Fleet.require(grants.length() > 0);
        for (int i = 0; i < grants.length(); i++) Fleet.action(grants.getJSONObject(i));
        screen.capabilities = caps;
    }

    /** Describe the immutable target and absolute worker count for confirmation and audit. */
    private static String describe(JSONObject job) {
        return job.optString("host") + " · Site " + job.optLong("site") + " · " +
                (Fleet.HEALTH.equals(job.optString("action")) ? "Check health" :
                        "PHP worker cap " + job.optInt("workers"));
    }

    /** Display only grants from the current response. A retry cannot edit the original request. */
    private void show(Screen screen) {
        if (screen.origin.isEmpty() && !screen.denied) {
            setup(screen.notice);
            return;
        }
        header(screen.host.isEmpty() ? "Device identity" : "Manage host");
        if (!screen.origin.isEmpty()) text(screen.origin, 15, INK);
        if (!screen.notice.isEmpty()) text(screen.notice, 16, RUST);
        if (!screen.result.isEmpty()) text(screen.result, 16, INK).setTextIsSelectable(true);
        if (screen.last != null && !screen.denied) {
            String host = screen.last.optString("host");
            String op = screen.last.optString("operation");
            text((screen.active ? "Unresolved · " : "Last request · ") + describe(screen.last) + "\n" + op,
                    15, screen.active ? RUST : INK).setTextIsSelectable(true);
            button("Check last status", v -> run("lookup", host, op, null));
            if (screen.active) button("Retry same request", v -> confirm("Retry original ID?",
                    describe(screen.last) + "\n" + op + "\nIf not already accepted, this may apply the change.",
                    "Retry", () -> run("retry", host, op, null)));
        }
        if (screen.capabilities != null) actions(screen);
        if (!screen.pin.isEmpty()) {
            text("Host access", 20, INK);
            EditText name = field("Enrolled host name", screen.host, false);
            button("Load permissions", v -> {
                String host = name.getText().toString().trim();
                if (host.matches("[a-z][a-z0-9_-]{0,62}")) run("discover", host, "", null);
                else name.setError("Enter the enrolled host name");
            });
            EditText audit = field("Operation ID", "", false);
            button("Look up receipt", v -> {
                String host = name.getText().toString().trim();
                String op = audit.getText().toString().trim();
                if (!host.matches("[a-z][a-z0-9_-]{0,62}")) name.setError("Enter the enrolled host name");
                else if (!op.matches("[a-f0-9]{32}")) audit.setError("Enter 32 lowercase hex characters");
                else run("lookup", host, op, null);
            });
            text("Public pin", 20, INK);
            text(screen.pin, 15, INK).setTextIsSelectable(true);
            text("Ask the owner to register this pin as a separate device operator.", 15, INK);
        }
        forget();
    }

    /** Build site-specific actions only for a fresh host with no unresolved proposal. */
    private void actions(Screen screen) {
        JSONObject caps = screen.capabilities;
        boolean stale = caps.optBoolean("stale", true)
                || System.currentTimeMillis() / 1000 - caps.optLong("contact") >= 300;
        text(screen.host + (stale ? " · Stale host" : " · Recent contact"), 20, stale ? RUST : GREEN);
        text("Build " + caps.optString("version").substring(0, 8) + " · " +
                new Date(caps.optLong("contact") * 1000L), 15, INK);
        if (stale || screen.active) return;
        JSONArray grants = caps.optJSONArray("scopes");
        for (int i = 0; i < grants.length(); i++) {
            JSONObject grant = grants.optJSONObject(i);
            boolean pool = Fleet.POOL.equals(grant.optString("action"));
            String title = "Site " + grant.optLong("site") + (pool ? " · Set worker cap" : " · Check health");
            button(title, v -> {
                if (!pool) {
                    review(screen, grant, null);
                    return;
                }
                EditText workers = new EditText(this);
                workers.setHint("Absolute PHP worker cap");
                workers.setInputType(InputType.TYPE_CLASS_NUMBER);
                AlertDialog form = new AlertDialog.Builder(this).setTitle(title).setView(workers)
                        .setNegativeButton("Cancel", null).setPositiveButton("Review", null).show();
                form.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(next -> {
                    String value = workers.getText().toString();
                    if (!value.matches("[1-9][0-9]{0,8}")) {
                        workers.setError("Enter 1 to 999999999");
                        return;
                    }
                    form.dismiss();
                    review(screen, grant, Integer.valueOf(value));
                });
            });
        }
    }

    /** Bind confirmation to host, registration, action, build and a single new identifier. */
    private void review(Screen screen, JSONObject grant, Integer workers) {
        try {
            String id = Device.random(16);
            JSONObject job = new JSONObject().put("host", screen.host).put("site", grant.getLong("site"))
                    .put("version", screen.capabilities.getString("version")).put("action", grant.getString("action"))
                    .put("workers", workers == null ? JSONObject.NULL : workers).put("operation", id);
            confirm("Review request", describe(job) + "\nBuild " + job.getString("version").substring(0, 8),
                    "Submit", () -> run("submit", screen.host, id, job));
        } catch (org.json.JSONException error) {
            header("Invalid request");
        }
    }
}
