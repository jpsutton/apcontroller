#!/bin/sh
# Regenerate backend/apctl/resources/oui.tsv.gz, the MAC vendor table the
# controller uses for the Clients page.
#
# Source: Wireshark's manuf file, generated weekly from the IEEE MA-L/MA-M/
# MA-S registries. Run this occasionally (not more than weekly) and commit
# the result; builds never download it.
#
# Output lines: <prefix hex>/<bits> TAB <vendor name>, e.g. "0017F2/24	Apple, Inc."
set -eu
cd "$(dirname "$0")/.."

URL=https://www.wireshark.org/download/automated/data/manuf.gz
OUT=backend/apctl/resources/oui.tsv.gz
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT

curl -fsSL "$URL" | gzip -dc > "$TMP"

# Columns: block[/bits] TAB short TAB long. Keep the long registry name,
# falling back to the short one; normalise whitespace.
awk -F '\t' '
	/^#/ || NF < 2 { next }
	{
		block = $1; gsub(/[ \t]+$/, "", block)
		bits = 24
		if (index(block, "/")) { split(block, b, "/"); block = b[1]; bits = b[2] + 0 }
		hex = toupper(block); gsub(/[^0-9A-F]/, "", hex)
		hex = substr(hex, 1, bits / 4)
		if (length(hex) != bits / 4) next
		name = (NF >= 3 && $3 != "") ? $3 : $2
		gsub(/[\t\r\n]+/, " ", name); gsub(/^ +| +$/, "", name); gsub(/  +/, " ", name)
		if (name == "") next
		print hex "/" bits "\t" name
	}' "$TMP" | LC_ALL=C sort -u | gzip -9n > "$OUT"

echo "$OUT: $(gzip -dc "$OUT" | wc -l) prefixes"
