#!/bin/sh
# Publish the packaged release directory as GitHub Release TAG. Safe to rerun:
# a draft left by an interrupted run is completed, a release that is already
# public is never modified, and one that is public with different assets fails.
set -eu
[ "$#" -eq 2 ] || { echo 'usage: publish_release.sh TAG DIRECTORY' >&2; exit 2; }
tag=$1
directory=$2
[ -s "$directory/SHA256SUMS" ] || { echo 'Release directory has no SHA256SUMS' >&2; exit 1; }
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT HUP INT TERM
notes='Prebuilt Linux and macOS helpers for Intel/AMD and ARM64, with the Orca pairing receiver. Linux helpers are statically linked and do not depend on the system C library. Install with the release install.sh; SHA256SUMS and REVISION are included. Pairing currently requires an approved development receiver. See PAIRING.md for setup and live-rehearsal limitations.'
if draft=$(gh release view "$tag" --json isDraft --jq .isDraft 2> "$work/view"); then
    case "$draft" in
        true)
            echo "Completing the existing draft release $tag."
            gh release upload "$tag" "$directory"/* --clobber
            ;;
        false)
            gh release download "$tag" --pattern SHA256SUMS --dir "$work/published"
            cmp -s "$work/published/SHA256SUMS" "$directory/SHA256SUMS" || {
                echo "Release $tag is already public with different assets; published assets are never replaced. Publish a new version tag." >&2
                exit 1
            }
            echo "Release $tag is already public with these exact assets; nothing to do."
            exit 0
            ;;
        *) echo "Unexpected release state: $draft" >&2; exit 1 ;;
    esac
elif grep -qi 'release not found' "$work/view"; then
    gh release create "$tag" "$directory"/* --draft --verify-tag --title "Orca Offload $tag" --notes "$notes"
else
    # An API or network failure is not evidence that the release is absent.
    cat "$work/view" >&2
    exit 1
fi
gh release edit "$tag" --draft=false --latest
