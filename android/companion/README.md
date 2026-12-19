# OpenShrimp Companion

Production Android companion app for OpenShrimp.

Its first feature forwards opaque USB HID reports between a locally attached USB FIDO security key and an OpenShrimp security-key relay session. It does not implement WebAuthn or CTAP, does not access Android Credential Manager, and does not log HID payloads.

## Flow

1. Pair this app with OpenShrimp using `/pair`.
2. Start forwarding from `/security_key` or the VNC Mini App.
3. Tap the push notification, or open the app and tap `Find pending session`.
4. Confirm Android device credentials.
5. Approve Android USB permission if prompted.
6. Touch the security key when Chromium in the VM asks for user presence.

Forwarding runs as a foreground service and stops on relay close, timeout, USB failure, or user stop.

The manual one-time WebSocket URL field remains as an advanced fallback while push delivery is being rolled out.

## Build

You need JDK 17 and the Android SDK with platform 36. Gradle comes with the project through the wrapper. Point the build at the SDK, either with `sdk.dir=/path/to/android-sdk` in `local.properties` (gitignored) or with `ANDROID_HOME`, and if `java` on your `PATH` is not 17, set `JAVA_HOME` to a JDK 17. Then run:

```bash
./gradlew testDebugUnitTest assembleDebug
```

The APK lands in `app/build/outputs/apk/debug/`.

FCM push notifications require Firebase configuration in the APK. The app compiles without that configuration, but pairing will store no push token and the server will fall back to manual app-open polling.

## Security Notes

- Every forwarding run requires Android device credential confirmation before the foreground service starts.
- The phone sends the relay `approved` control message only after local confirmation.
- Push payloads contain only routing metadata (`server_id` and `session_id`), never relay URLs or bearer tokens.
- The app does not store manual relay URLs because they contain short-lived bearer tokens.
- V1 relies on TLS to the OpenShrimp server. End-to-end encryption is planned for Phase 5.
