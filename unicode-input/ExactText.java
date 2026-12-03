import java.io.DataInputStream;
import java.io.IOException;
import java.lang.reflect.Constructor;
import java.lang.reflect.Method;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.CodingErrorAction;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.List;

/** A single-use, package- and form-bound Unicode text setter for ADB shell. */
public final class ExactText {
    private static final String PACKAGE = "com.gkid.crazyrope";
    private static final String EDIT_ID = PACKAGE + ":id/edit_text";
    private static final String USER_PARENT = PACKAGE + ":id/et_sports_no";
    private static final String PASS_PARENT = PACKAGE + ":id/et_sports_pwd";
    private static final int MAX_TEXT_BYTES = 8192;
    private static Class<?> nodeClass;

    private ExactText() {}

    public static void main(String[] args) {
        Object automation = null;
        Object worker = null;
        boolean connected = false;
        boolean success = false;
        boolean probe = args.length == 1 && "--probe".equals(args[0]);
        String user = null;
        String value = null;
        try {
            if (args.length != 0 && !probe) {
                throw new IOException();
            }
            if (!probe) {
                DataInputStream in = new DataInputStream(System.in);
                if (in.readInt() != 0x54585431) {
                    throw new IOException();
                }
                user = readText(in, 64);
                if (!user.matches("[0-9]{1,64}")) {
                    throw new IOException();
                }
                value = readText(in, MAX_TEXT_BYTES);
                if (in.read() != -1) {
                    throw new IOException();
                }
            }

            if (((Integer) Class.forName("android.os.Process")
                    .getMethod("myUid").invoke(null)).intValue() != 2000) {
                throw new IOException();
            }
            Class<?> threadClass = Class.forName("android.os.HandlerThread");
            Class<?> looperClass = Class.forName("android.os.Looper");
            // API 35 AccessibilityInteractionClient also binds a Handler to
            // the main Looper, including when initialized on the worker.
            // app_process does not prepare that Looper on behalf of main().
            if (looperClass.getMethod("getMainLooper").invoke(null) == null) {
                looperClass.getMethod("prepareMainLooper").invoke(null);
            }
            Class<?> connectionClass = Class.forName("android.app.UiAutomationConnection");
            Class<?> connectionInterface = Class.forName("android.app.IUiAutomationConnection");
            Class<?> automationClass = Class.forName("android.app.UiAutomation");
            worker = threadClass.getConstructor(String.class).newInstance("ExactTextOnce");
            threadClass.getMethod("start").invoke(worker);
            Object looper = threadClass.getMethod("getLooper").invoke(worker);
            Object connection = connectionClass.getConstructor().newInstance();
            Constructor<?> ctor = automationClass.getConstructor(looperClass, connectionInterface);
            automation = ctor.newInstance(looper, connection);
            int retainServices = automationClass.getField(
                    "FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES").getInt(null);
            automationClass.getMethod("connect", int.class).invoke(automation, retainServices);
            connected = true;
            Object serviceInfo = automationClass.getMethod("getServiceInfo").invoke(automation);
            if (serviceInfo == null) {
                throw new IOException();
            }
            java.lang.reflect.Field flags = serviceInfo.getClass().getField("flags");
            flags.setInt(serviceInfo, flags.getInt(serviceInfo) | 0x10);
            automationClass.getMethod("setServiceInfo", serviceInfo.getClass())
                    .invoke(automation, serviceInfo);

            if (probe) {
                success = true;
            } else {
                nodeClass = Class.forName("android.view.accessibility.AccessibilityNodeInfo");
                Object root = automationClass.getMethod("getRootInActiveWindow").invoke(automation);
                // Reacquire a fresh tree after checking the original form. Never reuse
                // coordinates or infer an editable field from proximity or display text.
                passwordTarget(root, user);
                root = automationClass.getMethod("getRootInActiveWindow").invoke(automation);
                Object target = passwordTarget(root, user);
                if (!bool(target, "refresh")) {
                    throw new IOException();
                }
                verifyPassword(target);
                Class<?> bundleClass = Class.forName("android.os.Bundle");
                Object arguments = bundleClass.getConstructor().newInstance();
                String argumentKey = (String) nodeClass.getField(
                        "ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE").get(null);
                bundleClass.getMethod("putCharSequence", String.class, CharSequence.class)
                        .invoke(arguments, argumentKey, value);
                int action = nodeClass.getField("ACTION_SET_TEXT").getInt(null);
                Method perform = nodeClass.getMethod("performAction", int.class, bundleClass);
                // Exactly one mutating call. An ambiguous result must never be retried.
                success = Boolean.TRUE.equals(perform.invoke(target, action, arguments));
            }
        } catch (Throwable ignored) {
            // Errors must never include credentials, UI contents, exceptions or traces.
            success = false;
        } finally {
            user = null;
            value = null;
            if (automation != null && connected) {
                try {
                    automation.getClass().getMethod("disconnect").invoke(automation);
                } catch (Throwable ignored) {
                    success = false;
                }
            }
            if (worker != null) {
                try {
                    worker.getClass().getMethod("quitSafely").invoke(worker);
                } catch (Throwable ignored) {
                    success = false;
                }
            }
        }
        System.out.println(success ? (probe ? "TXT_PROBE_OK" : "TXT_OK") : "TXT_FAILED");
        System.out.flush();
        System.exit(success ? 0 : 1);
    }

