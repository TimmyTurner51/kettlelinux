#!/usr/bin/env python3
"""Build the NX729J partition table for a Kettle install, and the files to write it with.

The Kettle image is a 16 GiB disk with its own partition table. The phone's flash is much
larger and already holds the stock layout, including the partitions Kettle keeps using
(`persist`, `super`, `modem`, ...). So the phone's table cannot simply be replaced with the
image's: the Kettle partitions have to be put into the space the stock `userdata` occupies, and
`home` has to run to the end of the flash.

This tool reads the phone's live table (or a dump of it), plans that layout, and writes:
  gpt.bin, gpt-end.bin      the new table, primary and backup, ready for `edl.py ws`
  write-plan.sh             the exact write commands, with readback verification
  partitions/<name>.img     each Kettle partition's contents, cut out of the image

It never writes to the phone. `write-plan.sh` is the only thing that does, and it is printed
for you to read first.

  gptgen.py --live --image kettle-nx729j.img --out out/nx729j
  gptgen.py --gpt live-gpt.bin --image kettle-nx729j.img --out out/nx729j
  gptgen.py --selftest
"""
import argparse
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
import zlib

SIG = b"EFI PART"
# The Kettle partitions, in the order they are laid out. Sizes of the ones that are not in the
# image are fixed here; the rest come from the image's own table.
ORDER = ["KETTLE", "efi-A", "efi-B", "rootfs-A", "var-A", "var-B", "logfs", "logdump", "home"]
EXTRA_SIZES = {"logfs": 64 << 20, "logdump": 512 << 20}
# PARTUUIDs are derived from the name so that they survive a reinstall, which keeps the values
# in a saved cmdline or a log readable.
PARTUUID_NS = uuid.UUID("6b6f6c74-6574-6c69-6e75-783732396a70")
# The partition this tool is allowed to replace, and only if it is the last one.
REPLACEABLE = "userdata"


class GptError(Exception):
    pass


def align_up(value, alignment):
    return (value + alignment - 1) // alignment * alignment


def guid_to_bytes(text):
    return uuid.UUID(text).bytes_le


def bytes_to_guid(raw):
    return str(uuid.UUID(bytes_le=raw))


class Entry:
    __slots__ = ("index", "type_guid", "unique_guid", "first", "last", "attrs", "name")

    def __init__(self, index, type_guid, unique_guid, first, last, attrs, name):
        self.index = index
        self.type_guid = type_guid
        self.unique_guid = unique_guid
        self.first = first
        self.last = last
        self.attrs = attrs
        self.name = name

    @property
    def sectors(self):
        return self.last - self.first + 1

    def pack(self, entry_size):
        body = (self.type_guid + self.unique_guid
                + struct.pack("<QQQ", self.first, self.last, self.attrs)
                + self.name.encode("utf-16-le").ljust(72, b"\0")[:72])
        return body.ljust(entry_size, b"\0")


