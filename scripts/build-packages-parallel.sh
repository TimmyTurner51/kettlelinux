#!/usr/bin/env bash
# Build packages/<name>/PKGBUILD for aarch64 into our local repo — several at a time.
#
# scripts/build-packages.sh runs one package at a time, which leaves a 24-core box mostly idle
# while a single aarch64 build (under qemu) crawls on one core. This driver keeps the same
# single chroot but overlaps independent packages.
#
# Safety, because this shares state:
#   * a package starts only after the in-run packages it depends on have finished (same
#     topological order as build-packages.sh);
#   * each slot gets a disjoint core range, so nproc inside a build (makepkg's -j, and
#     anything upstream that sizes itself with nproc) matches the cores it was given;
#   * pacman runs are serialised behind build/pacman.lock (one --root database);
#   * repo-add is serialised behind out/repo.lock;
#   * it holds build/pkgroot.lock, so it can never overlap a serial run.
#
# Usage: scripts/build-packages-parallel.sh [--slots N] [--jobs J] [--dry-run] [name...]
#
# --dry-run prints the plan (order, dependencies, slot assignment) and exits without
# touching the chroot, so the graph can be checked on its own.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
. "$ROOT/scripts/lib.sh"

DRY=0
for a in "$@"; do [ "$a" = --dry-run ] && DRY=1; done

# --dry-run needs no namespace or chroot: it only reads packages/*/PKGBUILD
if [ "$DRY" = 0 ]; then
  # A native aarch64 host has its own driver; this one is for the qemu chroot.
  if [ "${KETTLE_IN_NS:-}" != 1 ] && [ -z "${KETTLE_BUILD_HOST+set}" ] && [ -f "$ROOT/local.env" ]; then
    KETTLE_BUILD_HOST="$(. "$ROOT/local.env"; echo "${KETTLE_BUILD_HOST:-}")"
  fi
  [ "${KETTLE_IN_NS:-}" = 1 ] || [ -z "${KETTLE_BUILD_HOST:-}" ] ||
    die "parallel driver is for the local qemu chroot; use scripts/build-packages.sh for $KETTLE_BUILD_HOST"
  # No taskset here (unlike be_nice): each slot gets its own disjoint range below.
  renice -n 19 -p $$ >/dev/null 2>&1 || true
  ionice -c 3 -p $$ 2>/dev/null || true
  enter_ns "$@"   # re-execs inside the user+mount+pid namespace, args preserved
fi

SLOTS=0 JOBS_PER=0
names=()
while [ $# -gt 0 ]; do
  case "$1" in
    --slots) SLOTS="$2"; shift 2 ;;
    --jobs)  JOBS_PER="$2"; shift 2 ;;
    --dry-run) shift ;;
    -h|--help) sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) names+=("$1"); shift ;;
  esac
done

NCORE=$(nproc)
[ "$SLOTS" -gt 0 ] || SLOTS=$(( NCORE / 4 ))
[ "$SLOTS" -ge 1 ] || SLOTS=1
[ "$SLOTS" -le 12 ] || SLOTS=12
[ "$JOBS_PER" -gt 0 ] || JOBS_PER=$(( NCORE / SLOTS ))
[ "$JOBS_PER" -ge 1 ] || JOBS_PER=1
[ $(( SLOTS * JOBS_PER )) -le "$NCORE" ] ||
  die "$SLOTS slots x $JOBS_PER jobs exceeds ${NCORE} cores; the slots would overlap"

CHROOT="$ROOT/build/pkgroot"
PACMAN_CONF="$ROOT/build/pacman.pkgbuild.conf"
STATUS="$ROOT/build/pkstatus"
mkdir -p "$ROOT/build" "$PKG_CACHE" "$LOCAL_REPO" "$STATUS" "$ROOT/build/logs"

