#!/usr/bin/env bash
# hwdiag USB builder.
#   sudo ./build-usb.sh                 interactive: pick a USB stick and write hwdiag to it (ERASES IT)
#   sudo ./build-usb.sh --device /dev/sdX
#   sudo ./build-usb.sh --image hwdiag.img   build a flashable image (for Rufus / balenaEtcher / dd)
set -euo pipefail

ALPINE_BRANCH=v3.25
ALPINE_VERSION=3.25.0
PACKAGES="python3 smartmontools nvme-cli memtester stress-ng lm-sensors dmidecode pciutils usbutils util-linux-misc lshw"
BOOT_SIZE_MIB=1024
IMAGE_DATA_MIB=512

HERE="$(cd "$(dirname "$0")" && pwd)"
CACHE="$HERE/cache"
MIRROR="https://dl-cdn.alpinelinux.org/alpine/$ALPINE_BRANCH"
ISO="alpine-standard-$ALPINE_VERSION-x86_64.iso"

die() { echo "ERROR: $*" >&2; exit 1; }
info() { echo -e "\033[1;34m==>\033[0m $*"; }

DEVICE="" IMAGE="" YES=""
while [ $# -gt 0 ]; do
  case "$1" in
    --device) DEVICE="$2"; shift 2 ;;
    --image) IMAGE="$2"; shift 2 ;;
    --yes) YES=1; shift ;;
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
    *) die "unknown option $1" ;;
  esac
done

[ "$(id -u)" = 0 ] || die "run as root (sudo $0)"
for t in curl python3 sfdisk mkfs.vfat grub-mkstandalone grub-install losetup lsblk tar; do
  command -v "$t" >/dev/null || die "missing '$t'. On Debian/Ubuntu: apt install curl python3 fdisk dosfstools grub-common grub2-common"
done

