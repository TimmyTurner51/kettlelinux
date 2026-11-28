# Installing Kettle Linux on the RedMagic 8S Pro (NX729J)

This guide installs Kettle Linux on the Nubia RedMagic 8S Pro (`NX729J`, SM8550). It goes from a
phone running stock Android to one that starts Kettle on its own screen, and back again.

**Status.** Every step below has been run on hardware, except where a step says otherwise. The
partition table has to be built with `tools/nx729j/gptgen.py`; that tool is new and its output is
checked by a self-test, but it has not yet been through an install on a clean phone. Read the
plan it prints before you write anything.

> **This erases the phone.** Kettle installs into the internal flash and replaces the partition
> table. Android, its apps and its data are gone, and there is no dual boot: either Kettle starts
> or Android does. Your way back is step 3's backup and step 11. Do not skip the backup.
>
> Installing changes how the phone starts and can leave a phone that does not start until it is
> restored over USB. Do it with a charged battery, on a computer you can sit at, and not on the
> evening before you need the phone.

## What this install is, and is not

This is not the SD-card install the Odin and Thor use. The RedMagic has no card slot and no
U-Boot, so Kettle goes into the internal storage and starts through a UEFI firmware:

```
PBL -> stock ABL -> Mu-Silicium UEFI (boot_a) -> steamcl on the KETTLE partition -> Linux
```

- **Mu-Silicium** is the UEFI firmware that replaces Android's kernel in the `boot_a` slot. It is
  a normal partition write over EDL and is undone by writing the stock boot image back.
- **steamcl** is SteamOS's boot path: it reads the boot configuration from the `KETTLE`
  partition and starts the kernel from `rootfs-A`.
- **The partition table is rewritten.** The stock `userdata` partition (about 435 GiB) becomes
  Kettle's `home`, and the Kettle partitions are added in front of it. The rest of the stock
  layout stays as it is.

The phone's bootloader stays locked and stock throughout this guide. Every write goes over EDL
(Qualcomm's 9008 mode), which runs below the bootloader, so no unlock and no `fastboot flash` is
involved. If you later want fastboot, see *Unlocking* at the end.

## What you need

- The RedMagic 8S Pro (`NX729J`), at least half charged, and its USB-C cable.
  The RedMagic 8 Pro is the same platform but has not been tried. Check the model first (step 1).
- A computer with a USB-A or USB-C port that can carry data:
  - **Linux**: simplest, EDL works directly.
  - **Windows 10/11**: WSL2 with `usbipd-win`, which is what this guide's commands assume for
    Windows (step 2).
- About 40 GB of free disk: the image is about 17 GB, and the partitions are cut out of it at step 5.
- The phone's **stock EDL firmware package** (a folder holding `firehose.elf`, `super.img` and
  `modem.img`). The Firehose loader in it is the program EDL runs; the firmware itself is
  already in the image.
- The files listed in step 4.

## 1. Check the phone

In Android, turn on developer options (tap *Build number* seven times) and USB debugging, then:

```sh
adb shell getprop ro.product.device     # expect nx729j
adb shell getprop ro.build.version.release
```

If the first line is anything else, stop: this guide does not cover your phone.

## 2. Prepare the computer

### Linux

```sh
sudo apt install python3 python3-pip android-tools-adb git
git clone https://github.com/bkerler/edl
pip3 install --user -r edl/requirements.txt
```

EDL needs raw USB access, so the commands below run with `sudo`.

### Windows

Install WSL2, then `usbipd-win` (one time, in an **Administrator** PowerShell):

```powershell
winget install usbipd
```

Then do the whole install inside WSL, as root. Set up `edl.py` there as in the Linux section.
When the phone is in EDL, attach its USB device to WSL:

```powershell
usbipd list                          # find the phone; in EDL it is "QUSB_BULK" / 9008
usbipd bind --busid <busid>          # once per port; needs Administrator
usbipd attach --wsl --busid <busid>  # after every replug
```