class Gpt:
    def __init__(self, sector_size, header, entries, disk_guid):
        self.sector_size = sector_size
        self.header = header          # the parsed header fields
        self.entries = entries        # list of Entry, holes included as None
        self.disk_guid = disk_guid

    @property
    def first_usable(self):
        return self.header["first_usable"]

    @property
    def last_usable(self):
        return self.header["last_usable"]

    @property
    def num_entries(self):
        return self.header["num_entries"]

    @property
    def entry_size(self):
        return self.header["entry_size"]

    def used(self):
        return [e for e in self.entries if e is not None]

    @classmethod
    def parse(cls, blob, sector_size):
        """Parse LBA0.. the primary table out of `blob` (at least header + entries)."""
        if len(blob) < sector_size * 2:
            raise GptError("too short for a GPT")
        hdr = blob[sector_size:sector_size + 92]
        if hdr[:8] != SIG:
            raise GptError("no EFI PART signature at LBA 1 (wrong sector size?)")
        (revision, header_size, header_crc, _reserved, my_lba, alt_lba, first_usable,
         last_usable) = struct.unpack("<IIIIQQQQ", hdr[8:56])
        disk_guid = bytes_to_guid(hdr[56:72])
        entry_lba, num_entries, entry_size, entries_crc = struct.unpack("<QIII", hdr[72:92])
        if header_size < 92 or header_size > sector_size:
            raise GptError("implausible header size %d" % header_size)
        # verify the header CRC with the CRC field zeroed
        zeroed = bytearray(blob[sector_size:sector_size + header_size])
        zeroed[16:20] = b"\0\0\0\0"
        if zlib.crc32(bytes(zeroed)) & 0xFFFFFFFF != header_crc:
            raise GptError("header CRC mismatch")
        if entry_size < 128 or entry_size % 128:
            raise GptError("implausible partition entry size %d" % entry_size)
        start = entry_lba * sector_size
        raw = blob[start:start + num_entries * entry_size]
        if len(raw) != num_entries * entry_size:
            raise GptError("partition entries are outside the data read")
        if zlib.crc32(raw) & 0xFFFFFFFF != entries_crc:
            raise GptError("partition entry CRC mismatch")
        entries = []
        for i in range(num_entries):
            chunk = raw[i * entry_size:(i + 1) * entry_size]
            if chunk[:16] == b"\0" * 16:
                entries.append(None)
                continue
            first, last, attrs = struct.unpack("<QQQ", chunk[32:56])
            name = chunk[56:128].decode("utf-16-le").split("\0")[0]
            entries.append(Entry(i, chunk[0:16], chunk[16:32], first, last, attrs, name))
        header = dict(revision=revision, header_size=header_size, my_lba=my_lba,
                      alt_lba=alt_lba, first_usable=first_usable, last_usable=last_usable,
                      entry_lba=entry_lba, num_entries=num_entries, entry_size=entry_size)
        return cls(sector_size, header, entries, disk_guid)


class ImageGpt:
    """The Kettle image's own table: 512-byte sectors, read straight out of the file."""

    def __init__(self, path):
        self.path = path
        with open(path, "rb") as f:
            f.seek(0)
            blob = f.read(1024 * 1024)
        self.gpt = Gpt.parse(blob, 512)
        self.by_name = {e.name: e for e in self.gpt.used()}

    def extract(self, entry, dest):
        """Copy a partition's contents out of the image. Returns its size in bytes."""
        offset = entry.first * 512
        length = entry.sectors * 512
        with open(self.path, "rb") as src, open(dest, "wb") as out:
            src.seek(offset)
            left = length
            while left:
                chunk = src.read(min(8 << 20, left))
                if not chunk:
                    raise GptError("image ended inside %s" % entry.name)
                out.write(chunk)
                left -= len(chunk)
        return length


def read_live_table(edl_cmd, sector_size, workdir):
    """Read the phone's primary GPT over EDL. Returns a Gpt parsed at its own sector size."""
    def fetch(lba, count):
        dest = os.path.join(workdir, "sector-%d.bin" % lba)
        subprocess.run(edl_cmd + ["rs", str(lba), str(count), dest,
                                  "--sectorsize=%d" % sector_size],
                       check=True)
        with open(dest, "rb") as f:
            data = f.read()
        if len(data) != count * sector_size:
            raise GptError("read %d bytes for %d sectors at %d" % (len(data), count, lba))
        return data

    head = fetch(0, 1)
    # a whole header plus enough for the entries follows at LBA 1; grow the read until it parses
    for count in (1, 2, 5, 9, 17, 33):
        try:
            blob = head + fetch(1, count)
            return Gpt.parse(blob, sector_size)
        except GptError as exc:
            last = exc
    raise GptError("could not parse the live table: %s" % last)


