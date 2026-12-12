#!/usr/bin/env bash
# Extract and SHA-256 verify the Samsung-signed SC8180X ADSP firmware
# (qcadsp8180.mbn) from the NP545XLA Windows driver archive (NP545XLA.7z).
set -euo pipefail
export LC_ALL=C

ARCHIVE_EXPECTED_SHA256="ec290dd56fc2844f48707751d769f6b425a8fa1cd7fdb56e5f3e4b4390900478"

variant="2023"
skip_archive_hash=0

usage() {
    cat >&2 <<'EOF'
Usage: stage-audio-firmware.sh [--variant 2023|2021] [--skip-archive-hash] NP545XLA.7z NEW_OUTPUT_DIR

Extracts qcadsp8180.mbn (plus its .inf and .cat provenance files) from the
Samsung NP545XLA Windows driver archive and stages it under:
  <NEW_OUTPUT_DIR>/lib/firmware/qcom/sc8180x/SAMSUNG/NP545XLA/qcadsp8180.mbn
EOF
    exit 2
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --variant)
            variant="${2:-}"
            shift 2
            ;;
        --skip-archive-hash)
            skip_archive_hash=1
            shift
            ;;
        -h|--help)
            usage
            ;;
        --)
            shift
            break
            ;;
        -*)
            echo "Unknown option: $1" >&2
            usage
            ;;
        *)
            break
            ;;
    esac
done

[[ $# == 2 ]] || usage
archive_in="$1"
out_in="$2"

[[ -f $archive_in ]] || { echo "Archive not found: $archive_in" >&2; exit 1; }
[[ ! -e $out_in && ! -L $out_in ]] || { echo "Output path already exists: $out_in" >&2; exit 1; }

case "$variant" in
    2023)
        pkg="NP545XLA/qcsubsys_ext_adsp8180.inf_arm64_21309566e35451d1"
        driver_ver="2023-03-13 (1.0.1530.0003)"
        mbn_sha="4ad21f21c7ee1962e492b1324f7562822e3c6e1d1d35895bb523f96b3c80ff14"
        inf_sha="e8da646e225a1e0697451fa758eac13586ada10557bfd8c99e94e1842d112a7e"
        cat_sha="cc535a6fc92544e9abb1da327db36112ef40f6dcfa4c8f8e4edc92167f56f827"
        ;;
    2021)
        pkg="NP545XLA/qcsubsys_ext_adsp8180.inf_arm64_3a372ed0c7327287"
        driver_ver="2021-06-21"
        mbn_sha="a1cb626f9cdcd1e4130e30267d646609684e7bf34d8f8f8e9128f101cb0e0616"
        inf_sha="1e096d2e5bb0c4ec03466a6d0000e3c807fda0996f92ef99ffc4b9b5927b3e31"
        cat_sha="9ae142e197aee038ce254cf128f48b73ce54f922560d5910935f048f48bd2a3e"
        ;;
    *)
        echo "Unsupported --variant '$variant' (expected 2023 or 2021)" >&2
        exit 2
        ;;
esac

sevenz=""
for candidate in 7zz 7z; do
    if command -v "$candidate" >/dev/null 2>&1; then
        sevenz="$candidate"
        break
    fi
done
[[ -n $sevenz ]] || { echo "Missing 7z or 7zz extractor" >&2; exit 1; }

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    else
        shasum -a 256 "$1" | awk '{print $1}'
    fi
}

archive=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$archive_in")
out=$(python3 -c 'import os, sys; print(os.path.abspath(sys.argv[1]))' "$out_in")
parent=$(dirname "$out")
mkdir -p "$parent"

actual_archive_sha=$(sha256_of "$archive")
if [[ $skip_archive_hash -eq 0 && $actual_archive_sha != "$ARCHIVE_EXPECTED_SHA256" ]]; then
    echo "Archive SHA-256 mismatch:" >&2
    echo "  expected: $ARCHIVE_EXPECTED_SHA256" >&2
    echo "  actual:   $actual_archive_sha" >&2
    exit 1
fi

stage=$(mktemp -d "$parent/.audio-fw.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT

fw_dir="$stage/lib/firmware/qcom/sc8180x/SAMSUNG/NP545XLA"
meta_dir="$stage/provenance"
mkdir -p "$fw_dir" "$meta_dir"

"$sevenz" e -y -o"$fw_dir" "$archive" "$pkg/qcadsp8180.mbn" >/dev/null
"$sevenz" e -y -o"$meta_dir" "$archive" \
    "$pkg/qcsubsys_ext_adsp8180.inf" \
    "$pkg/qcsubsys_ext_adsp8180.cat" >/dev/null

chmod 0644 "$fw_dir/qcadsp8180.mbn" \
    "$meta_dir/qcsubsys_ext_adsp8180.inf" \
    "$meta_dir/qcsubsys_ext_adsp8180.cat"

check_hash() {
    local path="$1" expected="$2" actual
    actual=$(sha256_of "$path")
    if [[ $actual != "$expected" ]]; then
        echo "SHA-256 mismatch for $path:" >&2
        echo "  expected: $expected" >&2
        echo "  actual:   $actual" >&2
        exit 1
    fi
}

check_hash "$fw_dir/qcadsp8180.mbn" "$mbn_sha"
check_hash "$meta_dir/qcsubsys_ext_adsp8180.inf" "$inf_sha"
check_hash "$meta_dir/qcsubsys_ext_adsp8180.cat" "$cat_sha"

cat > "$stage/source.txt" <<EOF
Archive: $(basename "$archive")
Archive SHA-256: $actual_archive_sha
Package: $pkg
DriverVer: $driver_ver
Variant: $variant
Firmware target: /lib/firmware/qcom/sc8180x/SAMSUNG/NP545XLA/qcadsp8180.mbn
ELF PT_LOAD span: 0x8be00000..0x8e000000 (0x2200000 = 34 MiB, relocatable)
EOF

(
    cd "$stage"
    for f in \
        lib/firmware/qcom/sc8180x/SAMSUNG/NP545XLA/qcadsp8180.mbn \
        provenance/qcsubsys_ext_adsp8180.inf \
        provenance/qcsubsys_ext_adsp8180.cat \
        source.txt; do
        printf '%s  %s\n' "$(sha256_of "$f")" "$f"
    done
) > "$stage/SHA256SUMS"

mv "$stage" "$out"
trap - EXIT
cat "$out/source.txt"
echo "--- SHA256SUMS ---"
cat "$out/SHA256SUMS"
