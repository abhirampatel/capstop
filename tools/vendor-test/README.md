# vendor-test (G1 test image only)

Debian bookworm amd64 .debs for `--build-arg CAPSTOP_TEST_IMAGE=1`. The default image never uses them.
`.deb` files are gitignored; `SHA256SUMS` pins them. Fetch with `./fetch.sh` (verifies InRelease
signature with debian-archive-keyring, Packages.xz hash from Release, then each .deb hash).
Pinned: libfaketime 0.9.10-2.1, faketime 0.9.10-2.1 (bookworm main, Release Date 11 Jul 2026).
