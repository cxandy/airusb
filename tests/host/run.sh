#!/bin/sh
# Local AirPrint and AirPlay tests. No network credentials or USB devices needed.
set -eu
cd "$(dirname "$0")/../.."
C=components/usbip
T=tests/host
umask 077
out=$(mktemp -d "${TMPDIR:-/tmp}/airusb-tests.XXXXXXXX")
pid=
cleanup() {
    if [ -n "$pid" ]; then
        kill "$pid" 2>/dev/null || :
        wait "$pid" 2>/dev/null || :
    fi
    rm -rf "$out"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

echo "== Linux USB/IP discovery and speaker selection (offline)"
python3 -B "$T/test_usbip_connect.py"

echo "== AirPrint, IPP and ESC/P-R on loopback"
g++ -std=c++17 -O1 -Wall -Wextra -Werror -I "$C" "$T/airprint_host.cpp" \
    "$C/airprint_http.cpp" "$C/airprint_ipp.cpp" "$C/airprint_raster.cpp" "$C/airprint_raw.cpp" \
    -o "$out/airprint_host"
python3 "$T/test_airprint.py" "$out/airprint_host"

echo "== USB audio and sample conversion"
g++ -std=c++17 -Wall -Wextra -I "$C" -I "$T/stubs" "$T/test_airplay.cpp" "$C/uac_parse.cpp" -o "$out/test_airplay"
"$out/test_airplay"

echo "== Apple Lossless decoder vs ffmpeg"
for src in ag_dec dp_dec matrix_dec ALACBitUtilities EndianPortable; do
    gcc -O1 -I "$C" -c "$C/$src.c" -o "$out/$src.o"
done
g++ -std=c++17 -O1 -I "$C" -I "$T/stubs" -include cstring -include algorithm \
    "$T/test_alac.cpp" "$C/alac_wrap.cpp" "$C/ALACDecoder.cpp" "$out"/*.o -o "$out/test_alac"
python3 "$T/test_alac.py" "$out"
"$out/test_alac" "$(cat "$out/t_fmtp.txt")" "$out/t_pk.bin" "$out/t_out.pcm"
cmp "$out/t_out.pcm" "$out/t_ref.pcm"

echo "== AirPlay receiver on loopback"
# A fresh test pair isolates the test from any real receiver.
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$out/fixture.pem" 2>/dev/null
openssl pkey -in "$out/fixture.pem" -pubout -out "$out/public.pem"
build_receiver() {
    g++ -std=c++17 -O1 -I "$T/stubs" -I "$C" -include stdio.h -include cstring -include algorithm \
        -DAIRUSB_HOST_TEST "$@" \
        "$T/raop_host.cpp" "$C/raop.cpp" "$C/alac_wrap.cpp" "$C/ALACDecoder.cpp" "$out"/*.o \
        -lmbedcrypto -lpthread -o "$out/raop_host"
}
check_audio() {
    echo "-- sender $*"
    "$out/raop_host" 7 "$out/raop_out.pcm" > "$out/raop_host.log" &
    pid=$!
    sleep 1
    python3 "$T/raop_sender.py" 127.0.0.1 --port 5099 "$@" \
        --seconds 4 --tail-ms 800 --out "$out/raop_ref.pcm" > "$out/sender.log"
    wait "$pid"
    pid=
    python3 "$T/compare_pcm.py" "$out/raop_ref.pcm" "$out/raop_out.pcm"
    grep -q 'HOOK stream_start' "$out/raop_host.log"
    grep -q 'HOOK stream_stop' "$out/raop_host.log"
    grep -q 'lost=0 .*decerr=0 .*underruns=0' "$out/raop_host.log"
}
build_receiver
check_audio --enc none
check_audio --enc none --reorder
build_receiver -DAIRUSB_RAOP_KEY_FILE="\"$out/fixture.pem\""
check_audio --enc none --public-key "$out/public.pem"
check_audio --enc rsa --public-key "$out/public.pem"
check_audio --enc rsa --public-key "$out/public.pem" --drop 9
check_audio --enc rsa --public-key "$out/public.pem" --gap-ms 350
check_audio --enc rsa --public-key "$out/public.pem" --alac-fixture "$out"