[ ${#names[@]} -gt 0 ] || mapfile -t names < <(find "$ROOT/packages" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort)

# ---- which of these are ours to build here -------------------------------------------
x86=() kept=()
for name in "${names[@]}"; do
  if [ "$(bash -c ". '$ROOT/packages/$name/PKGBUILD' 2>/dev/null; echo \${_kettle_buildhost:-}")" = x86_64 ]; then
    x86+=("$name")
  else
    kept+=("$name")
  fi
done
[ ${#x86[@]} = 0 ] || log "not here, built by scripts/build-x86-packages.sh: ${x86[*]}"
names=("${kept[@]}")
[ ${#names[@]} -gt 0 ] || { log "nothing to build"; exit 0; }

# ---- build order: each package after the in-run packages it depends on ----------------
declare -A DIR_OF DEPS_ON SEEN
for name in "${names[@]}"; do
  [ -f "$ROOT/packages/$name/PKGBUILD" ] || die "no PKGBUILD in packages/$name"
  for p in $(bash -c ". '$ROOT/packages/$name/PKGBUILD'; echo \${pkgname[@]}"); do DIR_OF[$p]=$name; done
done
for name in "${names[@]}"; do
  DEPS_ON[$name]=""
  for p in $(bash -c ". '$ROOT/packages/$name/PKGBUILD'; echo \${depends[@]} \${makedepends[@]}"); do
    o="${DIR_OF[${p%%[<>=]*}]:-}"
    [ -z "$o" ] || [ "$o" = "$name" ] || DEPS_ON[$name]+=" $o"
  done
done
order=()
while [ ${#order[@]} -lt ${#names[@]} ]; do
  progress=0
  for name in "${names[@]}"; do
    [ -z "${SEEN[$name]:-}" ] || continue
    ready=1
    for o in ${DEPS_ON[$name]}; do [ -n "${SEEN[$o]:-}" ] || ready=0; done
    if [ "$ready" = 1 ]; then order+=("$name"); SEEN[$name]=1; progress=1; fi
  done
  if [ "$progress" = 0 ]; then
    left=(); for name in "${names[@]}"; do [ -n "${SEEN[$name]:-}" ] || left+=("$name"); done
    die "dependency cycle among: ${left[*]}"
  fi
done
unset SEEN

if [ "$DRY" = 1 ]; then
  printf 'plan: %d packages, %d slots x %d jobs (%d cores)\n\n' \
    "${#order[@]}" "$SLOTS" "$JOBS_PER" "$NCORE"
  printf '%-4s %-30s %s\n' '#' 'package' 'needs (in this run)'
  i=0
  for name in "${order[@]}"; do
    i=$((i + 1))
    printf '%-4s %-30s %s\n' "$i" "$name" "${DEPS_ON[$name]:--}"
  done
  echo
  echo "satisifed: every dependency appears earlier in the list"
  exit 0
fi

rm -f "$STATUS"/*

lock "$ROOT/build/pkgroot.lock"
build_pacman_conf "$PACMAN_CONF"

register_binfmt
trap 'chroot_umount "$CHROOT"' EXIT
new=0; [ -d "$CHROOT/usr" ] || new=1
mkdir -p "$CHROOT"
chroot_mount "$CHROOT"

if [ "$new" = 1 ]; then
  log "creating build chroot"
  pacman_root "$CHROOT" -Sy --needed base base-devel
  chroot "$CHROOT" useradd -m -u 1000 builder
  echo 'MAKEFLAGS="-j$(nproc)"' >>"$CHROOT/etc/makepkg.conf"
  sed -i 's/^OPTIONS=(\(.*\)debug/OPTIONS=(\1!debug/' "$CHROOT/etc/makepkg.conf"
fi
cp /etc/resolv.conf "$CHROOT/etc/resolv.conf"
pacman_root "$CHROOT" -Syu >/dev/null

log "building ${#order[@]} packages, ${SLOTS} at a time, ${JOBS_PER} jobs each (${NCORE} cores)"

# ---- one package ----------------------------------------------------------------------
build_one() {
  local name="$1" slot="$2"
  local src="$ROOT/packages/$name" deps p b src_sum any=0

  local first last
  first=$(( slot * JOBS_PER )); last=$(( first + JOBS_PER - 1 ))
  [ "$last" -lt "$NCORE" ] || last=$(( NCORE - 1 ))

  # dependencies as root (makepkg -s would need sudo in the chroot), serialised: one --root db.
  # -y also picks up packages built earlier in this run.
  deps="$(bash -c ". '$src/PKGBUILD'; echo \${depends[@]} \${makedepends[@]}")"
  (
    flock 9
    pacman_root "$CHROOT" -Sy --needed $deps
  ) 9>>"$ROOT/build/pacman.lock"

  rm -rf "$CHROOT/build/$name"; mkdir -p "$CHROOT/build"
  cp -r "$src" "$CHROOT/build/$name"
  # a file shared with another package is a symlink at the top of the package dir
  find "$src" -mindepth 1 -maxdepth 1 -type l -printf '%f\n' | while read -r l; do
    rm "$CHROOT/build/$name/$l"; cp -rL "$src/$l" "$CHROOT/build/$name/$l"
  done
  # reuse sources a previous build downloaded
  if [ -d "$ROOT/cache/src/$name" ]; then cp -a "$ROOT/cache/src/$name/." "$CHROOT/build/$name/"; fi
  chown -R 1000:1000 "$CHROOT/build/$name"
  src_sum="$(src_hash "packages/$name")"

  # clean environment: the build's own env holds local.env's secrets (WIFI_PSK, webhook)
  local clean_env=(PATH=/usr/local/sbin:/usr/local/bin:/usr/bin HOME=/home/builder USER=builder
       LOGNAME=builder LANG=C.UTF-8 TERM="${TERM:-dumb}" MAKEFLAGS="-j${JOBS_PER}")
  local v
  for v in http_proxy https_proxy no_proxy HTTP_PROXY HTTPS_PROXY NO_PROXY; do
    if [ -n "${!v:-}" ]; then clean_env+=("$v=${!v}"); fi
  done
  taskset -c "${first}-${last}" chroot "$CHROOT" /usr/bin/env -i "${clean_env[@]}" \
    runuser -u builder -- \
    bash -c "cd /build/$name && mkdir -p .out && PKGDEST=/build/$name/.out makepkg --nodeps --noconfirm --clean -f"

  # keep what this build downloaded: the PKGBUILD's remote sources, by local name
  mkdir -p "$ROOT/cache/src/$name"
  bash -c ". '$src/PKGBUILD'; for s in \"\${source[@]}\" \"\${source_aarch64[@]}\"; do
      case \"\$s\" in *://*) ;; *) continue ;; esac
      n=\"\${s%%::*}\"; [ \"\$n\" = \"\$s\" ] && { n=\"\${s%%[#?]*}\"; n=\"\${n##*/}\"; n=\"\${n%.git}\"; }
      echo \"\$n\"; done" | while read -r b; do
    if [ -e "$CHROOT/build/$name/$b" ]; then
      cp -a --no-preserve=ownership "$CHROOT/build/$name/$b" "$ROOT/cache/src/$name/"
    fi
  done

  for p in "$CHROOT/build/$name"/.out/*.pkg.tar.zst; do
    [ -e "$p" ] || continue
    any=1
    (
      flock 9
      # repo-add before the copy: its -R deletes the file of the entry it replaces, which for a
      # rebuild of the same version has this file's name
      repo-add -q -R "$LOCAL_REPO/kettle.db.tar.zst" "$p"
      cp "$p" "$LOCAL_REPO/"
      rm -f "$PKG_CACHE/$(basename "$p")"
    ) 9>>"$ROOT/out/repo.lock"
    log "[$name] added $(basename "$p")"
  done
  [ "$any" = 1 ] || die "makepkg produced no package"

  mkdir -p "$ROOT/out/repo/.source"
  echo "$src_sum" >"$ROOT/out/repo/.source/$name"
  # the chroot's copy is scratch; keep the tree small across a long run
  rm -rf "$CHROOT/build/$name"
}

# ---- scheduler ------------------------------------------------------------------------
declare -A RUNNING=() FINISHED=()
declare -a FAILED=() BLOCKED=()
remaining=${#order[@]}

slot_of() { local s; for s in "${!RUNNING[@]}"; do [ "${RUNNING[$s]}" = "$1" ] && { echo "$s"; return; }; done; echo -1; }
free_slot() { local s; for ((s = 0; s < SLOTS; s++)); do [ -n "${RUNNING[$s]:-}" ] || { echo "$s"; return; }; done; echo -1; }

while [ "$remaining" -gt 0 ]; do
  for name in "${order[@]}"; do
    [ -z "${FINISHED[$name]:-}" ] || continue
    [ "$(slot_of "$name")" = -1 ] || continue
    s="$(free_slot)"
    [ "$s" != -1 ] || break
    ready=1
    for o in ${DEPS_ON[$name]}; do [ "${FINISHED[$o]:-}" = ok ] || ready=0; done
    [ "$ready" = 1 ] || continue
    RUNNING[$s]="$name"
    # Two levels on purpose: build_one runs in its own subshell so that a *fatal* shell error
    # inside it (set -u, set -e) ends only that subshell and the status file is still written.
    # Without the extra level the status write is skipped and the scheduler waits forever on
    # children it has already reaped.
    ( if ( build_one "$name" "$s" ); then echo ok >"$STATUS/$name"
      else echo fail >"$STATUS/$name"; fi ) >"$ROOT/build/logs/$name.log" 2>&1 &
  done

  if [ ${#RUNNING[@]} -eq 0 ]; then
    for name in "${order[@]}"; do
      [ -z "${FINISHED[$name]:-}" ] || continue
      BLOCKED+=("$name"); FINISHED[$name]=blocked; remaining=$(( remaining - 1 ))
    done
    break
  fi

  wait -n || true
  retired=0
  for s in "${!RUNNING[@]}"; do
    name="${RUNNING[$s]}"
    st="$(cat "$STATUS/$name" 2>/dev/null || true)"
    [ -n "$st" ] || continue
    unset "RUNNING[$s]"
    FINISHED[$name]="$st"
    remaining=$(( remaining - 1 ))
    retired=$(( retired + 1 ))
    if [ "$st" = ok ]; then
      log "[$name] ok  ($remaining left)"
    else
      log "[$name] FAILED  ($remaining left) — build/logs/$name.log"
      FAILED+=("$name")
    fi
  done

  # Nothing was retired this round: either a build is still running (normal) or every child is
  # gone and no status was recorded. The latter must not spin — the old loop did, forever.
  if [ "$retired" = 0 ] && [ -z "$(jobs -rp)" ]; then
    for s in "${!RUNNING[@]}"; do
      name="${RUNNING[$s]}"
      unset "RUNNING[$s]"
      FINISHED[$name]=fail
      remaining=$(( remaining - 1 ))
      FAILED+=("$name")
      log "[$name] FAILED with no status recorded — build/logs/$name.log"
    done
  fi
done

chroot_umount "$CHROOT"
trap - EXIT

[ ${#BLOCKED[@]} -eq 0 ] || printf '\033[1;31m==>\033[0m %d blocked by a failed dependency: %s\n' \
  "${#BLOCKED[@]}" "${BLOCKED[*]}" >&2
if [ ${#FAILED[@]} -gt 0 ] || [ ${#BLOCKED[@]} -gt 0 ]; then
  [ ${#FAILED[@]} -eq 0 ] || printf '\033[1;31m==>\033[0m %d failed: %s\n' "${#FAILED[@]}" "${FAILED[*]}" >&2
  exit 1
fi
log "all ${#order[@]} packages built"