# ------------------------------------------------------------------ choose target
if [ -z "$IMAGE" ] && [ -z "$DEVICE" ]; then
  mapfile -t DISKS < <(lsblk -dpno NAME,TRAN | awk '$2=="usb"{print $1}')
  [ ${#DISKS[@]} -gt 0 ] || die "no USB drives found. Plug in a stick (>= 2 GB) and retry."
  echo "USB drives found:"
  for i in "${!DISKS[@]}"; do
    printf "  [%d] %s  %s  %s\n" $((i+1)) "${DISKS[$i]}" "$(lsblk -dno SIZE "${DISKS[$i]}")" "$(lsblk -dno VENDOR,MODEL "${DISKS[$i]}" | xargs)"
  done
  read -rp "Select drive number: " n
  [[ "$n" =~ ^[0-9]+$ ]] && [ "$n" -ge 1 ] && [ "$n" -le ${#DISKS[@]} ] || die "invalid selection"
  DEVICE="${DISKS[$((n-1))]}"
fi
if [ -n "$DEVICE" ]; then
  [ -b "$DEVICE" ] || die "$DEVICE is not a block device"
  [ "$(lsblk -dno TRAN "$DEVICE")" = usb ] || die "$DEVICE is not a USB drive; refusing (safety check)"
  [ "$(lsblk -dbno SIZE "$DEVICE")" -ge 2000000000 ] || die "$DEVICE is smaller than 2 GB"
  echo; lsblk -o NAME,SIZE,MODEL,LABEL,FSTYPE "$DEVICE"; echo
  if [ -z "$YES" ]; then
    read -rp "ALL DATA ON $DEVICE WILL BE ERASED. Type 'yes' to continue: " a
    [ "$a" = yes ] || die "aborted"
  fi
fi

# ------------------------------------------------------------------ downloads (cached)
mkdir -p "$CACHE"
cd "$CACHE"
if [ -f "$CACHE/.complete" ]; then
  info "Using offline cache (no network needed)"
else
  info "Downloading Alpine $ALPINE_VERSION and packages (one time; afterwards everything works offline)"
  [ -f "$ISO" ] || { curl -fL --progress-bar -o "$ISO.part" "$MIRROR/releases/x86_64/$ISO" && mv "$ISO.part" "$ISO"; }
  curl -fsL -o "$ISO.sha256" "$MIRROR/releases/x86_64/$ISO.sha256"
  python3 "$HERE/tools/fetch_apks.py" "$ALPINE_BRANCH" "$CACHE/apks" $PACKAGES
  python3 "$HERE/tools/fetch_apks.py" "$ALPINE_BRANCH" "$CACHE/grubpkgs" grub-efi grub-bios >/dev/null
  touch "$CACHE/.complete"
fi
sha256sum -c --quiet "$ISO.sha256" || die "ISO checksum mismatch (delete cache/ and retry)"
mkdir -p grub && for p in grubpkgs/grub-efi-*.apk grubpkgs/grub-bios-*.apk; do tar xzf "$p" -C grub 2>/dev/null || true; done
[ -f grub/usr/lib/grub/x86_64-efi/linux.mod ] && [ -f grub/usr/lib/grub/i386-pc/boot.img ] || die "GRUB modules missing"

# ------------------------------------------------------------------ build boot pieces
WORK=$(mktemp -d)
cleanup() {
  set +e
  for m in "$WORK"/iso "$WORK"/boot "$WORK"/data; do mountpoint -q "$m" && umount "$m"; done
  [ -n "${LOOP:-}" ] && losetup -d "$LOOP"
  rm -rf "$WORK"
}
trap cleanup EXIT

info "Building boot overlay"
mkdir -p "$WORK/ovl/etc/apk" "$WORK/ovl/etc/runlevels/"{sysinit,boot,default,shutdown}
cp -r "$HERE/overlay/." "$WORK/ovl/"
echo hwdiag > "$WORK/ovl/etc/hostname"
echo alpine-base > "$WORK/ovl/etc/apk/world"
for s in devfs dmesg mdev hwdrivers modloop; do ln -s /etc/init.d/$s "$WORK/ovl/etc/runlevels/sysinit/$s"; done
for s in bootmisc hostname hwclock modules sysctl syslog; do ln -s /etc/init.d/$s "$WORK/ovl/etc/runlevels/boot/$s"; done
ln -s /etc/init.d/local "$WORK/ovl/etc/runlevels/default/local"
for s in killprocs mount-ro savecache; do ln -s /etc/init.d/$s "$WORK/ovl/etc/runlevels/shutdown/$s"; done
chmod +x "$WORK/ovl/etc/local.d/"*.start
tar czf "$WORK/hwdiag.apkovl.tar.gz" --owner=0 --group=0 -C "$WORK/ovl" etc

info "Building UEFI bootloader"
grub-mkstandalone -O x86_64-efi -d "$CACHE/grub/usr/lib/grub/x86_64-efi" -o "$WORK/BOOTX64.EFI" \
  --modules="part_gpt part_msdos fat search search_label linux configfile normal" \
  "boot/grub/grub.cfg=$HERE/boot/embed.cfg"

# ------------------------------------------------------------------ partition target
if [ -n "$IMAGE" ]; then
  info "Creating image $IMAGE"
  rm -f "$IMAGE"
  truncate -s $((BOOT_SIZE_MIB + IMAGE_DATA_MIB + 2))M "$IMAGE"
  LOOP=$(losetup -fP --show "$IMAGE")
  TARGET="$LOOP"; P1="${LOOP}p1"; P2="${LOOP}p2"
else
  info "Partitioning $DEVICE"
  for m in $(lsblk -lnpo MOUNTPOINTS "$DEVICE" | grep -v '^$' || true); do umount "$m"; done
  wipefs -aq "$DEVICE"
  TARGET="$DEVICE"
  case "$DEVICE" in *[0-9]) P1="${DEVICE}p1"; P2="${DEVICE}p2" ;; *) P1="${DEVICE}1"; P2="${DEVICE}2" ;; esac
fi
# MBR layout: boots on both UEFI (FAT32 fallback path) and legacy BIOS (GRUB in MBR gap).
printf 'label: dos\nsize=%sMiB, type=c, bootable\ntype=c\n' "$BOOT_SIZE_MIB" | sfdisk -q "$TARGET"
partprobe "$TARGET" 2>/dev/null || true; [ -n "${LOOP:-}" ] && losetup -c "$LOOP"
udevadm settle 2>/dev/null || sleep 2
for m in $(lsblk -lnpo MOUNTPOINTS "$TARGET" | grep -v '^$' || true); do umount "$m"; done
mkfs.vfat -F 32 -n HWBOOT "$P1" >/dev/null
mkfs.vfat -F 32 -n HWDATA "$P2" >/dev/null

# ------------------------------------------------------------------ populate
info "Copying files"
mkdir -p "$WORK"/{iso,boot,data}
mount -o loop,ro "$CACHE/$ISO" "$WORK/iso"
mount "$P1" "$WORK/boot"; mount "$P2" "$WORK/data"
cp -r "$WORK/iso/." "$WORK/boot/"
mkdir -p "$WORK/boot/EFI/BOOT" "$WORK/boot/hwdiag/apks" "$WORK/data/reports"
cp "$WORK/BOOTX64.EFI" "$WORK/boot/EFI/BOOT/BOOTX64.EFI"
cp "$HERE/boot/grub.cfg" "$WORK/boot/boot/grub/grub.cfg"
cp "$WORK/hwdiag.apkovl.tar.gz" "$WORK/boot/"
cp "$HERE/src/hwdiag.py" "$WORK/boot/hwdiag/"
cp "$CACHE"/apks/*.apk "$WORK/boot/hwdiag/apks/"
cp "$HERE/src/hwdiag.conf" "$HERE/src/server.py" "$WORK/data/"

info "Installing legacy BIOS bootloader"
grub-install --target=i386-pc -d "$CACHE/grub/usr/lib/grub/i386-pc" --boot-directory="$WORK/boot/boot" \
  --modules="part_msdos fat search search_label biosdisk" "$TARGET" 2>&1 | grep -v "^Installing for" || true
sync

echo
info "Done. ${IMAGE:-$DEVICE} is ready."
echo "    Boot a machine from it (Secure Boot OFF). Reports are saved to the HWDATA partition under reports/."
