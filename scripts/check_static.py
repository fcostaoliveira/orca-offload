#!/usr/bin/env python3
"""Fail unless a Linux helper is statically linked.

A dynamically linked helper only starts where the C library is at least as new
as the build host's, which excludes every older distribution.
"""
import subprocess
import sys


def problems(path):
    listing = subprocess.run(["readelf", "--program-headers", "--dynamic", "--dyn-syms", "--wide", path],
                             check=True, capture_output=True, text=True).stdout
    found = []
    for line in listing.splitlines():
        words = line.split()
        if "INTERP" in words:
            found.append("requests a dynamic loader")
        if "(NEEDED)" in words:
            found.append("needs " + words[-1])
        found.extend("imports " + word for word in words if "@GLIBC_" in word)
    return sorted(set(found))


if __name__ == "__main__":
    failures = problems(sys.argv[1])
    if failures:
        raise SystemExit(f"{sys.argv[1]} is not static: " + "; ".join(failures[:20]))
    print(f"{sys.argv[1]} is statically linked.")
