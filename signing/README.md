# Signing keys

Every converted APK is re-signed (the original pack's key isn't available). The key you use is
**kept out of git** on purpose — supply it one of two ways:

| Where it runs | How the server finds the key |
|---|---|
| Local (`python server.py`) | put the `.p12` at `signing/ports.p12`, or point `MOTO_KEYSTORE` at it |
| Docker / cloud host | set `MOTO_KEYSTORE_B64` to the base64 of the `.p12`, plus `MOTO_KS_ALIAS` / `MOTO_KS_PASS` |

```bash
base64 -w0 ports.p12        # Linux
base64 -i ports.p12         # macOS
```

No key at all → the signer falls back to the Android debug key. Fine for testing, but then every
rebuild has a different key from the last one and Android makes you uninstall first.

Whichever key you pick, **stay with it**: Android only installs a new build over an old one when both
are signed with the same key.

## Making your own key

Any PKCS#12 works. With `keytool` (ships with the JDK):

```bash
keytool -genkeypair -keystore ports.p12 -storetype PKCS12 -alias moto -storepass moto \
  -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=Moto Pack Studio"
```

then run with `MOTO_KS_ALIAS=moto MOTO_KS_PASS=moto`.
