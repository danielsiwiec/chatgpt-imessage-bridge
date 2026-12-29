#!/bin/bash
# All fixtures are synthetic. Never start or enroll the app from here.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -B -m unittest discover -s scripts -p 'test_*.py'
python3 -B -m unittest discover -s bridge/reader/tests
node relay/scripts/build.mjs --check
node relay/events-test.mjs
node relay/stream-test.mjs
node relay/v2-reads-test.mjs
node relay/v2-sends-test.mjs
node relay/v2-test.mjs
node relay/sms-test.mjs
if [[ "$(uname -s)" != Darwin ]]; then
    node relay/test.mjs
    echo 'Reader and relay complete. Run on macOS for Swift and app checks.'
    exit 0
fi

temp=$(mktemp -d)
trap 'rm -rf "$temp"' EXIT
compile() {
    /usr/bin/xcrun --sdk macosx swiftc -swift-version 5 -parse-as-library \
        -module-cache-path "$temp/cache" "$@"
}
compile bridge/Sources/Lookup.swift bridge/Tests/LookupTests.swift -o "$temp/LookupTests"
"$temp/LookupTests"
for test in DraftTests InboxTests RelayTests; do
    compile bridge/Sources/{Relay,Drafts,Files}.swift "bridge/Tests/$test.swift" -o "$temp/$test"
done
"$temp/DraftTests"
"$temp/InboxTests"
# Only synthetic fixtures read the SMS settings in this temporary directory.
compile bridge/Sources/{Relay,Drafts,Files}.swift bridge/Tests/SMSTests.swift -o "$temp/SMSTests"
"$temp/SMSTests" disabled
printf '05551\n' > "$temp/sms-short-code"
"$temp/SMSTests"
printf '1\n' > "$temp/allow-sms"
"$temp/SMSTests" disabled
rm "$temp/sms-short-code"
"$temp/SMSTests" general
compile bridge/Sources/{Relay,Drafts,Files}.swift bridge/Tests/FileTests.swift -o "$temp/FileTests"
"$temp/FileTests"
node relay/test.mjs --swift "$temp/RelayTests"
rm "$temp/allow-sms"
scripts/bridge test-build