def plan(gpt, image, out_info):
    """Work out the new table. Returns (entries, notes) or raises GptError."""
    used = gpt.used()
    names = {e.name.lower(): e for e in used}
    if REPLACEABLE not in names:
        raise GptError("no %s partition: is this the stock layout?" % REPLACEABLE)
    target = names[REPLACEABLE]
    last_start = max(e.first for e in used)
    if target.first != last_start:
        raise GptError("%s is not the last partition; refusing to plan around it" % REPLACEABLE)
    if gpt.last_usable < target.first + 1:
        raise GptError("no usable space after %s" % REPLACEABLE)

    for need in ORDER:
        if need == "home":
            continue
        if need not in image.by_name and need not in EXTRA_SIZES:
            raise GptError("image has no %s partition" % need)
    if "home" not in image.by_name:
        raise GptError("image has no home partition")

    # 1 MiB alignment in bytes, expressed in the device's sectors
    align = align_up(1 << 20, gpt.sector_size) // gpt.sector_size
    cursor = align_up(target.first, align)
    new = []
    notes = []
    for name in ORDER:
        if name in EXTRA_SIZES:
            size = EXTRA_SIZES[name] // gpt.sector_size
            type_guid = image.by_name["var-A"].type_guid
            attrs = 0
        else:
            src = image.by_name[name]
            size = align_up(src.sectors * 512, gpt.sector_size) // gpt.sector_size
            type_guid = src.type_guid
            attrs = src.attrs
        first = cursor
        if name == "home":
            last = gpt.last_usable
        else:
            last = first + size - 1
        if last > gpt.last_usable:
            raise GptError("%s does not fit: needs to end at %d, usable ends at %d"
                           % (name, last, gpt.last_usable))
        new.append(Entry(None, type_guid, None, first, last, attrs, name))
        notes.append((name, first, last, (last - first + 1) * gpt.sector_size))
        cursor = align_up(last + 1, align)

    # every kept partition must still be untouched and clear of the new ones
    for e in used:
        if e is target:
            continue
        for n in new:
            if e.first <= n.last and n.first <= e.last:
                raise GptError("%s would overlap %s" % (n.name, e.name))
    if new[-1].last != gpt.last_usable:
        raise GptError("home does not reach the last usable LBA")

    for n in new:
        n.unique_guid = uuid.uuid5(PARTUUID_NS, "nx729j/%s" % n.name).bytes_le

    entries = [e for e in gpt.entries]
    # reuse the replaced partition's slot, then the free ones after it
    slot = target.index
    for n in new:
        entries[slot] = n
        n.index = slot
        slot += 1
        while slot < len(entries) and entries[slot] is not None:
            slot += 1
    if slot > len(entries):
        raise GptError("the table has no room for %d new partitions" % len(new))
    return entries, notes


def build_tables(gpt, entries):
    """Serialise the primary and backup tables. Returns (primary_blob, backup_blob, first_lba,
    backup_lba)."""
    ss = gpt.sector_size
    es = gpt.entry_size
    entry_sectors = align_up(len(entries) * es, ss) // ss
    raw = b"".join((e.pack(es) if e is not None else b"\0" * es) for e in entries)
    raw = raw.ljust(entry_sectors * ss, b"\0")
    entries_crc = zlib.crc32(raw) & 0xFFFFFFFF

    def header(my_lba, alt_lba, entry_lba):
        body = bytearray()
        body += SIG
        body += struct.pack("<IIIIQQQQ", gpt.header["revision"], 92, 0, 0, my_lba, alt_lba,
                            gpt.first_usable, gpt.last_usable)
        body += uuid.UUID(gpt.disk_guid).bytes_le
        body += struct.pack("<QIII", entry_lba, len(entries), es, entries_crc)
        assert len(body) == 92, len(body)
        # the CRC covers the header itself (92 bytes), with its own field zeroed
        crc = zlib.crc32(bytes(body)) & 0xFFFFFFFF
        struct.pack_into("<I", body, 16, crc)
        return bytes(body).ljust(ss, b"\0")

    # protective MBR: one 0xEE entry covering the disk
    total_sectors = gpt.header["alt_lba"] + 1
    mbr = bytearray(ss)
    mbr[446:462] = (b"\0\0\x02\0\xee\xff\xff\xff" + struct.pack("<I", 1)
                    + struct.pack("<I", min(total_sectors - 1, 0xFFFFFFFF)))
    mbr[510:512] = b"\x55\xaa"

    primary = bytes(mbr) + header(1, gpt.header["alt_lba"], 2) + raw
    backup_lba = gpt.header["alt_lba"]
    backup_entries_lba = backup_lba - entry_sectors
    backup = raw + header(backup_lba, 1, backup_entries_lba)
    return primary, backup, 2, backup_entries_lba


