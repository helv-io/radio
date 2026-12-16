#!/bin/sh
# Build the Radio webOS ipk without the LG SDK: an ar archive of
# debian-binary, control.tar.gz and data.tar.gz (package format 2).
# The web app goes under usr/palm/applications, the proxy service under
# usr/palm/services, and packageinfo.json lists both so Luna registers the service.
set -eu
cd "$(dirname "$0")"
ID=$(python3 -c 'import json; print(json.load(open("appinfo.json"))["id"])')
VERSION=$(python3 -c 'import json; print(json.load(open("appinfo.json"))["version"])')
VENDOR=$(python3 -c 'import json; print(json.load(open("appinfo.json"))["vendor"])')
TITLE=$(python3 -c 'import json; print(json.load(open("appinfo.json"))["title"])')
SVC="$ID.service"
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
APP="$STAGE/data/usr/palm/applications/$ID"
SVCDIR="$STAGE/data/usr/palm/services/$SVC"
PKG="$STAGE/data/usr/palm/packages/$ID"
mkdir -p "$STAGE/ctrl" "$APP" "$SVCDIR" "$PKG" dist
cp appinfo.json index.html icon.png largeIcon.png splash.png "$APP/"
cp service/package.json service/services.json service/service.js service/proxy.js "$SVCDIR/"
cp ../android/assets/tv-nav.js "$SVCDIR/tv-nav.js"
cp service/elevate-service "$SVCDIR/"
chmod 755 "$SVCDIR/elevate-service"
cat > "$PKG/packageinfo.json" << JSON
{
  "id": "$ID",
  "version": "$VERSION",
  "app": "$ID",
  "services": [
    "$SVC"
  ],
  "loc_name": "$TITLE",
  "vendor": "$VENDOR",
  "package_format_version": 2
}
JSON
cat > "$STAGE/ctrl/control" << CTL
Package: $ID
Version: $VERSION
Section: misc
Priority: optional
Architecture: all
Maintainer: $VENDOR
Description: $TITLE
webOS-Package-Format-Version: 2
webOS-Packager-Version: 1.0.0
CTL
tar -C "$STAGE/ctrl" -czf "$STAGE/control.tar.gz" control
tar -C "$STAGE/data" -czf "$STAGE/data.tar.gz" usr
printf '2.0\n' > "$STAGE/debian-binary"
OUT="dist/${ID}_${VERSION}_all.ipk"
rm -f "$OUT"
if command -v ar >/dev/null 2>&1; then
  ar r "$OUT" "$STAGE/debian-binary" "$STAGE/control.tar.gz" "$STAGE/data.tar.gz"
else
  python3 - "$OUT" "$STAGE" << 'PY'
import sys, os
out, stage = sys.argv[1], sys.argv[2]
def entry(name, data):
    hdr = ("%-16s%-12d%-6d%-6d%-8s%-10d" % (name, 0, 0, 0, "100644", len(data))).encode() + b"\x60\n"
    return hdr + data + (b"\n" if len(data) % 2 else b"")
with open(out, "wb") as f:
    f.write(b"!<arch>\n")
    for n in ("debian-binary", "control.tar.gz", "data.tar.gz"):
        f.write(entry(n, open(os.path.join(stage, n), "rb").read()))
PY
fi
echo "$OUT"
