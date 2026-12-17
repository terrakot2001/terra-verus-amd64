#!/usr/bin/env bash
set -Eeuo pipefail
[[ $(id -u) != 0 && $(uname -m) == x86_64 ]] || { echo 'Run as desktop user on x86_64, not root'; exit 1; }
for c in python3 curl sha256sum; do command -v "$c" >/dev/null || { echo "Missing: $c"; exit 1; }; done
grep -qw avx2 /proc/cpuinfo
base="$HOME/.local/share/terra-verus-amd64"
mkdir -p "$base"
[[ ! -e "$base/ccminer" ]] || { echo 'Existing ccminer kept unchanged'; exit 0; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsSL https://api.github.com/repos/Oink70/ccminer-verus/releases/tags/v3.8.4-vh2.3-oink -o "$tmp/release.json"
python3 - "$tmp/release.json" "$tmp" "${ASSET:-}" <<'PY'
import json,sys,pathlib,re
r=json.load(open(sys.argv[1])); p=pathlib.Path(sys.argv[2])
a=[x for x in r['assets'] if re.search('avx2',x['name'],re.I) and not re.search('win|exe|arm|sha|sig|zip|tar',x['name'],re.I)]
if sys.argv[3]: a=[x for x in a if x['name']==sys.argv[3]]
if len(a)!=1:
 print('Choose exact Linux AVX2 binary with ASSET=... from:',*[x['name'] for x in r['assets']],sep='\n'); sys.exit(1)
x=a[0]; d=x.get('digest') or ''
if not re.fullmatch('sha256:[0-9a-f]{64}',d): sys.exit('No upstream SHA256 digest; refusing download')
p.joinpath('url').write_text(x['browser_download_url'])
p.joinpath('digest').write_text(d[7:]+'  miner\n')
PY
curl -fsSL "$(cat "$tmp/url")" -o "$tmp/miner"
(cd "$tmp"; sha256sum -c digest)
chmod 755 "$tmp/miner"
install -m 755 "$tmp/miner" "$base/ccminer"
echo 'Miner downloaded and SHA256 verified. Run bash install.sh to configure; no service started.'