`usbipd list` showing the device as *Attached* means WSL has it.

## 3. Back up the phone (do not skip)

The backup is the only copy of the phone's own boot slots and of the Nubia-signed firmware. Do it
before anything writes to the phone, and copy the folder off the computer afterwards.

Put the phone in EDL:

1. Power it off completely.
2. Hold **Volume Up** and **Volume Down** together.
3. While holding both, plug in the USB cable to the computer.
4. Keep holding for about five seconds, then let go.

The screen stays black. On Linux `lsusb` should now show `05c6:9008`; on Windows, `usbipd list`
shows `QUSB_BULK`. If nothing appears, hold both volume keys and press Power for ten seconds,
then repeat.

Then, from the repository root, with the loader path set:

```sh
export FW=/path/to/stock/EDL/package
export LOADER=$FW/firehose.elf
sudo tools/nx729j/backup.sh /path/to/nx729j-backup
```

It reads the partition table and the partitions this install can overwrite, and writes a
`SHA256SUMS` next to them. Expect a few hundred MB and a few minutes. **Copy this folder somewhere
else** before continuing: a factory reset or a lost laptop is otherwise unrecoverable.

## 4. Get the files

You need three things, all from the fork's releases:

| File | What it is |
|---|---|
| `kettle-<build>-nx729j.img.xz` | the Kettle image, about 17 GB unpacked |
| `Mu-nx729j.img` | Mu-Silicium UEFI for this phone |
| `SHA256SUMS` | the checksums of the two above |

Check them before anything else:

```sh
sha256sum -c SHA256SUMS
xz -dc kettle-<build>-nx729j.img.xz > kettle-nx729j.img
```

An image built from source is the same file: `KETTLE_DEVICE=nx729j scripts/build-image.sh`
produces `out/kettle-<build>-nx729j.img`.

## 5. Write Kettle

All of it happens with the phone in EDL from step 3, and every command below reads the result
back.

### 5.1 Plan the partition table

The image carries a 16 GiB partition table for a virtual disk. The phone's flash is much larger
and already holds the stock layout, including partitions Kettle keeps using, so the table cannot
simply be replaced with the image's. The Kettle partitions go into the space the stock
`userdata` occupies, and `home` runs to the end of the flash.

```sh
sudo tools/nx729j/gptgen.py --live --loader "$LOADER" \
     --image kettle-nx729j.img --out out/nx729j --extract
```

It reads the phone's table over EDL, cuts each Kettle partition out of the image, and prints what
it is about to make:

```
phone:    4096-byte sectors, usable 6..134217694 (512.0 GiB)
replaces: userdata

  partition          size  LBAs
  KETTLE        512.0 MiB  1100032..1231103
  efi-A          64.0 MiB  1231104..1247487
  efi-B          64.0 MiB  1247488..1263871
  rootfs-A       12.0 GiB  1263872..4409599
  var-A         256.0 MiB  4409600..4475135
  var-B         256.0 MiB  4475136..4540671
  logfs          64.0 MiB  4540672..4557055
  logdump       512.0 MiB  4557056..4688127
  home          494.1 GiB  4688128..134217694

  keeps 3 stock partitions, unchecked by this tool except for overlap
```

It refuses to run if `userdata` is not the last partition or anything it would replace, so a
phone that was already modified stops here instead of being repartitioned around someone else's
layout. The numbers will differ with your flash's size; the shape is what matters.

This step needs about 17 GB free for `out/nx729j/partitions/` on top of the image.

### 5.2 Write it

`gptgen.py` writes `out/nx729j/write-plan.sh`: the table, every partition, and a readback and
`cmp` after each one. Read it, then run it:

```sh
export EDL="python3 edl/edl.py --loader=$LOADER --memory=ufs"
sh out/nx729j/write-plan.sh
```

`rootfs-A` is 12 GiB and `home` 2.9 GiB, so this takes 20-40 minutes over USB. It stops at the
first difference.

