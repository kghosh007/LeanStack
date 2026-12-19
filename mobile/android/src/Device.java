package dev.leanstack.fleet;

import android.content.Context;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.AtomicFile;

import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.net.URI;
import java.security.GeneralSecurityException;
import java.security.KeyStore;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.Arrays;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.spec.GCMParameterSpec;

import static java.nio.charset.StandardCharsets.UTF_8;

/** One non-exportable wrapping key protects the device bearer, origin and last proposal together. */
final class Device {
    private static final String ALIAS = "fleet-v1";
    private final AtomicFile file;
    private final KeyStore store;

    /** Open this installation's private, non-backed-up state on the serial worker. */
    Device(Context context) throws GeneralSecurityException, IOException {
        file = new AtomicFile(new File(context.getNoBackupFilesDir(), "device"));
        store = KeyStore.getInstance("AndroidKeyStore");
        store.load(null);
    }

    /** Encode random bytes or the public credential fingerprint as lowercase hex. */
    private static String hex(byte[] bytes) {
        StringBuilder out = new StringBuilder();
        for (byte b : bytes) out.append(String.format(java.util.Locale.ROOT, "%02x", b & 255));
        return out.toString();
    }

    /** Generate a fresh device credential or a 128-bit operation ID. */
    static String random(int length) {
        byte[] bytes = new byte[length];
        new SecureRandom().nextBytes(bytes);
        return hex(bytes);
    }

    /** Pair a new key with one HTTPS origin. Never overwrite a previously paired identity. */
    JSONObject pair(String origin) throws Exception {
        URI uri = new URI(origin);
        if (!"https".equals(uri.getScheme()) || uri.getHost() == null || uri.getUserInfo() != null
                || !uri.getRawPath().isEmpty() || uri.getQuery() != null || uri.getFragment() != null
                || uri.getPort() == 0 || uri.getPort() > 65535 || origin.endsWith(":")
                || origin.length() > 255 || file.getBaseFile().exists() || store.containsAlias(ALIAS)) {
            throw new IllegalArgumentException();
        }
        KeyGenerator generator = KeyGenerator.getInstance("AES", "AndroidKeyStore");
        generator.init(new KeyGenParameterSpec.Builder(ALIAS,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setKeySize(256).setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setUnlockedDeviceRequired(true).build());
        generator.generateKey();
        JSONObject state = new JSONObject().put("origin", origin).put("token", random(32));
        save(state);
        return state;
    }

    /** Return only the public pin used by lsctl fleet operator. */
    static String pin(JSONObject state) throws Exception {
        byte[] token = state.getString("token").getBytes(UTF_8);
        return "sha256:" + hex(MessageDigest.getInstance("SHA-256").digest(token));
    }

    /** Decrypt a complete local record. A missing or invalid key never implies a new identity. */
    JSONObject load() throws Exception {
        if (!file.getBaseFile().exists() && !store.containsAlias(ALIAS)) return null;
        byte[] bytes = file.readFully();
        if (bytes.length < 28) throw new IOException();
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, store.getKey(ALIAS, null),
                new GCMParameterSpec(128, Arrays.copyOf(bytes, 12)));
        return new JSONObject(new String(cipher.doFinal(bytes, 12, bytes.length - 12), UTF_8));
    }

    /** Commit an authenticated snapshot before transport. Read it back to detect failed publication. */
    void save(JSONObject state) throws Exception {
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, store.getKey(ALIAS, null));
        byte[] sealed = cipher.doFinal(state.toString().getBytes(UTF_8));
        if (cipher.getIV().length != 12) throw new GeneralSecurityException();
        FileOutputStream out = file.startWrite();
        try {
            out.write(cipher.getIV());
            out.write(sealed);
            file.finishWrite(out);
        } catch (IOException error) {
            file.failWrite(out);
            throw error;
        }
        if (!state.toString().equals(load().toString())) throw new IOException();
    }

    /** Remove the local identity only. Remote revocation belongs to the controller owner. */
    void forget() throws GeneralSecurityException {
        store.deleteEntry(ALIAS);
        file.delete();
    }
}
