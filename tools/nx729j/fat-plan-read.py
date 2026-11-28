#!/usr/bin/env python3
"""Plan a targeted read of one file out of a FAT filesystem.

Why this exists: the boot log lives on the 512 MiB KETTLE (ESP) partition, and EDL can only read
raw sectors. Reading all 512 MiB to reach a 100 KB text file is slow and pointless when the FAT
already says exactly which sectors hold it.

The input is a *prefix* of the partition (boot sector + FATs + enough directory clusters), so the
plan can be computed from one small read. Any cluster that lies outside the prefix is reported as
an extra range to fetch, which the caller reads and appends.

Output is machine-readable lines:
    SIZE <bytes>
    RANGE <partition_byte_offset> <length>
so the caller never has to understand FAT itself.
"""

import argparse
import struct
import sys


class Fat:
    def __init__(self, buf):
        self.buf = buf
        bs = buf[0:512]
        if bs[510:512] != b'\x55\xaa':
            raise SystemExit('not a FAT boot sector (no 0x55AA)')
        self.bps = struct.unpack_from('<H', bs, 11)[0]
        self.spc = bs[13]
        self.reserved = struct.unpack_from('<H', bs, 14)[0]
        self.nfats = bs[16]
        self.root_entries = struct.unpack_from('<H', bs, 17)[0]
        tot16 = struct.unpack_from('<H', bs, 19)[0]
        tot32 = struct.unpack_from('<I', bs, 32)[0]
        self.total_sectors = tot16 or tot32
        fat16 = struct.unpack_from('<H', bs, 22)[0]
        self.fat_sectors = fat16 or struct.unpack_from('<I', bs, 36)[0]
        if not (self.bps in (512, 1024, 2048, 4096) and self.spc and self.fat_sectors):
            raise SystemExit('implausible BPB: bps=%d spc=%d fat=%d'
                             % (self.bps, self.spc, self.fat_sectors))
        self.fat_start = self.reserved * self.bps
        self.root_start = self.fat_start + self.nfats * self.fat_sectors * self.bps
        self.root_sectors = (self.root_entries * 32 + self.bps - 1) // self.bps
        self.data_start = self.root_start + self.root_sectors * self.bps
        self.cluster_bytes = self.spc * self.bps
        data_sectors = self.total_sectors - self.data_start // self.bps
        self.clusters = max(0, data_sectors // self.spc)
        # FAT32 when the 16-bit count is 0 and the FS type is not FAT12/16
        self.is32 = self.root_entries == 0 and fat16 == 0
        self.entry_bytes = 4 if self.is32 else 2
        if self.clusters > 65524:
            self.is32 = True
            self.entry_bytes = 4
        if self.is32:
            self.root_cluster = struct.unpack_from('<I', bs, 44)[0]
        else:
            self.root_cluster = 0

    # ---- raw helpers -------------------------------------------------------------------
    def _in(self, off, n):
        return 0 <= off and off + n <= len(self.buf)

    def cluster_off(self, c):
        return self.data_start + (c - 2) * self.cluster_bytes

    def fat_next(self, c):
        if not self.is32:
            o = self.fat_start + c * 2
            if not self._in(o, 2):
                return None
            v = struct.unpack_from('<H', self.buf, o)[0]
            return None if v >= 0xFFF8 else (v & 0x0FFF)
        o = self.fat_start + c * 4
        if not self._in(o, 4):
            return None
        v = struct.unpack_from('<I', self.buf, o)[0] & 0x0FFFFFFF
        return None if v >= 0x0FFFFFF8 else v

    def chain(self, start, limit=1 << 20):
        out, c, seen = [], start, set()
        while c and 2 <= c < self.clusters + 2 and c not in seen and len(out) < limit:
            seen.add(c)
            out.append(c)
            c = self.fat_next(c)
        return out

    # ---- directories -------------------------------------------------------------------
    def _entries(self, blob, base_off):
        """Yield (name, cluster, size, is_dir, entry_offset) from a directory blob.

        Long names matter: `last-boot.log` does not fit 8.3, so FAT stores it only as LFN slots
        followed by a generated short name (LAST-B~1.LOG). Matching on the short name alone would
        never find the log this whole exercise exists to read, so the LFN slots are reassembled.
        """
        lfn = {}
        for i in range(0, len(blob) - 31, 32):
            e = blob[i:i + 32]
            if e[0] == 0x00:
                break
            if e[0] == 0xE5:
                lfn = {}
                continue
            attr = e[11]
            if attr == 0x0F:
                # LFN slot: index in the low 5 bits, 0x40 on the last one stored
                idx = e[0] & 0x1F
                chars = bytearray()
                for off, n in ((1, 5), (14, 6), (28, 2)):
                    chars += e[off:off + n * 2]
                try:
                    text = bytes(chars).decode('utf-16-le', 'replace')
                except Exception:
                    text = ''
                lfn[idx] = text.split('\x00')[0]
                continue
            if attr & 0x08:           # volume label
                lfn = {}
                continue
            name = e[0:8].decode('ascii', 'replace').rstrip()
            ext = e[8:11].decode('ascii', 'replace').rstrip()
            long_name = ''
            if lfn:
                long_name = ''.join(lfn[k] for k in sorted(lfn) if lfn[k])
            lfn = {}
            if name in ('.', '..'):
                continue
            full = name + ('.' + ext if ext else '')
            if long_name:
                full = full + '|' + long_name
            clus = struct.unpack_from('<H', e, 26)[0]
            hi = struct.unpack_from('<H', e, 20)[0] if self.is32 else 0
            clus |= hi << 16
            size = struct.unpack_from('<I', e, 28)[0]
            yield full, clus, size, bool(attr & 0x10), base_off + i

    @staticmethod
    def _match(name_field, want):
        """Match a directory entry against one path component: short name or long name."""
        parts = name_field.split('|', 1)
        want = want.lower()
        for cand in parts:
            if cand.lower() == want:
                return True
        # A plain 8.3 component also has to match the short form when an LFN was stored.
        return False

    def read_dir(self, cluster):
        # The fixed root area only applies to cluster 0 on FAT12/16. A subdirectory there is an
        # ordinary cluster chain, exactly like FAT32 -- returning the root area for every cluster
        # made every subdirectory unreachable.
        if not self.is32 and cluster == 0:
            blob = self.buf[self.root_start:self.root_start + self.root_sectors * self.bps]
            return blob, self.root_start
        parts = []
        for c in self.chain(cluster):
            o = self.cluster_off(c)
            if not self._in(o, self.cluster_bytes):
                break
            parts.append(self.buf[o:o + self.cluster_bytes])
        if not parts:
            return b'', 0
        return b''.join(parts), self.cluster_off(self.chain(cluster)[0]) if parts else 0

    def find(self, path):
        comps = [p for p in path.replace('\\', '/').split('/') if p]
        cluster = self.root_cluster
        for depth, comp in enumerate(comps):
            blob, _ = self.read_dir(cluster)
            if not blob:
                return None
            hit = None
            for name, clus, size, is_dir, _ in self._entries(blob, 0):
                if self._match(name, comp):
                    hit = (name, clus, size, is_dir)
                    break
            if hit is None:
                return None
            name, clus, size, is_dir = hit
            if depth == len(comps) - 1:
                return clus, size, is_dir
            if not is_dir:
                return None
            cluster = clus
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--header', required=True, help='prefix of the partition')
    ap.add_argument('--path', default='/kettle/last-boot.log')
    ap.add_argument('--partition', help='a complete image instead of a prefix (for testing)')
    ap.add_argument('--dump', help='write the extracted bytes here when the whole chain is in the header')
    a = ap.parse_args()

    buf = open(a.header, 'rb').read()
    f = Fat(buf)
    print('# FAT%d bps=%d spc=%d clusters=%d data_start=%d'
          % (32 if f.is32 else 16, f.bps, f.spc, f.clusters, f.data_start), file=sys.stderr)

    found = f.find(a.path)
    if not found:
        print('MISSING')
        return 3
    clus, size, is_dir = found
    if is_dir:
        print('ISDIR')
        return 4
    print('SIZE %d' % size)

    chain = f.chain(clus)
    if not chain:
        print('NOCHAIN')
        return 5

    # Merge contiguous clusters into byte ranges, so a fragmented file costs one read per run.
    runs = []
    for c in chain:
        off = f.cluster_off(c)
        if runs and runs[-1][0] + runs[-1][1] == off:
            runs[-1][1] += f.cluster_bytes
        else:
            runs.append([off, f.cluster_bytes])

    got = b''
    for off, ln in runs:
        in_header = (off + ln <= len(buf))
        print('RANGE %d %d %s' % (off, ln, 'header' if in_header else 'fetch'))
        if in_header:
            got += buf[off:off + ln]
        else:
            # Leave a hole; the caller fills it with a raw device read and concatenates.
            got += b'\0' * ln
    if a.dump:
        open(a.dump, 'wb').write(got[:size])
        print('# assembled %d of %d bytes from the header (%d byte(s) still to fetch)'
              % (len(got), size, sum(1 for o, l in runs if o + l > len(buf))), file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