### 5.3 Mu-Silicium into `boot_a`

Mu replaces Android's kernel in `boot_a`. Pad it to the whole partition (its size is the one
5.1's table gives for `boot_a`), because the write leaves the rest of the partition as it was:

```sh
truncate -s 100663296 Mu-nx729j-boot_a.img
$EDL w boot_a Mu-nx729j-boot_a.img
$EDL r boot_a /tmp/boot_a.check
cmp -n "$(stat -c%s Mu-nx729j.img)" Mu-nx729j.img /tmp/boot_a.check
```

The `cmp` compares only Mu's own bytes: the rest of the partition is padding.

### 5.4 Check the table

```sh
$EDL printgpt
```

The layout must be the one 5.1 printed, with `home` at the end. Do not reboot until 5.2 reported
every write verified and this matches.

## 6. First start

Unplug the phone. Hold Power for ten seconds to leave EDL, then press Power normally.

- The screen may show the Nubia logo and then, for about ten seconds, **"Your device has loaded
  a different OS"** or **"The boot loader is unlocked"**. That is the bootloader noticing the
  changed `boot_a`; it continues on its own, and on many phones it does not appear at all.
- Kettle's own logo follows, then **Game Mode**: Steam's handheld interface, in landscape.

The first start takes a minute or two longer than later ones. If the screen stays dark or the
phone restarts in a loop, go to *Troubleshooting* before writing anything else.

Connect Wi-Fi and sign in to Steam as on a Steam Deck. The panel runs at 2480x1116; Kettle's
`kettle-steam-native-ui` service raises Steam's 1920x1080 limit to that size about ten seconds
after Steam starts, so the first screen may look soft and start sharp.

## 7. If you see the red screen

A red **"Your device is corrupt. It can't be trusted and will not boot"** screen means the
phone's stored dm-verity mode is off, not that the install is wrong. It is a per-phone flag in
the bootloader's RPMB, and the phone shuts down after 30 seconds.

From Android, before installing, it is cleared with:

```sh
adb reboot "dm-verity enforcing"
```

From Kettle, it is a reboot mode: the device tree in this port carries
`mode-dm-verity-enforcing`, so once Kettle runs at all:

```sh
sudo systemctl reboot --reboot-argument=dm-verity-enforcing
```

The bootloader sets the flag and starts normally. It survives cold boots, warm reboots and EDL,
and it is not needed on a phone that never had a dm-verity error.

## 8. Finishing the install

In Game Mode: *Steam*, *Settings*, *System* to check for updates. Desktop Mode is in the power
menu; **Kettle Welcome** opens there, and is where you set a password (every copy starts with
user `kettle`, password `kettle`) and turn on SSH if you want it.

Two settings specific to this phone, both already in the image:

- **Touch in Desktop Mode** follows the screen rotation through `kcminputrc`; do not add a udev
  calibration matrix on top, or touch lands in the wrong place in KWin.
- **Game Mode's resolution** comes from `kettle-steam-native-ui`. If the UI stays 1920x1080 and
  touch is offset, check `systemctl --user status kettle-steam-native-ui`.

In a terminal, `sudo kettle-hwcheck` lists the hardware the kernel found: touchscreen and volume
keys should be present; audio is not yet.

Audio, the fingerprint reader, the physical game-mode switch's LEDs and the fan curve are still
in progress on this device; see the port notes (`docs/NX729J.md`) for what works.

## 9. Updating

Kettle updates like SteamOS, from *Settings*, *System*, *Check for updates*, in place, with the
previous system slot kept as the fallback. Updates do not touch `boot_a`, the partition table or
`home`.

## 10. Unlocking (only if you want fastboot)