    private static String readText(DataInputStream in, int maximum) throws IOException {
        int length = in.readInt();
        if (length < 1 || length > maximum) {
            throw new IOException();
        }
        byte[] bytes = new byte[length];
        try {
            in.readFully(bytes);
            String result = StandardCharsets.UTF_8.newDecoder()
                    .onMalformedInput(CodingErrorAction.REPORT)
                    .onUnmappableCharacter(CodingErrorAction.REPORT)
                    .decode(ByteBuffer.wrap(bytes)).toString();
            for (int offset = 0; offset < result.length();) {
                int cp = result.codePointAt(offset);
                if (Character.isISOControl(cp) || (cp >= 0xD800 && cp <= 0xDFFF)) {
                    throw new IOException();
                }
                offset += Character.charCount(cp);
            }
            return result;
        } catch (CharacterCodingException ignored) {
            throw new IOException();
        } finally {
            Arrays.fill(bytes, (byte) 0);
        }
    }

    private static Object passwordTarget(Object root, String expectedUser) throws Exception {
        if (root == null || !PACKAGE.equals(text(root, "getPackageName"))) {
            throw new IOException();
        }
        List<?> userContainers = find(root, USER_PARENT);
        List<?> passContainers = find(root, PASS_PARENT);
        if (userContainers.size() != 1 || passContainers.size() != 1) {
            throw new IOException();
        }
        Object username = null;
        Object password = null;
        int visibleEdits = 0;
        for (Object candidate : find(root, EDIT_ID)) {
            if (!bool(candidate, "isVisibleToUser")) {
                continue;
            }
            visibleEdits++;
            if (!PACKAGE.equals(text(candidate, "getPackageName"))
                    || !"android.widget.EditText".equals(text(candidate, "getClassName"))
                    || !bool(candidate, "isEnabled") || !bool(candidate, "isEditable")) {
                throw new IOException();
            }
            if (hasAncestor(candidate, USER_PARENT) && !bool(candidate, "isPassword")) {
                if (username != null) {
                    throw new IOException();
                }
                username = candidate;
            } else if (hasAncestor(candidate, PASS_PARENT)) {
                if (password != null) {
                    throw new IOException();
                }
                verifyPassword(candidate);
                password = candidate;
            } else {
                throw new IOException();
            }
        }
        if (visibleEdits != 2 || username == null || password == null
                || !expectedUser.equals(text(username, "getText"))) {
            throw new IOException();
        }
        Object focus = nodeClass.getMethod("findFocus", int.class).invoke(root, 1);
        if (focus == null || !password.equals(focus)) {
            throw new IOException();
        }
        return password;
    }

    private static void verifyPassword(Object node) throws Exception {
        if (!PACKAGE.equals(text(node, "getPackageName"))
                || !EDIT_ID.equals(text(node, "getViewIdResourceName"))
                || !"android.widget.EditText".equals(text(node, "getClassName"))
                || !bool(node, "isEnabled") || !bool(node, "isVisibleToUser")
                || !bool(node, "isEditable") || !bool(node, "isPassword")
                || !bool(node, "isFocused") || !hasAncestor(node, PASS_PARENT)) {
            throw new IOException();
        }
    }

    private static boolean hasAncestor(Object node, String resourceId) throws Exception {
        Object parent = node;
        for (int depth = 0; depth < 16; depth++) {
            parent = nodeClass.getMethod("getParent").invoke(parent);
            if (parent == null) {
                return false;
            }
            if (!PACKAGE.equals(text(parent, "getPackageName"))) {
                return false;
            }
            if (resourceId.equals(text(parent, "getViewIdResourceName"))) {
                return true;
            }
        }
        return false;
    }

    private static List<?> find(Object root, String id) throws Exception {
        Object result = nodeClass.getMethod("findAccessibilityNodeInfosByViewId", String.class)
                .invoke(root, id);
        if (!(result instanceof List<?>)) {
            throw new IOException();
        }
        return (List<?>) result;
    }

    private static boolean bool(Object node, String method) throws Exception {
        return Boolean.TRUE.equals(nodeClass.getMethod(method).invoke(node));
    }

    private static String text(Object node, String method) throws Exception {
        Object result = nodeClass.getMethod(method).invoke(node);
        return result == null ? "" : result.toString();
    }
}
