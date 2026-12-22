#!/bin/bash
# ================================================
# build.sh — сборка LASERGRBL OS v2.0
# На выходе: установочный ISO (ставит ОС на диск)
# ================================================
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
VER="2024.02.3"

echo ">>> [1/6] Проверяю зависимости (нужен sudo)..."
if [ "$(id -u)" -ne 0 ]; then SUDO="sudo"; else SUDO=""; fi
$SUDO apt-get update -y
$SUDO apt-get install -y build-essential wget cpio unzip rsync bc file \
  libncurses-dev genisoimage isolinux syslinux-common

echo ">>> [2/6] Скачиваю Buildroot $VER..."
mkdir -p "$DIR/buildroot-work"
cd "$DIR/buildroot-work"
if [ ! -d "buildroot-$VER" ]; then
  wget -q https://buildroot.org/downloads/buildroot-$VER.tar.gz
  tar xzf buildroot-$VER.tar.gz
fi
BR="$DIR/buildroot-work/buildroot-$VER"

echo ">>> [3/6] Кладу конфиги LASERGRBL OS..."
cp "$DIR/lgrbl_defconfig"  "$BR/configs/lgrbl_defconfig"
cp "$DIR/kernel.fragment"  "$BR/kernel.fragment"
rm -rf "$BR/lgrbl-overlay"
cp -r "$DIR/lgrbl-overlay" "$BR/lgrbl-overlay"

echo ">>> [4/6] Конфигурирую..."
make -C "$BR" lgrbl_defconfig

echo ">>> [5/6] Собираю систему (30-60 минут, 6-8 ГБ диска)..."
make -C "$BR" -j"$(nproc)"

echo ">>> [6/6] Собираю установочный ISO..."
sh "$DIR/mkinstaller.sh" "$BR/output/images" "$BR/output/target"

echo ""
echo "  =========================================="
echo "  ГОТОВО! Установочный образ LASERGRBL OS:"
echo "  $DIR/LASERGRBL-OS-installer.iso"
echo ""
echo "  Дальше:"
echo "  1. Запишите ISO в Rufus (режим DD, схема MBR)."
echo "  2. Загрузитесь с флешки на целевом ПК."
echo "  3. Установщик спросит диск — укажите, куда ставить."
echo "  4. Подтвердите YES. Через 2-3 минуты — перезагрузка"
echo "     и LASERGRBL OS загружается уже с диска."
echo "  =========================================="