def size_text(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n /= 1024.0


def write_plan(out_dir, primary_lba, primary, backup_lba, backup, parts, ss):
    path = os.path.join(out_dir, "write-plan.sh")
    gpt_primary = os.path.join(out_dir, "gpt.bin")
    gpt_backup = os.path.join(out_dir, "gpt-end.bin")
    primary_sectors = len(primary) // ss
    lines = ["#!/bin/sh",
             "# Generated by tools/nx729j/gptgen.py. Read it before running it.",
             "set -e",
             'EDL="${EDL:?set EDL to the edl.py command, e.g. '
             'python3 edl/edl.py --loader=$LOADER --memory=ufs}"',
             "",
             "# gpt.bin starts at LBA 0: protective MBR, header, entries.",
             "echo 'writing the new partition table'",
             'sudo $EDL ws %d %s' % (primary_lba, gpt_primary),
             'sudo $EDL ws %d %s' % (backup_lba, gpt_backup),
             "sudo $EDL rs 0 %d /tmp/gpt-primary.check" % primary_sectors,
             "cmp %s /tmp/gpt-primary.check" % gpt_primary,
             "sudo $EDL rs %d %d /tmp/gpt-backup.check"
             % (backup_lba, len(backup) // ss),
             "cmp %s /tmp/gpt-backup.check" % gpt_backup,
             ""]
    for name, size in parts:
        lines.append("echo 'writing %s (%s)'" % (name, size_text(size)))
        lines.append('sudo $EDL w %s %s' % (name, os.path.join(out_dir, "partitions", name + ".img")))
    lines += ["",
              "echo 'checking the table back'",
              "sudo $EDL printgpt",
              "",
              "echo 'checking the partitions back'",
              ]
    for name, size in parts:
        lines.append('sudo $EDL r %s /tmp/%s.check' % (name, name))
        lines.append('cmp %s /tmp/%s.check' % (os.path.join(out_dir, "partitions", name + ".img"), name))
    lines += ["", "echo 'all writes verified'"]
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(path, 0o755)
    return path


def selftest(verbose=True):
    """Build a synthetic stock phone and image, plan, and validate the result with sgdisk."""
    ss = 4096
    total = 64 * (1 << 30) // ss          # a 64 GiB flash, sparse
    first_usable, last_usable = 6, total - 34
    es, count = 128, 128
    entry_sectors = align_up(count * es, ss) // ss

    def ent(name, first, last, kind=0):
        return Entry(0, guid_to_bytes("0FC63DAF-8483-4772-8E79-3D69D8477DE4") if kind == 0
                     else guid_to_bytes("C12A7328-F81F-11D2-BA4B-00A0C93EC93B"),
                     uuid.uuid4().bytes_le, first, last, 0, name)

    # stock phone: some partitions, userdata last and reaching the end
    stock = [ent("persist", 1024, 1024 + 2048 - 1), ent("super", 4096, 4096 + 200000),
             ent("userdata", 210000, last_usable)]
    gpt = Gpt(ss, dict(revision=0x10000, header_size=92, my_lba=1, alt_lba=total - 1,
                       first_usable=first_usable, last_usable=last_usable, entry_lba=2,
                       num_entries=count, entry_size=es),
              stock + [None] * (count - len(stock)),
              str(uuid.uuid4()))
    primary, backup, plba, blba = build_tables(gpt, gpt.entries)
    blob = primary  # what --gpt would read
    parsed = Gpt.parse(blob, ss)
    if parsed.disk_guid != gpt.disk_guid:
        raise AssertionError("disk guid did not survive")

    # the image: 512-byte sectors, the layouts this port actually builds
    img = ImageGpt.__new__(ImageGpt)
    sizes = {"KETTLE": 512, "efi-A": 64, "efi-B": 64, "rootfs-A": 12288, "var-A": 256,
             "var-B": 256, "home": 2900}
    ientries = []
    cursor = 2048
    for name in ORDER:
        if name in EXTRA_SIZES:      # not in the image: the phone-sized table adds these
            continue
        mib = sizes[name]
        sectors = mib * (1 << 20) // 512
        ientries.append(Entry(0, guid_to_bytes("0FC63DAF-8483-4772-8E79-3D69D8477DE4"),
                              uuid.uuid4().bytes_le, cursor, cursor + sectors - 1, 0, name))
        cursor += sectors
    igpt = Gpt(512, dict(revision=0x10000, header_size=92, my_lba=1, alt_lba=cursor,
                         first_usable=34, last_usable=cursor - 1, entry_lba=2,
                         num_entries=count, entry_size=es),
               ientries + [None] * (count - len(ientries)), str(uuid.uuid4()))
    img.gpt = igpt
    img.by_name = {e.name: e for e in ientries}

    entries, notes = plan(parsed, img, None)
    if [n[0] for n in notes] != ORDER:
        raise AssertionError("plan order")
    home = notes[-1]
    if home[2] != last_usable:
        raise AssertionError("home does not reach the end")
    for name, first, last, _ in notes:
        for e in stock:
            if e.name == REPLACEABLE:
                continue
            if e.first <= last and first <= e.last:
                raise AssertionError("%s overlaps %s" % (name, e.name))

    primary, backup, plba, blba = build_tables(parsed, entries)
    # round-trip: the primary blob must parse, and hold the planned entries
    again = Gpt.parse(primary + b"\0" * 0, ss)
    got = {e.name: e for e in again.used()}
    for name, first, last, _ in notes:
        if got[name].first != first or got[name].last != last:
            raise AssertionError("%s did not round-trip" % name)
    if backup[:1] and len(backup) != (entry_sectors + 1) * ss:
        raise AssertionError("backup blob size")

    # and sgdisk must agree, on a loop device with the device's own sector size (gdisk
    # assumes 512-byte sectors for a plain file, so a file alone proves nothing)
    tmp = tempfile.mkdtemp()
    disk = os.path.join(tmp, "disk.img")
    with open(disk, "wb") as f:
        f.truncate(total * ss)
        f.seek(0)
        f.write(primary)
        f.seek(blba * ss)
        f.write(backup)
    if shutil.which("sgdisk") and shutil.which("losetup"):
        loop = subprocess.run(["losetup", "-f"], capture_output=True, text=True).stdout.strip()
        attached = False
        try:
            if loop:
                if subprocess.run(["losetup", "--sector-size", str(ss), loop, disk]).returncode == 0:
                    attached = True
                    got_ss = subprocess.run(["blockdev", "--getss", loop],
                                            capture_output=True, text=True).stdout.strip()
                    res = subprocess.run(["sgdisk", "-v", loop], capture_output=True, text=True)
                    out = res.stdout + res.stderr
                    have = subprocess.run(["sgdisk", "-p", loop], capture_output=True, text=True)
                    nparts = sum(1 for l in have.stdout.splitlines()
                                 if l.strip()[:1].isdigit() and "Number" not in l)
                    if got_ss != str(ss):
                        raise AssertionError("loop sector size is %s" % got_ss)
                    if res.returncode != 0 or "No problems found" not in out:
                        raise AssertionError("sgdisk rejected the table: %s" % out.strip())
                    expected = len(stock) - 1 + len(notes)   # stock minus userdata, plus new
                    if nparts != expected:
                        raise AssertionError("sgdisk sees %d partitions, expected %d"
                                             % (nparts, expected))
                    if verbose:
                        print("sgdisk: %d partitions, no problems found" % nparts)
        finally:
            if attached:
                subprocess.run(["losetup", "-d", loop])
    else:
        print("sgdisk or losetup missing: only the internal checks ran")
    shutil.rmtree(tmp, ignore_errors=True)
    if verbose:
        print("selftest: ok")
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--live", action="store_true",
                     help="read the partition table from the phone over EDL")
    src.add_argument("--gpt", help="a dump of the phone's first sectors, instead of --live")
    src.add_argument("--selftest", action="store_true", help="check the tool offline")
    ap.add_argument("--image", help="the Kettle image")
    ap.add_argument("--out", default="out/nx729j", help="where to write (default out/nx729j)")
    ap.add_argument("--edl", default="python3 edl/edl.py --memory=ufs",
                    help="the edl.py command (default 'python3 edl/edl.py --memory=ufs')")
    ap.add_argument("--loader", help="the Firehose loader, passed to edl.py")
    ap.add_argument("--sectorsize", type=int, default=4096,
                    help="the phone's logical sector size (default 4096)")
    ap.add_argument("--extract", action="store_true",
                    help="also cut the partitions out of the image (needs the disk space)")
    args = ap.parse_args(argv)

    if args.selftest:
        selftest()
        return 0
    if not args.image:
        ap.error("--image is required")
    if not (args.live or args.gpt):
        ap.error("one of --live, --gpt or --selftest is required")

    work = tempfile.mkdtemp()
    try:
        if args.gpt:
            with open(args.gpt, "rb") as f:
                blob = f.read()
            for ss in (args.sectorsize, 512):
                try:
                    gpt = Gpt.parse(blob, ss)
                    break
                except GptError:
                    gpt = None
            if gpt is None:
                raise GptError("could not parse %s at %d or 512-byte sectors"
                               % (args.gpt, args.sectorsize))
        else:
            edl = args.edl.split()
            if args.loader:
                edl += ["--loader=" + args.loader]
            gpt = read_live_table(edl, args.sectorsize, work)

        image = ImageGpt(args.image)
        entries, notes = plan(gpt, image, None)
        primary, backup, plba, blba = build_tables(gpt, entries)

        os.makedirs(args.out, exist_ok=True)
        with open(os.path.join(args.out, "gpt.bin"), "wb") as f:
            f.write(primary)
        with open(os.path.join(args.out, "gpt-end.bin"), "wb") as f:
            f.write(backup)

        print("phone:    %d-byte sectors, usable %d..%d (%s)"
              % (gpt.sector_size, gpt.first_usable, gpt.last_usable,
                 size_text((gpt.last_usable - gpt.first_usable + 1) * gpt.sector_size)))
        print("replaces: %s" % REPLACEABLE)
        print()
        print("  %-10s %12s  %s" % ("partition", "size", "LBAs"))
        for name, first, last, size in notes:
            print("  %-10s %12s  %d..%d" % (name, size_text(size), first, last))
        print()
        kept = [e for e in gpt.used() if e.name != REPLACEABLE]
        print("  keeps %d stock partitions, unchecked by this tool except for overlap" % len(kept))

        parts = []
        if args.extract:
            pdir = os.path.join(args.out, "partitions")
            os.makedirs(pdir, exist_ok=True)
            for name, first, last, size in notes:
                dest = os.path.join(pdir, name + ".img")
                src_entry = image.by_name.get(name)
                if src_entry is None:
                    print("  %s: no source in the image, leaving it blank" % name)
                    with open(dest, "wb") as f:
                        f.truncate(size)
                else:
                    print("  extracting %s ..." % name)
                    image.extract(src_entry, dest)
                parts.append((name, size))
        else:
            print("\n(run again with --extract to cut the partitions out of the image)")

        path = write_plan(args.out, 0, primary, blba, backup, parts, gpt.sector_size)
        print("\nwrote %s, gpt.bin, gpt-end.bin" % path)
        if args.extract:
            print("next: read %s, then run it with EDL set" % path)
        return 0
    except GptError as exc:
        print("gptgen: %s" % exc, file=sys.stderr)
        return 2
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