Nothing in this guide needs it. The stock bootloader refuses `fastboot flash` on a locked phone,
and EDL does not care. If you want fastboot for another purpose, the community ABL for this
device (a patched vendor ABL, about 1 MiB, sha256
`cbf7715dc77909cc6b7b8e8f9c08de16842b0d2b647f47c3ff23f10c1a2655b5`) is written to both `abl`
slots over EDL, and `fastboot flashing unlock` then sets the unlocked flag. Put the stock ABL
back afterwards (it is in the step 3 backup): the unlocked flag lives in RPMB and survives.

## 11. Going back to Android

Kettle erased Android, so going back means flashing the phone's stock firmware, not restoring a
partition. Two ways:

- **Nubia's own tool**, using the EDL package from *What you need*. It writes the whole stock layout and
  is the supported way. Afterwards, `boot_a` holds Android's kernel again and the phone is a
  stock phone.
- **Manually**, if you know the stock layout: write the stock `boot_a` from step 3's backup, then
  write the stock partitions and the stock GPT over EDL in the same way step 5 wrote Kettle's.
  Do not do this from memory: a wrong partition table needs Nubia's tool to recover.

`tools/nx729j/restore-stock.sh` writes back the partitions in step 3's backup and the stock
partition table, if you took that backup. Read what it prints before it writes.

## Troubleshooting

| What happens | What it means | What to do |
|---|---|---|
| `usbipd list` shows the phone but WSL does not see it | the device was not attached, or was replugged | `usbipd attach --wsl --busid <busid>` again |
| EDL tool says the device is in "error state" / descriptor failed | a previous read or write was interrupted | unplug, hold Power 10 s, re-enter EDL (step 3) |
| `gptgen.py` reports a partition overlap | the live table is not the stock one | stop; the phone was already modified. Ask before writing |
| Nubia logo, then black | Mu started but Linux did not | re-check `boot_a` and `KETTLE` read back identical (5.2, 5.3) |
| Nubia logo, then a restart loop | `boot_a` or `rootfs-A` did not write completely | rewrite them, verify, try again |
| Red screen (step 7) | dm-verity mode is off in RPMB | step 7 |
| Boots, but no picture after a resume | a known display bug in this port | reboot; see `docs/NX729J.md` |
| Nothing at all, no logo, no USB | the boot chain is broken | the phone still enters EDL: hold both volume keys and plug in; restore from step 3 |

## Appendix A: the layout after install

| Part | Size | FS | Contents |
|---|---|---|---|
| `KETTLE` | 512 MiB | vfat | `steamcl` and the boot configuration |
| `efi-A`, `efi-B` | 64 MiB each | vfat, 4096-byte sectors | the two system slots' GRUB and partsets |
| `rootfs-A` | 12 GiB | btrfs | the system |
| `var-A`, `var-B` | 256 MiB each | ext4 | `/var` per slot |
| `logfs` | 64 MiB | raw | Mu's boot log |
| `logdump` | 512 MiB | raw | the kernel's log when a boot dies |
| `home` | the rest of the flash | ext4 | your files and games; grown to fill the partition at first mount |

The two raw partitions are read over EDL with `tools/nx729j/read-logs.py` when a boot produces no
picture; they are why a failed boot can be diagnosed without a serial port.

## Appendix B: what has and has not been tried

Tried on hardware: the partition writes and their readback, Mu in `boot_a`, booting from the
written image, Game Mode and Desktop Mode, Wi-Fi, Bluetooth, SSH over USB, the dm-verity fix, and
restoring the stock boot slot. `read-logs.py` has been used to diagnose failed boots.

Checked offline: `gptgen.py --selftest` builds a synthetic stock phone, plans the table, rewrites
it, parses it back, and has `sgdisk` validate the result on a loop device with the phone's 4096-byte
sectors (`No problems found`). The same plan run against the real 16 GiB image gives the table in
Appendix A.

Not yet done on a clean phone, in one run: `gptgen.py --live` against a stock partition table, and
`restore-stock.sh`. Read every plan they print, keep step 3's backup until the phone boots, and
treat `restore-stock.sh` as the last resort rather than the first.
