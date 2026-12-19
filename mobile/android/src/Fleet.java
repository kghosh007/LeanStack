package dev.leanstack.fleet;

import android.util.JsonReader;
import android.util.JsonToken;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.StringReader;
import java.net.URL;

import javax.net.ssl.HttpsURLConnection;

import static java.nio.charset.StandardCharsets.UTF_8;

/** The operator-only subset of fleet v1. No credentials or controller diagnostics enter the UI. */
final class Fleet {
    static final String HEALTH = "watcher:status";
    static final String POOL = "site:pool";

    /** Require a typed field instead of accepting Android JSON's numeric and string coercions. */
    static void require(boolean valid) throws IOException {
        if (!valid) throw new IOException();
    }

    /** Read the bounded, shallow response schema. Reject duplicate names and lossy numeric conversion. */
    private static JSONObject parse(JsonReader reader, boolean top) throws Exception {
        JSONObject result = new JSONObject();
        reader.beginObject();
        while (reader.hasNext()) {
            String name = reader.nextName();
            require(!result.has(name));
            if (top && name.equals("scopes")) {
                JSONArray list = new JSONArray();
                reader.beginArray();
                while (reader.hasNext()) {
                    require(list.length() < 512);
                    list.put(parse(reader, false));
                }
                reader.endArray();
                result.put(name, list);
            } else {
                switch (reader.peek()) {
                    case NUMBER:
                        String number = reader.nextString();
                        require(number.matches("0|[1-9][0-9]{0,18}"));
                        result.put(name, Long.parseLong(number));
                        break;
                    case STRING: result.put(name, reader.nextString()); break;
                    case BOOLEAN: result.put(name, reader.nextBoolean()); break;
                    case NULL: reader.nextNull(); result.put(name, JSONObject.NULL); break;
                    default: throw new IOException();
                }
            }
        }
        reader.endObject();
        return result;
    }

    /** Perform one TLS POST with no redirects. Only acknowledged API refusals have a status code. */
    static JSONObject post(JSONObject device, String method, JSONObject body) throws Exception {
        HttpsURLConnection connection = (HttpsURLConnection) new URL(
                device.getString("origin") + "/v1/" + method).openConnection();
        try {
            connection.setInstanceFollowRedirects(false);
            connection.setUseCaches(false);
            connection.setConnectTimeout(8000);
            connection.setReadTimeout(10000);
            connection.setRequestMethod("POST");
            connection.setRequestProperty("Content-Type", "application/json");
            connection.setRequestProperty("Authorization", "Bearer " + device.getString("token"));
            byte[] bytes = body.toString().getBytes(UTF_8);
            connection.setDoOutput(true);
            connection.setFixedLengthStreamingMode(bytes.length);
            try (OutputStream out = connection.getOutputStream()) {
                out.write(bytes);
            }
            int status = connection.getResponseCode();
            require(status == 200 || status == 401 || status == 403 || status == 409);
            ByteArrayOutputStream response = new ByteArrayOutputStream();
            try (InputStream in = status == 200 ? connection.getInputStream() : connection.getErrorStream()) {
                require(in != null);
                byte[] buffer = new byte[4096];
                int count;
                while ((count = in.read(buffer)) != -1) {
                    require(response.size() + count <= 65536);
                    response.write(buffer, 0, count);
                }
            }
            try (JsonReader reader = new JsonReader(new StringReader(response.toString("UTF-8")))) {
                JSONObject result = parse(reader, true);
                require(reader.peek() == JsonToken.END_DOCUMENT && Long.valueOf(1).equals(result.get("api")));
                if (status != 200) {
                    String reason = result.getString("error");
                    require(result.length() == 2 && (status == 401 && reason.equals("unauthorized")
                            || status == 403 && reason.equals("denied")
                            || status == 409 && reason.matches("stale|version_changed|conflict")));
                    throw new Refusal(status);
                }
                require(!result.has("error") && body.getString("host").equals(result.get("host"))
                        && result.get("stale") instanceof Boolean && result.get("version") instanceof String
                        && result.getString("version").matches("[a-f0-9]{40}"));
                return result;
            }
        } finally {
            connection.disconnect();
        }
    }

    /** Require a valid registration and one supported operation. */
    static String action(JSONObject row) throws Exception {
        require(row.get("site") instanceof Long && row.getLong("site") > 0);
        Object action = row.get("action");
        require(HEALTH.equals(action) || POOL.equals(action));
        return (String) action;
    }

    /** Validate a result against the requested ID and, when available, the entire original proposal. */
    static boolean receipt(JSONObject row, String id, JSONObject proposal) throws Exception {
        require(id.equals(row.get("operation")) && row.get("updated") instanceof Long);
        String action = action(row);
        Object workers = row.get("workers");
        require(HEALTH.equals(action) ? workers == JSONObject.NULL :
                workers instanceof Long && (Long) workers > 0 && (Long) workers <= 999999999);
        if (proposal != null) {
            for (String field : new String[]{"host", "site", "action", "version", "workers"}) {
                require(row.get(field).toString().equals(proposal.get(field).toString()));
            }
        }
        String state = row.getString("state");
        Object observed = row.get("observed");
        require(state.matches("pending|running|succeeded|review|failed|conflict|cancelled|busy"));
        if (state.equals("succeeded")) {
            require(POOL.equals(action) ? workers.equals(observed) :
                    observed instanceof String && observed.toString().matches("ready|degraded|unknown"));
        } else {
            require(observed == JSONObject.NULL);
        }
        boolean active = state.equals("pending") || state.equals("running");
        String guidance = active ? "poll" : state.equals("succeeded") ? "none" :
                state.equals("busy") ? "new_request" : "review";
        require(guidance.equals(row.get("retry")));
        return active;
    }

    /** A fixed HTTP classification lets the activity distinguish denial from an unknown outcome. */
    static final class Refusal extends IOException {
        private static final long serialVersionUID = 1L;
        final int code;

        /** Retain only the response status. */
        Refusal(int status) { code = status; }
    }
}
