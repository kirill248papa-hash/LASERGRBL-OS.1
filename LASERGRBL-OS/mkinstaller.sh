#!/bin/sh
# Сборка установочного ISO для LASERGRBL OS
# Запуск: ./mkinstaller.sh <путь к output/images> <путь к output/target>
set -e
IMG="$1"
TGT="$2"
DIR="$(cd "$(dirname "$0")" && pwd)"
OUT="$DIR/LASERGRBL-OS-installer.iso"
echo ">>> Собираю установочный образ ISO..."
rm -rf "$DIR/iso-root" "$DIR/initrd"
mkdir -p "$DIR/iso-root/isolinux" "$DIR/iso-root/lgrbl" "$DIR/initrd/bin" "$DIR/initrd/lib"

# 1) ядро
cp "$IMG/bzImage" "$DIR/iso-root/"

# 2) система ОС (ext4 — то, что копируется на диск)
cp "$IMG/rootfs.ext4" "$DIR/iso-root/lgrbl/rootfs.ext4"

# 3) мини-initramfs установщика
cp "$TGT/bin/busybox" "$DIR/initrd/bin/"
for d in dev proc sys cdrom rootfs mnt; do mkdir -p "$DIR/initrd/$d"; done
if file "$TGT/bin/busybox" | grep -q "statically"; then
  echo ">>> busybox статический — библиотеки не нужны"
else
  cp -L "$TGT/lib/ld-linux-x86-64.so.2" "$DIR/initrd/lib/" 2>/dev/null || true
  cp -L "$TGT/lib/libc.so.6"           "$DIR/initrd/lib/" 2>/dev/null || true
  cp -L "$TGT/lib/libm.so.6"           "$DIR/initrd/lib/" 2>/dev/null || true
fi
cp "$DIR/initramfs/init" "$DIR/initrd/init"
chmod 755 "$DIR/initrd/init" "$DIR/initrd/bin/busybox"
( cd "$DIR/initrd" && find . | cpio -o -H newc | gzip -9 ) > "$DIR/iso-root/lgrbl/initrd.gz"

# 4) загрузчик isolinux
cp /usr/lib/ISOLINUX/isolinux.bin "$DIR/iso-root/isolinux/"
cp /usr/lib/syslinux/modules/bios/ldlinux.c32 "$DIR/iso-root/isolinux/"
cat > "$DIR/iso-root/isolinux/isolinux.cfg" <<CFG
default lgrblos
prompt 0
timeout 30
label lgrblos
  kernel /bzImage
  append initrd=/lgrbl/initrd.gz console=tty1
CFG

# 5) собираем ISO (гибридный — пишется и через DD, и на DVD)
genisoimage -quiet -o "$OUT" \
  -b isolinux/isolinux.bin -c isolinux/boot.cat \
  -no-emul-boot -boot-load-size 4 -boot-info-table \
  -J -R -V "LASERGRBL-OS-INSTALLER" "$DIR/iso-root"

echo ">>> Готово: $OUT ($(du -h "$OUT" | cut -f1))"
